"""Archive transcript queue and FTS transcript column."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from tgcli.archive.peers import not_denied_clause
from tgcli.archive.schema import (
    NO_TRANSCRIPT_MARKER,
    fold_yo,
    mark_fts_unaligned,
)
from tgcli.errors import PolicyError


def _transcript_text(conn: sqlite3.Connection, peer_id: int, message_id: int) -> str:
    row = conn.execute(
        "SELECT text, status FROM transcripts WHERE peer_id = ? AND message_id = ?",
        (peer_id, message_id),
    ).fetchone()
    if row is None:
        return ""
    if row["text"]:
        return fold_yo(row["text"])
    if row["status"] == "no_transcript":
        return NO_TRANSCRIPT_MARKER
    return ""


def replace_fts_row(
    conn: sqlite3.Connection,
    peer_id: int,
    message_id: int,
    text: str | None,
    *,
    rowid: int | None = None,
) -> None:
    """Replace one FTS row without dropping its stored transcript."""
    if rowid is None:
        msg = conn.execute(
            "SELECT rowid FROM messages WHERE peer_id = ? AND message_id = ?",
            (peer_id, message_id),
        ).fetchone()
        rowid = int(msg["rowid"]) if msg is not None else None
    insert_rowid: int | None = None
    if rowid is not None:
        existing_fts = conn.execute(
            "SELECT peer_id, message_id FROM messages_fts WHERE rowid = ?",
            (rowid,),
        ).fetchone()
        if (
            existing_fts is not None
            and int(existing_fts["peer_id"]) == peer_id
            and int(existing_fts["message_id"]) == message_id
        ):
            conn.execute("DELETE FROM messages_fts WHERE rowid = ?", (rowid,))
            insert_rowid = rowid
        else:
            conn.execute(
                "DELETE FROM messages_fts WHERE peer_id = ? AND message_id = ?",
                (peer_id, message_id),
            )
            if existing_fts is None:
                insert_rowid = rowid
    else:
        conn.execute(
            "DELETE FROM messages_fts WHERE peer_id = ? AND message_id = ?",
            (peer_id, message_id),
        )
    transcript = _transcript_text(conn, peer_id, message_id)
    folded = fold_yo(text or "")
    if insert_rowid is not None:
        conn.execute(
            "INSERT INTO messages_fts(rowid, text, transcript, peer_id, message_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (insert_rowid, folded, transcript, peer_id, message_id),
        )
    else:
        conn.execute(
            "INSERT INTO messages_fts(text, transcript, peer_id, message_id) "
            "VALUES (?, ?, ?, ?)",
            (folded, transcript, peer_id, message_id),
        )
        mark_fts_unaligned(conn)


def refresh_fts_row(conn: sqlite3.Connection, peer_id: int, message_id: int) -> None:
    """Rebuild one FTS row from the stored message text and transcript."""
    message = conn.execute(
        "SELECT rowid, text FROM messages WHERE peer_id = ? AND message_id = ?",
        (peer_id, message_id),
    ).fetchone()
    replace_fts_row(
        conn,
        peer_id,
        message_id,
        message["text"] if message else "",
        rowid=int(message["rowid"]) if message else None,
    )


def ensure_transcript_queue(
    conn: sqlite3.Connection,
    peer_id: int,
    message_id: int,
    *,
    media_kind: str,
) -> None:
    """Create or enrich the queue row for one voice/video-note message."""
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO transcripts("
        "peer_id, message_id, text, model, model_version, status, attempts, "
        "updated_at, media_path, media_kind, media_attempts, media_status, last_error"
        ") VALUES (?, ?, NULL, NULL, NULL, 'pending', 0, ?, NULL, ?, 0, "
        "'pending', NULL) "
        "ON CONFLICT(peer_id, message_id) DO UPDATE SET "
        "media_kind = excluded.media_kind, updated_at = excluded.updated_at",
        (peer_id, message_id, now, media_kind),
    )


def transcript_row(
    conn: sqlite3.Connection, peer_id: int, message_id: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM transcripts WHERE peer_id = ? AND message_id = ?",
        (peer_id, message_id),
    ).fetchone()
    return _transcript_row(row) if row is not None else None


def _transcript_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "peer_id": int(row["peer_id"]),
        "message_id": int(row["message_id"]),
        "text": row["text"],
        "model": row["model"],
        "model_version": row["model_version"],
        "status": str(row["status"]),
        "attempts": int(row["attempts"]),
        "updated_at": str(row["updated_at"]),
        "media_path": row["media_path"],
        "media_kind": row["media_kind"],
        "media_attempts": int(row["media_attempts"]),
        "media_status": str(row["media_status"]),
        "last_error": row["last_error"],
    }


def list_transcript_queue(
    conn: sqlite3.Connection,
    *,
    limit: int,
    max_attempts: int,
    deny_chats: frozenset[int] | None = None,
) -> list[dict[str, Any]]:
    clause, denied = not_denied_clause("t.peer_id", deny_chats)
    rows = conn.execute(
        "SELECT t.*, m.date "
        "FROM transcripts AS t JOIN messages AS m "
        "ON m.peer_id = t.peer_id AND m.message_id = t.message_id "
        "WHERE t.status IN ('pending', 'retryable') "
        "AND t.media_status = 'done' AND t.media_path IS NOT NULL "
        "AND t.attempts < ? "
        f"AND {clause} "
        "ORDER BY m.date DESC, t.peer_id DESC, t.message_id DESC LIMIT ?",
        [max_attempts, *denied, limit],
    ).fetchall()
    return [_transcript_row(row) | {"date": row["date"]} for row in rows]


def exhaust_transcripts(
    conn: sqlite3.Connection,
    *,
    max_attempts: int,
    deny_chats: frozenset[int] | None = None,
) -> int:
    """Make rows that already spent this run's attempt cap terminal.

    A row a run with a higher `--max-attempts` left `retryable` is never
    queued at a lower cap; without this it stays `retryable` for good.
    Returns how many rows became `no_transcript`.
    """
    clause, denied = not_denied_clause("peer_id", deny_chats)
    rows = conn.execute(
        "SELECT peer_id, message_id FROM transcripts "
        f"WHERE status IN ('pending', 'retryable') AND attempts >= ? AND {clause}",
        [max_attempts, *denied],
    ).fetchall()
    now = datetime.now(UTC).isoformat()
    for row in rows:
        peer_id, message_id = int(row["peer_id"]), int(row["message_id"])
        conn.execute(
            "UPDATE transcripts SET status = 'no_transcript', updated_at = ? "
            "WHERE peer_id = ? AND message_id = ?",
            (now, peer_id, message_id),
        )
        refresh_fts_row(conn, peer_id, message_id)
    return len(rows)


def record_transcript_success(
    conn: sqlite3.Connection,
    peer_id: int,
    message_id: int,
    *,
    text: str,
    model: str,
    model_version: str,
) -> None:
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "UPDATE transcripts SET text = ?, model = ?, model_version = ?, "
        "status = 'done', last_error = NULL, updated_at = ? "
        "WHERE peer_id = ? AND message_id = ?",
        (text, model, model_version, now, peer_id, message_id),
    )
    refresh_fts_row(conn, peer_id, message_id)


def record_transcript_failure(
    conn: sqlite3.Connection,
    peer_id: int,
    message_id: int,
    *,
    status: str,
    error: str,
) -> None:
    if status not in {"retryable", "no_transcript"}:
        raise PolicyError(f"unsupported transcript failure status: {status}")
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "UPDATE transcripts SET attempts = attempts + 1, status = ?, "
        "last_error = ?, updated_at = ? WHERE peer_id = ? AND message_id = ?",
        (status, error, now, peer_id, message_id),
    )
    refresh_fts_row(conn, peer_id, message_id)


def transcript_status_counts(
    conn: sqlite3.Connection, *, deny_chats: frozenset[int] | None = None
) -> dict[str, int]:
    clause, denied = not_denied_clause("peer_id", deny_chats)
    counts = dict.fromkeys(("pending", "retryable", "done", "no_transcript"), 0)
    rows = conn.execute(
        "SELECT status, COUNT(*) AS count FROM transcripts "
        f"WHERE {clause} GROUP BY status",
        denied,
    ).fetchall()
    for row in rows:
        counts[str(row["status"])] = int(row["count"])
    return counts


def transcript_errors(
    conn: sqlite3.Connection,
    *,
    limit: int = 20,
    deny_chats: frozenset[int] | None = None,
) -> list[dict[str, Any]]:
    clause, denied = not_denied_clause("peer_id", deny_chats)
    rows = conn.execute(
        "SELECT peer_id, message_id, status, attempts, media_attempts, media_status, "
        "updated_at, last_error "
        f"FROM transcripts WHERE last_error IS NOT NULL AND {clause} "
        "ORDER BY updated_at DESC, peer_id DESC, message_id DESC LIMIT ?",
        [*denied, limit],
    ).fetchall()
    return [
        {
            "peer_id": int(row["peer_id"]),
            "message_id": int(row["message_id"]),
            "status": str(row["status"]),
            "attempts": int(row["attempts"]),
            "media_attempts": int(row["media_attempts"]),
            "media_status": str(row["media_status"]),
            "updated_at": str(row["updated_at"]),
            "error": str(row["last_error"]),
        }
        for row in rows
    ]
