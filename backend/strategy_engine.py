import json
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timezone, timedelta
from typing import Any
from database import db_session, log_audit_event, utc_now
from instrument_master import lookup_instrument, get_option_expiries, get_option_chain
from market_data import market_data
from oms import OrderRequest, place_order, get_trading_mode
from risk_engine import get_risk_limits
from alert_service import alert_service

IST = timezone(timedelta(hours=5, minutes=30))


class BaseStrategy(ABC):
    """
    Standard interface all automated strategies must implement.
    Orders placed via submit_signal() automatically carry strategy_id
    and pass through Phase 2A Pre-Trade Risk Engine checks before OMS execution.
    """

    strategy_id: str = "BASE_STRATEGY"
    name: str = "Base Strategy"
    description: str = ""
    default_params: dict[str, Any] = {}

    def __init__(self):
        self.status: str = "STOPPED"  # STOPPED | RUNNING | PAUSED | ERROR
        self.mode: str | None = None   # PAPER | LIVE | None when STOPPED
        self.params: dict[str, Any] = dict(self.default_params)
        self.last_error: str | None = None
        self.ticks_processed: int = 0
        self.signals_emitted: int = 0
        self.last_signal_at: str | None = None
        self._candle_buckets: dict[int, dict] = {}

    @staticmethod
    def _to_ist(raw_ts: Any) -> datetime:
        if isinstance(raw_ts, datetime):
            return raw_ts.astimezone(IST) if raw_ts.tzinfo else raw_ts.replace(tzinfo=IST)
        if raw_ts:
            try:
                dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
            except ValueError:
                pass
        return datetime.now(IST)

    @abstractmethod
    def get_subscriptions(self) -> list[int]:
        """Return instrument_tokens this strategy needs subscribed on KiteTicker."""
        return []

    def on_start(self) -> None:
        """Called when strategy transitions to RUNNING."""
        pass

    def on_stop(self) -> None:
        """Called when strategy transitions to STOPPED."""
        pass

    def on_pause(self) -> None:
        """Called when strategy transitions to PAUSED."""
        pass

    def on_tick(self, tick: dict) -> None:
        """Called on every incoming tick for subscribed tokens."""
        pass

    def on_candle(self, candle: dict) -> None:
        """Called whenever a 1-minute OHLCV candle closes for a subscribed token."""
        pass

    def _process_tick_and_candle(self, tick: dict) -> None:
        self.ticks_processed += 1
        self.on_tick(tick)

        token = int(tick["instrument_token"])
        ltp = float(tick.get("ltp") or 0.0)
        if ltp <= 0:
            return

        raw_ts = tick.get("exchange_timestamp") or tick.get("timestamp")
        now = self._to_ist(raw_ts)
        minute_key = now.strftime("%Y-%m-%dT%H:%M%z")
        bucket = self._candle_buckets.get(token)

        if bucket is None:
            self._candle_buckets[token] = {
                "instrument_token": token,
                "minute": minute_key,
                "open": ltp,
                "high": ltp,
                "low": ltp,
                "close": ltp,
                "volume": int(tick.get("volume") or 0),
            }
        elif bucket["minute"] == minute_key:
            bucket["high"] = max(bucket["high"], ltp)
            bucket["low"] = min(bucket["low"], ltp)
            bucket["close"] = ltp
            bucket["volume"] = int(tick.get("volume") or bucket["volume"])
        else:
            closed_candle = dict(bucket)
            self._candle_buckets[token] = {
                "instrument_token": token,
                "minute": minute_key,
                "open": ltp,
                "high": ltp,
                "low": ltp,
                "close": ltp,
                "volume": int(tick.get("volume") or 0),
            }
            self.on_candle(closed_candle)

    def submit_signal(
        self,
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
        """
        Routes a strategy trade signal through the Risk Engine + OMS.
        Blocked immediately if Kill Switch is active or strategy is not RUNNING.
        """
        if self.status != "RUNNING":
            raise ValueError(f"Strategy {self.strategy_id} is {self.status}; order rejected.")

        active_mode = self.mode or get_trading_mode()
        limits = get_risk_limits(mode=active_mode)
        if limits.get("kill_switch_active"):
            raise ValueError("Kill Switch is active; strategy order blocked.")

        req = OrderRequest(
            strategy_id=self.strategy_id,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            quantity=quantity,
            order_type=order_type,
            product=product,
            price=price,
            mode=active_mode,
        )

        result = place_order(req)
        self.signals_emitted += 1
        self.last_signal_at = utc_now()
        reason_suffix = f" ({reason})" if reason else ""
        log_audit_event(
            "STRATEGY_ORDER",
            f"[{self.strategy_id}] {transaction_type} {quantity} {exchange}:{tradingsymbol}{reason_suffix} -> {result.get('status')}",
        )
        return result


# ---------------------------------------------------------------------------
# Built-In Strategy 1: Equity Intraday Tick Breakout
# ---------------------------------------------------------------------------
class EquityTickBreakout(BaseStrategy):
    strategy_id = "EQUITY_TICK_BREAKOUT"
    name = "NSE Equity Tick Breakout"
    description = (
        "Tracks opening reference price on liquid NSE stocks and enters a momentum "
        "long/short when price moves beyond threshold_pct, exiting at target_pct or sl_pct."
    )
    default_params = {
        "symbols": ["INFY", "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK"],
        "quantity": 5,
        "threshold_pct": 0.6,
        "target_pct": 1.0,
        "sl_pct": 0.5,
        "product": "MIS",
    }

    def __init__(self):
        super().__init__()
        self._rt_lock = threading.RLock()
        self._in_flight: set[str] = set()
        self._token_to_symbol: dict[int, str] = {}
        self._anchor_price: dict[str, float] = {}
        self._active_side: dict[str, str] = {}
        self._entry_price: dict[str, float] = {}

    def get_subscriptions(self) -> list[int]:
        with self._rt_lock:
            self._token_to_symbol.clear()
            tokens = []
            for sym in self.params.get("symbols", []):
                inst = lookup_instrument("NSE", sym.strip().upper())
                if inst:
                    tok = int(inst["instrument_token"])
                    self._token_to_symbol[tok] = inst["tradingsymbol"]
                    tokens.append(tok)
            return tokens

    def on_start(self) -> None:
        with self._rt_lock:
            self._in_flight.clear()
            self._anchor_price.clear()
            self._active_side.clear()
            self._entry_price.clear()

    def on_tick(self, tick: dict) -> None:
        with self._rt_lock:
            tok = int(tick["instrument_token"])
            sym = self._token_to_symbol.get(tok)
            ltp = float(tick.get("ltp") or 0.0)
            if not sym or ltp <= 0:
                return

            if sym in self._in_flight:
                return

            if sym not in self._anchor_price:
                self._anchor_price[sym] = ltp
                return

            qty = int(self.params.get("quantity", 5))
            product = str(self.params.get("product", "MIS")).upper()
            threshold = float(self.params.get("threshold_pct", 0.6)) / 100.0
            target = float(self.params.get("target_pct", 1.0)) / 100.0
            sl = float(self.params.get("sl_pct", 0.5)) / 100.0

            side = self._active_side.get(sym)
            if not side:
                anchor = self._anchor_price[sym]
                move = (ltp - anchor) / anchor
                entry_side = "BUY" if move >= threshold else ("SELL" if move <= -threshold else None)
                if entry_side:
                    self._in_flight.add(sym)
                    try:
                        res = self.submit_signal(
                            exchange="NSE",
                            tradingsymbol=sym,
                            transaction_type=entry_side,
                            quantity=qty,
                            product=product,
                        )
                        fill_px = float(res.get("average_price") or 0.0) or ltp
                        self._active_side[sym] = entry_side
                        self._entry_price[sym] = fill_px
                    finally:
                        self._in_flight.discard(sym)
            else:
                entry = self._entry_price[sym]
                pnl_pct = ((ltp - entry) / entry) if side == "BUY" else ((entry - ltp) / entry)
                if pnl_pct >= target or pnl_pct <= -sl:
                    exit_side = "SELL" if side == "BUY" else "BUY"
                    self._in_flight.add(sym)
                    try:
                        self.submit_signal(
                            exchange="NSE",
                            tradingsymbol=sym,
                            transaction_type=exit_side,
                            quantity=qty,
                            product=product,
                        )
                        del self._active_side[sym]
                        del self._entry_price[sym]
                        self._anchor_price[sym] = ltp
                    finally:
                        self._in_flight.discard(sym)


# ---------------------------------------------------------------------------
# Built-In Strategy 2: NIFTY 1-Minute Candle Momentum Options Buyer
# ---------------------------------------------------------------------------
class NiftyCandleMomentumOptions(BaseStrategy):
    strategy_id = "NIFTY_1M_MOMENTUM_OPT"
    name = "NIFTY 1-Min Candle Options Momentum"
    description = (
        "Monitors NIFTY 50 1-minute candles during market hours (09:16–15:00 IST); "
        "buys ATM weekly CE/PE on directional candle breakouts with tick-level SL/TP, "
        "optional candle-hold exit (0 = disabled), and configurable IST auto-exit time."
    )
    default_params = {
        "lots": 1,
        "min_candle_pts": 18.0,
        "hold_candles": 3,
        "auto_exit_time": "15:15",  # HH:MM in IST; leave empty "" to disable
        "target_pct": 12.0,
        "sl_pct": 6.0,
        "cooldown_candles": 2,
        "product": "MIS",
    }

    def __init__(self):
        super().__init__()
        self._rt_lock = threading.RLock()
        self._order_in_flight: bool = False
        self._nifty_token: int | None = None
        self._open_option_symbol: str | None = None
        self._open_option_token: int | None = None
        self._open_entry_price: float = 0.0
        self._open_qty: int = 0
        self._candles_held: int = 0
        self._cooldown_remaining: int = 0

    def get_subscriptions(self) -> list[int]:
        with self._rt_lock:
            tokens = []
            inst = lookup_instrument("NSE", "NIFTY 50")
            if inst:
                self._nifty_token = int(inst["instrument_token"])
                tokens.append(self._nifty_token)
            if self._open_option_token:
                tokens.append(self._open_option_token)
            return tokens

    def on_start(self) -> None:
        with self._rt_lock:
            self._order_in_flight = False
            self._open_option_symbol = None
            self._open_option_token = None
            self._open_entry_price = 0.0
            self._open_qty = 0
            self._candles_held = 0
            self._cooldown_remaining = 0
            self._candle_buckets.clear()

    def _pick_atm_option(self, spot: float, option_type: str) -> dict | None:
        expiries = get_option_expiries("NIFTY")
        if not expiries:
            return None
        chain = get_option_chain("NIFTY", expiry=expiries[0])
        candidates = [c for c in chain if c.get("instrument_type") == option_type]
        if not candidates:
            return None
        return min(candidates, key=lambda c: abs(float(c["strike"]) - spot))

    def _is_within_market_window(self, ts_str: str | None = None) -> bool:
        try:
            dt = self._to_ist(ts_str)
            ist_minutes = dt.hour * 60 + dt.minute

            # Stop opening new trades at or after auto_exit_time (capped at 15:00 IST = 900)
            end_minutes = 900
            exit_str = str(self.params.get("auto_exit_time") or "").strip()
            if exit_str and ":" in exit_str:
                hh, mm = map(int, exit_str.split(":")[:2])
                end_minutes = min(end_minutes, hh * 60 + mm)

            # 09:16 IST (556) up to strictly before end_minutes
            return 556 <= ist_minutes < end_minutes
        except Exception:
            return True

    def _is_past_auto_exit_time(self, ts_val: Any = None) -> bool:
        exit_str = str(self.params.get("auto_exit_time") or "").strip()
        if not exit_str or ":" not in exit_str:
            return False
        try:
            hh, mm = map(int, exit_str.split(":")[:2])
            target_ist_mins = hh * 60 + mm

            dt = self._to_ist(ts_val)
            ist_minutes = dt.hour * 60 + dt.minute
            return ist_minutes >= target_ist_mins
        except Exception:
            return False

    def _close_open_option(self, reason: str, exit_price: float = 0.0) -> None:
        if not self._open_option_symbol or self._open_qty <= 0 or self._order_in_flight:
            return
        product = str(self.params.get("product", "MIS")).upper()
        self._order_in_flight = True
        try:
            self.submit_signal(
                exchange="NFO",
                tradingsymbol=self._open_option_symbol,
                transaction_type="SELL",
                quantity=self._open_qty,
                product=product,
                price=exit_price,
                reason=reason,
            )
            self._open_option_symbol = None
            self._open_option_token = None
            self._open_entry_price = 0.0
            self._open_qty = 0
            self._candles_held = 0
            self._cooldown_remaining = max(0, int(self.params.get("cooldown_candles", 2)))
            strategy_engine.refresh_subscriptions()
        finally:
            self._order_in_flight = False

    def on_tick(self, tick: dict) -> None:
        with self._rt_lock:
            if not self._open_option_symbol or self._order_in_flight:
                return

            tok = int(tick.get("instrument_token") or 0)
            ltp = float(tick.get("ltp") or 0.0)

            # Backfill LIVE entry price from positions (postback) or first option tick
            if self._open_entry_price <= 0:
                active_mode = self.mode or get_trading_mode()
                with db_session() as conn:
                    pos = conn.execute(
                        """
                        SELECT avg_price FROM positions
                        WHERE mode = ? AND tradingsymbol = ? AND net_qty > 0
                        """,
                        (active_mode, self._open_option_symbol),
                    ).fetchone()
                if pos and float(pos["avg_price"] or 0.0) > 0:
                    self._open_entry_price = float(pos["avg_price"])
                elif tok == self._open_option_token and ltp > 0:
                    self._open_entry_price = ltp
                else:
                    return

            # Check scheduled intraday auto-exit on any subscribed tick (NIFTY or Option)
            tick_ts = tick.get("exchange_timestamp") or tick.get("timestamp")
            if self._is_past_auto_exit_time(tick_ts):
                exit_px = ltp if tok == self._open_option_token else 0.0
                self._close_open_option(
                    f"Auto Exit ({self.params.get('auto_exit_time')} IST)",
                    exit_price=exit_px,
                )
                return

            if self._open_option_token and tok != self._open_option_token:
                return
            if ltp <= 0:
                return

            pnl_pct = ((ltp - self._open_entry_price) / self._open_entry_price) * 100.0
            target_pct = float(self.params.get("target_pct", 12.0))
            sl_pct = float(self.params.get("sl_pct", 6.0))

            if target_pct > 0 and pnl_pct >= target_pct:
                self._close_open_option("Target Hit", exit_price=ltp)
            elif sl_pct > 0 and pnl_pct <= -sl_pct:
                self._close_open_option("Stop Loss Hit", exit_price=ltp)

    def on_candle(self, candle: dict) -> None:
        with self._rt_lock:
            if self._nifty_token and int(candle["instrument_token"]) != self._nifty_token:
                return

            if self._order_in_flight:
                return

            # Manage existing option position
            if self._open_option_symbol:
                if self._is_past_auto_exit_time(candle.get("minute")):
                    self._close_open_option(f"Auto Exit ({self.params.get('auto_exit_time')} IST)")
                    return

                self._candles_held += 1
                hold_limit = int(self.params.get("hold_candles", 3))
                if hold_limit > 0 and self._candles_held >= hold_limit:
                    self._close_open_option("Time Exit")
                return

            if self._cooldown_remaining > 0:
                log_audit_event("STRATEGY_DEBUG", f"[{self.strategy_id}] Skip: cooldown={self._cooldown_remaining}")
                self._cooldown_remaining -= 1
                return

            if not self._is_within_market_window(candle.get("minute")):
                log_audit_event("STRATEGY_DEBUG", f"[{self.strategy_id}] Skip: outside market window (minute={candle.get('minute')})")
                return

            body = float(candle["close"]) - float(candle["open"])
            min_pts = float(self.params.get("min_candle_pts", 18.0))
            if abs(body) < min_pts:
                log_audit_event("STRATEGY_DEBUG", f"[{self.strategy_id}] Skip: body={body:+.2f} < min={min_pts} (O={candle['open']} C={candle['close']})")
                return

            opt_type = "CE" if body > 0 else "PE"
            contract = self._pick_atm_option(float(candle["close"]), opt_type)
            if not contract:
                log_audit_event("STRATEGY_DEBUG", f"[{self.strategy_id}] Skip: no ATM {opt_type} option found for spot={candle['close']}")
                return

            product = str(self.params.get("product", "MIS")).upper()
            lot_size = int(contract.get("lot_size") or 65)
            qty = lot_size * max(1, int(self.params.get("lots", 1)))
            opt_token = int(contract["instrument_token"])

            self._order_in_flight = True
            self._open_option_token = opt_token
            strategy_engine.refresh_subscriptions()

            try:
                res = self.submit_signal(
                    exchange="NFO",
                    tradingsymbol=contract["tradingsymbol"],
                    transaction_type="BUY",
                    quantity=qty,
                    product=product,
                    reason=f"Breakout ({body:+.1f} pts)",
                )
            except Exception:
                self._open_option_token = None
                strategy_engine.refresh_subscriptions()
                raise
            finally:
                self._order_in_flight = False

            fill_px = float(res.get("average_price") or 0.0)
            if fill_px <= 0:
                opt_tick = market_data.get_tick(opt_token)
                fill_px = float(opt_tick["ltp"]) if opt_tick else 0.0

            self._open_option_symbol = contract["tradingsymbol"]
            self._open_option_token = opt_token
            self._open_entry_price = fill_px
            self._open_qty = qty
            self._candles_held = 0


# ---------------------------------------------------------------------------
# Strategy Runner & Registry
# ---------------------------------------------------------------------------
class StrategyEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self._strategies: dict[str, BaseStrategy] = {}
        self._sub_map: dict[int, set[str]] = {}

    def register(self, strategy: BaseStrategy) -> None:
        with self._lock:
            self._strategies[strategy.strategy_id] = strategy

    def initialize(self) -> None:
        """Registers built-in strategies, restores saved SQLite states, and hooks into MarketDataManager."""
        if not self._strategies:
            self.register(EquityTickBreakout())
            self.register(NiftyCandleMomentumOptions())

        with db_session() as conn:
            for sid, strat in self._strategies.items():
                row = conn.execute(
                    "SELECT * FROM strategies WHERE strategy_id = ?", (sid,)
                ).fetchone()
                if not row:
                    conn.execute(
                        """
                        INSERT INTO strategies (strategy_id, name, description, status, params_json, updated_at)
                        VALUES (?, ?, ?, 'STOPPED', ?, ?)
                        """,
                        (sid, strat.name, strat.description, json.dumps(strat.params), utc_now()),
                    )
                else:
                    try:
                        saved_params = json.loads(row["params_json"] or "{}")
                        strat.params = {**strat.default_params, **saved_params}
                    except Exception:
                        strat.params = dict(strat.default_params)

                    saved_status = str(row["status"] or "STOPPED").upper()
                    if saved_status == "RUNNING":
                        active_mode = get_trading_mode()
                        if not get_risk_limits(mode=active_mode).get("kill_switch_active"):
                            try:
                                strat.mode = active_mode
                                self._activate_strategy_unlocked(strat)
                            except Exception as exc:
                                strat.status = "ERROR"
                                strat.last_error = str(exc)
                        else:
                            strat.status = "PAUSED"
                            strat.mode = active_mode
                    elif saved_status in ("PAUSED", "ERROR"):
                        strat.status = saved_status
                        strat.mode = get_trading_mode() if saved_status == "PAUSED" else None
                        strat.last_error = row["last_error"]

        market_data.add_tick_listener(self.on_ticks)

    def _persist(self, strat: BaseStrategy) -> None:
        with db_session() as conn:
            conn.execute(
                """
                UPDATE strategies
                SET status = ?, params_json = ?, last_error = ?, updated_at = ?
                WHERE strategy_id = ?
                """,
                (
                    strat.status,
                    json.dumps(strat.params),
                    strat.last_error,
                    utc_now(),
                    strat.strategy_id,
                ),
            )

    def _rebuild_subscriptions_unlocked(self) -> list[int]:
        self._sub_map.clear()
        all_tokens: set[int] = set()
        for sid, strat in self._strategies.items():
            if strat.status == "RUNNING":
                for tok in strat.get_subscriptions():
                    clean_tok = int(tok)
                    self._sub_map.setdefault(clean_tok, set()).add(sid)
                    all_tokens.add(clean_tok)
        return list(all_tokens)

    def refresh_subscriptions(self) -> None:
        with self._lock:
            tokens = self._rebuild_subscriptions_unlocked()
        if tokens:
            market_data.subscribe(tokens)

    def _activate_strategy_unlocked(self, strat: BaseStrategy) -> None:
        current_mode = get_trading_mode()
        if strat.status == "PAUSED" and strat.mode and strat.mode != current_mode:
            raise ValueError(
                f"Strategy is paused in {strat.mode} mode. Click Stop first to start fresh in {current_mode} mode."
            )
        if get_risk_limits(mode=current_mode).get("kill_switch_active"):
            raise ValueError("Cannot start strategy while Kill Switch is ACTIVE.")

        if strat.status != "PAUSED" or not strat.mode:
            strat.mode = current_mode
            strat.on_start()

        strat.last_error = None
        strat.status = "RUNNING"
        tokens = self._rebuild_subscriptions_unlocked()
        if tokens:
            market_data.subscribe(tokens)
        self._persist(strat)

    def start_strategy(self, strategy_id: str) -> dict:
        with self._lock:
            strat = self._strategies.get(strategy_id)
            if not strat:
                raise KeyError(f"Unknown strategy: {strategy_id}")
            was_paused = strat.status == "PAUSED"
            self._activate_strategy_unlocked(strat)
            event_type = "STRATEGY_RESUMED" if was_paused else "STRATEGY_STARTED"
            action_word = "resumed" if was_paused else "started"
            msg = f"Strategy '{strat.name}' ({strategy_id}) {action_word} in {strat.mode} mode."
            log_audit_event(event_type, msg, severity="INFO")
            alert_service.dispatch_sync(
                event_type=event_type,
                title=f"Strategy {action_word.title()} [{strat.mode}]",
                message=msg,
                severity="INFO",
                force=True,
            )
            return self.get_strategy(strategy_id)

    def pause_strategy(self, strategy_id: str, reason: str = "Manual pause") -> dict:
        with self._lock:
            strat = self._strategies.get(strategy_id)
            if not strat:
                raise KeyError(f"Unknown strategy: {strategy_id}")
            strat.on_pause()
            strat.status = "PAUSED"
            self._rebuild_subscriptions_unlocked()
            self._persist(strat)
            mode_label = strat.mode or get_trading_mode()
            msg = f"Strategy '{strat.name}' ({strategy_id}) [{mode_label}] PAUSED. Reason: {reason}"
            log_audit_event("STRATEGY_PAUSED", msg, severity="WARN")
            alert_service.dispatch_sync(
                event_type="STRATEGY_PAUSED",
                title=f"Strategy Paused [{mode_label}]",
                message=msg,
                severity="WARN",
                force=True,
            )
            return self.get_strategy(strategy_id)

    def stop_strategy(self, strategy_id: str, reason: str = "Manual stop") -> dict:
        with self._lock:
            strat = self._strategies.get(strategy_id)
            if not strat:
                raise KeyError(f"Unknown strategy: {strategy_id}")
            prev_mode = strat.mode or get_trading_mode()
            strat.on_stop()
            strat.status = "STOPPED"
            strat.mode = None
            strat.last_error = None
            self._rebuild_subscriptions_unlocked()
            self._persist(strat)
            msg = f"Strategy '{strat.name}' ({strategy_id}) [{prev_mode}] STOPPED. Reason: {reason}"
            log_audit_event("STRATEGY_STOPPED", msg, severity="WARN")
            alert_service.dispatch_sync(
                event_type="STRATEGY_STOPPED",
                title=f"Strategy Stopped [{prev_mode}]",
                message=msg,
                severity="WARN",
                force=True,
            )
            return self.get_strategy(strategy_id)

    def pause_all(self, reason: str = "Global halt") -> list[str]:
        paused = []
        with self._lock:
            for sid, strat in self._strategies.items():
                if strat.status == "RUNNING":
                    try:
                        strat.on_pause()
                    except Exception:
                        pass
                    strat.status = "PAUSED"
                    strat.last_error = reason
                    self._persist(strat)
                    paused.append(f"{strat.name} ({sid}) [{strat.mode or 'UNKNOWN'}]")
            self._rebuild_subscriptions_unlocked()
        if paused:
            msg = f"Auto-paused {len(paused)} strategy(ies): {', '.join(paused)}. Reason: {reason}"
            log_audit_event("STRATEGY_PAUSED", msg, severity="WARN")
            alert_service.dispatch_sync(
                event_type="STRATEGY_PAUSED",
                title="Strategies Auto-Paused",
                message=msg,
                severity="WARN",
                force=True,
            )
        return paused

    def update_params(self, strategy_id: str, new_params: dict[str, Any]) -> dict:
        with self._lock:
            strat = self._strategies.get(strategy_id)
            if not strat:
                raise KeyError(f"Unknown strategy: {strategy_id}")
            strat.params.update(new_params)
            if strat.status == "RUNNING":
                tokens = self._rebuild_subscriptions_unlocked()
                if tokens:
                    market_data.subscribe(tokens)
            self._persist(strat)
            log_audit_event("STRATEGY_PARAMS_UPDATED", f"Updated params for {strategy_id}: {json.dumps(strat.params)}")
            return self.get_strategy(strategy_id)

    def on_ticks(self, updates: dict[int, dict]) -> None:
        with self._lock:
            sub_snapshot = {tok: list(sids) for tok, sids in self._sub_map.items()}
            strats_snapshot = dict(self._strategies)

        for tok, tick in updates.items():
            sids = sub_snapshot.get(int(tok))
            if not sids:
                continue
            for sid in sids:
                strat = strats_snapshot.get(sid)
                if not strat or strat.status != "RUNNING":
                    continue
                try:
                    strat._process_tick_and_candle(tick)
                except Exception as exc:
                    with self._lock:
                        strat.status = "ERROR"
                        strat.last_error = str(exc)
                        self._rebuild_subscriptions_unlocked()
                        self._persist(strat)
                    log_audit_event(
                        "STRATEGY_ERROR",
                        f"Strategy {sid} halted due to runtime error: {exc}",
                        severity="ERROR",
                    )

    def _compute_strategy_pnl(self, strategy_id: str, mode: str) -> dict:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE mode = ? AND strategy_id = ?",
                (mode, strategy_id),
            ).fetchall()

        realized = 0.0
        unrealized = 0.0
        open_positions = 0
        for r in rows:
            net_qty = int(r["net_qty"])
            avg_price = float(r["avg_price"])
            realized += float(r["realized_pnl"])
            if net_qty != 0:
                open_positions += 1
                tick = market_data.get_tick(int(r["instrument_token"]))
                ltp = float(tick["ltp"]) if tick and tick.get("ltp") else avg_price
                unrealized += (ltp - avg_price) * net_qty

        return {
            "realized_pnl": round(realized, 2),
            "unrealized_pnl": round(unrealized, 2),
            "total_pnl": round(realized + unrealized, 2),
            "open_positions": open_positions,
        }

    def get_strategy(self, strategy_id: str) -> dict:
        strat = self._strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Unknown strategy: {strategy_id}")
        pnl_mode = strat.mode or get_trading_mode()
        subscribed = [
            tok for tok, sids in self._sub_map.items() if strategy_id in sids
        ]
        return {
            "strategy_id": strat.strategy_id,
            "name": strat.name,
            "description": strat.description,
            "status": strat.status,
            "mode": strat.mode,
            "params": strat.params,
            "last_error": strat.last_error,
            "ticks_processed": strat.ticks_processed,
            "signals_emitted": strat.signals_emitted,
            "orders_placed": strat.signals_emitted,
            "subscribed_tokens": subscribed,
            "last_signal_at": strat.last_signal_at,
            "pnl": self._compute_strategy_pnl(strat.strategy_id, pnl_mode),
        }

    def list_strategies(self) -> list[dict]:
        return [self.get_strategy(sid) for sid in self._strategies]


strategy_engine = StrategyEngine()
