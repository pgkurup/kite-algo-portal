import json
import math
import random
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from pydantic import BaseModel

from auth_service import get_kite_client
from database import db_session, log_audit_event, utc_now
from instrument_master import lookup_instrument, get_option_expiries, get_option_chain
from strategy_engine import EquityTickBreakout, NiftyCandleMomentumOptions


class BacktestRequest(BaseModel):
    strategy_id: str
    exchange: str = "NSE"
    tradingsymbol: str = "NIFTY 50"
    interval: str = "minute"  # minute | 3minute | 5minute | 15minute | day
    days: int = 5
    initial_capital: float = 100000.0
    slippage_bps: float = 2.0
    brokerage_per_order: float = 20.0
    params: dict[str, Any] = {}
    use_synthetic_fallback: bool = True


class SimulatedBrokerLedger:
    """
    Isolated in-memory OMS + fill simulator for zero-side-effect historical replay.
    """

    def __init__(
        self,
        initial_capital: float,
        slippage_bps: float = 2.0,
        brokerage_per_order: float = 20.0,
    ):
        self.initial_capital = float(initial_capital)
        self.cash = float(initial_capital)
        self.slippage_bps = float(slippage_bps)
        self.brokerage_per_order = float(brokerage_per_order)
        self.positions: dict[str, dict[str, Any]] = {}
        self.last_prices: dict[str, float] = {}
        self.trades: list[dict[str, Any]] = []
        self.equity_curve: list[dict[str, Any]] = []
        self.current_timestamp: str = utc_now()

    def update_mark(self, tradingsymbol: str, price: float) -> None:
        if price > 0:
            self.last_prices[tradingsymbol] = float(price)

    def _estimate_option_premium(self, tradingsymbol: str, spot: float) -> float:
        """
        Estimates a realistic option premium from spot when replaying NIFTY 50 index candles
        without separate historical option chain bars.
        """
        if spot <= 0:
            return 100.0
        try:
            if tradingsymbol.endswith("CE"):
                digits = "".join(ch for ch in tradingsymbol[:-2] if ch.isdigit())
                strike = float(digits[-5:]) if len(digits) >= 5 else spot
                intrinsic = max(0.0, spot - strike)
                time_val = max(25.0, spot * 0.0045 * math.exp(-abs(spot - strike) / (spot * 0.015)))
                return round(intrinsic + time_val, 2)
            if tradingsymbol.endswith("PE"):
                digits = "".join(ch for ch in tradingsymbol[:-2] if ch.isdigit())
                strike = float(digits[-5:]) if len(digits) >= 5 else spot
                intrinsic = max(0.0, strike - spot)
                time_val = max(25.0, spot * 0.0045 * math.exp(-abs(spot - strike) / (spot * 0.015)))
                return round(intrinsic + time_val, 2)
        except Exception:
            pass
        return round(max(35.0, spot * 0.005), 2)

    def execute_order(
        self,
        *,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        price: float = 0.0,
        spot_reference: float = 0.0,
    ) -> dict[str, Any]:
        side = transaction_type.upper()
        qty = int(quantity)
        raw_px = float(price or 0.0)
        if raw_px <= 0:
            raw_px = self.last_prices.get(tradingsymbol, 0.0)
        if raw_px <= 0 and spot_reference > 0:
            raw_px = self._estimate_option_premium(tradingsymbol, spot_reference)
        if raw_px <= 0:
            raw_px = 100.0

        slip = raw_px * (self.slippage_bps / 10000.0)
        fill_px = round(raw_px + slip if side == "BUY" else max(0.05, raw_px - slip), 2)
        self.last_prices[tradingsymbol] = fill_px

        key = f"{exchange}:{tradingsymbol}"
        pos = self.positions.setdefault(
            key,
            {
                "exchange": exchange,
                "tradingsymbol": tradingsymbol,
                "net_qty": 0,
                "avg_price": 0.0,
                "realized_pnl": 0.0,
            },
        )

        signed_qty = qty if side == "BUY" else -qty
        old_qty = pos["net_qty"]
        old_avg = pos["avg_price"]
        trade_pnl = 0.0

        if old_qty == 0 or (old_qty > 0 and signed_qty > 0) or (old_qty < 0 and signed_qty < 0):
            total_qty = abs(old_qty) + abs(signed_qty)
            pos["avg_price"] = (
                ((abs(old_qty) * old_avg) + (abs(signed_qty) * fill_px)) / total_qty
                if total_qty > 0
                else 0.0
            )
            pos["net_qty"] = old_qty + signed_qty
        else:
            closing_qty = min(abs(old_qty), abs(signed_qty))
            if old_qty > 0:
                trade_pnl = (fill_px - old_avg) * closing_qty
            else:
                trade_pnl = (old_avg - fill_px) * closing_qty

            pos["realized_pnl"] += trade_pnl
            new_qty = old_qty + signed_qty
            pos["net_qty"] = new_qty
            if new_qty == 0:
                pos["avg_price"] = 0.0
            elif (old_qty > 0 and new_qty < 0) or (old_qty < 0 and new_qty > 0):
                pos["avg_price"] = fill_px

        net_trade_pnl = round(trade_pnl - self.brokerage_per_order, 2)
        self.cash += trade_pnl - self.brokerage_per_order

        trade_record = {
            "timestamp": self.current_timestamp,
            "exchange": exchange,
            "tradingsymbol": tradingsymbol,
            "side": side,
            "quantity": qty,
            "fill_price": fill_px,
            "gross_pnl": round(trade_pnl, 2),
            "fees": round(self.brokerage_per_order, 2),
            "net_pnl": net_trade_pnl,
            "is_close": old_qty != 0 and ((old_qty > 0 and side == "SELL") or (old_qty < 0 and side == "BUY")),
        }
        self.trades.append(trade_record)
        return {"status": "COMPLETE", "average_price": fill_px, "filled_qty": qty}

    def total_equity(self, spot_reference: float = 0.0) -> float:
        unrealized = 0.0
        for pos in self.positions.values():
            nq = pos["net_qty"]
            if nq == 0:
                continue
            sym = pos["tradingsymbol"]
            mark = self.last_prices.get(sym, 0.0)
            if spot_reference > 0 and (sym.endswith("CE") or sym.endswith("PE")):
                mark = self._estimate_option_premium(sym, spot_reference)
                self.last_prices[sym] = mark
            if mark <= 0:
                mark = pos["avg_price"]
            unrealized += (mark - pos["avg_price"]) * nq
        return round(self.cash + unrealized, 2)

    def record_equity(self, timestamp: str, spot_reference: float = 0.0) -> None:
        self.equity_curve.append(
            {
                "timestamp": timestamp,
                "equity": self.total_equity(spot_reference),
            }
        )


