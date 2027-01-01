import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

TEST_DIR = tempfile.TemporaryDirectory()
os.environ["MAX_BOT_TOKEN"] = "test-token"
os.environ["DB_PATH"] = os.path.join(TEST_DIR.name, "bot.db")
os.environ["CACHE_DIR"] = os.path.join(TEST_DIR.name, "cache")
os.environ["WEBHOOK_SECRET"] = "test-secret"
os.environ["TOKEN_ENCRYPTION_KEY"] = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

from fastapi.testclient import TestClient

import bot
from oauth import OAuthError
from storage import Storage
from youtube_service import YouTubeService


class BotBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(bot.app)

    def tearDown(self):
        self.client.close()

    def test_webhook_rejects_malformed_and_non_object_json(self):
        malformed = self.client.post(
            "/webhook",
            content="{",
            headers={"X-Max-Bot-Api-Secret": "test-secret"},
        )
        non_object = self.client.post(
            "/webhook",
            json=[],
            headers={"X-Max-Bot-Api-Secret": "test-secret"},
        )

        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(non_object.status_code, 400)

    def test_health_endpoint_reports_database_readiness(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["database"], "ok")

    def test_webhook_mode_fails_closed_without_secret(self):
        with patch.object(bot.settings, "MODE", "webhook"), patch.object(
            bot.settings, "WEBHOOK_SECRET", ""
        ):
            response = self.client.post("/webhook", json={})

        self.assertEqual(response.status_code, 503)

    def test_oauth_error_is_escaped_in_callback_html(self):
        with patch.object(bot.storage, "pop_state", return_value="123"), patch.object(
            bot, "exchange_code", side_effect=OAuthError("<script>alert(1)</script>")
        ), patch.object(bot.api, "send_text"):
            response = self.client.get("/oauth/callback?code=sample&state=state")

        self.assertEqual(response.status_code, 400)
        self.assertNotIn("<script>", response.text)
        self.assertIn("&lt;script&gt;", response.text)

    def test_oauth_callback_saves_user_after_code_exchange(self):
        with patch.object(bot.storage, "pop_state", return_value="123"), patch.object(
            bot, "exchange_code", return_value=("refresh-token", "Channel")
        ), patch.object(bot.storage, "save_user") as save_user, patch.object(
            bot.api, "send_text"
        ):
            response = self.client.get("/oauth/callback?code=sample&state=state")

        self.assertEqual(response.status_code, 200)
        save_user.assert_called_once_with("123", "refresh-token", "", "Channel")

    def test_connect_uses_configured_google_oauth_and_persists_state(self):
        with patch.object(bot, "authorization_url", return_value="https://accounts.google.test/auth") as auth_url, patch.object(
            bot.storage, "save_state"
        ) as save_state, patch.object(bot.api, "send_link_keyboard") as send_keyboard:
            bot.cmd_connect("123")

        auth_url.assert_called_once()
        state = auth_url.call_args.args[0]
        save_state.assert_called_once_with(state, "123")
        self.assertEqual(
            send_keyboard.call_args.args[2][0]["url"],
            "https://accounts.google.test/auth",
        )

    def test_unknown_slash_command_is_not_searched(self):
        with patch.object(bot, "is_allowed", return_value=True), patch.object(
            bot.api, "send_text"
        ) as send_text, patch.object(bot.yt, "search") as search:
            bot.process_update(
                {
                    "update_type": "message_created",
                    "message": {
                        "recipient": {"chat_id": 123, "chat_type": "dialog"},
                        "sender": {"user_id": 456},
                        "body": {"text": "/not-a-command"},
                    },
                }
            )

        search.assert_not_called()
        self.assertIn("Не знаю такую команду", send_text.call_args.args[1])

    def test_youtube_link_returns_video_title_and_canonical_link(self):
        with patch.object(bot, "is_allowed", return_value=True), patch.object(
            bot.yt, "get_video", return_value={"title": "Test video", "channel": "Test channel"}
        ) as get_video, patch.object(bot.yt, "search") as search, patch.object(
            bot.api, "send_text"
        ) as send_text:
            bot.process_update(
                {
                    "update_type": "message_created",
                    "message": {
                        "recipient": {"chat_id": 123, "chat_type": "dialog"},
                        "sender": {"user_id": 456},
                        "body": {"text": "https://youtu.be/abcdefghijk?t=42"},
                    },
                }
            )

        get_video.assert_called_once_with("abcdefghijk")
        search.assert_not_called()
        self.assertIn("Test video", send_text.call_args.args[1])
        self.assertIn("https://www.youtube.com/watch?v=abcdefghijk", send_text.call_args.args[1])

    def test_youtube_url_parser_rejects_non_youtube_and_malformed_links(self):
        self.assertIsNone(bot.parse_youtube_url("https://youtube.com.example.org/watch?v=abcdefghijk"))
        self.assertIsNone(bot.parse_youtube_url("https://www.youtube.com/watch?v=invalid"))

    def test_callback_rejects_invalid_video_id_before_scheduling(self):
        with patch.object(bot, "is_allowed", return_value=True), patch.object(
            bot.api, "send_text"
        ) as send_text, patch.object(bot.executor, "submit") as submit:
            bot.process_update(
                {
                    "update_type": "message_callback",
                    "callback": {
                        "payload": "watch:../../outside",
                        "message": {
                            "recipient": {"chat_id": 123},
                            "sender": {"user_id": 456},
                        },
                    },
                }
            )

        submit.assert_not_called()
        self.assertIn("Некорректный идентификатор", send_text.call_args.args[1])

    def test_same_video_request_is_delivered_to_each_waiting_chat(self):
        video_id = "abcdefghijk"
        with bot.pending_lock:
            bot.pending.pop(video_id, None)

        with patch.object(bot.executor, "submit") as submit, patch.object(
            bot, "send_video"
        ) as send_video, patch.object(bot.api, "send_text"):
            bot.handle_watch("chat-one", video_id)
            bot.handle_watch("chat-two", video_id)
            bot._watch_job(video_id)

        submit.assert_called_once_with(bot._watch_job, video_id)
        self.assertEqual(
            {call.args[0] for call in send_video.call_args_list},
            {"chat-one", "chat-two"},
        )
        self.assertEqual(send_video.call_count, 2)
        self.assertNotIn(video_id, bot.pending)

    def test_missing_download_output_is_reported_and_partial_files_removed(self):
        video_id = "abcdefghijk"
        with tempfile.TemporaryDirectory() as temp_dir:
            partial = Path(temp_dir) / f"{video_id}.mp4.part"
            partial.write_bytes(b"partial")
            with patch.object(bot, "CACHE_DIR", Path(temp_dir)), patch.object(
                bot.yt_dlp, "YoutubeDL"
            ) as youtube_dl, patch.object(bot.api, "send_text") as send_text, patch.object(
                bot.api, "upload_video"
            ) as upload_video:
                youtube_dl.return_value.extract_info.return_value = {"requested_downloads": []}
                bot.send_video("chat-one", video_id)

        self.assertFalse(partial.exists())
        upload_video.assert_not_called()
        self.assertIn("RuntimeError", send_text.call_args_list[-1].args[1])

    def test_user_preferences_and_notifications_persist(self):
        chat_id = "preferences-test"
        bot.storage.set_search_results(chat_id, 8)
        bot.storage.set_notifications_enabled(chat_id, True)

        preferences = bot.storage.get_user_settings(chat_id)

        self.assertEqual(preferences["search_results"], 8)
        self.assertTrue(preferences["notifications_enabled"])

    def test_refresh_tokens_are_encrypted_at_rest_and_round_trip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "bot.db")
            storage = Storage(path, os.environ["TOKEN_ENCRYPTION_KEY"])
            storage.save_user("encrypted-user", "secret-refresh-token", "", "Channel")
            stored_value = storage._conn.execute(
                "SELECT refresh_token FROM users WHERE chat_id = ?", ("encrypted-user",)
            ).fetchone()["refresh_token"]

            self.assertNotIn("secret-refresh-token", stored_value)
            self.assertEqual(
                storage.get_user("encrypted-user")["refresh_token"],
                "secret-refresh-token",
            )
            storage._conn.close()

    def test_existing_plaintext_refresh_tokens_are_migrated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "legacy.db")
            connection = sqlite3.connect(path)
            connection.execute(
                "CREATE TABLE users (chat_id TEXT PRIMARY KEY, refresh_token TEXT NOT NULL, "
                "google_id TEXT, channel_title TEXT, created_at INTEGER NOT NULL)"
            )
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                ("legacy-user", "legacy-refresh-token", "", "Channel", 1),
            )
            connection.commit()
            connection.close()

            storage = Storage(path, os.environ["TOKEN_ENCRYPTION_KEY"])

            stored_value = storage._conn.execute(
                "SELECT refresh_token FROM users WHERE chat_id = ?", ("legacy-user",)
            ).fetchone()["refresh_token"]
            self.assertTrue(stored_value.startswith(Storage.TOKEN_PREFIX))
            self.assertEqual(
                storage.get_user("legacy-user")["refresh_token"],
                "legacy-refresh-token",
            )
            storage._conn.close()

    def test_rate_limit_is_per_chat_and_notifies_only_once_per_window(self):
        chat_id = "rate-limit-test"
        self.assertEqual(bot.storage.consume_rate_limit(chat_id, "unit", 1, 60), (True, 0, False))
        denied = bot.storage.consume_rate_limit(chat_id, "unit", 1, 60)
        self.assertFalse(denied[0])
        self.assertTrue(denied[2])
        self.assertFalse(bot.storage.consume_rate_limit(chat_id, "unit", 1, 60)[2])
        self.assertTrue(bot.storage.consume_rate_limit("other-chat", "unit", 1, 60)[0])

    def test_pagination_state_is_scoped_to_chat(self):
        state_id = "pagination-test"
        bot.storage.save_pagination(
            state_id, "page-owner", "search", "cats", None, [], "next-token"
        )

        self.assertIsNone(bot.storage.get_pagination(state_id, "other-chat"))
        self.assertEqual(
            bot.storage.get_pagination(state_id, "page-owner")["next_token"],
            "next-token",
        )

    def test_notification_seeds_baseline_then_sends_new_upload(self):
        chat_id = "notification-test"
        channel_id = "UC0123456789"
        token = "refresh-token"
        bot.storage.delete_user(chat_id)
        bot.storage.save_user(chat_id, token, "", "Channel")
        bot.storage.set_notifications_enabled(chat_id, True)
        old_upload = {"video_id": "oldvideo1234", "title": "Old"}
        new_upload = {"video_id": "newvideo1234", "title": "New"}
        subscription = {"channel_id": channel_id, "title": "Channel"}

        with patch.object(
            bot.yt, "list_subscriptions", return_value=([subscription], None)
        ), patch.object(
            bot.yt, "recent_channel_uploads", return_value=[old_upload]
        ), patch.object(bot.api, "send_text") as send_text:
            bot._check_user_notifications(chat_id, token, seed_only=True)
            send_text.assert_not_called()

        with patch.object(
            bot.yt, "list_subscriptions", return_value=([subscription], None)
        ), patch.object(
            bot.yt, "recent_channel_uploads", return_value=[new_upload, old_upload]
        ), patch.object(bot.api, "send_text") as send_text:
            bot._check_user_notifications(chat_id, token)

        self.assertIn("New", send_text.call_args.args[1])
        self.assertIn(new_upload["video_id"], send_text.call_args.args[1])

    def test_search_pagination_updates_state_and_shows_navigation(self):
        with patch.object(
            bot.yt, "search_page", return_value=(
                [{"id": "abcdefghijk", "title": "Video", "channel": "Channel",
                  "url": "https://youtube.com/watch?v=abcdefghijk", "duration": "", "views": 0}],
                "next-token",
            )
        ), patch.object(bot.api, "send_message") as send_message:
            bot._send_search_page("page-chat", "test query")

        keyboard = send_message.call_args.kwargs["attachments"][0]
        self.assertEqual(keyboard["type"], "inline_keyboard")
        self.assertTrue(
            any(button["payload"].endswith(":next")
                for row in keyboard["payload"]["buttons"] for button in row)
        )

    def test_youtube_search_page_passes_page_token_to_api(self):
        service = YouTubeService("test-api-key")
        youtube_api = unittest.mock.Mock()
        youtube_api.search.return_value.list.return_value.execute.return_value = {
            "items": [],
            "nextPageToken": "next-token",
        }
        with patch.object(
            YouTubeService, "search_service", new_callable=PropertyMock
        ) as service_property:
            service_property.return_value = youtube_api
            results, next_token = service.search_page("query", 7, "current-token")

        self.assertEqual(results, [])
        self.assertEqual(next_token, "next-token")
        youtube_api.search.return_value.list.assert_called_once_with(
            q="query", part="snippet", type="video", maxResults=7, pageToken="current-token"
        )

    def test_account_lists_accept_page_tokens_and_return_next_page(self):
        service = YouTubeService("test-api-key")
        youtube_api = unittest.mock.Mock()
        youtube_api.subscriptions.return_value.list.return_value.execute.return_value = {
            "items": [{
                "snippet": {
                    "title": "Channel",
                    "resourceId": {"channelId": "UC-channel"},
                }
            }],
            "nextPageToken": "next-subscriptions",
        }
        youtube_api.playlists.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "playlist-id", "snippet": {"title": "Playlist"}}],
            "nextPageToken": "next-playlists",
        }
        with patch.object(service, "user_service", return_value=youtube_api):
            subscriptions, subscriptions_next = service.list_subscriptions("refresh", "sub-page")
            playlists, playlists_next = service.list_playlists("refresh", "playlist-page")

        self.assertEqual(subscriptions[0]["channel_id"], "UC-channel")
        self.assertEqual(subscriptions_next, "next-subscriptions")
        self.assertEqual(playlists_next, "next-playlists")
        youtube_api.subscriptions.return_value.list.assert_called_once_with(
            part="snippet", mine=True, maxResults=20, pageToken="sub-page"
        )
        youtube_api.playlists.return_value.list.assert_called_once_with(
            part="snippet", mine=True, maxResults=20, pageToken="playlist-page"
        )

    def test_bot_started_respects_allowlist(self):
        with patch.object(bot, "is_allowed", return_value=False), patch.object(
            bot.api, "send_text"
        ) as send_text, patch.object(bot, "cmd_start") as cmd_start:
            bot.process_update(
                {"update_type": "bot_started", "chat_id": "denied-chat", "user": {"id": 456}}
            )

        cmd_start.assert_not_called()
        self.assertIn("ALLOWED_USER_IDS", send_text.call_args.args[1])

    def test_search_command_limit_is_enforced_before_api_call(self):
        chat_id = "search-rate-limit-test"
        with patch.object(bot, "is_allowed", return_value=True), patch.object(
            bot.settings, "RATE_LIMIT_SEARCHES_PER_MINUTE", 1
        ), patch.object(bot.yt, "search_page", return_value=([], None)) as search_page, patch.object(
            bot.api, "send_text"
        ):
            for _ in range(2):
                bot.process_update(
                    {
                        "update_type": "message_created",
                        "message": {
                            "recipient": {"chat_id": chat_id, "chat_type": "dialog"},
                            "sender": {"user_id": 456},
                            "body": {"text": "cats"},
                        },
                    }
                )

        search_page.assert_called_once()


if __name__ == "__main__":
    unittest.main()
