import json
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pydantic import BaseModel
from database import db_session, log_audit_event, utc_now
from auth_service import get_kite_client
from market_data import market_data
from alert_service import alert_service


DEFAULT_RISK_LIMITS = {
    "max_daily_loss": 10000.0,         # Trips Kill Switch if daily loss >= ₹10,000
    "max_open_positions": 10,          # Max distinct open positions per mode
    "max_order_quantity": 1800,        # Hard cap on single-order quantity
    "max_order_value": 500000.0,       # Hard cap on single-order notional value (₹)
    "allowed_exchanges": ["NSE", "NFO"],
    "symbol_allowlist": [],            # Empty list = all symbols allowed
    "flatten_options_on_kill_switch": False,  # False = keep NFO CE/PE positions open on Kill Switch
    "paper_kill_switch_active": False,
    "paper_kill_switch_reason": "",
    "live_kill_switch_active": False,
    "live_kill_switch_reason": "",
    "kill_switch_active": False,
    "kill_switch_reason": "",
}


class RiskLimitsUpdate(BaseModel):
    max_daily_loss: float | None = None
    max_open_positions: int | None = None
    max_order_quantity: int | None = None
    max_order_value: float | None = None
    allowed_exchanges: list[str] | None = None
    symbol_allowlist: list[str] | None = None
    flatten_options_on_kill_switch: bool | None = None


def _resolve_mode(mode: str | None = None) -> str:
    if mode:
        return mode.strip().upper()
    from oms import get_trading_mode
    return get_trading_mode()


def get_risk_limits(mode: str | None = None) -> dict:
    active_mode = _resolve_mode(mode)
    with db_session() as conn:
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = 'risk_limits'"
        ).fetchone()
    merged = dict(DEFAULT_RISK_LIMITS)
    if row:
        try:
            merged.update(json.loads(row["value"]))
        except Exception:
            pass
    prefix = "live" if active_mode == "LIVE" else "paper"
    merged["kill_switch_active"] = bool(merged.get(f"{prefix}_kill_switch_active", False))
    merged["kill_switch_reason"] = str(merged.get(f"{prefix}_kill_switch_reason", ""))
    return merged


def update_risk_limits(patch: dict, mode: str | None = None) -> dict:
    active_mode = _resolve_mode(mode)
    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = 'risk_limits'"
        ).fetchone()
        current = dict(DEFAULT_RISK_LIMITS)
        if row:
            try:
                current.update(json.loads(row["value"]))
            except Exception:
                pass

        for k, v in patch.items():
            if v is not None and k in DEFAULT_RISK_LIMITS:
                if k == "allowed_exchanges":
                    current[k] = [e.strip().upper() for e in v if e.strip()]
                elif k == "symbol_allowlist":
                    current[k] = [s.strip().upper() for s in v if s.strip()]
                else:
                    current[k] = v

        prefix = "live" if active_mode == "LIVE" else "paper"
        current["kill_switch_active"] = bool(current.get(f"{prefix}_kill_switch_active", False))
        current["kill_switch_reason"] = str(current.get(f"{prefix}_kill_switch_reason", ""))

        conn.execute(
            """
            INSERT INTO system_state (key, value, updated_at)
            VALUES ('risk_limits', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (json.dumps(current), utc_now()),
        )

    log_audit_event("RISK_LIMITS_UPDATED", f"Risk limits updated ({active_mode}): {json.dumps(current)}")
    return current


IST = ZoneInfo("Asia/Kolkata")


def _today_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _ensure_ist_daily_rollover(mode: str) -> None:
    """Resets cumulative realized_pnl in positions once per calendar day at 00:00 IST."""
    clean_mode = mode.strip().upper()
    today_ist = _today_ist_str()
    state_key = f"pnl_ist_date_{clean_mode}"

    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = ?",
            (state_key,),
        ).fetchone()

        if row and row["value"] == today_ist:
            return

        # Snapshot previous day's realized P&L before resetting
        prev_pnl_row = conn.execute(
            "SELECT COALESCE(SUM(realized_pnl), 0.0) AS total FROM positions WHERE mode = ?",
            (clean_mode,),
        ).fetchone()
        prev_realized = float(prev_pnl_row["total"] or 0.0)

        # Do NOT overwrite updated_at so old closed positions keep their historical timestamp
        conn.execute(
            """
            UPDATE positions
            SET realized_pnl = 0.0
            WHERE mode = ? AND realized_pnl != 0.0
            """,
            (clean_mode,),
        )
        conn.execute(
            """
            INSERT INTO system_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (state_key, today_ist, utc_now()),
        )

    if row:
        log_audit_event(
            "DAILY_PNL_IST_RESET",
            f"[{clean_mode}] Daily realized P&L reset for new IST date {today_ist} "
            f"(previous day {row['value']} realized P&L: ₹{prev_realized:,.2f}).",
        )


