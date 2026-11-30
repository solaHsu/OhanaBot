"""An independent incoming-message archive for one connected account."""

import hashlib
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class IncomingMessage:
    channel_type: str
    channel_id: str
    message_id: str
    sender_id: str
    occurred_at: int | None  # Unix milliseconds
    text: str
    images: tuple[str, ...]  # Adapter-specific resource references


def archive_path(workspace: Path, app: str, account: str) -> Path:
    key = hashlib.sha256(account.encode("utf-8")).hexdigest()[:32]
    return workspace.with_suffix(workspace.suffix + ".apps") / app / key / "events.sqlite3"


class Inbox:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY,
                    channel_type TEXT NOT NULL, channel_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL, occurred_at INTEGER, received_at TEXT NOT NULL,
                    text TEXT NOT NULL,
                    UNIQUE (channel_type, channel_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY, message_row INTEGER NOT NULL REFERENCES messages(id),
                    position INTEGER NOT NULL, reference TEXT,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, mime_type TEXT, content BLOB,
                    UNIQUE (message_row, position)
                );
                CREATE INDEX IF NOT EXISTS pending_images ON images(state, retry_at, id);
                CREATE TABLE IF NOT EXISTS sync_cursors (
                    channel_type TEXT NOT NULL, channel_id TEXT NOT NULL,
                    opened_at INTEGER NOT NULL, cursor INTEGER NOT NULL,
                    PRIMARY KEY (channel_type, channel_id)
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def append(self, message: IncomingMessage) -> None:
        with closing(self._connect()) as db, db:
            row = db.execute("""
                INSERT INTO messages (channel_type, channel_id, message_id, sender_id, occurred_at, received_at, text)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (channel_type, channel_id, message_id) DO NOTHING
                RETURNING id
            """, (message.channel_type, message.channel_id, message.message_id, message.sender_id,
                  message.occurred_at, datetime.now(timezone.utc).isoformat(), message.text)).fetchone()
            if row:
                db.executemany("""
                    INSERT INTO images (message_row, position, reference, state) VALUES (?, ?, ?, ?)
                """, [(row[0], index, ref or None, "pending" if ref else "failed")
                      for index, ref in enumerate(message.images)])

    def next_image(self) -> tuple[int, str, str, int] | None:
        with closing(self._connect()) as db:
            return db.execute("""
                SELECT images.id, messages.message_id, images.reference, images.attempts
                FROM images JOIN messages ON messages.id = images.message_row
                WHERE images.state = 'pending' AND images.retry_at <= ?
                ORDER BY images.retry_at, images.id LIMIT 1
            """, (time.time(),)).fetchone()

    def sync_cursor(self, kind: str, channel: str) -> tuple[int, int] | None:
        with closing(self._connect()) as db:
            return db.execute("SELECT opened_at, cursor FROM sync_cursors WHERE channel_type = ? AND channel_id = ?",
                              (kind, channel)).fetchone()

    def save_cursor(self, kind: str, channel: str, opened_at: int, cursor: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO sync_cursors VALUES (?, ?, ?, ?)
                ON CONFLICT (channel_type, channel_id) DO UPDATE SET
                    cursor = CASE WHEN opened_at = excluded.opened_at THEN MAX(cursor, excluded.cursor)
                                  ELSE excluded.cursor END,
                    opened_at = excluded.opened_at
                WHERE opened_at <= excluded.opened_at
            """, (kind, channel, opened_at, cursor))

    def store_image(self, row: int, mime_type: str, content: bytes) -> None:
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE images SET state = 'stored', reference = NULL, mime_type = ?, content = ?
                WHERE id = ? AND state = 'pending'
            """, (mime_type, content, row))

    def image_failed(self, row: int, attempts: int, *, retry: bool) -> None:
        retry = retry and attempts < 3
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE images SET state = ?, attempts = ?, retry_at = ?,
                    reference = CASE WHEN ? THEN reference ELSE NULL END
                WHERE id = ? AND state = 'pending'
            """, ("pending" if retry else "failed", attempts, time.time() + 2 ** attempts, retry, row))


def archive_stats(path: Path) -> dict:
    stats = {"messages": 0, "images": 0, "pending_images": 0, "failed_images": 0, "last_message_at": None}
    if path.is_file():
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)) as db:
            stats["messages"] = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            row = db.execute("SELECT received_at FROM messages ORDER BY id DESC LIMIT 1").fetchone()
            stats["last_message_at"] = row[0] if row else None
            for state, count in db.execute("SELECT state, COUNT(*) FROM images GROUP BY state"):
                key = {"stored": "images", "pending": "pending_images", "failed": "failed_images"}[state]
                stats[key] = count
    return stats
