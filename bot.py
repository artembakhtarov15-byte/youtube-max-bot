"""YouTube Gateway Bot для MAX.

Запуск:
    uvicorn bot:app --host 0.0.0.0 --port 8000

Режимы:
- webhook (production): PUBLIC_BASE_URL задан -> приложение автоматически
  регистрирует подписку POST /subscriptions на https://<домен>/webhook;
- polling (dev): PUBLIC_BASE_URL не задан -> работает long polling GET /updates.
"""
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from config import settings
from max_api import MaxApi, MaxApiError
from oauth import OAuthError, authorization_url, exchange_code
from storage import Storage
from youtube_service import YouTubeError, YouTubeService

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("bot")

CACHE_DIR = Path(settings.CACHE_DIR)
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_TTL = settings.CACHE_TTL_MINUTES * 60

storage = Storage(settings.DB_PATH, settings.TOKEN_ENCRYPTION_KEY)
api = MaxApi(settings.MAX_BOT_TOKEN, settings.MAX_API_BASE)
yt = YouTubeService(settings.YOUTUBE_API_KEY)
executor = ThreadPoolExecutor(max_workers=settings.WORKERS)

# Активные загрузки: video_id -> чаты, которым нужно отправить ролик.
pending: Dict[str, set[str]] = {}
pending_lock = threading.Lock()
VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_URL_PATTERN = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

WELCOME = (
    "🎬 **YouTube Gateway** — ищи видео и смотри их прямо здесь.\n\n"
    "**Команды:**\n"
    "/search <запрос> — поиск видео\n"
    "/connect — подключить свой YouTube-аккаунт\n"
    "/subscriptions — подписки (нужен /connect)\n"
    "/playlists — плейлисты (нужен /connect)\n"
    "/notifications on|off — уведомления о новых видео\n"
    "/settings — настройки поиска\n"
    "/status — состояние бота и подключения\n"
    "/disconnect — отвязать аккаунт\n\n"
    "Можно писать запрос текстом без команды — я поищу.\n"
    "Отправь YouTube-ссылку — пришлю название и ссылку, не скачивая видео.\n"
    "Кнопка «Смотреть» отправит видео файлом (до 720p, не больше 250 МБ), "
    "иначе пришлю ссылку."
)

app = FastAPI(title="youtube-max-bot")

INDEX_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YouTube Gateway для MAX</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:40px auto;padding:0 16px;color:#222}h1{font-size:1.5rem}code{background:#f2f2f2;padding:2px 6px;border-radius:4px}ul li{margin:6px 0}</style>
</head><body>
<h1>🎬 YouTube Gateway для MAX</h1>
<p>Бот для мессенджера MAX: ищет видео на YouTube и отправляет их прямо в чат — файлом, без перехода на сайт.</p>
<h3>Возможности</h3>
<ul>
<li>Отправьте YouTube-ссылку — бот ответит названием и ссылкой на ролик</li>
<li><code>/search запрос</code> — поиск видео (кнопка «Смотреть» отправит видео файлом, до 720p, не больше 250 МБ)</li>
<li><code>/connect</code> — подключить свой YouTube-аккаунт через страницу Google (только чтение)</li>
<li><code>/subscriptions</code> и <code>/playlists</code> — подписки и плейлисты с листанием страниц</li>
<li><code>/notifications on|off</code> — включить или выключить уведомления о новых видео</li>
<li><code>/settings</code> — число результатов поиска</li>
<li><code>/status</code> — состояние подключения</li>
<li><code>/disconnect</code> — отключить аккаунт и удалить сохранённый доступ</li>
</ul>
<p>Приватность: <a href="/privacy">политика конфиденциальности</a>.</p>
</body></html>"""

PRIVACY_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Политика конфиденциальности — YouTube Gateway</title>
<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 16px;color:#222}h1,h2{font-size:1.2rem}p,li{line-height:1.5}</style>
</head><body>
<h1>Политика конфиденциальности</h1>
<p>Бот «YouTube Gateway для MAX» ищет видео на YouTube и отправляет их в мессенджер MAX. Дата обновления: 29.12.2026.</p>
<h2>Какие данные мы храним</h2>
<ul>
<li>Ваш идентификатор чата в MAX (chat_id) — чтобы отвечать в диалоге с ботом.</li>
<li>Если вы подключили аккаунт командой /connect — зашифрованный refresh-токен доступа к YouTube API и название вашего канала. Вы входите в Google и подтверждаете доступ только для чтения. Бот использует токен для показа подписок, плейлистов и (по желанию) уведомлений о новых видео.</li>
<li>Временный кэш скачанных видео на сервере (удаляется автоматически через 45 минут).</li>
</ul>
<h2>Какие данные мы НЕ собираем</h2>
<ul><li>Мы не ведём аналитику, не используем трекеры и не продаём данные.</li><li>Мы не получаем доступ к записи или управлению вашим YouTube-аккаунтом — только чтение.</li></ul>
<h2>Как данные используются</h2>
<p>Refresh-токен хранится в зашифрованном виде и используется только для выполнения выбранных вами команд: подписки, плейлисты и включённые уведомления. Хостинг приложения — платформа Render.com (США).</p>
<h2>Как удалить свои данные</h2>
<p>Отправьте боту команду <code>/disconnect</code> — refresh-токен будет удалён из хранилища. Отозвать доступ можно также в настройках вашего Google-аккаунта (раздел «Безопасность» → «Доступ третьих лиц»). Кэш видео удаляется автоматически через 45 минут.</p>
<h2>Контакты</h2>
<p>Вопросы по боту — напишите боту в MAX или владельцу на почту, указанную в настройках приложения Google.</p>
</body></html>"""


