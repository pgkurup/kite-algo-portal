import csv
import hashlib
import io
import json
import os
import queue
import threading
import time
from datetime import datetime, time as dt_time
from typing import Any
from zoneinfo import ZoneInfo

from kiteconnect import KiteTicker
from psycopg_pool import ConnectionPool

from auth_service import load_session
from database import log_audit_event



IST = ZoneInfo("Asia/Kolkata")
NIFTY_SPOT_TOKEN = 256265
NIFTY_SPOT_SYMBOL = "NIFTY 50"

TIMESCALE_DSN = os.getenv(
    "TIMESCALE_DSN",
    "postgresql://kite_ticks:kite_ticks_secret@kite-timescaledb:5432/market_data",
)


def _to_ist_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.astimezone(IST) if val.tzinfo else val.replace(tzinfo=IST)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    except Exception:
        return None


def _fmt_ist(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        dt = val.astimezone(IST) if val.tzinfo else val.replace(tzinfo=IST)
        return dt.isoformat(sep=" ")
    return str(val)


class MarketDataStorage:
    """Separate PostgreSQL / TimescaleDB storage service for full-depth market ticks."""

    def __init__(self, dsn: str = TIMESCALE_DSN):
        self.dsn = dsn
        self._pool: ConnectionPool | None = None

    def init_schema(self) -> None:
        self._pool = ConnectionPool(self.dsn, min_size=1, max_size=6, open=True)
        with self._pool.connection() as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS timescaledb;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS market_ticks (
                    id BIGSERIAL,
                    tick_hash VARCHAR(64) NOT NULL,
                    instrument_token BIGINT NOT NULL,
                    trading_symbol VARCHAR(64) NOT NULL,
                    instrument_role VARCHAR(16) NOT NULL,
                    exchange_timestamp TIMESTAMPTZ NOT NULL,
                    received_at TIMESTAMPTZ NOT NULL,
                    last_trade_time TIMESTAMPTZ NULL,
                    last_price NUMERIC(14, 4) NOT NULL,
                    last_traded_quantity BIGINT NULL,
                    volume_traded BIGINT NULL,
                    best_bid_price NUMERIC(14, 4) NULL,
                    best_bid_qty BIGINT NULL,
                    best_ask_price NUMERIC(14, 4) NULL,
                    best_ask_qty BIGINT NULL,
                    depth_json JSONB NULL,
                    open_interest BIGINT NULL,
                    PRIMARY KEY (tick_hash, exchange_timestamp)
                );
                """
            )
            conn.execute(
                """
                SELECT create_hypertable(
                    'market_ticks',
                    'exchange_timestamp',
                    chunk_time_interval => INTERVAL '1 day',
                    if_not_exists => TRUE
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_ticks_token_exch_ts
                ON market_ticks (instrument_token, exchange_timestamp DESC);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_ticks_symbol_exch_ts
                ON market_ticks (trading_symbol, exchange_timestamp DESC);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_ticks_received_at
                ON market_ticks (received_at DESC);
                """
            )
            conn.commit()
    def insert_batch(self, rows: list[tuple[Any, ...]]) -> int:
        if not rows or not self._pool:
            return 0
        sql = """
            INSERT INTO market_ticks (
                tick_hash, instrument_token, trading_symbol, instrument_role,
                exchange_timestamp, received_at, last_trade_time, last_price,
                last_traded_quantity, volume_traded, best_bid_price, best_bid_qty,
                best_ask_price, best_ask_qty, depth_json, open_interest
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (tick_hash, exchange_timestamp) DO NOTHING;
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, rows)
            conn.commit()
        return len(rows)

    def export_csv(
        self,
        *,
        date_from: str,
        date_to: str,
        selection: str = "COMBINED",
        trading_symbol: str | None = None,
    ) -> tuple[str, str]:
        """
        selection: 'SPOT' | 'CE' | 'PE' | 'COMBINED'
        Returns (filename, csv_content) following NIFTY_TICKS_YYYYMMDD.csv
        """
        if not self._pool:
            raise RuntimeError("MarketDataStorage pool is not initialized")

        sel = selection.strip().upper()
        clean_date = date_from.replace("-", "")[:8]
        filename = f"NIFTY_TICKS_{clean_date}.csv"

        where_clauses = [
            "(exchange_timestamp AT TIME ZONE 'Asia/Kolkata')::date >= %s::date",
            "(exchange_timestamp AT TIME ZONE 'Asia/Kolkata')::date <= %s::date",
        ]

        params: list[Any] = [date_from, date_to]

        if sel in ("SPOT", "CE", "PE"):
            where_clauses.append("instrument_role = %s")
            params.append(sel)

        if trading_symbol:
            where_clauses.append("trading_symbol = %s")
            params.append(trading_symbol.strip().upper())

        query = f"""
            SELECT
                id, instrument_token, trading_symbol, instrument_role,
                exchange_timestamp, received_at, last_trade_time, last_price,
                last_traded_quantity, volume_traded, best_bid_price, best_bid_qty,
                best_ask_price, best_ask_qty, depth_json, open_interest
            FROM market_ticks
            WHERE {' AND '.join(where_clauses)}
            ORDER BY exchange_timestamp ASC, id ASC;
        """

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "instrument_token",
                "trading_symbol",
                "instrument_role",
                "exchange_timestamp",
                "received_at",
                "last_trade_time",
                "last_price",
                "last_traded_quantity",
                "volume_traded",
                "best_bid_price",
                "best_bid_qty",
                "best_ask_price",
                "best_ask_qty",
                "depth_json",
                "open_interest",
            ]
        )

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                for row in cur:
                    out = list(row)
                    out[4] = _fmt_ist(out[4])
                    out[5] = _fmt_ist(out[5])
                    out[6] = _fmt_ist(out[6])
                    if out[14] is not None and not isinstance(out[14], str):
                        out[14] = json.dumps(out[14])
                    writer.writerow(out)


        return filename, buf.getvalue()
