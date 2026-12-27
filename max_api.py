"""Клиент MAX Bot API (https://dev.max.ru/docs-api).

Особенности официального API:
- база https://platform-api2.max.ru, токен в заголовке Authorization (без Bearer);
- вебхук регистрируется через POST /subscriptions (только HTTPS:443);
- видео: POST /uploads?type=video -> {url, token}; файл POST-ом на url (multipart,
  поле data); сообщение с вложением {"type": "video", "payload": {"token": ...}};
- после загрузки серверу нужно время на обработку: возможна ошибка
  attachment.not.ready — ретраим с нарастающей паузой;
- лимиты: 30 rps на бота, 2 сообщения/сек в один чат, видео до 250 МБ.
"""
import logging
import os
import time
from typing import Any, Dict, List, Optional

import requests

log = logging.getLogger("max_api")


class MaxApiError(Exception):
    def __init__(self, code: str, message: str, status: int):
        super().__init__(f"{code}: {message} (http {status})")
        self.code = code
        self.message = message
        self.status = status


class MaxApi:
    FALLBACK_BASE = "https://botapi.max.ru"

    def __init__(self, token: str, base_url: str = "https://platform-api2.max.ru"):
        if not token:
            raise RuntimeError("MAX_BOT_TOKEN не задан")
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": token,
            "Accept": "application/json",
        })

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        # Заметка о сертификате Минцифры: certifi-бандл requests не содержит
        # русского корневого сертификата. Порядок восстановления:
        # 1) системный CA-бандл (/etc/ssl/certs/ca-certificates.crt),
        # 2) резервный домен botapi.max.ru.
        system_bundle = "/etc/ssl/certs/ca-certificates.crt"
        for attempt in range(3):
            try:
                resp = self.session.request(
                    method, f"{self.base}{path}", params=params, json=json_body, timeout=60, **kwargs
                )
                break
            except requests.exceptions.SSLError as e:
                if attempt == 0 and os.path.exists(system_bundle) and self.session.verify is True:
                    log.warning("SSL: пробую системный CA-бандл %s", system_bundle)
                    self.session.verify = system_bundle
                    continue
                if attempt == 1 and self.base != self.FALLBACK_BASE:
                    log.warning(
                        "SSL-ошибка на %s — переключаюсь на резервный домен %s",
                        self.base, self.FALLBACK_BASE,
                    )
                    self.base = self.FALLBACK_BASE
                    continue
                raise
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400 or data.get("success") is False:
            code = data.get("code", "http.error")
            raise MaxApiError(code, data.get("message", resp.text[:300]), resp.status_code)
        return data

    # --- Инфо о боте ---
    def get_me(self) -> Dict[str, Any]:
        return self._request("GET", "/me")

    # --- Отправка сообщений ---
    def send_message(
        self,
        chat_id: Any,
        text: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        fmt: str = "markdown",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if text:
            body["text"] = text[:4000]
            body["format"] = fmt
        if attachments:
            body["attachments"] = attachments
        if not body:
            raise ValueError("Пустое сообщение: нет текста и вложений")
        return self._request("POST", "/messages", params={"chat_id": chat_id}, json_body=body)

    def send_text(self, chat_id: Any, text: str, fmt: str = "markdown") -> Dict[str, Any]:
        return self.send_message(chat_id, text=text, fmt=fmt)

    def send_link_keyboard(
        self, chat_id: Any, text: str, buttons: List[Dict[str, str]], fmt: str = "markdown"
    ) -> Dict[str, Any]:
        """Кнопки: [{"type": "link", "text": "...", "url": "..."}] или callback {"payload": "..."}"""
        kb = {"type": "inline_keyboard", "payload": {"buttons": [buttons]}}
        return self.send_message(chat_id, text=text, attachments=[kb], fmt=fmt)

    # --- Вебхук ---
    def subscribe_webhook(self, url: str, update_types: List[str], secret: str = "") -> Dict[str, Any]:
        payload: Dict[str, Any] = {"url": url, "update_types": update_types}
        if secret:
            payload["secret"] = secret
        return self._request("POST", "/subscriptions", json_body=payload)

    def get_subscriptions(self) -> Dict[str, Any]:
        return self._request("GET", "/subscriptions")

    def delete_subscription(self, url: str) -> Dict[str, Any]:
        return self._request("DELETE", "/subscriptions", params={"url": url})

    # --- Long polling ---
    def get_updates(
        self,
        marker: Optional[int] = None,
        timeout: int = 30,
        types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"timeout": timeout, "limit": 100}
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
        last_err: Optional[MaxApiError] = None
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
