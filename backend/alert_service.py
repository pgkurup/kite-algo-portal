import json
import threading
import urllib.request
import urllib.error
from config import DISCORD_WEBHOOK_URL, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from database import db_session, utc_now

DEFAULT_ALERT_CONFIG = {
    "enabled": True,
    "telegram_enabled": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
    "telegram_bot_token": TELEGRAM_BOT_TOKEN,
    "telegram_chat_id": TELEGRAM_CHAT_ID,
    "discord_enabled": bool(DISCORD_WEBHOOK_URL),
    "discord_webhook_url": DISCORD_WEBHOOK_URL,
    "notify_kill_switch": True,
    "notify_recovery_drift": True,
    "notify_auto_hedger": True,
    "notify_eod_squareoff": True,
    "notify_premarket_failures": True,
}

_DISCORD_COLORS = {
    "CRITICAL": 0xEF4444,  # Red
    "ERROR": 0xEF4444,     # Red
    "WARN": 0xF59E0B,      # Amber
    "WARNING": 0xF59E0B,   # Amber
    "INFO": 0x10B981,      # Green
}

_SEVERITY_EMOJI = {
    "CRITICAL": "🚨",
    "ERROR": "❌",
    "WARN": "⚠️",
    "WARNING": "⚠️",
    "INFO": "✅",
}


