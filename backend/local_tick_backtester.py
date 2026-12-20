import bisect
import ctypes
import gc
import json
import math
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from backtester import BacktestRequest, SimulatedBrokerLedger
from database import db_session, log_audit_event, utc_now
from declarative_strategy_engine import (
    OPT_EXCHANGE_MAP,
    TIMEFRAME_SECONDS,
    DeclarativeStrategy,
    DeclarativeStrategyDefinition,
    LegSpec,
)
from greeks_engine import (
    _time_to_expiry_years,
    black76_price_and_greeks,
    solve_implied_volatility,
)
from instrument_master import lookup_instrument
from strategy_engine import EquityTickBreakout, NiftyCandleMomentumOptions
from tick_collector import market_data_storage

IST = ZoneInfo("Asia/Kolkata")


def _parse_strike_from_symbol(symbol: str) -> float | None:
    if not symbol or not (symbol.endswith("CE") or symbol.endswith("PE")):
        return None
    digits = "".join(ch for ch in symbol[:-2] if ch.isdigit())
    if len(digits) >= 5:
        return float(digits[-5:])
    return None


def _release_os_memory() -> None:
    """Forces Python cyclic GC and returns freed C-heap arenas back to Linux OS."""
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


class LocalTickBacktestEngine:
    """
    1-Second High-Frequency Replay Engine backed by TimescaleDB `market_ticks`.
    - Active-ticks-only 1-second buckets rolled up into 1m..60m signal candles.
    - Supports built-in Python strategies and custom Declarative strategies.
    - Exact second-by-second option bid/ask fills, SL/TP & P&L tracking.
    - Explicit post-run memory cleanup and OS heap trimming.
    """

    def __init__(self):
        self._lock = threading.Lock()

    def _get_pool(self):
        if not market_data_storage._pool:
            market_data_storage.init_schema()
        return market_data_storage._pool

    def list_recorded_symbols(self) -> list[dict[str, Any]]:
        pool = self._get_pool()
        sql = """
            SELECT
                instrument_token,
                trading_symbol,
                instrument_role,
                MIN(exchange_timestamp) AS min_ts,
                MAX(exchange_timestamp) AS max_ts,
                COUNT(*) AS tick_count
            FROM market_ticks
            GROUP BY instrument_token, trading_symbol, instrument_role
            ORDER BY
                CASE instrument_role WHEN 'SPOT' THEN 0 ELSE 1 END,
                max_ts DESC,
                trading_symbol ASC;
        """
        results: list[dict[str, Any]] = []
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                for tok, sym, role, min_ts, max_ts, cnt in cur.fetchall():
                    min_ist = min_ts.astimezone(IST).isoformat() if min_ts else None
                    max_ist = max_ts.astimezone(IST).isoformat() if max_ts else None
                    results.append(
                        {
                            "instrument_token": int(tok),
                            "trading_symbol": sym,
                            "instrument_role": role,
                            "min_timestamp": min_ist,
                            "max_timestamp": max_ist,
                            "tick_count": int(cnt),
                        }
                    )
        return results
    def _build_strategy_clone(self, strategy_id: str, override_params: dict[str, Any]):
        sid = strategy_id.strip().upper()
        if sid == "EQUITY_TICK_BREAKOUT":
            strat = EquityTickBreakout()
        elif sid == "NIFTY_1M_MOMENTUM_OPT":
            strat = NiftyCandleMomentumOptions()
        else:
            with db_session() as conn:
                row = conn.execute(
                    "SELECT definition_json FROM declarative_strategies WHERE strategy_id = ?",
                    (sid,),
                ).fetchone()
            if not row or not row["definition_json"]:
                raise ValueError(f"Unsupported strategy_id for local tick backtest: {strategy_id}")
            defn = DeclarativeStrategyDefinition.model_validate_json(row["definition_json"])
            strat = DeclarativeStrategy(defn)

        if not isinstance(strat, DeclarativeStrategy):
            try:
                with db_session() as conn:
                    row = conn.execute(
                        "SELECT params_json FROM strategies WHERE strategy_id = ?", (sid,)
                    ).fetchone()
                    if row and row["params_json"]:
                        strat.params.update(json.loads(row["params_json"]))
            except Exception:
                pass

        strat.params.update(override_params or {})
        if isinstance(strat, DeclarativeStrategy):
            if "pnl_basis" in strat.params:
                strat.definition.risk.pnl_basis = strat.params["pnl_basis"]
            if "allocated_capital" in strat.params:
                strat.definition.risk.allocated_capital = float(strat.params["allocated_capital"])
            if "combined_target" in strat.params:
                strat.definition.risk.combined_target = float(strat.params["combined_target"])
            if "combined_sl" in strat.params:
                strat.definition.risk.combined_sl = float(strat.params["combined_sl"])
            if "max_hold_candles" in strat.params:
                strat.definition.risk.max_hold_candles = int(strat.params["max_hold_candles"])
            if "max_entries_per_day" in strat.params:
                strat.definition.schedule.max_entries_per_day = int(strat.params["max_entries_per_day"])
            if "cooldown_seconds" in strat.params:
                strat.definition.schedule.cooldown_seconds = int(strat.params["cooldown_seconds"])

        strat.status = "RUNNING"
        return strat

    def _resolve_time_bounds(
        self,
        pool,
        *,
        role: str,
        symbol: str,
        days: int,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> tuple[datetime, datetime]:
        if start_time and end_time:
            s_dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
            e_dt = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=IST)
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=IST)
            return s_dt, e_dt

        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT MIN(exchange_timestamp), MAX(exchange_timestamp)
                    FROM market_ticks
                    WHERE instrument_role = %s AND trading_symbol = %s;
                    """,
                    (role, symbol),
                )
                row = cur.fetchone()
                if not row or not row[1]:
                    raise ValueError(
                        f"No recorded local ticks found in TimescaleDB for {symbol} ({role})."
                    )
                min_avail, max_avail = row[0], row[1]

        lookback = max(1, int(days))
        start_dt = max(min_avail, max_avail - timedelta(days=lookback))
        return start_dt, max_avail
    def _load_active_second_bars(
        self,
        pool,
        *,
        role: str,
        symbol: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> list[tuple[datetime, str, float, float, float, float, int]]:
        """Loads active 1-second spot bars as compact tuples to keep heap footprint small."""
        sql = """
            SELECT
                time_bucket('1 second'::interval, exchange_timestamp) AS bucket,
                FIRST(last_price, exchange_timestamp) AS open_px,
                MAX(last_price) AS high_px,
                MIN(last_price) AS low_px,
                LAST(last_price, exchange_timestamp) AS close_px,
                COUNT(*) AS tick_count
            FROM market_ticks
            WHERE instrument_role = %s
              AND trading_symbol = %s
              AND exchange_timestamp >= %s
              AND exchange_timestamp <= %s
            GROUP BY bucket
            ORDER BY bucket ASC;
        """
        bars: list[tuple[datetime, str, float, float, float, float, int]] = []
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (role, symbol, start_dt, end_dt))
                while True:
                    rows = cur.fetchmany(10000)
                    if not rows:
                        break
                    for bucket_dt, o_px, h_px, l_px, c_px, cnt in rows:
                        bars.append(
                            (
                                bucket_dt,
                                bucket_dt.astimezone(IST).isoformat(),
                                float(o_px),
                                float(h_px),
                                float(l_px),
                                float(c_px),
                                int(cnt),
                            )
                        )
        return bars

    def _load_recorded_options_1s(
        self,
        pool,
        start_dt: datetime,
        end_dt: datetime,
    ) -> dict[int, dict[str, Any]]:
        """
        Loads exact raw CE/PE ticks (preserving sub-second quotes and SL/TP triggers)
        into compact parallel primitive lists instead of millions of Python dicts.
        """
        sql = """
            SELECT
                instrument_token,
                trading_symbol,
                instrument_role,
                exchange_timestamp,
                last_trade_time IS NOT NULL AS has_trade,
                last_price,
                best_bid_price,
                best_ask_price
            FROM market_ticks
            WHERE instrument_role IN ('CE', 'PE')
              AND exchange_timestamp >= %s
              AND exchange_timestamp <= %s
            ORDER BY instrument_token ASC, exchange_timestamp ASC;
        """
        contracts: dict[int, dict[str, Any]] = {}
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (start_dt - timedelta(minutes=5), end_dt))
                while True:
                    rows = cur.fetchmany(10000)
                    if not rows:
                        break
                    for tok, sym, role, exch_ts, has_trade, ltp, bid, ask in rows:
                        tok_int = int(tok)
                        entry = contracts.get(tok_int)
                        if entry is None:
                            inst = lookup_instrument("NFO", sym) or lookup_instrument("BFO", sym)
                            lot_size = (
                                int(inst["lot_size"]) if inst and inst.get("lot_size") else 65
                            )
                            strike = (
                                float(inst["strike"])
                                if inst and inst.get("strike")
                                else (_parse_strike_from_symbol(sym) or 0.0)
                            )
                            entry = {
                                "instrument_token": tok_int,
                                "tradingsymbol": sym,
                                "exchange": inst["exchange"] if inst else "NFO",
                                "expiry": str(inst.get("expiry") or "") if inst else "",
                                "instrument_type": role,
                                "strike": strike,
                                "lot_size": lot_size,
                                "timestamps": [],
                                "has_trade": [],
                                "ltps": [],
                                "bids": [],
                                "asks": [],
                            }
                            contracts[tok_int] = entry

                        entry["timestamps"].append(exch_ts)
                        entry["has_trade"].append(bool(has_trade))
                        entry["ltps"].append(float(ltp))
                        entry["bids"].append(float(bid) if bid and float(bid) > 0 else 0.0)
                        entry["asks"].append(float(ask) if ask and float(ask) > 0 else 0.0)
        return contracts
    @staticmethod
    def _lookup_option_asof(
        contract: dict[str, Any], target_dt: datetime
    ) -> tuple[float, float, float, bool, float] | None:
        ts_list = contract["timestamps"]
        idx = bisect.bisect_right(ts_list, target_dt) - 1
        if idx < 0:
            return None
        age_sec = round(max(0.0, (target_dt - ts_list[idx]).total_seconds()), 1)
        return (
            contract["ltps"][idx],
            contract["bids"][idx],
            contract["asks"][idx],
            contract["has_trade"][idx],
            age_sec,
        )

    def _compute_metrics(
        self,
        initial_capital: float,
        ledger: SimulatedBrokerLedger,
        bar_seconds: int = 1,
    ) -> dict[str, Any]:
        final_equity = ledger.equity_curve[-1]["equity"] if ledger.equity_curve else initial_capital
        net_pnl = round(final_equity - initial_capital, 2)
        return_pct = round((net_pnl / initial_capital) * 100.0, 2) if initial_capital > 0 else 0.0

        closing_trades = [t for t in ledger.trades if t["is_close"]]
        wins = [t for t in closing_trades if t["net_pnl"] > 0]
        losses = [t for t in closing_trades if t["net_pnl"] <= 0]

        win_rate = round((len(wins) / len(closing_trades)) * 100.0, 2) if closing_trades else 0.0
        gross_profit = sum(t["net_pnl"] for t in wins)
        gross_loss = abs(sum(t["net_pnl"] for t in losses))
        profit_factor = (
            round(gross_profit / gross_loss, 2)
            if gross_loss > 0
            else (99.99 if gross_profit > 0 else 0.0)
        )

        peak = initial_capital
        max_dd_amt = 0.0
        max_dd_pct = 0.0
        returns: list[float] = []
        prev_eq = initial_capital

        for pt in ledger.equity_curve:
            eq = float(pt["equity"])
            if eq > peak:
                peak = eq
            dd = peak - eq
            if dd > max_dd_amt:
                max_dd_amt = dd
                max_dd_pct = (dd / peak) * 100.0 if peak > 0 else 0.0
            if prev_eq > 0:
                returns.append((eq - prev_eq) / prev_eq)
            prev_eq = eq

        sharpe = 0.0
        if len(returns) > 2:
            mean_r = sum(returns) / len(returns)
            var_r = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
            std_r = math.sqrt(var_r)
            bars_per_year = (252 * 22500) / max(1, bar_seconds)
            if std_r > 0:
                sharpe = round((mean_r / std_r) * math.sqrt(bars_per_year), 2)

        return {
            "initial_capital": round(initial_capital, 2),
            "final_equity": round(final_equity, 2),
            "net_pnl": net_pnl,
            "return_pct": return_pct,
            "total_orders": len(ledger.trades),
            "completed_roundtrips": len(closing_trades),
            "win_rate_pct": win_rate,
            "profit_factor": profit_factor,
            "max_drawdown_amt": round(max_dd_amt, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "sharpe_ratio": sharpe,
        }

    def run_backtest(
        self,
        req: BacktestRequest,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            bars: list[tuple[datetime, str, float, float, float, float, int]] = []
            recorded_options: dict[int, dict[str, Any]] = {}
            ledger: SimulatedBrokerLedger | None = None
            strat = None

            try:
                pool = self._get_pool()
                sid = req.strategy_id.strip().upper()
                exchange = req.exchange.strip().upper()
                symbol = req.tradingsymbol.strip().upper()

                override_params = dict(req.params or {})
                if sid == "EQUITY_TICK_BREAKOUT" and "symbols" not in override_params:
                    override_params["symbols"] = [symbol]

                strat = self._build_strategy_clone(sid, override_params)
                is_declarative = isinstance(strat, DeclarativeStrategy)

                if sid == "NIFTY_1M_MOMENTUM_OPT" and symbol not in ("NIFTY 50", "NIFTY"):
                    symbol = "NIFTY 50"
                    exchange = "NSE"
                elif is_declarative:
                    u = strat.definition.underlying
                    if u == "BANKNIFTY" and symbol not in ("NIFTY BANK", "BANKNIFTY"):
                        symbol = "NIFTY BANK"
                        exchange = "NSE"
                    elif u == "NIFTY" and symbol not in ("NIFTY 50", "NIFTY"):
                        symbol = "NIFTY 50"
                        exchange = "NSE"
                    elif u in ("SENSEX", "BANKEX"):
                        symbol = u
                        exchange = "BSE"

                role = "SPOT" if symbol in ("NIFTY 50", "NIFTY BANK", "SENSEX", "BANKEX") else "CE"
                if symbol.endswith("PE"):
                    role = "PE"

                start_dt, end_dt = self._resolve_time_bounds(
                    pool,
                    role=role,
                    symbol=symbol,
                    days=req.days,
                    start_time=start_time,
                    end_time=end_time,
                )

                bars = self._load_active_second_bars(
                    pool,
                    role=role,
                    symbol=symbol,
                    start_dt=start_dt,
                    end_dt=end_dt,
                )
                if not bars:

                    raise ValueError(
                        f"No active 1-second tick bars found for {symbol} between "
                        f"{start_dt.astimezone(IST).isoformat()} and {end_dt.astimezone(IST).isoformat()}."
                    )

                needs_options = sid == "NIFTY_1M_MOMENTUM_OPT" or is_declarative
                recorded_options = (
                    self._load_recorded_options_1s(pool, start_dt, end_dt)
                    if needs_options
                    else {}
                )

                ledger = SimulatedBrokerLedger(
                    initial_capital=req.initial_capital,
                    slippage_bps=0.0,
                    brokerage_per_order=req.brokerage_per_order,
                )
                spot_token = 256265
                current_spot = 0.0
                current_bucket_dt = bars[0][0]
                bar_step = timedelta(seconds=1)
                total_bars = len(bars)

                def _sim_submit_signal(
                    *,
                    exchange: str,
                    tradingsymbol: str,
                    transaction_type: str,
                    quantity: int,
                    order_type: str = "MARKET",
                    product: str = "MIS",
                    price: float = 0.0,
                    reason: str = "",
                ) -> dict:
                    side = transaction_type.upper()
                    fill_px = float(price or 0.0)
                    staleness_note = ""

                    matched_contract = next(
                        (
                            c
                            for c in recorded_options.values()
                            if c["tradingsymbol"] == tradingsymbol
                        ),
                        None,
                    )
                    if matched_contract:
                        asof = self._lookup_option_asof(matched_contract, current_bucket_dt)
                        if asof:
                            opt_ltp, opt_bid, opt_ask, has_trade, age_sec = asof
                            if side == "BUY":
                                fill_px = opt_ask if opt_ask > 0 else opt_ltp
                            else:
                                fill_px = opt_bid if opt_bid > 0 else opt_ltp
                            staleness_note = (
                                f" [tick_age={age_sec}s, {'traded' if has_trade else 'quote'}]"
                            )

                    res = ledger.execute_order(
                        exchange=exchange,
                        tradingsymbol=tradingsymbol,
                        transaction_type=side,
                        quantity=quantity,
                        price=fill_px,
                        spot_reference=current_spot,
                        reason=f"{reason}{staleness_note}".strip(),
                    )
                    strat.signals_emitted += 1
                    return res

                strat.submit_signal = _sim_submit_signal

                if is_declarative:
                    strat._spot_token = spot_token
                    strat._is_backtest = True
                    strat._candles = {tf: [] for tf in TIMEFRAME_SECONDS}
                    strat._current_buckets = {}
                    strat._prev_rule_vals = {}
                    strat._open_legs = {}
                    strat._peak_pnl = 0.0
                    strat._entries_today = 0
                    strat._entry_date = None
                    strat._last_exit_ts = 0.0
                    def _sim_resolve_leg_contract(leg: LegSpec, spot: float) -> dict:
                        opt_exch = OPT_EXCHANGE_MAP.get(strat.definition.underlying, "NFO")
                        candidates: list[dict] = []
                        prices: dict[int, float] = {}
                        for c in recorded_options.values():
                            if c["instrument_type"] != leg.option_type:
                                continue
                            asof = self._lookup_option_asof(c, current_bucket_dt)
                            if asof is not None and asof[4] <= 300:
                                candidates.append(c)
                                prices[int(c["instrument_token"])] = asof[0]

                        if not candidates:
                            raise ValueError(
                                f"No recorded {leg.option_type} ticks available at {current_bucket_dt.astimezone(IST).isoformat()}."
                            )

                        strikes = sorted({float(c["strike"]) for c in candidates if float(c["strike"]) > 0})
                        step = (
                            min(strikes[i + 1] - strikes[i] for i in range(len(strikes) - 1))
                            if len(strikes) > 1
                            else (100.0 if strat.definition.underlying in ("BANKNIFTY", "SENSEX") else 50.0)
                        )
                        mode = leg.strike.mode
                        if mode == "FIXED" and leg.strike.fixed_strike is not None:
                            chosen = min(candidates, key=lambda c: abs(float(c["strike"]) - leg.strike.fixed_strike))
                        elif mode in ("ATM", "ITM", "OTM", "OFFSET"):
                            if mode == "ATM":
                                target_strike = round(spot / step) * step
                            elif mode == "OFFSET":
                                target_strike = round((spot + leg.strike.offset) / step) * step
                            elif mode == "ITM":
                                shift = step * leg.strike.steps
                                target_strike = round((spot - shift if leg.option_type == "CE" else spot + shift) / step) * step
                            else:
                                shift = step * leg.strike.steps
                                target_strike = round((spot + shift if leg.option_type == "CE" else spot - shift) / step) * step
                            chosen = min(candidates, key=lambda c: abs(float(c["strike"]) - target_strike))
                        elif mode == "PREMIUM" and leg.strike.target_premium is not None:
                            target_px = float(leg.strike.target_premium)
                            chosen = min(candidates, key=lambda c: abs(prices.get(int(c["instrument_token"]), 0.0) - target_px))
                        elif mode == "DELTA" and leg.strike.target_delta is not None:
                            target_abs_delta = abs(float(leg.strike.target_delta))
                            exp_str = candidates[0].get("expiry") or (current_bucket_dt + timedelta(days=3)).strftime("%Y-%m-%d")
                            tte = _time_to_expiry_years(exp_str)

                            def _delta_diff(c: dict) -> float:
                                tok = int(c["instrument_token"])
                                px = prices.get(tok, 0.0)
                                k = float(c["strike"])
                                iv = solve_implied_volatility(px, spot, k, tte, leg.option_type) if px > 0 else 0.16
                                g = black76_price_and_greeks(spot, k, tte, iv, leg.option_type)
                                return abs(abs(g["delta"]) - target_abs_delta)

                            chosen = min(candidates, key=_delta_diff)
                        else:
                            chosen = min(candidates, key=lambda c: abs(float(c["strike"]) - spot))

                        return {
                            "exchange": chosen.get("exchange") or opt_exch,
                            "tradingsymbol": chosen["tradingsymbol"],
                            "instrument_token": int(chosen["instrument_token"]),
                            "lot_size": int(chosen["lot_size"]),
                        }

                    def _sim_close_single_leg(leg_id: str, reason: str) -> None:
                        leg = strat._open_legs.get(leg_id)
                        if not leg:
                            return
                        exit_tx = "SELL" if leg["action"] == "BUY" else "BUY"
                        _sim_submit_signal(
                            exchange=leg["exchange"],
                            tradingsymbol=leg["tradingsymbol"],
                            transaction_type=exit_tx,
                            quantity=int(leg["quantity"]),
                            product=leg["product"],
                            reason=reason,
                        )
                        del strat._open_legs[leg_id]
                        if not strat._open_legs:
                            strat._last_exit_ts = current_bucket_dt.timestamp()

                    strat._resolve_leg_contract = _sim_resolve_leg_contract
                    strat._close_single_leg = _sim_close_single_leg
                else:
                    strat.on_start()
                    if isinstance(strat, EquityTickBreakout):
                        strat._token_to_symbol = {spot_token: symbol}
                    elif isinstance(strat, NiftyCandleMomentumOptions):
                        strat._nifty_token = spot_token

                        def _pick_recorded_option(spot: float, option_type: str) -> dict | None:
                            candidates = []
                            for c in recorded_options.values():
                                if c["instrument_type"] != option_type:
                                    continue
                                asof = self._lookup_option_asof(c, current_bucket_dt)
                                if asof is not None and asof[4] <= 300:
                                    candidates.append(c)
                            if not candidates:
                                return None
                            return min(candidates, key=lambda c: abs(float(c["strike"]) - spot))

                        strat._pick_atm_option = _pick_recorded_option
                # [minute_key, open, high, low, close, last_ts, last_bucket_end_dt, volume]
                minute_bucket: list[Any] | None = None

                for bucket_dt, ts, o_px, h_px, l_px, c_px, vol in bars:
                    minute_key = bucket_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")

                    if minute_bucket is not None and minute_bucket[0] != minute_key:
                        current_bucket_dt = minute_bucket[6]
                        ledger.current_timestamp = minute_bucket[5]
                        strat.on_candle(
                            {
                                "instrument_token": spot_token,
                                "minute": minute_bucket[0],
                                "open": minute_bucket[1],
                                "high": minute_bucket[2],
                                "low": minute_bucket[3],
                                "close": minute_bucket[4],
                                "volume": minute_bucket[7],
                            }
                        )
                        minute_bucket = None

                    bucket_end_dt = bucket_dt + bar_step
                    current_bucket_dt = bucket_end_dt
                    ledger.current_timestamp = ts

                    if isinstance(strat, NiftyCandleMomentumOptions) and strat._open_option_symbol:
                        opt_tok = strat._open_option_token
                        contract = recorded_options.get(opt_tok) if opt_tok else None
                        if contract:
                            asof = self._lookup_option_asof(contract, bucket_end_dt)
                            if asof:
                                mark_bid = asof[1] if asof[1] > 0 else asof[0]
                                ledger.update_mark(strat._open_option_symbol, mark_bid)
                                strat.on_tick(
                                    {
                                        "instrument_token": opt_tok,
                                        "ltp": mark_bid,
                                        "updated_at": ts,
                                        "exchange_timestamp": ts,
                                    }
                                )
                    elif is_declarative and strat._open_legs:
                        for leg in list(strat._open_legs.values()):
                            opt_tok = int(leg["instrument_token"])
                            contract = recorded_options.get(opt_tok)
                            if contract:
                                asof = self._lookup_option_asof(contract, bucket_end_dt)
                                if asof:
                                    mark_px = (
                                        (asof[1] if asof[1] > 0 else asof[0])
                                        if leg["action"] == "BUY"
                                        else (asof[2] if asof[2] > 0 else asof[0])
                                    )
                                    ledger.update_mark(leg["tradingsymbol"], mark_px)
                                    strat.on_tick(
                                        {
                                            "instrument_token": opt_tok,
                                            "ltp": mark_px,
                                            "updated_at": ts,
                                            "exchange_timestamp": ts,
                                        }
                                    )

                    path = (o_px, h_px, l_px, c_px) if c_px >= o_px else (o_px, l_px, h_px, c_px)
                    for px in path:
                        current_spot = px
                        ledger.update_mark(symbol, px)
                        strat.ticks_processed += 1
                        strat.on_tick(
                            {
                                "instrument_token": spot_token,
                                "ltp": px,
                                "volume": vol,
                                "updated_at": ts,
                                "exchange_timestamp": ts,
                            }
                        )

                    if minute_bucket is None:
                        minute_bucket = [
                            minute_key,
                            o_px,
                            h_px,
                            l_px,
                            c_px,
                            ts,
                            bucket_end_dt,
                            vol,
                        ]
                    else:
                        if h_px > minute_bucket[2]:
                            minute_bucket[2] = h_px
                        if l_px < minute_bucket[3]:
                            minute_bucket[3] = l_px
                        minute_bucket[4] = c_px
                        minute_bucket[5] = ts
                        minute_bucket[6] = bucket_end_dt
                        minute_bucket[7] += vol

                    ledger.record_equity(ts, spot_reference=c_px)
                if bars:
                    last_bucket_dt, last_ts, _, _, _, last_close, _ = bars[-1]
                    current_bucket_dt = last_bucket_dt + bar_step
                    ledger.current_timestamp = last_ts
                    for pos in list(ledger.positions.values()):
                        nq = pos["net_qty"]
                        if nq != 0:
                            _sim_submit_signal(
                                exchange=pos["exchange"],
                                tradingsymbol=pos["tradingsymbol"],
                                transaction_type="SELL" if nq > 0 else "BUY",
                                quantity=abs(nq),
                                reason="End of Tick Replay Square-Off",
                            )
                    ledger.record_equity(last_ts, spot_reference=last_close)

                metrics = self._compute_metrics(
                    req.initial_capital,
                    ledger,
                    bar_seconds=1,
                )
                run_id = f"BT-{uuid.uuid4().hex[:10].upper()}"
                created_at = utc_now()
                data_source = "local_ticks"

                curve = ledger.equity_curve
                if len(curve) > 150:
                    step = max(1, len(curve) // 150)
                    curve = curve[::step] + [curve[-1]]

                recent_trades = ledger.trades[-100:]
                strat_id_val = strat.strategy_id
                strat_params_copy = dict(strat.params)
                effective_interval = "1second"

                with db_session() as conn:
                    conn.execute(
                        """
                        INSERT INTO backtest_runs (
                            run_id, strategy_id, exchange, tradingsymbol, interval,
                            days, data_source, initial_capital, final_equity, net_pnl,
                            return_pct, total_orders, win_rate_pct, profit_factor,
                            max_drawdown_pct, sharpe_ratio, params_json,
                            metrics_json, equity_curve_json, trades_json, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            run_id,
                            strat_id_val,
                            exchange,
                            symbol,
                            effective_interval,
                            req.days,
                            data_source,
                            metrics["initial_capital"],
                            metrics["final_equity"],
                            metrics["net_pnl"],
                            metrics["return_pct"],
                            metrics["total_orders"],
                            metrics["win_rate_pct"],
                            metrics["profit_factor"],
                            metrics["max_drawdown_pct"],
                            metrics["sharpe_ratio"],
                            json.dumps(strat_params_copy),
                            json.dumps(metrics),
                            json.dumps(curve),
                            json.dumps(recent_trades),
                            created_at,
                        ),
                    )

                log_audit_event(
                    "BACKTEST_COMPLETED",
                    f"Local Tick Backtest {run_id} ({strat_id_val} on {symbol}, 1s->1m): "
                    f"Net P&L ₹{metrics['net_pnl']:+.2f} ({metrics['return_pct']:+.2f}%), "
                    f"Orders={metrics['total_orders']}, WinRate={metrics['win_rate_pct']}%",
                )

                return {
                    "run_id": run_id,
                    "strategy_id": strat_id_val,
                    "exchange": exchange,
                    "tradingsymbol": symbol,
                    "interval": effective_interval,
                    "days": req.days,
                    "bars_replayed": total_bars,
                    "data_source": data_source,
                    "params": strat_params_copy,
                    "metrics": metrics,
                    "equity_curve": curve,
                    "trades": recent_trades,
                    "created_at": created_at,
                }
            finally:
                bars.clear()
                recorded_options.clear()
                if ledger is not None:
                    ledger.equity_curve.clear()
                    ledger.trades.clear()
                    ledger.positions.clear()
                    ledger.last_prices.clear()
                    ledger.option_anchor.clear()
                strat = None
                _release_os_memory()


local_tick_backtester = LocalTickBacktestEngine()