# ----------------------------------------------------------------------------
# Утилиты
# ----------------------------------------------------------------------------
def is_allowed(user_id: Optional[int]) -> bool:
    allowed = settings.allowed_users
    return not allowed or (user_id in allowed)


def cleanup_cache():
    now = time.time()
    for f in CACHE_DIR.iterdir():
        if f.is_file() and now - f.stat().st_mtime > CACHE_TTL:
            f.unlink(missing_ok=True)


def parse_youtube_url(text: str) -> Optional[Tuple[str, str]]:
    match = YOUTUBE_URL_PATTERN.search(text)
    if not match:
        return None

    url = match.group(0).rstrip(".,!?;:)]}")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host not in {
        "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
        "youtu.be", "www.youtu.be",
    }:
        return None

    if host in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [""])[0]
    else:
        path_parts = parsed.path.strip("/").split("/")
        video_id = path_parts[1] if len(path_parts) == 2 and path_parts[0] in {
            "embed", "live", "shorts",
        } else ""

    if not VIDEO_ID_PATTERN.fullmatch(video_id):
        return None
    return video_id, f"https://www.youtube.com/watch?v={video_id}"


# ----------------------------------------------------------------------------
# Команды
# ----------------------------------------------------------------------------
def cmd_start(chat_id: str, args: str = ""):
    api.send_text(chat_id, WELCOME)


def cmd_help(chat_id: str, args: str = ""):
    cmd_start(chat_id)


def cmd_connect(chat_id: str, args: str = ""):
    """Запускает OAuth через Google-клиент, настроенный для этого приложения."""
    try:
        state = uuid.uuid4().hex
        url = authorization_url(state)
    except OAuthError as e:
        api.send_text(chat_id, f"⚠️ Не удалось начать авторизацию: {e}")
        return
    storage.save_state(state, chat_id)
    api.send_link_keyboard(
        chat_id,
        "🔗 **Подключить YouTube**\n\n"
        "Открой страницу Google и разреши доступ только для чтения. "
        "После подтверждения вернись в чат — я проверю доступ к YouTube API.",
        [{"type": "link", "text": "Войти через Google", "url": url}],
    )


def cmd_disconnect(chat_id: str, args: str = ""):
    if storage.get_user(chat_id):
        storage.delete_user(chat_id)
        api.send_text(chat_id, "✅ Аккаунт отключён, токены удалены.")
    else:
        api.send_text(chat_id, "Аккаунт и не был подключён.")


def _check_rate_limit(chat_id: str, bucket: str, limit: int, window_seconds: int) -> bool:
    allowed, retry_after, should_notify = storage.consume_rate_limit(
        chat_id, bucket, limit, window_seconds
    )
    if not allowed and should_notify:
        api.send_text(
            chat_id,
            f"⏳ Слишком много запросов. Попробуй снова через {retry_after} сек.",
        )
    return allowed


def _page_keyboard(
    state_id: str,
    previous_tokens: list,
    next_token: Optional[str],
    item_buttons: Optional[list] = None,
) -> Dict[str, Any]:
    buttons = item_buttons or []
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    navigation = []
    if previous_tokens:
        navigation.append({"type": "callback", "text": "⬅️ Назад", "payload": f"page:{state_id}:prev"})
    if next_token:
        navigation.append({"type": "callback", "text": "Дальше ➡️", "payload": f"page:{state_id}:next"})
    if navigation:
        rows.append(navigation)
    return {"type": "inline_keyboard", "payload": {"buttons": rows}}