class TickPacketParser:
    """Dedicated parsers for Kite index packets vs. full-depth option packets."""

    @staticmethod
    def _compute_hash(
        token: int,
        exch_ts: datetime,
        ltt: datetime | None,
        vol: int | None,
        ltp: float,
        bid_px: float | None,
        ask_px: float | None,
        oi: int | None,
    ) -> str:
        raw = (
            f"{token}|{exch_ts.isoformat()}|{ltt.isoformat() if ltt else ''}|"
            f"{vol or 0}|{ltp:.4f}|{bid_px or 0:.4f}|{ask_px or 0:.4f}|{oi or 0}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def parse_index_packet(
        cls, tick: dict[str, Any], symbol: str, received_at: datetime
    ) -> tuple[Any, ...]:
        token = int(tick["instrument_token"])
        ltp = float(tick["last_price"])
        exch_ts = _to_ist_dt(tick.get("exchange_timestamp")) or received_at
        tick_hash = cls._compute_hash(token, exch_ts, None, None, ltp, None, None, None)

        return (
            tick_hash,
            token,
            symbol,
            "SPOT",
            exch_ts,
            received_at,
            None,   # last_trade_time (not present on index ticks)
            ltp,
            None,   # last_traded_quantity
            None,   # volume_traded
            None,   # best_bid_price
            None,   # best_bid_qty
            None,   # best_ask_price
            None,   # best_ask_qty
            None,   # depth_json
            None,   # open_interest
        )

    @classmethod
    def parse_option_packet(
        cls, tick: dict[str, Any], symbol: str, role: str, received_at: datetime
    ) -> tuple[Any, ...]:
        token = int(tick["instrument_token"])
        ltp = float(tick["last_price"])
        ltq = int(tick.get("last_traded_quantity") or 0)
        vol = int(tick.get("volume_traded") or tick.get("volume") or 0)
        oi = int(tick.get("oi") or 0)

        exch_ts = _to_ist_dt(tick.get("exchange_timestamp")) or received_at
        ltt = _to_ist_dt(tick.get("last_trade_time"))


        depth = tick.get("depth") or {}
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []

        best_bid_px = float(buys[0]["price"]) if buys else None
        best_bid_qty = int(buys[0]["quantity"]) if buys else None
        best_ask_px = float(sells[0]["price"]) if sells else None
        best_ask_qty = int(sells[0]["quantity"]) if sells else None

        depth_payload = json.dumps({"buy": buys[:5], "sell": sells[:5]})
        tick_hash = cls._compute_hash(
            token, exch_ts, ltt, vol, ltp, best_bid_px, best_ask_px, oi
        )

        return (
            tick_hash,
            token,
            symbol,
            role,
            exch_ts,
            received_at,
            ltt,
            ltp,
            ltq,
            vol,
            best_bid_px,
            best_bid_qty,
            best_ask_px,
            best_ask_qty,
            depth_payload,
            oi,
        )
def _parse_hhmm(value: str) -> dt_time:
    parts = value.strip().split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid time format '{value}'. Expected HH:MM.")
    return dt_time(
        hour=int(parts[0]),
        minute=int(parts[1]),
        second=int(parts[2]) if len(parts) == 3 else 0,
    )


