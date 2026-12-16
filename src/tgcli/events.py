"""Real-time Telegram event log, local Unix socket fan-out, and webhook delivery.

Incoming MTProto updates already received by `tg-serve --daemon` / `--listen`
are normalized once, filtered through the Dictator-grade safety blacklist
(`777000` service codes and `[safety].deny_chats`), appended to a bounded
SQLite WAL ring buffer (`events.db`), and fanned out non-blockingly over
`keep/events.sock` (mode `0600`).

External consumers (OpenAI Dots via MCP Events / SEP-3415, Grokbot Routines,
OpenClaw, Hermes, Claude Code Channels) subscribe to the socket or poll
`events.db` with delivery-before-cursor-advance, Standard Webhooks HMAC-SHA256
signing, Bearer auth, and a dead-letter queue.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from tgcli import safety
from tgcli.errors import ConfigError, PolicyError
from tgcli.state_paths import (
    create_private,
    ensure_state_dir,
    restrict_file,
    state_dir,
)

if TYPE_CHECKING:
    from telethon.tl import types

MAX_STORED_EVENTS = 50_000
SUBSCRIBER_QUEUE_MAX = 256
DEFAULT_WEBHOOK_TIMEOUT = 10.0

type EventName = Literal[
    "telegram.message_new",
    "telegram.message_edit",
    "telegram.message_delete",
    "telegram.read_inbox",
    "telegram.read_outbox",
    "telegram.reactions",
    "telegram.pinned",
]
type _Parts = tuple[EventName, object | None, dict[str, Any]]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ts TEXT NOT NULL,
    account TEXT NOT NULL,
    peer_id INTEGER,
    chat_kind TEXT NOT NULL,
    pts INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_account_seq ON events(account, seq);
CREATE INDEX IF NOT EXISTS idx_events_name_seq ON events(name, seq);
CREATE INDEX IF NOT EXISTS idx_events_peer_seq ON events(peer_id, seq);
CREATE TABLE IF NOT EXISTS delivery_cursors (
    consumer TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consumer TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    target TEXT NOT NULL,
    payload TEXT NOT NULL,
    error TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_attempt_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dead_letters_consumer ON dead_letters(consumer, id);
"""


def events_db_path() -> Path:
    return state_dir() / "events.db"


def events_socket_path() -> Path:
    return state_dir() / "keep" / "events.sock"


def chat_kind_for_peer(peer_id: int | None) -> str:
    if peer_id is None:
        return "unknown"
    if peer_id > 0:
        return "user"
    if peer_id <= -1_000_000_000_000:
        return "channel"
    return "group"


def _short_to_message(
    update: types.UpdateShortMessage | types.UpdateShortChatMessage,
) -> types.Message:
    from telethon.tl import types as tl_types

    if isinstance(update, tl_types.UpdateShortMessage):
        peer: Any = tl_types.PeerUser(update.user_id)
        from_id: Any = None if update.out else tl_types.PeerUser(update.user_id)
    else:
        peer = tl_types.PeerChat(update.chat_id)
        from_id = tl_types.PeerUser(update.from_id)
    return tl_types.Message(
        id=update.id,
        peer_id=peer,
        from_id=from_id,
        date=update.date,
        message=update.message,
        out=bool(update.out),
        mentioned=bool(update.mentioned),
        media_unread=bool(update.media_unread),
        silent=bool(update.silent),
        fwd_from=update.fwd_from,
        via_bot_id=update.via_bot_id,
        reply_to=update.reply_to,
        entities=update.entities,
        ttl_period=update.ttl_period,
    )


def _message_parts(name: EventName, msg: object) -> _Parts | None:
    from telethon.tl import types as tl_types

    from tgcli.messages import message_to_dict

    if isinstance(msg, tl_types.MessageEmpty) or not hasattr(msg, "date"):
        return None
    return name, getattr(msg, "peer_id", None), {"message": message_to_dict(msg)}


def _update_peer(update: object) -> object | None:
    from telethon.tl import types as tl_types

    channel_id = getattr(update, "channel_id", None)
    if channel_id is not None:
        return tl_types.PeerChannel(channel_id)
    return getattr(update, "peer", None)


