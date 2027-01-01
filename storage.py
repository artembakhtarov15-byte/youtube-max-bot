"""Хранение данных: SQLite (токены пользователей, OAuth-состояния, метаданные кэша)."""
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken


class Storage:
    TOKEN_PREFIX = "fernet:v1:"

    def __init__(self, path: str, encryption_key: str):
        if not encryption_key:
            raise RuntimeError("TOKEN_ENCRYPTION_KEY не задан")
        try:
            self._cipher = Fernet(encryption_key.encode("ascii"))
        except (UnicodeEncodeError, ValueError) as e:
            raise RuntimeError("TOKEN_ENCRYPTION_KEY должен быть ключом Fernet") from e
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._lock = threading.Lock()
        self._init_schema()

    def _encrypt_token(self, token: str) -> str:
        return self.TOKEN_PREFIX + self._cipher.encrypt(token.encode("utf-8")).decode("ascii")

    def _decrypt_token(self, token: str) -> str:
        if not token.startswith(self.TOKEN_PREFIX):
            return token
        encrypted = token[len(self.TOKEN_PREFIX):]
        try:
            return self._cipher.decrypt(encrypted.encode("ascii")).decode("utf-8")
        except (UnicodeEncodeError, InvalidToken, UnicodeDecodeError) as e:
            raise RuntimeError("Не удалось расшифровать refresh-токен; проверь TOKEN_ENCRYPTION_KEY") from e

    def healthcheck(self) -> bool:
        with self._lock:
            self._conn.execute("SELECT 1").fetchone()
        return True

    def _init_schema(self):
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
                CREATE TABLE IF NOT EXISTS user_settings (
                    chat_id             TEXT PRIMARY KEY,
                    search_results      INTEGER NOT NULL DEFAULT 5,
                    notifications_enabled INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS rate_limits (
                    chat_id       TEXT NOT NULL,
                    bucket        TEXT NOT NULL,
                    window_start  INTEGER NOT NULL,
                    request_count INTEGER NOT NULL,
                    warned        INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, bucket)
                );
                CREATE TABLE IF NOT EXISTS pagination_states (
                    state_id          TEXT PRIMARY KEY,
                    chat_id           TEXT NOT NULL,
                    kind              TEXT NOT NULL,
                    query             TEXT NOT NULL,
                    current_token     TEXT,
                    previous_tokens  TEXT NOT NULL,
                    next_token        TEXT,
                    updated_at        INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notification_cursors (
                    chat_id     TEXT NOT NULL,
                    channel_id  TEXT NOT NULL,
                    video_id    TEXT NOT NULL,
                    updated_at  INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, channel_id)
                );
                CREATE TABLE IF NOT EXISTS notification_offsets (
                    chat_id TEXT PRIMARY KEY,
                    offset  INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            # Migrate existing plaintext refresh tokens before serving requests.
            rows = self._conn.execute(
                "SELECT chat_id, refresh_token FROM users"
            ).fetchall()
            for row in rows:
                token = row["refresh_token"]
                if token.startswith(self.TOKEN_PREFIX):
                    self._decrypt_token(token)
                else:
                    self._conn.execute(
                        "UPDATE users SET refresh_token = ? WHERE chat_id = ?",
                        (self._encrypt_token(token), row["chat_id"]),
                    )
            self._conn.commit()

    # --- Пользователи ---
    def save_user(self, chat_id: str, refresh_token: str, google_id: str, channel_title: str):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO users (chat_id, refresh_token, google_id, channel_title, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (chat_id, self._encrypt_token(refresh_token), google_id, channel_title, int(time.time())),
            )
            self._conn.commit()

    def get_user(self, chat_id: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        if not row:
            return None
        user = dict(row)
        user["refresh_token"] = self._decrypt_token(user["refresh_token"])
        return user

    def delete_user(self, chat_id: str):
        with self._lock:
            self._conn.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))
            self._conn.execute("DELETE FROM user_settings WHERE chat_id = ?", (chat_id,))
            self._conn.execute("DELETE FROM notification_cursors WHERE chat_id = ?", (chat_id,))
            self._conn.execute("DELETE FROM notification_offsets WHERE chat_id = ?", (chat_id,))
            self._conn.execute("DELETE FROM pagination_states WHERE chat_id = ?", (chat_id,))
            self._conn.commit()

    # --- User preferences and notifications ---
    def get_user_settings(self, chat_id: str, default_results: int = 5) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT search_results, notifications_enabled FROM user_settings WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        if row:
            return {
                "search_results": row["search_results"],
                "notifications_enabled": bool(row["notifications_enabled"]),
            }
        return {"search_results": default_results, "notifications_enabled": False}

    def set_search_results(self, chat_id: str, count: int):
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_settings (chat_id, search_results) VALUES (?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET search_results = excluded.search_results",
                (chat_id, count),
            )
            self._conn.commit()

    def set_notifications_enabled(self, chat_id: str, enabled: bool):
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_settings (chat_id, notifications_enabled) VALUES (?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE "
                "SET notifications_enabled = excluded.notifications_enabled",
                (chat_id, int(enabled)),
            )
            if not enabled:
                self._conn.execute(
                    "DELETE FROM notification_cursors WHERE chat_id = ?", (chat_id,)
                )
            self._conn.commit()

    def list_notification_users(self) -> List[Dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT u.chat_id, u.refresh_token FROM users u "
                "JOIN user_settings s ON s.chat_id = u.chat_id "
                "WHERE s.notifications_enabled = 1"
            ).fetchall()
        return [
            {"chat_id": row["chat_id"], "refresh_token": self._decrypt_token(row["refresh_token"])}
            for row in rows
        ]

    def get_notification_cursor(self, chat_id: str, channel_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT video_id FROM notification_cursors WHERE chat_id = ? AND channel_id = ?",
                (chat_id, channel_id),
            ).fetchone()
        return row["video_id"] if row else None

    def save_notification_cursor(self, chat_id: str, channel_id: str, video_id: str):
        with self._lock:
            self._conn.execute(
                "INSERT INTO notification_cursors (chat_id, channel_id, video_id, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(chat_id, channel_id) DO UPDATE "
                "SET video_id = excluded.video_id, updated_at = excluded.updated_at",
                (chat_id, channel_id, video_id, int(time.time())),
            )
            self._conn.commit()

    def get_notification_offset(self, chat_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT offset FROM notification_offsets WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return int(row["offset"]) if row else 0

    def set_notification_offset(self, chat_id: str, offset: int):
        with self._lock:
            self._conn.execute(
                "INSERT INTO notification_offsets (chat_id, offset) VALUES (?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET offset = excluded.offset",
                (chat_id, offset),
            )
            self._conn.commit()

    # --- Rate limits ---
    def consume_rate_limit(
        self, chat_id: str, bucket: str, limit: int, window_seconds: int
    ) -> Tuple[bool, int, bool]:
        now = int(time.time())
        window_start = now - (now % window_seconds)
        with self._lock:
            row = self._conn.execute(
                "SELECT window_start, request_count, warned FROM rate_limits "
                "WHERE chat_id = ? AND bucket = ?",
                (chat_id, bucket),
            ).fetchone()
            if not row or row["window_start"] != window_start:
                self._conn.execute(
                    "INSERT OR REPLACE INTO rate_limits "
                    "(chat_id, bucket, window_start, request_count, warned) VALUES (?, ?, ?, 1, 0)",
                    (chat_id, bucket, window_start),
                )
                self._conn.commit()
                return True, 0, False
            if row["request_count"] >= limit:
                notify = not bool(row["warned"])
                self._conn.execute(
                    "UPDATE rate_limits SET warned = 1 WHERE chat_id = ? AND bucket = ?",
                    (chat_id, bucket),
                )
                self._conn.commit()
                return False, max(1, window_start + window_seconds - now), notify
            self._conn.execute(
                "UPDATE rate_limits SET request_count = request_count + 1 "
                "WHERE chat_id = ? AND bucket = ?",
                (chat_id, bucket),
            )
            self._conn.commit()
            return True, 0, False

    # --- Paged API response state ---
    def save_pagination(
        self,
        state_id: str,
        chat_id: str,
        kind: str,
        query: str,
        current_token: Optional[str],
        previous_tokens: List[Optional[str]],
        next_token: Optional[str],
    ):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO pagination_states "
                "(state_id, chat_id, kind, query, current_token, previous_tokens, next_token, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    state_id, chat_id, kind, query, current_token,
                    json.dumps(previous_tokens), next_token, int(time.time()),
                ),
            )
            self._conn.execute(
                "DELETE FROM pagination_states WHERE updated_at < ?",
                (int(time.time()) - 3600,),
            )
            self._conn.commit()

    def get_pagination(self, state_id: str, chat_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pagination_states WHERE state_id = ? AND chat_id = ?",
                (state_id, chat_id),
            ).fetchone()
            if row and int(time.time()) - row["updated_at"] > 3600:
                self._conn.execute(
                    "DELETE FROM pagination_states WHERE state_id = ?", (state_id,)
                )
                self._conn.commit()
                return None
        if not row:
            return None
        state = dict(row)
        state["previous_tokens"] = json.loads(state["previous_tokens"])
        return state

    # --- OAuth state (защита от CSRF в колбэке) ---
    def save_state(self, state: str, chat_id: str, ttl: int = 900):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO states (state, chat_id, created_at) VALUES (?, ?, ?)",
                (state, chat_id, int(time.time())),
            )
            self._conn.execute("DELETE FROM states WHERE created_at < ?", (int(time.time()) - ttl,))
            self._conn.commit()

    def pop_state(self, state: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id, created_at FROM states WHERE state = ?", (state,)
            ).fetchone()
            if row:
                self._conn.execute("DELETE FROM states WHERE state = ?", (state,))
                self._conn.commit()
        if row and int(time.time()) - row["created_at"] <= 900:
            return row["chat_id"]
        return None
