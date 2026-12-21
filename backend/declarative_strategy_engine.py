from __future__ import annotations

import json
import math
import re
import threading
from datetime import datetime, timezone
from typing import Any, Literal
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator

from auth_service import get_kite_client
from database import db_session, log_audit_event, utc_now
from greeks_engine import (
    UNDERLYING_SPOT_MAP,
    _time_to_expiry_years,
    black76_price_and_greeks,
    solve_implied_volatility,
)
from instrument_master import get_option_chain, get_option_expiries, lookup_instrument
from market_data import market_data
from oms import get_trading_mode
from strategy_engine import BaseStrategy, strategy_engine
from tick_collector import market_data_storage

IST = ZoneInfo("Asia/Kolkata")

TIMEFRAME_SECONDS = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "10m": 600,
    "15m": 900,
    "30m": 1800,
    "60m": 3600,
}

OPT_EXCHANGE_MAP = {
    "NIFTY": "NFO",
    "BANKNIFTY": "NFO",
    "FINNIFTY": "NFO",
    "MIDCPNIFTY": "NFO",
    "NIFTYNXT50": "NFO",
    "SENSEX": "BFO",
    "BANKEX": "BFO",
}


class OperandSpec(BaseModel):
    field: Literal[
        "OPEN", "HIGH", "LOW", "CLOSE",
        "SMA", "EMA", "RSI", "ATR", "SUPERTREND", "BB_UPPER", "BB_LOWER", "CONST"
    ] = "CLOSE"
    tf: str | None = None
    period: int = 14
    multiplier: float = 2.0
    offset: float = 0.0
    value: float | None = None


class RuleSpec(BaseModel):
    type: Literal["COMPARE", "CONSECUTIVE"] = "COMPARE"
    left: OperandSpec = Field(default_factory=OperandSpec)
    op: Literal["GT", "GTE", "LT", "LTE", "EQ", "NEQ", "CROSSES_ABOVE", "CROSSES_BELOW"] = "GT"
    right: OperandSpec = Field(default_factory=OperandSpec)
    count: int = 3


class SignalSpec(BaseModel):
    timeframe: str = "5m"
    logic: Literal["ALL", "ANY"] = "ALL"
    rules: list[RuleSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_tf(self):
        if self.timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe '{self.timeframe}'.")
        for r in self.rules:
            for side in (r.left, r.right):
                if side.tf and side.tf not in TIMEFRAME_SECONDS:
                    raise ValueError(f"Unsupported rule timeframe '{side.tf}'.")
        return self


class StrikeSpec(BaseModel):
    mode: Literal["ATM", "ITM", "OTM", "OFFSET", "FIXED", "PREMIUM", "DELTA"] = "ATM"
    steps: int = 1
    offset: float = 0.0
    fixed_strike: float | None = None
    target_premium: float | None = None
    target_delta: float | None = None


class LegSpec(BaseModel):
    leg_id: str = Field(min_length=1, max_length=32)
    action: Literal["BUY", "SELL"]
    option_type: Literal["CE", "PE"]
    expiry: Literal["WEEKLY", "NEXT_WEEKLY", "MONTHLY"] = "WEEKLY"
    strike: StrikeSpec = Field(default_factory=StrikeSpec)
    lots: int = Field(default=1, ge=1, le=100)
    product: Literal["MIS", "NRML"] = "MIS"
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    entry_signal: str | None = None


class TrailingStopSpec(BaseModel):
    enabled: bool = False
    activation: float = 0.0
    trail: float = 0.0


class RiskSpec(BaseModel):
    pnl_basis: Literal["ENTRY_PREMIUM", "CAPITAL", "RUPEE"] = "ENTRY_PREMIUM"
    allocated_capital: float = Field(default=100000.0, gt=0)
    combined_target: float = Field(default=0.0, ge=0)
    combined_sl: float = Field(default=0.0, ge=0)
    leg_target: float = Field(default=0.0, ge=0)
    leg_sl: float = Field(default=0.0, ge=0)
    max_hold_candles: int = Field(default=0, ge=0)
    trailing_sl: TrailingStopSpec = Field(default_factory=TrailingStopSpec)


class ScheduleSpec(BaseModel):
    entry_start: str = "09:16:00"
    entry_end: str = "15:00:00"
    force_exit: str = "15:15:00"
    max_entries_per_day: int = Field(default=1, ge=1, le=50)
    cooldown_seconds: int = Field(default=60, ge=0)


class DeclarativeStrategyDefinition(BaseModel):
    strategy_id: str
    name: str = Field(min_length=2, max_length=80)
    description: str = ""
    version: int = Field(default=1, ge=1)
    underlying: str = "NIFTY"
    schedule: ScheduleSpec = Field(default_factory=ScheduleSpec)
    signals: dict[str, SignalSpec] = Field(default_factory=dict)
    entry_signal: str | None = "ENTRY"
    exit_signal: str | None = "EXIT"
    legs: list[LegSpec] = Field(min_length=1)
    risk: RiskSpec = Field(default_factory=RiskSpec)

    @model_validator(mode="after")
    def _validate_consistency(self):
        self.strategy_id = self.strategy_id.strip().upper()
        self.underlying = self.underlying.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,40}", self.strategy_id):
            raise ValueError("strategy_id must be 3-40 uppercase letters, digits, '_' or '-'.")
        if self.underlying not in OPT_EXCHANGE_MAP:
            raise ValueError(f"Unsupported underlying '{self.underlying}'.")
        leg_ids = [leg.leg_id for leg in self.legs]
        if len(leg_ids) != len(set(leg_ids)):
            raise ValueError("Duplicate leg_id values are not allowed.")
        if self.entry_signal and self.entry_signal not in self.signals:
            raise ValueError(f"entry_signal '{self.entry_signal}' is not defined in signals.")
        if self.exit_signal and self.exit_signal not in self.signals:
            raise ValueError(f"exit_signal '{self.exit_signal}' is not defined in signals.")
        for leg in self.legs:
            if leg.entry_signal:
                leg.entry_signal = leg.entry_signal.strip().upper()
                if leg.entry_signal not in self.signals:
                    raise ValueError(
                        f"Leg '{leg.leg_id}' entry_signal '{leg.entry_signal}' is not defined in signals."
                    )
        return self