def _reaction_counts(update: types.UpdateMessageReactions) -> list[dict[str, Any]]:
    results = getattr(getattr(update, "reactions", None), "results", None) or ()
    return [
        {
            "reaction": getattr(getattr(item, "reaction", None), "emoticon", None)
            or getattr(getattr(item, "reaction", None), "document_id", None),
            "count": int(getattr(item, "count", 0)),
        }
        for item in results
    ]


def _update_parts(update: object) -> _Parts | None:
    from telethon.tl import types as tl_types

    match update:
        case tl_types.UpdateShortMessage() | tl_types.UpdateShortChatMessage():
            return _message_parts("telegram.message_new", _short_to_message(update))
        case tl_types.UpdateNewMessage() | tl_types.UpdateNewChannelMessage():
            return _message_parts("telegram.message_new", update.message)
        case tl_types.UpdateEditMessage() | tl_types.UpdateEditChannelMessage():
            return _message_parts("telegram.message_edit", update.message)
        case tl_types.UpdateDeleteMessages() | tl_types.UpdateDeleteChannelMessages():
            return (
                "telegram.message_delete",
                _update_peer(update),
                {"ids": list(update.messages)},
            )
        case tl_types.UpdateReadHistoryInbox() | tl_types.UpdateReadChannelInbox():
            return (
                "telegram.read_inbox",
                _update_peer(update),
                {
                    "max_id": int(update.max_id),
                    "still_unread_count": int(update.still_unread_count),
                },
            )
        case tl_types.UpdateReadHistoryOutbox() | tl_types.UpdateReadChannelOutbox():
            return (
                "telegram.read_outbox",
                _update_peer(update),
                {"max_id": int(update.max_id)},
            )
        case tl_types.UpdateMessageReactions():
            return (
                "telegram.reactions",
                update.peer,
                {"message_id": int(update.msg_id), "counts": _reaction_counts(update)},
            )
        case tl_types.UpdatePinnedMessages() | tl_types.UpdatePinnedChannelMessages():
            return (
                "telegram.pinned",
                _update_peer(update),
                {"pinned": bool(update.pinned), "ids": list(update.messages)},
            )
    return None


def normalize_update(
    account: str,
    update: object,
    *,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any] | None:
    """Turn one raw Telethon update into a normalized event dict, or None.

    Service notifications (`777000`) and any chat in `[safety].deny_chats` are
    dropped unconditionally before persistence or fan-out.
    """
    from telethon import utils as telethon_utils

    now = datetime.now(UTC).isoformat()
    parts = _update_parts(update)
    if parts is None:
        return None
    name, peer, data = parts
    peer_id = None if peer is None else int(telethon_utils.get_peer_id(peer))
    if safety.is_peer_denied(peer_id, deny_chats=deny_chats):
        return None
    pts = getattr(update, "pts", None)
    return {
        "name": name,
        "ts": now,
        "account": account,
        "peer_id": peer_id,
        "chat_kind": chat_kind_for_peer(peer_id),
        "pts": int(pts) if isinstance(pts, int) and not isinstance(pts, bool) else None,
        "data": data,
    }


def _strings(raw: dict[Any, Any], key: str) -> frozenset[str]:
    return frozenset(x for x in raw.get(key) or () if isinstance(x, str))


def _is_outgoing(event: dict[str, Any]) -> bool:
    msg = (event.get("data") or {}).get("message")
    return isinstance(msg, dict) and bool(msg.get("outgoing", msg.get("out")))


@dataclass(frozen=True)
class EventFilter:
    accounts: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()
    kinds: frozenset[str] = frozenset()
    peers: frozenset[int] = frozenset()
    incoming_only: bool = False

    def matches(self, event: dict[str, Any]) -> bool:
        wanted = (
            (self.accounts, "account"),
            (self.names, "name"),
            (self.kinds, "chat_kind"),
            (self.peers, "peer_id"),
        )
        return all(
            not allowed or event.get(key) in allowed for allowed, key in wanted
        ) and not (self.incoming_only and _is_outgoing(event))

    @classmethod
    def from_dict(cls, raw: object) -> EventFilter:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            accounts=_strings(raw, "accounts"),
            names=_strings(raw, "names"),
            kinds=_strings(raw, "kinds"),
            peers=frozenset(
                x
                for x in raw.get("peers") or ()
                if isinstance(x, int) and not isinstance(x, bool)
            ),
            incoming_only=bool(raw.get("incoming_only", False)),
        )


