"""HTTP client for the documented MAX Bot API endpoints used by this bot."""
import logging
import threading
import time
from typing import Any

import requests

log = logging.getLogger("max_api")


class MaxApiError(Exception):
    def __init__(self, code: str, message: str, status: int):
        super().__init__(f"{code}: {message} (http {status})")
        self.code = code
        self.message = message
        self.status = status


class _ChatSendState:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_send = 0.0
        self.users = 0


class MaxApi:
    def __init__(self, token: str, base_url: str = "https://platform-api2.max.ru"):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.token = token
        self._chat_send_states: dict[str, _ChatSendState] = {}
        self._chat_lock_guard = threading.Lock()
        self.session.headers.update({"Accept": "application/json"})
        if token:
            self.session.headers["Authorization"] = token

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if not self.token:
            raise MaxApiError("configuration.error", "MAX_BOT_TOKEN не настроен", 503)
        try:
            resp = self.session.request(
                method,
                f"{self.base}{path}",
                params=params,
                json=json_body,
                timeout=kwargs.pop("timeout", 20),
                **kwargs,
            )
        except requests.exceptions.SSLError as exc:
            log.error("MAX API TLS verification failed")
            raise MaxApiError("tls.error", "Не удалось проверить TLS-сертификат MAX API", 0) from exc
        except requests.RequestException as exc:
            log.warning("MAX API request failed: %s", type(exc).__name__)
            raise MaxApiError("network.error", "MAX API временно недоступен", 0) from exc
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if resp.status_code >= 400 or data.get("success") is False:
            code = data.get("code", "http.error")
            message = data.get("message") or "Запрос отклонён MAX API"
            raise MaxApiError(str(code)[:100], str(message)[:300], resp.status_code)
        return data

    # --- Инфо о боте ---
    def get_me(self) -> dict[str, Any]:
        return self._request("GET", "/me")

    # --- Отправка сообщений ---
    def send_message(
        self,
        chat_id: Any,
        text: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        fmt: str = "markdown",
    ) -> dict[str, Any]:
        self._wait_for_chat(chat_id)
        body: dict[str, Any] = {}
        if text:
            body["text"] = text[:4000]
            body["format"] = fmt
        if attachments:
            body["attachments"] = attachments
        if not body:
            raise ValueError("Пустое сообщение: нет текста и вложений")
        return self._request("POST", "/messages", params={"chat_id": chat_id}, json_body=body)

    def _wait_for_chat(self, chat_id: Any) -> None:
        key = str(chat_id)
        with self._chat_lock_guard:
            state = self._chat_send_states.setdefault(key, _ChatSendState())
            state.users += 1
        try:
            with state.lock:
                delay = 0.5 - (time.monotonic() - state.last_send)
                if delay > 0:
                    time.sleep(delay)
                state.last_send = time.monotonic()
        finally:
            with self._chat_lock_guard:
                state.users -= 1
                if len(self._chat_send_states) > 5000:
                    now = time.monotonic()
                    self._chat_send_states = {
                        chat: item
                        for chat, item in self._chat_send_states.items()
                        if item.users or item.lock.locked() or now - item.last_send < 300
                    }

    def send_text(self, chat_id: Any, text: str, fmt: str = "markdown") -> dict[str, Any]:
        return self.send_message(chat_id, text=text, fmt=fmt)

    def send_link_keyboard(
        self, chat_id: Any, text: str, buttons: list[dict[str, str]], fmt: str = "markdown"
    ) -> dict[str, Any]:
        """Кнопки: [{"type": "link", "text": "...", "url": "..."}] или callback {"payload": "..."}"""
        return self.send_keyboard(chat_id, text, [buttons], fmt)

    def send_keyboard(
        self, chat_id: Any, text: str, rows: list[list[dict[str, Any]]], fmt: str = "markdown"
    ) -> dict[str, Any]:
        kb = {"type": "inline_keyboard", "payload": {"buttons": rows}}
        return self.send_message(chat_id, text=text, attachments=[kb], fmt=fmt)

    # --- Вебхук ---
    def subscribe_webhook(self, url: str, update_types: list[str], secret: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {"url": url, "update_types": update_types}
        if secret:
            payload["secret"] = secret
        return self._request("POST", "/subscriptions", json_body=payload)

    def get_subscriptions(self) -> dict[str, Any]:
        return self._request("GET", "/subscriptions")

    def delete_subscription(self, url: str) -> dict[str, Any]:
        return self._request("DELETE", "/subscriptions", params={"url": url})

    # --- Long polling ---
    def get_updates(
        self,
        marker: int | None = None,
        timeout: int = 30,
        types: list[str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"timeout": timeout, "limit": 100}
        if marker is not None:
            params["marker"] = marker
        if types:
            params["types"] = ",".join(types)
        return self._request("GET", "/updates", params=params)
