"""Lightweight local SQLite contact & dialog index with TTL and `--live` fallback.

Works with `archive_mode = "off"`: keeps no message history, only indexed peer
metadata (id, access_hash, kind, normalized name, username, phone, contact flag,
and latest dialog summary) under `state_dir()/index/<session>.db` at mode 0600.
Imports stdlib + telex primitives only (zero Telethon import on cache hits).
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Collection, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from telex import env, safety, state_paths
from telex.errors import PolicyError

SCHEMA_VERSION = "1"
DEFAULT_TTL_SECONDS = 900.0

_WS_RE = re.compile(r"\s+")
_WORD_SPLIT_RE = re.compile(r"[\W_]+")
_VALID_USERNAME_RE = re.compile(r"^[a-z](?:(?!__)\w){1,30}[a-z\d]$", re.IGNORECASE)
_PHONE_QUERY_RE = re.compile(r"^[+()\s\-\d]+$")
_TME_INVITE_RE = re.compile(
    r"^(?:(?:https?://)?(?:www\.)?(?:telegram\.(?:me|dog)|t\.me)/"
    r"(?:\+|joinchat/)|tg://join\?invite=)",
    re.IGNORECASE,
)
_TME_PUBLIC_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:telegram\.(?:me|dog)|t\.me)/"
    r"@?([A-Za-z][A-Za-z0-9_]{3,})(?:/.*)?$",
    re.IGNORECASE,
)
_TME_PRIVATE_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:telegram\.(?:me|dog)|t\.me)/c/(\d+)(?:/.*)?$",
    re.IGNORECASE,
)
_TME_RESERVED = frozenset(
    {
        "c",
        "s",
        "joinchat",
        "addlist",
        "addstickers",
        "addemoji",
        "share",
        "proxy",
        "socks",
    }
)
_SELF_REFS = frozenset({"me", "self"})
_INITIALIZED_DBS: set[tuple[str, int, int]] = set()
_LAST_INDEX_HIT: ContextVar[bool] = ContextVar("telex_peer_index_hit", default=False)


def consume_last_hit() -> bool:
    """Return and clear whether the peer index served the last lookup."""
    hit = _LAST_INDEX_HIT.get()
    _LAST_INDEX_HIT.set(False)
    return hit


_DDL = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS peers (
        peer_id INTEGER PRIMARY KEY,
        entity_id INTEGER NOT NULL,
        access_hash INTEGER,
        kind TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        name_norm TEXT NOT NULL DEFAULT '',
        username TEXT,
        username_norm TEXT,
        phone TEXT,
        is_contact INTEGER NOT NULL DEFAULT 0,
        is_bot INTEGER NOT NULL DEFAULT 0,
        in_dialogs INTEGER NOT NULL DEFAULT 0,
        last_message_at TEXT,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_peers_username ON peers(username_norm)",
    "CREATE INDEX IF NOT EXISTS idx_peers_phone ON peers(phone)",
    "CREATE INDEX IF NOT EXISTS idx_peers_name ON peers(name_norm)",
    "CREATE INDEX IF NOT EXISTS idx_peers_entity ON peers(entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_peers_contact ON peers(is_contact, name_norm)",
    (
        "CREATE INDEX IF NOT EXISTS idx_peers_dialog "
        "ON peers(in_dialogs, last_message_at DESC)"
    ),
)


def ttl_seconds() -> float:
    raw = (env.get("TELEX_INDEX_TTL") or "").strip()
    if not raw:
        return DEFAULT_TTL_SECONDS
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return DEFAULT_TTL_SECONDS


def norm_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = text.replace("ё", "е").replace("Ё", "Е")
    return _WS_RE.sub(" ", cleaned).strip().casefold()


def norm_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return digits or None


def index_path(session_name: str) -> Path:
    return state_paths.state_dir() / "index" / f"{session_name.casefold()}.db"


def _ensure_schema(conn: sqlite3.Connection, path: Path) -> None:
    try:
        st = path.stat()
        key = (str(path), st.st_ino, st.st_size)
    except OSError:
        key = None
    if key is not None and key in _INITIALIZED_DBS and st.st_size > 4096:
        return
    with conn:
        for stmt in _DDL:
            conn.execute(stmt)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
    try:
        st = path.stat()
        _INITIALIZED_DBS.add((str(path), st.st_ino, st.st_size))
    except OSError:
        pass


def clear_index(session_name: str) -> None:
    """Delete the local peer index DB (and WAL/SHM sidecars) for `session_name`."""
    base = index_path(session_name)
    base_str = str(base)
    _INITIALIZED_DBS.difference_update(
        {entry for entry in _INITIALIZED_DBS if entry[0] == base_str}
    )
    for suffix in ("", "-wal", "-shm"):
        Path(f"{base}{suffix}").unlink(missing_ok=True)


def _open_rw(session_name: str) -> sqlite3.Connection:
    path = index_path(session_name)
    conn = state_paths.connect_private_sqlite(path, timeout=2.0)
    try:
        _ensure_schema(conn, path)
    except BaseException:
        conn.close()
        raise
    return conn


def _open_ro(session_name: str) -> sqlite3.Connection | None:
    path = index_path(session_name)
    if not path.is_file():
        return None
    try:
        return state_paths.connect_readonly_sqlite(path, timeout=1.0)
    except sqlite3.Error:
        return None


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else str(row["value"])


def _is_stamp_fresh(
    conn: sqlite3.Connection, key: str, *, ttl: float | None = None
) -> bool:
    limit = ttl_seconds() if ttl is None else ttl
    if limit <= 0:
        return False
    raw = _get_meta(conn, key)
    if raw is None:
        return False
    try:
        stamped = float(raw)
    except ValueError:
        return False
    return 0.0 <= (time.time() - stamped) <= limit


def _marked_id_for_entity(entity: Any) -> tuple[int, int, str] | None:
    raw_id = getattr(entity, "id", None)
    if not isinstance(raw_id, int) or isinstance(raw_id, bool):
        return None
    cls_name = type(entity).__name__
    if cls_name == "Channel" or getattr(entity, "broadcast", None) is not None:
        kind = "channel" if getattr(entity, "broadcast", False) else "group"
        peer_id = raw_id if raw_id < 0 else (-1_000_000_000_000 - raw_id)
        return peer_id, raw_id, kind
    if cls_name == "Chat" or getattr(entity, "title", None) is not None:
        peer_id = raw_id if raw_id < 0 else -raw_id
        return peer_id, raw_id, "group"
    kind = "bot" if getattr(entity, "bot", False) else "user"
    return raw_id, raw_id, kind


def entity_to_row(
    entity: Any,
    *,
    is_contact: bool | None = None,
    in_dialogs: bool = False,
    last_message_at: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Project a Telethon entity into an index row without importing Telethon."""
    if getattr(entity, "min", False):
        return None
    ids = _marked_id_for_entity(entity)
    if ids is None:
        return None
    peer_id, entity_id, kind = ids
    title = getattr(entity, "title", None)
    if title:
        name = str(title)
    else:
        name = " ".join(
            str(part)
            for part in (
                getattr(entity, "first_name", None),
                getattr(entity, "last_name", None),
            )
            if part
        )
    username = getattr(entity, "username", None)
    phone = norm_phone(getattr(entity, "phone", None))
    contact_attr = getattr(entity, "contact", None)
    if is_contact is not None:
        contact_val: int | None = 1 if is_contact else 0
    elif isinstance(contact_attr, bool):
        contact_val = 1 if contact_attr else 0
    else:
        contact_val = None
    return {
        "peer_id": peer_id,
        "entity_id": entity_id,
        "access_hash": getattr(entity, "access_hash", None),
        "kind": kind,
        "name": name,
        "name_norm": norm_text(name),
        "username": str(username) if username else None,
        "username_norm": norm_text(str(username)) if username else None,
        "phone": phone,
        "is_contact": contact_val,
        "is_bot": 1 if getattr(entity, "bot", False) else 0,
        "in_dialogs": 1 if in_dialogs else 0,
        "last_message_at": last_message_at,
        "updated_at": time.time() if now is None else now,
    }


