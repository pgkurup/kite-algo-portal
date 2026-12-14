import os
from pathlib import Path

DATA_DIR = Path("/app/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)

SESSION_FILE = DATA_DIR / "session.json"
CREDS_FILE = DATA_DIR / "credentials.json"
DB_PATH = DATA_DIR / "trading.db"

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")

# Safety default: start in PAPER mode until explicitly toggled
DEFAULT_TRADING_MODE = os.getenv("TRADING_MODE", "PAPER").upper()

# Exchanges synced into local instrument master
SYNC_EXCHANGES = ["NSE", "NFO"]
# Phase 5B: Optional Real-Time Alerting Defaults (also configurable via SQLite UI)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