def _send_search_page(
    chat_id: str,
    query: str,
    current_token: Optional[str] = None,
    previous_tokens: Optional[list] = None,
    state_id: Optional[str] = None,
):
    previous_tokens = previous_tokens or []
    result_count = storage.get_user_settings(chat_id, settings.SEARCH_RESULTS)["search_results"]
    try:
        results, next_token = yt.search_page(query, result_count, current_token)
    except YouTubeError as e:
        api.send_text(chat_id, f"⚠️ {e}")
        return
    if not results:
        api.send_text(chat_id, "На этой странице результатов нет.")
        return

    if next_token or previous_tokens:
        state_id = state_id or uuid.uuid4().hex
        storage.save_pagination(
            state_id, chat_id, "search", query, current_token, previous_tokens, next_token
        )

    lines = [f"🔎 Результаты по «{query}» (страница {len(previous_tokens) + 1}):\n"]
    buttons = []
    for i, result in enumerate(results, 1):
        meta = []
        if result["duration"]:
            meta.append(result["duration"])
        if result["views"]:
            meta.append(f"{result['views']} просмотров")
        lines.append(
            f"**{i}. {result['title']}**\n"
            f"{result['channel']}" + (f" · {' · '.join(meta)}" if meta else "")
            + f"\n{result['url']}\n"
        )
        short = result["title"][:28] + ("…" if len(result["title"]) > 28 else "")
        buttons.append({"type": "callback", "text": f"▶ {short}", "payload": f"watch:{result['id']}"})

    attachments = []
    if next_token or previous_tokens:
        attachments = [_page_keyboard(state_id, previous_tokens, next_token, buttons)]
    else:
        attachments = [{"type": "inline_keyboard", "payload": {"buttons": [
            buttons[index:index + 2] for index in range(0, len(buttons), 2)
        ]}}]
    api.send_message(chat_id, text="\n".join(lines), attachments=attachments)


def cmd_search(chat_id: str, query: str):
    query = query.strip()
    if not query:
        api.send_text(chat_id, "Напиши так: /search смешные коты")
        return
    _send_search_page(chat_id, query)


def cmd_youtube_link(chat_id: str, video_id: str, video_url: str):
    try:
        video = yt.get_video(video_id)
    except YouTubeError as e:
        api.send_text(chat_id, f"Не удалось получить название ролика ({e}).\n{video_url}")
        return
    if not video:
        api.send_text(chat_id, f"Не удалось получить данные ролика.\n{video_url}")
        return

    details = [f"🎬 {video['title']}"]
    if video.get("channel"):
        details.append(video["channel"])
    details.append(video_url)
    api.send_text(chat_id, "\n".join(details))


def _send_subscriptions_page(
    chat_id: str,
    current_token: Optional[str] = None,
    previous_tokens: Optional[list] = None,
    state_id: Optional[str] = None,
):
    previous_tokens = previous_tokens or []
    user = storage.get_user(chat_id)
    if not user:
        api.send_text(chat_id, "Сначала подключи YouTube командой /connect.")
        return
    try:
        subscriptions, next_token = yt.list_subscriptions(user["refresh_token"], current_token)
    except Exception as e:
        api.send_text(chat_id, f"⚠️ Не удалось получить подписки: {e}")
        return
    if not subscriptions:
        api.send_text(chat_id, "На этой странице подписок нет.")
        return
    if next_token or previous_tokens:
        state_id = state_id or uuid.uuid4().hex
        storage.save_pagination(
            state_id, chat_id, "subscriptions", "", current_token, previous_tokens, next_token
        )
    lines = [f"📺 Твои подписки (страница {len(previous_tokens) + 1}):\n"]
    lines.extend(
        f"• [{item['title']}]({item['channel_url']})"
        for item in subscriptions
    )
    if next_token or previous_tokens:
        api.send_message(
            chat_id,
            text="\n".join(lines),
            attachments=[_page_keyboard(state_id, previous_tokens, next_token)],
        )
    else:
        api.send_text(chat_id, "\n".join(lines))


def cmd_subscriptions(chat_id: str, args: str = ""):
    _send_subscriptions_page(chat_id)


