import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import youtube_service
from youtube_service import YouTubeError, YouTubeService, parse_iso_duration


class FakeRequest:
    def __init__(self, response):
        self.response = response

    def execute(self, **kwargs):
        return self.response


class FakeResource:
    def __init__(self, response):
        self.response = response
        self.params = None

    def list(self, **kwargs):
        self.params = kwargs
        return FakeRequest(self.response)


def test_search_video_details_and_channel_search():
    service = YouTubeService("key")
    search = FakeResource({
        "items": [{
            "id": {"videoId": "abcdefghijk"},
            "snippet": {"title": "Python", "channelTitle": "Channel", "channelId": "channel-id"},
        }]
    })
    video_details = FakeResource({
        "items": [{
            "id": "abcdefghijk",
            "contentDetails": {"duration": "PT1H2M3S"},
            "statistics": {"viewCount": "1200"},
        }]
    })
    channels = FakeResource({
        "items": [{
            "id": {"channelId": "channel-id"},
            "snippet": {"title": "Electronics", "description": "About"},
        }]
    })
    service._search_services.service = SimpleNamespace(search=lambda: search, videos=lambda: video_details)

    # The service discovery object exposes a resource factory for both searches.
    video = service.search("python", 5)
    assert video[0]["duration"] == "1:02:03"
    assert video[0]["views"] == 1200
    assert search.params["maxResults"] == 5

    service._search_services.service.search = lambda: channels
    result = service.search_channels("electronics")
    assert result[0]["url"] == "https://www.youtube.com/channel/channel-id"


def test_video_id_and_query_validation_prevent_api_calls():
    service = YouTubeService("key")

    with pytest.raises(YouTubeError):
        service.video_details("not-an-id")
    with pytest.raises(YouTubeError):
        service.search("x" * 201)


def test_video_metadata_subscriptions_and_playlists():
    service = YouTubeService("key")
    videos = FakeResource({
        "items": [{
            "id": "abcdefghijk",
            "snippet": {
                "title": "A title",
                "description": "Description",
                "channelTitle": "Channel",
                "channelId": "channel-id",
                "publishedAt": "2026-01-01T00:00:00Z",
            },
            "contentDetails": {"duration": "PT3M"},
            "statistics": {"viewCount": "42"},
        }]
    })
    subscriptions = FakeResource({
        "items": [{
            "snippet": {
                "title": "Subscribed channel",
                "resourceId": {"channelId": "sub-id"},
            }
        }]
    })
    playlists = FakeResource({
        "items": [{"id": "playlist-id", "snippet": {"title": "My list"}}]
    })
    service._search_services.service = SimpleNamespace(videos=lambda: videos)
    service.user_service = lambda refresh_token: SimpleNamespace(
        subscriptions=lambda: subscriptions,
        playlists=lambda: playlists,
    )

    assert service.video_details("abcdefghijk")["views"] == 42
    assert service.list_subscriptions("refresh") == [{
        "title": "Subscribed channel",
        "channel_url": "https://www.youtube.com/channel/sub-id",
    }]
    assert service.list_playlists("refresh") == [{
        "title": "My list",
        "url": "https://www.youtube.com/playlist?list=playlist-id",
    }]


def test_duration_parser_handles_invalid_and_zero_values():
    assert parse_iso_duration("PT0S") == "0:00"
    assert parse_iso_duration("P1DT2H") == "26:00:00"
    assert parse_iso_duration("P") == ""
    assert parse_iso_duration("not-a-duration") == ""


def test_search_service_is_isolated_per_worker_thread(monkeypatch):
    services = []
    barrier = threading.Barrier(2)

    def build_service(*args, **kwargs):
        service = object()
        services.append(service)
        return service

    monkeypatch.setattr(youtube_service, "build", build_service)
    instance = YouTubeService("key")

    def get_service():
        barrier.wait()
        return instance.search_service

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [future.result() for future in (
            executor.submit(get_service),
            executor.submit(get_service),
        )]

    assert first is not second
    assert len(services) == 2