class LiveTickCollectionEngine:
    """
    Independent WebSocket recorder for NIFTY 50 Spot + Selected CE & PE contracts.
    Operates completely independently of strategy execution state.
    """

    def __init__(self, storage: MarketDataStorage):
        self.storage = storage
        self._lock = threading.RLock()
        self._queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=50000)
        self._kws: KiteTicker | None = None
        self._writer_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self.is_recording = False
        self.is_streaming = False                           
        self.start_time_str = "09:00"                          
        self.stop_time_str = "15:30"                           
        self._start_time: dt_time = _parse_hhmm(self.start_time_str)  
        self._stop_time: dt_time = _parse_hhmm(self.stop_time_str)   
        self.ticks_received = 0
        self.ticks_persisted = 0
        self.last_error: str | None = None

        # token -> {"symbol": str, "role": "SPOT" | "CE" | "PE"}
        self._subscriptions: dict[int, dict[str, str]] = {
            NIFTY_SPOT_TOKEN: {"symbol": NIFTY_SPOT_SYMBOL, "role": "SPOT"}
        }

    def configure_schedule(
        self, *, start_time: str | None = None, stop_time: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            parsed_start = _parse_hhmm(start_time or self.start_time_str)
            parsed_stop = _parse_hhmm(stop_time or self.stop_time_str)
            if parsed_start == parsed_stop:
                raise ValueError("Start time and stop time cannot be identical.")

            self.start_time_str = parsed_start.strftime("%H:%M")
            self.stop_time_str = parsed_stop.strftime("%H:%M")
            self._start_time = parsed_start
            self._stop_time = parsed_stop

            if self.is_recording:
                self._sync_stream_with_schedule()
            return self.status()

    def _is_within_window(self, now_ist: datetime | None = None) -> bool:
        current = (now_ist or datetime.now(IST)).timetz().replace(tzinfo=None)
        if self._start_time < self._stop_time:
            return self._start_time <= current < self._stop_time
        return current >= self._start_time or current < self._stop_time

    def _connect_ws(self) -> None:
        if self.is_streaming and self._kws is not None:
            return
        session = load_session()
        if not session or not session.get("api_key") or not session.get("access_token"):
            self.last_error = "Cannot connect WebSocket: Kite session not authenticated."
            return
        self.last_error = None
        kws = KiteTicker(session["api_key"], session["access_token"])
        kws.on_connect = self._on_connect
        kws.on_ticks = self._on_ticks
        kws.on_error = self._on_error
        kws.on_close = self._on_close
        kws.connect(threaded=True)
        self._kws = kws
        self.is_streaming = True
        log_audit_event("TICK_STREAM_CONNECTED", f"Connected inside {self.start_time_str}-{self.stop_time_str} IST")

    def _disconnect_ws(self, reason: str = "Outside configured time window") -> None:
        was_streaming = self.is_streaming or self._kws is not None
        self.is_streaming = False
        if self._kws:
            try:
                self._kws.close()
            except Exception:
                pass
            self._kws = None
        if was_streaming:
            log_audit_event("TICK_STREAM_DISCONNECTED", reason)

    def _sync_stream_with_schedule(self) -> None:
        with self._lock:
            if not self.is_recording:
                self._disconnect_ws("Recorder stopped")
            elif self._is_within_window():
                if not self.is_streaming:
                    self._connect_ws()
            elif self.is_streaming:
                self._disconnect_ws(f"Scheduled pause outside {self.start_time_str}-{self.stop_time_str} IST")

    def _schedule_watcher(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._sync_stream_with_schedule()
            except Exception as exc:
                self.last_error = f"Schedule watcher error: {exc}"
            self._stop_event.wait(timeout=1.0)


    def configure_contracts(
        self,
        *,
        ce_token: int | None = None,
        ce_symbol: str | None = None,
        pe_token: int | None = None,
        pe_symbol: str | None = None,
        contracts: list[dict[str, Any]] | None = None,
    ) -> dict[int, dict[str, str]]:
        with self._lock:
            old_tokens = set(self._subscriptions.keys())
            new_subs: dict[int, dict[str, str]] = {
                NIFTY_SPOT_TOKEN: {"symbol": NIFTY_SPOT_SYMBOL, "role": "SPOT"}
            }
            if ce_token and ce_symbol:
                new_subs[int(ce_token)] = {"symbol": ce_symbol.strip().upper(), "role": "CE"}
            if pe_token and pe_symbol:
                new_subs[int(pe_token)] = {"symbol": pe_symbol.strip().upper(), "role": "PE"}

            for item in contracts or []:
                tok = item.get("instrument_token")
                sym = item.get("trading_symbol")
                role = str(item.get("instrument_role") or "").strip().upper()
                if tok and sym and role in ("CE", "PE"):
                    new_subs[int(tok)] = {"symbol": sym.strip().upper(), "role": role}

            self._subscriptions = new_subs
            new_tokens = set(new_subs.keys())

            if self._kws and self.is_streaming:
                to_unsub = list(old_tokens - new_tokens)
                if to_unsub:
                    self._kws.unsubscribe(to_unsub)
                to_sub = list(new_tokens)
                if to_sub:
                    self._kws.subscribe(to_sub)
                    self._kws.set_mode(self._kws.MODE_FULL, to_sub)

            return dict(self._subscriptions)


    def start_recording(self) -> dict[str, Any]:
        with self._lock:
            if self.is_recording:
                return self.status()

            session = load_session()
            if not session or not session.get("api_key") or not session.get("access_token"):
                raise RuntimeError("Cannot start tick recording: Kite session not authenticated.")

            self._stop_event.clear()
            self.last_error = None
            self.is_recording = True

            self._writer_thread = threading.Thread(
                target=self._flush_worker, name="TickDBWriter", daemon=True
            )
            self._writer_thread.start()

            self._sync_stream_with_schedule()

            self._scheduler_thread = threading.Thread(
                target=self._schedule_watcher, name="TickScheduleWatcher", daemon=True
            )
            self._scheduler_thread.start()

            log_audit_event(
                "TICK_RECORDER_STARTED",
                f"Window: {self.start_time_str}-{self.stop_time_str} IST | Tokens: {list(self._subscriptions.keys())}",
            )
            return self.status()


    def stop_recording(self) -> dict[str, Any]:
        with self._lock:
            if not self.is_recording:
                return self.status()

            self.is_recording = False
            self.last_error = None
            self._stop_event.set()
            self._disconnect_ws("Recorder stopped by user")

        if self._scheduler_thread and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=2.0)
        if self._writer_thread and self._writer_thread.is_alive():
            self._writer_thread.join(timeout=3.0)

        log_audit_event("TICK_RECORDER_STOPPED", f"Total persisted ticks: {self.ticks_persisted}")
        return self.status()


    def _on_connect(self, ws, response) -> None:
        with self._lock:
            tokens = list(self._subscriptions.keys())
        if tokens:
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)

    def _on_ticks(self, ws, ticks: list[dict[str, Any]]) -> None:
        received_at = datetime.now(IST)
        received_at = datetime.now(IST)
        if not self.is_recording or not self._is_within_window(received_at):
            return
        for tick in ticks:
            token = int(tick.get("instrument_token", 0))
            meta = self._subscriptions.get(token)
            if not meta:
                continue

            try:
                if token == NIFTY_SPOT_TOKEN or tick.get("tradable") is False:
                    row = TickPacketParser.parse_index_packet(tick, meta["symbol"], received_at)
                else:
                    row = TickPacketParser.parse_option_packet(
                        tick, meta["symbol"], meta["role"], received_at
                    )
                self._queue.put_nowait(row)
                self.ticks_received += 1
            except queue.Full:
                self.last_error = "Tick ingestion queue full; dropping tick"
            except Exception as exc:
                self.last_error = f"Tick parse error: {exc}"

    def _on_error(self, ws, code, reason) -> None:
        if not self.is_recording or not self.is_streaming:
            return
        self.last_error = f"WebSocket error {code}: {reason}"

    def _on_close(self, ws, code, reason) -> None:
        if self.is_recording and self.is_streaming:
            self.last_error = f"WebSocket closed ({code}): {reason}"

    def _flush_worker(self) -> None:
        batch: list[tuple[Any, ...]] = []
        last_flush = time.monotonic()

        while not self._stop_event.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.2)
                batch.append(item)
            except queue.Empty:
                pass

            now = time.monotonic()
            if len(batch) >= 200 or (batch and (now - last_flush) >= 0.25):
                try:
                    inserted = self.storage.insert_batch(batch)
                    self.ticks_persisted += inserted
                except Exception as exc:
                    self.last_error = f"DB batch insert error: {exc}"
                finally:
                    batch.clear()
                    last_flush = now

    def status(self) -> dict[str, Any]:
        return {
            "is_recording": self.is_recording,
            "subscriptions": self._subscriptions,
            "ticks_received": self.ticks_received,
            "ticks_persisted": self.ticks_persisted,
            "queue_depth": self._queue.qsize(),
            "last_error": self.last_error,
            "is_streaming": self.is_streaming,
            "within_window": self._is_within_window(),
            "start_time": self.start_time_str,
            "stop_time": self.stop_time_str,
        }


market_data_storage = MarketDataStorage()
tick_collector = LiveTickCollectionEngine(market_data_storage)
