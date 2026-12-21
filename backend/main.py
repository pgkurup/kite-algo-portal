import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from declarative_strategy_engine import declarative_strategy_service, xml_to_declarative_json
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from kiteconnect import KiteConnect
from reconciler import reconcile_broker_state, periodic_reconciler_loop, import_broker_positions
from config import FRONTEND_URL
from database import init_db, log_audit_event, db_session
from auth_service import (
    save_credentials,
    load_credentials,
    save_session,
    load_session,
    clear_session,
    get_kite_client,
    perform_headless_kite_login,
)
from instrument_master import (
    sync_instruments,
    get_instrument_sync_status,
    search_instruments,
    get_option_expiries,
    get_option_chain,
    lookup_instrument,
)
from market_data import market_data
from oms import (
    OrderRequest,
    place_order,
    list_orders,
    list_positions,
    get_trading_mode,
    set_trading_mode,
    handle_broker_order_update,
)
from reconciler import reconcile_broker_state, periodic_reconciler_loop
from signals_scanner import scan_nifty100_crossovers
from risk_engine import (
    RiskLimitsUpdate,
    get_risk_limits,
    update_risk_limits,
    compute_daily_pnl,
    trigger_kill_switch,
    reset_kill_switch,
)
from strategy_engine import strategy_engine
from greeks_engine import (
    compute_portfolio_greeks,
    get_hedger_config,
    update_hedger_config,
    list_hedge_events,
)
from auto_hedger import auto_hedger
from recovery_engine import recovery_engine
from backtester import backtest_engine, BacktestRequest
from local_tick_backtester import local_tick_backtester
from scheduler_engine import scheduler_engine
from alert_service import alert_service
from risk_engine import check_daily_loss_guardrail, _ensure_ist_daily_rollover
from fastapi import Response
from tick_collector import market_data_storage, tick_collector
from datetime import datetime, timedelta, timezone
from oms import (
    OrderRequest,
    get_trading_mode,
    set_trading_mode,
    place_order,
    list_orders,
    list_positions,
    get_daily_pnl_history,
)
import json
import urllib.request
import urllib.error
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Request, Response
from config import FRONTEND_URL, MOCK_BROKER_URL, MOCK_BROKER_WS_URL


def _boot_live_services():
    """Starts KiteTicker and syncs instruments/reconciler when a valid session exists."""
    session = load_session()
    if not session:
        return
    kite = get_kite_client()
    sync_instruments(kite, force=False)

    default_tokens = []
    for sym in ("NIFTY 50", "NIFTY BANK"):
        inst = lookup_instrument("NSE", sym)
        if inst:
            default_tokens.append(int(inst["instrument_token"]))

    market_data.set_order_update_callback(handle_broker_order_update)
    market_data.start(
        api_key=session["api_key"],
        access_token=session["access_token"],
        default_tokens=default_tokens,
    )
    if tick_collector.is_recording:
        tick_collector._disconnect_ws("Session refreshed via login")
        tick_collector._sync_stream_with_schedule()

    strategy_engine.refresh_subscriptions()

    try:
        reconcile_broker_state()
    except Exception:
        pass

async def periodic_risk_watchdog_loop(interval_seconds: int = 2):
    while True:
        try:
            await asyncio.to_thread(_ensure_ist_daily_rollover, "PAPER")
            await asyncio.to_thread(_ensure_ist_daily_rollover, "LIVE")
            await asyncio.to_thread(_ensure_ist_daily_rollover, "MOCK")
            await asyncio.to_thread(check_daily_loss_guardrail, True)
        except Exception as exc:
            log_audit_event("RISK_WATCHDOG_ERROR", f"Risk watchdog error: {exc}", severity="ERROR")
        await asyncio.sleep(interval_seconds)

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    market_data_storage.init_schema()
    market_data.set_event_loop(asyncio.get_running_loop())
    market_data.set_order_update_callback(handle_broker_order_update)
    strategy_engine.initialize()
    declarative_strategy_service.load_all_into_engine()
    recovery_engine.run_recovery(trigger_type="BOOT", halt_on_drift=True)
    log_audit_event("SYSTEM_STARTUP", "FastAPI server started and SQLite initialized.")


    try:
        await asyncio.to_thread(_boot_live_services)
    except Exception:
        pass

    reconcile_task = asyncio.create_task(periodic_reconciler_loop(60))
    risk_watchdog_task = asyncio.create_task(periodic_risk_watchdog_loop(2))
    auto_hedger.start()
    scheduler_engine.start()
    yield
    scheduler_engine.stop()
    auto_hedger.stop()
    risk_watchdog_task.cancel()
    reconcile_task.cancel()
    strategy_engine.pause_all("Server shutdown")
    market_data.stop()
    log_audit_event("SYSTEM_SHUTDOWN", "FastAPI server shutting down.")