def _send_playlists_page(
    chat_id: str,
    current_token: Optional[str] = None,
    previous_tokens: Optional[list] = None,
    state_id: Optional[str] = None,
):
    previous_tokens = previous_tokens or []
    user = storage.get_user(chat_id)
    if not user:
        api.send_text(chat_id, "Сначала подключи YouTube командой /connect.")
        return
    try:
        playlists, next_token = yt.list_playlists(user["refresh_token"], current_token)
    except Exception as e:
        api.send_text(chat_id, f"⚠️ Не удалось получить плейлисты: {e}")
        return
    if not playlists:
        api.send_text(chat_id, "На этой странице плейлистов нет.")
        return
    if next_token or previous_tokens:
        state_id = state_id or uuid.uuid4().hex
        storage.save_pagination(
            state_id, chat_id, "playlists", "", current_token, previous_tokens, next_token
        )
    lines = [f"🎵 Твои плейлисты (страница {len(previous_tokens) + 1}):\n"]
    lines.extend(f"• [{item['title']}]({item['url']})" for item in playlists)
    if next_token or previous_tokens:
        api.send_message(
            chat_id,
            text="\n".join(lines),
            attachments=[_page_keyboard(state_id, previous_tokens, next_token)],
        )
    else:
        api.send_text(chat_id, "\n".join(lines))


def cmd_playlists(chat_id: str, args: str = ""):
    _send_playlists_page(chat_id)


def cmd_settings(chat_id: str, args: str = ""):
    parts = args.split()
    if not parts:
        preferences = storage.get_user_settings(chat_id, settings.SEARCH_RESULTS)
        notifications = "включены" if preferences["notifications_enabled"] else "выключены"
        api.send_text(
            chat_id,
            f"⚙️ Настройки\nРезультатов поиска: {preferences['search_results']}\n"
            f"Уведомления: {notifications}\n"
            "Изменить число результатов: /settings results 1-10\n"
            "Уведомления: /notifications on или /notifications off",
        )
        return
    if len(parts) != 2 or parts[0].lower() != "results":
        api.send_text(chat_id, "Используй: /settings results 1-10")
        return
    try:
        count = int(parts[1])
    except ValueError:
        count = 0
    if not 1 <= count <= 10:
        api.send_text(chat_id, "Количество результатов должно быть от 1 до 10.")
        return
    storage.set_search_results(chat_id, count)
    api.send_text(chat_id, f"✅ Буду показывать по {count} результатов поиска.")


def cmd_notifications(chat_id: str, args: str = ""):
    action = args.strip().lower()
    if action not in {"on", "off"}:
        enabled = storage.get_user_settings(chat_id, settings.SEARCH_RESULTS)["notifications_enabled"]
        state = "включены" if enabled else "выключены"
        api.send_text(chat_id, f"Уведомления {state}. Используй /notifications on или /notifications off.")
        return
    user = storage.get_user(chat_id)
    if action == "on" and not user:
        api.send_text(chat_id, "Сначала подключи YouTube командой /connect.")
        return
    enabled = action == "on"
    storage.set_notifications_enabled(chat_id, enabled)
    if enabled:
        try:
            executor.submit(
                _check_user_notifications, chat_id, user["refresh_token"], True
            )
        except RuntimeError:
            log.exception("Не удалось запланировать первичную проверку уведомлений")
        api.send_text(
            chat_id,
            f"✅ Уведомления включены. Новые видео проверяются примерно раз в "
            f"{settings.NOTIFICATION_INTERVAL_MINUTES} минут (не более "
            f"{settings.NOTIFICATION_MAX_CHANNELS_PER_USER} каналов за цикл). "
            "Выключить: /notifications off.",
        )
    else:
        api.send_text(chat_id, "Уведомления выключены.")


def cmd_status(chat_id: str, args: str = ""):
    try:
        storage.healthcheck()
        user = storage.get_user(chat_id)
        preferences = storage.get_user_settings(chat_id, settings.SEARCH_RESULTS)
        database_status = "доступна"
    except sqlite3.Error:
        log.exception("Не удалось получить состояние базы данных")
        user = None
        preferences = {
            "search_results": settings.SEARCH_RESULTS,
            "notifications_enabled": False,
        }
        database_status = "недоступна"
    with pending_lock:
        active_downloads = len(pending)
    api.send_text(
        chat_id,
        "📊 Состояние бота\n"
        f"База данных: {database_status}\n"
        f"Режим: {settings.MODE}\n"
        f"YouTube: {'подключён' if user else 'не подключён'}"
        + (f" — {user['channel_title']}" if user else "")
        + f"\nYouTube API для поиска: {'настроен' if settings.YOUTUBE_API_KEY else 'не настроен'}"
        + f"\nOAuth: {'настроен' if settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET else 'не настроен'}"
        + f"\nУведомления: {'включены' if preferences['notifications_enabled'] else 'выключены'}"
        + f"\nАктивных загрузок: {active_downloads}",
    )


