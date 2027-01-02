"""MAX bot application: verified webhook events, YouTube API, and optional Gemini."""

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ai_router import Route, route_message
from config import settings
from device_oauth import (
    DeviceOAuthError,
    channel_title,
    exchange_device_token,
    start_device_flow,
)
from gemini_service import GeminiService, redact_secrets
from max_api import MaxApi, MaxApiError
from oauth import OAuthError, exchange_code
from storage import Storage, StorageError
from telegram_api import (
    TELEGRAM_CHAT_PREFIX,
    PlatformApi,
    TelegramApi,
    TelegramApiError,
    normalize_telegram_update,
)
from youtube_service import VIDEO_ID_RE, YouTubeError, YouTubeService, human_count


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            },
            ensure_ascii=False,
        )


_handler = logging.StreamHandler()
_handler.setFormatter(JsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("bot")

storage = Storage(
    settings.DB_PATH,
    token_encryption_key=settings.TOKEN_ENCRYPTION_KEY,
    context_history_limit=settings.CONTEXT_HISTORY_LIMIT,
)
max_api = MaxApi(settings.MAX_BOT_TOKEN, settings.MAX_API_BASE)
telegram_api = TelegramApi(settings.TELEGRAM_BOT_TOKEN)
api = PlatformApi(max_api, telegram_api)
yt = YouTubeService(settings.YOUTUBE_API_KEY)
CACHE_DIR = Path(settings.CACHE_DIR)
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_TTL = settings.CACHE_TTL_MINUTES * 60
try:
    gemini: GeminiService | None = (
        GeminiService(
            settings.GEMINI_API_KEY,
            model=settings.GEMINI_MODEL,
            timeout_seconds=settings.GEMINI_TIMEOUT_SECONDS,
            retries=settings.GEMINI_RETRIES,
        )
        if settings.GEMINI_API_KEY
        else None
    )
except (ImportError, ValueError) as exc:
    log.warning("Gemini initialization failed (%s); continuing without AI", type(exc).__name__)
    gemini = None

executor = ThreadPoolExecutor(max_workers=settings.WORKERS, thread_name_prefix="bot-worker")
pending: dict[str, dict[str, Any]] = {}
pending_lock = threading.Lock()
task_slots = threading.BoundedSemaphore(settings.MAX_PENDING_TASKS)
polling_stop = threading.Event()
polling_thread: threading.Thread | None = None


class RequestLimiter:
    def __init__(self, limit: int, window_seconds: int = 60):
        self.limit = limit
        self.window = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._events) > 5000:
                self._events = defaultdict(
                    deque,
                    {
                        item: times
                        for item, times in self._events.items()
                        if times and now - times[-1] < self.window
                    },
                )
            events = self._events[key]
            while events and now - events[0] >= self.window:
                events.popleft()
            if len(events) >= self.limit:
                return False
            events.append(now)
            return True


class UpdateDeduplicator:
    def __init__(self, ttl_seconds: int = 600):
        self.ttl = ttl_seconds
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def accept(self, key: str, ttl_seconds: int | None = None) -> bool:
        now = time.monotonic()
        ttl = ttl_seconds or self.ttl
        with self._lock:
            if len(self._seen) > 10000:
                self._seen = {
                    item: stamp for item, stamp in self._seen.items()
                    if now - stamp < ttl
                }
            previous = self._seen.get(key)
            if previous is not None and now - previous < ttl:
                return False
            self._seen[key] = now
            return True

    def forget(self, key: str) -> None:
        with self._lock:
            self._seen.pop(key, None)


user_limiter = RequestLimiter(settings.RATE_LIMIT_PER_MINUTE)
webhook_limiter = RequestLimiter(300)
telegram_webhook_limiter = RequestLimiter(300)
deduplicator = UpdateDeduplicator()
rate_warning_lock = threading.Lock()
rate_warning_last: dict[str, float] = {}

WELCOME = (
    "🎬 **YouTube-помощник**\n\n"
    "Ищи видео и каналы, получай проверенные данные YouTube и задавай вопросы AI-помощнику. "
    "Для сведений о содержании ролика доступны только его название и описание из YouTube API."
)

INDEX_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>YouTube-помощник для MAX и Telegram</title></head>
<body><h1>YouTube-помощник для MAX и Telegram</h1>
<p>Поиск видео и каналов YouTube, сведения о роликах и опциональный AI-помощник Gemini.</p>
<p>Видео доступны по оригинальной ссылке YouTube; бот не скачивает ролики.</p>
<p><a href="/privacy">Политика конфиденциальности</a></p></body></html>"""

PRIVACY_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Политика конфиденциальности</title></head><body>
<h1>Политика конфиденциальности</h1>
<p>Бот хранит ID пользователей MAX и Telegram, историю запросов и, по настройке, последние сообщения диалога.
Подключение YouTube необязательно. Refresh-токен сохраняется для показа подписок и плейлистов;
при заданном TOKEN_ENCRYPTION_KEY он шифруется в SQLite.</p>
<p>При отключённом контексте сообщения не сохраняются и не передаются Gemini как история.
Сообщение, отправленное AI-помощнику, передаётся Google Gemini после удаления распознаваемых
секретов. Gemini не получает OAuth-токены или ключи API. AI можно не настраивать: поиск YouTube
продолжит работать.</p>
<p>Бот не скачивает видео и отправляет только ссылки на YouTube. Используйте /disconnect для
удаления сохранённого OAuth-токена и настройки бота для очистки истории.</p>
</body></html>"""

