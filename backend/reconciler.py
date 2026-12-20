import asyncio
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from auth_service import get_kite_client
from database import db_session, log_audit_event, utc_now
from instrument_master import lookup_instrument
from market_data import market_data
from oms import _apply_fill_to_position

IST = ZoneInfo("Asia/Kolkata")
SOD_WINDOW = (time(9, 0), time(9, 16))     # Start of Day (IST)
EOD_WINDOW = (time(15, 25), time(15, 35))  # End of Day (IST)

_last_logged_warn_slot: tuple[str, str] | None = None


def _current_warn_slot(now_ist: datetime) -> tuple[str, str] | None:
    """Returns (YYYY-MM-DD, 'SOD'|'EOD') if within SOD or EOD windows on a weekday."""
    if now_ist.weekday() >= 5:  # Skip Saturday/Sunday
        return None
    t = now_ist.time()
    today_str = now_ist.strftime("%Y-%m-%d")
    if SOD_WINDOW[0] <= t <= SOD_WINDOW[1]:
        return (today_str, "SOD")
    if EOD_WINDOW[0] <= t <= EOD_WINDOW[1]:
        return (today_str, "EOD")
    return None


def reconcile_broker_state(force_audit_log: bool = True) -> dict:
    """Reconciles LIVE orders and positions safely under live API latency."""
    global _last_logged_warn_slot

    # 1. Complete ALL slow network calls BEFORE opening a SQLite write transaction
    kite = get_kite_client()
    broker_orders = kite.orders()
    broker_net_positions = kite.positions().get("net", [])
    broker_order_map = {str(o["order_id"]): o for o in broker_orders}
    broker_tag_map = {str(o.get("tag")): o for o in broker_orders if o.get("tag")}

    updated_orders = 0
    untracked_orders = 0
    position_mismatches = []
    tokens_to_subscribe = set()

    # 2. Open SQLite transaction ONLY after network responses have arrived
    with db_session() as conn:
        # BEGIN IMMEDIATE acquires a write lock immediately so WebSocket postbacks
        # wait cleanly instead of colliding mid-transaction
        conn.execute("BEGIN IMMEDIATE")

        # Include PENDING orders even if broker_order_id is NULL (e.g. REST timeout after reaching broker)
        # Also include REJECTED orders carrying a tag in case a timeout was previously misclassified
        local_orders = conn.execute(
            """
            SELECT * FROM orders
            WHERE mode = 'LIVE'
              AND (
                  status IN ('PENDING', 'OPEN', 'TRIGGER PENDING', 'VALIDATION PENDING')
                  OR (status = 'REJECTED' AND broker_order_id IS NULL AND status_message LIKE 'tag:%')
              )
            """
        ).fetchall()

        for row in local_orders:
            b_id = str(row["broker_order_id"] or "")
            b_ord = broker_order_map.get(b_id) if b_id else None

            # Match timed-out or unlinked orders by their deterministic 20-char Kite tag
            if not b_ord:
                kite_tag = str(row["client_order_id"]).replace("-", "")[:20]
                b_ord = broker_tag_map.get(kite_tag)
                if b_ord:
                    b_id = str(b_ord["order_id"])
                    conn.execute(
                        "UPDATE orders SET broker_order_id = ? WHERE client_order_id = ?",
                        (b_id, row["client_order_id"]),
                    )

            if not b_ord:
                continue

            b_status = str(b_ord.get("status") or "").upper()
            b_filled = int(b_ord.get("filled_quantity") or 0)
            b_avg = float(b_ord.get("average_price") or 0.0)
            b_msg = str(b_ord.get("status_message") or "")
            prev_filled = int(row["filled_qty"])

            # Ignore stale HTTP snapshots if WebSocket already recorded MORE fills
            if b_filled < prev_filled:
                continue

            # Never downgrade a terminal local status back to OPEN if filled_qty is unchanged
            if b_filled == prev_filled and row["status"] in ("COMPLETE", "CANCELLED") and b_status != row["status"]:
                continue

            delta_filled = b_filled - prev_filled

            if b_status != row["status"] or delta_filled > 0:
                cur = conn.execute(
                    """
                    UPDATE orders
                    SET status = ?, filled_qty = ?, average_price = ?, status_message = ?, updated_at = ?
                    WHERE client_order_id = ? AND filled_qty = ?
                    """,
                    (b_status, b_filled, b_avg, b_msg, utc_now(), row["client_order_id"], prev_filled),
                )
                if cur.rowcount == 0:
                    continue  # WebSocket postback updated this row just before our lock

                updated_orders += 1

                if delta_filled > 0 and b_avg > 0:
                    _apply_fill_to_position(
                        conn=conn,
                        mode="LIVE",
                        strategy_id=row["strategy_id"],
                        exchange=row["exchange"],
                        tradingsymbol=row["tradingsymbol"],
                        instrument_token=int(row["instrument_token"]),
                        product=row["product"],
                        transaction_type=row["transaction_type"],
                        fill_qty=delta_filled,
                        fill_price=b_avg,
                    )

        # 3. Check external orders & compare net positions inside the SAME locked snapshot
        known_broker_ids = {
            r["broker_order_id"]
            for r in conn.execute(
                "SELECT broker_order_id FROM orders WHERE mode = 'LIVE' AND broker_order_id IS NOT NULL"
            ).fetchall()
        }
        for b_id in broker_order_map:
            if b_id not in known_broker_ids:
                untracked_orders += 1

        local_pos_rows = conn.execute(
            """
            SELECT exchange, tradingsymbol, product, SUM(net_qty) AS total_qty
            FROM positions
            WHERE mode = 'LIVE'
            GROUP BY exchange, tradingsymbol, product
            """
        ).fetchall()
        local_pos_map = {
            (r["exchange"], r["tradingsymbol"], r["product"]): int(r["total_qty"] or 0)
            for r in local_pos_rows
        }

        paper_tokens = conn.execute(
            "SELECT DISTINCT instrument_token FROM positions WHERE mode = 'PAPER' AND net_qty != 0"
        ).fetchall()
        for pt in paper_tokens:
            tokens_to_subscribe.add(int(pt["instrument_token"]))

    for bp in broker_net_positions:
        key = (bp["exchange"], bp["tradingsymbol"], bp["product"])
        broker_qty = int(bp.get("quantity") or 0)
        local_qty = local_pos_map.get(key, 0)
        if broker_qty != 0:
            tokens_to_subscribe.add(int(bp["instrument_token"]))
        if broker_qty != local_qty:
            position_mismatches.append(
                {
                    "exchange": bp["exchange"],
                    "tradingsymbol": bp["tradingsymbol"],
                    "product": bp["product"],
                    "broker_qty": broker_qty,
                    "local_qty": local_qty,
                }
            )

    if tokens_to_subscribe:
        market_data.subscribe(list(tokens_to_subscribe))

    summary = {
        "reconciled_at": utc_now(),
        "updated_orders": updated_orders,
        "untracked_broker_orders": untracked_orders,
        "position_mismatches": position_mismatches,
        "is_clean": len(position_mismatches) == 0 and untracked_orders == 0,
    }

    if not summary["is_clean"]:
        should_log = force_audit_log
        if not force_audit_log:
            slot = _current_warn_slot(datetime.now(IST))
            if slot is not None and slot != _last_logged_warn_slot:
                _last_logged_warn_slot = slot
                should_log = True

        if should_log:
            log_audit_event(
                "RECONCILE_MISMATCH",
                f"Reconciliation flagged {len(position_mismatches)} position mismatch(es) and {untracked_orders} external order(s).",
                severity="WARN",
            )

    return summary