def handle_page_callback(chat_id: str, state_id: str, action: str):
    state = storage.get_pagination(state_id, chat_id)
    if not state:
        api.send_text(chat_id, "Эта страница устарела. Запусти команду ещё раз.")
        return
    previous_tokens = state["previous_tokens"]
    current_token = state["current_token"]
    if action == "next" and state["next_token"]:
        previous_tokens.append(current_token)
        current_token = state["next_token"]
    elif action == "prev" and previous_tokens:
        current_token = previous_tokens.pop()
    else:
        api.send_text(chat_id, "Больше страниц нет.")
        return

    handlers = {
        "search": lambda: _send_search_page(
            chat_id, state["query"], current_token, previous_tokens, state_id
        ),
        "subscriptions": lambda: _send_subscriptions_page(
            chat_id, current_token, previous_tokens, state_id
        ),
        "playlists": lambda: _send_playlists_page(
            chat_id, current_token, previous_tokens, state_id
        ),
    }
    handler = handlers.get(state["kind"])
    if handler:
        handler()
    else:
        api.send_text(chat_id, "Неизвестный тип страницы. Запусти команду ещё раз.")


def _check_user_notifications(chat_id: str, refresh_token: str, seed_only: bool = False):
    subscriptions = []
    page_token = None
    while True:
        page, page_token = yt.list_subscriptions(refresh_token, page_token)
        subscriptions.extend(page)
        if not page_token:
            break
    if not subscriptions:
        return

    max_channels = max(settings.NOTIFICATION_MAX_CHANNELS_PER_USER, 1)
    offset = storage.get_notification_offset(chat_id) % len(subscriptions)
    selected = [
        subscriptions[(offset + index) % len(subscriptions)]
        for index in range(min(max_channels, len(subscriptions)))
    ]
    storage.set_notification_offset(chat_id, (offset + len(selected)) % len(subscriptions))

    for subscription in selected:
        channel_id = subscription.get("channel_id")
        if not channel_id:
            continue
        try:
            uploads = yt.recent_channel_uploads(channel_id)
        except YouTubeError:
            log.exception("Не удалось проверить новые видео канала %s", channel_id)
            continue
        if not uploads:
            continue

        latest_id = uploads[0]["video_id"]
        previous_id = storage.get_notification_cursor(chat_id, channel_id)
        if seed_only or not previous_id:
            storage.save_notification_cursor(chat_id, channel_id, latest_id)
            continue
        if previous_id == latest_id:
            continue

        previous_index = next(
            (index for index, item in enumerate(uploads) if item["video_id"] == previous_id),
            None,
        )
        new_uploads = uploads[:previous_index] if previous_index is not None else uploads
        for item in reversed(new_uploads):
            api.send_text(
                chat_id,
                f"🔔 Новое видео: {item['title']}\n"
                f"https://www.youtube.com/watch?v={item['video_id']}",
            )
        storage.save_notification_cursor(chat_id, channel_id, latest_id)


def check_notifications():
    for user in storage.list_notification_users():
        try:
            _check_user_notifications(user["chat_id"], user["refresh_token"])
        except Exception:  # noqa: BLE001
            log.exception("Не удалось проверить уведомления для чата %s", user["chat_id"])


def notification_loop():
    interval = max(settings.NOTIFICATION_INTERVAL_MINUTES, 5) * 60
    while True:
        started = time.monotonic()
        try:
            check_notifications()
        except Exception:  # noqa: BLE001
            log.exception("Ошибка цикла уведомлений")
        time.sleep(max(5, interval - (time.monotonic() - started)))


COMMANDS = {
    "start": cmd_start,
    "help": cmd_help,
    "connect": cmd_connect,
    "disconnect": cmd_disconnect,
    "search": cmd_search,
    "subscriptions": cmd_subscriptions,
    "playlists": cmd_playlists,
    "notifications": cmd_notifications,
    "settings": cmd_settings,
    "status": cmd_status,
}