app = FastAPI(title="Kite Connect Algo Trading Portal", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[FRONTEND_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AutoLoginRequest(BaseModel):
    api_key: str | None = None
    api_secret: str | None = None
    user_id: str | None = None
    password: str | None = None
    totp_secret: str | None = None
    otp_code: str | None = None


class BrowserCredsRequest(BaseModel):
    api_key: str | None = None
    api_secret: str | None = None

class TradingModeRequest(BaseModel):
    mode: str


class SubscribeRequest(BaseModel):
    tokens: list[int]


@app.get("/api/session")
def check_session():
    creds = load_credentials()
    has_api_creds = bool(creds.get("api_key") and creds.get("api_secret"))
    has_login_creds = all(
        creds.get(k) for k in ("api_key", "api_secret", "user_id", "password")
    )
    has_auto_creds = has_login_creds and bool(creds.get("totp_secret"))
    inst_status = get_instrument_sync_status()

    try:
        kite = get_kite_client()
        profile = kite.profile()
        return {
            "authenticated": True,
            "user_id": profile.get("user_id"),
            "has_api_creds": has_api_creds,
            "has_login_creds": has_login_creds,
            "has_auto_creds": has_auto_creds,
            "api_key": creds.get("api_key", ""),
            "trading_mode": get_trading_mode(),
            "instruments": inst_status,
            "websocket": market_data.status(),
        }
    except Exception:
        return {
            "authenticated": False,
            "has_api_creds": has_api_creds,
            "has_login_creds": has_login_creds,
            "has_auto_creds": has_auto_creds,
            "api_key": creds.get("api_key", ""),
            "user_id": creds.get("user_id", ""),
            "trading_mode": get_trading_mode(),
            "instruments": inst_status,
            "websocket": market_data.status(),
        }


@app.post("/api/auto-login")
def auto_login(payload: AutoLoginRequest):
    saved = load_credentials()
    api_key = (payload.api_key or saved.get("api_key") or "").strip()
    api_secret = (payload.api_secret or saved.get("api_secret") or "").strip()
    user_id = (payload.user_id or saved.get("user_id") or "").strip().upper()
    password = payload.password if payload.password else saved.get("password", "")
    totp_secret = (payload.totp_secret or saved.get("totp_secret") or "").strip()
    otp_code = (payload.otp_code or "").strip()

    if not all([api_key, api_secret, user_id, password]):
        raise HTTPException(
            status_code=400,
            detail="API Key, API Secret, User ID, and Password are required.",
        )

    if not otp_code and not totp_secret:
        raise HTTPException(
            status_code=400,
            detail="Provide either a 6-digit OTP or a TOTP Secret Key.",
        )

    try:
        access_token = perform_headless_kite_login(
            api_key=api_key,
            api_secret=api_secret,
            user_id=user_id,
            password=password,
            totp_secret=totp_secret,
            otp_code=otp_code,
        )
        save_credentials(
            {
                "api_key": api_key,
                "api_secret": api_secret,
                "user_id": user_id,
                "password": password,
                "totp_secret": payload.totp_secret or "",
            }
        )
        save_session(api_key, access_token)
        _boot_live_services()

        return {
            "status": "success",
            "message": "Headless authentication successful",
            "instruments": get_instrument_sync_status(),
            "websocket": market_data.status(),
        }

    except Exception as e:
        log_audit_event("AUTH_ERROR", f"Headless login failed: {str(e)}", severity="ERROR")
        raise HTTPException(status_code=400, detail=f"Auto-Login Failed: {str(e)}")


@app.post("/api/login-url")
def prepare_browser_login(payload: BrowserCredsRequest):
    saved = load_credentials()
    api_key = (payload.api_key or saved.get("api_key") or "").strip()
    api_secret = (payload.api_secret or saved.get("api_secret") or "").strip()

    if not api_key or not api_secret:
        raise HTTPException(
            status_code=400, detail="API Key and API Secret are required for browser login."
        )

    save_credentials({"api_key": api_key, "api_secret": api_secret})
    kite = KiteConnect(api_key=api_key)
    return {"login_url": kite.login_url()}


@app.get("/api/callback")
def kite_callback(request_token: str | None = None, status: str | None = None):
    if status != "success" or not request_token:
        return RedirectResponse(url=f"{FRONTEND_URL}?error=login_failed")

    creds = load_credentials()
    api_key = creds.get("api_key")
    api_secret = creds.get("api_secret")

    if not api_key or not api_secret:
        return RedirectResponse(url=f"{FRONTEND_URL}?error=missing_credentials")

    try:
        kite = KiteConnect(api_key=api_key)
        data = kite.generate_session(request_token, api_secret=api_secret)
        save_session(api_key, data["access_token"])
        _boot_live_services()
        return RedirectResponse(url=FRONTEND_URL)
    except Exception:
        return RedirectResponse(url=f"{FRONTEND_URL}?error=token_exchange_failed")


@app.get("/api/profile")
def get_profile():
    try:
        kite = get_kite_client()
        profile = kite.profile()
        return {
            "user_name": profile.get("user_name"),
            "user_id": profile.get("user_id"),
            "products": profile.get("products", []),
            "exchanges": profile.get("exchanges", []),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Session expired or invalid: {str(e)}")

@app.post("/api/logout")
def logout():
    market_data.stop()
    clear_session()
    log_audit_event("AUTH_LOGOUT", "User reset active session.")
    return {"status": "logged_out"}


# --- Market Data WebSocket & Subscriptions ---

@app.websocket("/ws/ticks")
async def websocket_ticks(ws: WebSocket):
    await market_data.register_client(ws)
    try:
        while True:
            raw = await ws.receive_text()
            if raw == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        market_data.unregister_client(ws)
    except Exception:
        market_data.unregister_client(ws)


@app.get("/api/market/status")
def market_status():
    return market_data.status()


@app.post("/api/market/subscribe")
def market_subscribe(payload: SubscribeRequest):
    market_data.subscribe(payload.tokens)
    return market_data.status()

@app.get("/api/market/quote")
def market_quote(exchange: str, tradingsymbol: str, token: int | None = None):
    if token:
        market_data.subscribe([token])
        cached = market_data.get_tick(token)
        if cached and cached.get("ltp"):
            return {"ltp": cached["ltp"], "source": "websocket"}

    kite = get_kite_client()
    key = f"{exchange}:{tradingsymbol}"
    data = kite.quote([key]).get(key, {})
    return {
        "ltp": data.get("last_price", 0.0),
        "source": "rest_quote",
    }

# --- OMS, Mode, Positions & Reconciliation ---

@app.get("/api/system/mode")
def api_get_mode():
    return {"trading_mode": get_trading_mode()}


@app.post("/api/system/mode")
def api_set_mode(payload: TradingModeRequest):
    try:
        target_mode = payload.mode.strip().upper()
        if target_mode == "MOCK":
            try:
                with urllib.request.urlopen(f"{MOCK_BROKER_URL}/health", timeout=1.5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                if not health.get("available") or not health.get("enabled"):
                    raise ValueError("Mock Broker is offline or disabled in Mock Lab.")
            except ValueError:
                raise
            except Exception:
                raise ValueError("Mock Broker container is offline. Start it with --profile mock.")

        prev_mode = get_trading_mode()
        mode = set_trading_mode(target_mode)

        hedger_auto_paused = False
        paused_strategies = []

        if prev_mode != mode:
            paused_strategies = strategy_engine.pause_all(
                reason=f"Trading mode switched from {prev_mode} to {mode}"
            )
            cfg = get_hedger_config()
            if cfg.get("enabled"):
                update_hedger_config({"enabled": False})
                hedger_auto_paused = True
                msg = f"AutoHedger automatically paused when switching from {prev_mode} to {mode} mode."
                log_audit_event("AUTO_HEDGER_AUTO_PAUSED", msg, severity="WARN")
                alert_service.notify_async(
                    event_type="AUTO_HEDGER",
                    title=f"AutoHedger Turned OFF ({mode})",
                    message=msg,
                    severity="WARN",
                )

            # Re-route WebSocket ticker stream cleanly between Mock and Zerodha
            if mode == "MOCK":
                with market_data._lock:
                    existing_tokens = list(market_data.subscribed_tokens)
                market_data.set_order_update_callback(handle_broker_order_update)
                market_data.start(
                    api_key="mock_api_key",
                    access_token="mock_access_token",
                    default_tokens=existing_tokens,
                    ws_root=MOCK_BROKER_WS_URL,
                )
                strategy_engine.refresh_subscriptions()
            elif prev_mode == "MOCK":
                market_data.stop()
                try:
                    _boot_live_services()
                except Exception:
                    pass

        return {
            "trading_mode": mode,
            "hedger_auto_paused": hedger_auto_paused,
            "paused_strategies": paused_strategies,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))




@app.post("/api/orders")
def api_place_order(payload: OrderRequest):
    try:
        return place_order(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Order execution failed: {str(e)}")


@app.get("/api/orders")
def api_list_orders(mode: str | None = None, limit: int = 1000):
    return {"orders": list_orders(mode=mode, limit=limit)}


@app.get("/api/positions")
def api_list_positions(mode: str | None = None):
    return {"positions": list_positions(mode=mode)}


@app.post("/api/reconcile")
def api_reconcile():
    try:
        return reconcile_broker_state()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Reconciliation failed: {str(e)}")

@app.post("/api/reconcile/import")
def api_reconcile_import():
    try:
        return import_broker_positions()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Position import failed: {str(e)}")

# --- Crash Recovery & Ledger Reconciliation (Phase 4A) ---

@app.get("/api/recovery/status")
def api_recovery_status():
    return recovery_engine.status()


@app.post("/api/recovery/reconcile")
def api_recovery_reconcile(halt_on_drift: bool = True):
    try:
        return recovery_engine.run_recovery(trigger_type="MANUAL", halt_on_drift=halt_on_drift)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Recovery check failed: {str(e)}")


@app.get("/api/recovery/logs")
def api_recovery_logs(limit: int = 20):
    return {"logs": recovery_engine.list_logs(limit=limit)}


# --- Pre-Trade Risk Engine & Kill Switch ---

class KillSwitchRequest(BaseModel):
    reason: str = "Manual emergency kill switch triggered"
    flatten: bool = True


@app.get("/api/risk/status")
def api_risk_status(mode: str | None = None):
    active_mode = (mode or get_trading_mode()).upper()
    return {
        "limits": get_risk_limits(mode=active_mode),
        "pnl": compute_daily_pnl(active_mode),
    }


@app.post("/api/risk/limits")
def api_update_risk_limits(payload: RiskLimitsUpdate):
    updated = update_risk_limits(payload.model_dump(exclude_none=True))
    return {"limits": updated}


@app.post("/api/risk/kill-switch")
def api_trigger_kill_switch(payload: KillSwitchRequest):
    try:
        return trigger_kill_switch(reason=payload.reason, flatten=payload.flatten)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Kill switch execution failed: {str(e)}")


@app.post("/api/risk/reset")
def api_reset_kill_switch():
    return {"limits": reset_kill_switch()}


@app.get("/api/dashboard")
def api_dashboard():
    kite = get_kite_client()
    margins = kite.margins()
    equity_margin = margins.get("equity", {})
    mode = get_trading_mode()

    with db_session() as conn:
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM audit_events ORDER BY id DESC LIMIT 15"
            ).fetchall()
        ]

    return {
        "trading_mode": mode,
        "websocket": market_data.status(),
        "instruments": get_instrument_sync_status(),
        "margins": {
            "available_cash": equity_margin.get("available", {}).get("cash", 0.0),
            "live_balance": equity_margin.get("available", {}).get("live_balance", 0.0),
            "utilised_debits": equity_margin.get("utilised", {}).get("debits", 0.0),
            "net": equity_margin.get("net", 0.0),
        },
        "positions": list_positions(mode=mode),
        "orders": list_orders(mode=mode, limit=1000),
        "audit_events": events,
    }

@app.get("/api/audit-logs")
def api_audit_logs(days: int = 30, limit: int = 5000):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_session() as conn:
        events = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, event_type, severity, message, metadata_json, created_at
                FROM audit_events
                WHERE created_at >= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
        ]
    return {"audit_events": events}


# --- Historical Strategy Backtester (Phase 4B) ---
class ExtendedBacktestRequest(BacktestRequest):
    data_source: str = "kite_historical"  # "kite_historical" | "local_ticks"
    start_time: str | None = None
    end_time: str | None = None


@app.get("/api/backtest/recorded-symbols")
def api_backtest_recorded_symbols():
    try:
        return {"symbols": local_tick_backtester.list_recorded_symbols()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to query recorded ticks: {str(e)}")


@app.post("/api/backtest/run")
def api_run_backtest(payload: ExtendedBacktestRequest):
    try:
        if payload.data_source == "local_ticks":
            return local_tick_backtester.run_backtest(
                payload,
                start_time=payload.start_time,
                end_time=payload.end_time,
            )
        return backtest_engine.run_backtest(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Backtest execution failed: {str(e)}")

@app.get("/api/backtest/history")
def api_backtest_history(limit: int = 20):
    return {"runs": backtest_engine.list_runs(limit=limit)}


@app.get("/api/backtest/{run_id}")
def api_get_backtest(run_id: str):
    try:
        return backtest_engine.get_run(run_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

# --- Strategy Engine & Lifecycle Controls ---

class StrategyParamsRequest(BaseModel):
    params: dict


@app.get("/api/strategies")
def api_list_strategies():
    return {"strategies": strategy_engine.list_strategies()}


@app.post("/api/strategies/{strategy_id}/start")
def api_start_strategy(strategy_id: str):
    try:
        return strategy_engine.start_strategy(strategy_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/strategies/{strategy_id}/pause")
def api_pause_strategy(strategy_id: str):
    try:
        return strategy_engine.pause_strategy(strategy_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/strategies/{strategy_id}/stop")
def api_stop_strategy(strategy_id: str):
    try:
        return strategy_engine.stop_strategy(strategy_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/strategies/{strategy_id}/params")
def api_update_strategy_params(strategy_id: str, payload: StrategyParamsRequest):
    try:
        return strategy_engine.update_params(strategy_id, payload.params)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

class XmlConvertRequest(BaseModel):
    xml: str


class DeclarativeSaveRequest(BaseModel):
    definition: dict
    source_xml: str | None = None


@app.post("/api/declarative-strategies/convert-xml")
def convert_declarative_xml(req: XmlConvertRequest):
    try:
        return {"definition": xml_to_declarative_json(req.xml)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/declarative-strategies/validate")
def validate_declarative_strategy(req: DeclarativeSaveRequest):
    try:
        return declarative_strategy_service.validate_definition(req.definition)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/declarative-strategies")
def list_declarative_strategies():
    return {"strategies": declarative_strategy_service.list_definitions()}


@app.post("/api/declarative-strategies")
def save_declarative_strategy(req: DeclarativeSaveRequest):
    try:
        return declarative_strategy_service.save_definition(req.definition, source_xml=req.source_xml)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/declarative-strategies/{strategy_id}")
def delete_declarative_strategy(strategy_id: str):
    try:
        return declarative_strategy_service.delete_definition(strategy_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

# --- Option Greeks & AutoHedger Endpoints (Phase 3A) ---

class HedgerConfigUpdate(BaseModel):
    enabled: bool | None = None
    max_net_delta_lots: float | None = None
    target_net_delta_lots: float | None = None
    hedge_wing_offset_strikes: int | None = None
    protect_naked_shorts: bool | None = None
    max_short_wing_distance: int | None = None
    cooldown_seconds: int | None = None
    auto_unwind_excess: bool | None = None
    product: str | None = None


@app.get("/api/greeks/exposure")
def api_greeks_exposure(mode: str | None = None):
    return compute_portfolio_greeks(mode=mode)


@app.get("/api/hedger/config")
def api_get_hedger_config():
    return {"config": get_hedger_config()}


@app.post("/api/hedger/config")
def api_update_hedger_config(payload: HedgerConfigUpdate):
    try:
        prev_cfg = get_hedger_config()
        patch = payload.model_dump(exclude_none=True)
        updated = update_hedger_config(patch)

        if "enabled" in patch and bool(prev_cfg.get("enabled")) != bool(updated.get("enabled")):
            state_str = "ON" if updated.get("enabled") else "OFF"
            active_mode = get_trading_mode()
            severity = "WARN" if state_str == "OFF" else "INFO"
            msg = f"[{active_mode}] AutoHedger was turned {state_str}."
            log_audit_event(f"AUTO_HEDGER_TURNED_{state_str}", msg, severity=severity)
            alert_service.notify_async(
                event_type="AUTO_HEDGER",
                title=f"AutoHedger Turned {state_str} ({active_mode})",
                message=msg,
                severity=severity,
            )

        return {"config": updated}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))



@app.get("/api/hedger/events")
def api_list_hedge_events(mode: str | None = None, limit: int = 30):
    return {"events": list_hedge_events(mode=mode, limit=limit)}

@app.get("/api/hedger/status")
def api_hedger_status():
    return auto_hedger.status()


@app.post("/api/hedger/evaluate")
def api_hedger_evaluate():
    try:
        return auto_hedger.evaluate_once(force=True)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AutoHedger evaluation failed: {str(e)}")



# --- Instrument Master Endpoints ---

@app.get("/api/instruments/status")
def instrument_status():
    return get_instrument_sync_status()


@app.post("/api/instruments/sync")
def trigger_instrument_sync(force: bool = True):
    kite = get_kite_client()
    return sync_instruments(kite, force=force)


@app.get("/api/instruments/search")
def api_search_instruments(q: str, exchange: str | None = None, limit: int = 25):
    return {"results": search_instruments(q, exchange=exchange, limit=limit)}


@app.get("/api/instruments/option-chain")
def api_option_chain(underlying: str = "NIFTY", expiry: str | None = None):
    u = underlying.upper()
    expiries = get_option_expiries(u)
    chain = get_option_chain(u, expiry=expiry)

    spot_ltp = None
    spot_symbol = "NIFTY BANK" if u == "BANKNIFTY" else "NIFTY 50"
    spot_inst = lookup_instrument("NSE", spot_symbol)
    if spot_inst:
        tok = int(spot_inst["instrument_token"])
        cached = market_data.get_tick(tok)
        if cached and cached.get("ltp"):
            spot_ltp = float(cached["ltp"])
        else:
            try:
                kite = get_kite_client()
                q = kite.quote([f"NSE:{spot_symbol}"]).get(f"NSE:{spot_symbol}", {})
                if q.get("last_price"):
                    spot_ltp = float(q["last_price"])
            except Exception:
                pass

    step = 100 if u == "BANKNIFTY" else 50
    atm_strike = round(spot_ltp / step) * step if spot_ltp else None

    return {
        "underlying": u,
        "spot": spot_ltp,
        "atm_strike": atm_strike,
        "expiries": expiries,
        "chain": chain,
    }



@app.get("/api/signals")
def get_sma_signals(
    short_sma: int = 6,
    long_sma: int = 30,
    lookback_days: int = 15,
    max_stocks: int = 100,
):
    try:
        kite = get_kite_client()
        return scan_nifty100_crossovers(
            kite=kite,
            short_sma=short_sma,
            long_sma=long_sma,
            lookback_days=lookback_days,
            max_stocks=max_stocks,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Signal scan failed: {str(e)}")

# --- IST Market Scheduler & EOD Square-Off (Phase 5A) ---

class SchedulerConfigUpdate(BaseModel):
    enabled: bool | None = None
    premarket_enabled: bool | None = None
    premarket_time: str | None = None
    eod_squareoff_enabled: bool | None = None
    eod_squareoff_time: str | None = None
    squareoff_products: list[str] | None = None
    weekdays_only: bool | None = None


class EodSquareOffRequest(BaseModel):
    dry_run: bool = False
    products: list[str] | None = None


@app.get("/api/ops/scheduler")
def api_ops_scheduler_status():
    return scheduler_engine.status()


@app.post("/api/ops/scheduler/config")
def api_ops_scheduler_config(payload: SchedulerConfigUpdate):
    try:
        updated = scheduler_engine.update_config(payload.model_dump(exclude_none=True))
        return {"config": updated}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid scheduler config: {str(e)}")


@app.post("/api/ops/premarket-sync")
def api_ops_premarket_sync():
    try:
        return scheduler_engine.run_premarket_routine(trigger_type="MANUAL")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Pre-market routine failed: {str(e)}")


@app.post("/api/ops/eod-squareoff")
def api_ops_eod_squareoff(payload: EodSquareOffRequest):
    try:
        return scheduler_engine.run_eod_squareoff(
            trigger_type="MANUAL",
            dry_run=payload.dry_run,
            products=payload.products,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"EOD square-off failed: {str(e)}")


@app.get("/api/ops/events")
def api_ops_events(limit: int = 25):
    return {"events": scheduler_engine.list_events(limit=limit)}

class AlertConfigPatch(BaseModel):
    enabled: bool | None = None
    telegram_enabled: bool | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    discord_enabled: bool | None = None
    discord_webhook_url: str | None = None
    notify_kill_switch: bool | None = None
    notify_recovery_drift: bool | None = None
    notify_auto_hedger: bool | None = None
    notify_eod_squareoff: bool | None = None
    notify_premarket_failures: bool | None = None


class TestAlertRequest(BaseModel):
    title: str = "Algo Trading Watchdog Test"
    message: str = "Telegram & Discord alert pipeline verified successfully."
    severity: str = "INFO"


@app.get("/api/ops/alerts/config")
def api_get_alert_config():
    return {"config": alert_service.get_config(mask_secrets=True)}


@app.post("/api/ops/alerts/config")
def api_update_alert_config(req: AlertConfigPatch):
    updated = alert_service.update_config(req.model_dump())
    return {"config": updated}


@app.post("/api/ops/alerts/test")
def api_send_test_alert(req: TestAlertRequest):
    result = alert_service.dispatch_sync(
        event_type="MANUAL_TEST",
        title=req.title,
        message=req.message,
        severity=req.severity,
        force=True,
    )
    return {"result": result}


@app.get("/api/ops/alerts/logs")
def api_get_alert_logs(limit: int = 30):
    return {"logs": alert_service.list_logs(limit=limit)}
# --- Live Market Tick Recorder Endpoints ---

class TickContractItem(BaseModel):
    instrument_token: int
    trading_symbol: str
    instrument_role: str


class TickContractsRequest(BaseModel):
    ce_token: int | None = None
    ce_symbol: str | None = None
    pe_token: int | None = None
    pe_symbol: str | None = None
    contracts: list[TickContractItem] | None = None


@app.get("/api/ticks/status")
def get_tick_recorder_status():
    return tick_collector.status()


@app.post("/api/ticks/contracts")
def set_tick_contracts(req: TickContractsRequest):
    subs = tick_collector.configure_contracts(
        ce_token=req.ce_token,
        ce_symbol=req.ce_symbol,
        pe_token=req.pe_token,
        pe_symbol=req.pe_symbol,
        contracts=[c.model_dump() for c in req.contracts] if req.contracts else None,
    )
    return {"subscriptions": subs}

class TickScheduleRequest(BaseModel):
    start_time: str | None = None
    stop_time: str | None = None


@app.post("/api/ticks/schedule")
def set_tick_schedule(req: TickScheduleRequest):
    try:
        return tick_collector.configure_schedule(
            start_time=req.start_time,
            stop_time=req.stop_time,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/ticks/start")
def start_tick_recording(req: TickScheduleRequest | None = None):
    try:
        if req and (req.start_time or req.stop_time):
            tick_collector.configure_schedule(
                start_time=req.start_time,
                stop_time=req.stop_time,
            )
        return tick_collector.start_recording()
    except (ValueError, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e))



@app.post("/api/ticks/stop")
def stop_tick_recording():
    return tick_collector.stop_recording()


@app.get("/api/ticks/export")
def export_ticks_csv(
    date_from: str,
    date_to: str,
    selection: str = "COMBINED",
    trading_symbol: str | None = None,
):
    filename, csv_text = market_data_storage.export_csv(
        date_from=date_from,
        date_to=date_to,
        selection=selection,
        trading_symbol=trading_symbol,
    )
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
# --- Historical Strategy Backtester (Phase 4B) ---


@app.get("/api/pnl/history")
def api_pnl_history(mode: str | None = None, days: int = 30):
    return {"history": get_daily_pnl_history(mode=mode, days=days)}

# --- Optional Mock Broker Pass-Through Proxy ---

def _sync_mock_get(url: str, timeout: float = 1.5) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sync_mock_proxy(
    method: str,
    url: str,
    body: bytes | None,
    content_type: str,
    timeout: float,
) -> tuple[int, bytes, str]:
    req = urllib.request.Request(
        url=url,
        data=body if body else None,
        method=method,
        headers={"Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "application/json")
    except urllib.error.HTTPError as err:
        return err.code, err.read(), err.headers.get("Content-Type", "application/json")


@app.get("/api/mock/status")
async def api_mock_status():
    """Checks if the optional mock-broker container is running and enabled."""
    try:
        data = await asyncio.to_thread(_sync_mock_get, f"{MOCK_BROKER_URL}/health", 1.5)
        if not data.get("enabled") and get_trading_mode() == "MOCK":
            set_trading_mode("PAPER")
            market_data.stop()
        return data
    except Exception:
        if get_trading_mode() == "MOCK":
            set_trading_mode("PAPER")
            market_data.stop()
        return {
            "available": False,
            "enabled": False,
            "replay_state": "OFFLINE",
            "speed": 1.0,
            "current_replay_time": None,
        }


@app.api_route("/api/mock/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy_mock_broker(subpath: str, request: Request):
    """Forwards Mock Lab UI commands to the optional mock-broker container."""
    target_url = f"{MOCK_BROKER_URL}/api/mock/{subpath}"
    if request.query_params:
        target_url = f"{target_url}?{request.query_params}"
    timeout_sec = 30.0 if subpath in ("clone", "spike/apply") else 3.0
    try:
        body = await request.body()
        status_code, content, media_type = await asyncio.to_thread(
            _sync_mock_proxy,
            request.method,
            target_url,
            body,
            request.headers.get("content-type", "application/json"),
            timeout_sec,
        )
        return Response(content=content, status_code=status_code, media_type=media_type)
    except urllib.error.URLError:
        raise HTTPException(status_code=503, detail="Mock Broker container is offline.")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Mock Broker proxy error: {str(exc)}")
