"""Archive SQLite schema, connect, and meta. Only the current schema opens."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telex.errors import NotFoundError, PolicyError
from telex.state_paths import (
    connect_readonly_sqlite,
    create_private,
    ensure_state_dir,
    restrict_file,
)

SCHEMA_VERSION = 12
DB_NAME = "archive.db"
TRANSCRIBABLE_MEDIA_KINDS = ("voice", "video_note")
NO_TRANSCRIPT_MARKER = "no_transcript no transcript"
BUSY_TIMEOUT_MS = 5_000
ARCHIVE_FRESH_SECONDS = 120
LISTENER_FRESH_SECONDS = 1020

_FTS_TOKENIZER = 'tokenize = "unicode61 remove_diacritics 2"'


def _casefold(value: str | None) -> str | None:
    return value.casefold() if value is not None else None


_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    account_user_id INTEGER NOT NULL,
    account_alias TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_sync (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    changes_cursor TEXT,
    gap_json TEXT,
    last_sync_at TEXT,
    last_reconcile_at TEXT,
    reconcile_json TEXT,
    private_enum_json TEXT,
    pending_catchups_json TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    peer_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    date TEXT,
    from_id INTEGER,
    text TEXT,
    edited_at TEXT,
    payload TEXT NOT NULL,
    PRIMARY KEY (peer_id, message_id)
);
CREATE TABLE IF NOT EXISTS revisions (
    peer_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    edited_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (peer_id, message_id, edited_at)
);
CREATE TABLE IF NOT EXISTS tombstones (
    peer_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    deleted_at TEXT NOT NULL,
    PRIMARY KEY (peer_id, message_id)
);
CREATE TABLE IF NOT EXISTS transcripts (
    peer_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    text TEXT,
    model TEXT,
    model_version TEXT,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    media_path TEXT,
    media_kind TEXT,
    media_attempts INTEGER NOT NULL DEFAULT 0,
    media_status TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT,
    PRIMARY KEY (peer_id, message_id)
);
CREATE TABLE IF NOT EXISTS scope (
    peer_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT,
    username TEXT,
    chat_ref TEXT,
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_state (
    peer_id INTEGER PRIMARY KEY,
    oldest_id INTEGER,
    newest_id INTEGER,
    last_backfill_at TEXT,
    last_sync_at TEXT,
    last_error TEXT,
    more INTEGER NOT NULL DEFAULT 0,
    kind TEXT,
    title TEXT,
    username TEXT,
    chat_ref TEXT,
    channel_pts INTEGER
);
CREATE TABLE IF NOT EXISTS fts_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    aligned INTEGER NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    transcript,
    peer_id UNINDEXED,
    message_id UNINDEXED,
    {_FTS_TOKENIZER}
);
"""

_INDEXES = {
    "idx_messages_message_id": "messages(message_id)",
    "idx_messages_date": "messages(date)",
    "idx_messages_peer_date": "messages(peer_id, date, message_id)",
    "idx_transcripts_media_queue": "transcripts(media_status, media_kind)",
    "idx_transcripts_status": "transcripts(status, attempts)",
}
_INDEX_SQL = tuple(
    f"CREATE INDEX IF NOT EXISTS {name} ON {target}"
    for name, target in _INDEXES.items()
)


def fts_rowid_aligned(conn: sqlite3.Connection) -> bool:
    """True when `fts_meta` confirms `messages_fts.rowid == messages.rowid`."""
    try:
        row = conn.execute("SELECT aligned FROM fts_meta WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None or not row[0]:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM messages_fts "
            "WHERE rowid > COALESCE((SELECT MAX(rowid) FROM messages), 0) LIMIT 1"
        ).fetchone()
        is None
    )


def mark_fts_unaligned(conn: sqlite3.Connection) -> None:
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute("UPDATE fts_meta SET aligned = 0 WHERE id = 1")


