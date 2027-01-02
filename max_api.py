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
_RUSSIAN_CA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ca", "russian_ca.pem")


def _combined_ca_bundle() -> str | None:
    """certifi не знает корни Минцифры; склеиваем certifi с ними в один файл."""
    try:
        import tempfile

        import certifi

        if not os.path.isfile(_RUSSIAN_CA_PATH):
            return None
        out_dir = os.path.join(tempfile.gettempdir(), "max-bot-ca")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "combined-ca.pem")
        with open(out_path, "w") as dst:
            with open(certifi.where()) as src_f:
                dst.write(src_f.read())
            with open(_RUSSIAN_CA_PATH) as extra_f:
                dst.write(extra_f.read())
        return out_path
    except Exception:  # noqa: BLE001
        return None


BUNDLED_CA = _combined_ca_bundle()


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

    FALLBACK_BASE = "https://botapi.max.ru"

    def _send_with_tls_fallback(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
        timeout: float,
        extra: dict[str, Any],
    ) -> requests.Response:
        # Сертификаты *.max.ru выпущены корнем Минцифры («Russian Trusted Root CA»),
        # которого нет в certifi. Порядок восстановления без отключения проверки TLS:
        # 1) усиленный бандл из репозитория (certifi + корни Минцифры),
        # 2) системный CA-бандл, 3) резервный домен botapi.max.ru.
        last_exc: requests.exceptions.SSLError | None = None
        try:
            return self.session.request(
                method,
                f"{self.base}{path}",
                params=params,
                json=json_body,
                timeout=timeout,
                **extra,
            )
        except requests.exceptions.SSLError as first_exc:
            last_exc = first_exc
        for verify in (BUNDLED_CA, SYSTEM_CA_BUNDLE):
            if not verify:
                continue
            log.warning("TLS check failed with default bundle, retrying with CA store %s", verify)
            try:
                return self.session.request(
                    method,
                    f"{self.base}{path}",
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    verify=verify,
                    **extra,
                )
            except requests.exceptions.SSLError as exc:
                last_exc = exc
        if self.base != self.FALLBACK_BASE:
            log.warning(
                "TLS-ошибка на %s — переключаюсь на резервный домен %s",
                self.base, self.FALLBACK_BASE,
            )
            self.base = self.FALLBACK_BASE
            return self.session.request(
                method,
                f"{self.base}{path}",
                params=params,
                json=json_body,
                timeout=timeout,
                **extra,
            )
        raise last_exc if last_exc else requests.exceptions.SSLError("TLS verification failed")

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
            resp = self._send_with_tls_fallback(method, path, params, json_body, timeout, kwargs)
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
            files = {"data": (filename, fh, "video/mp4")}
            try:
                resp = self.session.post(upload_url, files=files, timeout=1200)
            except requests.exceptions.SSLError:
                resp = None
                for verify in (BUNDLED_CA, SYSTEM_CA_BUNDLE):
                    if not verify:
                        continue
                    log.warning(
                        "TLS check failed with default bundle, retrying upload with CA store %s", verify
                    )
                    try:
                        resp = self.session.post(upload_url, files=files, timeout=1200, verify=verify)
                        break
                    except requests.exceptions.SSLError:
                        continue
            if resp is None:
                raise requests.exceptions.SSLError("TLS verification failed for upload")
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