# ----------------------------------------------------------------------------
# Отправка видео файлом
# ----------------------------------------------------------------------------
def ydl_options(video_path: str) -> Dict[str, Any]:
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
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        cleanup_cache()
        cached = [
            path for path in CACHE_DIR.glob(f"{video_id}.*")
            if path.is_file()
            and not path.name.endswith((".part", ".ytdl"))
            and path.stat().st_size > 0
            and time.time() - path.stat().st_mtime <= CACHE_TTL
        ]
        path = cached[0] if cached else None
        if path is None:
            api.send_text(chat_id, "⬇️ Скачиваю видео (это может занять минуту-две)…")
            try:
                info = yt_dlp.YoutubeDL(ydl_options(str(target))).extract_info(
                    video_url, download=True
                )
                downloads = info.get("requested_downloads", [])
                candidates = [
                    Path(item["filepath"])
                    for item in downloads
                    if item.get("filepath")
                ]
                path = next((candidate for candidate in candidates if candidate.is_file()), None)
                if path is None:
                    candidates = [
                        candidate for candidate in CACHE_DIR.glob(f"{video_id}.*")
                        if candidate.is_file()
                        and not candidate.name.endswith((".part", ".ytdl"))
                    ]
                    path = max(candidates, key=lambda candidate: candidate.stat().st_mtime) if candidates else None
                if path is None or path.stat().st_size == 0:
                    raise RuntimeError("yt-dlp завершился без готового видеофайла")
            except Exception:
                for partial in CACHE_DIR.glob(f"{video_id}.*"):
                    if partial.is_file():
                        try:
                            partial.unlink(missing_ok=True)
                        except OSError:
                            log.exception("Не удалось удалить незавершённый файл %s", partial)
                raise

        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb > settings.MAX_VIDEO_MB:
            path.unlink(missing_ok=True)
            api.send_text(
                chat_id,
                f"⚠️ Видео весит {size_mb:.0f} МБ — лимит MAX 250 МБ. "
                f"Скачай по ссылке: {video_url}",
            )
            return

        token = api.upload_video(str(path))
        api.send_video_with_retry(
            chat_id, token, "▶️ Видео готово (кэш 45 минут, повторно отправится мгновенно).",
            retries=settings.UPLOAD_READY_RETRIES,
        )
    except MaxApiError as e:
        log.exception("Ошибка отправки видео")
        api.send_text(chat_id, f"⚠️ MAX не принял файл: {e.message}\n{video_url}")
    except Exception as e:  # noqa: BLE001
        log.exception("Не удалось подготовить или отправить видео")
        api.send_text(
            chat_id,
            f"⚠️ Не удалось подготовить видео ({type(e).__name__}). Ссылка: {video_url}",
        )
    finally:
        try:
            cleanup_cache()
        except OSError:
            log.exception("Не удалось очистить кэш видео")


def handle_watch(chat_id: str, video_id: str):
    if not VIDEO_ID_PATTERN.fullmatch(video_id):
        api.send_text(chat_id, "⚠️ Некорректный идентификатор видео.")
        return
    if not _check_rate_limit(
        chat_id, "video", settings.RATE_LIMIT_VIDEO_JOBS_PER_10_MINUTES, 600
    ):
        return
    with pending_lock:
        waiting_chats = pending.get(video_id)
        is_new_request = waiting_chats is None
        if waiting_chats is None:
            waiting_chats = {chat_id}
            pending[video_id] = waiting_chats
        else:
            waiting_chats.add(chat_id)
    if not is_new_request:
        api.send_text(
            chat_id,
            "Скачивание уже идёт — отправлю видео сюда, когда оно будет готово.",
        )
        return
    try:
        executor.submit(_watch_job, video_id)
    except RuntimeError:
        with pending_lock:
            pending.pop(video_id, None)
        log.exception("Не удалось поставить видео в очередь")
        api.send_text(chat_id, "⚠️ Сейчас очередь занята. Попробуй нажать «Смотреть» позже.")


def _watch_job(video_id: str):
    delivered_chats: set[str] = set()
    try:
        while True:
            with pending_lock:
                waiting_chats = pending.get(video_id)
                if waiting_chats is None:
                    return
                next_chats = waiting_chats - delivered_chats
                if not next_chats:
                    del pending[video_id]
                    return
            for chat_id in next_chats:
                try:
                    send_video(chat_id, video_id)
                except Exception:  # noqa: BLE001
                    log.exception("Ошибка задачи видео для чата %s", chat_id)
                    api.send_text(chat_id, "⚠️ Не удалось отправить видео. Попробуй позже.")
                delivered_chats.add(chat_id)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка фоновой задачи видео %s", video_id)
        with pending_lock:
            remaining_chats = pending.pop(video_id, set()) - delivered_chats
        for chat_id in remaining_chats:
            try:
                api.send_text(chat_id, "⚠️ Не удалось обработать видео. Попробуй позже.")
            except Exception:  # noqa: BLE001
                log.exception("Не удалось сообщить об ошибке видео чату %s", chat_id)


