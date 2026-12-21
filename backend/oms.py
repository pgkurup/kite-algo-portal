import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from pydantic import BaseModel, Field
from config import DEFAULT_TRADING_MODE
from database import db_session, log_audit_event, utc_now
from auth_service import get_kite_client
from instrument_master import lookup_instrument
from market_data import market_data
from risk_engine import validate_order_risk
from alert_service import alert_service

IST = ZoneInfo("Asia/Kolkata")

_unmatched_postbacks_lock = threading.Lock()
_unmatched_postbacks: dict[str, list[tuple[float, dict]]] = {}


def _buffer_unmatched_postback(broker_id: str, data: dict) -> None:
    now = time.monotonic()
    with _unmatched_postbacks_lock:
        for k in list(_unmatched_postbacks.keys()):
            _unmatched_postbacks[k] = [
                (ts, d) for ts, d in _unmatched_postbacks[k] if now - ts < 30.0
            ]
            if not _unmatched_postbacks[k]:
                del _unmatched_postbacks[k]
        _unmatched_postbacks.setdefault(broker_id, []).append((now, data))


def _drain_buffered_postbacks(broker_id: str) -> list[dict]:
    with _unmatched_postbacks_lock:
        items = _unmatched_postbacks.pop(broker_id, [])
    return [d for _, d in items]


class OrderRequest(BaseModel):
    client_order_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    strategy_id: str = "MANUAL"
    exchange: str
    tradingsymbol: str
    transaction_type: str  # BUY | SELL
    quantity: int
    order_type: str = "MARKET"  # MARKET | LIMIT | SL | SL-M
    product: str = "MIS"  # MIS | NRML | CNC
    price: float = 0.0
    trigger_price: float = 0.0
    mode: str | None = None  # Defaults to active trading mode


def get_trading_mode() -> str:
    with db_session() as conn:
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = 'trading_mode'"
        ).fetchone()
    return row["value"] if row else DEFAULT_TRADING_MODE


def set_trading_mode(mode: str) -> str:
    clean = mode.strip().upper()
    if clean not in ("PAPER", "MOCK", "LIVE"):
        raise ValueError("Trading mode must be PAPER, MOCK, or LIVE.")
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO system_state (key, value, updated_at)
            VALUES ('trading_mode', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (clean, utc_now()),
        )
    log_audit_event("MODE_CHANGE", f"Trading mode switched to {clean}.", severity="WARN")
    return clean


def _apply_fill_to_position(
    conn,
    mode: str,
    strategy_id: str,
    exchange: str,
    tradingsymbol: str,
    instrument_token: int,
    product: str,
    transaction_type: str,
    fill_qty: int,
    fill_price: float,
):
    """Updates net_qty, weighted avg_price, and realized_pnl on fill across all strategies."""
    signed_qty = fill_qty if transaction_type == "BUY" else -fill_qty
    now = utc_now()

    rows = conn.execute(
        """
        SELECT * FROM positions
        WHERE mode = ? AND exchange = ? AND tradingsymbol = ? AND product = ?
        ORDER BY id ASC
        """,
        (mode, exchange, tradingsymbol, product),
    ).fetchall()

    if not rows:
        conn.execute(
            """
            INSERT INTO positions (
                mode, strategy_id, exchange, tradingsymbol, instrument_token,
                product, net_qty, avg_price, realized_pnl, unrealized_pnl, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, ?)
            """,
            (
                mode,
                strategy_id,
                exchange,
                tradingsymbol,
                instrument_token,
                product,
                signed_qty,
                fill_price,
                now,
            ),
        )
        return

    # Consolidate if legacy duplicate rows exist for the same contract/product
    primary = dict(rows[0])
    old_qty = sum(int(r["net_qty"]) for r in rows)
    realized = sum(float(r["realized_pnl"]) for r in rows)
    old_avg = float(primary["avg_price"])

    if len(rows) > 1:
        extra_ids = [r["id"] for r in rows[1:]]
        conn.execute(
            f"DELETE FROM positions WHERE id IN ({','.join('?' for _ in extra_ids)})",
            extra_ids,
        )

    new_qty = old_qty + signed_qty

    if old_qty == 0 or (old_qty > 0 and signed_qty > 0) or (old_qty < 0 and signed_qty < 0):
        total_cost = abs(old_qty) * old_avg + abs(signed_qty) * fill_price
        new_avg = total_cost / abs(new_qty) if new_qty != 0 else 0.0
    else:
        closed_qty = min(abs(old_qty), abs(signed_qty))
        pnl_per_unit = (fill_price - old_avg) if old_qty > 0 else (old_avg - fill_price)
        realized += closed_qty * pnl_per_unit
        if new_qty == 0:
            new_avg = 0.0
        elif (old_qty > 0 and new_qty < 0) or (old_qty < 0 and new_qty > 0):
            new_avg = fill_price
        else:
            new_avg = old_avg

    conn.execute(
        """
        UPDATE positions
        SET net_qty = ?, avg_price = ?, realized_pnl = ?, updated_at = ?
        WHERE id = ?
        """,
        (new_qty, new_avg, realized, now, primary["id"]),
    )


