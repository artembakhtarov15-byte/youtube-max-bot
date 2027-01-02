"""Official YouTube Data API v3 client."""

import logging
import os
import re
import threading
from functools import partial
from typing import Any

import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger("youtube")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


class YouTubeError(RuntimeError):
    """A safe, user-presentable YouTube API error."""


def parse_iso_duration(iso: str) -> str:
    """Convert an ISO 8601 YouTube duration such as PT1H2M3S to 1:02:03."""
    match = re.fullmatch(
        r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?",
        iso or "",
    )
    if not match or not any(match.groups()):
        return ""
    days, hours, minutes, seconds = (int(value or 0) for value in match.groups())
    total_hours = days * 24 + hours
    return f"{total_hours}:{minutes:02d}:{seconds:02d}" if total_hours else f"{minutes}:{seconds:02d}"


def human_count(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(value)


class YouTubeService:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self._search_services = threading.local()

    @staticmethod
    def _http() -> httplib2.Http:
        bundle = os.getenv("HTTPS_CA_BUNDLE")
        if bundle and os.path.isfile(bundle):
            return httplib2.Http(timeout=20, ca_certs=bundle)
        return httplib2.Http(timeout=20)

    @property
    def search_service(self):
        if not self.api_key:
            raise YouTubeError("YOUTUBE_API_KEY не настроен.")
        service = getattr(self._search_services, "service", None)
        if service is None:
            service = build(
                "youtube",
                "v3",
                developerKey=self.api_key,
                http=self._http(),
                cache_discovery=False,
            )
            self._search_services.service = service
        return service

    def user_credentials(self, refresh_token: str) -> Credentials:
        from config import settings

        if not settings.GOOGLE_OAUTH_CLIENT_ID or not settings.GOOGLE_OAUTH_CLIENT_SECRET:
            raise YouTubeError("OAuth Google не настроен. Добавьте credentials своего проекта.")
        credentials = Credentials(
            token=None,
            refresh_token=refresh_token,
            client_id=settings.GOOGLE_OAUTH_CLIENT_ID,
            client_secret=settings.GOOGLE_OAUTH_CLIENT_SECRET,
            token_uri="https://oauth2.googleapis.com/token",
            scopes=[settings.OAUTH_SCOPE],
        )
        try:
            credentials.refresh(partial(Request(), timeout=15))
        except Exception as exc:
            log.warning("OAuth refresh failed: %s", type(exc).__name__)
            raise YouTubeError("Не удалось обновить доступ. Подключите YouTube заново (/connect).") from exc
        return credentials

    def user_service(self, refresh_token: str):
        return build(
            "youtube",
            "v3",
            credentials=self.user_credentials(refresh_token),
            http=self._http(),
            cache_discovery=False,
        )

    @staticmethod
    def _safe_execute(request):
        try:
            return request.execute(num_retries=2)
        except HttpError as exc:
            status = getattr(exc.resp, "status", 0)
            log.warning("YouTube API returned HTTP %s", status)
            if status == 403:
                raise YouTubeError("YouTube API отказал в доступе или исчерпана квота.") from exc
            if status == 404:
                raise YouTubeError("Видео или канал не найдены.") from exc
            if status == 429 or status >= 500:
                raise YouTubeError("YouTube API временно недоступен. Попробуй позже.") from exc
            raise YouTubeError("Не удалось выполнить запрос к YouTube API.") from exc
        except (TimeoutError, OSError) as exc:
            raise YouTubeError("Нет связи с YouTube API. Попробуй позже.") from exc

    def search(
        self, query: str, limit: int = 5, order: str = "relevance"
    ) -> list[dict[str, Any]]:
        query = self._validate_query(query)
        if order not in {"relevance", "date", "viewCount"}:
            order = "relevance"
        response = self._safe_execute(
            self.search_service.search().list(
                q=query,
                part="snippet",
                type="video",
                order=order,
                maxResults=min(max(int(limit), 1), 10),
            )
        )
        items = response.get("items", [])
        video_ids = [
            item.get("id", {}).get("videoId")
            for item in items
            if item.get("id", {}).get("videoId")
        ]
        details = self._video_details(video_ids) if video_ids else {}
        results = []
        for item in items:
            video_id = item.get("id", {}).get("videoId")
            snippet = item.get("snippet", {})
            detail = details.get(video_id, {})
            results.append({
                "id": video_id,
                "title": snippet.get("title", ""),
                "description": snippet.get("description", ""),
                "channel": snippet.get("channelTitle", ""),
                "channel_id": snippet.get("channelId", ""),
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "duration": detail.get("duration", ""),
                "views": detail.get("views"),
            })
        return results

    def search_channels(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        query = self._validate_query(query)
        response = self._safe_execute(
            self.search_service.search().list(
                q=query, part="snippet", type="channel", maxResults=min(max(int(limit), 1), 10)
            )
        )
        results = []
        for item in response.get("items", []):
            channel_id = item.get("id", {}).get("channelId")
            snippet = item.get("snippet", {})
            if channel_id:
                results.append({
                    "id": channel_id,
                    "title": snippet.get("title", ""),
                    "description": snippet.get("description", ""),
                    "url": f"https://www.youtube.com/channel/{channel_id}",
                })
        return results

    def video_details(self, video_id: str) -> dict[str, Any]:
        if not VIDEO_ID_RE.fullmatch(video_id or ""):
            raise YouTubeError("Не удалось распознать ссылку или ID YouTube-видео.")
        response = self._safe_execute(
            self.search_service.videos().list(
                part="snippet,contentDetails,statistics", id=video_id
            )
        )
        items = response.get("items", [])
        if not items:
            raise YouTubeError("Видео не найдено или недоступно через YouTube API.")
        item = items[0]
        snippet = item.get("snippet", {})
        statistics = item.get("statistics", {})
        return {
            "id": video_id,
            "title": snippet.get("title", ""),
            "description": snippet.get("description", ""),
            "channel": snippet.get("channelTitle", ""),
            "channel_id": snippet.get("channelId", ""),
            "published_at": snippet.get("publishedAt", ""),
            "duration": parse_iso_duration(item.get("contentDetails", {}).get("duration", "")),
            "views": int(statistics["viewCount"]) if statistics.get("viewCount") else None,
            "url": f"https://www.youtube.com/watch?v={video_id}",
        }

    def _video_details(self, video_ids: list[str]) -> dict[str, dict[str, Any]]:
        try:
            response = self._safe_execute(
                self.search_service.videos().list(
                    part="contentDetails,statistics", id=",".join(video_ids)
                )
            )
        except YouTubeError:
            log.info("Supplemental video statistics unavailable")
            return {}
        details = {}
        for item in response.get("items", []):
            statistics = item.get("statistics", {})
            details[item["id"]] = {
                "duration": parse_iso_duration(
                    item.get("contentDetails", {}).get("duration", "")
                ),
                "views": int(statistics["viewCount"]) if statistics.get("viewCount") else None,
            }
        return details

    def list_subscriptions(self, refresh_token: str) -> list[dict[str, str]]:
        service = self.user_service(refresh_token)
        response = self._safe_execute(
            service.subscriptions().list(part="snippet", mine=True, maxResults=50)
        )
        results = []
        for item in response.get("items", []):
            snippet = item.get("snippet", {})
            channel_id = snippet.get("resourceId", {}).get("channelId")
            if channel_id:
                results.append({
                    "title": snippet.get("title", ""),
                    "channel_url": f"https://www.youtube.com/channel/{channel_id}",
                })
        return results

    def list_playlists(self, refresh_token: str) -> list[dict[str, str]]:
        service = self.user_service(refresh_token)
        response = self._safe_execute(
            service.playlists().list(part="snippet", mine=True, maxResults=50)
        )
        return [
            {
                "title": item.get("snippet", {}).get("title", ""),
                "url": f"https://www.youtube.com/playlist?list={item['id']}",
            }
            for item in response.get("items", [])
            if item.get("id")
        ]

    @staticmethod
    def _validate_query(query: str) -> str:
        cleaned = (query or "").strip()
        if not cleaned or len(cleaned) > 200 or any(ord(char) < 32 for char in cleaned):
            raise YouTubeError("Запрос должен содержать от 1 до 200 обычных символов.")
        return cleaned