def _connect(path: Path) -> sqlite3.Connection:
    ensure_state_dir()
    if not path.exists():
        create_private(path)
    conn = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_SCHEMA_SQL)
    restrict_file(path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            restrict_file(sidecar)
    return conn


class EventStore:
    """Bounded SQLite WAL event ring buffer with consumer cursors and DLQ."""

    def __init__(
        self, path: Path | None = None, *, max_events: int = MAX_STORED_EVENTS
    ) -> None:
        self.path = path if path is not None else events_db_path()
        self.max_events = max_events
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = _connect(self.path)
        return self._conn

    def _existing_conn(self) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        if not self.path.is_file():
            return None
        self._conn = _connect(self.path)
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            conn = self._get_conn()
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT INTO events("
                    "event_id, name, ts, account, peer_id, chat_kind, pts, payload"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"pending_{time.time_ns()}",
                        event["name"],
                        event["ts"],
                        event["account"],
                        event.get("peer_id"),
                        event["chat_kind"],
                        event.get("pts"),
                        "{}",
                    ),
                )
                seq = int(cur.lastrowid or 0)
                event_id = f"evt_{event['account']}_{seq}"
                full = {"seq": seq, "event_id": event_id, **event}
                conn.execute(
                    "UPDATE events SET event_id = ?, payload = ? WHERE seq = ?",
                    (event_id, json.dumps(full, ensure_ascii=False, default=str), seq),
                )
                conn.execute(
                    "DELETE FROM events WHERE seq <= ?", (seq - self.max_events,)
                )
                return full

    def latest_seq(self) -> int:
        with self._lock:
            conn = self._existing_conn()
            if conn is None:
                return 0
            return int(
                conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            )

    @staticmethod
    def _filter_where(
        since_seq: int, filt: EventFilter | None
    ) -> tuple[str, list[Any]]:
        clauses = ["seq > ?"]
        params: list[Any] = [since_seq]
        if filt is not None:
            for col, values in (
                ("account", filt.accounts),
                ("name", filt.names),
                ("chat_kind", filt.kinds),
                ("peer_id", filt.peers),
            ):
                if values:
                    marks = ",".join("?" for _ in values)
                    clauses.append(f"{col} IN ({marks})")
                    params.extend(sorted(values))
        return " AND ".join(clauses), params

    def read_since_raw(
        self,
        since_seq: int = 0,
        *,
        limit: int = 100,
        filt: EventFilter | None = None,
    ) -> tuple[list[tuple[int, str]], int | None]:
        """Return ``((seq, raw_payload_json), ...)`` from a single SQLite snapshot."""
        cap = max(limit, 1)
        where, params = self._filter_where(since_seq, filt)
        incoming_only = bool(filt is not None and filt.incoming_only)
        sql = f"SELECT seq, payload FROM events WHERE {where} ORDER BY seq ASC"
        if not incoming_only:
            sql += " LIMIT ?"
            params.append(cap)
        with self._lock:
            conn = self._existing_conn()
            if conn is None:
                return [], None
            conn.execute("BEGIN")
            try:
                oldest = conn.execute("SELECT MIN(seq) FROM events").fetchone()[0]
                cursor = conn.execute(sql, params)
                if not incoming_only:
                    matched = [(int(r["seq"]), str(r["payload"])) for r in cursor]
                else:
                    matched = []
                    for row in cursor:
                        raw = str(row["payload"])
                        if not _is_outgoing(json.loads(raw)):
                            matched.append((int(row["seq"]), raw))
                            if len(matched) >= cap:
                                break
            finally:
                conn.commit()
        behind = since_seq > 0 and oldest is not None and since_seq < oldest - 1
        return matched, oldest if behind else None

    def read_since(
        self,
        since_seq: int = 0,
        *,
        limit: int = 100,
        filt: EventFilter | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        raw_rows, gap_oldest = self.read_since_raw(since_seq, limit=limit, filt=filt)
        return [json.loads(raw) for _, raw in raw_rows], gap_oldest

    def get_cursor(self, consumer: str) -> int:
        with self._lock:
            conn = self._existing_conn()
            if conn is None:
                return 0
            row = conn.execute(
                "SELECT COALESCE((SELECT last_seq FROM delivery_cursors "
                "WHERE consumer = ?), 0)",
                (consumer,),
            ).fetchone()
            return int(row[0])

    def advance_cursor(self, consumer: str, seq: int) -> None:
        with self._lock:
            conn = self._get_conn()
            with conn:
                conn.execute(
                    "INSERT INTO delivery_cursors(consumer, last_seq, updated_at) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(consumer) DO UPDATE SET "
                    "last_seq = MAX(delivery_cursors.last_seq, excluded.last_seq), "
                    "updated_at = excluded.updated_at",
                    (consumer, int(seq), datetime.now(UTC).isoformat()),
                )

    def record_dead_letter(
        self,
        consumer: str,
        event: dict[str, Any],
        target: str,
        error: str,
        attempts: int,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            conn = self._get_conn()
            with conn:
                cur = conn.execute(
                    "INSERT INTO dead_letters("
                    "consumer, seq, event_id, target, payload, error, attempts, "
                    "created_at, last_attempt_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        consumer,
                        int(event["seq"]),
                        str(event["event_id"]),
                        target,
                        json.dumps(event, ensure_ascii=False, default=str),
                        error,
                        int(attempts),
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid or 0)

    def list_dead_letters(
        self, consumer: str | None = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._existing_conn()
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT id, consumer, seq, event_id, target, payload AS event, "
                "error, attempts, created_at, last_attempt_at FROM dead_letters "
                "WHERE ? IS NULL OR consumer = ? ORDER BY id ASC LIMIT ?",
                (consumer, consumer, limit),
            ).fetchall()
        return [{**dict(row), "event": json.loads(row["event"])} for row in rows]

    def delete_dead_letter(self, row_id: int) -> None:
        with self._lock:
            conn = self._existing_conn()
            if conn is None:
                return
            with conn:
                conn.execute("DELETE FROM dead_letters WHERE id = ?", (row_id,))


class _Subscriber:
    def __init__(self, filt: EventFilter, maxsize: int = SUBSCRIBER_QUEUE_MAX) -> None:
        self.filt = filt
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0
        self.dropped_min_seq = 0
        self.dropped_max_seq = 0
        self._dropped_seqs: list[int] | None = []

    def offer(self, event: dict[str, Any]) -> None:
        if not self.filt.matches(event):
            return
        if self.queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                evicted = self.queue.get_nowait()
                seq = int(evicted.get("seq", 0))
                if not self.dropped_min_seq or seq < self.dropped_min_seq:
                    self.dropped_min_seq = seq
                self.dropped_max_seq = max(self.dropped_max_seq, seq)
                if self._dropped_seqs is not None:
                    if len(self._dropped_seqs) < SUBSCRIBER_QUEUE_MAX:
                        self._dropped_seqs.append(seq)
                    else:
                        self._dropped_seqs = None
            self.dropped += 1
        with contextlib.suppress(asyncio.QueueFull):
            self.queue.put_nowait(event)

    def oldest_seq(self) -> int | None:
        if self.queue.empty():
            return None
        items: list[dict[str, Any]] = []
        while not self.queue.empty():
            items.append(self.queue.get_nowait())
        for item in items:
            self.queue.put_nowait(item)
        return int(items[0]["seq"])

    def drop_through(self, seq: int) -> None:
        kept: list[dict[str, Any]] = []
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if int(item["seq"]) > seq:
                kept.append(item)
        for item in kept:
            self.queue.put_nowait(item)
        if self._dropped_seqs is not None:
            self._dropped_seqs = [s for s in self._dropped_seqs if s > seq]
            self.dropped = len(self._dropped_seqs)
            self.dropped_min_seq = min(self._dropped_seqs, default=0)
            self.dropped_max_seq = max(self._dropped_seqs, default=0)
        elif self.dropped_max_seq <= seq:
            self.dropped = 0
            self.dropped_min_seq = 0
            self.dropped_max_seq = 0


async def _read_handshake(
    reader: asyncio.StreamReader,
) -> tuple[EventFilter, int] | None:
    raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
    try:
        handshake = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    since = handshake.get("since_seq", 0) if isinstance(handshake, dict) else 0
    return EventFilter.from_dict(handshake), int(since) if isinstance(since, int) else 0


async def _next_event(
    sub: _Subscriber, eof: asyncio.Task[bytes]
) -> dict[str, Any] | None:
    get = asyncio.create_task(sub.queue.get())
    done, _ = await asyncio.wait({get, eof}, return_when=asyncio.FIRST_COMPLETED)
    if eof not in done:
        return get.result()
    get.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await get
    return None


class EventBus:
    """In-process non-blocking pub/sub with an asyncio Unix socket server."""

    def __init__(self, store: EventStore | None = None) -> None:
        self.store = store if store is not None else EventStore()
        self._subscribers: set[_Subscriber] = set()
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._server: asyncio.Server | None = None
        self._sock_path: Path | None = None

    def publish(self, event: dict[str, Any]) -> None:
        for sub in list(self._subscribers):
            sub.offer(event)

    async def start_unix(self, path: Path | None = None) -> Path:
        ensure_state_dir("keep")
        sock_path = path if path is not None else events_socket_path()
        sock_path.unlink(missing_ok=True)
        self._sock_path = sock_path
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(sock_path)
        )
        os.chmod(sock_path, 0o600)
        return sock_path

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._client_tasks):
            task.cancel()
        await asyncio.gather(*list(self._client_tasks), return_exceptions=True)
        if server is not None:
            await server.wait_closed()
        if self._sock_path is not None:
            self._sock_path.unlink(missing_ok=True)
            self._sock_path = None
        self.store.close()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._client_tasks.add(task)
        try:
            if self._server is not None:
                handshake = await _read_handshake(reader)
                if handshake is not None:
                    await self._stream(reader, writer, *handshake)
        except (OSError, TimeoutError, asyncio.CancelledError):
            pass
        finally:
            try:
                await _close_writer(writer)
            finally:
                self._client_tasks.discard(task)

    async def _stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        filt: EventFilter,
        since_seq: int,
    ) -> None:
        sub = _Subscriber(filt)
        self._subscribers.add(sub)
        eof = asyncio.create_task(reader.read(1))
        try:
            last_sent = since_seq
            if since_seq >= 0:
                last_sent = await self._replay(writer, filt, last_sent, sub)
                sub.drop_through(last_sent)
                while sub.dropped:
                    new_last = await self._replay(writer, filt, last_sent, sub)
                    sub.drop_through(new_last)
                    if new_last == last_sent:
                        break
                    last_sent = new_last
            sub._dropped_seqs = None
            while (event := await _next_event(sub, eof)) is not None:
                if sub.dropped:
                    dropped = sub.dropped
                    sub.dropped = 0
                    sub.dropped_min_seq = 0
                    sub.dropped_max_seq = 0
                    await _write_ndjson(writer, {"type": "lag", "dropped": dropped})
                if int(event["seq"]) > last_sent:
                    await _write_ndjson(writer, event)
                    last_sent = int(event["seq"])
        finally:
            eof.cancel()
            await asyncio.gather(eof, return_exceptions=True)
            self._subscribers.discard(sub)

    async def _replay(
        self,
        writer: asyncio.StreamWriter,
        filt: EventFilter,
        since_seq: int,
        sub: _Subscriber,
    ) -> int:
        last_sent = since_seq
        raw_fast = (
            type(self.store).read_since is EventStore.read_since
            and "read_since" not in self.store.__dict__
            and _write_ndjson is _DEFAULT_WRITE_NDJSON
        )
        while True:
            if raw_fast:
                backlog, gap_oldest = await asyncio.to_thread(
                    self.store.read_since_raw, last_sent, limit=1000, filt=filt
                )
            else:
                decoded, gap_oldest = await asyncio.to_thread(
                    self.store.read_since, last_sent, limit=1000, filt=filt
                )
                backlog = [(int(item["seq"]), "") for item in decoded]
            q_min = sub.oldest_seq()
            if backlog and q_min is not None and backlog[0][0] >= q_min:
                if not sub.dropped and gap_oldest is not None and q_min > last_sent + 1:
                    await _write_ndjson(writer, {"type": "gap", "oldest_seq": q_min})
                return last_sent
            if (
                gap_oldest is None
                and backlog
                and sub.dropped
                and last_sent < sub.dropped_min_seq < backlog[0][0]
            ):
                gap_oldest = backlog[0][0]
            if gap_oldest is not None:
                await _write_ndjson(writer, {"type": "gap", "oldest_seq": gap_oldest})
            if raw_fast:
                buf: list[bytes] = []
                buf_len = 0
                for seq, raw in backlog:
                    chunk = raw.encode("utf-8") + b"\n"
                    buf.append(chunk)
                    buf_len += len(chunk)
                    last_sent = max(last_sent, seq)
                    if buf_len >= 65_536:
                        writer.write(b"".join(buf))
                        await writer.drain()
                        buf.clear()
                        buf_len = 0
                if buf:
                    writer.write(b"".join(buf))
                    await writer.drain()
            else:
                for item in decoded:
                    await _write_ndjson(writer, item)
                    last_sent = max(last_sent, int(item["seq"]))
            if len(backlog) < 1000:
                return last_sent


