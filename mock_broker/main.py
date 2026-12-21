import asyncio
import os
from datetime import datetime, timedelta
from typing import Optional, Literal
from urllib.parse import parse_qs
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request, Query
from pydantic import BaseModel
import psycopg
from psycopg.rows import dict_row

from broker_state import MockBrokerState
from replayer import WebSocketManager, run_tick_replay
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


DB_DSN = os.getenv("TIMESCALE_DSN", "postgresql://kite_ticks:kite_ticks_secret@kite-timescaledb:5432/market_data")

app = FastAPI(title="Kite Mock Broker & Tick Replay Service", version="1.0.0")
state = MockBrokerState()
ws_manager = WebSocketManager()


async def _parse_form_urlencoded(request: Request) -> dict[str, str]:
    raw_body = (await request.body()).decode("utf-8")
    parsed = parse_qs(raw_body, keep_blank_values=True)
    return {k: v[0] if v else "" for k, v in parsed.items()}


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
class CloneRequest(BaseModel):
    start_time: datetime
    end_time: datetime


class SpikeRequest(BaseModel):
    instrument_token: int
    trading_symbol: str
    start_time: datetime
    duration_sec: int = 30
    shape: Literal["flash_wick", "step_hold", "v_whipsaw", "gradual_drift"] = "flash_wick"
    magnitude_mode: Literal["pct", "pts"] = "pct"
    magnitude_value: float
    spread_mode: Literal["proportional", "wide_illiquid"] = "proportional"
    wide_spread_pct: float = 3.0
    volume_multiplier: float = 1.0
    oi_multiplier: float = 1.0


class PlaybackRequest(BaseModel):
    action: Literal["RUNNING", "PAUSED", "STOPPED"]
    speed: float = 1.0
    skip_gaps: bool = True
    fill_delay_ms: int = 120
    partial_fill_pct: int = 100
    reject_next_order: bool = False


# ---------------------------------------------------------------------------
# Health & Service Control Endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {
        "available": True,
        "enabled": state.enabled,
        "replay_state": state.replay_state,
        "speed": state.speed,
        "current_replay_time": state.current_replay_time.isoformat() if state.current_replay_time else None,
    }


@app.post("/api/mock/toggle")
def toggle_service(enabled: bool):
    state.enabled = enabled
    if not enabled and state.replay_state == "RUNNING":
        state.stop_flag = True
        state.play_event.set()
    return {"enabled": state.enabled}


@app.post("/api/mock/playback")
async def control_playback(req: PlaybackRequest):
    if not state.enabled:
        raise HTTPException(status_code=400, detail="Mock Broker service is disabled.")

    state.speed = req.speed
    state.skip_gaps = req.skip_gaps
    state.fill_delay_ms = req.fill_delay_ms
    state.partial_fill_pct = req.partial_fill_pct
    state.reject_next_order = req.reject_next_order

    if req.action == "RUNNING":
        if state.replay_state == "PAUSED":
            state.replay_state = "RUNNING"
            state.play_event.set()
        elif state.replay_state == "STOPPED":
            state.replay_task = asyncio.create_task(run_tick_replay(DB_DSN, ws_manager, state))

    elif req.action == "PAUSED":
        if state.replay_state == "RUNNING":
            state.replay_state = "PAUSED"
            state.play_event.clear()

    elif req.action == "STOPPED":
        state.stop_flag = True
        state.play_event.set()
        state.reset_ledger()

    return {
        "replay_state": state.replay_state,
        "speed": state.speed,
        "current_replay_time": state.current_replay_time.isoformat() if state.current_replay_time else None,
    }


# ---------------------------------------------------------------------------
# Zerodha Kite REST API Emulator Endpoints
# ---------------------------------------------------------------------------
@app.get("/user/profile")
def mock_user_profile():
    return {
        "status": "success",
        "data": {
            "user_id": "MOCK01",
            "user_name": "Mock Trading Sandbox",
            "email": "mock@local.sandbox",
            "broker": "ZERODHA_MOCK",
        },
    }


