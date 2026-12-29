"""OAuth 2.0 Device Flow (RFC 8628) для YouTube.

Бот показывает пользователю короткий код, тот вводит его на
https://www.google.com/device — и бот получает refresh-токен. Это тот же
механизм, который использует официальное приложение YouTube на телевизорах
(youtube.com/tv) и который реализован в yt-dlp (релиз 2024.10.22).

Идентификаторы ниже — публичные, общедоступные данные клиентского
приложения YouTube TV (не секреты пользователя). Пользователь всегда сам
подтверждает доступ на странице Google.
"""
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Dict

log = logging.getLogger("device_oauth")

# Публичные идентификаторы клиента YouTube TV (youtube.com/tv).
DEVICE_CLIENT_ID = "861556708454-d6dlm3lh05idd8npek18k6be8ba3oc68.apps.googleusercontent.com"
DEVICE_CLIENT_SECRET = "SboVhoG9s0rNafixCSGGKXAT"

DEVICE_CODE_ENDPOINT = "https://oauth2.googleapis.com/device/code"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"

# Полный скоуп YouTube: TV-клиент принимает только его (youtube.readonly
# для device flow отклоняется с restricted_client). Бот читает им только
# подписки и плейлисты.
SCOPE = "https://www.googleapis.com/auth/youtube"

_UA = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120 Mobile Safari/537.36"
)


class DeviceOAuthError(Exception):
    pass


def _post_json(url: str, payload: Dict[str, Any], timeout: int = 30) -> tuple:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": _UA},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": f"http_{e.code}", "raw": raw[:200]}
    except Exception as e:  # noqa: BLE001
        raise DeviceOAuthError(f"Сеть недоступна: {type(e).__name__}: {e}") from e


def start_device_flow() -> Dict[str, Any]:
    """Шаг 1: просим у Google код устройства.

    Возвращает {device_code, user_code, verification_url, interval, expires_in}.
    """
    status, resp = _post_json(
        DEVICE_CODE_ENDPOINT,
        {"client_id": DEVICE_CLIENT_ID, "scope": SCOPE},
    )
    if status != 200 or "device_code" not in resp:
        err = resp.get("error", status)
        log.warning("device/code отклонён: %s", err)
        raise DeviceOAuthError(f"Google не выдал код устройства ({err})")
    return {
        "device_code": resp["device_code"],
        "user_code": resp["user_code"],
        "verification_url": resp.get("verification_url", "https://www.google.com/device"),
        "interval": int(resp.get("interval", 5)),
        "expires_in": int(resp.get("expires_in", 1800)),
    }


def exchange_device_token(
    device_code: str,
    interval: int = 5,
    expires_in: int = 1800,
    max_wait: int = 900,
) -> Dict[str, Any]:
    """Шаг 2: блокирующий опрос токена, пока пользователь не подтвердит вход.

    Обрабатывает authorization_pending / slow_down / expired_token / access_denied.
    """
    deadline = time.time() + min(expires_in, max_wait)
    interval = max(int(interval), 5)
    while time.time() < deadline:
        time.sleep(interval)
        status, resp = _post_json(
            TOKEN_ENDPOINT,
            {
                "client_id": DEVICE_CLIENT_ID,
                "client_secret": DEVICE_CLIENT_SECRET,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
        if status == 200 and "access_token" in resp:
            return resp
        err = resp.get("error", "")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err == "expired_token":
            raise DeviceOAuthError("Время на подтверждение истекло — попробуй /connect ещё раз")
        if err == "access_denied":
            raise DeviceOAuthError("Доступ не был разрешён")
        raise DeviceOAuthError(f"OAuth ошибка: {err or status}")
    raise DeviceOAuthError("Ожидание подтверждения прервано по таймауту")


def refresh_access_token(refresh_token: str) -> Dict[str, Any]:
    """Обновляет access_token по refresh-токену."""
    status, resp = _post_json(
        TOKEN_ENDPOINT,
        {
            "client_id": DEVICE_CLIENT_ID,
            "client_secret": DEVICE_CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    if status != 200 or "access_token" not in resp:
        err = resp.get("error", status)
        log.warning("refresh_token grant не удался: %s", err)
        raise DeviceOAuthError(
            "Токен отозван или устарел — подключи аккаунт заново (/connect)"
            if err == "invalid_grant"
            else f"Не удалось обновить токен ({err})"
        )
    return resp


def channel_title(access_token: str) -> str:
    """Название канала текущего аккаунта (проверка, что токен рабочий)."""
    req = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        headers={"Authorization": f"Bearer {access_token}", "User-Agent": _UA},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    items = data.get("items", [])
    if not items:
        return "YouTube"
    return (items[0].get("snippet", {}).get("title") or "YouTube")
