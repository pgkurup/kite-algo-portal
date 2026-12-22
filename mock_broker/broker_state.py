import asyncio
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Any


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip()
    if not s or s.lower() == "none":
        return default
    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    s = str(val).strip()
    if not s or s.lower() == "none":
        return default
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return default


class MockBrokerState:
    def __init__(self):
        # Service & Playback Controls
        self.enabled: bool = True
        self.replay_state: str = "STOPPED"  # STOPPED | RUNNING | PAUSED
        self.speed: float = 1.0             # 1.0 | 2.0 | 5.0
        self.skip_gaps: bool = True
        self.current_replay_time: Optional[datetime] = None

        self.play_event = asyncio.Event()
        self.stop_flag: bool = False
        self.replay_task: Optional[asyncio.Task] = None

        # Broker Chaos & Execution Latency Settings
        self.fill_delay_ms: int = 120
        self.partial_fill_pct: int = 100
        self.reject_next_order: bool = False

        # Live Market Cache (token -> latest tick dict)
        self.latest_ticks: Dict[int, Dict[str, Any]] = {}

        # Simulated Kite Ledger
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.positions: Dict[str, Dict[str, Any]] = {}  # key: f"{exchange}:{tradingsymbol}:{product}"

    def reset_ledger(self):
        self.orders.clear()
        self.positions.clear()
        self.latest_ticks.clear()
        self.current_replay_time = None

    def update_tick_cache(self, tick: Dict[str, Any]):
        token = int(tick["instrument_token"])
        self.latest_ticks[token] = tick

        ltp = _safe_float(tick.get("last_price") or tick.get("ltp"), 0.0)
        if ltp <= 0:
            return

        for pos in self.positions.values():
            if pos["quantity"] != 0 and (
                pos["instrument_token"] == token
                or pos["tradingsymbol"] == tick.get("trading_symbol")
            ):
                pos["last_price"] = round(ltp, 2)
                pos["pnl"] = round((pos["sell_value"] - pos["buy_value"]) + (pos["quantity"] * ltp), 2)
                pos["m2m"] = pos["pnl"]
                pos["unrealised"] = round(pos["pnl"] - pos["realised"], 2)


    def get_execution_price(self, tradingsymbol: str, transaction_type: str, fallback_price: float = 0.0) -> float:
        # Match symbol in latest_ticks
        matched_tick = None
        for t in self.latest_ticks.values():
            if t.get("trading_symbol") == tradingsymbol:
                matched_tick = t
                break

        if not matched_tick:
            return fallback_price or 100.0

        ltp = _safe_float(matched_tick.get("last_price") or matched_tick.get("ltp"), 0.0)
        bid = _safe_float(matched_tick.get("best_bid_price") or matched_tick.get("bid"), ltp)
        ask = _safe_float(matched_tick.get("best_ask_price") or matched_tick.get("ask"), ltp)

        if transaction_type == "BUY":
            return ask if ask > 0 else (ltp if ltp > 0 else (fallback_price or 100.0))
        return bid if bid > 0 else (ltp if ltp > 0 else (fallback_price or 100.0))

    async def place_order(self, payload: Dict[str, Any], ws_broadcaster=None) -> str:
        order_id = f"MOCK_{datetime.now().strftime('%y%m%d')}_{uuid.uuid4().hex[:8].upper()}"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        qty = _safe_int(payload.get("quantity"), 0)

        order = {
            "order_id": order_id,
            "exchange_order_id": f"EX_{uuid.uuid4().hex[:10].upper()}",
            "parent_order_id": payload.get("parent_order_id"),
            "status": "OPEN",
            "status_message": None,
            "order_timestamp": now_str,
            "exchange_timestamp": now_str,
            "variety": payload.get("variety", "regular"),
            "exchange": payload.get("exchange", "NFO"),
            "tradingsymbol": payload.get("tradingsymbol", ""),
            "instrument_token": _safe_int(payload.get("instrument_token"), 0),
            "transaction_type": payload.get("transaction_type", "BUY"),
            "order_type": payload.get("order_type", "MARKET"),
            "product": payload.get("product", "MIS"),
            "validity": payload.get("validity", "DAY"),
            "price": _safe_float(payload.get("price"), 0.0),
            "trigger_price": _safe_float(payload.get("trigger_price"), 0.0),
            "quantity": qty,
            "filled_quantity": 0,
            "pending_quantity": qty,
            "cancelled_quantity": 0,
            "average_price": 0.0,
            "tag": payload.get("tag"),
        }
        self.orders[order_id] = order

        # Schedule asynchronous fill / rejection to emulate real Zerodha latency
        asyncio.create_task(self._process_order_execution(order_id, ws_broadcaster))
        return order_id

    async def _process_order_execution(self, order_id: str, ws_broadcaster=None):
        if self.fill_delay_ms > 0:
            await asyncio.sleep(self.fill_delay_ms / 1000.0)

        order = self.orders.get(order_id)
        if not order or order["status"] in ("CANCELLED", "REJECTED", "COMPLETE"):
            return

        # Simulate Order Rejection if toggled
        if self.reject_next_order:
            self.reject_next_order = False
            order["status"] = "REJECTED"
            order["status_message"] = "RMS: Simulated margin/freeze rejection by Mock Broker"
            order["pending_quantity"] = 0
            if ws_broadcaster:
                await ws_broadcaster({"type": "order", "data": order})
            return

        # Determine Fill Price
        if order["order_type"] == "LIMIT" and order["price"] > 0:
            fill_price = order["price"]
        else:
            fill_price = self.get_execution_price(
                order["tradingsymbol"], order["transaction_type"], order["price"]
            )

        total_qty = order["quantity"]
        fill_qty = max(1, int(round(total_qty * (self.partial_fill_pct / 100.0))))
        fill_qty = min(fill_qty, total_qty)

        order["filled_quantity"] = fill_qty
        order["pending_quantity"] = total_qty - fill_qty
        order["average_price"] = round(fill_price, 2)
        order["status"] = "COMPLETE" if fill_qty == total_qty else "OPEN"
        order["exchange_timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self._update_position(order, fill_qty, fill_price)

        if ws_broadcaster:
            await ws_broadcaster({"type": "order", "data": order})

    def _update_position(self, order: Dict[str, Any], fill_qty: int, fill_price: float):
        key = f"{order['exchange']}:{order['tradingsymbol']}:{order['product']}"
        signed_qty = fill_qty if order["transaction_type"] == "BUY" else -fill_qty

        pos = self.positions.get(key)
        if not pos:
            pos = {
                "tradingsymbol": order["tradingsymbol"],
                "exchange": order["exchange"],
                "instrument_token": order["instrument_token"],
                "product": order["product"],
                "quantity": 0,
                "overnight_quantity": 0,
                "multiplier": 1,
                "average_price": 0.0,
                "close_price": 0.0,
                "last_price": fill_price,
                "value": 0.0,
                "pnl": 0.0,
                "m2m": 0.0,
                "unrealised": 0.0,
                "realised": 0.0,
                "buy_quantity": 0,
                "buy_price": 0.0,
                "buy_value": 0.0,
                "sell_quantity": 0,
                "sell_price": 0.0,
                "sell_value": 0.0,
            }
            self.positions[key] = pos

        if signed_qty > 0:
            pos["buy_quantity"] += fill_qty
            pos["buy_value"] += fill_qty * fill_price
            pos["buy_price"] = round(pos["buy_value"] / pos["buy_quantity"], 2)
        else:
            pos["sell_quantity"] += fill_qty
            pos["sell_value"] += fill_qty * fill_price
            pos["sell_price"] = round(pos["sell_value"] / pos["sell_quantity"], 2)

        pos["quantity"] += signed_qty
        pos["last_price"] = fill_price
        if pos["quantity"] > 0:
            pos["average_price"] = pos["buy_price"]
        elif pos["quantity"] < 0:
            pos["average_price"] = pos["sell_price"]
        else:
            pos["average_price"] = 0.0

        pos["realised"] = round(pos["sell_value"] - pos["buy_value"], 2) if pos["quantity"] == 0 else 0.0
        pos["pnl"] = round((pos["sell_value"] - pos["buy_value"]) + (pos["quantity"] * fill_price), 2)
        pos["m2m"] = pos["pnl"]
        pos["unrealised"] = round(pos["pnl"] - pos["realised"], 2)

    def get_positions_payload(self) -> Dict[str, List[Dict[str, Any]]]:
        net_list = list(self.positions.values())
        return {"net": net_list, "day": net_list}