@app.get("/user/margins")
@app.get("/user/margins/{segment}")
def mock_user_margins(segment: str | None = None):
    equity_data = {
        "enabled": True,
        "net": 500000.0,
        "available": {
            "adhoc_margin": 0.0,
            "cash": 500000.0,
            "collateral": 0.0,
            "intraday_payin": 0.0,
            "live_balance": 500000.0,
            "opening_balance": 500000.0,
        },
        "utilised": {
            "debits": 0.0,
            "exposure": 0.0,
            "m2m_realised": 0.0,
            "m2m_unrealised": 0.0,
            "option_premium": 0.0,
            "payout": 0.0,
            "span": 0.0,
            "holding_sales": 0.0,
            "turnover": 0.0,
            "liquid_collateral": 0.0,
            "stock_collateral": 0.0,
            "delivery": 0.0,
        },
    }
    if segment:
        return {"status": "success", "data": equity_data}
    return {
        "status": "success",
        "data": {
            "equity": equity_data,
            "commodity": equity_data,
        },
    }


@app.get("/quote")
@app.get("/quote/ltp")
@app.get("/quote/ohlc")
def mock_get_quote(i: list[str] = Query(default=[])):
    result = {}
    for sym_key in i:
        parts = sym_key.split(":", 1)
        tsym = parts[1] if len(parts) == 2 else parts[0]
        matched_tick = None
        for tick in state.latest_ticks.values():
            if tick.get("trading_symbol") == tsym:
                ltp_val = float(tick.get("last_price") or tick.get("ltp") or 0.0)
                bid_val = float(tick.get("best_bid_price") or tick.get("bid") or ltp_val)
                ask_val = float(tick.get("best_ask_price") or tick.get("ask") or ltp_val)
                matched_tick = {
                    "instrument_token": int(tick["instrument_token"]),
                    "ltp": ltp_val,
                    "bid": bid_val,
                    "ask": ask_val,
                    "volume": int(tick.get("volume_traded") or tick.get("volume") or 0),
                    "oi": int(tick.get("oi") or 0),
                }
                break

        if not matched_tick:
            try:
                with psycopg.connect(DB_DSN, row_factory=dict_row) as conn:
                    row = conn.execute(
                        """
                        SELECT instrument_token, last_price, best_bid_price, best_ask_price, volume_traded, oi
                        FROM mock_market_ticks
                        WHERE trading_symbol = %s
                        ORDER BY exchange_timestamp DESC
                        LIMIT 1;
                        """,
                        (tsym,),
                    ).fetchone()
                if row:
                    matched_tick = {
                        "instrument_token": int(row["instrument_token"]),
                        "ltp": float(row["last_price"] or 0.0),
                        "bid": float(row["best_bid_price"] or row["last_price"] or 0.0),
                        "ask": float(row["best_ask_price"] or row["last_price"] or 0.0),
                        "volume": int(row["volume_traded"] or 0),
                        "oi": int(row["oi"] or 0),
                    }
            except Exception:
                pass

        ltp = float(matched_tick["ltp"]) if matched_tick else 0.0
        bid = float(matched_tick["bid"]) if matched_tick else ltp
        ask = float(matched_tick["ask"]) if matched_tick else ltp
        tok = int(matched_tick["instrument_token"]) if matched_tick else 0
        vol = int(matched_tick.get("volume", 0)) if matched_tick else 0
        oi = int(matched_tick.get("oi", 0)) if matched_tick else 0

        result[sym_key] = {
            "instrument_token": tok,
            "last_price": ltp,
            "volume": vol,
            "oi": oi,
            "ohlc": {"open": ltp, "high": ltp, "low": ltp, "close": ltp},
            "depth": {
                "buy": [{"price": bid, "quantity": 100, "orders": 1}],
                "sell": [{"price": ask, "quantity": 100, "orders": 1}],
            },
        }
    return {"status": "success", "data": result}


@app.post("/orders/{variety}")
async def mock_place_order(variety: str, request: Request):
    if not state.enabled:
        raise HTTPException(status_code=503, detail="Mock Broker is disabled")

    payload = await _parse_form_urlencoded(request)
    payload["variety"] = variety
    order_id = await state.place_order(payload, ws_manager.broadcast_event)
    return {"status": "success", "data": {"order_id": order_id}}


