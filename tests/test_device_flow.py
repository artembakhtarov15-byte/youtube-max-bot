"""Тесты восстановленных функций: device-flow /connect и отправка видео файлом."""
from unittest.mock import Mock, patch

import bot


def test_cmd_connect_sends_device_code(monkeypatch):
    monkeypatch.setattr(bot.api, "send_text", Mock())
    monkeypatch.setattr(bot.api, "send_link_keyboard", Mock())
    flow = {"device_code": "dev", "user_code": "ABC-DEF", "verification_url": "https://www.google.com/device",
            "interval": 5, "expires_in": 1800}
    monkeypatch.setattr(bot, "start_device_flow", lambda: flow)
    submitted = Mock()
    monkeypatch.setattr(bot.executor, "submit", submitted)

    bot.cmd_connect("chat", user_id="123")

    text = bot.api.send_link_keyboard.call_args.args[1]
    assert "ABC-DEF" in text
    assert "google.com/device" in text
    submitted.assert_called_once()


def test_connect_job_saves_token_and_confirms(monkeypatch):
    monkeypatch.setattr(bot.api, "send_text", Mock())
    monkeypatch.setattr(bot, "exchange_device_token", lambda *a, **k: {"access_token": "at", "refresh_token": "rt"})
    monkeypatch.setattr(bot, "channel_title", lambda token: "Мой канал")
    saved = Mock()
    monkeypatch.setattr(bot.storage, "save_user", saved)

    bot._connect_job("chat", {"device_code": "d", "interval": 5, "expires_in": 10}, "123")

    saved.assert_called_once_with("123", "rt", "", "Мой канал")
    assert "подключён" in bot.api.send_text.call_args.args[1]


def test_handle_watch_downloads_and_sends_file(monkeypatch):
    sent = Mock()
    monkeypatch.setattr(bot.api, "send_video_with_retry", sent)
    monkeypatch.setattr(bot.api, "upload_video", lambda p: "tok")
    monkeypatch.setattr(bot, "cleanup_cache", lambda: None)

    import os
    import time as _time
    video_id = "testvid0001"
    fake = bot.CACHE_DIR / f"{video_id}.mp4"
    fake.write_bytes(b"0" * 1024)
    os.utime(fake, (_time.time() - 10, _time.time() - 10))
    try:
        monkeypatch.setattr(bot, "yt_dlp", Mock())
        bot.send_video("chat", video_id)
    finally:
        fake.unlink(missing_ok=True)

    sent.assert_called_once()
    assert sent.call_args.args[0] == "chat"
    assert sent.call_args.args[1] == "tok"


def test_handle_watch_deduplicates_concurrent_requests(monkeypatch):
    monkeypatch.setattr(bot.api, "send_text", Mock())
    submitted = Mock()
    monkeypatch.setattr(bot.executor, "submit", submitted)
    with bot.pending_lock:
        bot.pending["dupvid"] = {"chat_id": "chat", "ts": 0}
    try:
        bot.handle_watch("chat", "dupvid")
        submitted.assert_not_called()
        assert "подожди" in bot.api.send_text.call_args.args[1]
    finally:
        with bot.pending_lock:
            bot.pending.pop("dupvid", None)


def test_send_video_falls_back_to_link_on_download_error(monkeypatch):
    monkeypatch.setattr(bot.api, "send_text", Mock())

    class FailDL:
        def __init__(self, *a, **k):
            pass

        def extract_info(self, *a, **k):
            raise RuntimeError("blocked")

    with patch.object(bot, "yt_dlp", Mock(YoutubeDL=FailDL)):
        bot.send_video("chat", "errvid0001")

    text = bot.api.send_text.call_args.args[1]
    assert "youtube.com/watch?v=errvid0001" in text
