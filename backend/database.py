import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from config import DB_PATH


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session():
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Creates all Phase 1 core tables and indexes if they do not exist."""
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS system_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS instruments (
                instrument_token INTEGER PRIMARY KEY,
                exchange_token INTEGER,
                tradingsymbol TEXT NOT NULL,
                name TEXT,
                last_price REAL DEFAULT 0.0,
                expiry TEXT,
                strike REAL DEFAULT 0.0,
                tick_size REAL DEFAULT 0.05,
                lot_size INTEGER DEFAULT 1,
                instrument_type TEXT,
                segment TEXT,
                exchange TEXT NOT NULL,
                synced_date TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_instruments_symbol
                ON instruments (exchange, tradingsymbol);

            CREATE INDEX IF NOT EXISTS idx_instruments_name_expiry
                ON instruments (exchange, name, expiry, instrument_type);

            CREATE TABLE IF NOT EXISTS orders (
                client_order_id TEXT PRIMARY KEY,
                broker_order_id TEXT,
                strategy_id TEXT NOT NULL DEFAULT 'MANUAL',
                mode TEXT NOT NULL DEFAULT 'PAPER',
                exchange TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                instrument_token INTEGER NOT NULL,
                transaction_type TEXT NOT NULL,
                order_type TEXT NOT NULL DEFAULT 'MARKET',
                product TEXT NOT NULL DEFAULT 'MIS',
                quantity INTEGER NOT NULL,
                price REAL DEFAULT 0.0,
                trigger_price REAL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'PENDING',
                filled_qty INTEGER NOT NULL DEFAULT 0,
                average_price REAL NOT NULL DEFAULT 0.0,
                status_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_orders_broker_id
                ON orders (broker_order_id);

            CREATE INDEX IF NOT EXISTS idx_orders_status
                ON orders (mode, status);

            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL DEFAULT 'PAPER',
                strategy_id TEXT NOT NULL DEFAULT 'MANUAL',
                exchange TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                instrument_token INTEGER NOT NULL,
                product TEXT NOT NULL DEFAULT 'MIS',
                net_qty INTEGER NOT NULL DEFAULT 0,
                avg_price REAL NOT NULL DEFAULT 0.0,
                realized_pnl REAL NOT NULL DEFAULT 0.0,
                unrealized_pnl REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL,
                UNIQUE(mode, strategy_id, exchange, tradingsymbol, product)
            );

            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'INFO',
                message TEXT NOT NULL,
                metadata_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS strategies (
                strategy_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                status TEXT NOT NULL DEFAULT 'STOPPED',
                params_json TEXT NOT NULL DEFAULT '{}',
                last_error TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_audit_events_created_at    ON audit_events (created_at DESC);


            CREATE TABLE IF NOT EXISTS declarative_strategies (
                strategy_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                definition_json TEXT NOT NULL,
                source_xml TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS declarative_strategy_legs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                leg_id TEXT NOT NULL,
                exchange TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                instrument_token INTEGER NOT NULL,
                action TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                product TEXT NOT NULL,
                entry_order_id TEXT,
                entry_price REAL NOT NULL DEFAULT 0.0,
                exit_order_id TEXT,
                exit_price REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
                opened_at TEXT NOT NULL,
                closed_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_decl_legs_active
                ON declarative_strategy_legs (strategy_id, mode, status);

            CREATE TABLE IF NOT EXISTS hedger_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL DEFAULT 0,
                max_net_delta_lots REAL NOT NULL DEFAULT 2.0,
                target_net_delta_lots REAL NOT NULL DEFAULT 0.5,
                hedge_wing_offset_strikes INTEGER NOT NULL DEFAULT 4,
                protect_naked_shorts INTEGER NOT NULL DEFAULT 1,
                max_short_wing_distance INTEGER NOT NULL DEFAULT 6,
                cooldown_seconds INTEGER NOT NULL DEFAULT 30,
                auto_unwind_excess INTEGER NOT NULL DEFAULT 1,
                product TEXT NOT NULL DEFAULT 'MIS',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS hedge_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL,
                underlying TEXT NOT NULL,
                trigger_reason TEXT NOT NULL,
                action_type TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                transaction_type TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                delta_before REAL NOT NULL,
                delta_after_est REAL NOT NULL,
                client_order_id TEXT,
                status TEXT NOT NULL DEFAULT 'EXECUTED',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS recovery_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_type TEXT NOT NULL,
                unclean_shutdown INTEGER NOT NULL DEFAULT 0,
                trading_mode TEXT NOT NULL,
                status TEXT NOT NULL,
                stale_orders_cleaned INTEGER NOT NULL DEFAULT 0,
                drift_count INTEGER NOT NULL DEFAULT 0,
                strategies_halted INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL,
                details_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS backtest_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT UNIQUE NOT NULL,
                strategy_id TEXT NOT NULL,
                exchange TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                days INTEGER NOT NULL,
                data_source TEXT NOT NULL,
                initial_capital REAL NOT NULL,
                final_equity REAL NOT NULL,
                net_pnl REAL NOT NULL,
                return_pct REAL NOT NULL,
                total_orders INTEGER NOT NULL,
                win_rate_pct REAL NOT NULL,
                profit_factor REAL NOT NULL,
                max_drawdown_pct REAL NOT NULL,
                sharpe_ratio REAL NOT NULL,
                params_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                equity_curve_json TEXT NOT NULL,
                trades_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ops_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_name TEXT NOT NULL,
                trigger_type TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                details_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alert_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'INFO',
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                channels TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SENT',
                error_detail TEXT,
                created_at TEXT NOT NULL
            );
            """
        )


def log_audit_event(
    event_type: str, message: str, severity: str = "INFO", metadata_json: str | None = None
):

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO audit_events (event_type, severity, message, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_type, severity, message, metadata_json, utc_now()),
        )