def place_order(req: OrderRequest, bypass_risk: bool = False) -> dict:
    """Idempotently validates, persists, and routes an order in PAPER or LIVE mode."""
    with db_session() as conn:
        existing = conn.execute(
            "SELECT * FROM orders WHERE client_order_id = ?",
            (req.client_order_id,),
        ).fetchone()
        if existing:
            return {**dict(existing), "idempotent_replay": True}

    exchange = req.exchange.strip().upper()
    symbol = req.tradingsymbol.strip().upper()
    tx_type = req.transaction_type.strip().upper()
    order_type = req.order_type.strip().upper()
    product = req.product.strip().upper()
    mode = (req.mode or get_trading_mode()).strip().upper()

    if tx_type not in ("BUY", "SELL"):
        raise ValueError("transaction_type must be BUY or SELL.")
    if req.quantity <= 0:
        raise ValueError("quantity must be greater than zero.")

    inst = lookup_instrument(exchange, symbol)
    if not inst:
        raise ValueError(f"Instrument {exchange}:{symbol} not found in instrument master.")

    lot_size = int(inst["lot_size"] or 1)
    if req.quantity % lot_size != 0:
        raise ValueError(
            f"Quantity {req.quantity} for {symbol} must be a multiple of lot size {lot_size}."
        )

    token = int(inst["instrument_token"])

    if not bypass_risk:
        validate_order_risk(
            mode=mode,
            strategy_id=req.strategy_id,
            exchange=exchange,
            tradingsymbol=symbol,
            instrument_token=token,
            transaction_type=tx_type,
            product=product,
            quantity=req.quantity,
            price=req.price,
            last_price=float(inst["last_price"] or 0.0),
        )

    market_data.subscribe([token])
    now = utc_now()
    kite_tag = req.client_order_id.replace("-", "")[:20]

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                client_order_id, strategy_id, mode, exchange, tradingsymbol,
                instrument_token, transaction_type, order_type, product,
                quantity, price, trigger_price, status, status_message, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
            """,
            (
                req.client_order_id,
                req.strategy_id,
                mode,
                exchange,
                symbol,
                token,
                tx_type,
                order_type,
                product,
                req.quantity,
                req.price,
                req.trigger_price,
                f"tag:{kite_tag}" if mode in ("LIVE", "MOCK") else "",
                now,
                now,
            ),
        )
        

    # Execute in PAPER or LIVE mode
    if mode == "PAPER":
        tick = market_data.get_tick(token)
        if not tick:
            # Fallback to Kite quote REST call if tick hasn't arrived yet
            kite = get_kite_client()
            q = kite.quote([f"{exchange}:{symbol}"]).get(f"{exchange}:{symbol}", {})
            ltp = float(q.get("last_price") or req.price or inst["last_price"] or 0.0)
            fill_price = ltp
        else:
            fill_price = tick["ask"] if tx_type == "BUY" else tick["bid"]
            if fill_price <= 0:
                fill_price = tick["ltp"]

        if fill_price <= 0:
            raise ValueError(f"Unable to determine paper fill price for {exchange}:{symbol}.")

        broker_id = f"PAPER-{uuid.uuid4().hex[:10].upper()}"
        with db_session() as conn:
            conn.execute(
                """
                UPDATE orders
                SET broker_order_id = ?, status = 'COMPLETE', filled_qty = ?,
                    average_price = ?, status_message = 'Paper simulated fill', updated_at = ?
                WHERE client_order_id = ?
                """,
                (broker_id, req.quantity, fill_price, utc_now(), req.client_order_id),
            )
            _apply_fill_to_position(
                conn=conn,
                mode="PAPER",
                strategy_id=req.strategy_id,
                exchange=exchange,
                tradingsymbol=symbol,
                instrument_token=token,
                product=product,
                transaction_type=tx_type,
                fill_qty=req.quantity,
                fill_price=fill_price,
            )
            row = conn.execute(
                "SELECT * FROM orders WHERE client_order_id = ?", (req.client_order_id,)
            ).fetchone()

        log_audit_event(
            "ORDER_PAPER_FILL",
            f"PAPER {tx_type} {req.quantity} {symbol} @ {fill_price:.2f}",
        )
        alert_service.notify_async(
            event_type="ORDER_EXECUTED",
            title=f"[PAPER] {tx_type} {symbol}",
            message=(
                f"Strategy: {req.strategy_id}\n"
                f"Action: {tx_type} {req.quantity} x {symbol} ({product})\n"
                f"Fill Price: ₹{fill_price:.2f}\n"
                f"Order ID: {broker_id}"
            ),
            severity="INFO",
        )
        return dict(row)

    # LIVE execution via Kite Connect
    try:
        kite = get_kite_client()
        order_kwargs = {
            "variety": kite.VARIETY_REGULAR,
            "exchange": exchange,
            "tradingsymbol": symbol,
            "transaction_type": tx_type,
            "quantity": req.quantity,
            "product": product,
            "order_type": order_type,
            "price": req.price if order_type in ("LIMIT", "SL") else None,
            "trigger_price": req.trigger_price if order_type in ("SL", "SL-M") else None,
            "tag": kite_tag,
        }
        if order_type in ("MARKET", "SL-M"):
            order_kwargs["market_protection"] = -1

        broker_order_id = str(kite.place_order(**order_kwargs))
        with db_session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE orders
                SET broker_order_id = ?, status = 'OPEN', status_message = ?, updated_at = ?
                WHERE client_order_id = ? AND status = 'PENDING'
                """,
                (broker_order_id, f"tag:{kite_tag}", utc_now(), req.client_order_id),
            )

        # Replay any WebSocket postbacks that arrived BEFORE place_order() finished committing broker_order_id
        for buffered_event in _drain_buffered_postbacks(broker_order_id):
            handle_broker_order_update(buffered_event)

        with db_session() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE client_order_id = ?", (req.client_order_id,)
            ).fetchone()

        log_audit_event(
            f"ORDER_{mode}_SENT",
            f"{mode} {tx_type} {req.quantity} {symbol} -> broker_order_id={broker_order_id}",
            severity="WARN",
        )
        alert_service.notify_async(
            event_type="ORDER_EXECUTED",
            title=f"[{mode}] {tx_type} {symbol} Sent",
            message=(
                f"Strategy: {req.strategy_id}\n"
                f"Action: {tx_type} {req.quantity} x {symbol} ({product})\n"
                f"Order Type: {order_type}\n"
                f"Broker Order ID: {broker_order_id}"
            ),
            severity="WARN",
        )
        return dict(row)

    except Exception as exc:
        err_str = str(exc)
        is_network_ambiguous = (
            isinstance(exc, (TimeoutError, ConnectionError, OSError))
            or "timed out" in err_str.lower()
            or "timeout" in err_str.lower()
            or "connection" in err_str.lower()
        )
        fail_status = "PENDING" if is_network_ambiguous else "REJECTED"
        with db_session() as conn:
            conn.execute(
                """
                UPDATE orders
                SET status = ?, status_message = ?, updated_at = ?
                WHERE client_order_id = ? AND status = 'PENDING'
                """,
                (fail_status, f"tag:{kite_tag} | {err_str}", utc_now(), req.client_order_id),
            )
        log_audit_event(
            "ORDER_SUBMIT_UNCERTAIN" if is_network_ambiguous else "ORDER_REJECTED",
            f"{mode} order {'timeout/uncertain' if is_network_ambiguous else 'failed'}: {exc}",
            severity="ERROR",
        )
        alert_service.notify_async(
            event_type="ORDER_EXECUTED",
            title=f"[{mode}] {tx_type} {symbol} {'UNCERTAIN' if is_network_ambiguous else 'FAILED'}",
            message=f"Strategy: {req.strategy_id}\nReason: {exc}",
            severity="ERROR",
        )
        raise


