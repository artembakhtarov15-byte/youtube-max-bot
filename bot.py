"""YouTube Gateway Bot для MAX.

Запуск:
    uvicorn bot:app --host 0.0.0.0 --port 8000

Режимы:
- webhook (production): PUBLIC_BASE_URL задан -> приложение автоматически
  регистрирует подписку POST /subscriptions на https://<домен>/webhook;
- polling (dev): PUBLIC_BASE_URL не задан -> работает long polling GET /updates.
"""
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional

import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from config import settings
from device_oauth import (
    DeviceOAuthError,
    channel_title,
    exchange_device_token,
    start_device_flow,
)
from max_api import MaxApi, MaxApiError
from storage import Storage
from youtube_service import YouTubeError, YouTubeService

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("bot")

CACHE_DIR = Path(settings.CACHE_DIR)
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_TTL = settings.CACHE_TTL_MINUTES * 60

storage = Storage(settings.DB_PATH)
api = MaxApi(settings.MAX_BOT_TOKEN, settings.MAX_API_BASE)
yt = YouTubeService(settings.YOUTUBE_API_KEY)
executor = ThreadPoolExecutor(max_workers=settings.WORKERS)

# видеозагрузки "в процессе": video_id -> {"chat_id", "ts"}
pending: Dict[str, Dict[str, Any]] = {}
pending_lock = threading.Lock()

