import threading
import time
from datetime import datetime
from database import db_session, log_audit_event, utc_now
from greeks_engine import (
    black76_price_and_greeks,
    compute_portfolio_greeks,
    get_hedger_config,
    record_hedge_event,
    solve_implied_volatility,
    _time_to_expiry_years,
)
from instrument_master import get_option_chain, get_option_expiries, lookup_instrument
from market_data import market_data
from oms import OrderRequest, get_trading_mode, place_order
from risk_engine import get_risk_limits
from alert_service import alert_service



class AutoHedgerWorker:
    """
    Independent background worker that monitors portfolio Greeks/Delta across
    open positions and automatically buys protective OTM wings or unwinds
    excess hedges when exposure breaches configured thresholds.
    """

    def __init__(self, poll_interval_seconds: float = 3.0):
        self.poll_interval = poll_interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_action_ts: dict[str, float] = {}
        self._last_run_at: str | None = None
        self._last_error: str | None = None
        self._cycles_completed: int = 0

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="auto-hedger-worker", daemon=True
        )
        self._thread.start()
        log_audit_event("AUTO_HEDGER_STARTED", "Independent AutoHedger background worker started.")

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4.0)
        log_audit_event("AUTO_HEDGER_STOPPED", "AutoHedger background worker stopped.")

    def status(self) -> dict:
        cfg = get_hedger_config()
        return {
            "worker_alive": bool(self._thread and self._thread.is_alive()),
            "enabled": cfg["enabled"],
            "trading_mode": get_trading_mode(),
            "poll_interval_seconds": self.poll_interval,
            "cycles_completed": self._cycles_completed,
            "last_run_at": self._last_run_at,
            "last_error": self._last_error,
            "config": cfg,
        }

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                cfg = get_hedger_config()
                if cfg.get("enabled"):
                    self.evaluate_once(force=False)
            except Exception as exc:
                self._last_error = str(exc)
            self._stop_event.wait(self.poll_interval)

    def _in_cooldown(self, key: str, cooldown_sec: int) -> bool:
        last = self._last_action_ts.get(key, 0.0)
        return (time.monotonic() - last) < cooldown_sec

    def _mark_cooldown(self, key: str):
        self._last_action_ts[key] = time.monotonic()

    def _active_expiry_for_underlying(self, underlying: str, legs: list[dict]) -> str | None:
        """Uses the nearest expiry from currently open option legs, or the nearest weekly expiry."""
        leg_expiries = sorted(
            {leg["expiry"] for leg in legs if leg.get("expiry") and leg.get("instrument_type") in ("CE", "PE")}
        )
        if leg_expiries:
            return leg_expiries[0]
        expiries = get_option_expiries(underlying)
        return expiries[0] if expiries else None

    def _select_otm_wing_contract(
        self,
        underlying: str,
        expiry: str,
        spot: float,
        option_type: str,
        offset_strikes: int,
    ) -> dict | None:
        """
        Finds an OTM CE (above spot) or OTM PE (below spot) shifted by `offset_strikes`
        from the ATM strike, along with its estimated unit Delta.
        """
        chain = get_option_chain(underlying, expiry=expiry)
        if not chain or spot <= 0:
            return None

        strikes = sorted({float(row["strike"]) for row in chain if float(row.get("strike") or 0) > 0})
        if not strikes:
            return None

        atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
        opt = option_type.upper()

        if opt == "CE":
            target_idx = min(len(strikes) - 1, atm_idx + max(1, offset_strikes))
        else:
            target_idx = max(0, atm_idx - max(1, offset_strikes))

        target_strike = strikes[target_idx]
        candidate = next(
            (
                row
                for row in chain
                if float(row.get("strike") or 0) == target_strike
                and (row.get("instrument_type") or "").upper() == opt
            ),
            None,
        )
        if not candidate:
            return None

        token = int(candidate["instrument_token"])
        market_data.subscribe([token])
        tick = market_data.get_tick(token)
        ltp = float(tick["ltp"]) if tick and float(tick.get("ltp") or 0) > 0 else float(candidate.get("last_price") or 0.0)

        tte = _time_to_expiry_years(expiry)
        iv = solve_implied_volatility(ltp, spot, target_strike, tte, opt) if ltp > 0 else 0.16
        greeks = black76_price_and_greeks(spot, target_strike, tte, iv, opt)

        unit_delta = greeks["delta"]
        if abs(unit_delta) < 0.05:
            unit_delta = 0.15 if opt == "CE" else -0.15

        return {
            "exchange": candidate.get("exchange", "NFO"),
            "tradingsymbol": candidate["tradingsymbol"],
            "instrument_token": token,
            "strike": target_strike,
            "lot_size": int(candidate.get("lot_size") or 1),
            "ltp": ltp,
            "unit_delta": unit_delta,
        }

    def _find_open_hedge_legs(self, mode: str, underlying: str, product: str) -> list[dict]:
        """Returns open long option positions that were originally opened by AUTO_HEDGER."""
        with db_session() as conn:
            hedge_symbols = {
                r["tradingsymbol"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT tradingsymbol FROM hedge_events
                    WHERE mode = ? AND underlying = ? AND action_type IN ('DELTA_HEDGE', 'TAIL_WING_GUARD')
                    """,
                    (mode, underlying),
                ).fetchall()
            }
            if not hedge_symbols:
                return []

            placeholders = ",".join("?" for _ in hedge_symbols)
            rows = conn.execute(
                f"""
                SELECT * FROM positions
                WHERE mode = ? AND product = ? AND net_qty > 0
                  AND tradingsymbol IN ({placeholders})
                """,
                [mode, product, *hedge_symbols],
            ).fetchall()

        result = []
        for r in rows:
            item = dict(r)
            inst = lookup_instrument(item["exchange"], item["tradingsymbol"]) or {}
            if (inst.get("name") or "").upper() == underlying:
                item["lot_size"] = int(inst.get("lot_size") or 1)
                item["instrument_type"] = (inst.get("instrument_type") or "").upper()
                item["strike"] = float(inst.get("strike") or 0.0)
                item["expiry"] = inst.get("expiry")
                result.append(item)
        return result

    def _execute_hedge_order(
        self,
        *,
        mode: str,
        underlying: str,
        trigger_reason: str,
        action_type: str,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        product: str,
        delta_before: float,
        delta_after_est: float,
    ) -> dict:
        req = OrderRequest(
            strategy_id="AUTO_HEDGER",
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            quantity=quantity,
            order_type="MARKET",
            product=product,
            mode=mode,
        )
        res = place_order(req, bypass_risk=False)
        record_hedge_event(
            mode=mode,
            underlying=underlying,
            trigger_reason=trigger_reason,
            action_type=action_type,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            quantity=quantity,
            delta_before=delta_before,
            delta_after_est=delta_after_est,
            client_order_id=res.get("client_order_id"),
            status=res.get("status", "EXECUTED"),
        )
        log_audit_event(
            "AUTO_HEDGE_EXECUTED",
            f"[{mode}] {action_type} ({underlying}): {transaction_type} {quantity} {tradingsymbol} | "
            f"Delta {delta_before:+.2f} -> ~{delta_after_est:+.2f} lots",
            severity="WARN",
        )
        alert_service.notify_async(
            event_type="AUTO_HEDGER",
            title=f"AutoHedger Executed ({action_type})",
            message=(
                f"[{mode}] {underlying}: {transaction_type} {quantity} {tradingsymbol}\n"
                f"Reason: {trigger_reason}\n"
                f"Delta: {delta_before:+.2f} -> ~{delta_after_est:+.2f} lots"
            ),
            severity="WARN",
        )

        return res


    def evaluate_once(self, force: bool = False) -> dict:
        """
        Evaluates portfolio Greeks across all underlyings and executes protective
        hedges or excess hedge unwinds if thresholds are breached.
        """
        with self._lock:
            self._cycles_completed += 1
            self._last_run_at = utc_now()

            limits = get_risk_limits()
            if limits.get("kill_switch_active"):
                return {"status": "skipped", "reason": "Kill Switch is active"}

            cfg = get_hedger_config()
            if not cfg.get("enabled") and not force:
                return {"status": "skipped", "reason": "AutoHedger is disabled"}

            mode = get_trading_mode()
            exposure = compute_portfolio_greeks(mode=mode)
            max_delta = float(cfg["max_net_delta_lots"])
            target_delta = float(cfg["target_net_delta_lots"])
            offset_strikes = int(cfg["hedge_wing_offset_strikes"])
            protect_naked = bool(cfg["protect_naked_shorts"])
            cooldown_sec = int(cfg["cooldown_seconds"])
            auto_unwind = bool(cfg["auto_unwind_excess"])
            product = str(cfg["product"]).upper()

            actions_taken = []
            errors = []

            for bucket in exposure.get("by_underlying", []):
                underlying = bucket["underlying"]
                spot = float(bucket["spot"] or 0.0)
                net_delta_lots = float(bucket["net_delta_lots"])
                u_legs = [
                    leg for leg in exposure.get("legs", []) if leg["underlying"] == underlying
                ]

                # Only hedge index/stock underlyings that have an option chain
                expiry = self._active_expiry_for_underlying(underlying, u_legs)
                if not expiry or spot <= 0:
                    continue

                # 1. Tail-Risk Naked Short Wing Guard
                if protect_naked:
                    for opt_type, naked_lots in (
                        ("CE", float(bucket["naked_short_ce_lots"])),
                        ("PE", float(bucket["naked_short_pe_lots"])),
                    ):
                        if naked_lots >= 1.0:
                            cd_key = f"{mode}:{underlying}:TAIL_{opt_type}"
                            if not force and self._in_cooldown(cd_key, cooldown_sec):
                                continue
                            wing = self._select_otm_wing_contract(
                                underlying, expiry, spot, opt_type, offset_strikes
                            )
                            if wing:
                                lots_to_buy = max(1, int(round(naked_lots)))
                                qty = lots_to_buy * wing["lot_size"]
                                est_after = net_delta_lots + (lots_to_buy * wing["unit_delta"])
                                try:
                                    res = self._execute_hedge_order(
                                        mode=mode,
                                        underlying=underlying,
                                        trigger_reason=f"Naked short {opt_type} ({naked_lots:.1f} lots) unprotected",
                                        action_type="TAIL_WING_GUARD",
                                        exchange=wing["exchange"],
                                        tradingsymbol=wing["tradingsymbol"],
                                        transaction_type="BUY",
                                        quantity=qty,
                                        product=product,
                                        delta_before=net_delta_lots,
                                        delta_after_est=est_after,
                                    )
                                    self._mark_cooldown(cd_key)
                                    actions_taken.append(res)
                                    net_delta_lots = est_after
                                except Exception as exc:
                                    errors.append(f"{underlying} tail guard failed: {exc}")

                # 2. Directional Net Delta Breach Guard
                if abs(net_delta_lots) > max_delta:
                    cd_key = f"{mode}:{underlying}:DELTA_HEDGE"
                    if not force and self._in_cooldown(cd_key, cooldown_sec):
                        continue

                    # Positive net delta -> buy OTM PE (negative delta); Negative net delta -> buy OTM CE (positive delta)
                    hedge_opt = "PE" if net_delta_lots > 0 else "CE"
                    excess_lots = abs(net_delta_lots) - target_delta
                    wing = self._select_otm_wing_contract(
                        underlying, expiry, spot, hedge_opt, offset_strikes
                    )
                    if wing and abs(wing["unit_delta"]) > 0:
                        lots_needed = max(1, int(round(excess_lots / abs(wing["unit_delta"]))))
                        lots_needed = min(lots_needed, 10)  # Safety cap per single hedge pulse
                        qty = lots_needed * wing["lot_size"]
                        est_after = net_delta_lots + (lots_needed * wing["unit_delta"])
                        try:
                            res = self._execute_hedge_order(
                                mode=mode,
                                underlying=underlying,
                                trigger_reason=f"Net Delta {net_delta_lots:+.2f} lots breached ±{max_delta:.2f} limit",
                                action_type="DELTA_HEDGE",
                                exchange=wing["exchange"],
                                tradingsymbol=wing["tradingsymbol"],
                                transaction_type="BUY",
                                quantity=qty,
                                product=product,
                                delta_before=net_delta_lots,
                                delta_after_est=est_after,
                            )
                            self._mark_cooldown(cd_key)
                            actions_taken.append(res)
                        except Exception as exc:
                            errors.append(f"{underlying} delta hedge failed: {exc}")

                # 3. Auto-Unwind Excess Hedge Wings When Primary Position Closes
                elif (
                    auto_unwind
                    and bucket["short_ce_lots"] == 0
                    and bucket["short_pe_lots"] == 0
                    and abs(net_delta_lots) <= target_delta
                ):
                    open_hedges = self._find_open_hedge_legs(mode, underlying, product)
                    # Unwind only if the ONLY remaining open legs on this underlying are AUTO_HEDGER wings
                    if open_hedges and len(open_hedges) == bucket["open_legs"]:
                        cd_key = f"{mode}:{underlying}:UNWIND"
                        if not force and self._in_cooldown(cd_key, cooldown_sec):
                            continue
                        for h_leg in open_hedges:
                            qty = int(h_leg["net_qty"])
                            if qty <= 0:
                                continue
                            try:
                                res = self._execute_hedge_order(
                                    mode=mode,
                                    underlying=underlying,
                                    trigger_reason="Primary exposure flat; unwinding residual hedge wing",
                                    action_type="HEDGE_UNWIND",
                                    exchange=h_leg["exchange"],
                                    tradingsymbol=h_leg["tradingsymbol"],
                                    transaction_type="SELL",
                                    quantity=qty,
                                    product=product,
                                    delta_before=net_delta_lots,
                                    delta_after_est=0.0,
                                )
                                self._mark_cooldown(cd_key)
                                actions_taken.append(res)
                            except Exception as exc:
                                errors.append(f"{underlying} unwind failed: {exc}")

            self._last_error = errors[-1] if errors else None
            return {
                "status": "evaluated",
                "mode": mode,
                "actions_taken": len(actions_taken),
                "orders": actions_taken,
                "errors": errors,
            }


auto_hedger = AutoHedgerWorker(poll_interval_seconds=3.0)