# ----------------------------------------------------------------------------
# Диспетчер обновлений
# ----------------------------------------------------------------------------
def process_update(update: Dict[str, Any]):
    ut = update.get("update_type")
    log.info("update: %s", ut)
    if ut == "message_created":
        msg = update.get("message") or {}
        body = msg.get("body") or {}
        recipient = msg.get("recipient") or {}
        # Реагируем ТОЛЬКО в личных диалогах: в каналах и группах бот молчит,
        # иначе он ответил бы на каждый пост канала.
        if recipient.get("chat_type") not in (None, "dialog"):
            return
        chat_id = str(recipient.get("chat_id") or "")
        sender = msg.get("sender") or {}
        user_id = sender.get("user_id") or sender.get("id")
        if not chat_id:
            return
        if not is_allowed(user_id):
            api.send_text(chat_id, "⛔ Бот доступен только его владельцу (ALLOWED_USER_IDS).")
            return
        cmd = (body.get("command") or {}).get("name")
        args = (body.get("command") or {}).get("args") or ""
        text = (body.get("text") or "").strip()
        if cmd is None and text.startswith("/"):
            parts = text[1:].split(" ", 1)
            cmd, args = parts[0], (parts[1] if len(parts) > 1 else "")
        cmd = (cmd or "").split("@")[0].lower()
        if not _check_rate_limit(
            chat_id, "requests", settings.RATE_LIMIT_REQUESTS_PER_MINUTE, 60
        ):
            return
        is_search = cmd == "search" or (
            not cmd and bool(text) and not text.startswith("/")
        )
        if is_search and not _check_rate_limit(
            chat_id, "search", settings.RATE_LIMIT_SEARCHES_PER_MINUTE, 60
        ):
            return
        if cmd in {"subscriptions", "playlists"} and not _check_rate_limit(
            chat_id, "account_api", 10, 60
        ):
            return
        if cmd in COMMANDS:
            COMMANDS[cmd](chat_id, args)
        elif text and not text.startswith("/"):
            youtube_link = parse_youtube_url(text)
            if youtube_link:
                cmd_youtube_link(chat_id, *youtube_link)
            else:
                cmd_search(chat_id, text)  # текст без «/» = поиск
        elif cmd or text.startswith("/"):
            api.send_text(
                chat_id,
                "Не знаю такую команду. Доступны: /search, /connect, /subscriptions, "
                "/playlists, /notifications, /settings, /status и /disconnect. "
                "Напиши /help для справки.",
            )
    elif ut == "message_callback":
        cb = update.get("callback") or {}
        payload = cb.get("payload") or ""
        msg = cb.get("message") or {}
        chat_id = str(((msg.get("recipient") or {}).get("chat_id")) or "")
        sender = (msg.get("sender") or {})
        user_id = sender.get("user_id") or sender.get("id")
        if not chat_id or not is_allowed(user_id):
            return
        if not _check_rate_limit(
            chat_id, "requests", settings.RATE_LIMIT_REQUESTS_PER_MINUTE, 60
        ):
            return
        if payload.startswith("watch:"):
            handle_watch(chat_id, payload.split(":", 1)[1])
        elif payload.startswith("page:"):
            parts = payload.split(":")
            if len(parts) == 3 and parts[2] in {"next", "prev"}:
                state = storage.get_pagination(parts[1], chat_id)
                bucket = "search" if state and state["kind"] == "search" else "account_api"
                limit = (
                    settings.RATE_LIMIT_SEARCHES_PER_MINUTE
                    if bucket == "search" else 10
                )
                if _check_rate_limit(chat_id, bucket, limit, 60):
                    handle_page_callback(chat_id, parts[1], parts[2])
    elif ut == "bot_started":
        chat_id = str(update.get("chat_id") or (update.get("user") or {}).get("id") or "")
        user_id = (update.get("user") or {}).get("user_id") or (update.get("user") or {}).get("id")
        if chat_id and not is_allowed(user_id):
            api.send_text(chat_id, "⛔ Бот доступен только пользователям из ALLOWED_USER_IDS.")
        elif chat_id and _check_rate_limit(
            chat_id, "requests", settings.RATE_LIMIT_REQUESTS_PER_MINUTE, 60
        ):
            cmd_start(chat_id)