def handle_broker_order_update(data: dict):
    """Processes KiteTicker on_order_update postbacks safely under out-of-order network latency."""
    broker_id = str(data.get("order_id") or "")
    if not broker_id:
        return

    new_status = str(data.get("status") or "").upper()
    filled_qty = int(data.get("filled_quantity") or 0)
    avg_price = float(data.get("average_price") or 0.0)
    status_msg = str(data.get("status_message") or "")

    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM orders WHERE broker_order_id = ?", (broker_id,)
        ).fetchone()
        if not row:
            # REST place_order() may not have written broker_order_id yet; buffer for replay
            _buffer_unmatched_postback(broker_id, data)
            return

        prev_filled = int(row["filled_qty"])
        # Drop delayed/out-of-order packets that report fewer fills than we already recorded
        if filled_qty < prev_filled:
            return

        delta_filled = filled_qty - prev_filled
        # Prevent non-terminal OPEN status from overwriting an already-COMPLETE order when filled_qty is equal
        if filled_qty == prev_filled and row["status"] in ("COMPLETE", "REJECTED", "CANCELLED"):
            return

        cur = conn.execute(
            """
            UPDATE orders
            SET status = ?, filled_qty = ?, average_price = ?, status_message = ?, updated_at = ?
            WHERE broker_order_id = ? AND filled_qty = ?
            """,
            (new_status, filled_qty, avg_price, status_msg, utc_now(), broker_id, prev_filled),
        )
        if cur.rowcount == 0:
            return

        if delta_filled > 0 and avg_price > 0:
            _apply_fill_to_position(
                conn=conn,
                mode=row["mode"],
                strategy_id=row["strategy_id"],
                exchange=row["exchange"],
                tradingsymbol=row["tradingsymbol"],
                instrument_token=int(row["instrument_token"]),
                product=row["product"],
                transaction_type=row["transaction_type"],
                fill_qty=delta_filled,
                fill_price=avg_price,
            )
            alert_service.notify_async(
                event_type="ORDER_EXECUTED",
                title=f"[{row['mode']}] {row['transaction_type']} {row['tradingsymbol']} FILLED",
                message=(
                    f"Strategy: {row['strategy_id']}\n"
                    f"Filled: {delta_filled} (Total {filled_qty}/{row['quantity']}) @ ₹{avg_price:.2f}\n"
                    f"Broker Order ID: {broker_id}"
                ),
                severity="INFO",
            )
        elif new_status in ("REJECTED", "CANCELLED") and row["status"] != new_status:
            alert_service.notify_async(
                event_type="ORDER_EXECUTED",
                title=f"[{row['mode']}] {row['transaction_type']} {row['tradingsymbol']} {new_status}",
                message=f"Strategy: {row['strategy_id']}\nReason: {status_msg or 'N/A'}\nOrder ID: {broker_id}",
                severity="ERROR" if new_status == "REJECTED" else "WARN",
            )