app = FastAPI(title="YouTube MAX Bot", lifespan=None)


def is_allowed(user_id: Any) -> bool:
    if isinstance(user_id, str) and user_id.startswith(TELEGRAM_CHAT_PREFIX):
        user_id = user_id[len(TELEGRAM_CHAT_PREFIX):]
    try:
        normalized = int(user_id)
    except (TypeError, ValueError):
        normalized = None
    allowed = settings.allowed_users
    if settings.ALLOW_ALL_USERS:
        return normalized is not None
    return normalized is not None and normalized in allowed


def _submit_background(function: Callable[..., Any], *args: Any) -> bool:
    if not task_slots.acquire(blocking=False):
        return False
    try:
        future: Future[Any] = executor.submit(function, *args)
    except RuntimeError:
        task_slots.release()
        return False
    future.add_done_callback(_background_task_done)
    return True


def _background_task_done(future: Future[Any]) -> None:
    task_slots.release()
    if not future.cancelled():
        error = future.exception()
        if error:
            log.error("Background task failed (%s)", type(error).__name__)


def _user_id(value: Any) -> str:
    is_telegram = isinstance(value, str) and value.startswith(TELEGRAM_CHAT_PREFIX)
    if is_telegram:
        value = value[len(TELEGRAM_CHAT_PREFIX):]
    try:
        normalized = str(int(value))
        return f"{TELEGRAM_CHAT_PREFIX}{normalized}" if is_telegram else normalized
    except (TypeError, ValueError):
        return ""


def _event_key(update: dict[str, Any]) -> tuple[str, int]:
    event_id = update.get("update_id") or update.get("event_id")
    if event_id:
        return str(event_id), 600
    message = update.get("message") or {}
    callback = update.get("callback") or {}
    callback_message = callback.get("message") or {}
    callback_id = callback.get("callback_id") or callback.get("id")
    if callback_id:
        return str(callback_id), 600
    message_id = (
        message.get("mid")
        or message.get("message_id")
        or callback.get("message_id")
        or callback_message.get("mid")
        or callback_message.get("message_id")
    )
    if not message_id:
        return "", 600
    payload = callback.get("payload", "")
    sender = message.get("sender") or callback_message.get("sender") or callback.get("user") or {}
    timestamp = update.get("timestamp") or callback.get("timestamp")
    identifier = "|".join(
        str(value or "")
        for value in (
            update.get("update_type"),
            message_id,
            sender.get("user_id") or sender.get("id"),
            payload,
            timestamp,
        )
    )
    ttl = 600 if timestamp else (3 if update.get("update_type") == "message_callback" else 600)
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest(), ttl


def _send_home(chat_id: str) -> None:
    rows = [
        [{"type": "callback", "text": "🎬 Поиск видео", "payload": "menu:search"},
         {"type": "callback", "text": "📺 Поиск каналов", "payload": "menu:channels"}],
        [{"type": "callback", "text": "🤖 AI-помощник", "payload": "menu:assistant"},
         {"type": "callback", "text": "🔥 Рекомендации", "payload": "menu:recommendations"}],
        [{"type": "callback", "text": "📚 Мои подписки", "payload": "menu:subscriptions"},
         {"type": "callback", "text": "🎵 Мои плейлисты", "payload": "menu:playlists"}],
        [{"type": "callback", "text": "🕘 История поиска", "payload": "menu:history"},
         {"type": "callback", "text": "⚙️ Настройки", "payload": "menu:settings"}],
        [{"type": "callback", "text": "❓ Помощь", "payload": "menu:help"}],
    ]
    api.send_keyboard(chat_id, WELCOME, rows)


def _prompt_for_input(chat_id: str, user_id: str, kind: str, prompt: str) -> None:
    storage.set_user_setting(user_id, "awaiting_input", kind)
    api.send_text(chat_id, prompt)


def _safe_label(value: str, limit: int = 180) -> str:
    plain = " ".join(str(value or "").replace("\x00", "").split())[:limit]
    return re.sub(r"([\\`*_{}\[\]()#+.!|>])", r"\\\1", plain)


def _html_label(value: str, limit: int = 180) -> str:
    plain = " ".join(str(value or "").replace("\x00", "").split())[:limit]
    return html.escape(plain, quote=True)


def _format_video_results(
    chat_id: str,
    query: str,
    results: list[dict[str, Any]],
    user_id: str,
    title: str = "Результаты",
) -> None:
    if not results:
        api.send_text(
            chat_id,
            f"По запросу «{_html_label(query, 100)}» ничего не найдено.",
            fmt="html",
        )
        return
    lines = [f"<b>{_html_label(title)}: {_html_label(query, 100)}</b>\n"]
    buttons: list[dict[str, str]] = []
    for index, result in enumerate(results[:settings.SEARCH_RESULTS], 1):
        video_id = str(result.get("id", ""))
        if VIDEO_ID_RE.fullmatch(video_id):
            storage.set_user_setting(user_id, "last_video_id", video_id)
            buttons.append({
                "type": "callback",
                "text": f"ℹ️ {index}. {_safe_label(result.get('title', ''), 24)}",
                "payload": f"video:{video_id}",
            })
        metadata = []
        if result.get("duration"):
            metadata.append(str(result["duration"]))
        if result.get("views") is not None:
            metadata.append(f"{human_count(int(result['views']))} просмотров")
        title_text = _html_label(result.get("title", "Видео"))
        channel = _html_label(result.get("channel", ""))
        url = f"https://www.youtube.com/watch?v={video_id}" if VIDEO_ID_RE.fullmatch(video_id) else ""
        lines.append(
            f"<b>{index}. {title_text}</b>\n{channel}"
            + (f" · {' · '.join(metadata)}" if metadata else "")
            + (f'\n<a href="{html.escape(url, quote=True)}">Открыть на YouTube</a>\n' if url else "\n")
        )
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    rows.append([{"type": "callback", "text": "🏠 Главное меню", "payload": "action:home"}])
    api.send_keyboard(chat_id, "\n".join(lines), rows, fmt="html")