def xml_to_declarative_json(xml_text: str) -> dict[str, Any]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed XML: {exc}")

    if root.tag != "Strategy":
        raise ValueError("XML root tag must be <Strategy>.")

    sid = (root.get("id") or "").strip().upper()
    ver_raw = (root.get("version") or "1").split(".")[0]
    version = int(ver_raw) if ver_raw.isdigit() else 1

    details = root.find("Details")
    if details is None:
        raise ValueError("Missing <Details> block.")

    def _txt(node, tag, default=""):
        if node is None:
            return default
        el = node.find(tag)
        return el.text.strip() if el is not None and el.text else default

    op_map = {
        "GREATER_THAN": "GT", "GT": "GT",
        "GREATER_THAN_OR_EQUAL": "GTE", "GTE": "GTE",
        "LESS_THAN": "LT", "LT": "LT",
        "LESS_THAN_OR_EQUAL": "LTE", "LTE": "LTE",
        "EQUAL": "EQ", "EQ": "EQ",
        "NOT_EQUAL": "NEQ", "NEQ": "NEQ",
        "CROSSES_ABOVE": "CROSSES_ABOVE",
        "CROSSES_BELOW": "CROSSES_BELOW",
    }

    signals: dict[str, Any] = {}
    sig_root = root.find("TechnicalSignals")
    if sig_root is not None:
        for sig_el in sig_root.findall("Signal"):
            sig_id = (sig_el.get("id") or "").strip().upper()
            tf = (sig_el.get("timeframe") or "5m").strip().lower()
            logic = "ANY" if (sig_el.get("logic") or "").upper() == "OR" else "ALL"
            rules: list[dict[str, Any]] = []
            for cond in sig_el.findall(".//Condition"):
                ctype = (cond.get("type") or "COMPARE").upper()
                if ctype == "CONSECUTIVE_CANDLES":
                    r_el = cond.find("Rule")
                    if r_el is None:
                        raise ValueError(f"Signal {sig_id}: CONSECUTIVE_CANDLES requires <Rule>.")
                    rules.append({
                        "type": "CONSECUTIVE",
                        "count": int(cond.get("count") or 3),
                        "left": {
                            "field": (r_el.get("field") or "CLOSE").upper(),
                            "offset": float(r_el.get("offset") or 0.0),
                        },
                        "op": op_map.get((r_el.get("operator") or "LT").upper(), "LT"),
                        "right": {
                            "field": (r_el.get("reference") or "OPEN").upper(),
                            "offset": float(r_el.get("reference_offset") or 0.0),
                        },
                    })
                else:
                    l_el = cond.find("Left")
                    r_el = cond.find("Right")
                    if l_el is not None and r_el is not None:
                        op_raw = _txt(cond, "Operator", cond.get("operator") or "GT").upper()
                        r_val = r_el.get("value")
                        rules.append({
                            "type": "COMPARE",
                            "left": {
                                "field": (l_el.get("field") or "CLOSE").upper(),
                                "tf": l_el.get("timeframe"),
                                "period": int(l_el.get("period") or 14),
                                "multiplier": float(l_el.get("multiplier") or 2.0),
                                "offset": float(l_el.get("offset") or 0.0),
                            },
                            "op": op_map.get(op_raw, "GT"),
                            "right": {
                                "field": "CONST" if r_val is not None else (r_el.get("field") or "CLOSE").upper(),
                                "tf": r_el.get("timeframe"),
                                "period": int(r_el.get("period") or 14),
                                "multiplier": float(r_el.get("multiplier") or 2.0),
                                "offset": float(r_el.get("offset") or 0.0),
                                "value": float(r_val) if r_val is not None else None,
                            },
                        })
                    else:
                        op_raw = (cond.get("operator") or "GT").upper()
                        val = cond.get("value")
                        rules.append({
                            "type": "COMPARE",
                            "left": {
                                "field": (cond.get("field") or "CLOSE").upper(),
                                "tf": cond.get("timeframe"),
                                "period": int(cond.get("period") or 14),
                                "multiplier": float(cond.get("multiplier") or 2.0),
                                "offset": float(cond.get("offset") or 0.0),
                            },
                            "op": op_map.get(op_raw, "GT"),
                            "right": {
                                "field": "CONST" if val is not None else (cond.get("reference_field") or "OPEN").upper(),
                                "tf": cond.get("reference_timeframe"),
                                "period": int(cond.get("period") or 14),
                                "offset": float(cond.get("reference_offset") or 0.0),
                                "value": float(val) if val is not None else None,
                            },
                        })
            signals[sig_id] = {"timeframe": tf, "logic": logic, "rules": rules}

    entry_el = root.find("Entry")
    if entry_el is None:
        raise ValueError("Missing <Entry> block.")

    legs: list[dict[str, Any]] = []
    for leg_el in entry_el.findall("./Legs/Leg"):
        st_el = leg_el.find("Strike")
        exp_el = leg_el.find("Expiry")
        st_mode = (st_el.get("type") if st_el is not None else "ATM").upper()
        st_val = float(st_el.get("value") or 0.0) if st_el is not None else 0.0
        strike_obj: dict[str, Any] = {"mode": st_mode}
        if st_mode == "OFFSET":
            strike_obj["offset"] = st_val
        elif st_mode == "FIXED":
            strike_obj["fixed_strike"] = st_val
        elif st_mode == "PREMIUM":
            strike_obj["target_premium"] = st_val
        elif st_mode == "DELTA":
            strike_obj["target_delta"] = st_val
        elif st_mode in ("ITM", "OTM"):
            strike_obj["steps"] = max(1, int(st_el.get("steps") or 1)) if st_el is not None else 1
        leg_trig = (leg_el.get("trigger") or "").strip().upper() or None
        legs.append({
            "leg_id": (leg_el.get("id") or f"LEG_{len(legs) + 1}").upper(),
            "action": _txt(leg_el, "Action", "BUY").upper(),
            "option_type": _txt(leg_el, "OptionType", "CE").upper(),
            "expiry": (exp_el.get("type") if exp_el is not None else "WEEKLY").upper(),
            "strike": strike_obj,
            "lots": int(_txt(leg_el, "Lots", "1")),
            "product": _txt(leg_el, "Product", "MIS").upper(),
            "order_type": _txt(leg_el, "OrderType", "MARKET").upper(),
            "entry_signal": leg_trig,
        })

    exit_el = root.find("Exit")
    risk_obj: dict[str, Any] = {
        "pnl_basis": "ENTRY_PREMIUM",
        "allocated_capital": 100000.0,
        "combined_target": 0.0,
        "combined_sl": 0.0,
        "leg_target": 0.0,
        "leg_sl": 0.0,
        "max_hold_candles": 0,
        "trailing_sl": {"enabled": False, "activation": 0.0, "trail": 0.0},
    }

    if exit_el is not None:
        for rule_el in exit_el.findall("./Rules/Rule"):
            rtype = (rule_el.get("type") or "").upper()
            unit = (rule_el.get("unit") or "PERCENT").upper()
            val = float(rule_el.get("value") or 0.0)
            if unit == "RUPEE":
                risk_obj["pnl_basis"] = "RUPEE"
            elif unit == "CAPITAL_PERCENT":
                risk_obj["pnl_basis"] = "CAPITAL"

            if rtype in ("COMBINED_TARGET", "TARGET"):
                risk_obj["combined_target"] = val
            elif rtype in ("COMBINED_STOPLOSS", "STOPLOSS"):
                risk_obj["combined_sl"] = val
            elif rtype == "INDIVIDUAL_TARGET":
                risk_obj["leg_target"] = val
            elif rtype == "INDIVIDUAL_STOPLOSS":
                risk_obj["leg_sl"] = val
            elif rtype == "MAX_HOLD_CANDLES":
                risk_obj["max_hold_candles"] = int(val)
            elif rtype == "TRAILING_STOP":
                risk_obj["trailing_sl"] = {
                    "enabled": True,
                    "activation": float(rule_el.get("activation") or 0.0),
                    "trail": val,
                }

    e_trig = entry_el.find("Trigger")
    x_trig = exit_el.find("Trigger") if exit_el is not None else None
    has_leg_triggers = any(l.get("entry_signal") for l in legs)
    default_entry_sig = (
        (e_trig.get("signal") or "").upper()
        if e_trig is not None
        else (None if has_leg_triggers else "ENTRY")
    )

    raw_dict = {
        "strategy_id": sid,
        "name": _txt(details, "Name", sid),
        "description": _txt(details, "Description", ""),
        "version": version,
        "underlying": _txt(details, "Underlying", "NIFTY").upper(),
        "schedule": {
            "entry_start": _txt(entry_el, "StartTime", "09:20:00"),
            "entry_end": _txt(entry_el, "EndTime", "14:45:00"),
            "force_exit": _txt(exit_el, "ExitTime", "15:15:00") if exit_el is not None else "15:15:00",
            "max_entries_per_day": int(_txt(entry_el, "MaxEntriesPerDay", "1")),
            "cooldown_seconds": int(_txt(entry_el, "CooldownSeconds", "60")),
        },
        "signals": signals,
        "entry_signal": default_entry_sig,
        "exit_signal": (x_trig.get("signal") or "").upper() if x_trig is not None else None,
        "legs": legs,
        "risk": risk_obj,
    }
    validated = DeclarativeStrategyDefinition.model_validate(raw_dict)
    return validated.model_dump()


