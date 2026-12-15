from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """SQLite storage for moderation queue and permanent bans."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.connection: sqlite3.Connection | None = None
        self.lock = asyncio.Lock()

    async def connect(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                username TEXT,
                message_ids_json TEXT NOT NULL,
                admin_preview_ids_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                admin_message_id INTEGER
            );

            CREATE INDEX IF NOT EXISTS idx_submissions_status
                ON submissions(status);

            CREATE TABLE IF NOT EXISTS bans (
                user_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL,
                banned_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deletion_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                username TEXT,
                post_url TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_deletion_requests_status
                ON deletion_requests(status);
            """
        )
        self.connection.commit()

    async def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _conn(self) -> sqlite3.Connection:
        if self.connection is None:
            raise RuntimeError("База данных ещё не подключена")
        return self.connection

    async def is_banned(self, user_id: int) -> bool:
        async with self.lock:
            row = self._conn().execute(
                "SELECT 1 FROM bans WHERE user_id = ?", (user_id,)
            ).fetchone()
            return row is not None

    async def get_ban(self, user_id: int) -> dict[str, Any] | None:
        async with self.lock:
            row = self._conn().execute(
                "SELECT * FROM bans WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    async def add_ban(self, user_id: int, reason: str, banned_by: int) -> None:
        async with self.lock:
            self._conn().execute(
                """INSERT INTO bans(user_id, reason, banned_by, created_at)
                   VALUES(?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                       reason=excluded.reason,
                       banned_by=excluded.banned_by,
                       created_at=excluded.created_at""",
                (user_id, reason, banned_by, utc_now()),
            )
            self._conn().commit()

    async def remove_ban(self, user_id: int) -> bool:
        async with self.lock:
            cursor = self._conn().execute(
                "DELETE FROM bans WHERE user_id = ?", (user_id,)
            )
            self._conn().commit()
            return cursor.rowcount > 0

    async def create_submission(self, user: Any, message_ids: list[int]) -> int:
        async with self.lock:
            cursor = self._conn().execute(
                """INSERT INTO submissions
                   (user_id, user_name, username, message_ids_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    user.id,
                    user.full_name,
                    user.username,
                    json.dumps(message_ids),
                    utc_now(),
                ),
            )
            self._conn().commit()
            return int(cursor.lastrowid)

    async def get_submission(self, submission_id: int) -> dict[str, Any] | None:
        async with self.lock:
            row = self._conn().execute(
                "SELECT * FROM submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            return self._decode_submission(row) if row else None

    @staticmethod
    def _decode_submission(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["message_ids"] = json.loads(item.pop("message_ids_json"))
        item["admin_preview_ids"] = json.loads(item.pop("admin_preview_ids_json"))
        return item

    async def save_admin_preview_ids(
        self, submission_id: int, message_ids: list[int]
    ) -> None:
        async with self.lock:
            self._conn().execute(
                "UPDATE submissions SET admin_preview_ids_json = ? WHERE id = ?",
                (json.dumps(message_ids), submission_id),
            )
            self._conn().commit()

    async def save_admin_message_id(
        self, submission_id: int, message_id: int
    ) -> None:
        async with self.lock:
            self._conn().execute(
                "UPDATE submissions SET admin_message_id = ? WHERE id = ?",
                (message_id, submission_id),
            )
            self._conn().commit()

    async def change_status_if_pending(
        self, submission_id: int, new_status: str
    ) -> bool:
        async with self.lock:
            cursor = self._conn().execute(
                "UPDATE submissions SET status = ? WHERE id = ? AND status = 'pending'",
                (new_status, submission_id),
            )
            self._conn().commit()
            return cursor.rowcount > 0

    async def set_status(self, submission_id: int, status: str) -> None:
        async with self.lock:
            self._conn().execute(
                "UPDATE submissions SET status = ? WHERE id = ?",
                (status, submission_id),
            )
            self._conn().commit()

    async def pending_without_admin_card(self) -> list[dict[str, Any]]:
        async with self.lock:
            rows = self._conn().execute(
                "SELECT * FROM submissions WHERE status = 'pending' AND admin_message_id IS NULL ORDER BY id"
            ).fetchall()
            return [self._decode_submission(row) for row in rows]

    async def list_pending(self) -> list[dict[str, Any]]:
        async with self.lock:
            rows = self._conn().execute(
                "SELECT * FROM submissions WHERE status = 'pending' ORDER BY id DESC"
            ).fetchall()
            return [self._decode_submission(row) for row in rows]

    async def list_bans(self) -> list[dict[str, Any]]:
        async with self.lock:
            rows = self._conn().execute("SELECT * FROM bans ORDER BY created_at DESC").fetchall()
            return [dict(row) for row in rows]

    async def create_deletion_request(self, user: Any, post_url: str, reason: str) -> int:
        async with self.lock:
            cursor = self._conn().execute(
                """INSERT INTO deletion_requests
                   (user_id, user_name, username, post_url, reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user.id, user.full_name, user.username, post_url, reason, utc_now()),
            )
            self._conn().commit()
            return int(cursor.lastrowid)

    async def get_deletion_request(self, request_id: int) -> dict[str, Any] | None:
        async with self.lock:
            row = self._conn().execute("SELECT * FROM deletion_requests WHERE id = ?", (request_id,)).fetchone()
            return dict(row) if row else None

    async def list_pending_deletion_requests(self) -> list[dict[str, Any]]:
        async with self.lock:
            rows = self._conn().execute(
                "SELECT * FROM deletion_requests WHERE status = 'pending' ORDER BY id DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    async def set_deletion_request_status(self, request_id: int, status: str) -> bool:
        async with self.lock:
            cursor = self._conn().execute(
                "UPDATE deletion_requests SET status = ? WHERE id = ? AND status = 'pending'",
                (status, request_id),
            )
            self._conn().commit()
            return cursor.rowcount == 1

    async def count_pending(self) -> int:
        async with self.lock:
            row = self._conn().execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE status = 'pending'"
            ).fetchone()
            return int(row["n"])
