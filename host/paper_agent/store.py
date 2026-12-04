"""Persistent local to-dos and agent notifications."""

import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .paths import data_dir, database_path


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or database_path()
        data_dir().mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self._schema()

    def _schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS todos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                done_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL,
                expires_at INTEGER,
                dismissed_at INTEGER,
                dedupe_key TEXT UNIQUE
            );
            """
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def add_todo(self, text: str) -> int:
        cur = self.db.execute(
            "INSERT INTO todos(text, created_at) VALUES (?, ?)", (text.strip(), int(time.time()))
        )
        self.db.commit()
        return int(cur.lastrowid)

    def todos(self, include_done: bool = False) -> list[dict[str, Any]]:
        where = "" if include_done else "WHERE done_at IS NULL"
        rows = self.db.execute(f"SELECT id, text, created_at, done_at FROM todos {where} ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def complete_todo(self, todo_id: int) -> bool:
        cur = self.db.execute(
            "UPDATE todos SET done_at=? WHERE id=? AND done_at IS NULL", (int(time.time()), todo_id)
        )
        self.db.commit()
        return cur.rowcount > 0

    def remove_todo(self, todo_id: int) -> bool:
        cur = self.db.execute("DELETE FROM todos WHERE id=?", (todo_id,))
        self.db.commit()
        return cur.rowcount > 0

    def add_notification(
        self, title: str, body: str, priority: int, ttl: int | None, dedupe_key: str | None
    ) -> dict[str, Any]:
        now = int(time.time())
        expires = None if ttl is None else now + ttl
        self.db.execute("BEGIN IMMEDIATE")
        try:
            existing = None
            if dedupe_key:
                existing = self.db.execute(
                    "SELECT id FROM notifications WHERE dedupe_key=?", (dedupe_key,)
                ).fetchone()
            if existing:
                note_id = existing["id"]
                self.db.execute(
                    "UPDATE notifications SET title=?, body=?, priority=?, created_at=?, expires_at=?, dismissed_at=NULL WHERE id=?",
                    (title.strip(), body.strip(), priority, now, expires, note_id),
                )
            else:
                note_id = str(uuid.uuid4())
                self.db.execute(
                    "INSERT INTO notifications(id,title,body,priority,created_at,expires_at,dedupe_key) VALUES (?,?,?,?,?,?,?)",
                    (note_id, title.strip(), body.strip(), priority, now, expires, dedupe_key),
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_notification(note_id)  # type: ignore[return-value]

    def get_notification(self, note_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM notifications WHERE id=?", (note_id,)).fetchone()
        return dict(row) if row else None

    def active_notifications(self) -> list[dict[str, Any]]:
        now = int(time.time())
        rows = self.db.execute(
            "SELECT * FROM notifications WHERE dismissed_at IS NULL AND (expires_at IS NULL OR expires_at>?) ORDER BY priority DESC, created_at DESC",
            (now,),
        ).fetchall()
        return [dict(row) for row in rows]

    def dismiss_notification(self, identifier: str | None = None) -> str | None:
        if identifier is None or identifier == "latest":
            rows = self.active_notifications()
            if not rows:
                return None
            identifier = rows[0]["id"]
        row = self.db.execute(
            "SELECT id FROM notifications WHERE id=? OR id LIKE ? ORDER BY created_at DESC LIMIT 1",
            (identifier, identifier + "%"),
        ).fetchone()
        if not row:
            return None
        note_id = row["id"]
        self.db.execute(
            "UPDATE notifications SET dismissed_at=? WHERE id=?", (int(time.time()), note_id)
        )
        self.db.commit()
        return note_id

    def notification_counts(self) -> int:
        return len(self.active_notifications())