def upsert_peers(
    session_name: str,
    rows: Sequence[dict[str, Any]],
    *,
    mark_synced: str | None = None,
    self_peer_id: int | None = None,
    replace_contacts: bool = False,
    replace_dialogs: bool = False,
    preserve_contact: bool = False,
) -> None:
    """Upsert peer rows and optional sync timestamps in one WAL transaction."""
    now = time.time()
    try:
        conn = _open_rw(session_name)
    except (OSError, sqlite3.Error):
        return
    is_contact_expr = (
        "MAX(peers.is_contact, excluded.is_contact)"
        if preserve_contact
        else "excluded.is_contact"
    )
    try:
        with conn:
            if replace_contacts:
                conn.execute("UPDATE peers SET is_contact = 0 WHERE is_contact = 1")
            if replace_dialogs:
                conn.execute(
                    "UPDATE peers SET in_dialogs = 0, last_message_at = NULL "
                    "WHERE in_dialogs = 1"
                )
            if rows:
                conn.executemany(
                    f"""
                    INSERT INTO peers (
                        peer_id, entity_id, access_hash, kind, name, name_norm,
                        username, username_norm, phone, is_contact, is_bot,
                        in_dialogs, last_message_at, updated_at
                    ) VALUES (
                        :peer_id, :entity_id, :access_hash, :kind, :name, :name_norm,
                        :username, :username_norm, :phone, COALESCE(:is_contact, 0),
                        :is_bot, :in_dialogs, :last_message_at, :updated_at
                    )
                    ON CONFLICT(peer_id) DO UPDATE SET
                        entity_id = excluded.entity_id,
                        access_hash = COALESCE(excluded.access_hash, peers.access_hash),
                        kind = excluded.kind,
                        name = CASE
                            WHEN excluded.name != '' THEN excluded.name
                            ELSE peers.name
                        END,
                        name_norm = CASE
                            WHEN excluded.name_norm != '' THEN excluded.name_norm
                            ELSE peers.name_norm
                        END,
                        username = excluded.username,
                        username_norm = excluded.username_norm,
                        phone = excluded.phone,
                        is_contact = {is_contact_expr},
                        is_bot = excluded.is_bot,
                        in_dialogs = MAX(peers.in_dialogs, excluded.in_dialogs),
                        last_message_at = COALESCE(
                            excluded.last_message_at, peers.last_message_at
                        ),
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
            if mark_synced is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    (f"{mark_synced}_synced_at", str(now)),
                )
            if self_peer_id is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) "
                    "VALUES ('self_peer_id', ?)",
                    (str(self_peer_id),),
                )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def record_entity(session_name: str, entity: Any, *, is_self: bool = False) -> None:
    """Passively index one resolved entity."""
    row = entity_to_row(entity)
    if row is None:
        return
    self_id = row["peer_id"] if (is_self or getattr(entity, "is_self", False)) else None
    upsert_peers(session_name, [row], self_peer_id=self_id)


def record_dialogs_entities(
    session_name: str,
    dialogs: Sequence[tuple[Any, str | None]],
    *,
    mark_synced: bool = False,
) -> None:
    """Passively index `(entity, last_message_at)` tuples from `tg dialogs`."""
    now = time.time()
    rows: list[dict[str, Any]] = []
    self_id: int | None = None
    for entity, last_at in dialogs:
        row = entity_to_row(entity, in_dialogs=True, last_message_at=last_at, now=now)
        if row is not None:
            rows.append(row)
            if getattr(entity, "is_self", False):
                self_id = row["peer_id"]
    if rows or mark_synced:
        upsert_peers(
            session_name,
            rows,
            mark_synced="dialogs" if mark_synced else None,
            self_peer_id=self_id,
            replace_dialogs=mark_synced,
            preserve_contact=True,
        )


def _rank_row(
    row: sqlite3.Row | dict[str, Any],
    query_norm: str,
    words: list[str],
    phone_q: str | None,
) -> int | None:
    name_norm = row["name_norm"] or ""
    user_norm = row["username_norm"] or ""
    phone = row["phone"] or ""
    if query_norm in (name_norm, user_norm) or (phone_q and phone == phone_q):
        return 0
    if user_norm.startswith(query_norm) or name_norm.startswith(query_norm):
        return 1
    haystack = f"{name_norm} {user_norm}"
    tokens = _WORD_SPLIT_RE.split(haystack)
    if all(any(tok.startswith(w) for tok in tokens) for w in words):
        return 2
    if all(w in haystack for w in words):
        return 3
    return None


def _row_to_contact_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    kind = row["kind"]
    return {
        "id": int(row["peer_id"]),
        "name": row["name"] or row["username"] or str(row["peer_id"]),
        "kind": "user" if kind == "bot" else kind,
        "username": row["username"],
        "is_contact": bool(row["is_contact"]),
        "is_bot": bool(row["is_bot"]),
    }


def filter_contact_rows(
    rows: Sequence[sqlite3.Row | dict[str, Any]],
    query: str | None = None,
    *,
    limit: int = 50,
    denied: Collection[int] = (),
    source: str = "index",
) -> dict[str, Any]:
    """Filter, rank, and format contact/dialog rows without touching SQLite."""
    denied_set = set(denied)
    raw_query = (query or "").strip()
    q_norm = norm_text(raw_query.lstrip("@"))
    phone_q = (
        norm_phone(raw_query)
        if raw_query and _PHONE_QUERY_RE.fullmatch(raw_query)
        else None
    )
    if not q_norm:
        items = [
            _row_to_contact_dict(r) for r in rows if int(r["peer_id"]) not in denied_set
        ]
        more = len(items) > limit
        return {
            "contacts": items[:limit],
            "more": more,
            "source": source,
        }

    words = q_norm.split()
    ranked: list[tuple[int, int, str, sqlite3.Row | dict[str, Any]]] = []
    for row in rows:
        if int(row["peer_id"]) in denied_set:
            continue
        score = _rank_row(row, q_norm, words, phone_q)
        if score is not None:
            ranked.append(
                (score, 0 if row["is_contact"] else 1, row["name_norm"] or "", row)
            )
    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    more = len(ranked) > limit
    return {
        "contacts": [_row_to_contact_dict(item[3]) for item in ranked[:limit]],
        "more": more,
        "source": source,
    }


def search_contacts(
    session_name: str,
    query: str | None = None,
    *,
    limit: int = 50,
    include_dialogs: bool = False,
    denied: Collection[int] = (),
    ttl: float | None = None,
) -> dict[str, Any] | None:
    """Search the local index when fresh; return None on cold/stale miss."""
    conn = _open_ro(session_name)
    if conn is None:
        return None
    try:
        contacts_fresh = _is_stamp_fresh(conn, "contacts_synced_at", ttl=ttl)
        dialogs_fresh = (
            _is_stamp_fresh(conn, "dialogs_synced_at", ttl=ttl)
            if include_dialogs
            else True
        )
        if not contacts_fresh or (include_dialogs and not dialogs_fresh):
            return None
        where = (
            "(is_contact = 1 OR in_dialogs = 1)"
            if include_dialogs
            else "is_contact = 1"
        )
        order_by = (
            "ORDER BY is_contact DESC, "
            "CASE WHEN in_dialogs = 1 THEN COALESCE(last_message_at, '') "
            "ELSE '' END DESC, name_norm ASC, peer_id ASC"
            if include_dialogs
            else "ORDER BY name_norm ASC, peer_id ASC"
        )
        rows = conn.execute(
            "SELECT peer_id, entity_id, kind, name, name_norm, username, "
            "username_norm, phone, is_contact, is_bot, in_dialogs, last_message_at "
            f"FROM peers WHERE {where} {order_by}"
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    return filter_contact_rows(rows, query, limit=limit, denied=denied, source="index")


def _parse_lookup_key(ref: str | int) -> tuple[str, Any]:
    if isinstance(ref, int) and not isinstance(ref, bool):
        return "id", ref
    stripped = str(ref).strip()
    if not stripped:
        return "empty", ""
    if stripped.casefold() in _SELF_REFS:
        return "self", "me"
    if stripped.isascii() and (
        stripped[1:].isdigit() if stripped[0] == "-" else stripped.isdigit()
    ):
        return "id", int(stripped)
    if stripped.startswith("+") and _PHONE_QUERY_RE.fullmatch(stripped):
        digits = norm_phone(stripped)
        if digits:
            return "phone", digits
    if stripped.startswith("@"):
        return "username", norm_text(stripped[1:])
    if _TME_INVITE_RE.match(stripped):
        return "invite", stripped
    priv = _TME_PRIVATE_RE.fullmatch(stripped)
    if priv:
        return "id", -1_000_000_000_000 - int(priv.group(1))
    pub = _TME_PUBLIC_RE.fullmatch(stripped)
    if (
        pub
        and pub.group(1).casefold() not in _TME_RESERVED
        and _VALID_USERNAME_RE.fullmatch(pub.group(1))
    ):
        return "username", norm_text(pub.group(1))
    if _VALID_USERNAME_RE.fullmatch(stripped):
        return "username", norm_text(stripped)
    return "name", norm_text(stripped)


def lookup_username(ref: str | int) -> str | None:
    """Return the normalized username key if `_parse_lookup_key` treats ref as one."""
    kind, key = _parse_lookup_key(ref)
    return str(key) if kind == "username" and key else None


def lookup_row(
    session_name: str,
    ref: str | int,
    *,
    ttl: float | None = None,
    require_access_hash: bool = False,
    allow_name: bool = True,
) -> dict[str, Any] | None:
    """Look up one peer by id, @username, t.me link, +phone, me, or exact name."""
    limit = ttl_seconds() if ttl is None else ttl
    if limit <= 0:
        return None
    kind, key = _parse_lookup_key(ref)
    if kind in ("empty", "invite"):
        return None
    if kind == "name" and not allow_name:
        return None
    conn = _open_ro(session_name)
    if conn is None:
        return None
    cutoff = time.time() - limit
    try:
        if kind == "self":
            raw_self = _get_meta(conn, "self_peer_id")
            if raw_self is None:
                return None
            row = conn.execute(
                "SELECT * FROM peers WHERE peer_id = ? AND updated_at >= ?",
                (int(raw_self), cutoff),
            ).fetchone()
        elif kind == "id":
            row = conn.execute(
                "SELECT * FROM peers WHERE (peer_id = ? OR entity_id = ?) "
                "AND updated_at >= ? ORDER BY (peer_id = ?) DESC LIMIT 1",
                (key, key, cutoff, key),
            ).fetchone()
            if row is not None and key < 0 and int(row["peer_id"]) != key:
                row = None
        elif kind == "username":
            row = conn.execute(
                "SELECT * FROM peers WHERE username_norm = ? AND updated_at >= ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (key, cutoff),
            ).fetchone()
        elif kind == "phone":
            matches = conn.execute(
                "SELECT * FROM peers WHERE phone = ? LIMIT 2",
                (key,),
            ).fetchall()
            row = (
                matches[0]
                if len(matches) == 1 and float(matches[0]["updated_at"]) >= cutoff
                else None
            )
        else:
            matches = conn.execute(
                "SELECT * FROM peers WHERE name_norm = ? LIMIT 2",
                (key,),
            ).fetchall()
            row = (
                matches[0]
                if len(matches) == 1 and float(matches[0]["updated_at"]) >= cutoff
                else None
            )
    except (sqlite3.Error, ValueError):
        return None
    finally:
        conn.close()
    if row is None:
        return None
    if require_access_hash and row["kind"] != "group" and row["access_hash"] is None:
        return None
    return dict(row)


def row_to_resolve_result(row: dict[str, Any]) -> dict[str, Any]:
    """Format a cached peer row identically to `tg resolve`."""
    entity_type = "bot" if row["is_bot"] else row["kind"]
    return {
        "peer": {
            "id": int(row["entity_id"]),
            "type": entity_type,
            "username": row["username"],
            "display_name": row["name"] or None,
            "is_contact": bool(row["is_contact"]),
            "is_bot": bool(row["is_bot"]),
        }
    }


def row_to_info_result(row: dict[str, Any], fallback_chat: str) -> dict[str, Any]:
    """Format a cached peer row identically to `tg info`."""
    kind = "user" if row["kind"] == "bot" else row["kind"]
    return {
        "id": int(row["entity_id"]),
        "name": row["name"] or row["username"] or fallback_chat,
        "kind": kind,
        "username": row["username"],
    }


def try_command(
    args: Any, account: Any, *, config: Any = None
) -> dict[str, Any] | None:
    """Serve `contacts`, `resolve`, or `info` from fresh local peer index."""
    _LAST_INDEX_HIT.set(False)
    command = getattr(args, "command", None)
    if command not in ("contacts", "resolve", "info"):
        return None
    if getattr(args, "live", False):
        return None
    if command == "info" and getattr(args, "full", False):
        return None

    denied = safety.denied_peers(config.deny_chats if config is not None else None)
    if command == "contacts":
        found = search_contacts(
            account.session,
            getattr(args, "query", None),
            limit=int(getattr(args, "limit", 50)),
            include_dialogs=bool(getattr(args, "dialogs", False)),
            denied=denied,
        )
        if found is not None:
            _LAST_INDEX_HIT.set(True)
        return found

    raw_ref = args.ref if command == "resolve" else args.chat
    kind, key = _parse_lookup_key(raw_ref)
    if kind == "id" and key in denied:
        raise PolicyError(f"peer {key} is blocked by safety policy")
    row = lookup_row(account.session, raw_ref)
    if row is None:
        return None
    if int(row["peer_id"]) in denied:
        raise PolicyError(f"peer {row['peer_id']} is blocked by safety policy")
    _LAST_INDEX_HIT.set(True)
    if command == "resolve":
        return row_to_resolve_result(row)
    return row_to_info_result(row, str(raw_ref))