# ----------------------------------------------------------------------------
# Вебхук и OAuth callback
# ----------------------------------------------------------------------------
@app.post(settings.WEBHOOK_PATH)
async def webhook(request: Request):
    if settings.MODE == "webhook" and not settings.WEBHOOK_SECRET:
        return JSONResponse({"error": "webhook secret is not configured"}, status_code=503)
    if settings.WEBHOOK_SECRET:
        supplied_secret = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not hmac.compare_digest(supplied_secret, settings.WEBHOOK_SECRET):
            return JSONResponse({"error": "bad secret"}, status_code=403)
    try:
        update = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(update, dict):
        return JSONResponse({"error": "update must be a JSON object"}, status_code=400)
    # MAX ждёт быстрый 2xx: обработку (включая долгие скачивания видео) — в фон.
    executor.submit(_dispatch_update, update)
    return {"ok": True}


def _dispatch_update(update: Dict[str, Any]):
    try:
        process_update(update)
    except Exception:  # noqa: BLE001
        log.exception("Не удалось обработать update")


@app.get("/oauth/callback")
def oauth_callback(request: Request):
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    if not state:
        return HTMLResponse("<h3>Ошибка: нет state в запросе</h3>", status_code=400)
    chat_id = storage.pop_state(state)
    if not chat_id:
        return HTMLResponse(
            "<h3>Ссылка устарела</h3><p>Вернись в чат и нажми «Подключить YouTube» заново.</p>",
            status_code=400,
        )
    oauth_error = request.query_params.get("error")
    if oauth_error:
        api.send_text(chat_id, "⚠️ Доступ к YouTube не был разрешён. Попробуй /connect ещё раз.")
        return HTMLResponse(
            "<h3>Доступ не разрешён</h3><p>Вернись в чат с ботом.</p>", status_code=400
        )
    if not code:
        return HTMLResponse("<h3>Ошибка: нет кода авторизации</h3>", status_code=400)
    try:
        refresh_token, channel = exchange_code(code)
    except OAuthError as e:
        api.send_text(chat_id, f"⚠️ OAuth: {e}")
        return HTMLResponse(
            f"<h3>OAuth ошибка</h3><p>{html.escape(str(e))}</p>", status_code=400
        )
    except Exception:  # noqa: BLE001
        log.exception("Не удалось завершить OAuth callback")
        api.send_text(chat_id, "⚠️ Не удалось завершить вход в YouTube. Попробуй ещё раз.")
        return HTMLResponse(
            "<h3>Не удалось завершить вход</h3><p>Вернись в чат и попробуй снова.</p>",
            status_code=400,
        )
    storage.save_user(chat_id, refresh_token, "", channel)
    api.send_text(chat_id, f"✅ YouTube подключён: **{channel}**\nТеперь доступны /subscriptions и /playlists.")
    return HTMLResponse("<h3>✅ YouTube подключён</h3><p>Вернись в чат с ботом.</p>")


@app.get("/")
def index():
    return HTMLResponse(INDEX_HTML)


@app.get("/privacy")
def privacy():
    return HTMLResponse(PRIVACY_HTML)


@app.get("/healthz")
def healthz():
    try:
        storage.healthcheck()
    except sqlite3.Error:
        log.exception("Проверка базы данных не пройдена")
        return JSONResponse({"status": "unhealthy"}, status_code=503)
    return {"status": "ok", "mode": settings.MODE, "database": "ok"}


# ----------------------------------------------------------------------------
# Старт
# ----------------------------------------------------------------------------
def polling_loop():
    marker = None
    while True:
        try:
            data = api.get_updates(marker=marker, timeout=30, types=["message_created", "message_callback", "bot_started"])
            marker = data.get("marker", marker)
            for upd in data.get("updates", []):
                _dispatch_update(upd)
        except MaxApiError as e:
            log.warning("MAX polling: %s", e)
            time.sleep(3)
        except Exception:  # noqa: BLE001
            log.exception("Polling error")
            time.sleep(5)


def setup_webhook():
    if not settings.webhook_url:
        return
    try:
        api.subscribe_webhook(
            settings.webhook_url,
            ["message_created", "message_callback", "bot_started"],
            settings.WEBHOOK_SECRET,
        )
        log.info("Вебхук зарегистрирован: %s", settings.webhook_url)
    except MaxApiError as e:
        log.error("Не удалось зарегистрировать вебхук: %s", e)


@app.on_event("startup")
def on_startup():
    log.info("Режим: %s", settings.MODE)
    if settings.MODE == "webhook":
        if not settings.WEBHOOK_SECRET:
            raise RuntimeError("WEBHOOK_SECRET обязателен в режиме webhook")
        setup_webhook()
    else:
        threading.Thread(target=polling_loop, daemon=True).start()
    threading.Thread(target=notification_loop, name="youtube-notifications", daemon=True).start()


# Для Render/Docker: PORT из окружения
if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(
        app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), log_level="info"
    )
