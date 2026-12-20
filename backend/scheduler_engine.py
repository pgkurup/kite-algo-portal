import asyncio
import json
import threading
import time as pytime
from datetime import datetime, time
from zoneinfo import ZoneInfo

from database import db_session, log_audit_event, utc_now
from auth_service import (
    load_credentials,
    load_session,
    save_session,
    get_kite_client,
    perform_headless_kite_login,
)
from instrument_master import sync_instruments, lookup_instrument
from reconciler import reconcile_broker_state
from strategy_engine import strategy_engine
from oms import OrderRequest, place_order, get_trading_mode, handle_broker_order_update
from alert_service import alert_service
from market_data import market_data
from tick_collector import tick_collector


IST = ZoneInfo("Asia/Kolkata")

DEFAULT_SCHEDULER_CONFIG = {
    "enabled": True,
    "premarket_enabled": True,
    "premarket_time": "08:45",        # HH:MM IST
    "eod_squareoff_enabled": True,
    "eod_squareoff_time": "15:15",    # HH:MM IST (before Zerodha's 15:20 auto-squareoff)
    "squareoff_products": ["MIS"],    # Only intraday products closed by default; NRML/CNC kept
    "weekdays_only": True,
}


def ist_now() -> datetime:
    return datetime.now(IST)


def _parse_hhmm(hhmm: str, fallback: time) -> time:
    try:
        parts = str(hhmm).strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except Exception:
        return fallback


def get_market_phase(now_ist: datetime | None = None) -> str:
    now = now_ist or ist_now()
    if now.weekday() >= 5:
        return "WEEKEND_CLOSED"
    t = now.time()
    if t < time(9, 0):
        return "PRE_OPEN_IDLE"
    if t < time(9, 15):
        return "PRE_MARKET"
    if t < time(15, 15):
        return "OPEN"
    if t < time(15, 30):
        return "EOD_SQUAREOFF"
    return "CLOSED"


def _delayed_post_eod_reconcile(delay_seconds: float = 2.5) -> None:
    """Runs a post-EOD broker reconciliation after 2.5s to confirm all square-off fills."""
    try:
        pytime.sleep(delay_seconds)
        reconcile_broker_state(force_audit_log=True)
    except Exception:
        pass


