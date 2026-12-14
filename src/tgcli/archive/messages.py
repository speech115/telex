"""Archive message rows, FTS text column, tombstones."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from tgcli.archive import transcripts as transcripts_mod
from tgcli.archive.peers import not_denied_clause
from tgcli.archive.schema import (
    TRANSCRIBABLE_MEDIA_KINDS,
    fold_yo,
    mark_fts_unaligned,
)


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def upsert_message(
    conn: sqlite3.Connection,
    peer_id: int,
    payload: dict[str, Any],
    *,
    media_kind: str | None = None,
) -> str:
    """Insert or update a message. Returns 'inserted' | 'updated' | 'unchanged'.

    Edits that change the stored payload append a revision of the previous body.
    """
    message_id = int(payload["id"])
    media_kind = media_kind or payload.get("media_kind")
    text = payload.get("text")
    date = payload.get("date")
    if (parsed_date := _parse_utc(date)) is not None:
        date = parsed_date.isoformat()
    edited_at = payload.get("edited_at")
    from_id = None
    from_block = payload.get("from")
    if isinstance(from_block, dict) and from_block.get("id") is not None:
        from_id = int(from_block["id"])
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    existing = conn.execute(
        "SELECT rowid, payload, edited_at FROM messages "
        "WHERE peer_id = ? AND message_id = ?",
        (peer_id, message_id),
    ).fetchone()
    if existing is None:
        cur = conn.execute(
            "INSERT INTO messages("
            "peer_id, message_id, date, from_id, text, edited_at, payload"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (peer_id, message_id, date, from_id, text, edited_at, body),
        )
        msg_rowid = cur.lastrowid
        occupied = (
            conn.execute(
                "SELECT 1 FROM messages_fts WHERE rowid = ?", (msg_rowid,)
            ).fetchone()
            is not None
            if msg_rowid is not None
            else True
        )
        if not occupied:
            conn.execute(
                "INSERT INTO messages_fts("
                "rowid, text, transcript, peer_id, message_id"
                ") VALUES (?, ?, '', ?, ?)",
                (msg_rowid, fold_yo(text or ""), peer_id, message_id),
            )
        else:
            conn.execute(
                "INSERT INTO messages_fts(text, transcript, peer_id, message_id) "
                "VALUES (?, '', ?, ?)",
                (fold_yo(text or ""), peer_id, message_id),
            )
            mark_fts_unaligned(conn)
    if existing is None or existing["payload"] == body:
        if media_kind in TRANSCRIBABLE_MEDIA_KINDS:
            transcripts_mod.ensure_transcript_queue(
                conn, peer_id, message_id, media_kind=media_kind
            )
        return "inserted" if existing is None else "unchanged"
    if date is None and text is None:
        return "unchanged"
    existing_edited = _parse_utc(existing["edited_at"])
    if existing_edited is not None:
        incoming_edited = _parse_utc(edited_at)
        if incoming_edited is None or incoming_edited < existing_edited:
            return "unchanged"
    recorded_at = datetime.now(UTC).isoformat()
    base_rev_key = existing["edited_at"] or recorded_at
    rev_key = base_rev_key
    seq = 0
    while True:
        prior = conn.execute(
            "SELECT payload FROM revisions "
            "WHERE peer_id = ? AND message_id = ? AND edited_at = ?",
            (peer_id, message_id, rev_key),
        ).fetchone()
        if prior is None or prior["payload"] == existing["payload"]:
            break
        seq += 1
        rev_key = f"{base_rev_key}#{recorded_at}#{seq}"
    conn.execute(
        "INSERT OR IGNORE INTO revisions("
        "peer_id, message_id, edited_at, payload, recorded_at"
        ") VALUES (?, ?, ?, ?, ?)",
        (peer_id, message_id, rev_key, existing["payload"], recorded_at),
    )
    conn.execute(
        "UPDATE messages SET date = ?, from_id = ?, text = ?, edited_at = ?, "
        "payload = ? WHERE peer_id = ? AND message_id = ?",
        (date, from_id, text, edited_at, body, peer_id, message_id),
    )
    transcripts_mod.replace_fts_row(
        conn, peer_id, message_id, text, rowid=int(existing["rowid"])
    )
    if media_kind in TRANSCRIBABLE_MEDIA_KINDS:
        transcripts_mod.ensure_transcript_queue(
            conn, peer_id, message_id, media_kind=media_kind
        )
    return "updated"


def insert_tombstone(
    conn: sqlite3.Connection,
    peer_id: int,
    message_id: int,
) -> bool:
    """Insert a deletion tombstone. Returns True when a new row was written."""
    when = datetime.now(UTC).isoformat()
    before = conn.execute(
        "SELECT 1 FROM tombstones WHERE peer_id = ? AND message_id = ?",
        (peer_id, message_id),
    ).fetchone()
    conn.execute(
        "INSERT OR IGNORE INTO tombstones(peer_id, message_id, deleted_at) "
        "VALUES (?, ?, ?)",
        (peer_id, message_id, when),
    )
    return before is None


def find_message_peers(
    conn: sqlite3.Connection,
    message_ids: list[int],
) -> list[tuple[int, int]]:
    """Return ``(peer_id, message_id)`` rows present for the given ids.

    Peer-less private deletes only come from common difference (users /
    basic groups). Channel/supergroup ids use the ``-100…`` marked space
    and must not be tombstoned by id collision alone.
    """
    if not message_ids:
        return []
    placeholders = ",".join("?" for _ in message_ids)
    params: list[int] = [int(mid) for mid in message_ids] + [-(10**12)]
    rows = conn.execute(
        f"SELECT peer_id, message_id FROM messages "
        f"WHERE message_id IN ({placeholders}) AND peer_id > ?",
        params,
    ).fetchall()
    return [(int(row["peer_id"]), int(row["message_id"])) for row in rows]


def counts(
    conn: sqlite3.Connection, *, deny_chats: frozenset[int] | None = None
) -> dict[str, int]:
    clause, denied = not_denied_clause("peer_id", deny_chats)

    def _count(table: str, extra: str = "") -> int:
        sql = f"SELECT COUNT(*) FROM {table} WHERE {clause}{extra}"
        return int(conn.execute(sql, denied).fetchone()[0])

    return {
        "messages": _count("messages"),
        "revisions": _count("revisions"),
        "tombstones": _count("tombstones"),
        "transcripts": _count("transcripts"),
        "scope": _count("scope"),
        "transcript_queue": _count(
            "transcripts", " AND status IN ('pending', 'retryable')"
        ),
    }
