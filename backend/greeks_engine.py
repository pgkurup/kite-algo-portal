import math
from datetime import datetime, time
from zoneinfo import ZoneInfo
from database import db_session, log_audit_event, utc_now
from instrument_master import lookup_instrument
from market_data import market_data
from oms import get_trading_mode, list_positions

IST = ZoneInfo("Asia/Kolkata")

# Maps NFO option `name` -> NSE spot index symbol for live spot lookup
UNDERLYING_SPOT_MAP = {
    "NIFTY": ("NSE", "NIFTY 50"),
    "BANKNIFTY": ("NSE", "NIFTY BANK"),
    "FINNIFTY": ("NSE", "NIFTY FIN SERVICE"),
    "MIDCPNIFTY": ("NSE", "NIFTY MID SELECT"),
    "NIFTYNXT50": ("NSE", "NIFTY NEXT 50"),
}

DEFAULT_HEDGER_CONFIG = {
    "enabled": False,
    "max_net_delta_lots": 2.0,
    "target_net_delta_lots": 0.5,
    "hedge_wing_offset_strikes": 4,
    "protect_naked_shorts": True,
    "max_short_wing_distance": 6,
    "cooldown_seconds": 30,
    "auto_unwind_excess": True,
    "product": "MIS",
}


# --- Pure-Python Black-76 Math Helpers (Zero External Dependencies) ---

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black76_price_and_greeks(
    forward: float,
    strike: float,
    time_to_expiry_years: float,
    sigma: float,
    option_type: str,
    risk_free_rate: float = 0.065,
) -> dict:
    """
    Computes European Black-76 theoretical price and Greeks for NSE/NFO options.
    - Delta: per unit of underlying
    - Gamma: delta change per 1-point underlying move
    - Theta: daily time decay (INR per day)
    - Vega: price change per +1% (+0.01) change in implied volatility
    """
    opt = option_type.strip().upper()
    is_call = opt == "CE"

    if forward <= 0 or strike <= 0:
        return {"price": 0.0, "delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}

    # Expired or expiration-minute intrinsic fallback
    if time_to_expiry_years <= 1e-6 or sigma <= 1e-5:
        intrinsic = max(0.0, forward - strike) if is_call else max(0.0, strike - forward)
        if is_call:
            delta = 1.0 if forward > strike else (0.5 if forward == strike else 0.0)
        else:
            delta = -1.0 if forward < strike else (-0.5 if forward == strike else 0.0)
        return {
            "price": intrinsic,
            "delta": delta,
            "gamma": 0.0,
            "theta": 0.0,
            "vega": 0.0,
        }

    sqrt_t = math.sqrt(time_to_expiry_years)
    vol_sqrt_t = sigma * sqrt_t
    df = math.exp(-risk_free_rate * time_to_expiry_years)

    d1 = (math.log(forward / strike) + 0.5 * sigma * sigma * time_to_expiry_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    nd1 = _norm_cdf(d1)
    nd2 = _norm_cdf(d2)
    n_minus_d1 = _norm_cdf(-d1)
    n_minus_d2 = _norm_cdf(-d2)
    pdf_d1 = _norm_pdf(d1)

    if is_call:
        price = df * (forward * nd1 - strike * nd2)
        delta = df * nd1
        theta_annual = (
            -(df * forward * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + risk_free_rate * df * (forward * nd1 - strike * nd2)
        )
    else:
        price = df * (strike * n_minus_d2 - forward * n_minus_d1)
        delta = -df * n_minus_d1
        theta_annual = (
            -(df * forward * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + risk_free_rate * df * (strike * n_minus_d2 - forward * n_minus_d1)
        )

    gamma = (df * pdf_d1) / (forward * vol_sqrt_t)
    vega_per_1pct = (df * forward * pdf_d1 * sqrt_t) / 100.0
    theta_daily = theta_annual / 365.0

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta_daily,
        "vega": vega_per_1pct,
    }


def solve_implied_volatility(
    market_price: float,
    forward: float,
    strike: float,
    time_to_expiry_years: float,
    option_type: str,
    risk_free_rate: float = 0.065,
    default_iv: float = 0.16,
) -> float:
    """Solves Black-76 Implied Volatility using damped Newton-Raphson with bisection fallback."""
    if market_price <= 0.05 or forward <= 0 or strike <= 0 or time_to_expiry_years <= 1e-6:
        return default_iv

    opt = option_type.strip().upper()
    df = math.exp(-risk_free_rate * time_to_expiry_years)
    intrinsic = df * (
        max(0.0, forward - strike) if opt == "CE" else max(0.0, strike - forward)
    )
    if market_price <= intrinsic + 0.01:
        return 0.05

    sigma = default_iv
    low, high = 0.01, 4.0

    for _ in range(35):
        res = black76_price_and_greeks(
            forward, strike, time_to_expiry_years, sigma, opt, risk_free_rate
        )
        diff = res["price"] - market_price
        if abs(diff) < 1e-4:
            return max(0.01, min(4.0, sigma))

        if diff > 0:
            high = min(high, sigma)
        else:
            low = max(low, sigma)

        vega_raw = res["vega"] * 100.0
        if vega_raw > 1e-6:
            candidate = sigma - diff / vega_raw
            if low < candidate < high:
                sigma = candidate
                continue

        sigma = 0.5 * (low + high)

    return max(0.01, min(4.0, sigma))


def _time_to_expiry_years(expiry_str: str | None) -> float:
    """Computes annualized time remaining until 15:30 IST on the expiry date."""
    if not expiry_str:
        return 1.0 / 365.0
    try:
        exp_date = datetime.strptime(expiry_str[:10], "%Y-%m-%d").date()
        exp_dt = datetime.combine(exp_date, time(15, 30), tzinfo=IST)
        now_ist = datetime.now(IST)
        seconds = (exp_dt - now_ist).total_seconds()
        if seconds <= 60:
            return 1e-6
        return seconds / (365.0 * 24.0 * 3600.0)
    except Exception:
        return 7.0 / 365.0


def _resolve_underlying_spot(underlying: str) -> float:
    """Fetches live spot price for an underlying from WebSocket cache or SQLite last_price."""
    clean = underlying.strip().upper()
    exch, spot_sym = UNDERLYING_SPOT_MAP.get(clean, ("NSE", clean))
    inst = lookup_instrument(exch, spot_sym)
    if not inst:
        return 0.0
    token = int(inst["instrument_token"])
    market_data.subscribe([token])
    tick = market_data.get_tick(token)
    if tick and float(tick.get("ltp") or 0.0) > 0:
        return float(tick["ltp"])
    return float(inst.get("last_price") or 0.0)


# --- Portfolio Exposure & Greeks Aggregation ---

def compute_portfolio_greeks(mode: str | None = None) -> dict:
    """
    Aggregates live Greeks (Delta, Gamma, Theta, Vega) across all open positions
    grouped by underlying (NIFTY, BANKNIFTY, equities, etc.).
    """
    active_mode = (mode or get_trading_mode()).upper()
    positions = list_positions(mode=active_mode, include_closed=False)

    underlying_buckets: dict[str, dict] = {}
    leg_details: list[dict] = []

    for pos in positions:
        net_qty = int(pos.get("net_qty") or 0)
        if net_qty == 0:
            continue

        exchange = pos["exchange"].upper()
        symbol = pos["tradingsymbol"].upper()
        inst = lookup_instrument(exchange, symbol) or {}

        inst_type = (inst.get("instrument_type") or "EQ").upper()
        underlying = (inst.get("name") or symbol).upper()
        strike = float(inst.get("strike") or 0.0)
        expiry = inst.get("expiry")
        lot_size = int(inst.get("lot_size") or 1)
        ltp = float(pos.get("ltp") or pos.get("avg_price") or 0.0)

        spot = _resolve_underlying_spot(underlying)
        if spot <= 0:
            spot = ltp if inst_type == "EQ" else strike

        if inst_type in ("CE", "PE"):
            tte = _time_to_expiry_years(expiry)
            iv = solve_implied_volatility(ltp, spot, strike, tte, inst_type)
            greeks = black76_price_and_greeks(spot, strike, tte, iv, inst_type)
            unit_delta = greeks["delta"]
            unit_gamma = greeks["gamma"]
            unit_theta = greeks["theta"]
            unit_vega = greeks["vega"]
        elif inst_type == "FUT":
            iv = 0.0
            unit_delta = 1.0
            unit_gamma = 0.0
            unit_theta = 0.0
            unit_vega = 0.0
        else:
            iv = 0.0
            unit_delta = 1.0
            unit_gamma = 0.0
            unit_theta = 0.0
            unit_vega = 0.0

        pos_delta = unit_delta * net_qty
        pos_gamma = unit_gamma * net_qty
        pos_theta = unit_theta * net_qty
        pos_vega = unit_vega * net_qty
        lots = net_qty / lot_size if lot_size > 0 else float(net_qty)

        leg_record = {
            "tradingsymbol": symbol,
            "exchange": exchange,
            "underlying": underlying,
            "instrument_type": inst_type,
            "expiry": expiry,
            "strike": strike,
            "lot_size": lot_size,
            "net_qty": net_qty,
            "net_lots": round(lots, 2),
            "ltp": round(ltp, 2),
            "spot": round(spot, 2),
            "iv_pct": round(iv * 100.0, 2),
            "unit_delta": round(unit_delta, 4),
            "position_delta": round(pos_delta, 2),
            "position_delta_lots": round(pos_delta / lot_size, 3) if lot_size > 0 else 0.0,
            "position_gamma": round(pos_gamma, 4),
            "position_theta": round(pos_theta, 2),
            "position_vega": round(pos_vega, 2),
            "unrealized_pnl": float(pos.get("unrealized_pnl") or 0.0),
        }
        leg_details.append(leg_record)

        bucket = underlying_buckets.setdefault(
            underlying,
            {
                "underlying": underlying,
                "spot": round(spot, 2),
                "lot_size": lot_size,
                "net_delta_shares": 0.0,
                "net_delta_lots": 0.0,
                "net_gamma": 0.0,
                "net_theta": 0.0,
                "net_vega": 0.0,
                "short_ce_lots": 0.0,
                "long_ce_lots": 0.0,
                "short_pe_lots": 0.0,
                "long_pe_lots": 0.0,
                "naked_short_ce_lots": 0.0,
                "naked_short_pe_lots": 0.0,
                "total_unrealized_pnl": 0.0,
                "open_legs": 0,
            },
        )

        if lot_size > 1:
            bucket["lot_size"] = lot_size
        if spot > 0:
            bucket["spot"] = round(spot, 2)

        bucket["net_delta_shares"] += pos_delta
        bucket["net_gamma"] += pos_gamma
        bucket["net_theta"] += pos_theta
        bucket["net_vega"] += pos_vega
        bucket["total_unrealized_pnl"] += float(pos.get("unrealized_pnl") or 0.0)
        bucket["open_legs"] += 1

        if inst_type == "CE":
            if net_qty < 0:
                bucket["short_ce_lots"] += abs(lots)
            else:
                bucket["long_ce_lots"] += lots
        elif inst_type == "PE":
            if net_qty < 0:
                bucket["short_pe_lots"] += abs(lots)
            else:
                bucket["long_pe_lots"] += lots

    # Finalize normalized delta-in-lots and naked short leg counts
    by_underlying = []
    for u_name, b in sorted(underlying_buckets.items()):
        ls = b["lot_size"] or 1
        b["net_delta_shares"] = round(b["net_delta_shares"], 2)
        b["net_delta_lots"] = round(b["net_delta_shares"] / ls, 3)
        b["net_gamma"] = round(b["net_gamma"], 4)
        b["net_theta"] = round(b["net_theta"], 2)
        b["net_vega"] = round(b["net_vega"], 2)
        b["short_ce_lots"] = round(b["short_ce_lots"], 2)
        b["long_ce_lots"] = round(b["long_ce_lots"], 2)
        b["short_pe_lots"] = round(b["short_pe_lots"], 2)
        b["long_pe_lots"] = round(b["long_pe_lots"], 2)
        b["naked_short_ce_lots"] = round(max(0.0, b["short_ce_lots"] - b["long_ce_lots"]), 2)
        b["naked_short_pe_lots"] = round(max(0.0, b["short_pe_lots"] - b["long_pe_lots"]), 2)
        b["total_unrealized_pnl"] = round(b["total_unrealized_pnl"], 2)
        by_underlying.append(b)

    return {
        "mode": active_mode,
        "timestamp": utc_now(),
        "total_open_legs": len(leg_details),
        "by_underlying": by_underlying,
        "legs": leg_details,
    }


# --- AutoHedger Config & Audit Persistence ---

def get_hedger_config() -> dict:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM hedger_config WHERE id = 1").fetchone()
        if not row:
            now = utc_now()
            conn.execute(
                """
                INSERT INTO hedger_config (
                    id, enabled, max_net_delta_lots, target_net_delta_lots,
                    hedge_wing_offset_strikes, protect_naked_shorts,
                    max_short_wing_distance, cooldown_seconds,
                    auto_unwind_excess, product, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(DEFAULT_HEDGER_CONFIG["enabled"]),
                    DEFAULT_HEDGER_CONFIG["max_net_delta_lots"],
                    DEFAULT_HEDGER_CONFIG["target_net_delta_lots"],
                    DEFAULT_HEDGER_CONFIG["hedge_wing_offset_strikes"],
                    int(DEFAULT_HEDGER_CONFIG["protect_naked_shorts"]),
                    DEFAULT_HEDGER_CONFIG["max_short_wing_distance"],
                    DEFAULT_HEDGER_CONFIG["cooldown_seconds"],
                    int(DEFAULT_HEDGER_CONFIG["auto_unwind_excess"]),
                    DEFAULT_HEDGER_CONFIG["product"],
                    now,
                ),
            )
            return {**DEFAULT_HEDGER_CONFIG, "updated_at": now}

        data = dict(row)
        return {
            "enabled": bool(data["enabled"]),
            "max_net_delta_lots": float(data["max_net_delta_lots"]),
            "target_net_delta_lots": float(data["target_net_delta_lots"]),
            "hedge_wing_offset_strikes": int(data["hedge_wing_offset_strikes"]),
            "protect_naked_shorts": bool(data["protect_naked_shorts"]),
            "max_short_wing_distance": int(data["max_short_wing_distance"]),
            "cooldown_seconds": int(data["cooldown_seconds"]),
            "auto_unwind_excess": bool(data["auto_unwind_excess"]),
            "product": str(data["product"]),
            "updated_at": data["updated_at"],
        }


def update_hedger_config(updates: dict) -> dict:
    current = get_hedger_config()
    merged = {**current, **{k: v for k, v in updates.items() if v is not None}}

    if merged["max_net_delta_lots"] <= 0:
        raise ValueError("max_net_delta_lots must be greater than 0.")
    if merged["target_net_delta_lots"] < 0:
        raise ValueError("target_net_delta_lots cannot be negative.")
    if merged["target_net_delta_lots"] >= merged["max_net_delta_lots"]:
        raise ValueError("target_net_delta_lots must be less than max_net_delta_lots.")
    if merged["hedge_wing_offset_strikes"] < 1:
        raise ValueError("hedge_wing_offset_strikes must be at least 1.")
    if merged["cooldown_seconds"] < 5:
        raise ValueError("cooldown_seconds must be at least 5 seconds.")

    now = utc_now()
    with db_session() as conn:
        conn.execute(
            """
            UPDATE hedger_config
            SET enabled = ?,
                max_net_delta_lots = ?,
                target_net_delta_lots = ?,
                hedge_wing_offset_strikes = ?,
                protect_naked_shorts = ?,
                max_short_wing_distance = ?,
                cooldown_seconds = ?,
                auto_unwind_excess = ?,
                product = ?,
                updated_at = ?
            WHERE id = 1
            """,
            (
                int(bool(merged["enabled"])),
                float(merged["max_net_delta_lots"]),
                float(merged["target_net_delta_lots"]),
                int(merged["hedge_wing_offset_strikes"]),
                int(bool(merged["protect_naked_shorts"])),
                int(merged["max_short_wing_distance"]),
                int(merged["cooldown_seconds"]),
                int(bool(merged["auto_unwind_excess"])),
                str(merged["product"]).upper(),
                now,
            ),
        )

    log_audit_event(
        "HEDGER_CONFIG_UPDATED",
        f"AutoHedger config updated (enabled={bool(merged['enabled'])}, max_delta={merged['max_net_delta_lots']} lots).",
    )
    return get_hedger_config()


def record_hedge_event(
    mode: str,
    underlying: str,
    trigger_reason: str,
    action_type: str,
    tradingsymbol: str,
    transaction_type: str,
    quantity: int,
    delta_before: float,
    delta_after_est: float,
    client_order_id: str | None = None,
    status: str = "EXECUTED",
):
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO hedge_events (
                mode, underlying, trigger_reason, action_type, tradingsymbol,
                transaction_type, quantity, delta_before, delta_after_est,
                client_order_id, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mode.upper(),
                underlying.upper(),
                trigger_reason,
                action_type,
                tradingsymbol.upper(),
                transaction_type.upper(),
                int(quantity),
                float(delta_before),
                float(delta_after_est),
                client_order_id,
                status.upper(),
                utc_now(),
            ),
        )


def list_hedge_events(mode: str | None = None, limit: int = 30) -> list[dict]:
    active_mode = (mode or get_trading_mode()).upper()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM hedge_events
            WHERE mode = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (active_mode, limit),
        ).fetchall()
        return [dict(r) for r in rows]
