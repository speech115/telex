"""Offline archive search and timeline queries."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from tgcli import safety
from tgcli.archive import limits, peers as peers_mod, search as search_mod
from tgcli.errors import PolicyError
from tgcli.media_kinds import MEDIA_KINDS

SORTS = ("relevance", "date")
KINDS = ("text", *MEDIA_KINDS)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _utc_iso(value: datetime) -> str:
    utc_value = (
        value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    )
    return utc_value.isoformat()


def validate_filter(value: str | None, flag: str) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        raise PolicyError(f"archive search {flag} must be non-empty")
    return value


def validate_kind(kind: str | None) -> str | None:
    if kind is not None and kind not in KINDS:
        raise PolicyError(f"archive search --kind must be one of: {', '.join(KINDS)}")
    return kind


def validate_sort(sort: str | None) -> str:
    sort = sort or "relevance"
    if sort not in SORTS:
        raise PolicyError(f"archive search --sort must be one of: {', '.join(SORTS)}")
    return sort


def validate_date_range(
    since: datetime | None, until: datetime | None, label: str
) -> None:
    if since is not None and until is not None and since > until:
        raise PolicyError(f"archive {label} --since must not be after --until")


def validate_read_centers(around_id: int | None, around_date: datetime | None) -> None:
    if around_id is not None and around_id <= 0:
        raise PolicyError("archive read --around-id must be positive")
    if around_id is not None and around_date is not None:
        raise PolicyError(
            "archive read accepts only one of --around-id or --around-date"
        )


def tg_link(
    peer_id: int,
    message_id: int,
    *,
    username: str | None = None,
    kind: str | None = None,
) -> str:
    if kind in ("group", "channel"):
        if username:
            return f"tg://resolve?domain={quote(username, safe='')}&post={message_id}"
        peer_ref = str(peer_id)
        if kind == "channel" or peer_ref.startswith("-100"):
            channel_id = peer_ref[4:] if peer_ref.startswith("-100") else peer_ref
            return f"tg://privatepost?channel={channel_id}&post={message_id}"
    if peer_id > 0:
        return f"tg://openmessage?user_id={peer_id}&message_id={message_id}"
    return f"tg://openmessage?chat_id={peer_id}&message_id={message_id}"


def _scope(
    conn: sqlite3.Connection,
    *,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    denied = safety.denied_peers(deny_chats)
    stale = any(
        row["more"]
        for row in search_mod.store_mod.list_scoped_sync_state(conn)
        if int(row["peer_id"]) not in denied
    )
    note = "Results cover archived peers only."
    if stale:
        note += " At least one dialog still has more history on Telegram (more=true)."
    return {"archived_peers_only": True, "stale": stale, "note": note}


def _payload(value: str | None, peer_id: int, message_id: int) -> dict[str, Any]:
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("id", message_id)
    data.setdefault("peer_id", peer_id)
    return data


def _record(
    payload: dict[str, Any],
    *,
    peer_id: int,
    message_id: int,
    transcript: str | None = None,
    transcript_status: str | None = None,
    username: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    record = dict(payload)
    record["id"] = message_id
    record["peer_id"] = peer_id
    record["transcript"] = transcript
    record["transcript_status"] = transcript_status
    record["tg_link"] = tg_link(peer_id, message_id, username=username, kind=kind)
    return record


def _date_parts(
    since: datetime | None, until: datetime | None
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if since is not None:
        clauses.append("m.date >= ?")
        params.append(_utc_iso(since))
    if until is not None:
        clauses.append("m.date <= ?")
        params.append(_utc_iso(until))
    return (" AND " + " AND ".join(clauses)) if clauses else "", params


def _resolve_allowed_peer(
    conn: sqlite3.Connection,
    chat: str,
    *,
    deny_chats: frozenset[int] | None = None,
) -> int:
    try:
        numeric_peer = int(str(chat).strip())
    except ValueError:
        numeric_peer = None
    if numeric_peer is not None:
        safety.enforce_peer_allowed(numeric_peer, deny_chats=deny_chats)
    peer_id = search_mod.resolve_peer_id(conn, chat)
    safety.enforce_peer_allowed(peer_id, deny_chats=deny_chats)
    return peer_id


def _safe_ascii_like(value: str) -> bool:
    return bool(value) and all(
        0x20 <= ord(ch) < 0x7F and ch not in '%_\\"' for ch in value
    )


def _fts_rowid_aligned(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM messages_fts "
            "WHERE rowid > COALESCE((SELECT MAX(rowid) FROM messages), 0) LIMIT 1"
        ).fetchone()
        is None
    )


def _search_filters(
    conn: sqlite3.Connection,
    *,
    chat: str | None,
    from_user: str | None,
    since: datetime | None,
    until: datetime | None,
    kind: str | None,
    transcripts_only: bool,
    deny_chats: frozenset[int] | None = None,
) -> tuple[str, list[Any], int | None]:
    peer_id = None
    clauses: list[str] = []
    params: list[Any] = []
    if chat is not None:
        peer_id = _resolve_allowed_peer(conn, chat, deny_chats=deny_chats)
        clauses.append("m.peer_id = ?")
        params.append(peer_id)
    else:
        clause, denied = peers_mod.not_denied_clause("m.peer_id", deny_chats)
        clauses.append(clause)
        params.extend(denied)
    if from_user is not None:
        wanted = validate_filter(from_user, "--from") or ""
        if wanted.lstrip("@").isdigit():
            clauses.append("m.from_id = ?")
            params.append(int(wanted.lstrip("@")))
        else:
            wanted = wanted.lstrip("@").casefold()
            if _safe_ascii_like(wanted):
                clauses.append(
                    "m.payload LIKE ? "
                    "AND (LOWER(json_extract(m.payload, '$.from.username')) = ? "
                    "OR tgcli_casefold(json_extract(m.payload, '$.from.name')) = ?)"
                )
                params.extend((f"%{wanted}%", wanted, wanted))
            else:
                clauses.append(
                    "(tgcli_casefold(json_extract(m.payload, '$.from.username')) = ? "
                    "OR tgcli_casefold(json_extract(m.payload, '$.from.name')) = ?)"
                )
                params.extend((wanted, wanted))
    date_sql, date_params = _date_parts(since, until)
    clauses.append(date_sql[5:] if date_sql else "1 = 1")
    params.extend(date_params)
    if kind == "text":
        clauses.append(
            "(m.payload NOT LIKE '%media_kind%' "
            "OR COALESCE(json_extract(m.payload, '$.media_kind'), '') = '')"
        )
    elif kind is not None:
        clauses.append(
            "m.payload LIKE '%media_kind%' AND m.payload LIKE ? "
            "AND json_extract(m.payload, '$.media_kind') = ?"
        )
        params.extend((f"%{kind}%", kind))
    if transcripts_only:
        clauses.append("t.text IS NOT NULL AND t.text != ''")
    return " AND ".join(clauses), params, peer_id


def _search_row(row: sqlite3.Row) -> dict[str, Any]:
    payload = _payload(row["payload"], int(row["peer_id"]), int(row["message_id"]))
    text_snippet = row["text_snippet"] or ""
    transcript_snippet = row["transcript_snippet"] or ""
    fields = []
    if "[[" in text_snippet:
        fields.append("text")
    if "[[" in transcript_snippet:
        fields.append("transcript")
    snippet = transcript_snippet if "transcript" in fields else text_snippet
    return {
        "peer_id": int(row["peer_id"]),
        "message_id": int(row["message_id"]),
        "date": row["date"],
        "text": row["text"] or "",
        "transcript": row["transcript"],
        "transcript_status": row["transcript_status"],
        "chat_ref": row["chat_ref"]
        or (f"@{row['username']}" if row["username"] else None),
        "title": row["title"],
        "kind": payload.get("media_kind"),
        "from_id": payload.get("from", {}).get("id")
        if isinstance(payload.get("from"), dict)
        else row["from_id"],
        "permalink": payload.get("permalink"),
        "tg_link": tg_link(
            int(row["peer_id"]),
            int(row["message_id"]),
            username=row["username"],
            kind=row["kind"],
        ),
        "rank": float(row["score"]),
        "match_fields": fields,
        "snippet": snippet or None,
        "snippet_source": fields[0] if fields else None,
    }


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    chat: str | None = None,
    from_user: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    kind: str | None = None,
    transcripts_only: bool = False,
    sort: str = "relevance",
    limit: int = limits.default("search", "--limit"),
    page: int = 1,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    query = search_mod.validate_query(query)
    kind = validate_kind(kind)
    sort = validate_sort(sort)
    match, mode = search_mod.build_match(query)
    where, params, peer_id = _search_filters(
        conn,
        chat=chat,
        from_user=from_user,
        since=since,
        until=until,
        kind=kind,
        transcripts_only=transcripts_only,
        deny_chats=deny_chats,
    )
    fts_match = f"transcript : ({match})" if transcripts_only else match
    inner_transcript_join = (
        "INNER JOIN transcripts AS t ON t.peer_id = m.peer_id "
        "AND t.message_id = m.message_id "
        if transcripts_only
        else ""
    )
    inner_score_col = "" if sort == "date" else ", bm25(messages_fts) AS score"
    outer_score_expr = (
        "bm25(messages_fts) AS score" if sort == "date" else "r.score AS score"
    )
    inner_order = (
        "ORDER BY m.date DESC, m.message_id DESC, m.peer_id DESC"
        if sort == "date"
        else "ORDER BY score ASC, m.date DESC, m.peer_id, m.message_id"
    )
    outer_order = (
        "ORDER BY r.date DESC, r.message_id DESC, r.peer_id DESC"
        if sort == "date"
        else "ORDER BY r.score ASC, r.date DESC, r.peer_id, r.message_id"
    )
    aligned = _fts_rowid_aligned(conn)
    inner_msg_join = (
        "JOIN messages AS m ON m.rowid = messages_fts.rowid"
        if aligned
        else "JOIN messages AS m ON m.peer_id = messages_fts.peer_id "
        "AND m.message_id = messages_fts.message_id"
    )
    outer_msg_join = (
        "JOIN messages AS m ON m.rowid = r.fts_rowid"
        if aligned
        else "JOIN messages AS m ON m.peer_id = r.peer_id "
        "AND m.message_id = r.message_id"
    )
    sql = (
        f"""
        WITH ranked AS (
            SELECT messages_fts.rowid AS fts_rowid,
                   m.peer_id, m.message_id, m.date{inner_score_col}
            FROM messages_fts
            {inner_msg_join}
            """
        + inner_transcript_join
        + """
            WHERE messages_fts MATCH ? AND """
        + where
        + f" {inner_order} LIMIT ? OFFSET ?"
        + """
        )
        SELECT m.peer_id, m.message_id, m.date, m.from_id, m.text, m.payload,