def _compute_operand_raw(op: OperandSpec, candles_by_tf: dict[str, list[dict]], default_tf: str) -> float | None:
    if op.field == "CONST":
        return float(op.value) if op.value is not None else None

    tf = op.tf or default_tf
    rows = candles_by_tf.get(tf) or []
    if not rows:
        return None

    field = op.field
    period = max(1, int(op.period))

    if field in ("OPEN", "HIGH", "LOW", "CLOSE"):
        return float(rows[-1][field.lower()])

    closes = [float(r["close"]) for r in rows]
    highs = [float(r["high"]) for r in rows]
    lows = [float(r["low"]) for r in rows]

    if field == "SMA":
        if len(closes) < period:
            return None
        return sum(closes[-period:]) / period

    if field == "EMA":
        if len(closes) < period:
            return None
        alpha = 2.0 / (period + 1.0)
        val = sum(closes[:period]) / period
        for px in closes[period:]:
            val = alpha * px + (1.0 - alpha) * val
        return val

    if field == "RSI":
        if len(closes) <= period:
            return None
        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains = [max(d, 0.0) for d in deltas]
        losses = [max(-d, 0.0) for d in deltas]
        avg_g = sum(gains[:period]) / period
        avg_l = sum(losses[:period]) / period
        for i in range(period, len(deltas)):
            avg_g = (avg_g * (period - 1) + gains[i]) / period
            avg_l = (avg_l * (period - 1) + losses[i]) / period
        if avg_l == 0:
            return 100.0
        rs = avg_g / avg_l
        return 100.0 - (100.0 / (1.0 + rs))

    if field in ("BB_UPPER", "BB_LOWER"):
        if len(closes) < period:
            return None
        window = closes[-period:]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        std = math.sqrt(variance)
        return mean + op.multiplier * std if field == "BB_UPPER" else mean - op.multiplier * std

    if field in ("ATR", "SUPERTREND"):
        if len(rows) < period + 1:
            return None
        trs: list[float] = []
        for i in range(1, len(rows)):
            tr = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
            trs.append(tr)
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        if field == "ATR":
            return atr

        mult = op.multiplier or 3.0
        final_upper = 0.0
        final_lower = 0.0
        st_val = 0.0
        trend = 1
        rolling_atr = sum(trs[:period]) / period
        for idx in range(period, len(rows)):
            rolling_atr = (rolling_atr * (period - 1) + trs[idx - 1]) / period
            hl2 = 0.5 * (highs[idx] + lows[idx])
            basic_upper = hl2 + mult * rolling_atr
            basic_lower = hl2 - mult * rolling_atr
            prev_close = closes[idx - 1]
            if idx == period:
                final_upper = basic_upper
                final_lower = basic_lower
            else:
                final_upper = basic_upper if (basic_upper < final_upper or prev_close > final_upper) else final_upper
                final_lower = basic_lower if (basic_lower > final_lower or prev_close < final_lower) else final_lower
            if closes[idx] > final_upper:
                trend = 1
            elif closes[idx] < final_lower:
                trend = -1
            st_val = final_lower if trend == 1 else final_upper
        return st_val

    return None


def _compute_operand(op: OperandSpec, candles_by_tf: dict[str, list[dict]], default_tf: str) -> float | None:
    val = _compute_operand_raw(op, candles_by_tf, default_tf)
    if val is None:
        return None
    return val + float(op.offset or 0.0)


