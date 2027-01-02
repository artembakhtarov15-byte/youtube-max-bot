"""Application settings sourced exclusively from environment variables."""

import os
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(env.get(name, str(default)))
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


class Settings:
    def __init__(self, environ: Mapping[str, str] | None = None):
        env = os.environ if environ is None else environ
        self.MAX_BOT_TOKEN = env.get("MAX_BOT_TOKEN", "")
        self.MAX_API_BASE = env.get("MAX_API_BASE", "https://platform-api2.max.ru").rstrip("/")
        if urlsplit(self.MAX_API_BASE).scheme != "https" or not urlsplit(self.MAX_API_BASE).hostname:
            raise ValueError("MAX_API_BASE must be an HTTPS URL")
        self.WEBHOOK_SECRET = env.get("WEBHOOK_SECRET", "")
        if self.WEBHOOK_SECRET and not re.fullmatch(r"[A-Za-z0-9_-]{5,256}", self.WEBHOOK_SECRET):
            raise ValueError("WEBHOOK_SECRET must be 5–256 letters, digits, underscores, or hyphens")
        self.TELEGRAM_BOT_TOKEN = env.get("TELEGRAM_BOT_TOKEN", "")
        self.TELEGRAM_WEBHOOK_SECRET = env.get("TELEGRAM_WEBHOOK_SECRET", "")
        if self.TELEGRAM_WEBHOOK_SECRET and not re.fullmatch(
            r"[A-Za-z0-9_-]{1,256}", self.TELEGRAM_WEBHOOK_SECRET
        ):
            raise ValueError(
                "TELEGRAM_WEBHOOK_SECRET must contain 1–256 letters, digits, underscores, or hyphens"
            )
        self.PUBLIC_BASE_URL = env.get("PUBLIC_BASE_URL", "").rstrip("/")
        if self.PUBLIC_BASE_URL:
            public_url = urlsplit(self.PUBLIC_BASE_URL)
            if public_url.scheme != "https" or not public_url.hostname:
                raise ValueError("PUBLIC_BASE_URL must be an HTTPS URL")
        self.WEBHOOK_PATH = "/webhook"
        self.TELEGRAM_WEBHOOK_PATH = "/telegram/webhook"
        if self.TELEGRAM_BOT_TOKEN and not (
            self.TELEGRAM_WEBHOOK_SECRET and self.PUBLIC_BASE_URL
        ):
            raise ValueError(
                "TELEGRAM_BOT_TOKEN requires TELEGRAM_WEBHOOK_SECRET and PUBLIC_BASE_URL for webhook mode"
            )
        self.MODE = env.get("MODE", "webhook" if self.PUBLIC_BASE_URL else "polling").lower()
        if self.MODE not in {"webhook", "polling"}:
            raise ValueError("MODE must be 'webhook' or 'polling'")

        self.YOUTUBE_API_KEY = env.get("YOUTUBE_API_KEY", "")
        self.GOOGLE_OAUTH_CLIENT_ID = env.get("GOOGLE_OAUTH_CLIENT_ID", "")
        self.GOOGLE_OAUTH_CLIENT_SECRET = env.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
        self.OAUTH_REDIRECT_URI = env.get("OAUTH_REDIRECT_URI", "")
        if self.OAUTH_REDIRECT_URI:
            redirect_url = urlsplit(self.OAUTH_REDIRECT_URI)
            local_http = redirect_url.hostname in {"localhost", "127.0.0.1"} and redirect_url.scheme == "http"
            if not redirect_url.hostname or (redirect_url.scheme != "https" and not local_http):
                raise ValueError("OAUTH_REDIRECT_URI must use HTTPS (HTTP is allowed for localhost only)")
        self.OAUTH_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
        self.GEMINI_API_KEY = env.get("GEMINI_API_KEY", "")
        self.GEMINI_MODEL = env.get("GEMINI_MODEL", "gemini-flash-latest").strip() or "gemini-flash-latest"
        self.GEMINI_TIMEOUT_SECONDS = _int(env, "GEMINI_TIMEOUT_SECONDS", 20, 1, 120)
        self.GEMINI_RETRIES = _int(env, "GEMINI_RETRIES", 2, 0, 4)

        self.ALLOWED_USER_IDS = env.get("ALLOWED_USER_IDS", "")
        self.ALLOW_ALL_USERS = env.get("ALLOW_ALL_USERS", "false").strip().lower() in {
            "1", "true", "yes", "on"
        }
        self.SEARCH_RESULTS = _int(env, "SEARCH_RESULTS", 5, 1, 10)
        self.DB_PATH = env.get("DB_PATH") or "data/bot.db"
        self.TOKEN_ENCRYPTION_KEY = env.get("TOKEN_ENCRYPTION_KEY", "")
        self.CONTEXT_HISTORY_LIMIT = _int(env, "CONTEXT_HISTORY_LIMIT", 12, 2, 40)
        self.MESSAGE_MAX_LENGTH = _int(env, "MESSAGE_MAX_LENGTH", 4000, 100, 4000)
        self.WEBHOOK_MAX_BYTES = _int(env, "WEBHOOK_MAX_BYTES", 65536, 1024, 1048576)
        self.RATE_LIMIT_PER_MINUTE = _int(env, "RATE_LIMIT_PER_MINUTE", 20, 1, 300)
        self.WORKERS = _int(env, "WORKERS", 4, 1, 32)
        self.MAX_PENDING_TASKS = _int(env, "MAX_PENDING_TASKS", 32, 1, 512)
        self.MAX_VIDEO_MB = _int(env, "MAX_VIDEO_MB", 240, 10, 250)
        self.CACHE_TTL_MINUTES = _int(env, "CACHE_TTL_MINUTES", 45, 5, 1440)
        self.CACHE_DIR = env.get("CACHE_DIR", "data/cache")
        self.UPLOAD_READY_RETRIES = _int(env, "UPLOAD_READY_RETRIES", 4, 1, 20)

        if self.ALLOWED_USER_IDS.strip():
            try:
                self._allowed_users = {
                    int(value.strip())
                    for value in self.ALLOWED_USER_IDS.split(",")
                    if value.strip()
                }
                if any(user_id <= 0 for user_id in self._allowed_users):
                    raise ValueError
            except ValueError:
                raise ValueError("ALLOWED_USER_IDS must contain positive comma-separated integer IDs") from None
        else:
            self._allowed_users = set()

    @property
    def allowed_users(self) -> set[int]:
        return set(self._allowed_users)

    @property
    def webhook_url(self) -> str:
        return f"{self.PUBLIC_BASE_URL}{self.WEBHOOK_PATH}" if self.PUBLIC_BASE_URL else ""

    @property
    def telegram_webhook_url(self) -> str:
        return (
            f"{self.PUBLIC_BASE_URL}{self.TELEGRAM_WEBHOOK_PATH}"
            if self.PUBLIC_BASE_URL
            else ""
        )


settings = Settings()