async def _close_writer(writer: asyncio.StreamWriter, *, timeout: float = 0.2) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=timeout)
    except (OSError, TimeoutError, asyncio.CancelledError):
        writer.transport.abort()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def _write_ndjson(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
    writer.write(line)
    await writer.drain()


_DEFAULT_WRITE_NDJSON = _write_ndjson


def sign_standard_webhook(
    secret: str, event_id: str, timestamp: int, body: bytes
) -> dict[str, str]:
    """Standard Webhooks / SEP-3415 HMAC-SHA256 headers (`whsec_` supported)."""
    raw_secret = secret.removeprefix("whsec_")
    try:
        key = base64.b64decode(raw_secret, validate=True)
    except (ValueError, TypeError):
        key = secret.encode("utf-8")
    signed_payload = f"{event_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed_payload, hashlib.sha256).digest()
    signature = f"v1,{base64.b64encode(digest).decode('ascii')}"
    return {
        "webhook-id": event_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": signature,
    }


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PolicyError(f"webhook redirect blocked (HTTP {code})")


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def validate_webhook_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"invalid webhook url {url!r}; expected http(s)://host/...")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ConfigError(
            f"cleartext http webhook url {url!r} is only allowed for loopback hosts; "
            "use https://"
        )
    return url


def deliver_webhook(
    url: str,
    event: dict[str, Any],
    *,
    bearer_token: str | None = None,
    signing_secret: str | None = None,
    timeout: float = DEFAULT_WEBHOOK_TIMEOUT,
) -> int:
    """POST one event JSON payload; returns HTTP status code or raises on error."""
    validate_webhook_url(url)
    body = json.dumps(event, ensure_ascii=False, default=str).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "tgcli-events/1",
    }
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if signing_secret:
        headers.update(
            sign_standard_webhook(
                signing_secret,
                str(event["event_id"]),
                int(time.time()),
                body,
            )
        )
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        raise PolicyError(f"webhook returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise PolicyError(f"webhook network error: {exc.reason}") from exc


def dispatch_pending(
    store: EventStore,
    *,
    consumer: str,
    url: str,
    filt: EventFilter | None = None,
    bearer_token: str | None = None,
    signing_secret: str | None = None,
    max_retries: int = 3,
    retry_delay: float = 0.5,
    timeout: float = DEFAULT_WEBHOOK_TIMEOUT,
    limit: int = 100,
    deliver=deliver_webhook,
) -> dict[str, Any]:
    """Deliver pending events with delivery-before-cursor-advance and DLQ fallback."""
    validate_webhook_url(url)
    cursor = store.get_cursor(consumer)
    latest = store.latest_seq()
    items, gap_oldest = store.read_since(cursor, limit=limit, filt=filt)
    if not items and latest > cursor:
        store.advance_cursor(consumer, latest)
    attempts = max(max_retries, 1)
    dead_lettered = 0
    for event in items:
        error = ""
        for attempt in range(1, attempts + 1):
            try:
                deliver(
                    url,
                    event,
                    bearer_token=bearer_token,
                    signing_secret=signing_secret,
                    timeout=timeout,
                )
                break
            except Exception as exc:
                error = str(exc)
                if attempt < max_retries and retry_delay > 0:
                    time.sleep(retry_delay * attempt)
        else:
            store.record_dead_letter(consumer, event, url, error, attempts)
            dead_lettered += 1
        store.advance_cursor(consumer, int(event["seq"]))
    return {
        "consumer": consumer,
        "cursor_before": cursor,
        "cursor_after": store.get_cursor(consumer),
        "delivered": len(items) - dead_lettered,
        "dead_lettered": dead_lettered,
        "gap_oldest_seq": gap_oldest,
    }