def compute_daily_pnl(mode: str) -> dict:
    """Computes realized + live unrealized P&L for the current IST day."""
    clean_mode = mode.strip().upper()
    _ensure_ist_daily_rollover(clean_mode)
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                exchange,
                tradingsymbol,
                product,
                MAX(instrument_token) AS instrument_token,
                SUM(net_qty) AS net_qty,
                MAX(CASE WHEN net_qty != 0 THEN avg_price ELSE 0 END) AS avg_price,
                SUM(realized_pnl) AS realized_pnl
            FROM positions
            WHERE mode = ?
            GROUP BY exchange, tradingsymbol, product
            """,
            (clean_mode,),
        ).fetchall()

    realized_total = 0.0
    unrealized_total = 0.0
    open_count = 0

    for r in rows:
        net_qty = int(r["net_qty"])
        avg_price = float(r["avg_price"])
        realized_total += float(r["realized_pnl"])

        if net_qty != 0:
            open_count += 1
            tick = market_data.get_tick(int(r["instrument_token"]))
            ltp = float(tick["ltp"]) if tick and tick.get("ltp") else avg_price
            unrealized_total += (ltp - avg_price) * net_qty

    total_pnl = round(realized_total + unrealized_total, 2)
    return {
        "mode": clean_mode,
        "realized_pnl": round(realized_total, 2),
        "unrealized_pnl": round(unrealized_total, 2),
        "total_pnl": total_pnl,
        "open_positions": open_count,
    }


def reset_kill_switch(mode: str | None = None) -> dict:
    active_mode = _resolve_mode(mode)
    prefix = "live" if active_mode == "LIVE" else "paper"
    updated = update_risk_limits(
        {
            f"{prefix}_kill_switch_active": False,
            f"{prefix}_kill_switch_reason": "",
        },
        mode=active_mode,
    )
    log_audit_event("KILL_SWITCH_RESET", f"Kill switch manually reset for {active_mode}; trading re-enabled.", severity="WARN")
    return updated


def _delayed_post_kill_switch_reconcile(delay_seconds: float = 2.5) -> None:
    """Runs a post-kill-switch broker reconciliation after 2.5s to catch any race fills."""
    try:
        time.sleep(delay_seconds)
        from reconciler import reconcile_broker_state
        reconcile_broker_state(force_audit_log=True)
    except Exception:
        pass


def trigger_kill_switch(reason: str = "Manual emergency kill switch triggered", flatten: bool = True) -> dict:
    """
    Halts all trading immediately, cancels open LIVE orders, reconciles broker
    positions, and optionally flattens all open positions in the active mode.
    """
    from oms import OrderRequest, place_order
    from reconciler import reconcile_broker_state

    mode = _resolve_mode()
    prefix = "live" if mode == "LIVE" else "paper"
    update_risk_limits(
        {
            f"{prefix}_kill_switch_active": True,
            f"{prefix}_kill_switch_reason": reason,
        },
        mode=mode,
    )

    log_audit_event(
        "KILL_SWITCH_TRIGGERED",
        f"KILL SWITCH ACTIVATED ({mode}): {reason}",
        severity="ERROR",
    )
    alert_service.notify_async(
        event_type="KILL_SWITCH",
        title="EMERGENCY KILL SWITCH ACTIVATED",
        message=f"[{mode}] Reason: {reason}\nAll automated strategies paused and open orders cancelled.",
        severity="CRITICAL",
    )

    from strategy_engine import strategy_engine
    paused_strategies = strategy_engine.pause_all(reason=f"Kill Switch: {reason}")

    cancelled_orders = []
    flattened_positions = []
    errors = []

    if not flatten:
        return {
            "status": "halted",
            "mode": mode,
            "reason": reason,
            "paused_strategies": paused_strategies,
            "cancelled_orders": cancelled_orders,
            "flattened_positions": flattened_positions,
            "errors": errors,
        }

    open_positions: list[dict] = []

    if mode == "LIVE":
        # 1. Cancel open broker orders first and record only confirmed cancellations
        try:
            kite = get_kite_client()
            for bo in kite.orders():
                if str(bo.get("status", "")).upper() in ("OPEN", "TRIGGER PENDING", "VALIDATION PENDING"):
                    oid = str(bo["order_id"])
                    try:
                        kite.cancel_order(variety=bo.get("variety", kite.VARIETY_REGULAR), order_id=oid)
                        cancelled_orders.append(oid)
                    except Exception as exc:
                        errors.append(f"Cancel {oid} failed: {exc}")
        except Exception as exc:
            errors.append(f"Broker open order fetch failed: {exc}")

        # 2. Mark ONLY confirmed-cancelled broker orders as CANCELLED locally;
        # leave unconfirmed/in-flight orders untouched so late fills still reconcile.
        if cancelled_orders:
            with db_session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                placeholders = ",".join("?" for _ in cancelled_orders)
                conn.execute(
                    f"""
                    UPDATE orders
                    SET status = 'CANCELLED', status_message = 'Cancelled by Kill Switch', updated_at = ?
                    WHERE mode = 'LIVE'
                      AND broker_order_id IN ({placeholders})
                      AND status IN ('PENDING', 'OPEN', 'TRIGGER PENDING', 'VALIDATION PENDING')
                    """,
                    [utc_now(), *cancelled_orders],
                )

        # 3. Reconcile broker orders/positions so any race fills are synced to local DB
        try:
            reconcile_broker_state(force_audit_log=False)
        except Exception as exc:
            errors.append(f"Pre-flatten reconcile failed: {exc}")

        # 4. Query live broker net positions directly so nothing is missed
        try:
            kite = get_kite_client()
            for bp in kite.positions().get("net", []):
                qty = int(bp.get("quantity") or 0)
                if qty != 0:
                    open_positions.append(
                        {
                            "exchange": bp["exchange"],
                            "tradingsymbol": bp["tradingsymbol"],
                            "product": bp["product"],
                            "net_qty": qty,
                        }
                    )
        except Exception as exc:
            errors.append(f"Broker position fetch failed (falling back to local DB): {exc}")
            with db_session() as conn:
                rows = conn.execute(
                    """
                    SELECT exchange, tradingsymbol, product, SUM(net_qty) AS net_qty
                    FROM positions
                    WHERE mode = 'LIVE'
                    GROUP BY exchange, tradingsymbol, product
                    HAVING SUM(net_qty) != 0
                    """
                ).fetchall()
                open_positions = [dict(r) for r in rows]
    else:
        # PAPER mode: cancel local pending orders and read consolidated PAPER positions
        with db_session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE orders
                SET status = 'CANCELLED', status_message = 'Cancelled by Kill Switch', updated_at = ?
                WHERE mode = 'PAPER' AND status IN ('PENDING', 'OPEN', 'TRIGGER PENDING', 'VALIDATION PENDING')
                """,
                (utc_now(),),
            )
            rows = conn.execute(
                """
                SELECT exchange, tradingsymbol, product, SUM(net_qty) AS net_qty
                FROM positions
                WHERE mode = 'PAPER'
                GROUP BY exchange, tradingsymbol, product
                HAVING SUM(net_qty) != 0
                """
            ).fetchall()
            open_positions = [dict(r) for r in rows]

    limits = get_risk_limits(mode=mode)
    flatten_options = bool(limits.get("flatten_options_on_kill_switch", False))
    skipped_options = []

    # 5. Flatten every open position via bypass_risk=True
    for pos in open_positions:
        net_qty = int(pos["net_qty"])
        if net_qty == 0:
            continue

        sym = str(pos["tradingsymbol"] or "").upper()
        is_option = str(pos["exchange"] or "").upper() == "NFO" and (
            sym.endswith("CE") or sym.endswith("PE")
        )
        if is_option and not flatten_options:
            skipped_options.append({"tradingsymbol": sym, "net_qty": net_qty})
            continue

        exit_side = "SELL" if net_qty > 0 else "BUY"
        exit_qty = abs(net_qty)
        try:
            res = place_order(
                OrderRequest(
                    strategy_id="KILL_SWITCH",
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
            flattened_positions.append(
                {
                    "tradingsymbol": pos["tradingsymbol"],
                    "side": exit_side,
                    "quantity": exit_qty,
                    "status": res.get("status"),
                }
            )
        except Exception as exc:
            errors.append(f"Flatten {pos['tradingsymbol']} failed: {exc}")

    if skipped_options:
        log_audit_event(
            "KILL_SWITCH_OPTIONS_SKIPPED",
            f"[{mode}] Skipped flattening {len(skipped_options)} option position(s): {[o['tradingsymbol'] for o in skipped_options]}",
            severity="WARN",
        )

    if mode == "LIVE":
        threading.Thread(
            target=_delayed_post_kill_switch_reconcile,
            args=(2.5,),
            daemon=True,
            name="kill-switch-reconcile",
        ).start()

    return {
        "status": "halted_and_flattened",
        "mode": mode,
        "reason": reason,
        "paused_strategies": paused_strategies,
        "cancelled_orders": cancelled_orders,
        "flattened_positions": flattened_positions,
        "skipped_options": skipped_options,
        "errors": errors,
    }



def check_daily_loss_guardrail(flatten: bool = True) -> dict | None:
    """
    Continuously evaluates live + realized daily P&L against max_daily_loss.
    If breached and kill switch is not yet active, triggers full kill switch
    (pauses all strategies, cancels open orders, and flattens open positions).
    """
    from oms import get_trading_mode

    mode = get_trading_mode()
    limits = get_risk_limits(mode=mode)
    if limits.get("kill_switch_active"):
        return None

    max_loss = float(limits.get("max_daily_loss", 10000.0))
    if max_loss <= 0:
        return None

    pnl_stats = compute_daily_pnl(mode)

    if pnl_stats["total_pnl"] <= -abs(max_loss):
        reason = (
            f"Auto Kill Switch: Max Daily Loss breached in {mode} "
            f"(₹{pnl_stats['total_pnl']:,.2f} <= -₹{abs(max_loss):,.2f})"
        )
        return trigger_kill_switch(reason=reason, flatten=flatten)

    return None


def validate_order_risk(
    *,
    mode: str,
    strategy_id: str,
    exchange: str,
    tradingsymbol: str,
    instrument_token: int,
    transaction_type: str,
    product: str,
    quantity: int,
    price: float,
    last_price: float = 0.0,
) -> None:
    """
    Runs pre-trade risk checks. Raises ValueError if any risk rule is breached.
    Risk-reducing orders (closing an existing position) bypass entry caps unless
    the Kill Switch is active.
    """
    active_mode = _resolve_mode(mode)
    limits = get_risk_limits(mode=active_mode)

    if limits.get("kill_switch_active"):
        raise ValueError(
            f"Risk Blocked: {active_mode} Kill Switch is ACTIVE ({limits.get('kill_switch_reason') or 'reset required'})."
        )

    # Check Max Daily Loss (auto-trips Kill Switch if breached)
    pnl_stats = compute_daily_pnl(active_mode)
    max_loss = float(limits.get("max_daily_loss", 10000.0))
    if max_loss > 0 and pnl_stats["total_pnl"] <= -abs(max_loss):
        reason = f"Max Daily Loss breached in {active_mode}: ₹{pnl_stats['total_pnl']:.2f} <= -₹{abs(max_loss):.2f}"
        prefix = "live" if active_mode == "LIVE" else "paper"
        update_risk_limits(
            {
                f"{prefix}_kill_switch_active": True,
                f"{prefix}_kill_switch_reason": reason,
            },
            mode=active_mode,
        )
        log_audit_event("RISK_DAILY_LOSS_BREACH", reason, severity="ERROR")
        from strategy_engine import strategy_engine
        strategy_engine.pause_all(reason=reason)
        raise ValueError(f"Risk Blocked: {reason}")

    # Exchange & Symbol allowlists
    allowed_exchanges = limits.get("allowed_exchanges") or []
    if allowed_exchanges and exchange not in allowed_exchanges:
        raise ValueError(f"Risk Blocked: Exchange {exchange} is not in allowed list {allowed_exchanges}.")

    symbol_allowlist = limits.get("symbol_allowlist") or []
    if symbol_allowlist and tradingsymbol not in symbol_allowlist:
        raise ValueError(f"Risk Blocked: Symbol {tradingsymbol} is not in symbol allowlist.")

    # Quantity cap
    max_qty = int(limits.get("max_order_quantity", 1800))
    if max_qty > 0 and quantity > max_qty:
        raise ValueError(f"Risk Blocked: Order quantity {quantity} exceeds max limit {max_qty}.")

    # Determine if this order reduces an existing open position (aggregated across any legacy rows)
    signed_qty = quantity if transaction_type == "BUY" else -quantity
    with db_session() as conn:
        existing_pos = conn.execute(
            """
            SELECT COALESCE(SUM(net_qty), 0) AS net_qty FROM positions
            WHERE mode = ? AND exchange = ? AND tradingsymbol = ? AND product = ?
            """,
            (active_mode, exchange, tradingsymbol, product),
        ).fetchone()

    current_qty = int(existing_pos["net_qty"]) if existing_pos else 0
    is_reducing = (
        current_qty != 0
        and ((current_qty > 0 and signed_qty < 0) or (current_qty < 0 and signed_qty > 0))
        and abs(signed_qty) <= abs(current_qty)
    )

    if is_reducing:
        return  # Always allow exits/reductions when kill switch isn't tripped

    # Max open positions check (only applies when opening a brand-new position)
    max_pos = int(limits.get("max_open_positions", 10))
    if current_qty == 0 and max_pos > 0 and pnl_stats["open_positions"] >= max_pos:
        raise ValueError(
            f"Risk Blocked: Max open positions ({max_pos}) reached in {active_mode} mode."
        )

    # Max notional order value check
    tick = market_data.get_tick(instrument_token)
    ref_price = (
        float(price)
        if price and price > 0
        else (float(tick["ltp"]) if tick and tick.get("ltp") else float(last_price or 0.0))
    )
    max_val = float(limits.get("max_order_value", 500000.0))
    if max_val > 0 and ref_price > 0 and (ref_price * quantity) > max_val:
        raise ValueError(
            f"Risk Blocked: Order value ₹{ref_price * quantity:,.2f} exceeds max limit ₹{max_val:,.2f}."
        )