def cmd_start(chat_id: str, args: str = "", user_id: str | None = None) -> None:
    _send_home(chat_id)


def cmd_help(chat_id: str, args: str = "", user_id: str | None = None) -> None:
    _send_home(chat_id)


def cmd_search(
    chat_id: str,
    query: str = "",
    user_id: str | None = None,
    order: str = "relevance",
) -> None:
    user_id = user_id or chat_id
    query = query.strip()
    if not query:
        _prompt_for_input(chat_id, user_id, "search_videos", "Напиши тему или название видео для поиска.")
        return
    try:
        clean_query = redact_secrets(query)[:200]
        results = yt.search(clean_query, settings.SEARCH_RESULTS, order=order)
        storage.add_search(user_id, clean_query, "video")
        _format_video_results(chat_id, clean_query, results, user_id)
    except YouTubeError as exc:
        api.send_text(chat_id, str(exc))


def cmd_channel_search(chat_id: str, query: str = "", user_id: str | None = None) -> None:
    user_id = user_id or chat_id
    query = query.strip()
    if not query:
        _prompt_for_input(chat_id, user_id, "search_channels", "Какую тему или канал найти?")
        return
    try:
        clean_query = redact_secrets(query)[:200]
        results = yt.search_channels(clean_query, settings.SEARCH_RESULTS)
        storage.add_search(user_id, clean_query, "channel")
    except YouTubeError as exc:
        api.send_text(chat_id, str(exc))
        return
    if not results:
        api.send_text(chat_id, "Подходящие каналы не найдены.")
        return
    text = ["📺 <b>Каналы YouTube</b>\n"]
    for index, item in enumerate(results, 1):
        text.append(
            f'{index}. {_html_label(item["title"])}\n'
            f'<a href="{html.escape(item["url"], quote=True)}">Открыть канал</a>'
        )
    api.send_text(chat_id, "\n\n".join(text), fmt="html")


def cmd_recommendations(chat_id: str, query: str = "", user_id: str | None = None) -> None:
    user_id = user_id or chat_id
    if not query.strip():
        _prompt_for_input(chat_id, user_id, "recommendations", "Какие темы тебя интересуют?")
        return
    try:
        clean_query = redact_secrets(query)[:200]
        results = yt.search(clean_query, settings.SEARCH_RESULTS, order="viewCount")
        storage.add_search(user_id, clean_query, "recommendation")
        _format_video_results(chat_id, clean_query, results, user_id, "Популярные видео")
    except YouTubeError as exc:
        api.send_text(chat_id, str(exc))


def cmd_connect(chat_id: str, args: str = "", user_id: str | None = None) -> None:
    """Device flow: бот выдаёт короткий код, пользователь вводит его на google.com/device.

    Секрет клиента Google не требуется: используется публичный клиент YouTube TV.
    """
    user_id = user_id or chat_id
    try:
        flow = start_device_flow()
    except DeviceOAuthError as exc:
        api.send_text(chat_id, f"Не удалось начать авторизацию: {exc}")
        return
    code = flow["user_code"]
    url = flow["verification_url"]
    api.send_link_keyboard(
        chat_id,
        f"Подключить YouTube\n\n"
        f"1. Открой страницу входа (кнопка ниже или {url}).\n"
        f"2. Введи код: {code}\n\n"
        "После подтверждения я напишу тебе здесь.",
        [{"type": "link", "text": "Открыть google.com/device", "url": f"{url}?user_code={code}"}],
    )
    api.send_text(chat_id, f"Код (если не вставился автоматически): {code}. Действует 30 минут.")
    executor.submit(_connect_job, chat_id, flow, user_id)


def _connect_job(chat_id: str, flow: dict[str, Any], user_id: str) -> None:
    try:
        token = exchange_device_token(flow["device_code"], flow["interval"], flow["expires_in"])
    except DeviceOAuthError as exc:
        api.send_text(chat_id, f"Авторизация не завершена: {exc}")
        return
    refresh_token = token.get("refresh_token") or (storage.get_user(user_id) or {}).get("refresh_token") or ""
    if not refresh_token:
        api.send_text(chat_id, "Google не вернул refresh-токен — попробуй /connect ещё раз.")
        return
    try:
        title = channel_title(token["access_token"])
    except Exception:  # noqa: BLE001
        title = "YouTube"
    storage.save_user(user_id, refresh_token, "", title)
    api.send_text(chat_id, f"✅ YouTube подключён: {title}. Доступны /subscriptions и /playlists.")


def cmd_disconnect(chat_id: str, args: str = "", user_id: str | None = None) -> None:
    storage.delete_user(user_id or chat_id)
    api.send_text(chat_id, "✅ Подключённый YouTube-аккаунт отключён; сохранённый токен удалён.")