WELCOME = (
    "🎬 **YouTube Gateway** — ищи видео и смотри их прямо здесь.\n\n"
    "**Команды:**\n"
    "/search <запрос> — поиск видео\n"
    "/connect — подключить свой YouTube-аккаунт\n"
    "/subscriptions — подписки (нужен /connect)\n"
    "/playlists — плейлисты (нужен /connect)\n"
    "/disconnect — отвязать аккаунт\n\n"
    "Можно писать запрос текстом без команды — я поищу.\n"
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
<li><code>/search запрос</code> — поиск видео (кнопка «Смотреть» отправит видео файлом, до 720p, не больше 250 МБ)</li>
<li><code>/connect</code> — подключить свой YouTube-аккаунт (вход по коду устройства, только чтение)</li>
<li><code>/subscriptions</code> и <code>/playlists</code> — ваши подписки и плейлисты</li>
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
<li>Если вы подключили аккаунт командой /connect — refresh-токен доступа к YouTube API и название вашего канала. Подключение происходит методом входа для устройств: вы вводите короткий код на странице google.com/device и лично подтверждаете доступ. Бот использует токен только для чтения — показывает подписки и плейлисты.</li>
<li>Временный кэш скачанных видео на сервере (удаляется автоматически через 45 минут).</li>
</ul>
<h2>Какие данные мы НЕ собираем</h2>
<ul><li>Мы не ведём аналитику, не используем трекеры и не продаём данные.</li><li>Мы не получаем доступ к записи или управлению вашим YouTube-аккаунтом — только чтение.</li></ul>
<h2>Как данные используются</h2>
<p>Refresh-токен используется только для выполнения ваших команд: показать подписки и плейлисты. Хостинг приложения — платформа Render.com (США).</p>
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


# ----------------------------------------------------------------------------
# Команды
# ----------------------------------------------------------------------------
def cmd_start(chat_id: str, args: str = ""):
    api.send_text(chat_id, WELCOME)


def cmd_help(chat_id: str, args: str = ""):
    cmd_start(chat_id)


def cmd_connect(chat_id: str, args: str = ""):
    """Device flow: бот выдаёт короткий код, пользователь вводит его на google.com/device."""
    try:
        flow = start_device_flow()
    except DeviceOAuthError as e:
        api.send_text(chat_id, f"⚠️ Не удалось начать авторизацию: {e}")
        return
    code = flow["user_code"]
    url = flow["verification_url"]
    api.send_link_keyboard(
        chat_id,
        f"🔗 **Подключить YouTube**\n\n"
        f"1. Открой страницу входа (кнопка ниже или {url}).\n"
        f"2. Введи код: **{code}**\n\n"
        "После подтверждения я напишу тебе здесь.",
        [{"type": "link", "text": "Открыть google.com/device", "url": f"{url}?user_code={code}"}],
    )
    api.send_text(chat_id, f"Код (если не вставился автоматически): **{code}**. Действует 30 минут.")
    executor.submit(_connect_job, chat_id, flow)


def _connect_job(chat_id: str, flow: Dict[str, Any]):
    try:
        token = exchange_device_token(flow["device_code"], flow["interval"], flow["expires_in"])
    except DeviceOAuthError as e:
        api.send_text(chat_id, f"⚠️ Авторизация не завершена: {e}")
        return
    refresh_token = token.get("refresh_token") or (storage.get_user(chat_id) or {}).get("refresh_token") or ""
    if not refresh_token:
        api.send_text(chat_id, "⚠️ Google не вернул refresh-токен — попробуй /connect ещё раз.")
        return
    api_ok = True
    try:
        title = channel_title(token["access_token"])
    except Exception as e:  # noqa: BLE001
        api_ok = False
        log.warning("channels.list не удался: %s", e)
        title = "YouTube"
    storage.save_user(chat_id, refresh_token, "", title)
    if api_ok:
        api.send_text(
            chat_id,
            f"✅ YouTube подключён: **{title}**\nТеперь доступны /subscriptions и /playlists.",
        )
    else:
        api.send_text(
            chat_id,
            "⚠️ Вход прошёл, но проверка доступа к YouTube API не удалась. "
            "Попробуй /subscriptions — если не сработает, я починю.",
        )


def cmd_disconnect(chat_id: str, args: str = ""):
    if storage.get_user(chat_id):
        storage.delete_user(chat_id)
        api.send_text(chat_id, "✅ Аккаунт отключён, токены удалены.")
    else:
        api.send_text(chat_id, "Аккаунт и не был подключён.")


def cmd_search(chat_id: str, query: str):
    query = query.strip()
    if not query:
        api.send_text(chat_id, "Напиши так: /search смешные коты")
        return
    try:
        results = yt.search(query, settings.SEARCH_RESULTS)
    except YouTubeError as e:
        api.send_text(chat_id, f"⚠️ {e}")
        return
    if not results:
        api.send_text(chat_id, "Ничего не нашлось 🤷 Попробуй другой запрос.")
        return

    lines = [f"🔎 Результаты по «{query}»:\n"]
    buttons = []
    for i, r in enumerate(results, 1):
        meta = []
        if r["duration"]:
            meta.append(r["duration"])
        if r["views"]:
            meta.append(f"{r['views']} просмотров")
        lines.append(
            f"**{i}. {r['title']}**\n"
            f"{r['channel']}" + (f" · {' · '.join(meta)}" if meta else "") + f"\n{r['url']}\n"
        )
        short = r["title"][:28] + ("…" if len(r["title"]) > 28 else "")
        buttons.append({"type": "callback", "text": f"▶ {short}", "payload": f"watch:{r['id']}"})
    # MAX: до 7 кнопок в ряду — режем по 2 для читаемости
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    kb = {"type": "inline_keyboard", "payload": {"buttons": rows}}
    api.send_message(chat_id, text="\n".join(lines), attachments=[kb])


def cmd_subscriptions(chat_id: str, args: str = ""):
    user = storage.get_user(chat_id)
    if not user:
        cmd_connect(chat_id)
        return
    try:
        subs = yt.list_subscriptions(user["refresh_token"])
    except Exception as e:
        api.send_text(chat_id, f"⚠️ Не удалось получить подписки: {e}")
        return
    if not subs:
        api.send_text(chat_id, "Подписок не нашлось.")
        return
    lines = ["📺 Твои подписки:\n"] + [
        f"• [{s['title']}]({s['channel_url']})" for s in subs[:50]
    ]
    api.send_text(chat_id, "\n".join(lines))


def cmd_playlists(chat_id: str, args: str = ""):
    user = storage.get_user(chat_id)
    if not user:
        cmd_connect(chat_id)
        return
    try:
        pls = yt.list_playlists(user["refresh_token"])
    except Exception as e:
        api.send_text(chat_id, f"⚠️ Не удалось получить плейлисты: {e}")
        return
    if not pls:
        api.send_text(chat_id, "Плейлистов не нашлось.")
        return
    lines = ["🎵 Твои плейлисты:\n"] + [f"• [{p['title']}]({p['url']})" for p in pls[:50]]
    api.send_text(chat_id, "\n".join(lines))


COMMANDS = {
    "start": cmd_start,
    "help": cmd_help,
    "connect": cmd_connect,
    "disconnect": cmd_disconnect,
    "search": cmd_search,
    "subscriptions": cmd_subscriptions,
    "playlists": cmd_playlists,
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
    cached = list(CACHE_DIR.glob(f"{video_id}.*"))
    if not (cached and time.time() - cached[0].stat().st_mtime <= CACHE_TTL):
        api.send_text(chat_id, "⬇️ Скачиваю видео (это может занять минуту-две)…")
        try:
            info = yt_dlp.YoutubeDL(ydl_options(str(target))).extract_info(
                f"https://www.youtube.com/watch?v={video_id}", download=True
            )
            path = Path(info.get("requested_downloads", [{}])[0].get("filepath", ""))
        except Exception as e:  # noqa: BLE001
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
        if cmd in COMMANDS:
            COMMANDS[cmd](chat_id, args)
        elif text:
            cmd_search(chat_id, text)  # текст без «/» = поиск
    elif ut == "message_callback":
        cb = update.get("callback") or {}
        payload = cb.get("payload") or ""
        msg = cb.get("message") or {}
        chat_id = str(((msg.get("recipient") or {}).get("chat_id")) or "")
        sender = (msg.get("sender") or {})
        user_id = sender.get("user_id") or sender.get("id")
        if not chat_id or not is_allowed(user_id):
            return
        if payload.startswith("watch:"):
            handle_watch(chat_id, payload.split(":", 1)[1])
    elif ut == "bot_started":
        chat_id = str(update.get("chat_id") or (update.get("user") or {}).get("id") or "")
        if chat_id:
            cmd_start(chat_id)


# ----------------------------------------------------------------------------
# Вебхук и OAuth callback
# ----------------------------------------------------------------------------
@app.post(settings.WEBHOOK_PATH)
async def webhook(request: Request):
    if settings.WEBHOOK_SECRET:
        if request.headers.get("X-Max-Bot-Api-Secret") != settings.WEBHOOK_SECRET:
            return JSONResponse({"error": "bad secret"}, status_code=403)
    try:
        update = await request.json()
        if not isinstance(update, dict):
            raise ValueError("update не словарь")
    except Exception:  # noqa: BLE001
        log.exception("Не удалось разобрать update")
        return {"ok": True}
    # MAX ждёт быстрый 2xx: обработку (включая долгие скачивания видео) — в фон.
    executor.submit(process_update, update)
    return {"ok": True}


@app.get("/oauth/callback")
def oauth_callback(request: Request):
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    if not code or not state:
        return HTMLResponse("<h3>Ошибка: нет code/state в запросе</h3>", status_code=400)
    chat_id = storage.pop_state(state)
    if not chat_id:
        return HTMLResponse(
            "<h3>Ссылка устарела</h3><p>Вернись в чат и нажми «Подключить YouTube» заново.</p>",
            status_code=400,
        )
    try:
        refresh_token, channel = exchange_code(code)
    except OAuthError as e:
        api.send_text(chat_id, f"⚠️ OAuth: {e}")
        return HTMLResponse(f"<h3>OAuth ошибка</h3><p>{e}</p>", status_code=400)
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
    return {"status": "ok", "mode": settings.MODE}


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
                process_update(upd)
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
        setup_webhook()
    else:
        threading.Thread(target=polling_loop, daemon=True).start()


# Для Render/Docker: PORT из окружения
if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(
        app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), log_level="info"
    )