class BacktestEngine:
    def __init__(self):
        self._lock = threading.Lock()

    def _build_strategy_clone(self, strategy_id: str, override_params: dict[str, Any]):
        sid = strategy_id.strip().upper()
        if sid == "EQUITY_TICK_BREAKOUT":
            strat = EquityTickBreakout()
        elif sid == "NIFTY_1M_MOMENTUM_OPT":
            strat = NiftyCandleMomentumOptions()
        else:
            raise ValueError(f"Unsupported strategy_id for backtest: {strategy_id}")

        strat.params.update(override_params or {})
        strat.status = "RUNNING"
        return strat

    def _generate_synthetic_candles(
        self, base_price: float, interval: str, days: int
    ) -> list[dict[str, Any]]:
        bars_per_day = {
            "minute": 75,
            "3minute": 50,
            "5minute": 40,
            "15minute": 25,
            "day": 1,
        }.get(interval, 60)
        step_minutes = {
            "minute": 1,
            "3minute": 3,
            "5minute": 5,
            "15minute": 15,
            "day": 1440,
        }.get(interval, 1)

        total_bars = max(30, min(days * bars_per_day, 1500))
        rng = random.Random(42)
        px = float(base_price or 23000.0)
        start_dt = datetime.now(timezone.utc) - timedelta(minutes=total_bars * step_minutes)

        candles = []
        for i in range(total_bars):
            ts = (start_dt + timedelta(minutes=i * step_minutes)).isoformat()
            # Periodic momentum waves so breakout & momentum strategies trigger realistic trades
            wave = math.sin(i / 9.0) * (px * 0.0022)
            noise = rng.gauss(0, px * 0.0014)
            open_px = round(px, 2)
            close_px = round(max(10.0, open_px + wave + noise), 2)
            high_px = round(max(open_px, close_px) + abs(rng.gauss(0, px * 0.0008)), 2)
            low_px = round(max(5.0, min(open_px, close_px) - abs(rng.gauss(0, px * 0.0008))), 2)
            candles.append(
                {
                    "date": ts,
                    "open": open_px,
                    "high": high_px,
                    "low": low_px,
                    "close": close_px,
                    "volume": rng.randint(15000, 120000),
                }
            )
            px = close_px
        return candles

    def _load_candles(
        self,
        exchange: str,
        tradingsymbol: str,
        interval: str,
        days: int,
        use_synthetic_fallback: bool,
    ) -> tuple[int, list[dict[str, Any]], str]:
        inst = lookup_instrument(exchange, tradingsymbol)
        token = int(inst["instrument_token"]) if inst else 256265
        base_price = float(inst["last_price"]) if inst and inst.get("last_price") else 0.0
        if base_price <= 0:
            base_price = 23000.0 if "NIFTY" in tradingsymbol.upper() else 1500.0

        to_dt = datetime.now(timezone.utc)
        from_dt = to_dt - timedelta(days=max(1, min(int(days), 60)))

        try:
            kite = get_kite_client()
            raw = kite.historical_data(
                instrument_token=token,
                from_date=from_dt,
                to_date=to_dt,
                interval=interval,
            )
            if raw:
                normalized = [
                    {
                        "date": (
                            c["date"].isoformat()
                            if hasattr(c["date"], "isoformat")
                            else str(c["date"])
                        ),
                        "open": float(c["open"]),
                        "high": float(c["high"]),
                        "low": float(c["low"]),
                        "close": float(c["close"]),
                        "volume": int(c.get("volume") or 0),
                    }
                    for c in raw
                ]
                return token, normalized, "KITE_HISTORICAL"
        except Exception as exc:
            if not use_synthetic_fallback:
                raise ValueError(f"Kite historical data unavailable: {exc}")

        if not use_synthetic_fallback:
            raise ValueError("No historical candles returned and synthetic fallback is disabled.")

        return token, self._generate_synthetic_candles(base_price, interval, days), "SYNTHETIC_REPLAY"

    def _compute_metrics(
        self,
        initial_capital: float,
        ledger: SimulatedBrokerLedger,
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

        # Max Drawdown across equity curve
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

        # Annualized Sharpe-like ratio across bar returns
        sharpe = 0.0
        if len(returns) > 2:
            mean_r = sum(returns) / len(returns)
            var_r = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
            std_r = math.sqrt(var_r)
            if std_r > 0:
                sharpe = round((mean_r / std_r) * math.sqrt(252 * 75), 2)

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

    def run_backtest(self, req: BacktestRequest) -> dict[str, Any]:
        with self._lock:
            exchange = req.exchange.strip().upper()
            symbol = req.tradingsymbol.strip().upper()
            if req.strategy_id.upper() == "NIFTY_1M_MOMENTUM_OPT" and symbol not in ("NIFTY 50", "NIFTY"):
                symbol = "NIFTY 50"
                exchange = "NSE"

            override_params = dict(req.params or {})
            if req.strategy_id.upper() == "EQUITY_TICK_BREAKOUT" and "symbols" not in override_params:
                override_params["symbols"] = [symbol]

            strat = self._build_strategy_clone(req.strategy_id, override_params)
            token, candles, data_source = self._load_candles(
                exchange=exchange,
                tradingsymbol=symbol,
                interval=req.interval,
                days=req.days,
                use_synthetic_fallback=req.use_synthetic_fallback,
            )

            ledger = SimulatedBrokerLedger(
                initial_capital=req.initial_capital,
                slippage_bps=req.slippage_bps,
                brokerage_per_order=req.brokerage_per_order,
            )

            # Bind strategy to isolated token map & simulated submit_signal
            strat.on_start()
            if isinstance(strat, EquityTickBreakout):
                strat._token_to_symbol = {token: symbol}
            elif isinstance(strat, NiftyCandleMomentumOptions):
                strat._nifty_token = token

            current_spot = 0.0

            def _sim_submit_signal(
                *,
                exchange: str,
                tradingsymbol: str,
                transaction_type: str,
                quantity: int,
                order_type: str = "MARKET",
                product: str = "MIS",
                price: float = 0.0,
            ) -> dict:
                res = ledger.execute_order(
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    transaction_type=transaction_type,
                    quantity=quantity,
                    price=price,
                    spot_reference=current_spot,
                )
                strat.signals_emitted += 1
                return res

            strat.submit_signal = _sim_submit_signal

            # Fallback option contract picker if offline instruments table has no NFO rows
            if isinstance(strat, NiftyCandleMomentumOptions):
                orig_picker = strat._pick_atm_option

                def _safe_picker(spot: float, option_type: str) -> dict | None:
                    picked = orig_picker(spot, option_type)
                    if picked:
                        return picked
                    strike = int(round(spot / 50.0) * 50)
                    return {
                        "instrument_token": 999000 + strike,
                        "tradingsymbol": f"NIFTY26DEC{strike}{option_type}",
                        "strike": strike,
                        "instrument_type": option_type,
                        "lot_size": 65,
                    }

                strat._pick_atm_option = _safe_picker

            # Replay every bar into both tick path (O -> H/L -> C) and candle path
            for bar in candles:
                ts = bar["date"]
                ledger.current_timestamp = ts
                o_px = float(bar["open"])
                h_px = float(bar["high"])
                l_px = float(bar["low"])
                c_px = float(bar["close"])
                vol = int(bar.get("volume") or 0)

                # Simulate intra-bar path so tick-based strategies see highs & lows
                path = [o_px, h_px, l_px, c_px] if c_px >= o_px else [o_px, l_px, h_px, c_px]
                for px in path:
                    current_spot = px
                    ledger.update_mark(symbol, px)
                    strat.ticks_processed += 1
                    strat.on_tick({"instrument_token": token, "ltp": px, "volume": vol})

                strat.on_candle(
                    {
                        "instrument_token": token,
                        "minute": ts[:16],
                        "open": o_px,
                        "high": h_px,
                        "low": l_px,
                        "close": c_px,
                        "volume": vol,
                    }
                )
                ledger.record_equity(ts, spot_reference=c_px)

            # Square off any open backtest positions on the final bar for clean MTM accounting
            if candles:
                last_bar = candles[-1]
                ledger.current_timestamp = last_bar["date"]
                last_close = float(last_bar["close"])
                for pos in list(ledger.positions.values()):
                    nq = pos["net_qty"]
                    if nq != 0:
                        ledger.execute_order(
                            exchange=pos["exchange"],
                            tradingsymbol=pos["tradingsymbol"],
                            transaction_type="SELL" if nq > 0 else "BUY",
                            quantity=abs(nq),
                            spot_reference=last_close,
                        )
                ledger.record_equity(last_bar["date"], spot_reference=last_close)

            metrics = self._compute_metrics(req.initial_capital, ledger)
            run_id = f"BT-{uuid.uuid4().hex[:10].upper()}"
            created_at = utc_now()

            # Downsample equity curve to max 150 points for fast API/UI rendering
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
                f"Backtest {run_id} ({strat.strategy_id} on {exchange}:{symbol}, {data_source}): "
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

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with db_session() as conn:
            rows = conn.execute(
                """
                SELECT run_id, strategy_id, exchange, tradingsymbol, interval,
                       days, data_source, initial_capital, final_equity, net_pnl,
                       return_pct, total_orders, win_rate_pct, profit_factor,
                       max_drawdown_pct, sharpe_ratio, created_at
                FROM backtest_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_run(self, run_id: str) -> dict[str, Any]:
        with db_session() as conn:
            row = conn.execute(
                "SELECT * FROM backtest_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Backtest run not found: {run_id}")
            item = dict(row)
            item["params"] = json.loads(item.pop("params_json") or "{}")
            item["metrics"] = json.loads(item.pop("metrics_json") or "{}")
            item["equity_curve"] = json.loads(item.pop("equity_curve_json") or "[]")
            item["trades"] = json.loads(item.pop("trades_json") or "[]")
            return item


backtest_engine = BacktestEngine()