def cmd_subscriptions(chat_id: str, args: str = "", user_id: str | None = None) -> None:
    user = storage.get_user(user_id or chat_id)
    if not user:
        cmd_connect(chat_id, user_id=user_id)
        return
    try:
        subscriptions = yt.list_subscriptions(user["refresh_token"])
    except (YouTubeError, StorageError) as exc:
        api.send_text(chat_id, str(exc))
        return
    if not subscriptions:
        api.send_text(chat_id, "Подписок не найдено.")
        return
    api.send_text(
        chat_id,
        "📚 <b>Твои подписки</b>\n\n" + "\n".join(
            f'• <a href="{html.escape(item["channel_url"], quote=True)}">{_html_label(item["title"])}</a>'
            for item in subscriptions[:50]
        ),
        fmt="html",
    )


def cmd_playlists(chat_id: str, args: str = "", user_id: str | None = None) -> None:
    user = storage.get_user(user_id or chat_id)
    if not user:
        cmd_connect(chat_id, user_id=user_id)
        return
    try:
        playlists = yt.list_playlists(user["refresh_token"])
    except (YouTubeError, StorageError) as exc:
        api.send_text(chat_id, str(exc))
        return
    if not playlists:
        api.send_text(chat_id, "Плейлистов не найдено.")
        return
    api.send_text(
        chat_id,
        "🎵 <b>Твои плейлисты</b>\n\n" + "\n".join(
            f'• <a href="{html.escape(item["url"], quote=True)}">{_html_label(item["title"])}</a>'
            for item in playlists[:50]
        ),
        fmt="html",
    )


def _show_search_history(chat_id: str, user_id: str) -> None:
    records = storage.get_search_history(user_id)
    if not records:
        api.send_text(chat_id, "История поиска пока пуста.")
        return
    lines = [
        f"• [{_html_label(row['search_type'], 30)}] {_html_label(row['query'], 180)}"
        for row in records
    ]
    api.send_text(chat_id, "🕘 <b>Последние запросы</b>\n\n" + "\n".join(lines), fmt="html")


def _clear_history(chat_id: str, user_id: str) -> None:
    storage.clear_conversation_history(user_id)
    storage.clear_search_history(user_id)
    storage.set_user_setting(user_id, "awaiting_input", "")
    api.send_text(chat_id, "История поиска и сообщения диалога очищены.")


def _show_settings(chat_id: str, user_id: str) -> None:
    default = "true"
    enabled = storage.get_user_setting(user_id, "context_enabled", default) == "true"
    rows = [
        [{"type": "callback", "text": f"Контекст: {'вкл' if enabled else 'выкл'}", "payload": "action:toggle_context"}],
        [{"type": "callback", "text": "🗑 Очистить историю", "payload": "action:clear_history"}],
        [{"type": "callback", "text": "🏠 Главное меню", "payload": "action:home"}],
    ]
    api.send_keyboard(chat_id, "⚙️ **Настройки**\n\nКонтекст сохраняет до 12 последних сообщений диалога.", rows)


def _toggle_context(chat_id: str, user_id: str) -> None:
    current = storage.get_user_setting(user_id, "context_enabled", "true") == "true"
    enabled = not current
    storage.set_user_setting(user_id, "context_enabled", str(enabled).lower())
    if not enabled:
        storage.clear_conversation_history(user_id)
    api.send_text(
        chat_id,
        "Контекст диалога включён." if enabled
        else "Контекст отключён; сохранённые сообщения удалены.",
    )
    _show_settings(chat_id, user_id)


def _video_details(chat_id: str, user_id: str, video_id: str) -> None:
    if not VIDEO_ID_RE.fullmatch(video_id or ""):
        api.send_text(chat_id, "Пришли ссылку на видео YouTube или сначала выполни поиск.")
        return
    try:
        details = yt.video_details(video_id)
    except YouTubeError as exc:
        api.send_text(chat_id, str(exc))
        return
    storage.set_user_setting(user_id, "last_video_id", video_id)
    fields = [
        f"Название: {details['title']}",
        f"Канал: {details['channel']}",
        f"Длительность: {details['duration'] or 'не указана'}",
        f"Просмотры: {human_count(details['views']) if details['views'] is not None else 'не указаны'}",
        f"Дата публикации: {details['published_at'] or 'не указана'}",
        f"Описание из YouTube: {details['description'] or 'не указано'}",
        f"Ссылка: {details['url']}",
    ]
    facts = "\n".join(fields)
    history = storage.get_conversation_history(user_id)
    if gemini:
        try:
            answer = asyncio.run(
                gemini.answer("Расскажи, что это за видео", history, verified_facts=facts)
            )
        except RuntimeError:
            answer = (
                f"**{_safe_label(details['title'])}** — канал "
                f"{_safe_label(details['channel'])}.\n\n"
                f"{_safe_label(details['description'], 1200)}\n\n{details['url']}"
            )
    else:
        answer = (
            f"**{_safe_label(details['title'])}**\n"
            f"Канал: {_safe_label(details['channel'])}\n"
            f"Длительность: {details['duration'] or 'не указана'}\n"
            f"Просмотры: {human_count(details['views']) if details['views'] is not None else 'не указаны'}\n"
            f"Описание: {_safe_label(details['description'], 1000)}\n{details['url']}\n\n"
            "Я могу объяснить только данные YouTube API, а не содержание самого ролика."
        )
    api.send_text(chat_id, answer)


