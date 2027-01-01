"""Конфигурация бота: все настройки читаются из переменных окружения (.env)."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


class Settings:
    # --- MAX Bot API ---
    MAX_BOT_TOKEN: str = os.getenv("MAX_BOT_TOKEN", "")
    MAX_API_BASE: str = os.getenv("MAX_API_BASE", "https://platform-api2.max.ru")
    WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "")
    PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    WEBHOOK_PATH: str = "/webhook"

    # --- Режим получения событий: webhook (production) | polling (dev) ---
    MODE: str = os.getenv("MODE", "webhook" if os.getenv("PUBLIC_BASE_URL") else "polling")

    # --- Google / YouTube ---
    YOUTUBE_API_KEY: str = os.getenv("YOUTUBE_API_KEY", "")
    GOOGLE_OAUTH_CLIENT_ID: str = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
    GOOGLE_OAUTH_CLIENT_SECRET: str = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "")
    TOKEN_ENCRYPTION_KEY: str = os.getenv("TOKEN_ENCRYPTION_KEY", "")
    # Обязательно зарегистрировать в Google Cloud Console (Credentials -> Authorized redirect URIs)
    OAUTH_REDIRECT_URI: str = os.getenv("OAUTH_REDIRECT_URI", "")
    OAUTH_SCOPE: str = "https://www.googleapis.com/auth/youtube.readonly"

    # --- Поведение ---
    # Через запятую MAX user_id, которым разрешён бот. Пусто = доступ всем.
    ALLOWED_USER_IDS: str = os.getenv("ALLOWED_USER_IDS", "")
    SEARCH_RESULTS: int = _int("SEARCH_RESULTS", 5)          # 5..10
    DOWNLOAD_HEIGHT: int = _int("DOWNLOAD_HEIGHT", 720)       # 360 | 480 | 720
    MAX_VIDEO_MB: float = _float("MAX_VIDEO_MB", 240.0)       # лимит MAX — 250 МБ, берём с запасом
    CACHE_TTL_MINUTES: int = _int("CACHE_TTL_MINUTES", 45)    # как в Youmax
    DB_PATH: str = os.getenv("DB_PATH", "data/bot.db")
    CACHE_DIR: str = os.getenv("CACHE_DIR", "cache")
    WORKERS: int = _int("WORKERS", 2)
    UPLOAD_READY_RETRIES: int = _int("UPLOAD_READY_RETRIES", 4)
    NOTIFICATION_INTERVAL_MINUTES: int = _int("NOTIFICATION_INTERVAL_MINUTES", 30)
    NOTIFICATION_MAX_CHANNELS_PER_USER: int = _int("NOTIFICATION_MAX_CHANNELS_PER_USER", 25)
    RATE_LIMIT_REQUESTS_PER_MINUTE: int = _int("RATE_LIMIT_REQUESTS_PER_MINUTE", 30)
    RATE_LIMIT_SEARCHES_PER_MINUTE: int = _int("RATE_LIMIT_SEARCHES_PER_MINUTE", 10)
    RATE_LIMIT_VIDEO_JOBS_PER_10_MINUTES: int = _int(
        "RATE_LIMIT_VIDEO_JOBS_PER_10_MINUTES", 3
    )

    @property
    def allowed_users(self) -> set[int]:
        if not self.ALLOWED_USER_IDS:
            return set()
        return {int(x) for x in self.ALLOWED_USER_IDS.replace(" ", "").split(",") if x.strip()}

    @property
    def webhook_url(self) -> str:
        if settings.PUBLIC_BASE_URL:
            return f"{self.PUBLIC_BASE_URL}{self.WEBHOOK_PATH}"
        return ""


settings = Settings()

BASE_DIR = Path(__file__).resolve().parent


def _load_token_from_file(path: str):
    """Альтернативный источник токена: JSON-файл с ключом access_token.

    Полезно, когда токен уже лежит в существующем конфиге и его не хочется
    копировать в .env. На хостинге достаточно MAX_BOT_TOKEN.
    """
    if settings.MAX_BOT_TOKEN:
        return
    try:
        import json

        with open(path, encoding="utf-8") as fh:
            settings.MAX_BOT_TOKEN = json.load(fh).get("access_token", "")
    except OSError:
        pass


# по умолчанию смотрим в соседний каталог configs/ (как в рабочем окружении)
_load_token_from_file(str(BASE_DIR.parent / "configs" / os.getenv("MAX_TOKEN_FILE", "max-new-channel.json")))
