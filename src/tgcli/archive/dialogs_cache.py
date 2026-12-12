"""Local dialog list cache stored inside archive.db.

Live ``tg dialogs`` calls persist their top-N snapshot here when the account
has an ``archive.db`` and is not in readonly mode. Subsequent ``tg dialogs``
calls (without ``--live`` or ``--unread-only``) can then answer locally in a
few milliseconds whenever both the archive and dialog cache are fresh, while
live pushes bump ``last_message_at`` and ``unread`` in place.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime
from typing import Any

from tgcli import safety
from tgcli.archive import store as store_mod
from tgcli.commands import archive as archive_commands
from tgcli.commands.dialogs import format_preview
from tgcli.errors import ConfigError, PolicyError
from tgcli.read_receipts import ReadWatermarks

DIALOGS_CACHE_FRESH_SECONDS = 300

_CACHE_SQL = """
CREATE TABLE IF NOT EXISTS dialogs_cache (
    peer_id INTEGER PRIMARY KEY,
    rank INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    username TEXT,
    unread INTEGER NOT NULL DEFAULT 0,
    mentions INTEGER NOT NULL DEFAULT 0,
    last_message_at TEXT,
    updated_at TEXT NOT NULL,
    read_inbox_max_id INTEGER,
    read_outbox_max_id INTEGER,
    last_message_out INTEGER,
    last_message_preview TEXT
);
CREATE TABLE IF NOT EXISTS dialogs_cache_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated_at TEXT NOT NULL,
    fetched_limit INTEGER NOT NULL,
    has_more INTEGER NOT NULL
);
"""


def _opt_watermark(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _opt_bool_int(value: object) -> int | None:
    if isinstance(value, bool):
        return int(value)
    return None


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_CACHE_SQL)
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(dialogs_cache)").fetchall()
    }
    for column, col_type in (
        ("read_inbox_max_id", "INTEGER"),
        ("read_outbox_max_id", "INTEGER"),
        ("last_message_out", "INTEGER"),
        ("last_message_preview", "TEXT"),
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE dialogs_cache ADD COLUMN {column} {col_type}")


def save_dialogs(
    alias: str,
    dialogs: list[dict[str, Any]],
    *,
    fetched_limit: int,
    has_more: bool,
) -> None:
    """Persist a full-filter live ``tg dialogs`` snapshot into ``archive.db``."""
    try:
        if safety.readonly_env():
            return
    except ConfigError:
        return
    path = archive_commands.db_path(alias)
    if not path.is_file():
        return
    try:
        conn = store_mod.connect(path, verify=False)
    except (PolicyError, sqlite3.Error, OSError):
        return
    now = datetime.now(UTC).isoformat()
    try:
        ensure_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM dialogs_cache")
        conn.executemany(
            "INSERT INTO dialogs_cache("
            "peer_id, rank, name, kind, username, unread, mentions, "
            "last_message_at, updated_at, read_inbox_max_id, read_outbox_max_id, "
            "last_message_out, last_message_preview"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    int(item["id"]),
                    index,
                    str(item.get("name") or ""),
                    str(item.get("kind") or "user"),
                    item.get("username"),
                    int(item.get("unread") or 0),
                    int(item.get("mentions") or 0),
                    item.get("last_message_at"),
                    now,
                    _opt_watermark(item.get("read_inbox_max_id")),
                    _opt_watermark(item.get("read_outbox_max_id")),
                    _opt_bool_int(item.get("last_message_out")),
                    format_preview(item.get("last_message_preview")),
                )
                for index, item in enumerate(dialogs)
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO dialogs_cache_meta("
            "id, updated_at, fetched_limit, has_more"
            ") VALUES (1, ?, ?, ?)",
            (now, int(fetched_limit), int(bool(has_more))),
        )
        conn.commit()
    except (sqlite3.Error, ValueError, KeyError):
        if conn.in_transaction:
            conn.rollback()
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()


def touch_dialog(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    last_message_at: str | None,
    outgoing: bool,
    preview: str | None = None,
) -> None:
    """Update an existing cached dialog row on a live push (inside caller tx)."""
    if not last_message_at:
        return
    now = datetime.now(UTC).isoformat()
    delta = 0 if outgoing else 1
    out_flag = int(bool(outgoing))
    formatted_preview = format_preview(preview)
    try:
        conn.execute(
            "UPDATE dialogs_cache SET "
            "last_message_out = CASE "
            "WHEN last_message_at IS NULL OR ? >= last_message_at THEN ? "
            "ELSE last_message_out END, "
            "last_message_preview = CASE "
            "WHEN last_message_at IS NULL OR ? >= last_message_at THEN ? "
            "ELSE last_message_preview END, "
            "last_message_at = CASE "
            "WHEN last_message_at IS NULL OR ? > last_message_at THEN ? "
            "ELSE last_message_at END, "
            "unread = unread + ?, updated_at = ? "
            "WHERE peer_id = ?",
            (
                last_message_at,
                out_flag,
                last_message_at,
                formatted_preview,
                last_message_at,
                last_message_at,
                delta,
                now,
                peer_id,
            ),
        )
        return
    except sqlite3.OperationalError:
        pass
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute(
            "UPDATE dialogs_cache SET "
            "last_message_at = CASE "
            "WHEN last_message_at IS NULL OR ? > last_message_at THEN ? "
            "ELSE last_message_at END, "
            "unread = unread + ?, updated_at = ? "
            "WHERE peer_id = ?",
            (last_message_at, last_message_at, delta, now, peer_id),
        )


def invalidate_top_message(conn: sqlite3.Connection, peer_id: int) -> None:
    """Clear cached top-message direction and preview after a delete."""
    now = datetime.now(UTC).isoformat()
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute(
            "UPDATE dialogs_cache SET "
            "last_message_out = NULL, last_message_preview = NULL, updated_at = ? "
            "WHERE peer_id = ?",
            (now, peer_id),
        )


def mark_read(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    still_unread_count: int,
    max_id: int | None = None,
) -> None:
    """Update cached unread count and inbox watermark (inside caller tx)."""
    now = datetime.now(UTC).isoformat()
    unread = max(int(still_unread_count), 0)
    if max_id is not None:
        wm = max(int(max_id), 0)
        try:
            conn.execute(
                "UPDATE dialogs_cache SET unread = ?, "
                "read_inbox_max_id = CASE "
                "WHEN read_inbox_max_id IS NULL OR ? > read_inbox_max_id THEN ? "
                "ELSE read_inbox_max_id END, "
                "updated_at = ? WHERE peer_id = ?",
                (unread, wm, wm, now, peer_id),
            )
            return
        except sqlite3.OperationalError:
            pass
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute(
            "UPDATE dialogs_cache SET unread = ?, updated_at = ? WHERE peer_id = ?",
            (unread, now, peer_id),
        )


def mark_outbox_read(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    max_id: int,
) -> None:
    """Advance cached outbox watermark on an outbox read push (inside caller tx)."""
    now = datetime.now(UTC).isoformat()
    wm = max(int(max_id), 0)
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute(
            "UPDATE dialogs_cache SET "
            "read_outbox_max_id = CASE "
            "WHEN read_outbox_max_id IS NULL OR ? > read_outbox_max_id THEN ? "
            "ELSE read_outbox_max_id END, "
            "updated_at = ? WHERE peer_id = ?",
            (wm, wm, now, peer_id),
        )


def invalidate_watermarks(conn: sqlite3.Connection) -> None:
    """Clear cached read watermarks after an update gap so reads return unknown."""
    with contextlib.suppress(sqlite3.OperationalError):
        with conn:
            conn.execute(
                "UPDATE dialogs_cache SET "
                "read_inbox_max_id = NULL, read_outbox_max_id = NULL"
            )


def refresh_watermarks(
    conn: sqlite3.Connection,
    updates: list[tuple[int, int, int | None, int | None]],
) -> None:
    """Refresh unread counts and watermarks on cached rows from a live dialogs pass."""
    if not updates:
        return
    now = datetime.now(UTC).isoformat()
    with contextlib.suppress(sqlite3.OperationalError):
        with conn:
            conn.executemany(
                "UPDATE dialogs_cache SET unread = ?, read_inbox_max_id = ?, "
                "read_outbox_max_id = ?, updated_at = ? WHERE peer_id = ?",
                [
                    (
                        max(int(unread), 0),
                        _opt_watermark(read_inbox),
                        _opt_watermark(read_outbox),
                        now,
                        int(peer_id),
                    )
                    for peer_id, unread, read_inbox, read_outbox in updates
                ],
            )


def get_watermarks(
    conn: sqlite3.Connection,
    peer_id: int,
) -> ReadWatermarks | None:
    """Read cached inbox and outbox watermarks for one peer without modifying the DB."""
    try:
        row = conn.execute(
            "SELECT read_inbox_max_id, read_outbox_max_id "
            "FROM dialogs_cache WHERE peer_id = ?",
            (peer_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return ReadWatermarks(
        read_inbox_max_id=_opt_watermark(row[0]),
        read_outbox_max_id=_opt_watermark(row[1]),
    )
