from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import oauth


def test_exchange_code_uses_project_flow_and_returns_read_only_token(monkeypatch):
    credentials = SimpleNamespace(refresh_token="refresh", scopes=[oauth.settings.OAUTH_SCOPE])
    flow = SimpleNamespace(
        credentials=credentials,
        fetch_token=Mock(),
    )
    channels = SimpleNamespace(list=lambda **kwargs: SimpleNamespace(
        execute=lambda **options: {"items": [{"snippet": {"title": "My channel"}}]}
    ))
    monkeypatch.setattr(oauth, "build_flow", lambda: flow)
    monkeypatch.setattr(oauth, "build", lambda *args, **kwargs: SimpleNamespace(channels=lambda: channels))

    token, title = oauth.exchange_code("short-lived-code")

    assert token == "refresh"
    assert title == "My channel"
    flow.fetch_token.assert_called_once_with(code="short-lived-code", timeout=15)


def test_exchange_code_does_not_return_provider_error_details(monkeypatch):
    flow = SimpleNamespace(
        credentials=SimpleNamespace(refresh_token=None),
        fetch_token=Mock(side_effect=RuntimeError("secret response")),
    )
    monkeypatch.setattr(oauth, "build_flow", lambda: flow)

    with pytest.raises(oauth.OAuthError, match="не принял код"):
        oauth.exchange_code("code")


def test_authorization_url_uses_owners_read_only_scope(monkeypatch):
    monkeypatch.setattr(oauth.settings, "GOOGLE_OAUTH_CLIENT_ID", "project-client-id")
    monkeypatch.setattr(oauth.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "project-client-secret")
    monkeypatch.setattr(oauth.settings, "OAUTH_REDIRECT_URI", "https://example.org/oauth/callback")
    fake_flow = SimpleNamespace(
        authorization_url=Mock(return_value=("https://accounts.google.com/consent", "state"))
    )
    from_client_config = Mock(return_value=fake_flow)
    monkeypatch.setattr(oauth.Flow, "from_client_config", from_client_config)

    result = oauth.authorization_url("state")

    assert result == "https://accounts.google.com/consent"
    client_config = from_client_config.call_args.args[0]
    assert client_config["web"]["client_id"] == "project-client-id"
    assert from_client_config.call_args.kwargs["scopes"] == [oauth.settings.OAUTH_SCOPE]
    fake_flow.authorization_url.assert_called_once_with(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
        state="state",
    )
