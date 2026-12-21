import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable
from fastapi import WebSocket
from kiteconnect import KiteTicker
from database import log_audit_event
import websockets.sync.client as ws_sync
from config import MOCK_BROKER_WS_URL


class _MockJsonTicker:
    """Lightweight JSON WebSocket client matching KiteTicker's interface for Mock Broker."""
    MODE_FULL = "full"

    def __init__(self, api_key: str, access_token: str, root: str):
        self.root = root
        self._ws = None
        self._stop_event = threading.Event()
        self.on_connect = None
        self.on_ticks = None
        self.on_close = None
        self.on_error = None
        self.on_order_update = None

    def _run(self):
        try:
            with ws_sync.connect(self.root) as conn:
                self._ws = conn
                if self.on_connect:
                    self.on_connect(self, {"status": "mock_connected"})
                for message in conn:
                    if self._stop_event.is_set():
                        break
                    try:
                        payload = json.loads(message)
                        if isinstance(payload, list) and self.on_ticks:
                            self.on_ticks(self, payload)
                        elif isinstance(payload, dict) and payload.get("type") == "order" and self.on_order_update:
                            self.on_order_update(self, payload.get("data", {}))
                    except Exception:
                        pass
            if self.on_close:
                self.on_close(self, 1000, "closed")
        except Exception as err:
            if self.on_error:
                self.on_error(self, 1006, str(err))
            if self.on_close:
                self.on_close(self, 1006, str(err))
        finally:
            self._ws = None

    def connect(self, threaded: bool = True):
        self._stop_event.clear()
        if threaded:
            threading.Thread(target=self._run, daemon=True, name="mock-ws-ticker").start()
        else:
            self._run()

    def subscribe(self, tokens: list[int]):
        if self._ws:
            try:
                self._ws.send(json.dumps({"a": "subscribe", "v": tokens}))
            except Exception:
                pass

    def unsubscribe(self, tokens: list[int]):
        if self._ws:
            try:
                self._ws.send(json.dumps({"a": "unsubscribe", "v": tokens}))
            except Exception:
                pass

    def set_mode(self, mode: str, tokens: list[int]):
        pass

    def close(self):
        self._stop_event.set()
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass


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

        # Offload strategy evaluation and order postbacks from the KiteTicker reactor thread
        # so synchronous REST calls (kite.place_order / kite.quote) never stall incoming ticks.
        self._strategy_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="strat-tick")
        self._postback_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kite-postback")
        self._pending_updates: dict[int, dict] = {}
        self._dispatch_scheduled: bool = False

    def set_event_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def set_order_update_callback(self, cb: Callable[[dict], None]):
        self._order_update_cb = cb

    def add_tick_listener(self, cb: Callable[[dict[int, dict]], None]):
        with self._lock:
            if cb not in self._tick_listeners:
                self._tick_listeners.append(cb)

    def _flush_tick_listeners(self):
        while True:
            with self._lock:
                if not self._pending_updates:
                    self._dispatch_scheduled = False
                    return
                batch = self._pending_updates
                self._pending_updates = {}
                listeners = list(self._tick_listeners)

            for listener in listeners:
                try:
                    listener(batch)
                except Exception as exc:
                    log_audit_event(
                        "TICK_LISTENER_ERROR",
                        f"Strategy tick dispatch error: {exc}",
                        severity="ERROR",
                    )

    def start(
        self,
        api_key: str,
        access_token: str,
        default_tokens: list[int] | None = None,
        ws_root: str | None = None,
    ):
        self.stop()
        if default_tokens:
            with self._lock:
                self.subscribed_tokens.update(int(t) for t in default_tokens)

        if ws_root:
            kws = _MockJsonTicker(api_key, access_token, root=ws_root)
        else:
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

                    raw_ex_ts = tick.get("exchange_timestamp")
                    if hasattr(raw_ex_ts, "isoformat"):
                        ex_ts = raw_ex_ts.isoformat()
                    elif raw_ex_ts:
                        ex_ts = str(raw_ex_ts)
                    else:
                        ex_ts = None

                    raw_ltt = tick.get("last_trade_time") or tick.get("timestamp")
                    if hasattr(raw_ltt, "isoformat"):
                        ltt_ts = raw_ltt.isoformat()
                    elif raw_ltt:
                        ltt_ts = str(raw_ltt)
                    else:
                        ltt_ts = ex_ts

                    ltp = float(tick.get("last_price") or 0.0)
                    ohlc = tick.get("ohlc") or {}
                    prev_close = float(ohlc.get("close") or 0.0)
                    change_pct = float(tick.get("change") or 0.0)
                    if change_pct == 0.0 and prev_close > 0 and ltp > 0:
                        change_pct = round(((ltp - prev_close) / prev_close) * 100.0, 2)

                    entry = {
                        "instrument_token": token,
                        "ltp": ltp,
                        "bid": float(best_bid or 0.0),
                        "ask": float(best_ask or 0.0),
                        "volume": int(tick.get("volume_traded") or 0),
                        "oi": int(tick.get("oi") or 0),
                        "change": change_pct,
                        "ohlc": ohlc,
                        "exchange_timestamp": ex_ts,
                        "timestamp": ltt_ts,
                        "updated_at": now_iso,
                    }
                    self.latest_ticks[token] = entry
                    updates[token] = entry

                if updates and self._tick_listeners:
                    self._pending_updates.update(updates)
                    if not self._dispatch_scheduled:
                        self._dispatch_scheduled = True
                        self._strategy_executor.submit(self._flush_tick_listeners)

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
            cb = self._order_update_cb
            if cb:
                payload = dict(data)
                def _run_postback():
                    try:
                        cb(payload)
                    except Exception as exc:
                        log_audit_event("POSTBACK_ERROR", f"Order postback failed: {exc}", severity="ERROR")
                self._postback_executor.submit(_run_postback)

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
