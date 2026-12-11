from datetime import datetime
from zoneinfo import ZoneInfo
from kiteconnect import KiteConnect
from config import SYNC_EXCHANGES
from database import db_session, log_audit_event, utc_now

IST = ZoneInfo("Asia/Kolkata")


def today_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def get_instrument_sync_status() -> dict:
    """Returns last synced IST date and total cached instruments."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT value, updated_at FROM system_state WHERE key = 'instruments_synced_date'"
        ).fetchone()
        count_row = conn.execute("SELECT COUNT(*) AS cnt FROM instruments").fetchone()

    synced_date = row["value"] if row else None
    total_count = count_row["cnt"] if count_row else 0
    return {
        "synced_date": synced_date,
        "is_fresh_today": synced_date == today_ist_str() and total_count > 0,
        "total_instruments": total_count,
        "updated_at": row["updated_at"] if row else None,
    }


def sync_instruments(kite: KiteConnect, force: bool = False) -> dict:
    """Fetches NSE & NFO instrument dumps from Zerodha and caches them in SQLite."""
    status = get_instrument_sync_status()
    if status["is_fresh_today"] and not force:
        return {
            "status": "skipped",
            "reason": "Already synced for today",
            **status,
        }

    today_str = today_ist_str()
    rows_to_insert = []

    for exchange in SYNC_EXCHANGES:
        raw_list = kite.instruments(exchange)
        for item in raw_list:
            expiry_val = item.get("expiry")
            if hasattr(expiry_val, "strftime"):
                expiry_str = expiry_val.strftime("%Y-%m-%d")
            elif expiry_val:
                expiry_str = str(expiry_val)[:10]
            else:
                expiry_str = None

            rows_to_insert.append(
                (
                    int(item["instrument_token"]),
                    int(item.get("exchange_token") or 0),
                    item["tradingsymbol"],
                    item.get("name") or "",
                    float(item.get("last_price") or 0.0),
                    expiry_str,
                    float(item.get("strike") or 0.0),
                    float(item.get("tick_size") or 0.05),
                    int(item.get("lot_size") or 1),
                    item.get("instrument_type") or "",
                    item.get("segment") or "",
                    item["exchange"],
                    today_str,
                )
            )

    with db_session() as conn:
        conn.execute("DELETE FROM instruments")
        conn.executemany(
            """
            INSERT INTO instruments (
                instrument_token, exchange_token, tradingsymbol, name,
                last_price, expiry, strike, tick_size, lot_size,
                instrument_type, segment, exchange, synced_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )
        conn.execute(
            """
            INSERT INTO system_state (key, value, updated_at)
            VALUES ('instruments_synced_date', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (today_str, utc_now()),
        )

    log_audit_event(
        "INSTRUMENT_SYNC",
        f"Synced {len(rows_to_insert)} instruments across {SYNC_EXCHANGES} for {today_str}.",
    )
    return {"status": "synced", **get_instrument_sync_status()}


def lookup_instrument(exchange: str, tradingsymbol: str) -> dict | None:
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT * FROM instruments
            WHERE exchange = ? AND tradingsymbol = ?
            """,
            (exchange.upper(), tradingsymbol.upper()),
        ).fetchone()
    return dict(row) if row else None


def search_instruments(query: str, exchange: str | None = None, limit: int = 25) -> list[dict]:
    pattern = f"%{query.strip().upper()}%"
    with db_session() as conn:
        if exchange:
            rows = conn.execute(
                """
                SELECT instrument_token, exchange, tradingsymbol, name, expiry,
                       strike, lot_size, tick_size, instrument_type
                FROM instruments
                WHERE exchange = ? AND (tradingsymbol LIKE ? OR name LIKE ?)
                ORDER BY expiry ASC, strike ASC
                LIMIT ?
                """,
                (exchange.upper(), pattern, pattern, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT instrument_token, exchange, tradingsymbol, name, expiry,
                       strike, lot_size, tick_size, instrument_type
                FROM instruments
                WHERE tradingsymbol LIKE ? OR name LIKE ?
                ORDER BY expiry ASC, strike ASC
                LIMIT ?
                """,
                (pattern, pattern, limit),
            ).fetchall()
    return [dict(r) for r in rows]


def get_option_expiries(underlying: str = "NIFTY", exchange: str = "NFO") -> list[str]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT expiry
            FROM instruments
            WHERE exchange = ? AND name = ? AND expiry IS NOT NULL
              AND instrument_type IN ('CE', 'PE')
            ORDER BY expiry ASC
            """,
            (exchange.upper(), underlying.upper()),
        ).fetchall()
    return [r["expiry"] for r in rows]


def get_option_chain(
    underlying: str = "NIFTY", expiry: str | None = None, exchange: str = "NFO"
) -> list[dict]:
    if not expiry:
        expiries = get_option_expiries(underlying, exchange)
        if not expiries:
            return []
        expiry = expiries[0]

    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT instrument_token, exchange, tradingsymbol, name, expiry,
                   strike, lot_size, tick_size, instrument_type
            FROM instruments
            WHERE exchange = ? AND name = ? AND expiry = ?
              AND instrument_type IN ('CE', 'PE')
            ORDER BY strike ASC, instrument_type ASC
            """,
            (exchange.upper(), underlying.upper(), expiry),
        ).fetchall()
    return [dict(r) for r in rows]
