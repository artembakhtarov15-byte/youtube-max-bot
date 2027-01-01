"""YouTube Data API v3: поиск по серверному ключу + действия от имени пользователя (OAuth)."""
import logging
import os
from typing import Any, Dict, List, Optional

import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger("youtube")


class YouTubeError(Exception):
    pass


def parse_iso_duration(iso: str) -> str:
    """PT1H2M3S -> '1:02:03'"""
    import re

    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso or "")
    if not m:
        return ""
    h, mm, s = (int(x) if x else 0 for x in m.groups())
    return f"{h}:{mm:02d}:{s:02d}" if h else f"{mm}:{s:02d}"


def human_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


class YouTubeService:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self._search_service = None

    @staticmethod
    def _http():
        """httplib2 с системным CA-бандлом, если задан HTTPS_CA_BUNDLE.

        Нужен там, где HTTPS перехватывается прокси с собственным корневым
        сертификатом (certifi его не знает).
        """
        bundle = os.getenv("HTTPS_CA_BUNDLE")
        if bundle and os.path.exists(bundle):
            return httplib2.Http(ca_certs=bundle)
        return None

    @property
    def search_service(self):
        if not self.api_key:
            raise YouTubeError("YOUTUBE_API_KEY не задан")
        if self._search_service is None:
            self._search_service = build(
                "youtube", "v3", developerKey=self.api_key,
                http=self._http(), cache_discovery=False,
            )
        return self._search_service

    def user_credentials(self, refresh_token: str) -> Credentials:
        from config import settings

        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            client_id=settings.GOOGLE_OAUTH_CLIENT_ID,
            client_secret=settings.GOOGLE_OAUTH_CLIENT_SECRET,
            token_uri="https://oauth2.googleapis.com/token",
            scopes=[settings.OAUTH_SCOPE],
        )
        creds.refresh(Request())
        return creds

    def user_service(self, refresh_token: str):
        return build("youtube", "v3", credentials=self.user_credentials(refresh_token), http=self._http())

    # --- Публичные методы (по серверному ключу) ---
    def search(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        try:
            resp = (
                self.search_service.search()
                .list(q=query, part="snippet", type="video", maxResults=min(max(limit, 1), 10))
                .execute()
            )
        except HttpError as e:
            reason = ""
            try:
                reason = e.resp.reason or ""
                detail = e.content.decode("utf-8", "ignore")[:200] if e.content else ""
                reason = f"{reason} {detail}"
            except Exception:
                pass
            raise YouTubeError(f"Ошибка YouTube API ({e.resp.status}): {reason}") from e

        items = resp.get("items", [])
        if not items:
            return []
        video_ids = [i["id"]["videoId"] for i in items]
        details = self._video_details(video_ids)
        results: List[Dict[str, Any]] = []
        for item in items:
            vid = item["id"]["videoId"]
            sn = item["snippet"]
            d = details.get(vid, {})
            results.append(
                {
                    "id": vid,
                    "title": sn.get("title", ""),
                    "channel": sn.get("channelTitle", ""),
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "duration": d.get("duration", ""),
                    "views": d.get("views", 0),
                }
            )
        return results

    def _video_details(self, video_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        try:
            resp = (
                self.search_service.videos()
                .list(part="contentDetails,statistics", id=",".join(video_ids))
                .execute()
            )
            for item in resp.get("items", []):
                st = item.get("statistics", {})
                out[item["id"]] = {
                    "duration": parse_iso_duration(
                        item.get("contentDetails", {}).get("duration", "")
                    ),
                    "views": int(st.get("viewCount", 0) or 0),
                }
        except HttpError as e:
            log.warning("videos.list не удался: %s", e.resp.status)
        return out

    # --- Методы от имени пользователя (OAuth) ---
    def list_subscriptions(self, refresh_token: str) -> List[Dict[str, Any]]:
        svc = self.user_service(refresh_token)
        resp = (
            svc.subscriptions()
            .list(part="snippet", mine=True, maxResults=50)
            .execute()
        )
        out = []
        for item in resp.get("items", []):
            sn = item["snippet"]
            out.append(
                {
                    "title": sn.get("title", ""),
                    "channel_url": f"https://www.youtube.com/channel/{sn['resourceId']['channelId']}",
                }
            )
        return out

    def list_playlists(self, refresh_token: str) -> List[Dict[str, Any]]:
        svc = self.user_service(refresh_token)
        resp = svc.playlists().list(part="snippet", mine=True, maxResults=50).execute()
        out = []
        for item in resp.get("items", []):
            sn = item["snippet"]
            out.append(
                {
                    "title": sn.get("title", ""),
                    "url": f"https://www.youtube.com/playlist?list={item['id']}",
                }
            )
        return out