def _render_route(chat_id: str, user_id: str, text: str, route: Route) -> str:
    if route.intent == "help":
        _send_home(chat_id)
        return "Показано главное меню."
    if route.intent == "settings":
        _show_settings(chat_id, user_id)
        return "Показаны настройки."
    if route.intent == "search_history":
        _show_search_history(chat_id, user_id)
        return "Показана история поиска."
    if route.intent == "clear_history":
        _clear_history(chat_id, user_id)
        return "История очищена."
    if route.intent == "toggle_context":
        _toggle_context(chat_id, user_id)
        return "Обновлена настройка контекста."
    if route.intent == "connect":
        cmd_connect(chat_id, user_id=user_id)
        return "Отправлена ссылка для подключения YouTube."
    if route.intent == "disconnect":
        cmd_disconnect(chat_id, user_id=user_id)
        return "Аккаунт YouTube отключён."
    if route.intent == "subscriptions":
        cmd_subscriptions(chat_id, user_id=user_id)
        return "Показаны подписки."
    if route.intent == "playlists":
        cmd_playlists(chat_id, user_id=user_id)
        return "Показаны плейлисты."
    if route.intent == "video_details":
        video_id = route.video_id or storage.get_user_setting(user_id, "last_video_id")
        if not video_id:
            api.send_text(chat_id, "Пришли ссылку на YouTube-видео или сначала найди его.")
            return "Запрошена ссылка на видео."
        _video_details(chat_id, user_id, video_id)
        return "Показаны данные видео."
    if route.intent == "search_channels":
        cmd_channel_search(chat_id, route.query or text, user_id)
        return "Выполнен поиск каналов."
    if route.intent == "recommend_channels":
        query = route.query or "интересные каналы"
        cmd_channel_search(chat_id, query, user_id)
        return "Подобраны каналы."
    if route.intent in {"search_videos", "recommendations"}:
        query = route.query or text
        if route.intent == "recommendations":
            try:
                clean_query = redact_secrets(query)[:200]
                results = yt.search(clean_query, settings.SEARCH_RESULTS, order="viewCount")
                storage.add_search(user_id, clean_query, "recommendation")
                _format_video_results(chat_id, clean_query, results, user_id, "Популярные видео")
            except YouTubeError as exc:
                api.send_text(chat_id, str(exc))
        else:
            cmd_search(chat_id, query, user_id, order=route.order)
        return "Подобраны видео."
    if route.answer:
        answer = route.answer
    elif gemini:
        history = storage.get_conversation_history(user_id)
        try:
            answer = asyncio.run(gemini.answer(text, history))
        except RuntimeError:
            answer = "AI-помощник временно недоступен. Поиск YouTube продолжает работать."
    else:
        answer = (
            "AI-помощник Gemini пока не настроен. Можно пользоваться поиском видео и каналов: "
            "например, «найди видео про Python»."
        )
    api.send_text(chat_id, answer)
    return answer


def _handle_text(chat_id: str, user_id: str, text: str) -> None:
    if len(text) > settings.MESSAGE_MAX_LENGTH:
        api.send_text(chat_id, f"Сообщение слишком длинное. Лимит — {settings.MESSAGE_MAX_LENGTH} символов.")
        return
    cleaned = redact_secrets(text).strip()
    awaiting = storage.get_user_setting(user_id, "awaiting_input")
    if awaiting:
        storage.set_user_setting(user_id, "awaiting_input", "")
        if awaiting == "search_videos":
            cmd_search(chat_id, cleaned, user_id)
            return
        if awaiting == "search_channels":
            cmd_channel_search(chat_id, cleaned, user_id)
            return
        if awaiting == "recommendations":
            cmd_recommendations(chat_id, cleaned, user_id)
            return

    history = storage.get_conversation_history(user_id)
    last_video_id = storage.get_user_setting(user_id, "last_video_id")
    route = asyncio.run(route_message(cleaned, gemini, history, last_video_id))
    response = _render_route(chat_id, user_id, cleaned, route)
    if route.intent != "clear_history":
        storage.add_conversation_message(user_id, "user", cleaned)
        storage.add_conversation_message(user_id, "assistant", redact_secrets(response))


def _dispatch_command(chat_id: str, user_id: str, command: str, args: str) -> None:
    handler = COMMANDS.get(command.lower())
    if handler:
        handler(chat_id, args, user_id)
    else:
        api.send_text(chat_id, "Неизвестная команда. Напиши /help, чтобы открыть меню.")


COMMANDS: dict[str, Callable[..., None]] = {
    "start": cmd_start,
    "help": cmd_help,
    "menu": cmd_help,
    "connect": cmd_connect,
    "c": cmd_connect,
    "disconnect": cmd_disconnect,
    "off": cmd_disconnect,
    "search": cmd_search,
    "s": cmd_search,
    "channels": cmd_channel_search,
    "subscriptions": cmd_subscriptions,
    "subs": cmd_subscriptions,
    "playlists": cmd_playlists,
    "pl": cmd_playlists,
    "recommendations": cmd_recommendations,
    "history": lambda chat_id, args="", user_id=None: _show_search_history(chat_id, user_id or chat_id),
    "settings": lambda chat_id, args="", user_id=None: _show_settings(chat_id, user_id or chat_id),
    "clear-history": lambda chat_id, args="", user_id=None: _clear_history(chat_id, user_id or chat_id),
}


def cleanup_cache() -> None:
    now = time.time()
    for f in CACHE_DIR.iterdir():
        if f.is_file() and now - f.stat().st_mtime > CACHE_TTL:
            f.unlink(missing_ok=True)


