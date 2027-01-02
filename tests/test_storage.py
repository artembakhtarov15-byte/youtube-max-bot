import sqlite3

import pytest
from cryptography.fernet import Fernet

from storage import Storage, StorageError


def test_existing_schema_is_preserved_and_history_is_per_user(tmp_path):
    database = tmp_path / "existing.sqlite"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE users (chat_id TEXT PRIMARY KEY, refresh_token TEXT NOT NULL, "
        "google_id TEXT, channel_title TEXT, created_at INTEGER NOT NULL)"
    )
    connection.execute(
        "INSERT INTO users VALUES ('old-user', 'legacy-token', NULL, 'Old channel', 1)"
    )
    connection.commit()
    connection.close()

    storage = Storage(str(database), context_history_limit=3)
    assert storage.get_user("old-user")["channel_title"] == "Old channel"

    storage.add_search("alice", "Python", "video")
    storage.add_search("bob", "Rust", "video")
    assert storage.get_search_history("alice")[0]["query"] == "Python"
    assert storage.get_search_history("bob")[0]["query"] == "Rust"
    storage.close()


def test_context_limit_and_context_opt_out():
    storage = Storage(":memory:", context_history_limit=3)
    for number in range(5):
        storage.add_conversation_message("alice", "user", f"message {number}")

    assert [item["content"] for item in storage.get_conversation_history("alice")] == [
        "message 2", "message 3", "message 4"
    ]
    storage.set_user_setting("alice", "context_enabled", "false")
    storage.add_conversation_message("alice", "user", "not stored")
    assert storage.get_conversation_history("alice") == []
    storage.set_user_setting("alice", "context_enabled", "true")
    assert storage.get_conversation_history("alice") == [
        {"role": "user", "content": "message 2"},
        {"role": "user", "content": "message 3"},
        {"role": "user", "content": "message 4"},
    ]
    storage.clear_conversation_history("alice")
    assert storage.get_conversation_history("alice") == []
    storage.close()


def test_oauth_token_encryption_and_key_mismatch():
    key = Fernet.generate_key().decode()
    storage = Storage(":memory:", token_encryption_key=key)
    storage.save_user("alice", "refresh-secret", "", "Channel")
    stored = storage._conn.execute(
        "SELECT refresh_token FROM users WHERE chat_id = ?", ("alice",)
    ).fetchone()[0]
    assert "refresh-secret" not in stored
    assert storage.get_user("alice")["refresh_token"] == "refresh-secret"
    storage.close()

    other = Storage(":memory:", token_encryption_key=Fernet.generate_key().decode())
    other._conn.execute(
        "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
        ("alice", stored, "", "Channel", 1),
    )
    with pytest.raises(StorageError, match="could not be decrypted"):
        other.get_user("alice")
    other.close()


def test_oauth_state_is_one_time():
    storage = Storage(":memory:")
    storage.save_state("opaque-state", "user")

    assert storage.pop_state("opaque-state") == "user"
    assert storage.pop_state("opaque-state") is None
    storage.close()


def test_search_history_has_a_per_user_retention_limit():
    storage = Storage(":memory:")
    for number in range(105):
        storage.add_search("alice", f"query {number}", "video")

    history = storage.get_search_history("alice", limit=Storage.SEARCH_HISTORY_LIMIT)
    assert len(history) == Storage.SEARCH_HISTORY_LIMIT
    assert history[0]["query"] == "query 104"
    assert history[-1]["query"] == "query 55"
    storage.close()