class DeclarativeStrategy(BaseStrategy):
    def __init__(self, definition: DeclarativeStrategyDefinition):
        self.definition = definition
        self.strategy_id = definition.strategy_id
        self.name = definition.name
        self.description = definition.description or f"Declarative strategy on {definition.underlying}"
        self.default_params = {
            "underlying": definition.underlying,
            "pnl_basis": definition.risk.pnl_basis,
            "allocated_capital": definition.risk.allocated_capital,
            "combined_target": definition.risk.combined_target,
            "combined_sl": definition.risk.combined_sl,
            "max_hold_candles": definition.risk.max_hold_candles,
            "max_entries_per_day": definition.schedule.max_entries_per_day,
            "cooldown_seconds": definition.schedule.cooldown_seconds,
        }
        super().__init__()
        self._rt_lock = threading.RLock()
        self._spot_token: int | None = None
        self._candles: dict[str, list[dict]] = {tf: [] for tf in TIMEFRAME_SECONDS}
        self._current_buckets: dict[str, dict] = {}
        self._prev_rule_vals: dict[str, tuple[float | None, float | None]] = {}
        self._open_legs: dict[str, dict] = {}
        self._entering_batch: bool = False
        self._peak_pnl: float = 0.0
        self._entries_today: int = 0
        self._entry_date: str | None = None
        self._last_exit_ts: float = 0.0
        self._last_tick_ts: float = 0.0
        self._candles_held: int = 0

    def _resolve_spot_instrument(self) -> dict | None:
        exch, sym = UNDERLYING_SPOT_MAP.get(
            self.definition.underlying,
            ("BSE" if self.definition.underlying in ("SENSEX", "BANKEX") else "NSE", self.definition.underlying),
        )
        return lookup_instrument(exch, sym)

    def get_subscriptions(self) -> list[int]:
        tokens: set[int] = set()
        spot_inst = self._resolve_spot_instrument()
        if spot_inst:
            self._spot_token = int(spot_inst["instrument_token"])
            tokens.add(self._spot_token)
        for leg in self._open_legs.values():
            tokens.add(int(leg["instrument_token"]))
        return list(tokens)

    def _required_timeframes_and_bars(self) -> dict[str, int]:
        """
        Returns {timeframe: min_bars_needed} only for rules that actually require
        historical candles. Returns {} for pure single-candle price rules (e.g. CLOSE > OPEN).
        """
        raw_fields = {"OPEN", "HIGH", "LOW", "CLOSE", "CONST"}
        needed: dict[str, int] = {}

        for sig in self.definition.signals.values():
            for rule in sig.rules:
                if rule.type == "CONSECUTIVE":
                    needed[sig.timeframe] = max(needed.get(sig.timeframe, 0), rule.count + 2)
                    continue

                is_crossover = rule.op in ("CROSSES_ABOVE", "CROSSES_BELOW")
                for side in (rule.left, rule.right):
                    if side.field == "CONST":
                        continue
                    tf = side.tf or sig.timeframe
                    if side.field in raw_fields:
                        if is_crossover:
                            needed[tf] = max(needed.get(tf, 0), 5)
                    else:
                        bars = max(30, int(side.period) * 3 + 10)
                        needed[tf] = max(needed.get(tf, 0), min(bars, 150))

        return needed


    def on_start(self) -> None:
        with self._rt_lock:
            spot_inst = self._resolve_spot_instrument()
            if not spot_inst:
                raise ValueError(f"Spot instrument for {self.definition.underlying} not found in master.")
            self._spot_token = int(spot_inst["instrument_token"])
            self._candles = {tf: [] for tf in TIMEFRAME_SECONDS}
            self._current_buckets = {}
            self._prev_rule_vals = {}
            self._peak_pnl = 0.0
            self._candles_held = 0
            self._entering_batch = False
            self._restore_open_legs_from_db()

            needed = self._required_timeframes_and_bars()
            if needed:
                self._warmup_from_timescaledb(self._spot_token, needed)


    def on_stop(self) -> None:
        with self._rt_lock:
            active_mode = self.mode or get_trading_mode()
            # Do not silently mark OPEN legs CLOSED in DB if broker positions may still be open;
            # log an explicit warning so the operator knows open positions were detached.
            if self._open_legs:
                syms = [f"{l['tradingsymbol']}({l['action']} {l['quantity']})" for l in self._open_legs.values()]
                log_audit_event(
                    "DECL_STOPPED_WITH_OPEN_LEGS",
                    f"[{self.strategy_id}] Stopped in {active_mode} with {len(self._open_legs)} active leg(s) still open: {', '.join(syms)}. Square off manually or via Kill Switch if needed.",
                    severity="WARN",
                )
            self._open_legs.clear()
            self._peak_pnl = 0.0
            self._candles_held = 0
            self._entering_batch = False

    def _restore_open_legs_from_db(self) -> None:
        active_mode = self.mode or get_trading_mode()
        with db_session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM declarative_strategy_legs
                WHERE strategy_id = ? AND mode = ? AND status = 'OPEN'
                """,
                (self.strategy_id, active_mode),
            ).fetchall()
        self._open_legs.clear()
        for r in rows:
            item = dict(r)
            item["ltp"] = float(item["entry_price"])
            self._open_legs[item["leg_id"]] = item

    def _resample_from_1m(self, candles_1m: list[dict], tf_seconds: int) -> list[dict]:
        if tf_seconds == 60:
            return candles_1m[-120:]
        grouped: dict[datetime, dict] = {}
        for c in candles_1m:
            dt_ist = datetime.fromisoformat(c["timestamp"])
            b_start = self._bucket_start_ist(dt_ist, tf_seconds)
            existing = grouped.get(b_start)
            if existing is None:
                grouped[b_start] = {
                    "timestamp": b_start.isoformat(),
                    "open": c["open"],
                    "high": c["high"],
                    "low": c["low"],
                    "close": c["close"],
                }
            else:
                existing["high"] = max(existing["high"], c["high"])
                existing["low"] = min(existing["low"], c["low"])
                existing["close"] = c["close"]
        ordered = [grouped[k] for k in sorted(grouped.keys())]
        return ordered[:-1][-120:] if len(ordered) > 1 else ordered

    def _warmup_from_timescaledb(self, spot_token: int, needed: dict[str, int]) -> None:
        pool = getattr(market_data_storage, "_pool", None)
        if not pool or not needed:
            return

        max_tf_sec = max(TIMEFRAME_SECONDS[tf] for tf in needed)
        max_bars = max(needed.values())
        trading_days = max(1, math.ceil((max_tf_sec * max_bars) / 22500.0))
        lookback_days = min(7, trading_days + 3)

        try:
            with pool.connection(timeout=3.0) as conn:
                has_ticks = conn.execute(
                    """
                    SELECT 1 FROM market_ticks
                    WHERE instrument_token = %s
                      AND exchange_timestamp >= NOW() - make_interval(days => %s)
                    LIMIT 1;
                    """,
                    (spot_token, lookback_days),
                ).fetchone()
                if not has_ticks:
                    return

                rows = conn.execute(
                    """
                    SELECT
                        time_bucket(INTERVAL '60 seconds', exchange_timestamp) AS bucket,
                        FIRST(last_price, exchange_timestamp) AS open,
                        MAX(last_price) AS high,
                        MIN(last_price) AS low,
                        LAST(last_price, exchange_timestamp) AS close
                    FROM market_ticks
                    WHERE instrument_token = %s
                      AND exchange_timestamp >= NOW() - make_interval(days => %s)
                    GROUP BY bucket
                    ORDER BY bucket ASC;
                    """,
                    (spot_token, lookback_days),
                ).fetchall()

                if not rows:
                    return

                candles_1m = [
                    {
                        "timestamp": r[0].astimezone(IST).isoformat(),
                        "open": float(r[1]),
                        "high": float(r[2]),
                        "low": float(r[3]),
                        "close": float(r[4]),
                    }
                    for r in rows
                ]
                for tf in needed:
                    self._candles[tf] = self._resample_from_1m(candles_1m, TIMEFRAME_SECONDS[tf])
        except Exception as exc:
            log_audit_event(
                "DECL_WARMUP_WARN",
                f"[{self.strategy_id}] TimescaleDB warmup skipped: {exc}",
                severity="WARN",
            )


    def _bucket_start_ist(self, dt_ist: datetime, tf_seconds: int) -> datetime:
        mins = dt_ist.hour * 60 + dt_ist.minute
        session_open = 9 * 60 + 15
        tf_mins = tf_seconds // 60
        if mins >= session_open:
            aligned = session_open + ((mins - session_open) // tf_mins) * tf_mins
        else:
            aligned = (mins // tf_mins) * tf_mins
        return dt_ist.replace(hour=aligned // 60, minute=aligned % 60, second=0, microsecond=0)

    def _sync_live_leg_entry_prices(self, tok: int, ltp: float) -> None:
        if getattr(self, "_is_backtest", False):
            return
        active_mode = self.mode or get_trading_mode()
        for leg in self._open_legs.values():
            if float(leg.get("entry_price") or 0.0) > 0:
                continue

            resolved_px = 0.0
            with db_session() as conn:
                if leg.get("entry_order_id"):
                    ord_row = conn.execute(
                        "SELECT average_price FROM orders WHERE client_order_id = ?",
                        (leg["entry_order_id"],),
                    ).fetchone()
                    if ord_row and float(ord_row["average_price"] or 0.0) > 0:
                        resolved_px = float(ord_row["average_price"])

                if resolved_px <= 0:
                    pos_row = conn.execute(
                        """
                        SELECT avg_price FROM positions
                        WHERE mode = ? AND tradingsymbol = ? AND net_qty != 0
                        """,
                        (active_mode, leg["tradingsymbol"]),
                    ).fetchone()
                    if pos_row and float(pos_row["avg_price"] or 0.0) > 0:
                        resolved_px = float(pos_row["avg_price"])

            if resolved_px > 0:
                leg["entry_price"] = resolved_px
                if float(leg.get("ltp") or 0.0) <= 0:
                    leg["ltp"] = resolved_px
                if leg.get("id"):
                    with db_session() as conn:
                        conn.execute(
                            "UPDATE declarative_strategy_legs SET entry_price = ? WHERE id = ?",
                            (resolved_px, leg["id"]),
                        )

    def on_tick(self, tick: dict) -> None:
        with self._rt_lock:
            tok = int(tick.get("instrument_token") or 0)
            ltp = float(tick.get("ltp") or 0.0)
            if ltp <= 0:
                return

            ts_raw = (
                tick.get("updated_at")
                or tick.get("exchange_timestamp")
                or tick.get("timestamp")
                or utc_now()
            )
            dt_utc = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if dt_utc.tzinfo is None:
                dt_utc = dt_utc.replace(tzinfo=timezone.utc)
            dt_ist = dt_utc.astimezone(IST)
            self._last_tick_ts = dt_ist.timestamp()

            for leg in self._open_legs.values():
                if int(leg["instrument_token"]) == tok:
                    leg["ltp"] = ltp
                    leg["has_live_tick"] = True

            # Never evaluate combined SL/Target while a multi-leg batch is mid-entry
            if self._open_legs and not self._entering_batch:
                self._sync_live_leg_entry_prices(tok, ltp)
                is_backtest = getattr(self, "_is_backtest", False)
                if all(
                    float(l.get("entry_price") or 0.0) > 0
                    and float(l.get("ltp") or 0.0) > 0
                    and (is_backtest or l.get("has_live_tick", False))
                    for l in self._open_legs.values()
                ):
                    self._check_risk_and_time_exits(dt_ist)

            if tok != self._spot_token:
                return

            for tf, sec in TIMEFRAME_SECONDS.items():
                b_start = self._bucket_start_ist(dt_ist, sec)
                bucket = self._current_buckets.get(tf)
                if bucket is None:
                    self._current_buckets[tf] = {
                        "start": b_start,
                        "open": ltp,
                        "high": ltp,
                        "low": ltp,
                        "close": ltp,
                    }
                elif bucket["start"] == b_start:
                    bucket["high"] = max(bucket["high"], ltp)
                    bucket["low"] = min(bucket["low"], ltp)
                    bucket["close"] = ltp
                else:
                    closed = {
                        "timestamp": bucket["start"].isoformat(),
                        "open": bucket["open"],
                        "high": bucket["high"],
                        "low": bucket["low"],
                        "close": bucket["close"],
                    }
                    self._current_buckets[tf] = {
                        "start": b_start,
                        "open": ltp,
                        "high": ltp,
                        "low": ltp,
                        "close": ltp,
                    }
                    self._on_tf_candle_close(tf, closed, dt_ist)

    def _on_tf_candle_close(self, tf: str, candle: dict, dt_ist: datetime) -> None:
        buf = self._candles[tf]
        buf.append(candle)
        if len(buf) > 250:
            self._candles[tf] = buf[-250:]

        primary_tf = next(iter(self.definition.signals.values())).timeframe if self.definition.signals else "1m"
        max_hold = int(self.params.get("max_hold_candles", self.definition.risk.max_hold_candles))
        if self._open_legs and tf == primary_tf and max_hold > 0:
            self._candles_held += 1
            if self._candles_held >= max_hold:
                self._close_all_legs(f"Max Hold Candles ({self._candles_held}x {tf})")
                return

        candle_time_str = candle["timestamp"][11:19]
        if candle_time_str < self.definition.schedule.entry_start:
            return

        has_leg_triggers = any(leg.entry_signal for leg in self.definition.legs)
        for sig_name, sig_spec in self.definition.signals.items():
            if sig_spec.timeframe != tf:
                continue
            triggered = self._evaluate_signal(sig_name, sig_spec)
            if not triggered:
                continue

            if sig_name == self.definition.exit_signal and self._open_legs:
                self._close_all_legs(f"Signal Exit ({sig_name})")
            elif not self._open_legs and not self._entering_batch:
                if has_leg_triggers:
                    matching_legs = [
                        leg for leg in self.definition.legs
                        if (leg.entry_signal or self.definition.entry_signal) == sig_name
                    ]
                    if matching_legs:
                        self._try_enter(dt_ist, float(candle["close"]), target_legs=matching_legs)
                elif sig_name == self.definition.entry_signal:
                    self._try_enter(dt_ist, float(candle["close"]))

    def _evaluate_signal(self, sig_name: str, spec: SignalSpec) -> bool:
        results: list[bool] = []
        for idx, rule in enumerate(spec.rules):
            key = f"{sig_name}:{idx}"
            if rule.type == "CONSECUTIVE":
                rows = self._candles.get(spec.timeframe) or []
                if len(rows) < rule.count:
                    results.append(False)
                    continue
                ok = True
                for r in rows[-rule.count:]:
                    a = float(r[rule.left.field.lower()]) + float(rule.left.offset or 0.0)
                    b = float(r[rule.right.field.lower()]) + float(rule.right.offset or 0.0)
                    if not self._compare_nums(a, rule.op, b, None, None):
                        ok = False
                        break
                results.append(ok)
            else:
                l_val = _compute_operand(rule.left, self._candles, spec.timeframe)
                r_val = _compute_operand(rule.right, self._candles, spec.timeframe)
                prev_l, prev_r = self._prev_rule_vals.get(key, (None, None))
                self._prev_rule_vals[key] = (l_val, r_val)
                if l_val is None or r_val is None:
                    results.append(False)
                else:
                    results.append(self._compare_nums(l_val, rule.op, r_val, prev_l, prev_r))

        return all(results) if spec.logic == "ALL" else any(results)

    @staticmethod
    def _compare_nums(
        l_val: float,
        op: str,
        r_val: float,
        prev_l: float | None,
        prev_r: float | None,
    ) -> bool:
        if op == "GT":
            return l_val > r_val
        if op == "GTE":
            return l_val >= r_val
        if op == "LT":
            return l_val < r_val
        if op == "LTE":
            return l_val <= r_val
        if op == "EQ":
            return abs(l_val - r_val) < 1e-6
        if op == "NEQ":
            return abs(l_val - r_val) >= 1e-6
        if op == "CROSSES_ABOVE":
            return prev_l is not None and prev_r is not None and prev_l <= prev_r and l_val > r_val
        if op == "CROSSES_BELOW":
            return prev_l is not None and prev_r is not None and prev_l >= prev_r and l_val < r_val
        return False

    def _resolve_leg_contract(self, leg: LegSpec, spot: float) -> dict:
        opt_exch = OPT_EXCHANGE_MAP[self.definition.underlying]
        expiries = get_option_expiries(self.definition.underlying, exchange=opt_exch)
        if not expiries:
            raise ValueError(f"No {opt_exch} expiries found for {self.definition.underlying}.")

        if leg.expiry == "NEXT_WEEKLY":
            expiry = expiries[min(1, len(expiries) - 1)]
        elif leg.expiry == "MONTHLY":
            by_ym: dict[tuple[int, int], str] = {}
            for exp in expiries:
                d = datetime.strptime(exp[:10], "%Y-%m-%d")
                by_ym[(d.year, d.month)] = exp
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            future_monthly = [v for v in by_ym.values() if v >= today_str]
            expiry = future_monthly[0] if future_monthly else expiries[-1]
        else:
            expiry = expiries[0]
        chain = get_option_chain(self.definition.underlying, expiry=expiry, exchange=opt_exch)
        candidates = [c for c in chain if c["instrument_type"] == leg.option_type]
        if not candidates:
            raise ValueError(f"No {leg.option_type} contracts for {self.definition.underlying} {expiry}.")

        strikes = sorted({float(c["strike"]) for c in candidates})
        step = (
            min(strikes[i + 1] - strikes[i] for i in range(len(strikes) - 1))
            if len(strikes) > 1
            else (100.0 if self.definition.underlying in ("BANKNIFTY", "SENSEX") else 50.0)
        )

        mode = leg.strike.mode
        if mode == "FIXED":
            if leg.strike.fixed_strike is None:
                raise ValueError(f"Leg {leg.leg_id}: fixed_strike is required for FIXED mode.")
            return min(candidates, key=lambda c: abs(float(c["strike"]) - leg.strike.fixed_strike))

        if mode in ("ATM", "ITM", "OTM", "OFFSET"):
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
            return min(candidates, key=lambda c: abs(float(c["strike"]) - target_strike))

        atm_strike = round(spot / step) * step
        nearby = [c for c in candidates if abs(float(c["strike"]) - atm_strike) <= step * 12] or candidates
        prices = self._fetch_candidate_prices(nearby, opt_exch)

        if mode == "PREMIUM":
            if leg.strike.target_premium is None:
                raise ValueError(f"Leg {leg.leg_id}: target_premium required for PREMIUM mode.")
            target_px = float(leg.strike.target_premium)
            return min(nearby, key=lambda c: abs(prices.get(int(c["instrument_token"]), 0.0) - target_px))

        if leg.strike.target_delta is None:
            raise ValueError(f"Leg {leg.leg_id}: target_delta required for DELTA mode.")
        target_abs_delta = abs(float(leg.strike.target_delta))
        tte = _time_to_expiry_years(expiry)

        def _delta_diff(contract: dict) -> float:
            tok = int(contract["instrument_token"])
            px = prices.get(tok, 0.0)
            k = float(contract["strike"])
            iv = solve_implied_volatility(px, spot, k, tte, leg.option_type) if px > 0 else 0.16
            g = black76_price_and_greeks(spot, k, tte, iv, leg.option_type)
            return abs(abs(g["delta"]) - target_abs_delta)

        return min(nearby, key=_delta_diff)

    @staticmethod
    def _fetch_candidate_prices(contracts: list[dict], exchange: str) -> dict[int, float]:
        prices: dict[int, float] = {}
        missing_keys: list[str] = []
        key_to_tok: dict[str, int] = {}

        for c in contracts:
            tok = int(c["instrument_token"])
            tick = market_data.get_tick(tok)
            if tick and float(tick.get("ltp") or 0.0) > 0:
                prices[tok] = float(tick["ltp"])
            else:
                qkey = f"{exchange}:{c['tradingsymbol']}"
                missing_keys.append(qkey)
                key_to_tok[qkey] = tok

        if missing_keys:
            try:
                kite = get_kite_client()
                quotes = kite.quote(missing_keys)
                for qkey, tok in key_to_tok.items():
                    ltp = float((quotes.get(qkey) or {}).get("last_price") or 0.0)
                    if ltp > 0:
                        prices[tok] = ltp
            except Exception:
                pass
        return prices

    def _try_enter(
        self,
        dt_ist: datetime,
        spot: float,
        target_legs: list[LegSpec] | None = None,
    ) -> None:
        if self._open_legs or self._entering_batch:
            return

        today_str = dt_ist.strftime("%Y-%m-%d")
        if self._entry_date != today_str:
            self._entry_date = today_str
            self._entries_today = 0

        if self._entries_today >= self.definition.schedule.max_entries_per_day:
            return
        now_ts = dt_ist.timestamp()
        if (now_ts - self._last_exit_ts) < self.definition.schedule.cooldown_seconds:
            return

        t_str = dt_ist.strftime("%H:%M:%S")
        if not (self.definition.schedule.entry_start <= t_str <= self.definition.schedule.entry_end):
            return

        legs_to_enter = target_legs or self.definition.legs
        resolved: list[tuple[LegSpec, dict]] = []
        seen_symbols: set[str] = set()
        for leg in legs_to_enter:
            contract = self._resolve_leg_contract(leg, spot)
            if contract["tradingsymbol"] in seen_symbols:
                raise ValueError(f"Duplicate resolved contract {contract['tradingsymbol']} across legs.")
            seen_symbols.add(contract["tradingsymbol"])
            resolved.append((leg, contract))

        active_mode = self.mode or get_trading_mode()
        entered_legs: list[dict] = []
        is_backtest = getattr(self, "_is_backtest", False)
        self._entering_batch = True

        try:
            for leg, contract in resolved:
                qty = int(contract["lot_size"]) * int(leg.lots)
                tok = int(contract["instrument_token"])
                if not is_backtest:
                    market_data.subscribe([tok])

                res = self.submit_signal(
                    exchange=contract["exchange"],
                    tradingsymbol=contract["tradingsymbol"],
                    transaction_type=leg.action,
                    quantity=qty,
                    order_type=leg.order_type,
                    product=leg.product,
                    reason=f"Declarative entry {leg.leg_id}",
                )

                fill_px = float(res.get("average_price") or 0.0)
                if fill_px <= 0 and not is_backtest and active_mode == "PAPER":
                    t = market_data.get_tick(tok)
                    fill_px = float(t["ltp"]) if t else 0.0


                db_id = None
                if not is_backtest:
                    with db_session() as conn:
                        cur = conn.execute(
                            """
                            INSERT INTO declarative_strategy_legs (
                                strategy_id, mode, trade_date, leg_id, exchange,
                                tradingsymbol, instrument_token, action, quantity,
                                product, entry_order_id, entry_price, status, opened_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                            """,
                            (
                                self.strategy_id,
                                active_mode,
                                today_str,
                                leg.leg_id,
                                contract["exchange"],
                                contract["tradingsymbol"],
                                tok,
                                leg.action,
                                qty,
                                leg.product,
                                res.get("client_order_id"),
                                fill_px,
                                utc_now(),
                            ),
                        )
                        db_id = cur.lastrowid

                leg_record = {
                    "id": db_id,
                    "entry_order_id": res.get("client_order_id"),
                    "leg_id": leg.leg_id,
                    "exchange": contract["exchange"],
                    "tradingsymbol": contract["tradingsymbol"],
                    "instrument_token": tok,
                    "action": leg.action,
                    "quantity": qty,
                    "product": leg.product,
                    "entry_price": fill_px,
                    "ltp": fill_px,
                }
                self._open_legs[leg.leg_id] = leg_record
                entered_legs.append(leg_record)

            self._entries_today += 1
            self._peak_pnl = 0.0
            self._candles_held = 0
            if not is_backtest:
                strategy_engine.refresh_subscriptions()
        except Exception:
            # Roll back ONLY the legs entered in this failed batch
            for failed_leg in entered_legs:
                try:
                    self._close_single_leg(failed_leg["leg_id"], "Multi-leg entry rollback")
                except Exception as rb_exc:
                    log_audit_event(
                        "ROLLBACK_ERROR",
                        f"[{self.strategy_id}] Rollback failed for {failed_leg['leg_id']}: {rb_exc}",
                        severity="ERROR",
                    )
            raise
        finally:
            self._entering_batch = False

    def _compute_pnl_metric(self, total_pnl: float) -> float:
        basis = self.params.get("pnl_basis", self.definition.risk.pnl_basis)
        if basis == "RUPEE":
            return total_pnl
        if basis == "CAPITAL":
            cap = float(self.params.get("allocated_capital", self.definition.risk.allocated_capital) or 100000.0)
            return (total_pnl / cap) * 100.0 if cap > 0 else 0.0
        prem_notional = sum(float(l["entry_price"]) * int(l["quantity"]) for l in self._open_legs.values())
        return (total_pnl / prem_notional) * 100.0 if prem_notional > 0 else 0.0

    def _check_risk_and_time_exits(self, dt_ist: datetime) -> None:
        if dt_ist.strftime("%H:%M:%S") >= self.definition.schedule.force_exit:
            self._close_all_legs(f"Scheduled Exit ({self.definition.schedule.force_exit} IST)")
            return

        risk = self.definition.risk
        pnl_basis = self.params.get("pnl_basis", risk.pnl_basis)
        allocated_capital = float(self.params.get("allocated_capital", risk.allocated_capital) or 100000.0)
        combined_target = float(self.params.get("combined_target", risk.combined_target))
        combined_sl = float(self.params.get("combined_sl", risk.combined_sl))
        total_pnl = 0.0

        for leg_id, leg in list(self._open_legs.items()):
            sign = 1.0 if leg["action"] == "BUY" else -1.0
            leg_pnl = (float(leg["ltp"]) - float(leg["entry_price"])) * int(leg["quantity"]) * sign
            total_pnl += leg_pnl

            if risk.leg_target > 0 or risk.leg_sl > 0:
                if pnl_basis == "RUPEE":
                    leg_metric = leg_pnl
                elif pnl_basis == "CAPITAL":
                    leg_metric = (leg_pnl / allocated_capital) * 100.0 if allocated_capital > 0 else 0.0
                else:
                    notional = float(leg["entry_price"]) * int(leg["quantity"])
                    leg_metric = (leg_pnl / notional) * 100.0 if notional > 0 else 0.0

                if risk.leg_target > 0 and leg_metric >= risk.leg_target:
                    self._close_single_leg(leg_id, f"Leg Target ({leg_id})")
                elif risk.leg_sl > 0 and leg_metric <= -risk.leg_sl:
                    self._close_single_leg(leg_id, f"Leg Stop Loss ({leg_id})")

        if not self._open_legs:
            return

        self._peak_pnl = max(self._peak_pnl, total_pnl)
        metric = self._compute_pnl_metric(total_pnl)

        if combined_target > 0 and metric >= combined_target:
            self._close_all_legs("Combined Target Hit")
            return
        if combined_sl > 0 and metric <= -combined_sl:
            self._close_all_legs("Combined Stop Loss Hit")
            return

        if risk.trailing_sl.enabled:
            peak_metric = self._compute_pnl_metric(self._peak_pnl)
            if peak_metric >= risk.trailing_sl.activation:
                if (peak_metric - metric) >= risk.trailing_sl.trail:
                    self._close_all_legs("Trailing Stop Hit")

    def _close_single_leg(self, leg_id: str, reason: str) -> None:
        leg = self._open_legs.get(leg_id)
        if not leg:
            return
        exit_tx = "SELL" if leg["action"] == "BUY" else "BUY"
        res = self.submit_signal(
            exchange=leg["exchange"],
            tradingsymbol=leg["tradingsymbol"],
            transaction_type=exit_tx,
            quantity=int(leg["quantity"]),
            product=leg["product"],
            reason=reason,
        )
        if str(res.get("status") or "").upper() in ("REJECTED", "CANCELLED"):
            raise RuntimeError(
                f"Exit order for {leg['tradingsymbol']} was {res.get('status')}: {res.get('status_message') or ''}"
            )
        exit_px = float(res.get("average_price") or leg["ltp"] or 0.0)
        if leg.get("id"):
            with db_session() as conn:
                conn.execute(
                    """
                    UPDATE declarative_strategy_legs
                    SET status = 'CLOSED', exit_order_id = ?, exit_price = ?, closed_at = ?
                    WHERE id = ?
                    """,
                    (res.get("client_order_id"), exit_px, utc_now(), leg["id"]),
                )
        del self._open_legs[leg_id]
        if not self._open_legs:
            self._candles_held = 0
            self._last_exit_ts = self._last_tick_ts or datetime.now(timezone.utc).timestamp()
        if not getattr(self, "_is_backtest", False):
            strategy_engine.refresh_subscriptions()


    def _close_all_legs(self, reason: str) -> None:
        for leg_id in list(self._open_legs.keys()):
            self._close_single_leg(leg_id, reason)


class DeclarativeStrategyService:
    def load_all_into_engine(self) -> None:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM declarative_strategies ORDER BY created_at ASC").fetchall()
        for r in rows:
            try:
                defn = DeclarativeStrategyDefinition.model_validate_json(r["definition_json"])
                self._register_or_replace(defn)
            except Exception as exc:
                log_audit_event(
                    "DECL_LOAD_ERROR",
                    f"Failed to load declarative strategy {r['strategy_id']}: {exc}",
                    severity="ERROR",
                )

    def _register_or_replace(self, defn: DeclarativeStrategyDefinition) -> DeclarativeStrategy:
        strat = DeclarativeStrategy(defn)
        strategy_engine.register(strat)
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO strategies (strategy_id, name, description, status, params_json, updated_at)
                VALUES (?, ?, ?, 'STOPPED', ?, ?)
                ON CONFLICT(strategy_id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    params_json = excluded.params_json,
                    updated_at = excluded.updated_at
                """,
                (defn.strategy_id, strat.name, strat.description, json.dumps(strat.params), utc_now()),
            )
        return strat

    def validate_definition(self, payload: dict[str, Any]) -> dict[str, Any]:
        defn = DeclarativeStrategyDefinition.model_validate(payload)
        return {
            "valid": True,
            "strategy_id": defn.strategy_id,
            "name": defn.name,
            "underlying": defn.underlying,
            "legs": len(defn.legs),
            "signals": list(defn.signals.keys()),
            "definition": defn.model_dump(),
        }

    def save_definition(self, payload: dict[str, Any], source_xml: str | None = None) -> dict[str, Any]:
        defn = DeclarativeStrategyDefinition.model_validate(payload)
        existing_rt = strategy_engine._strategies.get(defn.strategy_id)
        if existing_rt and existing_rt.status in ("RUNNING", "PAUSED"):
            raise ValueError("Stop the strategy before modifying its definition.")

        now = utc_now()
        def_json = defn.model_dump_json()
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO declarative_strategies (
                    strategy_id, name, version, definition_json, source_xml, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strategy_id) DO UPDATE SET
                    name = excluded.name,
                    version = excluded.version,
                    definition_json = excluded.definition_json,
                    source_xml = COALESCE(excluded.source_xml, declarative_strategies.source_xml),
                    updated_at = excluded.updated_at
                """,
                (defn.strategy_id, defn.name, defn.version, def_json, source_xml, now, now),
            )
            conn.execute(
                """
                UPDATE strategies
                SET name = ?, description = ?, updated_at = ?
                WHERE strategy_id = ?
                """,
                (defn.name, defn.description, now, defn.strategy_id),
            )

        self._register_or_replace(defn)
        log_audit_event("DECL_STRATEGY_SAVED", f"Saved declarative strategy {defn.strategy_id} v{defn.version}.")
        return self.get_definition(defn.strategy_id)

    def list_definitions(self) -> list[dict[str, Any]]:
        with db_session() as conn:
            rows = conn.execute("SELECT * FROM declarative_strategies ORDER BY updated_at DESC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            rt = strategy_engine._strategies.get(r["strategy_id"])
            out.append({
                "strategy_id": r["strategy_id"],
                "name": r["name"],
                "version": r["version"],
                "status": rt.status if rt else "STOPPED",
                "mode": rt.mode if rt else None,
                "definition": json.loads(r["definition_json"]),
                "source_xml": r["source_xml"],
                "updated_at": r["updated_at"],
            })
        return out

    def get_definition(self, strategy_id: str) -> dict[str, Any]:
        sid = strategy_id.strip().upper()
        with db_session() as conn:
            row = conn.execute(
                "SELECT * FROM declarative_strategies WHERE strategy_id = ?", (sid,)
            ).fetchone()
        if not row:
            raise KeyError(f"Declarative strategy '{sid}' not found.")
        rt = strategy_engine._strategies.get(sid)
        return {
            "strategy_id": row["strategy_id"],
            "name": row["name"],
            "version": row["version"],
            "status": rt.status if rt else "STOPPED",
            "mode": rt.mode if rt else None,
            "definition": json.loads(row["definition_json"]),
            "source_xml": row["source_xml"],
            "updated_at": row["updated_at"],
        }

    def delete_definition(self, strategy_id: str) -> dict[str, Any]:
        sid = strategy_id.strip().upper()
        rt = strategy_engine._strategies.get(sid)
        if rt and rt.status in ("RUNNING", "PAUSED"):
            raise ValueError("Stop the strategy before deleting it.")
        with db_session() as conn:
            conn.execute("DELETE FROM declarative_strategies WHERE strategy_id = ?", (sid,))
            conn.execute("DELETE FROM strategies WHERE strategy_id = ?", (sid,))
        strategy_engine._strategies.pop(sid, None)
        return {"deleted": sid}


declarative_strategy_service = DeclarativeStrategyService()
