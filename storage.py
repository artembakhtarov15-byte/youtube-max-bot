"""Хранение данных: SQLite (токены пользователей, OAuth-состояния, метаданные кэша)."""
import os
import sqlite3
import threading
import time
from pathlib import Path


class Storage:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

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
                """
            )
            self._conn.commit()

    # --- Пользователи ---
    def save_user(self, chat_id: str, refresh_token: str, google_id: str, channel_title: str):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO users (chat_id, refresh_token, google_id, channel_title, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (chat_id, refresh_token, google_id, channel_title, int(time.time())),
            )
            self._conn.commit()

    def get_user(self, chat_id: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return dict(row) if row else None

    def delete_user(self, chat_id: str):
        with self._lock:
            self._conn.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))
            self._conn.commit()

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
