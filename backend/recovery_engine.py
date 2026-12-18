import json
import threading
from datetime import datetime, timezone, timedelta
from database import db_session, log_audit_event, utc_now
from oms import get_trading_mode
from reconciler import reconcile_broker_state
from strategy_engine import strategy_engine
from risk_engine import get_risk_limits
from alert_service import alert_service


class RecoveryEngine:
    """
    Phase 4A: Crash Recovery & State Reconciliation Engine.
    - Detects unclean container/process restarts from audit_events.
    - Reconciles LIVE broker orders/positions FIRST so timed-out orders are recovered by tag.
    - Cleans up truly orphaned PENDING orders and verifies local SQLite ledger integrity.
    - Halts automated strategies if critical LIVE drift exists.
    - Persists structured recovery snapshots in recovery_logs.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._last_report: dict | None = None

    def _detect_unclean_shutdown(self) -> bool:
        """
        Checks the latest SYSTEM_STARTUP vs SYSTEM_SHUTDOWN in audit_events.
        Called right before logging the current boot's SYSTEM_STARTUP.
        """
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT event_type FROM audit_events
                WHERE event_type IN ('SYSTEM_STARTUP', 'SYSTEM_SHUTDOWN')
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        if not row:
            return False
        return row["event_type"] == "SYSTEM_STARTUP"

    def _cleanup_stale_orders(self, max_age_minutes: int = 15, broker_reachable: bool = False) -> int:
        """
        Marks any stuck PENDING orders older than max_age_minutes as REJECTED/EXPIRED
        so crashed pre-submission rows never block idempotency or dashboards.
        In LIVE mode, only cleans up PENDING orders if broker reconciliation succeeded
        (meaning the order was confirmed absent from the broker orderbook).
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
        with db_session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if broker_reachable:
                stale = conn.execute(
                    """
                    SELECT client_order_id FROM orders
                    WHERE status = 'PENDING' AND created_at < ?
                    """,
                    (cutoff,),
                ).fetchall()
                if not stale:
                    return 0
                conn.execute(
                    """
                    UPDATE orders
                    SET status = 'REJECTED',
                        status_message = 'Cleaned up stale PENDING order during crash recovery',
                        updated_at = ?
                    WHERE status = 'PENDING' AND created_at < ?
                    """,
                    (utc_now(), cutoff),
                )
                return len(stale)
            else:
                # If broker could not be reached, only clean up PAPER orders so LIVE
                # tag-recovery can still reconcile when the session reconnects.
                stale = conn.execute(
                    """
                    SELECT client_order_id FROM orders
                    WHERE mode = 'PAPER' AND status = 'PENDING' AND created_at < ?
                    """,
                    (cutoff,),
                ).fetchall()
                if not stale:
                    return 0
                conn.execute(
                    """
                    UPDATE orders
                    SET status = 'REJECTED',
                        status_message = 'Cleaned up stale PAPER PENDING order during crash recovery',
                        updated_at = ?
                    WHERE mode = 'PAPER' AND status = 'PENDING' AND created_at < ?
                    """,
                    (utc_now(), cutoff),
                )
                return len(stale)

    def _verify_paper_ledger(self) -> list[dict]:
        """
        Audits PAPER positions against COMPLETE PAPER orders to detect any ledger drift.
        """
        drifts = []
        with db_session() as conn:
            order_rows = conn.execute(
                """
                SELECT exchange, tradingsymbol, product,
                       SUM(CASE WHEN transaction_type = 'BUY' THEN filled_qty ELSE -filled_qty END) AS expected_qty
                FROM orders
                WHERE mode = 'PAPER' AND status = 'COMPLETE'
                GROUP BY exchange, tradingsymbol, product
                """
            ).fetchall()

            pos_rows = conn.execute(
                """
                SELECT exchange, tradingsymbol, product, SUM(net_qty) AS actual_qty
                FROM positions
                WHERE mode = 'PAPER'
                GROUP BY exchange, tradingsymbol, product
                """
            ).fetchall()

        expected_map = {
            (r["exchange"], r["tradingsymbol"], r["product"]): int(r["expected_qty"] or 0)
            for r in order_rows
        }
        actual_map = {
            (r["exchange"], r["tradingsymbol"], r["product"]): int(r["actual_qty"] or 0)
            for r in pos_rows
        }

        all_keys = set(expected_map.keys()) | set(actual_map.keys())
        for key in sorted(all_keys):
            exp = expected_map.get(key, 0)
            act = actual_map.get(key, 0)
            if exp != act:
                drifts.append(
                    {
                        "mode": "PAPER",
                        "exchange": key[0],
                        "tradingsymbol": key[1],
                        "product": key[2],
                        "expected_qty": exp,
                        "actual_qty": act,
                        "diff": act - exp,
                    }
                )
        return drifts

    def run_recovery(self, trigger_type: str = "MANUAL", halt_on_drift: bool = True) -> dict:
        """
        Executes a full state verification and broker reconciliation pass.
        """
        with self._lock:
            unclean = self._detect_unclean_shutdown() if trigger_type == "BOOT" else False
            mode = get_trading_mode()

            broker_sync = {"status": "skipped", "position_mismatches": []}
            live_drifts = []
            broker_reachable = False

            # 1. Reconcile with Zerodha FIRST so timed-out LIVE PENDING orders are
            # matched by tag and filled before any stale order cleanup runs.
            try:
                res = reconcile_broker_state(force_audit_log=True)
                broker_sync = res or {"status": "ok"}
                broker_reachable = True
                raw_drifts = (
                    broker_sync.get("position_mismatches")
                    or broker_sync.get("position_drifts")
                    or broker_sync.get("mismatches")
                    or broker_sync.get("drifts")
                    or []
                )
                if isinstance(raw_drifts, list):
                    live_drifts = raw_drifts
            except Exception as exc:
                broker_sync = {"status": "unavailable", "reason": str(exc)}

            # 2. Clean up truly orphaned PENDING orders after broker check
            stale_cleaned = self._cleanup_stale_orders(broker_reachable=broker_reachable)

            # 3. Verify local PAPER ledger
            paper_drifts = self._verify_paper_ledger()

            total_drifts = len(paper_drifts) + len(live_drifts)
            halted_strategies: list[str] = []

            # Safety guard: If LIVE mode has broker-vs-local drift, pause automated strategies
            if halt_on_drift and mode == "LIVE" and len(live_drifts) > 0:
                halted_strategies = strategy_engine.pause_all(
                    reason=f"Crash recovery detected {len(live_drifts)} LIVE position drift(s)"
                )

            if total_drifts > 0:
                status = "DRIFT_DETECTED"
            elif broker_sync.get("status") == "unavailable" and mode == "LIVE":
                status = "BROKER_OFFLINE"
            else:
                status = "HEALTHY"

            summary_parts = [f"Mode={mode}", f"Status={status}"]
            if unclean:
                summary_parts.append("Unclean previous shutdown detected")
            if stale_cleaned:
                summary_parts.append(f"Cleaned {stale_cleaned} stale order(s)")
            if total_drifts:
                summary_parts.append(f"{total_drifts} position drift(s) found")
            if halted_strategies:
                summary_parts.append(f"Paused {len(halted_strategies)} strategy(ies)")
            summary = " | ".join(summary_parts)

            details = {
                "unclean_shutdown": unclean,
                "stale_orders_cleaned": stale_cleaned,
                "paper_drifts": paper_drifts,
                "live_drifts": live_drifts,
                "broker_sync": broker_sync,
                "halted_strategies": halted_strategies,
                "kill_switch_active": bool(get_risk_limits(mode=mode).get("kill_switch_active")),
            }

            now = utc_now()
            with db_session() as conn:
                conn.execute(
                    """
                    INSERT INTO recovery_logs (
                        trigger_type, unclean_shutdown, trading_mode, status,
                        stale_orders_cleaned, drift_count, strategies_halted,
                        summary, details_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trigger_type,
                        1 if unclean else 0,
                        mode,
                        status,
                        stale_cleaned,
                        total_drifts,
                        len(halted_strategies),
                        summary,
                        json.dumps(details),
                        now,
                    ),
                )

            severity = "WARN" if (unclean or total_drifts > 0) else "INFO"
            log_audit_event("RECOVERY_CHECK", summary, severity=severity)
            if unclean or total_drifts > 0 or status == "BROKER_OFFLINE":
                alert_service.notify_async(
                    event_type="RECOVERY_DRIFT",
                    title=f"Recovery Alert: {status}",
                    message=summary,
                    severity="CRITICAL" if total_drifts > 0 else "WARN",
                )
            report = {
                "trigger_type": trigger_type,
                "unclean_shutdown": unclean,
                "trading_mode": mode,
                "status": status,
                "stale_orders_cleaned": stale_cleaned,
                "drift_count": total_drifts,
                "halted_strategies": halted_strategies,
                "summary": summary,
                "details": details,
                "checked_at": now,
            }
            self._last_report = report
            return report

    def status(self) -> dict:
        if self._last_report:
            return self._last_report
        logs = self.list_logs(limit=1)
        if logs:
            return logs[0]
        return {"status": "NOT_RUN", "summary": "No recovery check executed yet."}

    def list_logs(self, limit: int = 20) -> list[dict]:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT * FROM recovery_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except Exception:
                item["details"] = {}
            out.append(item)
        return out


recovery_engine = RecoveryEngine()
