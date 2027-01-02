"""HTTP client for the documented MAX Bot API endpoints used by this bot."""
import logging
import os
import threading
import time
from typing import Any

import requests

log = logging.getLogger("max_api")

_SYSTEM_CA_CANDIDATES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
)
SYSTEM_CA_BUNDLE = next((p for p in _SYSTEM_CA_CANDIDATES if os.path.isfile(p)), None)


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

    def _send_with_tls_fallback(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
        timeout: float,
        extra: dict[str, Any],
    ) -> requests.Response:
        # certifi не всегда знает корневой сертификат MAX API. При ошибке проверки
        # повторяем запрос с ПОЛНЫМ системным хранилищем сертификатов.
        # Проверка TLS никогда не отключается полностью.
        try:
            return self.session.request(
                method,
                url,
                params=params,
                json=json_body,
                timeout=timeout,
                **extra,
            )
        except requests.exceptions.SSLError as first_exc:
            if not SYSTEM_CA_BUNDLE:
                raise
            log.warning("TLS check failed with default bundle, retrying with system CA store")
            try:
                return self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    verify=SYSTEM_CA_BUNDLE,
                    **extra,
                )
            except requests.exceptions.SSLError as second_exc:
                raise second_exc from first_exc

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
        timeout = kwargs.pop("timeout", 20)
        try:
            resp = self._send_with_tls_fallback(method, f"{self.base}{path}", params, json_body, timeout, kwargs)
        except requests.exceptions.SSLError as exc:
            log.error("MAX API TLS verification failed: %s", exc)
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

    # --- Загрузка медиа ---
    def upload_video(self, file_path: str) -> str:
        """Загружает видео, возвращает токен для вложения в сообщение."""
        meta = self._request("POST", "/uploads", params={"type": "video"})
        upload_url, token = meta.get("url"), meta.get("token")
        if not upload_url or not token:
            raise MaxApiError("uploads.failed", f"Нет url/token в ответе: {meta}", 0)
        filename = os.path.basename(file_path)
        with open(file_path, "rb") as fh:
            resp = self.session.post(
                upload_url, files={"data": (filename, fh, "video/mp4")}, timeout=1200
            )
        if resp.status_code >= 400:
            raise MaxApiError("upload.post.failed", resp.text[:300], resp.status_code)
        return token

    def send_video_with_retry(self, chat_id: Any, token: str, caption: str = "", retries: int = 4):
        """Отправка видео с обработкой attachment.not.ready (сервер обрабатывает файл)."""
        delay = 2.0
        last_err: MaxApiError | None = None
        for attempt in range(max(1, retries)):
            try:
                return self.send_message(
                    chat_id,
                    text=caption or None,
                    attachments=[{"type": "video", "payload": {"token": token}}],
                )
            except MaxApiError as e:
                if e.code != "attachment.not.ready":
                    raise
                last_err = e
                log.warning("Вложение ещё не готово, попытка %s, ждём %.0fs", attempt + 1, delay)
                time.sleep(delay)
                delay = min(delay * 2, 30)
        raise last_err or MaxApiError("attachment.not.ready", "Файл не обработан", 0)