def ydl_options(video_path: str) -> dict[str, Any]:
    h = settings.DOWNLOAD_HEIGHT
    opts = {
        "format": (
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"best[height<={h}][ext=mp4]/best[height<={h}]/best"
        ),
        "outtmpl": video_path,
        "merge_output_format": "mp4",
        "max_filesize": int(settings.MAX_VIDEO_MB * 1024 * 1024),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "socket_timeout": 30,
        "concurrent_fragment_downloads": 4,
        "restrictfilenames": True,
    }
    # Только для окружений с перехватом HTTPS (например, песочница ассистента):
    # отключаем проверку сертификата — на реальном хостинге это не нужно.
    if os.getenv("YTDLP_NO_CERT") == "1":
        opts["nocheckcertificate"] = True
    return opts


def send_video(chat_id: str, video_id: str):
    target = CACHE_DIR / f"{video_id}.%(ext)s"
    cached = list(CACHE_DIR.glob(f"{video_id}.*"))
    if not (cached and time.time() - cached[0].stat().st_mtime <= CACHE_TTL):
        api.send_text(chat_id, "⬇️ Скачиваю видео (это может занять минуту-две)…")
        try:
            info = yt_dlp.YoutubeDL(ydl_options(str(target))).extract_info(
                f"https://www.youtube.com/watch?v={video_id}", download=True
            )
            path = Path(info.get("requested_downloads", [{}])[0].get("filepath", ""))
        except Exception as e:
            log.exception("yt-dlp ошибка")
            api.send_text(
                chat_id,
                f"⚠️ Не удалось скачать видео ({type(e).__name__}). "
                "Некоторые ролики защищены ограничением возраста/DRM. "
                f"Вот ссылка: https://www.youtube.com/watch?v={video_id}",
            )
            return
    else:
        path = cached[0]

    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb > settings.MAX_VIDEO_MB:
        path.unlink(missing_ok=True)
        api.send_text(
            chat_id,
            f"⚠️ Видео весит {size_mb:.0f} МБ — лимит MAX 250 МБ. "
            f"Скачай по ссылке: https://www.youtube.com/watch?v={video_id}",
        )
        return

    try:
        token = api.upload_video(str(path))
        api.send_video_with_retry(
            chat_id, token, "▶️ Видео готово (кэш 45 минут, повторно отправится мгновенно).",
            retries=settings.UPLOAD_READY_RETRIES,
        )
    except MaxApiError as e:
        log.exception("Ошибка отправки видео")
        api.send_text(chat_id, f"⚠️ MAX не принял файл: {e.message}")
    cleanup_cache()


def handle_watch(chat_id: str, video_id: str):
    with pending_lock:
        if video_id in pending:
            api.send_text(chat_id, "Уже качаю этот ролик, чуть подожди ⏳")
            return
        pending[video_id] = {"chat_id": chat_id, "ts": time.time()}
    executor.submit(_watch_job, chat_id, video_id)


def _watch_job(chat_id: str, video_id: str):
    try:
        send_video(chat_id, video_id)
    finally:
        with pending_lock:
            pending.pop(video_id, None)


def _callback_user(callback: dict[str, Any], message: dict[str, Any]) -> Any:
    user = callback.get("user") or message.get("sender") or {}
    return user.get("user_id") or user.get("id")


def _handle_callback(update: dict[str, Any]) -> None:
    callback = update.get("callback") or {}
    message = callback.get("message") or {}
    recipient = message.get("recipient") or {}
    chat_id = str(recipient.get("chat_id") or callback.get("chat_id") or "")
    user_id = _user_id(_callback_user(callback, message))
    callback_id = str(callback.get("callback_id") or "")
    if callback_id:
        try:
            api.answer_callback_query(chat_id, callback_id)
        except TelegramApiError as exc:
            log.warning("Could not acknowledge Telegram callback (%s)", exc.code)
    if not chat_id or not is_allowed(user_id):
        return
    if not user_limiter.allow(user_id):
        return
    payload = str(callback.get("payload") or "")
    if payload.startswith("watch:"):
        video_id = payload.split(":", 1)[1]
        handle_watch(chat_id, video_id)
        return
    if payload.startswith("video:"):
        _video_details(chat_id, user_id, payload.split(":", 1)[1])
        return
    if payload.startswith("menu:"):
        action = payload.split(":", 1)[1]
        storage.set_user_setting(user_id, "awaiting_input", "")
        actions: dict[str, Callable[..., None]] = {
            "search": cmd_search,
            "channels": cmd_channel_search,
            "subscriptions": cmd_subscriptions,
            "playlists": cmd_playlists,
            "recommendations": cmd_recommendations,
            "history": lambda chat, args="", uid=None: _show_search_history(chat, uid or chat),
            "settings": lambda chat, args="", uid=None: _show_settings(chat, uid or chat),
            "help": cmd_help,
        }
        if action == "assistant":
            api.send_text(chat_id, "Я готов помочь. Задай вопрос или попроси найти видео/канал.")
        elif action in actions:
            actions[action](chat_id, user_id=user_id)
        else:
            api.send_text(chat_id, "Эта кнопка больше не действует. Открой /help.")
        return
    if payload.startswith("command:"):
        command = payload.split(":", 1)[1]
        storage.set_user_setting(user_id, "awaiting_input", "")
        if command in COMMANDS:
            COMMANDS[command](chat_id, user_id=user_id)
        else:
            api.send_text(chat_id, "Эта кнопка больше не действует. Открой /help.")
        return
    if payload == "action:home":
        storage.set_user_setting(user_id, "awaiting_input", "")
        _send_home(chat_id)
    elif payload == "action:toggle_context":
        _toggle_context(chat_id, user_id)
    elif payload == "action:clear_history":
        _clear_history(chat_id, user_id)
    else:
        api.send_text(chat_id, "Неизвестное действие. Открой /help, чтобы увидеть главное меню.")