def list_orders(mode: str | None = None, limit: int = 50) -> list[dict]:
    active_mode = (mode or get_trading_mode()).upper()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM orders
            WHERE mode = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (active_mode, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def _is_today_ist(ts_str: str | None, today_ist) -> bool:
    if not ts_str:
        return False
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(IST).date() == today_ist
    except ValueError:
        return False


def list_positions(mode: str | None = None, include_closed: bool = True) -> list[dict]:
    from risk_engine import _ensure_ist_daily_rollover

    active_mode = (mode or get_trading_mode()).upper()
    _ensure_ist_daily_rollover(active_mode)
    today_ist = datetime.now(IST).date()

    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                MIN(id) AS id,
                mode,
                MIN(strategy_id) AS strategy_id,
                exchange,
                tradingsymbol,
                MAX(instrument_token) AS instrument_token,
                product,
                SUM(net_qty) AS net_qty,
                MAX(CASE WHEN net_qty != 0 THEN avg_price ELSE 0 END) AS avg_price,
                SUM(realized_pnl) AS realized_pnl,
                MAX(updated_at) AS updated_at
            FROM positions
            WHERE mode = ?
            GROUP BY mode, exchange, tradingsymbol, product
            ORDER BY updated_at DESC
            """,
            (active_mode,),
        ).fetchall()

    enriched = []
    for r in rows:
        item = dict(r)
        net_qty = int(item["net_qty"] or 0)

        # Hide closed positions unless include_closed=True AND updated today in IST
        if net_qty == 0:
            if not include_closed or not _is_today_ist(item.get("updated_at"), today_ist):
                continue

        tick = market_data.get_tick(int(item["instrument_token"]))
        ltp = tick["ltp"] if tick else float(item["avg_price"] or 0.0)
        avg_price = float(item["avg_price"] or 0.0)
        if net_qty == 0:
            avg_price = 0.0
            item["avg_price"] = 0.0
        unrealized = (ltp - avg_price) * net_qty if net_qty != 0 else 0.0
        item["ltp"] = round(ltp, 2)
        item["unrealized_pnl"] = round(unrealized, 2)
        item["total_pnl"] = round(float(item["realized_pnl"] or 0.0) + unrealized, 2)
        enriched.append(item)
    return enriched


def get_daily_pnl_history(mode: str | None = None, days: int = 30) -> list[dict]:
    """
    Reconstructs daily realized P&L grouped by IST trading date from COMPLETE orders.
    Resets intraday MIS inventory at every IST day boundary and sorts by created_at
    so delayed postbacks never invert buy/sell chronological order.
    """
    active_mode = (mode or get_trading_mode()).upper()

    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                exchange,
                tradingsymbol,
                product,
                transaction_type,
                filled_qty,
                average_price,
                created_at,
                updated_at
            FROM orders
            WHERE mode = ? AND status = 'COMPLETE' AND filled_qty > 0
            ORDER BY created_at ASC, rowid ASC
            """,
            (active_mode,),
        ).fetchall()

        # Check if any orders are currently in-flight (awaiting broker fill confirmation)
        pending_rows = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM orders
            WHERE mode = ? AND status IN ('PENDING', 'OPEN', 'TRIGGER PENDING', 'VALIDATION PENDING')
            """,
            (active_mode,),
        ).fetchone()
        in_flight_count = int(pending_rows["cnt"] or 0)

    pos_state: dict[tuple[str, str, str], dict] = defaultdict(
        lambda: {"qty": 0, "avg": 0.0}
    )
    daily_stats: dict[str, dict] = defaultdict(
        lambda: {
            "date_ist": "",
            "realized_pnl": 0.0,
            "trades_count": 0,
            "winning_exits": 0,
            "losing_exits": 0,
            "symbols": set(),
            "has_in_flight_orders": False,
        }
    )

    current_day = None
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")

    for r in rows:
        ts_str = r["created_at"] or r["updated_at"]
        if not ts_str:
            continue
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        day_key = dt.astimezone(IST).strftime("%Y-%m-%d")

        # Reset intraday MIS positions when rolling into a new IST trading day
        if current_day is not None and day_key != current_day:
            for k in list(pos_state.keys()):
                if k[2] == "MIS":
                    del pos_state[k]
        current_day = day_key

        key = (r["exchange"], r["tradingsymbol"], r["product"])
        qty = int(r["filled_qty"])
        price = float(r["average_price"])
        signed_qty = qty if r["transaction_type"] == "BUY" else -qty

        state = pos_state[key]
        old_qty = state["qty"]
        old_avg = state["avg"]
        new_qty = old_qty + signed_qty

        day_entry = daily_stats[day_key]
        day_entry["date_ist"] = day_key
        day_entry["trades_count"] += 1
        day_entry["symbols"].add(r["tradingsymbol"])

        if old_qty == 0 or (old_qty > 0 and signed_qty > 0) or (old_qty < 0 and signed_qty < 0):
            total_cost = abs(old_qty) * old_avg + abs(signed_qty) * price
            state["avg"] = total_cost / abs(new_qty) if new_qty != 0 else 0.0
        else:
            closed_qty = min(abs(old_qty), abs(signed_qty))
            pnl_per_unit = (price - old_avg) if old_qty > 0 else (old_avg - price)
            trade_pnl = closed_qty * pnl_per_unit
            day_entry["realized_pnl"] += trade_pnl

            if trade_pnl > 0:
                day_entry["winning_exits"] += 1
            elif trade_pnl < 0:
                day_entry["losing_exits"] += 1

            if new_qty == 0:
                state["avg"] = 0.0
            elif (old_qty > 0 and new_qty < 0) or (old_qty < 0 and new_qty > 0):
                state["avg"] = price

        state["qty"] = new_qty

    if today_ist in daily_stats and in_flight_count > 0:
        daily_stats[today_ist]["has_in_flight_orders"] = True

    sorted_days = sorted(daily_stats.values(), key=lambda x: x["date_ist"], reverse=True)[:days]
    result = []
    for d in sorted_days:
        result.append(
            {
                "date_ist": d["date_ist"],
                "mode": active_mode,
                "realized_pnl": round(d["realized_pnl"], 2),
                "trades_count": d["trades_count"],
                "winning_exits": d["winning_exits"],
                "losing_exits": d["losing_exits"],
                "symbols": sorted(d["symbols"]),
                "has_in_flight_orders": d["has_in_flight_orders"],
            }
        )
    return result
