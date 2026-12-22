import asyncio
import json
import time
from typing import Set, Dict, Any, List
from fastapi import WebSocket
import psycopg
from psycopg.rows import dict_row


class WebSocketManager:
    def __init__(self):
        self.active_connections: Set[WebSocket] = set()
        self.subscriptions: Dict[WebSocket, Set[int]] = {}

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active_connections.add(ws)
        self.subscriptions[ws] = set()

    def disconnect(self, ws: WebSocket):
        self.active_connections.discard(ws)
        self.subscriptions.pop(ws, None)

    def handle_client_message(self, ws: WebSocket, raw_msg: str):
        try:
            data = json.loads(raw_msg)
            action = data.get("a")
            tokens = data.get("v", [])
            if action == "subscribe" and isinstance(tokens, list):
                self.subscriptions.setdefault(ws, set()).update(int(t) for t in tokens)
            elif action == "unsubscribe" and isinstance(tokens, list):
                for t in tokens:
                    self.subscriptions.setdefault(ws, set()).discard(int(t))
        except Exception:
            pass

    def _format_kite_packet(self, row: Dict[str, Any]) -> Dict[str, Any]:
        ltp = float(row.get("last_price") or 0.0)
        bid = float(row.get("best_bid_price") or ltp)
        ask = float(row.get("best_ask_price") or ltp)
        ts = row["exchange_timestamp"]
        ts_iso = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)

        return {
            "tradable": True,
            "mode": "full",
            "instrument_token": int(row["instrument_token"]),
            "last_price": ltp,
            "last_traded_quantity": int(row.get("last_traded_quantity") or 1),
            "average_traded_price": float(row.get("average_traded_price") or ltp),
            "volume_traded": int(row.get("volume_traded") or 0),
            "total_buy_quantity": int(row.get("total_buy_quantity") or 0),
            "total_sell_quantity": int(row.get("total_sell_quantity") or 0),
            "ohlc": {
                "open": float(row.get("open_price") or ltp),
                "high": float(row.get("high_price") or ltp),
                "low": float(row.get("low_price") or ltp),
                "close": float(row.get("close_price") or ltp),
            },
            "change": 0.0,
            "last_trade_time": ts_iso,
            "exchange_timestamp": ts_iso,
            "oi": int(row.get("oi") or 0),
            "oi_day_high": int(row.get("oi_day_high") or row.get("oi") or 0),
            "oi_day_low": int(row.get("oi_day_low") or row.get("oi") or 0),
            "depth": {
                "buy": [{"quantity": 50, "price": bid, "orders": 1}],
                "sell": [{"quantity": 50, "price": ask, "orders": 1}],
            },
        }

    async def broadcast_tick_batch(self, rows: List[Dict[str, Any]]):
        if not self.active_connections or not rows:
            return

        packets_by_token = {int(r["instrument_token"]): self._format_kite_packet(r) for r in rows}

        for ws in list(self.active_connections):
            sub_tokens = self.subscriptions.get(ws, set())
            # If client subscribed to specific tokens, filter; otherwise send all
            if sub_tokens:
                payload = [pkt for tok, pkt in packets_by_token.items() if tok in sub_tokens]
            else:
                payload = list(packets_by_token.values())

            if payload:
                try:
                    await ws.send_json(payload)
                except Exception:
                    self.disconnect(ws)

    async def broadcast_event(self, message: Dict[str, Any]):
        for ws in list(self.active_connections):
            try:
                await ws.send_json(message)
            except Exception:
                self.disconnect(ws)


async def run_tick_replay(db_dsn: str, ws_manager: WebSocketManager, state):
    """Streams mock_market_ticks via small keyset-paginated queries so mid-replay spikes apply live."""
    state.stop_flag = False
    state.replay_state = "RUNNING"
    state.play_event.set()

    prev_ts = None
    last_ts = None
    last_token = -1
    batch: List[Dict[str, Any]] = []

    try:
        async with await psycopg.AsyncConnection.connect(
            db_dsn, row_factory=dict_row, autocommit=True
        ) as conn:
            while not state.stop_flag:
                await state.play_event.wait()
                if state.stop_flag:
                    break

                if last_ts is None:
                    rows = await (
                        await conn.execute(
                            """
                            SELECT * FROM mock_market_ticks
                            ORDER BY exchange_timestamp ASC, instrument_token ASC
                            LIMIT 50;
                            """
                        )
                    ).fetchall()
                else:
                    rows = await (
                        await conn.execute(
                            """
                            SELECT * FROM mock_market_ticks
                            WHERE (exchange_timestamp, instrument_token) > (%s, %s)
                            ORDER BY exchange_timestamp ASC, instrument_token ASC
                            LIMIT 50;
                            """,
                            (last_ts, last_token),
                        )
                    ).fetchall()

                if not rows:
                    break

                for row in rows:
                    if state.stop_flag:
                        break

                    await state.play_event.wait()
                    last_ts = row["exchange_timestamp"]
                    last_token = int(row["instrument_token"])

                    state.update_tick_cache(row)
                    curr_ts = row["exchange_timestamp"]

                    if not batch or batch[0]["exchange_timestamp"] == curr_ts:
                        batch.append(row)
                        continue

                    t0 = time.monotonic()
                    if prev_ts is not None:
                        raw_delta = (curr_ts - prev_ts).total_seconds()
                        if state.skip_gaps and raw_delta > 5.0:
                            raw_delta = 0.2
                        target_sleep = max(0.0, raw_delta / max(0.1, state.speed))
                        if target_sleep > 0:
                            await asyncio.sleep(target_sleep)

                    state.current_replay_time = batch[0]["exchange_timestamp"]
                    await ws_manager.broadcast_tick_batch(batch)

                    prev_ts = batch[0]["exchange_timestamp"]
                    batch = [row]

                    if time.monotonic() - t0 > 0.05:
                        await asyncio.sleep(0)

            if batch and not state.stop_flag:
                await state.play_event.wait()
                state.current_replay_time = batch[0]["exchange_timestamp"]
                await ws_manager.broadcast_tick_batch(batch)

    finally:
        state.replay_state = "STOPPED"
        state.play_event.clear()

