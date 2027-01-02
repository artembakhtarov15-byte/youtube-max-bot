import os

os.environ.update(
    {
        "DB_PATH": ":memory:",
        "MAX_BOT_TOKEN": "test-token",
        "WEBHOOK_SECRET": "test-webhook-secret",
        "ALLOWED_USER_IDS": "123",
        "MODE": "polling",
        "GEMINI_API_KEY": "",
        "YOUTUBE_API_KEY": "",
        "GOOGLE_OAUTH_CLIENT_ID": "",
        "GOOGLE_OAUTH_CLIENT_SECRET": "",
        "TOKEN_ENCRYPTION_KEY": "",
    }
)