class MarketSchedulerEngine:
    def __init__(self):
        self._task: asyncio.Task | None = None
        self._running = False
        self._job_lock = threading.Lock()
        self._last_premarket_date: str | None = None
        self._last_eod_date: str | None = None
        self._last_tick_at: str | None = None

    def get_config(self) -> dict:
        with db_session() as conn:
            row = conn.execute(
                "SELECT value FROM system_state WHERE key = 'scheduler_config'"
            ).fetchone()
        if not row:
            return dict(DEFAULT_SCHEDULER_CONFIG)
        try:
            return {**DEFAULT_SCHEDULER_CONFIG, **json.loads(row["value"])}
        except Exception:
            return dict(DEFAULT_SCHEDULER_CONFIG)

    def update_config(self, patch: dict) -> dict:
        with db_session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value FROM system_state WHERE key = 'scheduler_config'"
            ).fetchone()
            current = dict(DEFAULT_SCHEDULER_CONFIG)
            if row:
                try:
                    current.update(json.loads(row["value"]))
                except Exception:
                    pass

            for k, v in patch.items():
                if v is not None and k in DEFAULT_SCHEDULER_CONFIG:
                    if k in ("premarket_time", "eod_squareoff_time"):
                        _parse_hhmm(v, time(9, 0))  # validate format
                        parts = v.strip().split(":")
                        current[k] = f"{int(parts[0]):02d}:{int(parts[1]):02d}"
                    elif k == "squareoff_products":
                        current[k] = [p.strip().upper() for p in v if p.strip()] or ["MIS"]
                    else:
                        current[k] = v

            conn.execute(
                """
                INSERT INTO system_state (key, value, updated_at)
                VALUES ('scheduler_config', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(current), utc_now()),
            )
        log_audit_event("SCHEDULER_CONFIG_UPDATED", f"Updated scheduler config: {json.dumps(current)}")
        return current

    def _record_ops_event(
        self,
        job_name: str,
        trigger_type: str,
        status: str,
        summary: str,
        details: dict | None = None,
    ) -> dict:
        created_at = utc_now()
        details_str = json.dumps(details) if details is not None else None
        with db_session() as conn:
            cur = conn.execute(
                """
                INSERT INTO ops_events (job_name, trigger_type, status, summary, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (job_name, trigger_type, status, summary, details_str, created_at),
            )
            event_id = cur.lastrowid
        return {
            "id": event_id,
            "job_name": job_name,
            "trigger_type": trigger_type,
            "status": status,
            "summary": summary,
            "details": details or {},
            "created_at": created_at,
        }

    def list_events(self, limit: int = 25) -> list[dict]:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT * FROM ops_events ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item["details_json"]) if item.get("details_json") else {}
            except Exception:
                item["details"] = {}
            out.append(item)
        return out

    def run_premarket_routine(self, trigger_type: str = "SCHEDULED") -> dict:
        """
        08:45 IST Pre-Market Routine:
        1. Verifies active Kite session or runs headless TOTP auto-login if credentials exist.
        2. Syncs NSE/NFO instrument master for the day.
        3. Reconciles broker positions & orders.
        """
        with self._job_lock:
            actions = []
            errors = []
            authenticated = False

            try:
                kite = get_kite_client()
                kite.profile()
                authenticated = True
                actions.append("Existing Kite session verified")
            except Exception:
                creds = load_credentials()
                if all(creds.get(k) for k in ("api_key", "api_secret", "user_id", "password", "totp_secret")):
                    try:
                        token = perform_headless_kite_login(
                            api_key=creds["api_key"],
                            api_secret=creds["api_secret"],
                            user_id=creds["user_id"],
                            password=creds["password"],
                            totp_secret=creds["totp_secret"],
                        )
                        save_session(creds["api_key"], token)
                        kite = get_kite_client()
                        authenticated = True
                        actions.append("Headless TOTP auto-login succeeded")
                        session = load_session()
                        if session:
                            default_tokens = [
                                int(inst["instrument_token"])
                                for sym in ("NIFTY 50", "NIFTY BANK")
                                if (inst := lookup_instrument("NSE", sym))
                            ]
                            market_data.set_order_update_callback(handle_broker_order_update)
                            market_data.start(
                                api_key=session["api_key"],
                                access_token=session["access_token"],
                                default_tokens=default_tokens,
                            )
                        if tick_collector.is_recording:
                            tick_collector._disconnect_ws("Pre-market auto-login refreshed session")
                            tick_collector._sync_stream_with_schedule()

                    except Exception as exc:
                        errors.append(f"Auto-login failed: {exc}")
                else:
                    errors.append("No active session and TOTP auto-login credentials incomplete")

            if authenticated:
                try:
                    sync_res = sync_instruments(kite, force=True)
                    actions.append(f"Instruments synced ({sync_res.get('total_instruments', 0)} rows)")
                except Exception as exc:
                    errors.append(f"Instrument sync failed: {exc}")

                # Re-subscribe active strategies after instrument tokens refresh
                strategy_engine.refresh_subscriptions()

                try:
                    rec_res = reconcile_broker_state(force_audit_log=True)
                    mismatch_cnt = len(rec_res.get("position_mismatches") or [])
                    actions.append(f"Reconciliation completed (mismatches={mismatch_cnt})")
                except Exception as exc:
                    errors.append(f"Reconciliation failed: {exc}")

            status = "OK" if (authenticated and not errors) else ("PARTIAL" if authenticated else "FAILED")
            summary = "; ".join(actions + errors) or "Pre-market check finished"
            log_audit_event(
                "OPS_PREMARKET_SYNC",
                summary,
                severity="INFO" if status == "OK" else "WARN",
            )
            if status != "OK":
                alert_service.notify_async(
                    event_type="PREMARKET_ALERT",
                    title=f"Pre-Market Sync {status}",
                    message=summary,
                    severity="ERROR" if status == "FAILED" else "WARN",
                )

            return self._record_ops_event(
                job_name="PRE_MARKET_SYNC",
                trigger_type=trigger_type,
                status=status,
                summary=summary,
                details={"authenticated": authenticated, "actions": actions, "errors": errors},
            )

    def run_eod_squareoff(
        self,
        trigger_type: str = "SCHEDULED",
        dry_run: bool = False,
        products: list[str] | None = None,
    ) -> dict:
        """
        15:15 IST Intraday EOD Square-Off:
        1. Pauses all running strategies so no new entries fire after 15:15 IST.
        2. Cancels open orders for target intraday products (MIS by default).
        3. Closes all open consolidated positions for target intraday products via MARKET orders.
        """
        with self._job_lock:
            cfg = self.get_config()
            target_products = [
                p.strip().upper()
                for p in (products if products is not None else cfg.get("squareoff_products", ["MIS"]))
                if p.strip()
            ] or ["MIS"]
            mode = get_trading_mode()

            if dry_run:
                with db_session() as conn:
                    placeholders = ",".join("?" for _ in target_products)
                    open_positions = conn.execute(
                        f"""
                        SELECT
                            exchange,
                            tradingsymbol,
                            product,
                            SUM(net_qty) AS net_qty
                        FROM positions
                        WHERE mode = ? AND UPPER(product) IN ({placeholders})
                        GROUP BY exchange, tradingsymbol, product
                        HAVING SUM(net_qty) != 0
                        """,
                        (mode, *target_products),
                    ).fetchall()

                candidates = [
                    {
                        "tradingsymbol": p["tradingsymbol"],
                        "exchange": p["exchange"],
                        "product": p["product"],
                        "net_qty": int(p["net_qty"]),
                        "exit_side": "SELL" if int(p["net_qty"]) > 0 else "BUY",
                        "exit_qty": abs(int(p["net_qty"])),
                    }
                    for p in open_positions
                ]
                pos_list = (
                    ", ".join(
                        f"{c['tradingsymbol']} ({c['exit_side']} {c['exit_qty']})"
                        for c in candidates
                    )
                    if candidates
                    else "None (0 open intraday positions)"
                )
                summary = (
                    f"Dry-run EOD square-off ({mode}, {','.join(target_products)}): "
                    f"{len(candidates)} position(s) | Positions: {pos_list}"
                )
                alert_service.notify_async(
                    event_type="EOD_SQUAREOFF",
                    title="EOD Square-Off (DRY RUN)",
                    message=summary,
                    severity="INFO",
                )
                return self._record_ops_event(
                    job_name="EOD_SQUAREOFF",
                    trigger_type=f"{trigger_type}_DRY_RUN",
                    status="DRY_RUN",
                    summary=summary,
                    details={"mode": mode, "products": target_products, "candidates": candidates},
                )

            # 1. Pause all strategies FIRST so no new orders are submitted during square-off
            paused = strategy_engine.pause_all(reason=f"EOD Square-Off ({trigger_type})")
            cancelled_orders = []
            closed_positions = []
            errors = []

            # 2. Cancel open broker orders for intraday products in LIVE mode
            if mode == "LIVE":
                try:
                    kite = get_kite_client()
                    for bo in kite.orders():
                        if (
                            str(bo.get("status", "")).upper() in ("OPEN", "TRIGGER PENDING")
                            and str(bo.get("product", "")).upper() in target_products
                        ):
                            oid = str(bo["order_id"])
                            try:
                                kite.cancel_order(
                                    variety=bo.get("variety", kite.VARIETY_REGULAR),
                                    order_id=oid,
                                )
                                cancelled_orders.append(oid)
                            except Exception as exc:
                                errors.append(f"Broker cancel {oid} failed: {exc}")
                except Exception as exc:
                    errors.append(f"Broker order fetch failed: {exc}")

            # 3. Atomically mark local open intraday orders CANCELLED and read consolidated positions
            with db_session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                placeholders = ",".join("?" for _ in target_products)
                conn.execute(
                    f"""
                    UPDATE orders
                    SET status = 'CANCELLED',
                        status_message = 'Cancelled by 15:15 EOD Square-Off',
                        updated_at = ?
                    WHERE mode = ?
                      AND status IN ('PENDING', 'OPEN', 'TRIGGER PENDING', 'VALIDATION PENDING')
                      AND UPPER(product) IN ({placeholders})
                    """,
                    (utc_now(), mode, *target_products),
                )
                open_positions = conn.execute(
                    f"""
                    SELECT
                        exchange,
                        tradingsymbol,
                        product,
                        SUM(net_qty) AS net_qty
                    FROM positions
                    WHERE mode = ? AND UPPER(product) IN ({placeholders})
                    GROUP BY exchange, tradingsymbol, product
                    HAVING SUM(net_qty) != 0
                    """,
                    (mode, *target_products),
                ).fetchall()

            # 4. Flatten every open consolidated intraday position
            for pos in open_positions:
                net_qty = int(pos["net_qty"])
                if net_qty == 0:
                    continue
                exit_side = "SELL" if net_qty > 0 else "BUY"
                exit_qty = abs(net_qty)
                try:
                    res = place_order(
                        OrderRequest(
                            strategy_id="EOD_SQUAREOFF",
                            exchange=pos["exchange"],
                            tradingsymbol=pos["tradingsymbol"],
                            transaction_type=exit_side,
                            quantity=exit_qty,
                            order_type="MARKET",
                            product=pos["product"],
                            mode=mode,
                        ),
                        bypass_risk=True,
                    )
                    closed_positions.append(
                        {
                            "tradingsymbol": pos["tradingsymbol"],
                            "product": pos["product"],
                            "side": exit_side,
                            "quantity": exit_qty,
                            "status": res.get("status"),
                        }
                    )
                except Exception as exc:
                    errors.append(f"Square-off {pos['tradingsymbol']} failed: {exc}")

            if mode == "LIVE" and (closed_positions or cancelled_orders):
                threading.Thread(
                    target=_delayed_post_eod_reconcile,
                    args=(2.5,),
                    daemon=True,
                    name="eod-squareoff-reconcile",
                ).start()

            status = "OK" if not errors else "PARTIAL"
            closed_list = (
                ", ".join(
                    f"{c['tradingsymbol']} ({c['side']} {c['quantity']})"
                    for c in closed_positions
                )
                if closed_positions
                else "None"
            )
            summary = (
                f"EOD Square-Off ({mode}, {','.join(target_products)}): "
                f"paused {len(paused)} strategies, cancelled {len(cancelled_orders)} open orders, "
                f"closed {len(closed_positions)} position(s) [{closed_list}]"
            )

            if errors:
                summary += f" ({len(errors)} error(s))"

            log_audit_event(
                "OPS_EOD_SQUAREOFF",
                summary,
                severity="INFO" if not errors else "ERROR",
            )
            alert_service.notify_async(
                event_type="EOD_SQUAREOFF",
                title=f"15:15 EOD Square-Off ({status})",
                message=summary,
                severity="INFO" if not errors else "ERROR",
            )
            return self._record_ops_event(
                job_name="EOD_SQUAREOFF",
                trigger_type=trigger_type,
                status=status,
                summary=summary,
                details={
                    "mode": mode,
                    "products": target_products,
                    "paused_strategies": paused,
                    "cancelled_orders": cancelled_orders,
                    "closed_positions": closed_positions,
                    "errors": errors,
                },
            )

    async def _loop(self):
        while self._running:
            try:
                now = ist_now()
                self._last_tick_at = now.isoformat()
                cfg = self.get_config()

                if cfg.get("enabled", True):
                    is_weekend = now.weekday() >= 5
                    if not (cfg.get("weekdays_only", True) and is_weekend):
                        today_str = now.strftime("%Y-%m-%d")
                        cur_t = now.time()

                        # 1. Pre-Market Routine (e.g., 08:45 IST; catches late boot up to 09:14 IST)
                        if cfg.get("premarket_enabled", True) and self._last_premarket_date != today_str:
                            pm_t = _parse_hhmm(cfg.get("premarket_time", "08:45"), time(8, 45))
                            if pm_t <= cur_t < time(9, 15):
                                self._last_premarket_date = today_str
                                await asyncio.to_thread(self.run_premarket_routine, "SCHEDULED")

                        # 2. EOD Square-Off Routine (e.g., 15:15 IST; active window up to 15:29 IST)
                        if cfg.get("eod_squareoff_enabled", True) and self._last_eod_date != today_str:
                            eod_t = _parse_hhmm(cfg.get("eod_squareoff_time", "15:15"), time(15, 15))
                            if eod_t <= cur_t < time(15, 30):
                                self._last_eod_date = today_str
                                await asyncio.to_thread(self.run_eod_squareoff, "SCHEDULED", False, None)
            except Exception as exc:
                log_audit_event("SCHEDULER_LOOP_ERROR", f"Scheduler tick error: {exc}", severity="ERROR")

            await asyncio.sleep(10)

    def start(self):
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None

    def status(self) -> dict:
        now = ist_now()
        cfg = self.get_config()
        return {
            "running": self._running,
            "ist_now": now.isoformat(),
            "ist_time": now.strftime("%H:%M:%S"),
            "ist_date": now.strftime("%Y-%m-%d"),
            "market_phase": get_market_phase(now),
            "config": cfg,
            "last_premarket_date": self._last_premarket_date,
            "last_eod_date": self._last_eod_date,
            "last_tick_at": self._last_tick_at,
        }


scheduler_engine = MarketSchedulerEngine()