def _ensure_indexes(conn: sqlite3.Connection, *, verify: bool = True) -> None:
    existing = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    cols = {row[1] for row in conn.execute("PRAGMA table_info(sync_state)").fetchall()}
    need_indexes = not (_INDEXES.keys() <= existing)
    need_channel_pts = "channel_pts" not in cols
    aligned = fts_rowid_aligned(conn)
    need_fts_check = verify or not aligned
    if not need_indexes and not need_channel_pts and not need_fts_check:
        return
    need_fts_align = False
    if need_fts_check:
        need_fts_align = (
            conn.execute(
                "SELECT 1 FROM messages_fts AS f "
                "LEFT JOIN messages AS m ON m.rowid = f.rowid "
                "WHERE m.rowid IS NULL "
                "OR m.peer_id != f.peer_id "
                "OR m.message_id != f.message_id LIMIT 1"
            ).fetchone()
            is not None
        )
    need_fts_flag = need_fts_align or not aligned
    if not need_indexes and not need_channel_pts and not need_fts_flag:
        return
    with conn:
        if need_channel_pts:
            conn.execute("ALTER TABLE sync_state ADD COLUMN channel_pts INTEGER")
        if need_indexes:
            for statement in _INDEX_SQL:
                conn.execute(statement)
        if need_fts_align:
            conn.execute("DELETE FROM messages_fts")
            conn.execute(
                "INSERT INTO messages_fts("
                "rowid, text, transcript, peer_id, message_id) "
                "SELECT m.rowid, telex_fold_yo(COALESCE(m.text, '')), "
                "CASE WHEN t.text IS NOT NULL AND t.text != '' "
                "THEN telex_fold_yo(t.text) "
                "WHEN t.status = 'no_transcript' THEN ? ELSE '' END, "
                "m.peer_id, m.message_id "
                "FROM messages AS m "
                "LEFT JOIN transcripts AS t "
                "ON t.peer_id = m.peer_id AND t.message_id = m.message_id",
                (NO_TRANSCRIPT_MARKER,),
            )
        if need_fts_flag:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fts_meta ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "aligned INTEGER NOT NULL)"
            )
            conn.execute("INSERT OR REPLACE INTO fts_meta(id, aligned) VALUES (1, 1)")


def fold_yo(text: str) -> str:
    """Map Cyrillic yo→ye for FTS indexing/queries.

    SQLite's ``unicode61 remove_diacritics 2`` folds Latin diacritics but does
    not treat Cyrillic ``ё`` as ``е`` + diaeresis on current libsqlite builds,
    so archive search applies this thin fold at FTS write and MATCH time.
    ``messages.text`` stays unmodified.
    """
    return text.replace("ё", "е").replace("Ё", "Е")


_JOURNAL_MODE = "WAL"
_SYNCHRONOUS = "NORMAL"


def connect_readonly(path: Path, *, timeout: float = 2.0) -> sqlite3.Connection:
    """Open an existing archive DB read-only using a percent-encoded URI."""
    return connect_readonly_sqlite(path, timeout=timeout)