"""
        + peers_mod.IDENTITY_SELECT
        + f""",
               t.text AS transcript, t.status AS transcript_status,
               {outer_score_expr},
               snippet(messages_fts, 0, '[[', ']]', '…', 12) AS text_snippet,
               snippet(messages_fts, 1, '[[', ']]', '…', 12) AS transcript_snippet
        FROM ranked AS r
        JOIN messages_fts ON messages_fts.rowid = r.fts_rowid
        {outer_msg_join}
"""
        + peers_mod.IDENTITY_JOINS
        + """
        LEFT JOIN transcripts AS t ON t.peer_id = m.peer_id
                                  AND t.message_id = m.message_id
        WHERE messages_fts MATCH ?
        """
        + outer_order
    )
    try:
        page_rows = conn.execute(
            sql, [fts_match, *params, limit + 1, (page - 1) * limit, fts_match]
        ).fetchall()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if (
            "fts5" in msg
            or "no such column" in msg
            or "unterminated string" in msg
            or "unknown special query" in msg
        ):
            raise PolicyError(
                "archive search QUERY is not a valid FTS5 MATCH expression"
            ) from exc
        raise
    has_more = len(page_rows) > limit
    hits = [_search_row(row) for row in page_rows[:limit]]
    return {
        "query": query,
        "match": match,
        "match_mode": mode,
        "limit": limit,
        "page": page,
        "next_page": page + 1 if has_more else None,
        "has_more": has_more,
        "chat": chat,
        "peer_id": peer_id,
        "filters": {
            "from": from_user,
            "since": _iso(since),
            "until": _iso(until),
            "kind": kind,
            "transcripts_only": transcripts_only,
        },
        "sort": sort,
        "hits": hits,
        "scope": _scope(conn, deny_chats=deny_chats),
    }


_MESSAGE_SELECT = """
        SELECT m.peer_id, m.message_id, m.date, m.from_id, m.text, m.edited_at,
               m.payload, t.text AS transcript, t.status AS transcript_status
        FROM messages AS m
        LEFT JOIN transcripts AS t ON t.peer_id = m.peer_id
                                  AND t.message_id = m.message_id
        WHERE m.peer_id = ?
    """

_AROUND_ID = (
    " AND m.message_id < ? ORDER BY m.message_id DESC LIMIT ?",
    " AND m.message_id >= ? ORDER BY m.message_id ASC LIMIT ?",
)
_AROUND_DATE = (
    " AND m.date <= ? ORDER BY m.date DESC, m.message_id DESC LIMIT ?",
    " AND m.date > ? ORDER BY m.date ASC, m.message_id ASC LIMIT ?",
)


def _read_rows(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    since: datetime | None,
    until: datetime | None,
    around_id: int | None,
    around_date: datetime | None,
    limit: int,
) -> list[sqlite3.Row]:
    date_sql, date_params = _date_parts(since, until)
    base = _MESSAGE_SELECT + date_sql
    if around_id is not None:
        center, (before_sql, after_sql) = around_id, _AROUND_ID
    elif around_date is not None:
        center, (before_sql, after_sql) = _utc_iso(around_date), _AROUND_DATE
    else:
        return list(
            reversed(
                conn.execute(
                    base + " ORDER BY m.date DESC, m.message_id DESC LIMIT ?",
                    [peer_id, *date_params, limit],
                ).fetchall()
            )
        )
    before = conn.execute(
        base + before_sql, [peer_id, *date_params, center, limit // 2]
    ).fetchall()
    after = conn.execute(
        base + after_sql, [peer_id, *date_params, center, limit - limit // 2]
    ).fetchall()
    return sorted(
        [*before, *after], key=lambda row: (row["date"] or "", row["message_id"])
    )


def read(
    conn: sqlite3.Connection,
    chat: str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    around_id: int | None = None,
    around_date: datetime | None = None,
    limit: int = limits.default("read", "--limit"),
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    if not str(chat).strip():
        raise PolicyError("archive read CHAT must be non-empty")
    validate_read_centers(around_id, around_date)
    peer_id = _resolve_allowed_peer(conn, chat, deny_chats=deny_chats)
    identity = peers_mod.resolve(conn, peer_id)
    rows = _read_rows(
        conn,
        peer_id,
        since=since,
        until=until,
        around_id=around_id,
        around_date=around_date,
        limit=limit,
    )
    messages = [
        _record(
            _payload(row["payload"], peer_id, int(row["message_id"])),
            peer_id=peer_id,
            message_id=int(row["message_id"]),
            transcript=row["transcript"],
            transcript_status=row["transcript_status"],
            username=identity["username"],
            kind=identity["kind"],
        )
        for row in rows
    ]
    return {
        "chat": chat,
        "peer_id": peer_id,
        "identity": identity,
        "around_id": around_id,
        "around_date": _iso(around_date),
        "since": _iso(since),
        "until": _iso(until),
        "limit": limit,
        "messages": messages,
        "scope": _scope(conn, deny_chats=deny_chats),
    }
