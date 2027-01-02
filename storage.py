"""Thread-safe SQLite persistence with backwards-compatible schema migrations."""

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class StorageError(RuntimeError):
    """Raised when persisted sensitive data cannot be safely read."""


class Storage:
    SEARCH_HISTORY_LIMIT = 50

    def __init__(
        self,
        path: str,
        token_encryption_key: str = "",
        context_history_limit: int = 12,
        context_enabled_default: bool = True,
    ):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 10000")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._lock = threading.RLock()
        self._history_limit = max(2, context_history_limit)
        self._context_enabled_default = context_enabled_default
        try:
            self._cipher = Fernet(token_encryption_key.encode("ascii")) if token_encryption_key else None
        except (ValueError, UnicodeEncodeError):
            self._conn.close()
            raise ValueError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key") from None
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    chat_id       TEXT PRIMARY KEY,
                    refresh_token TEXT NOT NULL,
                    google_id     TEXT,
                    channel_title TEXT,
                    created_at    INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS states (
                    state      TEXT PRIMARY KEY,
                    chat_id    TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS search_history (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    query      TEXT NOT NULL,
                    search_type TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_history (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    role       TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content    TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id TEXT NOT NULL,
                    key     TEXT NOT NULL,
                    value   TEXT NOT NULL,
                    PRIMARY KEY (user_id, key)
                );
                CREATE INDEX IF NOT EXISTS idx_search_history_user_time
                    ON search_history(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_conversation_history_user_time
                    ON conversation_history(user_id, id DESC);
                """
            )
            self._conn.commit()

    def _protect_token(self, token: str) -> str:
        if self._cipher is None:
            return token
        return "enc:" + self._cipher.encrypt(token.encode("utf-8")).decode("ascii")

    def _reveal_token(self, chat_id: str, stored: str) -> str:
        if not stored.startswith("enc:"):
            if self._cipher is not None:
                with self._lock:
                    self._conn.execute(
                        "UPDATE users SET refresh_token = ? WHERE chat_id = ?",
                        (self._protect_token(stored), chat_id),
                    )
                    self._conn.commit()
            return stored
        if self._cipher is None:
            raise StorageError("TOKEN_ENCRYPTION_KEY is required to read the saved OAuth token")
        try:
            return self._cipher.decrypt(stored[4:].encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeEncodeError, ValueError) as exc:
            raise StorageError("Saved OAuth token could not be decrypted; check TOKEN_ENCRYPTION_KEY") from exc

    def save_user(self, chat_id: str, refresh_token: str, google_id: str, channel_title: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO users (chat_id, refresh_token, google_id, channel_title, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    refresh_token = excluded.refresh_token,
                    google_id = excluded.google_id,
                    channel_title = excluded.channel_title
                """,
                (chat_id, self._protect_token(refresh_token), google_id, channel_title, int(time.time())),
            )
            self._conn.commit()

    def get_user(self, chat_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["refresh_token"] = self._reveal_token(chat_id, result["refresh_token"])
        return result

    def delete_user(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))
            self._conn.commit()

    def save_state(self, state: str, chat_id: str, ttl: int = 900) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO states (state, chat_id, created_at) VALUES (?, ?, ?)",
                (state, chat_id, now),
            )
            self._conn.execute("DELETE FROM states WHERE created_at < ?", (now - ttl,))
            self._conn.commit()

    def pop_state(self, state: str, ttl: int = 900) -> str | None:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id, created_at FROM states WHERE state = ?", (state,)
            ).fetchone()
            if row:
                self._conn.execute("DELETE FROM states WHERE state = ?", (state,))
                self._conn.commit()
        if row and now - row["created_at"] <= ttl:
            return str(row["chat_id"])
        return None

    def add_search(self, user_id: str, query: str, search_type: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO search_history (user_id, query, search_type, created_at) VALUES (?, ?, ?, ?)",
                (user_id, query[:500], search_type[:40], int(time.time())),
            )
            self._conn.execute(
                "DELETE FROM search_history WHERE user_id = ? AND id NOT IN "
                "(SELECT id FROM search_history WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
                (user_id, user_id, self.SEARCH_HISTORY_LIMIT),
            )
            self._conn.commit()

    def get_search_history(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT query, search_type, created_at FROM search_history "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, max(1, min(limit, 50))),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_conversation_message(self, user_id: str, role: str, content: str) -> None:
        if role not in {"user", "assistant"}:
            raise ValueError("role must be 'user' or 'assistant'")
        if self.get_user_setting(
            user_id, "context_enabled", str(self._context_enabled_default).lower()
        ) != "true":
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversation_history (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (user_id, role, content[:4000], int(time.time())),
            )
            self._conn.execute(
                "DELETE FROM conversation_history WHERE user_id = ? AND id NOT IN "
                "(SELECT id FROM conversation_history WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
                (user_id, user_id, self._history_limit),
            )
            self._conn.commit()

    def get_conversation_history(self, user_id: str, limit: int | None = None) -> list[dict[str, str]]:
        if self.get_user_setting(user_id, "context_enabled", str(self._context_enabled_default).lower()) != "true":
            return []
        count = max(2, min(limit or self._history_limit, self._history_limit))
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM conversation_history WHERE user_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (user_id, count),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def clear_conversation_history(self, user_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM conversation_history WHERE user_id = ?", (user_id,))
            self._conn.commit()

    def clear_search_history(self, user_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM search_history WHERE user_id = ?", (user_id,))
            self._conn.commit()

    def get_user_setting(self, user_id: str, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM user_settings WHERE user_id = ? AND key = ?", (user_id, key)
            ).fetchone()
        return str(row["value"]) if row else default

    def set_user_setting(self, user_id: str, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (user_id, key[:100], value[:500]),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
