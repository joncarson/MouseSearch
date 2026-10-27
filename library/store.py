"""
SQLite store for the book library: the book index, reading progress from
KOReader (KOSync) and the Kobo, device logins, and what the Kobo has been sent.

One connection guarded by a lock; every query is short, so callers on the event
loop use it directly and the long folder scan runs in a thread.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY,
    group_key TEXT NOT NULL UNIQUE,      -- rel_dir, or rel_dir + '//' + stem when a folder holds several books
    rel_dir TEXT NOT NULL,
    primary_file TEXT NOT NULL,          -- path relative to the library root
    formats TEXT NOT NULL DEFAULT '[]',  -- JSON list of {"file","format","size"}
    file_format TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    file_mtime REAL NOT NULL DEFAULT 0,
    ko_hash TEXT,
    title TEXT NOT NULL DEFAULT '',
    title_sort TEXT NOT NULL DEFAULT '',
    authors TEXT NOT NULL DEFAULT '[]',
    author_sort TEXT NOT NULL DEFAULT '',
    series TEXT NOT NULL DEFAULT '',
    series_index REAL,
    published TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    publisher TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '',
    isbn TEXT NOT NULL DEFAULT '',
    cover_file TEXT NOT NULL DEFAULT '', -- cover image relative to the library root, '' = extract from the epub
    added_at REAL NOT NULL,
    updated_at REAL NOT NULL,            -- bumps when metadata/file changes (Kobo re-sends metadata)
    sync_enabled INTEGER NOT NULL DEFAULT 0,
    missing_since REAL                   -- set when the files vanish; row kept so the Kobo gets a removal
);
CREATE INDEX IF NOT EXISTS books_ko_hash ON books(ko_hash);

CREATE TABLE IF NOT EXISTS book_hashes (    -- every KOReader fingerprint a book has had
    hash TEXT PRIMARY KEY,
    book_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS kosync_users (
    username TEXT PRIMARY KEY,
    password_md5 TEXT NOT NULL,
    owner TEXT NOT NULL                    -- library user whose progress this login reads/writes
);

CREATE TABLE IF NOT EXISTS opds_users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL            -- bcrypt
);

CREATE TABLE IF NOT EXISTS kobo_tokens (
    token TEXT PRIMARY KEY,
    owner TEXT NOT NULL
);

-- Raw KOSync documents, exactly as a stock KOSync server stores them.
CREATE TABLE IF NOT EXISTS kosync_progress (
    owner TEXT NOT NULL,
    document TEXT NOT NULL,
    progress TEXT,
    percentage REAL,
    device TEXT,
    device_id TEXT,
    timestamp INTEGER NOT NULL,
    PRIMARY KEY (owner, document)
);

-- Kobo reading state per entitlement, as the Kobo last sent it (JSON blobs).
CREATE TABLE IF NOT EXISTS kobo_state (
    owner TEXT NOT NULL,
    book_id INTEGER NOT NULL,
    state TEXT NOT NULL,
    received_at REAL NOT NULL,
    sent_at REAL,                          -- last time we pushed a KOSync-derived bookmark to the Kobo
    PRIMARY KEY (owner, book_id)
);

-- What each Kobo token currently has (or is about to have) on the device.
CREATE TABLE IF NOT EXISTS kobo_device_books (
    token TEXT NOT NULL,
    book_id INTEGER NOT NULL,
    synced_version REAL NOT NULL,
    PRIMARY KEY (token, book_id)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

BOOK_JSON_FIELDS = ("authors", "formats")


class LibraryStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(SCHEMA)

    # --- generic helpers ---------------------------------------------------
    def execute(self, sql: str, params=()):
        with self.lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params=()) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def query_one(self, sql: str, params=()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def transaction(self):
        store = self

        class _Tx:
            def __enter__(self):
                store.lock.acquire()
                store.conn.execute("BEGIN IMMEDIATE")
                return store.conn

            def __exit__(self, exc_type, exc, tb):
                try:
                    store.conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    store.lock.release()
                return False

        return _Tx()

    def get_meta(self, key: str, default=None):
        row = self.query_one("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value):
        self.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))

    # --- books ---------------------------------------------------------------
    @staticmethod
    def decode_book(row: dict | None) -> dict | None:
        if row is None:
            return None
        for field in BOOK_JSON_FIELDS:
            try:
                row[field] = json.loads(row.get(field) or "[]")
            except ValueError:
                row[field] = []
        return row

    def book(self, book_id: int, *, include_missing: bool = False) -> dict | None:
        sql = "SELECT * FROM books WHERE id=?" + ("" if include_missing else " AND missing_since IS NULL")
        return self.decode_book(self.query_one(sql, (book_id,)))

    def books(self, *, include_missing: bool = False) -> list[dict]:
        sql = "SELECT * FROM books" + ("" if include_missing else " WHERE missing_since IS NULL")
        return [self.decode_book(row) for row in self.query(sql)]

    def book_by_hash(self, document: str) -> dict | None:
        row = self.query_one(
            "SELECT b.* FROM book_hashes h JOIN books b ON b.id=h.book_id WHERE h.hash=? AND b.missing_since IS NULL",
            (document.lower(),),
        )
        return self.decode_book(row)

    def set_sync(self, book_id: int, enabled: bool) -> bool:
        cur = self.execute("UPDATE books SET sync_enabled=? WHERE id=? AND missing_since IS NULL",
                           (1 if enabled else 0, book_id))
        return cur.rowcount > 0

    def next_book_id(self) -> int:
        floor = int(self.get_meta("id_floor", 0) or 0)
        row = self.query_one("SELECT MAX(id) AS m FROM books")
        return max(floor, (row["m"] or 0)) + 1

    # --- progress ------------------------------------------------------------
    def kosync_get(self, owner: str, document: str) -> dict | None:
        return self.query_one("SELECT * FROM kosync_progress WHERE owner=? AND document=?", (owner, document.lower()))

    def kosync_put(self, owner: str, document: str, progress, percentage, device, device_id, timestamp=None) -> int:
        timestamp = int(timestamp or time.time())
        self.execute(
            """INSERT INTO kosync_progress(owner,document,progress,percentage,device,device_id,timestamp)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(owner,document) DO UPDATE SET progress=excluded.progress, percentage=excluded.percentage,
                 device=excluded.device, device_id=excluded.device_id, timestamp=excluded.timestamp""",
            (owner, document.lower(), progress, percentage, device, device_id, timestamp),
        )
        return timestamp

    def kosync_latest_for_book(self, owner: str, book_id: int) -> dict | None:
        return self.query_one(
            """SELECT p.* FROM kosync_progress p JOIN book_hashes h ON h.hash=p.document
               WHERE p.owner=? AND h.book_id=? ORDER BY p.timestamp DESC LIMIT 1""",
            (owner, book_id),
        )

    def kobo_state_get(self, owner: str, book_id: int) -> dict | None:
        row = self.query_one("SELECT * FROM kobo_state WHERE owner=? AND book_id=?", (owner, book_id))
        if row:
            row["state"] = json.loads(row["state"])
        return row

    def kobo_state_put(self, owner: str, book_id: int, state: dict, received_at: float | None = None):
        self.execute(
            """INSERT INTO kobo_state(owner,book_id,state,received_at) VALUES(?,?,?,?)
               ON CONFLICT(owner,book_id) DO UPDATE SET state=excluded.state, received_at=excluded.received_at""",
            (owner, book_id, json.dumps(state), received_at or time.time()),
        )

    def progress_summary(self, owner: str) -> dict[int, dict]:
        """Latest known progress per book for the library list: {book_id: {...}}."""
        summary: dict[int, dict] = {}
        for row in self.query(
            """SELECT h.book_id, p.percentage, p.device, p.timestamp FROM kosync_progress p
               JOIN book_hashes h ON h.hash=p.document WHERE p.owner=?""",
            (owner,),
        ):
            current = summary.get(row["book_id"])
            if current is None or row["timestamp"] > current["timestamp"]:
                summary[row["book_id"]] = {
                    "percent": round((row["percentage"] or 0) * 100, 1),
                    "device": row["device"] or "KOReader",
                    "timestamp": row["timestamp"],
                }
        for row in self.query("SELECT book_id, state, received_at FROM kobo_state WHERE owner=?", (owner,)):
            state = json.loads(row["state"])
            bookmark = state.get("CurrentBookmark") or {}
            status = (state.get("StatusInfo") or {}).get("Status")
            percent = bookmark.get("ProgressPercent")
            if percent is None and status == "Finished":
                percent = 100
            if percent is None:
                continue
            current = summary.get(row["book_id"])
            if current is None or row["received_at"] > current["timestamp"]:
                summary[row["book_id"]] = {"percent": float(percent), "device": "Kobo", "timestamp": row["received_at"]}
        return summary
