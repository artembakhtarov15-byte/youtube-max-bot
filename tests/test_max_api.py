from unittest.mock import Mock

import pytest
import requests

import max_api
from max_api import MaxApi, MaxApiError


def test_api_request_uses_authorization_header_and_timeout():
    client = MaxApi("secret")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True}
    client.session.request = Mock(return_value=response)

    assert client.get_me() == {"ok": True}
    args, kwargs = client.session.request.call_args
    assert args[:2] == ("GET", "https://platform-api2.max.ru/me")
    assert kwargs["timeout"] == 20
    assert client.session.headers["Authorization"] == "secret"


def test_missing_token_fails_without_network_call():
    with pytest.raises(MaxApiError, match="MAX_BOT_TOKEN"):
        MaxApi("", "https://example.invalid").get_me()


def test_tls_errors_are_not_bypassed():
    client = MaxApi("secret")
    client.session.request = Mock(side_effect=requests.exceptions.SSLError("cert"))

    with pytest.raises(MaxApiError) as error:
        client.get_me()
    assert error.value.code == "tls.error"
    assert client.session.verify is True


def test_inline_keyboard_uses_documented_attachment_shape():
    client = MaxApi("secret")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True}
    client.session.request = Mock(return_value=response)

    client.send_keyboard(
        123,
        "Menu",
        [[{"type": "callback", "text": "Search", "payload": "menu:search"}]],
    )

    body = client.session.request.call_args.kwargs["json"]
    assert body["attachments"][0] == {
        "type": "inline_keyboard",
        "payload": {
            "buttons": [[{"type": "callback", "text": "Search", "payload": "menu:search"}]]
        },
    }


def test_messages_to_one_chat_are_spaced_at_max_limit(monkeypatch):
    client = MaxApi("secret")
    client._request = Mock(return_value={})
    moments = iter([10.0, 10.0, 10.1, 10.5])
    monkeypatch.setattr(max_api.time, "monotonic", lambda: next(moments))
    sleep = Mock()
    monkeypatch.setattr(max_api.time, "sleep", sleep)

    client.send_text("chat", "first")
    client.send_text("chat", "second")

    sleep.assert_called_once_with(pytest.approx(0.4))


def test_tls_fallback_uses_enriched_ca_store():
    """При неизвестном issuer certifi бот повторяет запрос с усиленным бандлом."""
    if not max_api.BUNDLED_CA:
        pytest.skip("усиленный бандл не собран")
    client = MaxApi("secret")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True}
    client.session.request = Mock(side_effect=[requests.exceptions.SSLError("no issuer"), response])

    assert client.get_me() == {"ok": True}
    assert client.session.request.call_count == 2
    assert client.session.request.call_args_list[1].kwargs.get("verify")
