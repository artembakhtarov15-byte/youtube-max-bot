from unittest.mock import Mock

import pytest
import requests

import telegram_api
from max_api import MaxApiError
from telegram_api import (
    PlatformApi,
    TelegramApi,
    TelegramApiError,
    normalize_telegram_update,
)


def test_send_keyboard_maps_callbacks_and_links_to_telegram_markup():
    client = TelegramApi("test-token")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 1}}
    client.session.post = Mock(return_value=response)

    client.send_keyboard(
        123,
        "<b>Меню</b>",
        [[
            {"type": "callback", "text": "Поиск", "payload": "menu:search"},
            {"type": "link", "text": "Видео", "url": "https://youtube.com"},
        ]],
        fmt="html",
    )

    url, = client.session.post.call_args.args
    body = client.session.post.call_args.kwargs["json"]
    assert url.endswith("/sendMessage")
    assert body["parse_mode"] == "HTML"
    assert body["reply_markup"]["inline_keyboard"] == [[
        {"text": "Поиск", "callback_data": "menu:search"},
        {"text": "Видео", "url": "https://youtube.com"},
    ]]


def test_request_errors_do_not_expose_bot_token():
    client = TelegramApi("secret-token")
    client.session.post = Mock(side_effect=requests.ConnectionError("network details"))

    with pytest.raises(TelegramApiError) as error:
        client.send_text(123, "hello")

    assert "secret-token" not in str(error.value)
    assert isinstance(error.value, MaxApiError)


def test_normalize_message_and_callback_keeps_platform_identity_separate():
    message = normalize_telegram_update({
        "update_id": 9,
        "message": {
            "from": {"id": 123},
            "chat": {"id": 123, "type": "private"},
            "text": "/start",
        },
    })
    callback = normalize_telegram_update({
        "update_id": 10,
        "callback_query": {
            "id": "callback-1",
            "from": {"id": 123},
            "message": {"chat": {"id": 123, "type": "private"}},
            "data": "menu:search",
        },
    })

    assert message["message"]["recipient"]["chat_id"] == "telegram:123"
    assert message["message"]["sender"]["user_id"] == "telegram:123"
    assert message["message"]["body"]["text"] == "/start"
    assert callback["callback"]["callback_id"] == "callback-1"
    assert callback["callback"]["payload"] == "menu:search"
    assert callback["event_id"] == "telegram:10"
    assert normalize_telegram_update({"update_id": 11, "edited_message": {}}) is None


def test_platform_api_routes_only_namespaced_chats_to_telegram():
    max_api = Mock()
    telegram_api = Mock()
    client = PlatformApi(max_api, telegram_api)

    client.send_text("telegram:123", "hello")
    client.send_text("456", "hello")

    telegram_api.send_text.assert_called_once_with("123", "hello", "markdown")
    max_api.send_text.assert_called_once_with("456", "hello", "markdown")


def test_set_webhook_uses_secret_token_and_only_needed_updates():
    client = TelegramApi("test-token")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True, "result": True}
    client.session.post = Mock(return_value=response)

    client.set_webhook("https://bot.example.org/telegram/webhook", "secret_123")

    assert client.session.post.call_args.args[0].endswith("/setWebhook")
    assert client.session.post.call_args.kwargs["json"] == {
        "url": "https://bot.example.org/telegram/webhook",
        "secret_token": "secret_123",
        "allowed_updates": ["message", "callback_query"],
    }


def test_messages_to_one_telegram_chat_are_spaced(monkeypatch):
    client = TelegramApi("test-token")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True, "result": {}}
    client.session.post = Mock(return_value=response)
    moments = iter([10.0, 10.0, 10.2, 11.0])
    monkeypatch.setattr(telegram_api.time, "monotonic", lambda: next(moments))
    sleep = Mock()
    monkeypatch.setattr(telegram_api.time, "sleep", sleep)

    client.send_text(123, "first")
    client.send_text(123, "second")

    sleep.assert_called_once_with(pytest.approx(0.8))
