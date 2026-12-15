import bisect
import json
import math
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from backtester import BacktestRequest, SimulatedBrokerLedger
from database import db_session, log_audit_event, utc_now
from instrument_master import lookup_instrument
from strategy_engine import EquityTickBreakout, NiftyCandleMomentumOptions
from tick_collector import market_data_storage

IST = ZoneInfo("Asia/Kolkata")

INTERVAL_SQL_MAP = {
    "1second": "1 second",
    "5second": "5 seconds",
    "15second": "15 seconds",
    "30second": "30 seconds",
    "1minute": "1 minute",
    "minute": "1 minute",
}

INTERVAL_SECONDS_MAP = {
    "1second": 1,
    "5second": 5,
    "15second": 15,
    "30second": 30,
    "1minute": 60,
    "minute": 60,
}


def _parse_strike_from_symbol(symbol: str) -> float | None:
    if not symbol or not (symbol.endswith("CE") or symbol.endswith("PE")):
        return None
    digits = "".join(ch for ch in symbol[:-2] if ch.isdigit())
    if len(digits) >= 5:
        return float(digits[-5:])
    return None


class LocalTickBacktestEngine:
    """
    High-frequency replay engine backed by TimescaleDB `market_ticks`.
    - Active-ticks-only time_bucket candles (no synthetic gapfilling).
    - Spot-driven master clock for options momentum strategies.
    - Best-ask entry fills, best-bid SL/TP & exit fills with as-of option lookup.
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
            raise ValueError(f"Unsupported strategy_id for local tick backtest: {strategy_id}")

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

    def _load_active_bucket_candles(
        self,
        pool,
        *,
        role: str,
        symbol: str,
        bucket_sql: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT
                time_bucket(%s::interval, exchange_timestamp) AS bucket,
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
        candles: list[dict[str, Any]] = []
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (bucket_sql, role, symbol, start_dt, end_dt))
                for bucket_dt, o_px, h_px, l_px, c_px, cnt in cur.fetchall():
                    candles.append(
                        {
                            "bucket_dt": bucket_dt,
                            "date": bucket_dt.astimezone(IST).isoformat(),
                            "open": float(o_px),
                            "high": float(h_px),
                            "low": float(l_px),
                            "close": float(c_px),
                            "volume": int(cnt),
                        }
                    )
        return candles
    def _load_recorded_options(
        self,
        pool,
        start_dt: datetime,
        end_dt: datetime,
    ) -> dict[int, dict[str, Any]]:
        """
        Discovers all recorded CE/PE contracts in the replay window and loads their
        ordered tick series for fast as-of lookups (exchange_timestamp <= spot_bucket).
        """
        sql = """
            SELECT
                instrument_token,
                trading_symbol,
                instrument_role,
                exchange_timestamp,
                last_trade_time,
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
                for tok, sym, role, exch_ts, ltt, ltp, bid, ask in cur.fetchall():
                    tok_int = int(tok)
                    entry = contracts.get(tok_int)
                    if entry is None:
                        inst = lookup_instrument("NFO", sym)
                        lot_size = int(inst["lot_size"]) if inst and inst.get("lot_size") else 65
                        strike = (
                            float(inst["strike"])
                            if inst and inst.get("strike")
                            else (_parse_strike_from_symbol(sym) or 0.0)
                        )
                        entry = {
                            "instrument_token": tok_int,
                            "tradingsymbol": sym,
                            "instrument_type": role,
                            "strike": strike,
                            "lot_size": lot_size,
                            "timestamps": [],
                            "ticks": [],
                        }
                        contracts[tok_int] = entry

                    entry["timestamps"].append(exch_ts)
                    entry["ticks"].append(
                        {
                            "exchange_timestamp": exch_ts,
                            "last_trade_time": ltt,
                            "ltp": float(ltp),
                            "best_bid": float(bid) if bid and float(bid) > 0 else None,
                            "best_ask": float(ask) if ask and float(ask) > 0 else None,
                        }
                    )
        return contracts

    @staticmethod
    def _lookup_option_asof(
        contract: dict[str, Any], target_dt: datetime
    ) -> tuple[dict[str, Any] | None, float | None]:
        ts_list = contract["timestamps"]
        idx = bisect.bisect_right(ts_list, target_dt) - 1
        if idx < 0:
            return None, None
        tick = contract["ticks"][idx]
        age_sec = max(0.0, (target_dt - tick["exchange_timestamp"]).total_seconds())
        return tick, round(age_sec, 1)

    def _compute_metrics(
        self,
        initial_capital: float,
        ledger: SimulatedBrokerLedger,
        bar_seconds: int,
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
            pool = self._get_pool()
            bucket_sql = INTERVAL_SQL_MAP.get(req.interval)
            if not bucket_sql:
                raise ValueError(
                    f"Unsupported interval '{req.interval}' for local ticks. "
                    f"Choose from: {', '.join(INTERVAL_SQL_MAP.keys())}."
                )

            sid = req.strategy_id.strip().upper()
            exchange = req.exchange.strip().upper()
            symbol = req.tradingsymbol.strip().upper()
            if sid == "NIFTY_1M_MOMENTUM_OPT" and symbol not in ("NIFTY 50", "NIFTY"):
                symbol = "NIFTY 50"
                exchange = "NSE"

            role = "SPOT" if symbol in ("NIFTY 50", "NIFTY BANK") else "CE"
            if symbol.endswith("PE"):
                role = "PE"

            override_params = dict(req.params or {})
            if sid == "EQUITY_TICK_BREAKOUT" and "symbols" not in override_params:
                override_params["symbols"] = [symbol]

            strat = self._build_strategy_clone(sid, override_params)

            start_dt, end_dt = self._resolve_time_bounds(
                pool,
                role=role,
                symbol=symbol,
                days=req.days,
                start_time=start_time,
                end_time=end_time,
            )

            candles = self._load_active_bucket_candles(
                pool,
                role=role,
                symbol=symbol,
                bucket_sql=bucket_sql,
                start_dt=start_dt,
                end_dt=end_dt,
            )
            if not candles:
                raise ValueError(
                    f"No active tick candles found for {symbol} between "
                    f"{start_dt.astimezone(IST).isoformat()} and {end_dt.astimezone(IST).isoformat()}."
                )

            recorded_options = (
                self._load_recorded_options(pool, start_dt, end_dt)
                if sid == "NIFTY_1M_MOMENTUM_OPT"
                else {}
            )

            ledger = SimulatedBrokerLedger(
                initial_capital=req.initial_capital,
                slippage_bps=0.0,
                brokerage_per_order=req.brokerage_per_order,
            )
            spot_token = 256265
            strat.on_start()
            if isinstance(strat, EquityTickBreakout):
                strat._token_to_symbol = {spot_token: symbol}
            elif isinstance(strat, NiftyCandleMomentumOptions):
                strat._nifty_token = spot_token

            current_spot = 0.0
            current_bucket_dt = candles[0]["bucket_dt"]

            def _pick_recorded_option(spot: float, option_type: str) -> dict | None:
                candidates = []
                for c in recorded_options.values():
                    if c["instrument_type"] != option_type:
                        continue
                    tick, age_sec = self._lookup_option_asof(c, current_bucket_dt)
                    if tick is not None and age_sec is not None and age_sec <= 300:
                        candidates.append(c)
                if not candidates:
                    return None
                return min(candidates, key=lambda c: abs(float(c["strike"]) - spot))

            if isinstance(strat, NiftyCandleMomentumOptions):
                strat._pick_atm_option = _pick_recorded_option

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
                    opt_tick, age_sec = self._lookup_option_asof(
                        matched_contract, current_bucket_dt
                    )
                    if opt_tick:
                        if side == "BUY":
                            fill_px = opt_tick["best_ask"] or opt_tick["ltp"]
                        else:
                            fill_px = opt_tick["best_bid"] or opt_tick["ltp"]
                        has_trade = opt_tick["last_trade_time"] is not None
                        staleness_note = f" [tick_age={age_sec}s, {'traded' if has_trade else 'quote'}]"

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

            minute_bucket: dict[str, Any] | None = None

            for bar in candles:
                ts = bar["date"]
                minute_key = bar["bucket_dt"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
                o_px = float(bar["open"])
                h_px = float(bar["high"])
                l_px = float(bar["low"])
                c_px = float(bar["close"])
                vol = int(bar.get("volume") or 0)

                if minute_bucket is not None and minute_bucket["minute"] != minute_key:
                    current_bucket_dt = minute_bucket["last_bucket_end_dt"]
                    ledger.current_timestamp = minute_bucket["last_ts"]
                    strat.on_candle(
                        {
                            "instrument_token": spot_token,
                            "minute": minute_bucket["minute"],
                            "open": minute_bucket["open"],
                            "high": minute_bucket["high"],
                            "low": minute_bucket["low"],
                            "close": minute_bucket["close"],
                            "volume": minute_bucket["volume"],
                        }
                    )
                    minute_bucket = None

                bucket_end_dt = bar["bucket_dt"] + timedelta(
                    seconds=INTERVAL_SECONDS_MAP[req.interval]
                )
                current_bucket_dt = bucket_end_dt
                ledger.current_timestamp = ts

                if isinstance(strat, NiftyCandleMomentumOptions) and strat._open_option_symbol:
                    opt_tok = strat._open_option_token
                    contract = recorded_options.get(opt_tok) if opt_tok else None
                    if contract:
                        opt_tick, _ = self._lookup_option_asof(contract, bucket_end_dt)
                        if opt_tick:
                            mark_bid = opt_tick["best_bid"] or opt_tick["ltp"]
                            ledger.update_mark(strat._open_option_symbol, mark_bid)
                            strat.on_tick(
                                {
                                    "instrument_token": opt_tok,
                                    "ltp": mark_bid,
                                    "exchange_timestamp": ts,
                                }
                            )

                path = [o_px, h_px, l_px, c_px] if c_px >= o_px else [o_px, l_px, h_px, c_px]
                for px in path:
                    current_spot = px
                    ledger.update_mark(symbol, px)
                    strat.ticks_processed += 1
                    strat.on_tick(
                        {
                            "instrument_token": spot_token,
                            "ltp": px,
                            "volume": vol,
                            "exchange_timestamp": ts,
                        }
                    )

                if minute_bucket is None:
                    minute_bucket = {
                        "minute": minute_key,
                        "open": o_px,
                        "high": h_px,
                        "low": l_px,
                        "close": c_px,
                        "volume": vol,
                        "last_ts": ts,
                        "last_bucket_end_dt": bucket_end_dt,
                    }
                else:
                    minute_bucket["high"] = max(minute_bucket["high"], h_px)
                    minute_bucket["low"] = min(minute_bucket["low"], l_px)
                    minute_bucket["close"] = c_px
                    minute_bucket["volume"] += vol
                    minute_bucket["last_ts"] = ts
                    minute_bucket["last_bucket_end_dt"] = bucket_end_dt

                ledger.record_equity(ts, spot_reference=c_px)
            if candles:
                last_bar = candles[-1]
                last_end_dt = last_bar["bucket_dt"] + timedelta(
                    seconds=INTERVAL_SECONDS_MAP[req.interval]
                )
                current_bucket_dt = last_end_dt
                ledger.current_timestamp = last_bar["date"]
                last_close = float(last_bar["close"])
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
                ledger.record_equity(last_bar["date"], spot_reference=last_close)
            metrics = self._compute_metrics(
                req.initial_capital,
                ledger,
                bar_seconds=INTERVAL_SECONDS_MAP[req.interval],
            )
            run_id = f"BT-{uuid.uuid4().hex[:10].upper()}"
            created_at = utc_now()
            data_source = "local_ticks"

            curve = ledger.equity_curve
            if len(curve) > 150:
                step = max(1, len(curve) // 150)
                curve = curve[::step] + [curve[-1]]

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
                        strat.strategy_id,
                        exchange,
                        symbol,
                        req.interval,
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
                        json.dumps(strat.params),
                        json.dumps(metrics),
                        json.dumps(curve),
                        json.dumps(ledger.trades[-100:]),
                        created_at,
                    ),
                )

            log_audit_event(
                "BACKTEST_COMPLETED",
                f"Local Tick Backtest {run_id} ({strat.strategy_id} on {symbol}, {req.interval}): "
                f"Net P&L ₹{metrics['net_pnl']:+.2f} ({metrics['return_pct']:+.2f}%), "
                f"Orders={metrics['total_orders']}, WinRate={metrics['win_rate_pct']}%",
            )

            return {
                "run_id": run_id,
                "strategy_id": strat.strategy_id,
                "exchange": exchange,
                "tradingsymbol": symbol,
                "interval": req.interval,
                "days": req.days,
                "bars_replayed": len(candles),
                "data_source": data_source,
                "params": strat.params,
                "metrics": metrics,
                "equity_curve": curve,
                "trades": ledger.trades[-100:],
                "created_at": created_at,
            }


local_tick_backtester = LocalTickBacktestEngine()