class AlertService:
    def get_config(self, mask_secrets: bool = False) -> dict:
        with db_session() as conn:
            row = conn.execute(
                "SELECT value FROM system_state WHERE key = 'alert_config'"
            ).fetchone()

        cfg = dict(DEFAULT_ALERT_CONFIG)
        if row:
            try:
                cfg.update(json.loads(row["value"]))
            except Exception:
                pass

        if mask_secrets:
            tok = cfg.get("telegram_bot_token") or ""
            hook = cfg.get("discord_webhook_url") or ""
            cfg["telegram_bot_token_masked"] = (
                f"{tok[:6]}...{tok[-4:]}" if len(tok) > 12 else ("***" if tok else "")
            )
            cfg["discord_webhook_url_masked"] = (
                f"{hook[:32]}...{hook[-6:]}" if len(hook) > 40 else ("***" if hook else "")
            )
        return cfg

    def update_config(self, patch: dict) -> dict:
        current = self.get_config(mask_secrets=False)
        for key, val in patch.items():
            if val is not None and key in DEFAULT_ALERT_CONFIG:
                if isinstance(val, str):
                    current[key] = val.strip()
                else:
                    current[key] = val

        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO system_state (key, value, updated_at)
                VALUES ('alert_config', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(current), utc_now()),
            )
        return self.get_config(mask_secrets=True)

    def _record_log(
        self,
        *,
        event_type: str,
        severity: str,
        title: str,
        message: str,
        channels: list[str],
        status: str,
        error_detail: str | None = None,
    ) -> dict:
        created_at = utc_now()
        channels_str = ",".join(channels) if channels else "NONE"
        with db_session() as conn:
            cur = conn.execute(
                """
                INSERT INTO alert_logs (
                    event_type, severity, title, message, channels, status, error_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    severity,
                    title,
                    message,
                    channels_str,
                    status,
                    error_detail,
                    created_at,
                ),
            )
            row_id = cur.lastrowid

        return {
            "id": row_id,
            "event_type": event_type,
            "severity": severity,
            "title": title,
            "message": message,
            "channels": channels,
            "status": status,
            "error_detail": error_detail,
            "created_at": created_at,
        }

    def list_logs(self, limit: int = 30) -> list[dict]:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT * FROM alert_logs ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["channels"] = [c for c in (item.get("channels") or "").split(",") if c and c != "NONE"]
            out.append(item)
        return out

    def _post_json(self, url: str, payload: dict, timeout: float = 8.0):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "AlgoTradingPlatform/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")

    @staticmethod
    def _escape_md(text: str) -> str:
        for ch in ("_", "*", "`", "["):
            text = text.replace(ch, f"\\{ch}")
        return text

    def _send_telegram(self, token: str, chat_id: str, title: str, message: str, severity: str):
        emoji = _SEVERITY_EMOJI.get(severity.upper(), "ℹ️")
        safe_title = self._escape_md(str(title))
        safe_msg = self._escape_md(str(message))
        text = f"{emoji} *{safe_title}*\n{safe_msg}"
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            self._post_json(
                url,
                {
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "Markdown",
                    "disable_web_page_preview": True,
                },
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                self._post_json(
                    url,
                    {
                        "chat_id": chat_id,
                        "text": f"{emoji} {title}\n{message}",
                        "disable_web_page_preview": True,
                    },
                )
            else:
                raise


    def _send_discord(self, webhook_url: str, title: str, message: str, severity: str, event_type: str):
        sev = severity.upper()
        emoji = _SEVERITY_EMOJI.get(sev, "ℹ️")
        color = _DISCORD_COLORS.get(sev, 0x3B82F6)
        payload = {
            "username": "Algo OMS Watchdog",
            "embeds": [
                {
                    "title": f"{emoji} {title}",
                    "description": message,
                    "color": color,
                    "footer": {"text": f"Event: {event_type} • Severity: {sev}"},
                    "timestamp": utc_now(),
                }
            ],
        }
        self._post_json(webhook_url, payload)

    def dispatch_sync(
        self,
        *,
        event_type: str,
        title: str,
        message: str,
        severity: str = "INFO",
        force: bool = False,
    ) -> dict:
        cfg = self.get_config(mask_secrets=False)
        if not cfg.get("enabled") and not force:
            return {"status": "SKIPPED", "reason": "Alerts globally disabled"}

        # Event-category toggle checks (bypassed when force=True, e.g., test alert)
        if not force:
            category_map = {
                "KILL_SWITCH": "notify_kill_switch",
                "RECOVERY_DRIFT": "notify_recovery_drift",
                "AUTO_HEDGER": "notify_auto_hedger",
                "EOD_SQUAREOFF": "notify_eod_squareoff",
                "PREMARKET_ALERT": "notify_premarket_failures",
            }
            toggle_key = category_map.get(event_type)
            if toggle_key and not cfg.get(toggle_key, True):
                return {"status": "SKIPPED", "reason": f"{toggle_key} disabled"}

        channels_attempted = []
        errors = []

        if cfg.get("telegram_enabled") and cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id"):
            channels_attempted.append("TELEGRAM")
            try:
                self._send_telegram(
                    cfg["telegram_bot_token"],
                    cfg["telegram_chat_id"],
                    title,
                    message,
                    severity,
                )
            except Exception as exc:
                errors.append(f"Telegram: {exc}")

        if cfg.get("discord_enabled") and cfg.get("discord_webhook_url"):
            channels_attempted.append("DISCORD")
            try:
                self._send_discord(
                    cfg["discord_webhook_url"],
                    title,
                    message,
                    severity,
                    event_type,
                )
            except Exception as exc:
                errors.append(f"Discord: {exc}")

        if not channels_attempted:
            return self._record_log(
                event_type=event_type,
                severity=severity,
                title=title,
                message=message,
                channels=[],
                status="UNCONFIGURED",
                error_detail="No active Telegram or Discord channel configured",
            )

        if not errors:
            status = "SENT"
        elif len(errors) < len(channels_attempted):
            status = "PARTIAL"
        else:
            status = "FAILED"

        return self._record_log(
            event_type=event_type,
            severity=severity,
            title=title,
            message=message,
            channels=channels_attempted,
            status=status,
            error_detail="; ".join(errors) if errors else None,
        )

    def notify_async(
        self,
        *,
        event_type: str,
        title: str,
        message: str,
        severity: str = "INFO",
    ):
        """Fires alert in a background daemon thread so trading paths never block."""
        t = threading.Thread(
            target=self.dispatch_sync,
            kwargs={
                "event_type": event_type,
                "title": title,
                "message": message,
                "severity": severity,
                "force": False,
            },
            daemon=True,
        )
        t.start()


alert_service = AlertService()