async def periodic_reconciler_loop(interval_seconds: int = 60):
    """Background asyncio task that reconciles broker state every 60 seconds, logging warnings only at SOD & EOD."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await asyncio.to_thread(reconcile_broker_state, False)
        except Exception:
            # Session might be logged out or market closed; retry on next tick
            pass


def import_broker_positions() -> dict:
    """
    Imports/syncs Zerodha net positions into local SQLite LIVE positions
    under strategy_id='EXTERNAL' so manual/external positions are tracked
    in the UI, included in AutoHedger delta calculations, and stop
    triggering RECONCILE_MISMATCH warnings.
    """
    kite = get_kite_client()
    net_positions = kite.positions().get("net", [])
    now = datetime.now(timezone.utc).isoformat()

    imported_count = 0
    tokens_to_sub = []

    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for bp in net_positions:
            exchange = bp.get("exchange", "")
            symbol = bp.get("tradingsymbol", "")
            product = bp.get("product", "NRML")
            broker_qty = int(bp.get("quantity", 0))
            avg_price = float(bp.get("average_price", 0.0))
            realized = float(bp.get("realised", 0.0))
            unrealized = float(bp.get("unrealised", 0.0))

            if broker_qty == 0 and realized == 0:
                continue

            token = int(bp.get("instrument_token") or 0)
            if not token:
                inst = lookup_instrument(exchange, symbol)
                if inst:
                    token = int(inst["instrument_token"])

            if token:
                tokens_to_sub.append(token)

            existing = conn.execute(
                """
                SELECT id FROM positions
                WHERE mode = 'LIVE' AND exchange = ? AND tradingsymbol = ? AND product = ?
                """,
                (exchange, symbol, product),
            ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE positions
                    SET net_qty = ?, avg_price = ?, realized_pnl = ?, unrealized_pnl = ?,
                        instrument_token = COALESCE(NULLIF(?, 0), instrument_token),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (broker_qty, avg_price, realized, unrealized, token, now, existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO positions (
                        mode, strategy_id, exchange, tradingsymbol, instrument_token,
                        product, net_qty, avg_price, realized_pnl, unrealized_pnl, updated_at
                    ) VALUES ('LIVE', 'EXTERNAL', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        exchange,
                        symbol,
                        token,
                        product,
                        broker_qty,
                        avg_price,
                        realized,
                        unrealized,
                        now,
                    ),
                )
            imported_count += 1

    if tokens_to_sub:
        market_data.subscribe(tokens_to_sub)

    log_audit_event(
        "POSITIONS_IMPORTED",
        f"Imported/synced {imported_count} broker LIVE position(s) into local OMS.",
        severity="INFO",
    )

    return {
        "status": "imported",
        "imported_count": imported_count,
        "reconcile": reconcile_broker_state(),
    }
