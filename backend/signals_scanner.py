import csv
import io
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
import requests
from kiteconnect import KiteConnect

DATA_DIR = Path("/app/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)

NIFTY100_CACHE = DATA_DIR / "ind_nifty100list.csv"
NSE_INSTRUMENTS_CACHE = DATA_DIR / "nse_instruments.json"
CACHE_TTL_SECONDS = 86400  # 24 hours

NIFTY100_CSV_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv"


def _is_cache_fresh(path: Path) -> bool:
    return path.exists() and (time.time() - path.stat().st_mtime) < CACHE_TTL_SECONDS


def load_nifty100_constituents() -> list[dict]:
    """Fetches and parses official Nifty 100 constituents (Symbol & Company Name)."""
    if not _is_cache_fresh(NIFTY100_CACHE):
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/csv,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv",
        }
        resp = requests.get(NIFTY100_CSV_URL, headers=headers, timeout=15)
        resp.raise_for_status()
        NIFTY100_CACHE.write_text(resp.text, encoding="utf-8")

    raw_csv = NIFTY100_CACHE.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(raw_csv))

    constituents = []
    for row in reader:
        symbol = (row.get("Symbol") or "").strip().upper()
        company = (row.get("Company Name") or symbol).strip()
        series = (row.get("Series") or "EQ").strip().upper()
        if symbol and series == "EQ":
            constituents.append({"ticker": symbol, "company": company})

    return constituents


def get_nse_token_map(kite: KiteConnect) -> dict[str, int]:
    """Maps NSE trading symbols to Kite instrument tokens (cached daily)."""
    if _is_cache_fresh(NSE_INSTRUMENTS_CACHE):
        try:
            return json.loads(NSE_INSTRUMENTS_CACHE.read_text(encoding="utf-8"))
        except Exception:
            pass

    instruments = kite.instruments("NSE")
    token_map = {
        inst["tradingsymbol"].upper(): inst["instrument_token"]
        for inst in instruments
        if inst.get("segment") == "NSE" and inst.get("instrument_type") == "EQ"
    }
    NSE_INSTRUMENTS_CACHE.write_text(json.dumps(token_map), encoding="utf-8")
    return token_map


def _compute_sma(values: list[float], period: int) -> list[float | None]:
    """Computes Simple Moving Average list aligned with input values."""
    sma_list: list[float | None] = [None] * len(values)
    if len(values) < period:
        return sma_list

    window_sum = sum(values[:period])
    sma_list[period - 1] = window_sum / period

    for i in range(period, len(values)):
        window_sum += values[i] - values[i - period]
        sma_list[i] = window_sum / period

    return sma_list


def scan_nifty100_crossovers(
    kite: KiteConnect,
    short_sma: int = 6,
    long_sma: int = 30,
    lookback_days: int = 15,
    max_stocks: int = 100,
) -> dict:
    """Scans Nifty 100 stocks for the most recent SMA crossover within lookback_days."""
    if short_sma >= long_sma:
        raise ValueError("Short SMA must be smaller than Long SMA.")

    constituents = load_nifty100_constituents()[:max_stocks]
    token_map = get_nse_token_map(kite)

    # Fetch extra calendar days to cover weekends/holidays + long_sma warmup
    total_calendar_days = int((long_sma + lookback_days) * 1.7) + 20
    to_date = datetime.now()
    from_date = to_date - timedelta(days=total_calendar_days)

    signals = []
    scanned_count = 0
    errors = []

    for stock in constituents:
        ticker = stock["ticker"]
        token = token_map.get(ticker)
        if not token:
            continue

        try:
            candles = kite.historical_data(
                instrument_token=token,
                from_date=from_date,
                to_date=to_date,
                interval="day",
            )
            scanned_count += 1

            if len(candles) < long_sma + 2:
                continue

            closes = [float(c["close"]) for c in candles]
            dates = [
                c["date"].strftime("%Y-%m-%d")
                if hasattr(c["date"], "strftime")
                else str(c["date"])[:10]
                for c in candles
            ]

            short_series = _compute_sma(closes, short_sma)
            long_series = _compute_sma(closes, long_sma)

            # Restrict crossover check to the most recent `lookback_days` trading candles
            start_idx = max(long_sma, len(candles) - lookback_days)
            latest_crossover = None

            for idx in range(start_idx, len(candles)):
                prev_s, curr_s = short_series[idx - 1], short_series[idx]
                prev_l, curr_l = long_series[idx - 1], long_series[idx]

                if None in (prev_s, curr_s, prev_l, curr_l):
                    continue

                if prev_s <= prev_l and curr_s > curr_l:
                    latest_crossover = {
                        "crossover_type": "Bullish",
                        "crossover_date": dates[idx],
                    }
                elif prev_s >= prev_l and curr_s < curr_l:
                    latest_crossover = {
                        "crossover_type": "Bearish",
                        "crossover_date": dates[idx],
                    }

            if latest_crossover:
                signals.append(
                    {
                        "ticker": ticker,
                        "company": stock["company"],
                        "crossover_type": latest_crossover["crossover_type"],
                        "crossover_date": latest_crossover["crossover_date"],
                        "close": round(closes[-1], 2),
                        "short_sma": round(short_series[-1], 2),
                        "long_sma": round(long_series[-1], 2),
                    }
                )

            # Respect Kite historical API rate limit (3 requests/sec)
            time.sleep(0.35)

        except Exception as e:
            errors.append(f"{ticker}: {str(e)}")

    # Rank by most recent crossover date first, then alphabetically by ticker
    signals.sort(key=lambda item: (item["crossover_date"], item["ticker"]), reverse=True)
    for rank, item in enumerate(signals, start=1):
        item["rank"] = rank

    return {
        "scanned": scanned_count,
        "total_signals": len(signals),
        "short_period": short_sma,
        "long_period": long_sma,
        "signals": signals,
        "errors": errors[:5],
    }
