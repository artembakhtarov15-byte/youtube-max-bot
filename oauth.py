"""OAuth 2.0 для Google (YouTube): генерация ссылки авторизации и обмен кода на refresh_token."""
import logging

import httplib2
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from config import settings

log = logging.getLogger("oauth")

# Google требует явно перечислить redirect_uri в Cloud Console.
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"


class OAuthError(Exception):
    pass


def build_flow() -> Flow:
    if not (settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET):
        raise OAuthError("GOOGLE_OAUTH_CLIENT_ID/SECRET не заданы")
    if not settings.OAUTH_REDIRECT_URI:
        raise OAuthError(
            "OAUTH_REDIRECT_URI не задан (например https://<домен>/oauth/callback)"
        )
    client_config = {
        "web": {
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
        }
    }
    return Flow.from_client_config(
        client_config,
        scopes=[settings.OAUTH_SCOPE],
        redirect_uri=settings.OAUTH_REDIRECT_URI,
    )


def authorization_url(state: str) -> str:
    flow = build_flow()
    url, _ = flow.authorization_url(
        access_type="offline",          # нужен refresh_token
        prompt="consent",               # гарантированно получить refresh_token
        include_granted_scopes="true",
        state=state,
    )
    return url


def exchange_code(code: str) -> tuple[str, str]:
    """Обменивает код на refresh_token и возвращает (refresh_token, название канала)."""
    flow = build_flow()
    try:
        flow.fetch_token(code=code, timeout=15)
    except Exception as exc:
        log.warning("OAuth code exchange failed: %s", type(exc).__name__)
        raise OAuthError("Google не принял код авторизации. Попробуйте подключить аккаунт заново.") from exc
    creds = flow.credentials
    if not creds.refresh_token:
        raise OAuthError("Google не вернул refresh_token — попробуйте /connect заново")
    try:
        svc = build(
            "youtube",
            "v3",
            credentials=creds,
            http=httplib2.Http(timeout=15),
            cache_discovery=False,
        )
        resp = svc.channels().list(part="snippet", mine=True).execute(num_retries=1)
        items = resp.get("items", [])
        title = items[0].get("snippet", {}).get("title", "YouTube") if items else "YouTube"
    except Exception as exc:
        log.warning("OAuth channel lookup failed: %s", type(exc).__name__)
        raise OAuthError("Доступ получен, но проверить YouTube-канал не удалось.") from exc
    return creds.refresh_token, title
