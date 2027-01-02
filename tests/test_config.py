import pytest

from config import Settings


def test_access_is_closed_by_default():
    config = Settings({"ALLOWED_USER_IDS": ""})

    assert config.allowed_users == set()
    assert config.ALLOW_ALL_USERS is False


def test_allow_list_and_explicit_public_access():
    config = Settings({"ALLOWED_USER_IDS": "12, 34", "ALLOW_ALL_USERS": "true"})

    assert config.allowed_users == {12, 34}
    assert config.ALLOW_ALL_USERS is True


def test_invalid_allow_list_fails_configuration():
    with pytest.raises(ValueError, match="ALLOWED_USER_IDS"):
        Settings({"ALLOWED_USER_IDS": "owner"})


def test_invalid_limit_fails_configuration():
    with pytest.raises(ValueError, match="GEMINI_RETRIES"):
        Settings({"GEMINI_RETRIES": "9"})


def test_external_api_and_webhook_urls_require_tls():
    with pytest.raises(ValueError, match="HTTPS"):
        Settings({"MAX_API_BASE": "http://api.example.org"})
    with pytest.raises(ValueError, match="PUBLIC_BASE_URL"):
        Settings({"PUBLIC_BASE_URL": "http://example.org"})


def test_telegram_webhook_requires_token_secret_and_public_https_url():
    with pytest.raises(ValueError, match="TELEGRAM_WEBHOOK_SECRET and PUBLIC_BASE_URL"):
        Settings({"TELEGRAM_BOT_TOKEN": "bot-token"})

    config = Settings({
        "TELEGRAM_BOT_TOKEN": "bot-token",
        "TELEGRAM_WEBHOOK_SECRET": "webhook_secret-123456",
        "PUBLIC_BASE_URL": "https://bot.example.org",
    })
    assert config.telegram_webhook_url == "https://bot.example.org/telegram/webhook"


def test_telegram_webhook_secret_rejects_unsupported_characters():
    with pytest.raises(ValueError, match="TELEGRAM_WEBHOOK_SECRET"):
        Settings({"TELEGRAM_WEBHOOK_SECRET": "not a valid secret"})