def process_update(update: dict[str, Any]) -> None:
    update_type = update.get("update_type")
    event_key, event_ttl = _event_key(update)
    if event_key and not deduplicator.accept(event_key, event_ttl):
        log.info("Duplicate update ignored")
        return
    if update_type == "message_created":
        message = update.get("message") or {}
        recipient = message.get("recipient") or {}
        if recipient.get("chat_type") not in (None, "dialog", "private"):
            return
        chat_id = str(recipient.get("chat_id") or "")
        sender = message.get("sender") or {}
        user_id = _user_id(sender.get("user_id") or sender.get("id"))
        if not chat_id:
            return
        if not is_allowed(user_id):
            api.send_text(chat_id, "⛔ Доступ к этому боту не разрешён.")
            return
        if not user_limiter.allow(user_id):
            with rate_warning_lock:
                now = time.monotonic()
                last = rate_warning_last.get(user_id)
                if last is None or now - last > 30:
                    if user_id not in rate_warning_last and len(rate_warning_last) >= 5000:
                        oldest = min(rate_warning_last, key=rate_warning_last.__getitem__)
                        del rate_warning_last[oldest]
                    rate_warning_last[user_id] = now
                    api.send_text(chat_id, "Слишком много запросов. Подожди немного и попробуй снова.")
            return
        body = message.get("body") or {}
        command_data = body.get("command") or {}
        command = str(command_data.get("name") or "")
        args = str(command_data.get("args") or "")
        text = str(body.get("text") or "").strip()
        if not command and text.startswith("/"):
            pieces = text[1:].split(maxsplit=1)
            command = pieces[0].split("@", 1)[0]
            args = pieces[1] if len(pieces) > 1 else ""
        if command:
            storage.set_user_setting(user_id, "awaiting_input", "")
            _dispatch_command(chat_id, user_id, command.split("@", 1)[0].lower(), args)
        elif text:
            _handle_text(chat_id, user_id, text)
    elif update_type == "message_callback":
        _handle_callback(update)
    elif update_type == "bot_started":
        sender = update.get("user") or {}
        chat_id = str(update.get("chat_id") or sender.get("user_id") or sender.get("id") or "")
        user_id = _user_id(sender.get("user_id") or sender.get("id"))
        if chat_id and is_allowed(user_id):
            _send_home(chat_id)
        elif chat_id:
            api.send_text(chat_id, "⛔ Доступ к этому боту не разрешён.")
    else:
        log.info("Ignored unsupported MAX update type")


def _process_update_safely(update: dict[str, Any]) -> None:
    try:
        process_update(update)
    except (
        MaxApiError,
        YouTubeError,
        OAuthError,
        StorageError,
        sqlite3.Error,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
    ) as exc:
        event_key, _ = _event_key(update)
        if event_key:
            deduplicator.forget(event_key)
        log.error("Update processing failed (%s)", type(exc).__name__)
        message = update.get("message") or {}
        callback = update.get("callback") or {}
        recipient = message.get("recipient") or (callback.get("message") or {}).get("recipient") or {}
        chat_id = str(recipient.get("chat_id") or "")
        sender = message.get("sender") or callback.get("user") or {}
        if chat_id and is_allowed(sender.get("user_id") or sender.get("id")):
            try:
                api.send_text(chat_id, "Не удалось обработать запрос. Попробуй ещё раз позже.")
            except MaxApiError as send_error:
                log.warning("Could not send update error response (%s)", send_error.code)


def _valid_webhook_secret(request: Request) -> bool:
    if not settings.WEBHOOK_SECRET:
        return False
    received = request.headers.get("X-Max-Bot-Api-Secret", "")
    return hmac.compare_digest(received, settings.WEBHOOK_SECRET)


