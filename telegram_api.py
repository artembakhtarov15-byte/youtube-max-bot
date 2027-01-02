"""Telegram Bot API adapter and Telegram-to-core update normalization."""

import re
import threading
import time
from typing import Any

import requests

from max_api import MaxApiError

TELEGRAM_CHAT_PREFIX = "telegram:"
_MARKDOWN_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+.!|>])")


class _ChatSendState:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_send: float | None = None
        self.users = 0


class TelegramApiError(MaxApiError):
    def __init__(self, status: int):
        super().__init__("telegram.api_error", "Telegram Bot API request failed", status)


class TelegramApi:
    def __init__(self, token: str):
        self.token = token
        self.session = requests.Session()
        self._send_states: dict[str, _ChatSendState] = {}
        self._send_states_lock = threading.Lock()

    def _request(self, method: str, payload: dict[str, Any]) -> Any:
        if not self.token:
            raise TelegramApiError(503)
        try:
            response = self.session.post(
                f"https://api.telegram.org/bot{self.token}/{method}",
                json=payload,
                timeout=15,
            )
        except requests.RequestException as exc:
            raise TelegramApiError(0) from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise TelegramApiError(response.status_code) from exc
        if response.status_code >= 400 or not isinstance(data, dict) or not data.get("ok"):
            raise TelegramApiError(response.status_code)
        return data.get("result")

    def send_text(self, chat_id: Any, text: str, fmt: str = "markdown") -> Any:
        self._wait_for_chat(chat_id)
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4000] if fmt == "html" else self._plain_text(text)[:4000],
        }
        if fmt == "html":
            payload["parse_mode"] = "HTML"
        return self._request("sendMessage", payload)

    def send_keyboard(
        self, chat_id: Any, text: str, rows: list[list[dict[str, Any]]], fmt: str = "markdown"
    ) -> Any:
        self._wait_for_chat(chat_id)
        markup_rows: list[list[dict[str, str]]] = []
        for row in rows:
            markup_row = []
            for button in row:
                item = {"text": self._plain_text(str(button.get("text", "")))[:64]}
                if button.get("type") == "callback":
                    payload = str(button.get("payload", ""))
                    if len(payload.encode("utf-8")) > 64:
                        raise ValueError("Telegram callback_data must be at most 64 bytes")
                    item["callback_data"] = payload
                elif button.get("type") == "link":
                    item["url"] = str(button.get("url", ""))
                else:
                    raise ValueError("Unsupported Telegram inline button type")
                markup_row.append(item)
            if markup_row:
                markup_rows.append(markup_row)
        return self._request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text[:4000] if fmt == "html" else self._plain_text(text)[:4000],
                **({"parse_mode": "HTML"} if fmt == "html" else {}),
                "reply_markup": {"inline_keyboard": markup_rows},
            },
        )

    def send_link_keyboard(
        self, chat_id: Any, text: str, buttons: list[dict[str, str]], fmt: str = "markdown"
    ) -> Any:
        return self.send_keyboard(chat_id, text, [buttons], fmt)

    def answer_callback_query(self, callback_query_id: str) -> Any:
        return self._request("answerCallbackQuery", {"callback_query_id": callback_query_id})

    def _wait_for_chat(self, chat_id: Any) -> None:
        key = str(chat_id)
        with self._send_states_lock:
            state = self._send_states.setdefault(key, _ChatSendState())
            state.users += 1
        try:
            with state.lock:
                now = time.monotonic()
                delay = 1.0 - (now - state.last_send) if state.last_send is not None else 0
                if delay > 0:
                    time.sleep(delay)
                state.last_send = time.monotonic()
        finally:
            with self._send_states_lock:
                state.users -= 1
                if len(self._send_states) > 5000:
                    now = time.monotonic()
                    self._send_states = {
                        chat: item
                        for chat, item in self._send_states.items()
                        if (
                            item.users
                            or item.lock.locked()
                            or item.last_send is None
                            or now - item.last_send < 300
                        )
                    }

    def set_webhook(self, url: str, secret_token: str) -> Any:
        return self._request(
            "setWebhook",
            {"url": url, "secret_token": secret_token, "allowed_updates": ["message", "callback_query"]},
        )

    @staticmethod
    def _plain_text(text: str) -> str:
        return _MARKDOWN_ESCAPE.sub(r"\1", text.replace("**", ""))


