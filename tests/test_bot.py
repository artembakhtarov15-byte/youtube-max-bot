import asyncio
from unittest.mock import Mock

import httpx

import bot


def test_access_is_closed_unless_user_is_allowed_or_public(monkeypatch):
    monkeypatch.setattr(bot.settings, "_allowed_users", set())
    monkeypatch.setattr(bot.settings, "ALLOW_ALL_USERS", False)
    assert bot.is_allowed(123) is False

    monkeypatch.setattr(bot.settings, "_allowed_users", {123})
    assert bot.is_allowed("123") is True
    assert bot.is_allowed("not-an-id") is False

    monkeypatch.setattr(bot.settings, "ALLOW_ALL_USERS", True)
    assert bot.is_allowed(456) is True


def test_home_keyboard_contains_all_main_actions(monkeypatch):
    send_keyboard = Mock()
    monkeypatch.setattr(bot.api, "send_keyboard", send_keyboard)

    bot._send_home("chat")

    rows = send_keyboard.call_args.args[2]
    labels = [button["text"] for row in rows for button in row]
    assert len(labels) == 9
    assert "🤖 AI-помощник" in labels
    assert "🕘 История поиска" in labels


def test_unknown_callback_is_acknowledged(monkeypatch):
    send_text = Mock()
    monkeypatch.setattr(bot.api, "send_text", send_text)
    monkeypatch.setattr(bot, "user_limiter", bot.RequestLimiter(20))

    bot._handle_callback({
        "callback": {
            "payload": "future:unknown",
            "user": {"user_id": 123},
            "message": {"recipient": {"chat_id": "chat"}},
        }
    })

    send_text.assert_called_once()
    assert "Неизвестное действие" in send_text.call_args.args[1]


def test_search_callback_prompts_and_clear_history_stays_cleared(monkeypatch):
    monkeypatch.setattr(bot, "user_limiter", bot.RequestLimiter(20))
    monkeypatch.setattr(bot.api, "send_text", Mock())
    callback = {
        "callback": {
            "payload": "menu:search",
            "user": {"user_id": 123},
            "message": {"recipient": {"chat_id": "chat"}},
        }
    }
    bot._handle_callback(callback)
    assert bot.storage.get_user_setting("123", "awaiting_input") == "search_videos"

    bot.storage.add_search("123", "old search", "video")
    bot.storage.add_conversation_message("123", "user", "old conversation")
    bot._handle_callback({
        "callback": {
            "payload": "action:clear_history",
            "user": {"user_id": 123},
            "message": {"recipient": {"chat_id": "chat"}},
        }
    })

    assert bot.storage.get_search_history("123") == []
    assert bot.storage.get_conversation_history("123") == []


def test_unauthorized_message_never_dispatches_command(monkeypatch):
    monkeypatch.setattr(bot, "is_allowed", lambda user_id: False)
    send_text = Mock()
    search = Mock()
    monkeypatch.setattr(bot.api, "send_text", send_text)
    monkeypatch.setattr(bot, "cmd_search", search)

    bot.process_update({
        "update_type": "message_created",
        "message": {
            "recipient": {"chat_id": "chat", "chat_type": "dialog"},
            "sender": {"user_id": 999},
            "body": {"text": "/search private"},
        },
    })

    search.assert_not_called()
    assert "не разрешён" in send_text.call_args.args[1]


def test_webhook_rejects_missing_bad_secret_and_large_body(monkeypatch):
    async def run():
        transport = httpx.ASGITransport(app=bot.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            monkeypatch.setattr(bot.settings, "WEBHOOK_SECRET", "")
            missing = await client.post("/webhook", json={})
            assert missing.status_code == 503

            monkeypatch.setattr(bot.settings, "WEBHOOK_SECRET", "secret")
            unauthorized = await client.post("/webhook", json={})
            assert unauthorized.status_code == 403

            monkeypatch.setattr(bot.settings, "WEBHOOK_MAX_BYTES", 10)
            oversized = await client.post(
                "/webhook",
                content=b'{"update_type":"a"}',
                headers={"X-Max-Bot-Api-Secret": "secret", "Content-Length": "100"},
            )
            assert oversized.status_code == 413

    asyncio.run(run())


def test_webhook_queues_valid_event_without_real_max_calls(monkeypatch):
    queued = []
    monkeypatch.setattr(bot.settings, "WEBHOOK_SECRET", "secret")
    monkeypatch.setattr(bot.settings, "WEBHOOK_MAX_BYTES", 65536)
    monkeypatch.setattr(bot.webhook_limiter, "allow", lambda key: True)
    monkeypatch.setattr(bot, "_submit_background", lambda function, update: queued.append(update) or True)

    async def run():
        transport = httpx.ASGITransport(app=bot.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/webhook",
                json={"update_type": "message_created"},
                headers={"X-Max-Bot-Api-Secret": "secret"},
            )
            assert response.status_code == 200

    asyncio.run(run())
    assert queued == [{"update_type": "message_created"}]


def test_oauth_callback_consumes_state_and_saves_token(monkeypatch):
    state = "oauth-test-state"
    bot.storage.save_state(state, "chat-id|123")
    monkeypatch.setattr(bot, "exchange_code", lambda code: ("refresh", "My channel"))
    send_text = Mock()
    monkeypatch.setattr(bot.api, "send_text", send_text)

    async def run():
        transport = httpx.ASGITransport(app=bot.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/oauth/callback", params={"state": state, "code": "mock-code"})

    response = asyncio.run(run())
    assert response.status_code == 200
    assert bot.storage.get_user("123")["refresh_token"] == "refresh"
    send_text.assert_called_once()