@app.put("/orders/{variety}/{order_id}")
async def mock_modify_order(variety: str, order_id: str, request: Request):
    order = state.orders.get(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    form_data = await _parse_form_urlencoded(request)
    if "quantity" in form_data:
        order["quantity"] = int(form_data["quantity"])
        order["pending_quantity"] = order["quantity"] - order["filled_quantity"]
    if "price" in form_data:
        order["price"] = float(form_data["price"])
    if "trigger_price" in form_data:
        order["trigger_price"] = float(form_data["trigger_price"])

    return {"status": "success", "data": {"order_id": order_id}}


@app.delete("/orders/{variety}/{order_id}")
async def mock_cancel_order(variety: str, order_id: str):
    order = state.orders.get(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order["status"] in ("OPEN", "TRIGGER PENDING"):
        order["status"] = "CANCELLED"
        order["cancelled_quantity"] = order["pending_quantity"]
        order["pending_quantity"] = 0
        await ws_manager.broadcast_event({"type": "order", "data": order})

    return {"status": "success", "data": {"order_id": order_id}}


@app.get("/orders")
def mock_get_orders():
    return {"status": "success", "data": list(state.orders.values())}


@app.get("/orders/{order_id}")
def mock_get_order_history(order_id: str):
    order = state.orders.get(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return {"status": "success", "data": [order]}


@app.get("/portfolio/positions")
def mock_get_positions():
    return {"status": "success", "data": state.get_positions_payload()}


@app.get("/portfolio/holdings")
def mock_get_holdings():
    return {"status": "success", "data": []}


# ---------------------------------------------------------------------------
# Kite WebSocket Ticker Endpoint
# ---------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws_manager.connect(ws)
    try:
        while True:
            msg = await ws.receive_text()
            ws_manager.handle_client_message(ws, msg)
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)


# ---------------------------------------------------------------------------
# TimescaleDB Clone & Spike Injector Endpoints
# ---------------------------------------------------------------------------
def _compute_effect(progress: float, shape: str, mag: float) -> float:
    if shape == "flash_wick":
        if progress <= 0.25:
            return mag * (progress / 0.25)
        return mag * max(0.0, 1.0 - ((progress - 0.25) / 0.75))
    elif shape == "step_hold":
        return mag * min(1.0, progress / 0.20)
    elif shape == "v_whipsaw":
        if progress <= 0.30:
            return -abs(mag) * (progress / 0.30)
        elif progress <= 0.70:
            t = (progress - 0.30) / 0.40
            return -abs(mag) + (2 * abs(mag) * t)
        else:
            t = (progress - 0.70) / 0.30
            return abs(mag) * (1.0 - t)
    elif shape == "gradual_drift":
        return mag * progress
    return 0.0


@app.get("/api/mock/instruments")
def get_mock_instruments():
    with psycopg.connect(DB_DSN, row_factory=dict_row) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS mock_market_ticks (LIKE market_ticks INCLUDING ALL);")
        rows = conn.execute(
            """
            SELECT DISTINCT
                instrument_token,
                trading_symbol,
                CASE
                    WHEN trading_symbol LIKE '%CE' THEN 'CE'
                    WHEN trading_symbol LIKE '%PE' THEN 'PE'
                    ELSE 'SPOT'
                END AS option_type
            FROM mock_market_ticks
            ORDER BY option_type DESC, trading_symbol ASC;
            """
        ).fetchall()
    return {
        "all": rows,
        "spot": [r for r in rows if r["option_type"] == "SPOT"],
        "ce": [r for r in rows if r["option_type"] == "CE"],
        "pe": [r for r in rows if r["option_type"] == "PE"],
    }


@app.post("/api/mock/clone")
def clone_session_data(req: CloneRequest):
    with psycopg.connect(DB_DSN) as conn:
        conn.execute(
            """
            DROP TABLE IF EXISTS mock_spike_backups;
            CREATE TABLE IF NOT EXISTS mock_market_ticks (LIKE market_ticks INCLUDING ALL);
            CREATE TABLE IF NOT EXISTS mock_spike_history (
                spike_id SERIAL PRIMARY KEY,
                instrument_token BIGINT,
                trading_symbol TEXT,
                start_time TIMESTAMPTZ,
                end_time TIMESTAMPTZ,
                shape TEXT,
                magnitude_label TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS mock_spike_backups (
                spike_id INT,
                exchange_timestamp TIMESTAMPTZ,
                instrument_token BIGINT,
                last_price DOUBLE PRECISION,
                best_bid_price DOUBLE PRECISION,
                best_ask_price DOUBLE PRECISION,
                open_interest BIGINT
            );
            TRUNCATE TABLE mock_market_ticks, mock_spike_history, mock_spike_backups;
            """
        )
        res = conn.execute(
            """
            INSERT INTO mock_market_ticks
            SELECT * FROM market_ticks
            WHERE exchange_timestamp BETWEEN %s AND %s;
            """,
            (req.start_time, req.end_time),
        )
        conn.commit()
    state.reset_ledger()
    return {"status": "cloned", "rows_copied": res.rowcount}



@app.post("/api/mock/spike/preview")
def preview_spike(req: SpikeRequest):
    end_time = req.start_time + timedelta(seconds=req.duration_sec)
    pad_start = req.start_time - timedelta(seconds=15)
    pad_end = end_time + timedelta(seconds=15)

    with psycopg.connect(DB_DSN, row_factory=dict_row) as conn:
        rows = conn.execute(
            """
            SELECT exchange_timestamp, last_price
            FROM mock_market_ticks
            WHERE instrument_token = %s AND exchange_timestamp BETWEEN %s AND %s
            ORDER BY exchange_timestamp ASC;
            """,
            (req.instrument_token, pad_start, pad_end),
        ).fetchall()

    if not rows:
        raise HTTPException(status_code=404, detail="No ticks found in selected window.")

    points = []
    for r in rows:
        ts = r["exchange_timestamp"]
        orig = float(r["last_price"])
        mod = orig
        if req.start_time <= ts <= end_time:
            progress = (ts - req.start_time).total_seconds() / max(1, req.duration_sec)
            effect = _compute_effect(progress, req.shape, req.magnitude_value)
            mod = orig * (1.0 + effect / 100.0) if req.magnitude_mode == "pct" else orig + effect
            mod = max(0.05, round(mod, 2))
        elif req.shape == "step_hold" and ts > end_time:
            effect = req.magnitude_value
            mod = orig * (1.0 + effect / 100.0) if req.magnitude_mode == "pct" else orig + effect
            mod = max(0.05, round(mod, 2))

        ts_ist = ts.astimezone(IST)
        points.append({"time": ts_ist.strftime("%H:%M:%S"), "before": orig, "after": mod})
    return {"points": points}



@app.post("/api/mock/spike/apply")
def apply_spike(req: SpikeRequest):
    end_time = req.start_time + timedelta(seconds=req.duration_sec)
    query_end = end_time if req.shape != "step_hold" else req.start_time + timedelta(days=365)
    mag_label = f"{req.magnitude_value:+.1f}{'%' if req.magnitude_mode == 'pct' else ' pts'}"

    with psycopg.connect(DB_DSN, row_factory=dict_row) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mock_spike_backups (
                spike_id INT,
                exchange_timestamp TIMESTAMPTZ,
                instrument_token BIGINT,
                last_price DOUBLE PRECISION,
                best_bid_price DOUBLE PRECISION,
                best_ask_price DOUBLE PRECISION,
                open_interest BIGINT
            );
            ALTER TABLE mock_spike_backups DROP COLUMN IF EXISTS volume_traded;
            ALTER TABLE mock_spike_backups DROP COLUMN IF EXISTS oi;
            ALTER TABLE mock_spike_backups ADD COLUMN IF NOT EXISTS open_interest BIGINT;
            """
        )

        spike_row = conn.execute(
            """
            INSERT INTO mock_spike_history (instrument_token, trading_symbol, start_time, end_time, shape, magnitude_label)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING spike_id;
            """,
            (req.instrument_token, req.trading_symbol, req.start_time, end_time, req.shape, mag_label),
        ).fetchone()
        spike_id = spike_row["spike_id"]

        conn.execute(
            """
            INSERT INTO mock_spike_backups (
                spike_id, exchange_timestamp, instrument_token, last_price, best_bid_price, best_ask_price, open_interest
            )
            SELECT %s, exchange_timestamp, instrument_token, last_price, best_bid_price, best_ask_price, open_interest
            FROM mock_market_ticks
            WHERE instrument_token = %s AND exchange_timestamp BETWEEN %s AND %s;
            """,
            (spike_id, req.instrument_token, req.start_time, query_end),
        )

        ticks = conn.execute(
            """
            SELECT exchange_timestamp, last_price, best_bid_price, best_ask_price, open_interest
            FROM mock_market_ticks
            WHERE instrument_token = %s AND exchange_timestamp BETWEEN %s AND %s
            ORDER BY exchange_timestamp ASC;
            """,
            (req.instrument_token, req.start_time, query_end),
        ).fetchall()

        updates = []
        for t in ticks:
            ts = t["exchange_timestamp"]
            if ts <= end_time:
                progress = (ts - req.start_time).total_seconds() / max(1, req.duration_sec)
                effect = _compute_effect(progress, req.shape, req.magnitude_value)
            else:
                effect = req.magnitude_value

            orig_ltp = float(t["last_price"])
            new_ltp = orig_ltp * (1.0 + effect / 100.0) if req.magnitude_mode == "pct" else orig_ltp + effect
            new_ltp = max(0.05, round(new_ltp, 2))
            ratio = new_ltp / orig_ltp if orig_ltp > 0 else 1.0

            if req.spread_mode == "wide_illiquid":
                half_spread = new_ltp * (req.wide_spread_pct / 200.0)
                new_bid = max(0.05, round(new_ltp - half_spread, 2))
                new_ask = round(new_ltp + half_spread, 2)
            else:
                new_bid = round(float(t["best_bid_price"] or orig_ltp) * ratio, 2)
                new_ask = round(float(t["best_ask_price"] or orig_ltp) * ratio, 2)

            new_oi = int((t["open_interest"] or 0) * req.oi_multiplier)
            updates.append((new_ltp, new_bid, new_ask, new_oi, req.instrument_token, ts))

        if updates:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    UPDATE mock_market_ticks
                    SET last_price = %s, best_bid_price = %s, best_ask_price = %s,
                        open_interest = %s
                    WHERE instrument_token = %s AND exchange_timestamp = %s;
                    """,
                    updates,
                )
        conn.commit()
    return {"status": "applied", "spike_id": spike_id, "ticks_modified": len(ticks)}



@app.get("/api/mock/spikes")
def list_spikes():
    with psycopg.connect(DB_DSN, row_factory=dict_row) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mock_spike_history (
                spike_id SERIAL PRIMARY KEY,
                instrument_token BIGINT,
                trading_symbol TEXT,
                start_time TIMESTAMPTZ,
                end_time TIMESTAMPTZ,
                shape TEXT,
                magnitude_label TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            """
        )
        rows = conn.execute("SELECT * FROM mock_spike_history ORDER BY spike_id DESC;").fetchall()
    return {"spikes": rows}


@app.delete("/api/mock/spikes/{spike_id}")
def revert_spike(spike_id: int):
    with psycopg.connect(DB_DSN) as conn:
        conn.execute(
            """
            UPDATE mock_market_ticks AS m
            SET last_price = b.last_price,
                best_bid_price = b.best_bid_price,
                best_ask_price = b.best_ask_price,
                open_interest = b.open_interest
            FROM mock_spike_backups AS b
            WHERE b.spike_id = %s
              AND m.instrument_token = b.instrument_token
              AND m.exchange_timestamp = b.exchange_timestamp;
            """,
            (spike_id,),
        )
        conn.execute("DELETE FROM mock_spike_backups WHERE spike_id = %s;", (spike_id,))
        conn.execute("DELETE FROM mock_spike_history WHERE spike_id = %s;", (spike_id,))
        conn.commit()
    return {"status": "reverted", "spike_id": spike_id}