def connect(path: Path, *, verify: bool = True) -> sqlite3.Connection:
    """Open (or create) an archive DB with WAL pragmas and current schema.

    Concurrent sync + search/transcribe on the same file is supported at the
    SQLite level via WAL + ``busy_timeout``; writers still serialize. Prefer
    one sync writer at a time.

    ``verify`` runs ``PRAGMA integrity_check``, which reads every page of the
    file. Writers keep it so they never add to a damaged store; a reader passes
    ``verify=False`` and meets damage as the ``sqlite3.DatabaseError`` its
    query raises, which `reading` turns into the same refusal.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    created = not path.exists()
    create_private(path)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.create_function("telex_casefold", 1, _casefold)
    conn.create_function("telex_fold_yo", 1, fold_yo)
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute(f"PRAGMA journal_mode={_JOURNAL_MODE}")
        conn.execute(f"PRAGMA synchronous={_SYNCHRONOUS}")
        conn.execute("PRAGMA foreign_keys=ON")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if created or version == 0:
            conn.executescript(_SCHEMA_SQL)
            for statement in _INDEX_SQL:
                conn.execute(statement)
            conn.execute("INSERT OR REPLACE INTO fts_meta(id, aligned) VALUES (1, 1)")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
        elif version != SCHEMA_VERSION:
            conn.close()
            raise PolicyError(
                f"archive store {path.name} has unsupported schema version "
                f"{version}; expected {SCHEMA_VERSION}. A store older than "
                "that needs a telex release from before November 2026 to "
                "upgrade it first"
            )
        else:
            with contextlib.suppress(sqlite3.OperationalError):
                _ensure_indexes(conn, verify=verify)
        if verify:
            _require_integrity(conn, path)
    except PolicyError:
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise PolicyError(
            f"archive store {path.name} is corrupted; manual repair is required"
        ) from exc
    _restrict_sidecars(path)
    return conn


@contextlib.contextmanager
def reading(path: Path) -> Generator[None]:
    """Report a damaged store met by a read as the refusal `connect` gives."""
    try:
        yield
    except sqlite3.DatabaseError as exc:
        if isinstance(exc, sqlite3.OperationalError) and not _is_damage(exc):
            raise
        raise PolicyError(
            f"archive store {path.name} is corrupted; manual repair is required"
        ) from exc


def _is_damage(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "malformed" in text or "not a database" in text


def integrity_report(conn: sqlite3.Connection) -> str:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if len(rows) == 1 and rows[0][0] == "ok":
        return "ok"
    return "; ".join(str(row[0]) for row in rows)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _require_integrity(conn: sqlite3.Connection, path: Path) -> None:
    report = integrity_report(conn)
    if report != "ok":
        conn.close()
        raise PolicyError(
            f"archive store {path.name} failed integrity check ({report}); "
            "manual repair is required"
        )


def _restrict_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            restrict_file(sidecar)


def ensure_meta(
    conn: sqlite3.Connection,
    *,
    account_user_id: int,
    account_alias: str,
) -> bool:
    """Bind or verify store identity; True when a new meta row was written."""
    row = conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()
    now = datetime.now(UTC).isoformat()
    if row is None:
        with conn:
            conn.execute(
                "INSERT INTO meta(id, account_user_id, account_alias, created_at) "
                "VALUES (1, ?, ?, ?)",
                (account_user_id, account_alias, now),
            )
        return True
    if int(row["account_user_id"]) != account_user_id:
        raise PolicyError(
            f"archive store is bound to account user_id {row['account_user_id']}; "
            f"live session is {account_user_id} — refusing to merge"
        )
    if str(row["account_alias"]) != account_alias:
        raise PolicyError(
            f"archive store is bound to alias {row['account_alias']!r}; "
            f"selected alias is {account_alias!r} — refusing to merge"
        )
    return False


def read_meta(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()
    if row is None:
        raise NotFoundError("archive store is not initialized; run: tg archive init")
    return {
        "account_user_id": int(row["account_user_id"]),
        "account_alias": str(row["account_alias"]),
        "created_at": str(row["created_at"]),
    }


def require_bound_alias(conn: sqlite3.Connection, alias: str) -> dict[str, Any]:
    meta = read_meta(conn)
    if meta["account_alias"] != alias:
        raise PolicyError(
            f"archive store is bound to alias {meta['account_alias']!r}; "
            f"selected alias is {alias!r} — refusing to merge"
        )
    return meta


def require_bound_user(
    conn: sqlite3.Connection, user_id: int, alias: str
) -> dict[str, Any]:
    meta = require_bound_alias(conn, alias)
    if meta["account_user_id"] != user_id:
        raise PolicyError(
            f"archive store is bound to account user_id {meta['account_user_id']}; "
            f"live session is {user_id} — refusing to merge"
        )
    return meta


def db_path_for(account_dir: Path) -> Path:
    return account_dir / DB_NAME


def ensure_account_dir(root: Path, alias: str) -> Path:
    """Create ``root/alias`` at 0700 (and repair modes under the archive root)."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if root.stat().st_mode & 0o777 != 0o700:
            root.chmod(0o700)
    except OSError:
        pass
    path = root / alias
    path.mkdir(mode=0o700, exist_ok=True)
    try:
        if path.stat().st_mode & 0o777 != 0o700:
            path.chmod(0o700)
    except OSError:
        pass
    return path


def default_archive_root() -> Path:
    return ensure_state_dir("archive")
