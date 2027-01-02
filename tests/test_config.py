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