class PlatformApi:
    """Route outbound chat operations by the namespaced chat ID."""

    def __init__(self, max_api: Any, telegram_api: TelegramApi):
        self.max_api = max_api
        self.telegram_api = telegram_api

    @staticmethod
    def _telegram_chat(chat_id: Any) -> tuple[bool, Any]:
        value = str(chat_id)
        if value.startswith(TELEGRAM_CHAT_PREFIX):
            return True, value[len(TELEGRAM_CHAT_PREFIX):]
        return False, chat_id

    def _for_chat(self, chat_id: Any) -> tuple[Any, Any]:
        is_telegram, actual_chat_id = self._telegram_chat(chat_id)
        return (self.telegram_api if is_telegram else self.max_api), actual_chat_id

    def send_text(self, chat_id: Any, text: str, fmt: str = "markdown") -> Any:
        client, actual_chat_id = self._for_chat(chat_id)
        return client.send_text(actual_chat_id, text, fmt)

    def send_keyboard(
        self, chat_id: Any, text: str, rows: list[list[dict[str, Any]]], fmt: str = "markdown"
    ) -> Any:
        client, actual_chat_id = self._for_chat(chat_id)
        return client.send_keyboard(actual_chat_id, text, rows, fmt)

    def send_link_keyboard(
        self, chat_id: Any, text: str, buttons: list[dict[str, str]], fmt: str = "markdown"
    ) -> Any:
        client, actual_chat_id = self._for_chat(chat_id)
        return client.send_link_keyboard(actual_chat_id, text, buttons, fmt)

    def answer_callback_query(self, chat_id: Any, callback_query_id: str) -> Any:
        client, _ = self._for_chat(chat_id)
        if isinstance(client, TelegramApi):
            return client.answer_callback_query(callback_query_id)
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.max_api, name)


def normalize_telegram_update(update: dict[str, Any]) -> dict[str, Any] | None:
    """Convert supported private Telegram updates to the existing bot event shape."""
    event_id = update.get("update_id")
    if not isinstance(event_id, int) or isinstance(event_id, bool):
        return None
    message = update.get("message")
    if isinstance(message, dict):
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        user_id = sender.get("id")
        if not isinstance(chat_id, (int, str)) or not isinstance(user_id, (int, str)):
            return None
        text = message.get("text")
        if not isinstance(text, str):
            return None
        return {
            "event_id": f"telegram:{event_id}",
            "update_type": "message_created",
            "message": {
                "recipient": {
                    "chat_id": f"{TELEGRAM_CHAT_PREFIX}{chat_id}",
                    "chat_type": "private" if chat.get("type") == "private" else "group",
                },
                "sender": {"user_id": f"{TELEGRAM_CHAT_PREFIX}{user_id}"},
                "body": {"text": text},
            },
        }

    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        sender = callback.get("from") or {}
        chat_id = chat.get("id")
        user_id = sender.get("id")
        payload = callback.get("data")
        callback_id = callback.get("id")
        if (
            not isinstance(chat_id, (int, str))
            or not isinstance(user_id, (int, str))
            or not isinstance(payload, str)
            or not isinstance(callback_id, str)
            or not callback_id
        ):
            return None
        return {
            "event_id": f"telegram:{event_id}",
            "update_type": "message_callback",
            "callback": {
                "callback_id": callback_id,
                "payload": payload,
                "user": {"user_id": f"{TELEGRAM_CHAT_PREFIX}{user_id}"},
                "message": {
                    "recipient": {
                        "chat_id": f"{TELEGRAM_CHAT_PREFIX}{chat_id}",
                        "chat_type": "private" if chat.get("type") == "private" else "group",
                    },
                },
            },
        }
    return None
