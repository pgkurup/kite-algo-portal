import asyncio
import json
import threading
from datetime import datetime, timezone
from typing import Callable
from fastapi import WebSocket
from kiteconnect import KiteTicker
from database import log_audit_event


class MarketDataManager:
    def __init__(self):
        self._lock = threading.Lock()
        self.ticker: KiteTicker | None = None
        self.connected: bool = False
        self.last_tick_at: str | None = None
        self.subscribed_tokens: set[int] = set()
        self.latest_ticks: dict[int, dict] = {}
        self._ws_clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._order_update_cb: Callable[[dict], None] | None = None
        self._tick_listeners: list[Callable[[dict[int, dict]], None]] = []

    def set_event_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def set_order_update_callback(self, cb: Callable[[dict], None]):
        self._order_update_cb = cb
    def add_tick_listener(self, cb: Callable[[dict[int, dict]], None]):
        if cb not in self._tick_listeners:
            self._tick_listeners.append(cb)

    def start(self, api_key: str, access_token: str, default_tokens: list[int] | None = None):
        self.stop()
        if default_tokens:
            with self._lock:
                self.subscribed_tokens.update(int(t) for t in default_tokens)

        kws = KiteTicker(api_key, access_token)

        def on_connect(ws, response):
            self.connected = True
            with self._lock:
                tokens = list(self.subscribed_tokens)
            if tokens:
                ws.subscribe(tokens)
                ws.set_mode(ws.MODE_FULL, tokens)
            log_audit_event("WS_CONNECTED", f"KiteTicker connected. Subscribed to {len(tokens)} tokens.")

        def on_ticks(ws, ticks):
            now_iso = datetime.now(timezone.utc).isoformat()
            self.last_tick_at = now_iso
            updates = {}
            with self._lock:
                for tick in ticks:
                    token = int(tick["instrument_token"])
                    depth = tick.get("depth") or {}
                    buy_depth = depth.get("buy") or []
                    sell_depth = depth.get("sell") or []
                    best_bid = buy_depth[0]["price"] if buy_depth else tick.get("last_price", 0.0)
                    best_ask = sell_depth[0]["price"] if sell_depth else tick.get("last_price", 0.0)

                    entry = {
                        "instrument_token": token,
                        "ltp": float(tick.get("last_price") or 0.0),
                        "bid": float(best_bid or 0.0),
                        "ask": float(best_ask or 0.0),
                        "volume": int(tick.get("volume_traded") or 0),
                        "oi": int(tick.get("oi") or 0),
                        "change": float(tick.get("change") or 0.0),
                        "updated_at": now_iso,
                    }
                    self.latest_ticks[token] = entry
                    updates[token] = entry
            if updates and self._tick_listeners:
                for listener in list(self._tick_listeners):
                    try:
                        listener(updates)
                    except Exception as exc:
                        log_audit_event(
                            "TICK_LISTENER_ERROR",
                            f"Strategy tick dispatch error: {exc}",
                            severity="ERROR",
                        )

            if updates and self._loop and self._ws_clients:
                asyncio.run_coroutine_threadsafe(
                    self._broadcast({"type": "ticks", "data": updates}),
                    self._loop,
                )

        def on_close(ws, code, reason):
            self.connected = False
            log_audit_event("WS_CLOSED", f"KiteTicker closed ({code}): {reason}", severity="WARN")

        def on_error(ws, code, reason):
            log_audit_event("WS_ERROR", f"KiteTicker error ({code}): {reason}", severity="ERROR")

        def on_order_update(ws, data):
            if self._order_update_cb:
                try:
                    self._order_update_cb(data)
                except Exception as exc:
                    log_audit_event("POSTBACK_ERROR", f"Order postback failed: {exc}", severity="ERROR")

        kws.on_connect = on_connect
        kws.on_ticks = on_ticks
        kws.on_close = on_close
        kws.on_error = on_error
        kws.on_order_update = on_order_update

        self.ticker = kws
        kws.connect(threaded=True)

    def stop(self):
        if self.ticker:
            try:
                self.ticker.close()
            except Exception:
                pass
            self.ticker = None
        self.connected = False

    def subscribe(self, tokens: list[int]):
        clean = [int(t) for t in tokens if t]
        if not clean:
            return
        with self._lock:
            self.subscribed_tokens.update(clean)
        if self.ticker and self.connected:
            self.ticker.subscribe(clean)
            self.ticker.set_mode(self.ticker.MODE_FULL, clean)

    def unsubscribe(self, tokens: list[int]):
        clean = [int(t) for t in tokens if t]
        if not clean:
            return
        with self._lock:
            self.subscribed_tokens.difference_update(clean)
        if self.ticker and self.connected:
            self.ticker.unsubscribe(clean)

    def get_tick(self, instrument_token: int) -> dict | None:
        with self._lock:
            return self.latest_ticks.get(int(instrument_token))

    def status(self) -> dict:
        with self._lock:
            return {
                "connected": self.connected,
                "subscribed_count": len(self.subscribed_tokens),
                "cached_ticks": len(self.latest_ticks),
                "last_tick_at": self.last_tick_at,
            }

    async def register_client(self, ws: WebSocket):
        await ws.accept()
        self._ws_clients.add(ws)
        with self._lock:
            snapshot = dict(self.latest_ticks)
        await ws.send_text(json.dumps({"type": "snapshot", "data": snapshot}))

    def unregister_client(self, ws: WebSocket):
        self._ws_clients.discard(ws)

    async def _broadcast(self, payload: dict):
        if not self._ws_clients:
            return
        msg = json.dumps(payload)
        dead = []
        for client in list(self._ws_clients):
            try:
                await client.send_text(msg)
            except Exception:
                dead.append(client)
        for client in dead:
            self._ws_clients.discard(client)


market_data = MarketDataManager()
