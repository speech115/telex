"""Archive-first fast path for `tg dialogs`, `tg read`, and `tg search`."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from telex import keep as keep_mod, safety, state_paths
from telex.archive import (
    dialogs_cache as dialogs_cache_mod,
    schema as schema_mod,
    search as archive_search_mod,
)
from telex.config import Account, Config, load_config
from telex.read_receipts import (
    annotate_message,
    attach_dialog_watermarks,
    is_broadcast_kind,
)

ARCHIVE_FRESH_SECONDS = schema_mod.ARCHIVE_FRESH_SECONDS
LISTENER_FRESH_SECONDS = schema_mod.LISTENER_FRESH_SECONDS


class FastReadHit(NamedTuple):
    data: dict[str, Any]


class FastReadMiss(NamedTuple):
    reason: str


FastReadOutcome = FastReadHit | FastReadMiss

_ACTIVE_CONFIG: ContextVar[Config | None] = ContextVar(
    "telex_fast_read_config", default=None
)
_LAST_OUTCOME: ContextVar[FastReadOutcome | None] = ContextVar(
    "telex_fast_read_last_outcome", default=None
)


def consume_last_outcome() -> FastReadOutcome | None:
    """Return and clear the most recent fast-read outcome on this context."""
    outcome = _LAST_OUTCOME.get()
    _LAST_OUTCOME.set(None)
    return outcome


@contextmanager
def use_config(config: Config | None):
    """Share an already-loaded `Config` with archive-first reads on this call."""
    token = _ACTIVE_CONFIG.set(config)
    try:
        yield
    finally:
        _ACTIVE_CONFIG.reset(token)


def _archive_db(alias: str, config: Config | None = None) -> Path:
    cfg = config if config is not None else (_ACTIVE_CONFIG.get() or load_config())
    root = (
        cfg.archive_root.expanduser()
        if cfg.archive_root is not None
        else state_paths.state_dir() / "archive"
    )
    return root / alias / "archive.db"


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _fresh(stamp: str | None, max_age: int) -> bool:
    stamped = _parse_iso(stamp)
    if stamped is None:
        return False
    return 0 <= (datetime.now(UTC) - stamped).total_seconds() <= max_age


def _open_fresh_with_reason(
    alias: str, config: Config | None = None, *, listener_live: bool = False
) -> tuple[sqlite3.Connection | None, str | None]:
    cfg = config if config is not None else _ACTIVE_CONFIG.get()
    if cfg is not None and cfg.archive_mode == "off":
        return None, "archive_disabled"
    db_path = _archive_db(alias, config)
    if not db_path.is_file():
        return None, "no_archive_db"
    try:
        conn = state_paths.connect_readonly_sqlite(db_path, timeout=2.0)
    except sqlite3.Error:
        return None, "db_open_error"
    try:
        row = conn.execute(
            "SELECT last_sync_at, gap_json, pending_catchups_json "
            "FROM account_sync WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        conn.close()
        return None, "no_sync_row"
    max_age = LISTENER_FRESH_SECONDS if listener_live else ARCHIVE_FRESH_SECONDS
    if row is None:
        conn.close()
        return None, "no_sync_row"
    if row["gap_json"]:
        conn.close()
        return None, "sync_gap"
    if (row["pending_catchups_json"] or "[]") not in ("[]", "null"):
        conn.close()
        return None, "pending_catchups"
    if not _fresh(row["last_sync_at"], max_age):
        conn.close()
        return None, "archive_stale"
    return conn, None


def _open_fresh(
    alias: str, config: Config | None = None, *, listener_live: bool = False
) -> sqlite3.Connection | None:
    conn, _ = _open_fresh_with_reason(alias, config, listener_live=listener_live)
    return conn


def _from_archive_outcome(
    alias: str,
    config: Config | None,
    listener_live: bool,
    answer: Callable[[sqlite3.Connection], FastReadOutcome],
) -> FastReadOutcome:
    conn, reason = _open_fresh_with_reason(alias, config, listener_live=listener_live)
    if conn is None:
        return FastReadMiss(reason or "no_archive_db")
    try:
        return answer(conn)
    except (sqlite3.Error, ValueError, KeyError) as exc:
        return FastReadMiss(f"query_error:{type(exc).__name__}")
    finally:
        conn.close()


def _from_archive(
    alias: str,
    config: Config | None,
    listener_live: bool,
    answer: Callable[[sqlite3.Connection], dict[str, Any] | None],
) -> dict[str, Any] | None:
    conn = _open_fresh(alias, config, listener_live=listener_live)
    if conn is None:
        return None
    try:
        return answer(conn)
    except (sqlite3.Error, ValueError, KeyError):
        return None
    finally:
        conn.close()


def _resolve_peer(conn: sqlite3.Connection, chat: str) -> sqlite3.Row | None:
    ref = chat.strip()
    if not ref:
        return None
    if ref.casefold() in ("me", "self"):
        meta = conn.execute("SELECT account_user_id FROM meta WHERE id = 1").fetchone()
        if meta is None:
            return None
        return conn.execute(
            "SELECT * FROM sync_state WHERE peer_id = ?",
            (int(meta["account_user_id"]),),
        ).fetchone()
    if ref.lstrip("-").isdigit():
        with contextlib.suppress(ValueError):
            row = conn.execute(
                "SELECT * FROM sync_state WHERE peer_id = ?", (int(ref),)
            ).fetchone()
            if row is not None:
                return row
    bare = ref.lstrip("@").casefold()
    folded = ref.casefold()
    exact = [
        row
        for row in conn.execute("SELECT * FROM sync_state").fetchall()
        if _names_match(row, bare, folded)
    ]
    return exact[0] if len(exact) == 1 else None


def _names_match(row: sqlite3.Row, bare: str, folded: str) -> bool:
    username = (row["username"] or "").lstrip("@").casefold()
    chat_ref = (row["chat_ref"] or "").strip().casefold()
    title = (row["title"] or "").strip().casefold()
    return (username != "" and username == bare) or folded in (chat_ref, title)


def _entity_id(peer_id: int, kind: str | None) -> int:
    if (
        kind in ("channel", "broadcast", "megagroup", "forum", "group")
        and peer_id <= -1_000_000_000_000
    ):
        return abs(peer_id) - 1_000_000_000_000
    if kind in ("basic", "group") and peer_id < 0:
        return abs(peer_id)
    return peer_id


def _dialog(peer: sqlite3.Row, chat: str) -> dict[str, Any]:
    return {
        "id": _entity_id(int(peer["peer_id"]), peer["kind"]),
        "name": peer["title"] or peer["chat_ref"] or chat,
    }


def _watermarks_fresh_for_peer(
    conn: sqlite3.Connection, peer_id: int, *, listener_live: bool
) -> bool:
    if peer_id > 0 or listener_live:
        return True
    try:
        row = conn.execute(
            "SELECT updated_at FROM dialogs_cache WHERE peer_id = ?", (peer_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None:
        return False
    return _fresh(row["updated_at"], dialogs_cache_mod.DIALOGS_CACHE_FRESH_SECONDS)


def _utc_iso(value: datetime) -> str:
    return (
        value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    ).isoformat()


def _deny_chats(config: Config | None) -> frozenset[int] | None:
    cfg = config if config is not None else _ACTIVE_CONFIG.get()
    return cfg.deny_chats if cfg is not None else None


def _read_page(
    conn: sqlite3.Connection,
    chat: str,
    *,
    limit: int,
    before_id: int | None,
    after_id: int | None,
    since: datetime | None,
    until: datetime | None,
    listener_live: bool = False,
    deny_chats: frozenset[int] | None = None,
    peer: sqlite3.Row | None = None,
) -> dict[str, Any] | None:
    if peer is None:
        peer = _resolve_peer(conn, chat)
    if peer is None:
        return None
    peer_id = int(peer["peer_id"])
    safety.enforce_peer_allowed(peer_id, deny_chats=deny_chats)
    clauses = [
        "m.peer_id = ?",
        "NOT EXISTS (SELECT 1 FROM tombstones t "
        "WHERE t.peer_id = m.peer_id AND t.message_id = m.message_id)",
    ]
    params: list[Any] = [peer_id]
    if before_id is not None:
        clauses.append("m.message_id < ?")
        params.append(before_id)
    if after_id is not None:
        clauses.append("m.message_id > ?")
        params.append(after_id)
    since_iso = _utc_iso(since) if since is not None else None
    until_iso = _utc_iso(until) if until is not None else None
    has_null_date = False
    if until_iso is not None or since_iso is not None:
        has_null_date = (
            conn.execute(
                "SELECT 1 FROM messages WHERE peer_id = ? AND date IS NULL LIMIT 1",
                (peer_id,),
            ).fetchone()
            is not None
        )
    if until_iso is not None:
        clauses.append(
            "(m.date IS NULL OR m.date < ?)" if has_null_date else "m.date < ?"
        )
        params.append(until_iso)
    if since_iso is not None:
        clauses.append(
            "(m.date IS NULL OR m.date >= ?)" if has_null_date else "m.date >= ?"
        )
        params.append(since_iso)
    order = (
        "m.date DESC, m.message_id DESC"
        if (until_iso is not None or since_iso is not None)
        and not has_null_date
        and before_id is None
        and after_id is None
        else "m.message_id DESC"
    )
    rows = conn.execute(
        f"SELECT m.message_id, m.date, m.payload FROM messages m "
        f"WHERE {' AND '.join(clauses)} ORDER BY {order} LIMIT ?",
        [*params, max(limit, 0)],
    )
    messages = [json.loads(row["payload"]) for row in rows]
    hit_since = False
    if since_iso is not None and peer["more"] and len(messages) < limit:
        hit_since = (
            conn.execute(
                "SELECT 1 FROM messages WHERE peer_id = ? AND date < ? LIMIT 1",
                (peer_id, since_iso),
            ).fetchone()
            is not None
        )
    if after_id is not None:
        covered = peer["oldest_id"] is not None and after_id >= int(peer["oldest_id"])
    else:
        covered = hit_since or len(messages) >= limit
    if peer["more"] and not covered:
        return None
    watermarks = (
        dialogs_cache_mod.get_watermarks(conn, peer_id)
        if _watermarks_fresh_for_peer(conn, peer_id, listener_live=listener_live)
        else None
    )
    broadcast = is_broadcast_kind(peer["kind"])
    annotated = [
        annotate_message(item, watermarks, is_broadcast=broadcast) for item in messages
    ]
    ids = [int(item["id"]) for item in annotated]
    return {
        "dialog": attach_dialog_watermarks(_dialog(peer, chat), watermarks),
        "messages": annotated,
        "page": {
            "oldest_id": min(ids) if ids else None,
            "newest_id": max(ids) if ids else None,
        },
        "source": "archive",
    }


def try_read(
    alias: str,
    chat: str,
    *,
    limit: int,
    before_id: int | None = None,
    after_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    topic: int | None = None,
    config: Config | None = None,
    listener_live: bool = False,
) -> dict[str, Any] | None:
    """Serve `tg read` from a fresh local archive.db when coverage is complete."""
    if topic is not None:
        return None
    deny = _deny_chats(config)
    return _from_archive(
        alias,
        config,
        listener_live,
        lambda conn: _read_page(
            conn,
            chat,
            limit=limit,
            before_id=before_id,
            after_id=after_id,
            since=since,
            until=until,
            listener_live=listener_live,
            deny_chats=deny,
        ),
    )


def _search_chat(
    conn: sqlite3.Connection,
    chat: str,
    query: str,
    *,
    limit: int,
    since: datetime | None,
    deny_chats: frozenset[int] | None = None,
    peer: sqlite3.Row | None = None,
) -> dict[str, Any] | None:
    if peer is None:
        peer = _resolve_peer(conn, chat)
    if peer is None or bool(peer["more"]):
        return None
    peer_id = int(peer["peer_id"])
    safety.enforce_peer_allowed(peer_id, deny_chats=deny_chats)
    cleaned = archive_search_mod.validate_query(query)
    fts_query, _ = archive_search_mod.build_match(cleaned)
    clauses = [
        "f.peer_id = ?",
        "messages_fts MATCH ?",
        "NOT EXISTS (SELECT 1 FROM tombstones t "
        "WHERE t.peer_id = m.peer_id AND t.message_id = m.message_id)",
    ]
    params: list[Any] = [peer_id, fts_query]
    if since is not None:
        clauses.append("(m.date IS NULL OR m.date >= ?)")
        params.append(_utc_iso(since))
    sql = (
        "SELECT m.date, m.payload "
        "FROM messages_fts f "
        "JOIN messages m "
        "  ON m.peer_id = f.peer_id AND m.message_id = f.message_id "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY m.message_id DESC LIMIT ?"
    )
    cursor = conn.execute(sql, [*params, limit + 1])
    found = [json.loads(row["payload"]) for row in cursor]
    return {
        "dialog": _dialog(peer, chat),
        "query": query,
        "messages": found[:limit],
        "more": len(found) > limit,
        "source": "archive",
    }


def try_search(
    alias: str,
    chat: str | None,
    query: str,
    *,
    limit: int,
    from_user: str | None = None,
    since: datetime | None = None,
    config: Config | None = None,
    listener_live: bool = False,
) -> dict[str, Any] | None:
    """Serve single-chat `tg search` from a fresh, complete local archive.db."""
    if chat is None or from_user is not None:
        return None
    deny = _deny_chats(config)
    return _from_archive(
        alias,
        config,
        listener_live,
        lambda conn: _search_chat(
            conn, chat, query, limit=limit, since=since, deny_chats=deny
        ),
    )


def _cached_dialogs(
    conn: sqlite3.Connection,
    *,
    limit: int,
    kind: str | None,
    unanswered_only: bool = False,
    exclude_kinds: list[str] | None = None,
    config: Config | None,
    listener_live: bool,
) -> dict[str, Any] | None:
    meta = conn.execute(
        "SELECT updated_at, fetched_limit, has_more "
        "FROM dialogs_cache_meta WHERE id = 1"
    ).fetchone()
    max_age = (
        LISTENER_FRESH_SECONDS
        if listener_live
        else dialogs_cache_mod.DIALOGS_CACHE_FRESH_SECONDS
    )
    if meta is None or not _fresh(meta["updated_at"], max_age):
        return None
    has_more = bool(meta["has_more"])
    fetched_limit = int(meta["fetched_limit"])
    excluded = sorted(set(exclude_kinds or ()))
    if has_more and (
        kind is not None or unanswered_only or excluded or limit > fetched_limit
    ):
        return None
    if unanswered_only:
        missing_dir = conn.execute(
            "SELECT 1 FROM dialogs_cache WHERE last_message_out IS NULL LIMIT 1"
        ).fetchone()
        if missing_dir is not None:
            return None
    denied = safety.denied_peers(config.deny_chats if config else None)
    clauses = ["(? IS NULL OR kind = ?)"]
    params: list[Any] = [kind, kind]
    if unanswered_only:
        clauses.append("last_message_out = 0")
    if excluded:
        placeholders = ",".join("?" for _ in excluded)
        clauses.append(f"kind NOT IN ({placeholders})")
        params.extend(excluded)
    params.append(limit + 1 + len(denied))
    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        "SELECT peer_id, name, kind, username, unread, mentions, "
        "last_message_at, last_message_out, last_message_preview, "
        "read_inbox_max_id, read_outbox_max_id "
        f"FROM dialogs_cache WHERE {where_sql} "
        "ORDER BY COALESCE(last_message_at, '') DESC, rank ASC LIMIT ?",
        params,
    ).fetchall()
    dialogs = [
        {
            "id": int(row["peer_id"]),
            "name": str(row["name"]),
            "kind": str(row["kind"]),
            "username": row["username"],
            "unread": int(row["unread"]),
            "mentions": int(row["mentions"]),
            "last_message_at": row["last_message_at"],
            "last_message_out": (
                None
                if row["last_message_out"] is None
                else bool(row["last_message_out"])
            ),
            "last_message_preview": row["last_message_preview"],
            "read_inbox_max_id": row["read_inbox_max_id"],
            "read_outbox_max_id": row["read_outbox_max_id"],
        }
        for row in rows
        if int(row["peer_id"]) not in denied
    ]
    more = len(dialogs) > limit or (has_more and limit >= fetched_limit)
    return {"dialogs": dialogs[:limit], "more": more, "source": "archive"}


def try_dialogs(
    alias: str,
    *,
    limit: int,
    unread_only: bool = False,
    unanswered_only: bool = False,
    kind: str | None = None,
    exclude_kinds: list[str] | None = None,
    config: Config | None = None,
    listener_live: bool = False,
) -> dict[str, Any] | None:
    """Serve `tg dialogs` from a fresh local dialogs_cache in archive.db."""
    if unread_only:
        return None
    return _from_archive(
        alias,
        config,
        listener_live,
        lambda conn: _cached_dialogs(
            conn,
            limit=limit,
            kind=kind,
            unanswered_only=unanswered_only,
            exclude_kinds=exclude_kinds,
            config=config,
            listener_live=listener_live,
        ),
    )


def try_command_outcome(
    args: Any, account: Account, *, config: Config | None = None
) -> FastReadOutcome | None:
    """Attempt archive-first execution and return a typed hit or miss reason."""
    from telex.errors import PolicyError

    command = getattr(args, "command", None)
    if command not in ("dialogs", "read", "search"):
        return None
    if getattr(args, "live", False):
        return FastReadMiss("live_flag")
    if command == "search" and getattr(args, "all", False):
        return FastReadMiss("unsupported_filter")
    if command == "dialogs" and bool(args.unread_only):
        return FastReadMiss("unsupported_filter")
    if command == "read" and (
        args.topic is not None or getattr(args, "comments_of", None) is not None
    ):
        return FastReadMiss("unsupported_filter")
    if command == "search" and (args.chat is None or args.from_user is not None):
        return FastReadMiss("unsupported_filter")

    role = getattr(args, "session_role", None)
    listener_live = keep_mod.listener_alive(keep_mod.key(account.session, role)) or (
        role is not None
        and keep_mod.listener_alive(keep_mod.key(account.session, None))
    )
    deny = _deny_chats(config)
    try:
        if command == "dialogs":
            return _from_archive_outcome(
                account.alias,
                config,
                listener_live,
                lambda conn: _dialogs_outcome(
                    conn,
                    limit=args.limit,
                    kind=args.kind,
                    unanswered_only=bool(getattr(args, "unanswered_only", False)),
                    exclude_kinds=getattr(args, "exclude_kinds", None),
                    config=config,
                    listener_live=listener_live,
                ),
            )
        if command == "read":
            return _from_archive_outcome(
                account.alias,
                config,
                listener_live,
                lambda conn: _read_outcome(
                    conn,
                    args.chat,
                    limit=args.limit,
                    before_id=args.before_id,
                    after_id=args.after_id,
                    since=args.since,
                    until=args.until,
                    listener_live=listener_live,
                    deny_chats=deny,
                ),
            )
        return _from_archive_outcome(
            account.alias,
            config,
            listener_live,
            lambda conn: _search_outcome(
                conn,
                args.chat,
                args.query,
                limit=args.limit,
                since=args.since,
                deny_chats=deny,
            ),
        )
    except PolicyError:
        raise
    except Exception as exc:
        return FastReadMiss(f"query_error:{type(exc).__name__}")


def _dialogs_outcome(
    conn: sqlite3.Connection,
    *,
    limit: int,
    kind: str | None,
    unanswered_only: bool,
    exclude_kinds: list[str] | None,
    config: Config | None,
    listener_live: bool,
) -> FastReadOutcome:
    data = _cached_dialogs(
        conn,
        limit=limit,
        kind=kind,
        unanswered_only=unanswered_only,
        exclude_kinds=exclude_kinds,
        config=config,
        listener_live=listener_live,
    )
    return FastReadHit(data) if data is not None else FastReadMiss("dialogs_cache_miss")


def _read_outcome(
    conn: sqlite3.Connection,
    chat: str,
    *,
    limit: int,
    before_id: int | None,
    after_id: int | None,
    since: datetime | None,
    until: datetime | None,
    listener_live: bool,
    deny_chats: frozenset[int] | None,
) -> FastReadOutcome:
    peer = _resolve_peer(conn, chat)
    if peer is None:
        return FastReadMiss("peer_unresolved")
    data = _read_page(
        conn,
        chat,
        limit=limit,
        before_id=before_id,
        after_id=after_id,
        since=since,
        until=until,
        listener_live=listener_live,
        deny_chats=deny_chats,
        peer=peer,
    )
    if data is not None:
        return FastReadHit(data)
    return FastReadMiss("incomplete_coverage")


def _search_outcome(
    conn: sqlite3.Connection,
    chat: str,
    query: str,
    *,
    limit: int,
    since: datetime | None,
    deny_chats: frozenset[int] | None,
) -> FastReadOutcome:
    peer = _resolve_peer(conn, chat)
    if peer is None:
        return FastReadMiss("peer_unresolved")
    if bool(peer["more"]):
        return FastReadMiss("incomplete_coverage")
    data = _search_chat(
        conn, chat, query, limit=limit, since=since, deny_chats=deny_chats, peer=peer
    )
    if data is not None:
        return FastReadHit(data)
    return FastReadMiss("incomplete_coverage")


def try_command(
    args: Any, account: Account, *, config: Config | None = None
) -> dict[str, Any] | None:
    """Attempt to answer `dialogs`, `read`, or `search` from a fresh local archive."""
    outcome = try_command_outcome(args, account, config=config)
    _LAST_OUTCOME.set(outcome)
    return outcome.data if isinstance(outcome, FastReadHit) else None