@app.post(settings.WEBHOOK_PATH)
async def webhook(request: Request):
    if not settings.WEBHOOK_SECRET:
        return JSONResponse({"error": "webhook secret is not configured"}, status_code=503)
    if not _valid_webhook_secret(request):
        return JSONResponse({"error": "unauthorized"}, status_code=403)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.WEBHOOK_MAX_BYTES:
                return JSONResponse({"error": "payload too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"error": "invalid content length"}, status_code=400)
    client_host = request.client.host if request.client else "unknown"
    if not webhook_limiter.allow(client_host):
        return JSONResponse({"error": "rate limited"}, status_code=429)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > settings.WEBHOOK_MAX_BYTES:
            return JSONResponse({"error": "payload too large"}, status_code=413)
    try:
        update = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(update, dict):
        return JSONResponse({"error": "invalid event"}, status_code=400)
    if not _submit_background(_process_update_safely, update):
        return JSONResponse({"error": "server busy"}, status_code=503)
    return {"ok": True}


@app.post(settings.TELEGRAM_WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_WEBHOOK_SECRET:
        return JSONResponse({"error": "Telegram webhook is not configured"}, status_code=503)
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(received, settings.TELEGRAM_WEBHOOK_SECRET):
        return JSONResponse({"error": "unauthorized"}, status_code=403)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.WEBHOOK_MAX_BYTES:
                return JSONResponse({"error": "payload too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"error": "invalid content length"}, status_code=400)
    client_host = request.client.host if request.client else "unknown"
    if not telegram_webhook_limiter.allow(client_host):
        return JSONResponse({"error": "rate limited"}, status_code=429)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > settings.WEBHOOK_MAX_BYTES:
            return JSONResponse({"error": "payload too large"}, status_code=413)
    try:
        raw_update = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(raw_update, dict):
        return JSONResponse({"error": "invalid event"}, status_code=400)
    update = normalize_telegram_update(raw_update)
    if update is None:
        return {"ok": True}
    if not _submit_background(_process_update_safely, update):
        return JSONResponse({"error": "server busy"}, status_code=503)
    return {"ok": True}


@app.get("/oauth/callback")
def oauth_callback(request: Request):
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    provider_error = request.query_params.get("error", "")
    if not state:
        return HTMLResponse("<h3>Ошибка авторизации</h3><p>Отсутствует состояние OAuth.</p>", status_code=400)
    state_value = storage.pop_state(state)
    if not state_value:
        return HTMLResponse(
            "<h3>Ссылка устарела</h3><p>Вернись в чат и начни подключение заново.</p>",
            status_code=400,
        )
    if "|" in state_value:
        chat_id, user_id = state_value.split("|", 1)
    else:
        chat_id = user_id = state_value
    if provider_error:
        return HTMLResponse(
            "<h3>Подключение отменено</h3><p>Доступ не был предоставлен. Можно попробовать снова из чата.</p>",
            status_code=400,
        )
    if not code:
        return HTMLResponse("<h3>Ошибка авторизации</h3><p>Google не вернул код.</p>", status_code=400)
    try:
        refresh_token, channel = exchange_code(code)
        storage.save_user(user_id, refresh_token, "", channel)
    except (OAuthError, StorageError) as exc:
        log.warning("OAuth callback failed (%s)", type(exc).__name__)
        api.send_text(chat_id, "⚠️ Не удалось подключить YouTube. Проверь настройки OAuth и попробуй снова.")
        return HTMLResponse(
            "<h3>Не удалось подключить YouTube</h3><p>Проверь настройки OAuth и попробуй ещё раз.</p>",
            status_code=400,
        )
    api.send_text(chat_id, f"✅ YouTube подключён: <b>{_html_label(channel)}</b>", fmt="html")
    return HTMLResponse(
        f"<h3>✅ YouTube подключён: {html.escape(channel)}</h3><p>Вернись в чат с ботом.</p>"
    )


@app.get("/")
def index():
    return HTMLResponse(INDEX_HTML)


@app.get("/privacy")
def privacy():
    return HTMLResponse(PRIVACY_HTML)


@app.get("/healthz")
def healthz():
    checks = {
        "max_bot_token": bool(settings.MAX_BOT_TOKEN),
        "webhook": (
            bool(settings.WEBHOOK_SECRET and settings.webhook_url)
            if settings.MODE == "webhook"
            else True
        ),
        "telegram": (
            bool(
                settings.TELEGRAM_WEBHOOK_SECRET
                and settings.telegram_webhook_url
            )
            if settings.TELEGRAM_BOT_TOKEN
            else True
        ),
        "youtube_api": bool(settings.YOUTUBE_API_KEY),
        "gemini": bool(gemini),
    }
    ready = checks["max_bot_token"] and checks["webhook"] and checks["telegram"]
    return JSONResponse(
        {"status": "ok" if ready else "degraded", "mode": settings.MODE, "checks": checks},
        status_code=200 if ready else 503,
    )


def polling_loop() -> None:
    marker = None
    while not polling_stop.is_set():
        try:
            data = api.get_updates(
                marker=marker,
                timeout=30,
                types=["message_created", "message_callback", "bot_started"],
            )
            marker = data.get("marker", marker)
            for update in data.get("updates", []):
                _process_update_safely(update)
        except MaxApiError as exc:
            log.warning("MAX polling unavailable (%s)", exc.code)
            polling_stop.wait(3)
        except (RuntimeError, TimeoutError, OSError) as exc:
            log.warning("Polling failed (%s)", type(exc).__name__)
            polling_stop.wait(5)


def setup_webhook() -> None:
    if not settings.webhook_url or not settings.WEBHOOK_SECRET:
        log.error("Webhook not registered: configure PUBLIC_BASE_URL and WEBHOOK_SECRET")
        return
    try:
        api.subscribe_webhook(
            settings.webhook_url,
            ["message_created", "message_callback", "bot_started"],
            settings.WEBHOOK_SECRET,
        )
        log.info("MAX webhook registered")
    except MaxApiError as exc:
        log.error("Could not register MAX webhook (%s)", exc.code)


def setup_telegram_webhook() -> None:
    if not settings.TELEGRAM_BOT_TOKEN:
        return
    try:
        telegram_api.set_webhook(
            settings.telegram_webhook_url,
            settings.TELEGRAM_WEBHOOK_SECRET,
        )
        log.info("Telegram webhook registered")
    except TelegramApiError as exc:
        log.error("Could not register Telegram webhook (%s)", exc.code)


@asynccontextmanager
async def lifespan(application: FastAPI):
    global polling_thread
    polling_stop.clear()
    log.info("Application starting in %s mode", settings.MODE)
    if not settings.MAX_BOT_TOKEN:
        log.error("MAX_BOT_TOKEN is not configured")
    elif settings.MODE == "webhook":
        await asyncio.to_thread(setup_webhook)
    else:
        polling_thread = threading.Thread(target=polling_loop, name="max-polling", daemon=True)
        polling_thread.start()
    if settings.TELEGRAM_BOT_TOKEN:
        await asyncio.to_thread(setup_telegram_webhook)
    try:
        yield
    finally:
        polling_stop.set()
        if polling_thread and polling_thread.is_alive():
            await asyncio.to_thread(polling_thread.join, 2)
        await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)
        storage.close()
        log.info("Application stopped")


app.router.lifespan_context = lifespan
