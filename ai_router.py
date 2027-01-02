"""Allowlisted intent routing; model output never selects code or HTTP endpoints."""

import re
from dataclasses import dataclass

from gemini_service import GeminiService

VIDEO_ID_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
VIDEO_URL_RE = re.compile(
    r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})"
)
ALLOWED_INTENTS = {
    "chat", "search_videos", "search_channels", "video_details", "recommendations",
    "recommend_channels",
    "subscriptions", "playlists", "help", "search_history", "settings",
    "clear_history", "toggle_context", "connect", "disconnect",
}


@dataclass(frozen=True)
class Route:
    intent: str
    query: str = ""
    video_id: str = ""
    order: str = "relevance"
    answer: str = ""


async def route_message(
    text: str,
    gemini: GeminiService | None = None,
    history: list[dict[str, str]] | None = None,
    last_video_id: str = "",
) -> Route:
    """Classify a message; output is reduced to fixed intents and validated fields."""
    message = (text or "").strip()
    if not message or len(message) > 4000:
        return Route("help")

    deterministic = _deterministic_route(message, last_video_id)
    if deterministic:
        return deterministic

    if gemini is not None:
        try:
            result = await gemini.classify(message, history or [])
            intent = result.get("intent", "chat")
            if intent not in ALLOWED_INTENTS:
                return Route("chat")
            video_id = _clean_video_id(result.get("video_id", "")) or last_video_id
            query = _clean_query(result.get("query", ""))
            if intent in {"search_videos", "search_channels", "recommendations", "recommend_channels"} and not query:
                query = message[:200]
            if intent == "video_details" and not video_id:
                return Route("chat")
            order = result.get("order")
            if order not in {"relevance", "date", "viewCount"}:
                order = "relevance"
            return Route(intent, query, video_id, order, result.get("answer", ""))
        except (RuntimeError, ValueError, TypeError):
            pass

    lowered = message.casefold()
    if any(word in lowered for word in ("видео", "ролик", "youtube", "ютуб", "канал", "найди", "поиск")):
        return Route("search_videos", _clean_query(message), order=_fallback_order(lowered))
    if gemini is None and not any(
        phrase in lowered
        for phrase in ("привет", "как дела", "поговори", "поболта", "спасибо", "добрый день")
    ):
        return Route("search_videos", _clean_query(message), order=_fallback_order(lowered))
    return Route("chat")


def _deterministic_route(text: str, last_video_id: str) -> Route | None:
    lowered = text.casefold()
    stripped = lowered.lstrip("/")
    simple_commands = {
        "help": "help", "start": "help", "menu": "help",
        "subscriptions": "subscriptions", "subs": "subscriptions",
        "playlists": "playlists", "pl": "playlists",
        "connect": "connect", "c": "connect",
        "disconnect": "disconnect", "off": "disconnect",
        "history": "search_history", "settings": "settings",
        "clear-history": "clear_history",
    }
    first = stripped.split(maxsplit=1)[0].split("@", 1)[0]
    if first in simple_commands and text.startswith("/"):
        return Route(simple_commands[first])
    if any(phrase in lowered for phrase in ("очисти историю", "удали историю", "сбросить историю")):
        return Route("clear_history")
    if any(phrase in lowered for phrase in ("отключи контекст", "выключи контекст", "включи контекст", "контекст диалога")):
        return Route("toggle_context")
    if "настройк" in lowered or "settings" in lowered:
        return Route("settings")
    if "подписк" in lowered:
        return Route("subscriptions")
    if "плейлист" in lowered:
        return Route("playlists")
    if any(x in lowered for x in ("помощь", "команды", "как пользоваться")):
        return Route("help")
    if "истори" in lowered and any(x in lowered for x in ("поиск", "запрос", "покажи", "моя")):
        return Route("search_history")
    video_id = _extract_video_id(text)
    detail_words = ("что это за видео", "расскажи о видео", "подробности видео", "информация о видео", "что за ролик")
    if video_id or any(word in lowered for word in detail_words):
        return Route("video_details", video_id=video_id or last_video_id) if video_id or last_video_id else Route("video_details")
    if "канал" in lowered and any(word in lowered for word in ("найди", "поиск", "покажи", "ищу", "про")):
        return Route("search_channels", _query_after_trigger(text, ("канал",)))
    if "канал" in lowered and any(word in lowered for word in ("посоветуй", "рекоменд", "интерес")):
        return Route("recommend_channels", _query_after_trigger(text, ("посоветуй", "рекомендации")))
    if any(word in lowered for word in ("посоветуй", "рекоменд", "интересные каналы", "что посмотреть")):
        query = _clean_query(_query_after_trigger(text, ("посоветуй", "рекомендации", "про")))
        return Route("recommendations", query or text[:200])
    if any(word in lowered for word in ("видео", "ролик")) and any(
        word in lowered for word in ("найди", "покажи", "ищу", "поиск", "новые", "новое", "популяр", "свежие")
    ):
        return Route(
            "search_videos",
            _query_after_trigger(text, ("видео", "ролик", "про")),
            order=_fallback_order(lowered),
        )
    return None


def _extract_video_id(text: str) -> str:
    match = VIDEO_URL_RE.search(text)
    if not match:
        match = VIDEO_ID_RE.search(text)
    return match.group(1) if match else ""


def _clean_video_id(value: str) -> str:
    result = (value or "").strip()
    return result if VIDEO_ID_RE.fullmatch(result) else ""


def _clean_query(value: str) -> str:
    return " ".join((value or "").split()).strip(" \t\r\n,:;—-?.!")[:200]


def _query_after_trigger(text: str, triggers: tuple[str, ...]) -> str:
    match = re.search(r"\bпро\s+(.+)$", text, flags=re.IGNORECASE)
    if match:
        return _clean_query(match.group(1))
    for trigger in triggers:
        match = re.search(
            rf"\b{re.escape(trigger)}\w*\s+(?:про\s+)?(.+)$",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            return _clean_query(match.group(1))
    return _clean_query(text)


def _fallback_order(lowered: str) -> str:
    if any(word in lowered for word in ("новые", "новое", "свежие", "последние")):
        return "date"
    if any(word in lowered for word in ("популяр", "просматриваем", "тренд")):
        return "viewCount"
    return "relevance"
