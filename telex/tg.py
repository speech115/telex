import asyncio
import base64
import bisect
import contextlib
import copy
import hashlib
import itertools
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from enum import Enum
from importlib.metadata import version
from pathlib import Path

from telethon import TelegramClient, errors, events, utils
from telethon._updates import MessageBox
from telethon._updates.messagebox import ENTRY_ACCOUNT
from telethon.network import ConnectionTcpFull
from telethon.sessions import SQLiteSession
from telethon.tl import custom, functions, types

from . import api, call
from .memory import PICTURE, ROW_BITS, ROW_OF_PLACE, Memory, first_place
from .view import CLOSED, brief, sort

_WIN = os.name == "nt"
SCHEMA = f"""
PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA wal_autocheckpoint={1000 if _WIN else 4000};
PRAGMA journal_size_limit={16 << 20 if _WIN else 32 << 20}; PRAGMA busy_timeout=5000; PRAGMA cache_size=-8192;
PRAGMA temp_store=MEMORY;
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, peer_id INTEGER,
  message_id INTEGER, date TEXT, from_id INTEGER, text TEXT, edited_at TEXT,
  deleted_at TEXT, payload TEXT, seq INTEGER, came INTEGER, UNIQUE(peer_id, message_id));
CREATE INDEX IF NOT EXISTS by_message ON messages(message_id);
CREATE TABLE IF NOT EXISTS owner(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS revisions(peer_id INTEGER, message_id INTEGER, edited_at TEXT,
  payload TEXT, recorded_at TEXT, UNIQUE(peer_id, message_id, edited_at, payload));
CREATE TABLE IF NOT EXISTS tombstones(peer_id INTEGER, message_id INTEGER, deleted_at TEXT,
  PRIMARY KEY(peer_id, message_id));
CREATE TABLE IF NOT EXISTS transcripts(peer_id INTEGER, message_id INTEGER, text TEXT,
  model TEXT, model_version TEXT, status TEXT, attempts INTEGER, updated_at TEXT,
  media_path TEXT, media_kind TEXT, media_attempts INTEGER, media_status TEXT,
  last_error TEXT, PRIMARY KEY(peer_id, message_id));
CREATE TABLE IF NOT EXISTS voice_retry(peer_id INTEGER, message_id INTEGER, retry_at REAL, failures INTEGER,
  PRIMARY KEY(peer_id, message_id)) WITHOUT ROWID;
"""
SPOKEN = ("voice", "video_note")
VOLATILE = ("reactions", "views", "forwards", "comments", "not_played")
ATTEMPTS = 5
PIECE, LANES = 512 * 1024, 4
AT_ONCE = 2 * LANES  # pieces of files that one account asks for, or sends, at a time, whoever wants them
BIG = 10 * 1024 * 1024  # above it only saveBigFilePart is taken: https://core.telegram.org/api/files#uploading-files
STUBBORN = 5
WAITS = (errors.FloodWaitError, errors.FloodPremiumWaitError)
ALL_CHATS = 0
FILES = Path(call.STATE) / "files"
KEPT = Path(call.STATE) / "attachments"
_ASCII_NORM = str.maketrans({chr(c): (chr(c).lower() if chr(c).isalnum() else " ") for c in range(128)})
_NONWORD = re.compile(r"[\W_]+")


class Broadcaster:
    """Lock-free generation-counter event broadcaster (0 allocs uncontended, cancel-safe)."""

    __slots__ = ("gen", "_event", "_waiting")

    def __init__(self) -> None:
        self.gen = 0
        self._event: asyncio.Event | None = None
        self._waiting = 0

    def notify(self) -> None:
        self.gen += 1
        if self._waiting and self._event is not None:
            ev, self._event = self._event, None
            ev.set()

    async def wait(self, seen: int, timeout: float | None = None) -> int:
        if self.gen != seen:
            return self.gen
        ev = self._event
        if ev is None:
            ev = self._event = asyncio.Event()
        self._waiting += 1
        try:
            if timeout is None:
                await ev.wait()
            else:
                try:
                    async with asyncio.timeout(timeout):
                        await ev.wait()
                except TimeoutError:
                    pass
        finally:
            self._waiting -= 1
            if self._waiting == 0 and self._event is ev and ev.is_set():
                self._event = None
        return self.gen


class CachedSQLiteSession(SQLiteSession):
    """WAL-backed SQLiteSession with RAM entity mirror + dirty-set flush and sync write-through for auth/DC."""

    def __init__(self, session_id=None):
        self._by_id: dict[int, tuple] = {}
        self._by_user: dict[str, tuple] = {}
        self._by_phone: dict[str, tuple] = {}
        self._dirty: dict[int, tuple] = {}
        super().__init__(session_id)
        if self._conn is not None:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA cache_size=-8192")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entities_username ON entities(username)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entities_phone ON entities(phone)")
            self._conn.commit()
            for row in self._conn.execute("SELECT id, hash, username, phone, name, date FROM entities"):
                self._cache_row(row)

    def _cache_row(self, row: tuple) -> None:
        eid, ehash, username, phone, name, date = row
        self._by_id[eid] = (eid, ehash)
        if username:
            self._by_user[username.lower()] = (eid, ehash)
        if phone:
            self._by_phone[str(phone)] = (eid, ehash)

    def process_entities(self, tlo) -> None:
        rows = self._entities_to_rows(tlo)
        if not rows:
            return
        now = int(time.time())
        for row in rows:
            full = (*row, now)
            self._cache_row(full)
            self._dirty[row[0]] = full
        if len(self._dirty) >= 64:
            self._flush_entities()

    def _flush_entities(self) -> None:
        if not self._dirty or self._conn is None:
            return
        rows = list(self._dirty.values())
        self._dirty.clear()
        c = self._conn.cursor()
        try:
            c.executemany("INSERT OR REPLACE INTO entities VALUES (?,?,?,?,?,?)", rows)
            self._conn.commit()
        finally:
            c.close()

    def get_entity_rows_by_phone(self, phone):
        return self._by_phone.get(str(phone))

    def get_entity_rows_by_username(self, username):
        if not username:
            return None
        return self._by_user.get(username.lower())

    def get_entity_rows_by_id(self, id, exact=True):
        if exact:
            return self._by_id.get(id)
        for cand in (utils.get_peer_id(types.PeerUser(id)), utils.get_peer_id(types.PeerChat(id)),
                     utils.get_peer_id(types.PeerChannel(id))):
            if row := self._by_id.get(cand):
                return row
        return None

    def _update_session_table(self) -> None:
        super()._update_session_table()
        if self._conn is not None:
            self._conn.commit()

    def save(self) -> None:
        self._flush_entities()
        super().save()

    def close(self) -> None:
        self._flush_entities()
        super().close()


def norm(text: str) -> str:
    if text.isascii():
        return " ".join(text.translate(_ASCII_NORM).split())
    whole = unicodedata.normalize("NFC", text)  # an accent written as a sign of its own is not a gap
    return _NONWORD.sub(" ", whole.casefold().replace("ё", "е")).strip()


def same(asked: str, name: str) -> bool:
    asked, name = (" ".join(unicodedata.normalize("NFC", x).casefold().replace("ё", "е").split()) for x in (asked, name))
    return asked == name


def addresses(entity) -> set[str]:
    names = [getattr(entity, "username", None), getattr(entity, "phone", None)]
    names += [u.username for u in getattr(entity, "usernames", None) or [] if u.active]
    return {n.lower() for n in names if n}


class Line(ConnectionTcpFull):
    """A server that takes the line and drops it at once would be dialled a hundred times a second."""

    PAUSES = (0, 0, 0.1, 0.5, 1, 2, 5)
    dialled, quick = -99.0, 0

    @classmethod
    def of_one(cls) -> type:
        return type("Line", (cls,), {})

    async def connect(self, timeout=None, ssl=None):
        mine = type(self)
        mine.quick = min(mine.quick + 1, len(self.PAUSES) - 1) if time.monotonic() - mine.dialled < 10 else 0
        await asyncio.sleep(self.PAUSES[mine.quick])
        mine.dialled = time.monotonic()
        await super().connect(timeout, ssl)
        writer = getattr(self, "_writer", None)
        sock = writer.get_extra_info("socket") if writer else None
        if sock is not None and sock.family in (socket.AF_INET, socket.AF_INET6):
            for level, opt, val in (
                (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
                (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
                (socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPIDLE", None), 30),
                (socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPALIVE", None), 30),
                (socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPINTVL", None), 10),
                (socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPCNT", None), 3),
                (socket.IPPROTO_TCP, getattr(socket, "TCP_USER_TIMEOUT", None), 59_000),
                (socket.IPPROTO_TCP, getattr(socket, "TCP_NOTSENT_LOWAT", None), 65_536),
            ):
                if opt is not None:
                    with contextlib.suppress(OSError):
                        sock.setsockopt(level, opt, val)


class News(MessageBox):
    """Telethon moves its place forward and only then looks at what it had missed, so it takes
    the corrections and deletions among it for old ones and drops them. Here they are kept."""

    lost = staticmethod(lambda channel: None)

    KEPT = (types.UpdateEditMessage, types.UpdateDeleteMessages,
            types.UpdateEditChannelMessage, types.UpdateDeleteChannelMessages)  # fmt: skip

    def kept(self, diff, result):
        updates, *who = result
        dropped = [u for u in getattr(diff, "other_updates", ()) if isinstance(u, self.KEPT)
                   and not any(u is x for x in updates)]  # fmt: skip
        return [*updates, *dropped], *who

    def try_begin_get_diff(self, entry, reason):
        if isinstance(entry, int) and entry not in self.map:  # nothing to count from: Telethon lets it go in silence
            self.lost(entry)
        super().try_begin_get_diff(entry, reason)

    def get_channel_difference(self, hashes):
        known = set(self.map) if self.getting_diff_for else ()
        asked = super().get_channel_difference(hashes)
        for entry in known - self.map.keys() if known else ():
            self.lost(entry)
        return asked

    def apply_difference(self, diff, hashes):
        if isinstance(diff, types.updates.DifferenceTooLong):
            self.lost(ALL_CHATS)
        return self.kept(diff, super().apply_difference(diff, hashes))

    def apply_channel_difference(self, request, diff, hashes):
        if isinstance(diff, types.updates.ChannelDifferenceTooLong):
            self.lost(request.channel.channel_id)
        return self.kept(diff, super().apply_channel_difference(request, diff, hashes))


PICKED: ContextVar[list | None] = ContextVar("picked", default=None)
Errand = Enum("Errand", "UNKNOWN READ CHANGE BACKGROUND")
ERRAND: ContextVar[Errand] = ContextVar("errand", default=Errand.UNKNOWN)
VOICE_PARTS = ContextVar("voice_parts", default=None)


LONG = 50  # messages: a longer answer is made in a thread


class Log(Memory):
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path, uri=True)
        self.path = "" if str(path) == ":memory:" else Path(path).resolve().as_uri()
        self.counting = asyncio.Lock()
        self.changed = Broadcaster()
        self._ro_pool: ThreadPoolExecutor | None = None
        self._ro_local = threading.local()
        self._ro_shrink_gen = 0
        self.db.executescript(SCHEMA)
        self.prepare(norm)

    def _ro_conn(self) -> sqlite3.Connection:
        conn = getattr(self._ro_local, "db", None)
        if conn is None:
            conn = sqlite3.connect(f"{self.path}?mode=ro", uri=True, autocommit=True, cached_statements=256)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA cache_size=-16384")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA busy_timeout=5000")
            self._ro_local.db = conn
            self._ro_local.shrink_gen = self._ro_shrink_gen
        elif getattr(self._ro_local, "shrink_gen", 0) != self._ro_shrink_gen:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("PRAGMA shrink_memory")
            self._ro_local.shrink_gen = self._ro_shrink_gen
        return conn

    def _pool(self) -> ThreadPoolExecutor:
        if self._ro_pool is None:
            self._ro_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="telex-ro")
        return self._ro_pool

    def shrink(self) -> None:
        self._ro_shrink_gen += 1
        with contextlib.suppress(sqlite3.Error):
            self.db.execute("PRAGMA shrink_memory")

    def close_pool(self) -> None:
        if self._ro_pool is not None:
            pool, self._ro_pool = self._ro_pool, None
            pool.shutdown(wait=True)

    def close(self) -> None:
        self.close_pool()
        self.db.close()

    def add(self, rows: list[dict], *, asked: bool = False, live: bool = False) -> None:
        with self.db:
            self.put(rows, asked=asked, live=live)
            if live:
                [self.grown(m["chat_id"], m["id"]) for m in rows]
        if rows:
            self.changed.notify()

    def page(self, chat: int, rows: list[dict], low: int, high: int, *, asked: bool = False) -> None:
        super().page(chat, rows, low, high, asked=asked)
        if rows:
            self.changed.notify()

    def pictured(self, version: tuple[int, int, str | None], name: str, read: tuple[str, str] | None = None) -> None:
        super().pictured(version, name, read)
        self.changed.notify()

    def put(self, rows: list[dict], *, asked: bool = False, live: bool = False) -> None:
        touched = []
        for m in rows:
            key = (m["chat_id"], m["id"])
            old = self.db.execute("SELECT id, text, edited_at, payload FROM messages "
                                  "WHERE peer_id=? AND message_id=?", key).fetchone()  # fmt: skip
            text, payload = m.get("text", ""), json.dumps(m, ensure_ascii=False)
            if not old:
                n, recent = self.tick(), millis(m["date"]) >= self.begun
                came = n if recent else 0 if live and m.get("edited") else n if live else -n
                touched += self.db.execute(
                    "INSERT INTO messages(peer_id, message_id, date, from_id, text, edited_at, payload, seq, came) "
                    "VALUES(?,?,?,?,?,?,?,?,?) RETURNING id",
                    (*key, m["date"], m.get("from_id"), text, m.get("edited"), payload, n, came)).fetchone()  # fmt: skip
            elif old[3] != payload and millis(old[2]) <= millis(m.get("edited")):
                reworded = (old[1] or "") != text
                if reworded:
                    self.db.execute("INSERT OR IGNORE INTO revisions VALUES(?,?,?,?,datetime('now'))",
                                    (*key, old[2] or "", old[3]))  # fmt: skip
                self.db.execute("UPDATE messages SET text=?, edited_at=?, payload=? WHERE id=?",
                                (text, m.get("edited"), payload, old[0]))  # fmt: skip
                if old[2] != m.get("edited"):
                    self.db.execute("DELETE FROM pictures WHERE peer_id=? AND message_id=?", key)
                if reworded or old[2] != m.get("edited"):
                    self.bump(old[:1], quiet=millis(m.get("edited") or m["date"]) < self.begun)
                    touched.append(old[0])
                else:
                    before = json.loads(old[3])
                    if any(before.get(k) != m.get(k) for k in ("media", "media_kind")):
                        touched.append(old[0])  # new views and reactions are nothing to look for
            if m.get("media") in SPOKEN:
                self.db.execute("INSERT OR IGNORE INTO transcripts(peer_id, message_id, status, attempts, updated_at, "
                                "media_kind, media_attempts, media_status) "
                                "VALUES(?,?,'pending',0,datetime('now'),?,0,'pending')", (*key, m["media"]))  # fmt: skip
                if asked:
                    self.db.execute("UPDATE transcripts SET media_status='asked' WHERE peer_id=? AND message_id=?", key)
        self.index(touched)

    def _fts_segments(self) -> int:
        return self.db.execute("SELECT count(DISTINCT segid) FROM word_index_idx").fetchone()[0]

    async def tidy(self) -> None:
        """The word index grows by pieces that have to be joined, and what is written has to be carried from the journal to
        the file. SQLite does both inside of a write, while everybody waits: here it is done after it and little by little."""
        for step in itertools.count(1):
            if self.pieces:
                if self._fts_segments() <= 1:
                    self.pieces = False
                else:
                    before = self.db.total_changes
                    with self.db:
                        self.db.execute("INSERT INTO word_index(word_index, rank) VALUES('merge', 64)")
                    self.pieces = self.db.total_changes - before > 1 and self._fts_segments() > 1
                    await asyncio.sleep(0.02)
            if self.path and self.carried != self.db.total_changes and (not self.pieces or step % 64 == 0):
                self.carried = self.db.total_changes
                self._carry()
            if not self.pieces:
                break

    def _carry(self) -> None:
        # Single-writer PASSIVE checkpoint on self.db avoids opening a 2nd RW connection (SQLite <3.51.3 WAL-reset race).
        if self.db.in_transaction:
            self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()

    async def keep(self) -> None:
        while True:
            seen = self.changed.gen
            if not self.pieces:
                await self.changed.wait(seen, timeout=30.0)
            try:
                await self.tidy()
            except sqlite3.OperationalError as e:
                print(f"the log is not tidied now: {e}", file=sys.stderr)

    def has(self, chat_id: int, id: int) -> bool:
        return bool(self.db.execute(
            "SELECT 1 FROM messages WHERE peer_id=? AND message_id=?", (chat_id, id)).fetchone())

    def own(self, me: int) -> None:
        with self.db:
            if (known := self.owner()) not in (None, me):
                raise api.Refused(f"its log belongs to another Telegram user, {known}")
            self.db.execute("INSERT OR IGNORE INTO owner VALUES(?)", (me,))
            self.index([i for (i,) in self.db.execute(
                "UPDATE messages INDEXED BY unsigned SET from_id=? WHERE from_id IS NULL AND peer_id>0 "
                "AND coalesce(json_extract(payload, '$.out', '$.outgoing'), '') LIKE '%true%' RETURNING id",
                (me,),
            ).fetchall()])  # fmt: skip

    def owner(self) -> int | None:
        return (self.db.execute("SELECT id FROM owner").fetchone() or [None])[0]

    def missing(self, rows: list[dict]) -> list[dict]:
        if not rows:
            return []
        keys = [(m["chat_id"], m["id"]) for m in rows]
        return [rows[i] for (i,) in self.db.execute(
            "SELECT key FROM json_each(?) AS pair WHERE NOT EXISTS ("
            "SELECT 1 FROM messages WHERE peer_id=pair.value->>0 AND message_id=pair.value->>1) ORDER BY key",
            (json.dumps(keys),),
        )]

    def last_word_theirs(self) -> list[int]:
        return [peer for (peer,) in self.db.execute(
            "WITH RECURSIVE p(peer_id) AS (SELECT min(peer_id) FROM messages WHERE peer_id>0 UNION ALL "
            "SELECT (SELECT min(peer_id) FROM messages WHERE peer_id>p.peer_id) FROM p WHERE p.peer_id IS NOT NULL) "
            "SELECT m.peer_id FROM p "  # DISTINCT would walk over every message
            "JOIN messages m ON m.id=(SELECT id FROM messages x WHERE x.peer_id=p.peer_id "
            "AND x.deleted_at IS NULL ORDER BY x.message_id DESC LIMIT 1) "
            "WHERE m.from_id=m.peer_id AND m.peer_id<>? ORDER BY m.date DESC", (api.SERVICE_PEER,)
        )]  # fmt: skip

    def unheard(self, limit: int, *, for_worker: bool = False, since: str = "") -> list[tuple[int, int]]:
        eligible = (
            "SELECT t.peer_id, t.message_id FROM transcripts t JOIN messages m "
            "USING(peer_id, message_id) LEFT JOIN voice_retry r USING(peer_id, message_id) "
            "WHERE t.status IN ('pending', 'retryable') AND (NOT ? OR r.retry_at IS NULL OR r.retry_at<=?) "
            "AND t.attempts < ? AND (t.peer_id > -1000000000000 OR t.media_status='asked') "
            "AND m.date>=? "
        )
        params = for_worker, time.time(), ATTEMPTS, since
        order = "r.retry_at IS NOT NULL, r.retry_at, m.date DESC" if for_worker else "m.date DESC"
        rows = self.db.execute(eligible + f"ORDER BY {order} LIMIT ?", (*params, limit)).fetchall()
        if for_worker and len(rows) == limit and limit > 1:
            oldest = self.db.execute(
                eligible + "ORDER BY coalesce(r.retry_at, unixepoch(t.updated_at), 0), t.rowid LIMIT 1", params
            ).fetchone()
            if oldest in rows:
                rows.remove(oldest)
            rows = [oldest, *rows[:limit - 1]]
        return rows

    def defer_voice(self, key: tuple[int, int], delay: float, wait: int = 0) -> None:
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT INTO voice_retry VALUES(?,?,?,1) ON CONFLICT(peer_id,message_id) DO UPDATE SET "
                "retry_at=max(excluded.retry_at, ? + ? * (1 << min(failures, 4))), failures=failures+1",
                (*key, now + max(delay, wait), now, delay),
            )
            if wait:
                self.db.execute("INSERT OR REPLACE INTO facts VALUES('voice_wait',?)", (now + wait,))

    def heard(self, key: tuple[int, int], text: str, model: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM voice_retry WHERE peer_id=? AND message_id=?", key)
            self.db.execute(
                "UPDATE transcripts SET text=?, model=?, status='done', last_error=NULL, "
                "updated_at=datetime('now') WHERE peer_id=? AND message_id=?",
                (text, model, *key),
            )
            self.found_out(key)
        self.changed.notify()

    def found_out(self, key: tuple[int, int]) -> None:
        ids = self.db.execute("SELECT id FROM messages WHERE peer_id=? AND message_id=?", key).fetchone() or ()
        self.bump(ids, quiet=True)
        self.index(ids)

    def misheard(self, key: tuple[int, int], error: str, *, final: bool) -> None:
        with self.db:
            self.db.execute("DELETE FROM voice_retry WHERE peer_id=? AND message_id=?", key)
            self.db.execute(
                "UPDATE transcripts SET attempts=attempts+1, last_error=?, "
                "updated_at=datetime('now'), status=CASE WHEN ? OR attempts+1>=? "
                "THEN 'no_transcript' ELSE 'retryable' END WHERE peer_id=? AND message_id=?",
                (error, final, ATTEMPTS, *key),
            )

    def deleted(self, ids: list[int], chat_id: int | None, *, quiet: bool = False) -> None:
        # Outside channels Telegram names only the ids, which are unique per account.
        where = "peer_id = ?1" if chat_id else "peer_id > -1000000000000 AND ?1 IS NULL"
        sql = (f"UPDATE messages SET deleted_at=datetime('now') WHERE {where} AND message_id=?2 "
               "AND deleted_at IS NULL RETURNING id")  # fmt: skip
        with self.db:
            for i in ids:
                found = [row for (row,) in self.db.execute(sql, (chat_id, i)).fetchall()]
                self.bump(found, quiet=quiet)
                if not found:
                    self.db.execute("INSERT OR IGNORE INTO tombstones VALUES(?,?,datetime('now'))", (chat_id or 0, i))
        if ids:
            self.changed.notify()

    def voiced(self, rows: list[dict]) -> list[dict]:
        media = [m for m in rows if m.get("media")]
        if not media:
            return rows
        keys = [(m["chat_id"], m["id"]) for m in media]
        for i, transcript, picture in self.db.execute(
            "WITH m AS (SELECT key, value->>0 AS peer_id, value->>1 AS message_id FROM json_each(?)) "
            f"SELECT m.key, t.text, {PICTURE} FROM m LEFT JOIN transcripts t USING(peer_id, message_id)",
            (json.dumps(keys),),
        ):
            if transcript:
                media[i]["transcript"] = transcript
            if picture:
                media[i]["picture_text"] = picture
        return rows

    def read(self, chat_id: int, limit: int, before: int = 0, after: int = 0,
             since: str = "", until: str = "", *, live_only: bool = False) -> list[dict]:  # fmt: skip
        limits = {"m.message_id<?": before, "m.message_id>?": after,
                  "m.date>=?": since, "m.date<?": until}  # fmt: skip
        limits = {rule: value for rule, value in limits.items() if value}
        alive = " AND m.deleted_at IS NULL" if live_only else ""
        if (since or until) and not (before or after):  # a chat is kept by number: dates would be looked for one by one
            def ask(low: int, high: int, most: int) -> list[tuple]:
                return self.db.execute(
                    f"SELECT place, m.peer_id, m.from_id, m.payload, m.deleted_at, t.text, {PICTURE} FROM (SELECT rowid AS place "
                    "FROM word_index WHERE word_index MATCH ? AND rowid>=? AND rowid<? ORDER BY rowid DESC) CROSS JOIN messages m "
                    f"ON m.id={ROW_OF_PLACE} LEFT JOIN transcripts t USING(peer_id, message_id) "
                    f"WHERE m.peer_id<>{api.SERVICE_PEER}{alive} ORDER BY place DESC LIMIT ?",
                    (self.match("", c=chat_id), low, high, most)
                ).fetchall()  # fmt: skip

            low, high = places(since, until)
            rows = ask(low, high, limit)
            if len(rows) == limit > 0:  # within a second the places go as the messages came, not by number: take it whole
                last = rows[-1][0]
                rows += ask(max(low, last >> ROW_BITS << ROW_BITS), last, -1)
            return sorted((recall(*row) for _, *row in rows), key=lambda m: m["id"], reverse=True)[:limit]
        rows = self.db.execute(
            f"SELECT m.peer_id, m.from_id, m.payload, m.deleted_at, t.text, {PICTURE} FROM messages m "
            "LEFT JOIN transcripts t USING(peer_id, message_id) "
            f"WHERE m.peer_id=? AND m.peer_id<>{api.SERVICE_PEER}{alive}"
            + "".join(f" AND {rule}" for rule in limits)
            + " ORDER BY m.message_id DESC LIMIT ?", (chat_id, *limits.values(), limit)
        ).fetchall()  # fmt: skip
        return [recall(*row) for row in rows]

    def mark_asked(self, rows: list[dict]) -> None:
        keys = [(m["chat_id"], m["id"]) for m in rows if m.get("media") in SPOKEN]
        if keys:
            with self.db:
                self.db.executemany(
                    "UPDATE transcripts SET media_status='asked' WHERE peer_id=? AND message_id=? "
                    "AND media_status<>'asked'", keys,
                )

    def after(self, chat_id: int, id: int, limit: int, since: str = "", until: str = "",
              *, live_only: bool = False) -> list[dict]:  # fmt: skip
        limits = {"date>=?": since, "date<?": until}
        limits = {rule: value for rule, value in limits.items() if value}
        alive = " AND deleted_at IS NULL" if live_only else ""
        found = self.db.execute(
            f"SELECT max(message_id) FROM (SELECT message_id FROM messages WHERE peer_id=?{alive} "
            "AND message_id>?"
            + "".join(f" AND {rule}" for rule in limits)
            + " ORDER BY message_id LIMIT ?)", (chat_id, id, *limits.values(), limit)
        ).fetchone()[0]  # fmt: skip
        return self.read(chat_id, limit, found + 1, id, since, until, live_only=live_only) if found else []

    @staticmethod
    def _clean_live(rows: list[dict]) -> list[dict] | None:
        if any(r.get("media") == "poll" for r in rows):
            return None
        return [{k: v for k, v in r.items() if k not in VOLATILE} for r in rows]

    def fresh_read(self, chat_id: int, limit: int, before: int, after: int, around: int,
                   since: str, until: str, top_id: int) -> tuple[list[dict] | None, bool]:  # fmt: skip
        top = self.top_span(chat_id)
        if self.whole_span(top, top_id):
            if around:
                newer = limit // 2
                rows = self.read(chat_id, limit - newer, around + 1, after, since, until, live_only=True)
                head = self.after(chat_id, max(around, after), newer, since, until, live_only=True)
                cleaned = self._clean_live(head + rows)
                return (cleaned, False) if cleaned is not None else (None, False)
            rows = self.read(chat_id, limit + 1, before, after, since, until, live_only=True)
            cleaned = self._clean_live(rows[:limit])
            return (cleaned, len(rows) > limit) if cleaned is not None else (None, False)
        if after or around or since or until:
            return None, False
        if not before:
            if not top or top[1] < top_id or (top_id == 0 and top[0] > 1):
                return None, False
            low = top[0]
            rows = self.read(chat_id, limit + 1, live_only=True)
            if len(rows) >= limit and rows[limit - 1]["id"] >= low:
                cleaned = self._clean_live(rows[:limit])
                return (cleaned, True) if cleaned is not None else (None, False)
            return None, False
        span = self.span_containing(chat_id, before - 1)
        if not span:
            return None, False
        low = span[0]
        rows = self.read(chat_id, limit + 1, before=before, live_only=True)
        if low == 1:
            cleaned = self._clean_live(rows[:limit])
            return (cleaned, len(rows) > limit) if cleaned is not None else (None, False)
        if len(rows) >= limit and rows[limit - 1]["id"] >= low:
            cleaned = self._clean_live(rows[:limit])
            return (cleaned, True) if cleaned is not None else (None, False)
        return None, False

    async def aside(self, question: str, values: dict) -> list[tuple]:
        """The answer to a question that may take minutes, from a thread and a line of its own: on the usual line
        every other command would wait for it. One at a time, so that they do not fight for the disk."""
        if not self.path:
            return self.db.execute(question, values).fetchall()
        left, gate, active = False, threading.Lock(), [None]

        def ask() -> list[tuple]:
            line = self._ro_conn()
            with gate:
                if left:
                    return []
                active[0] = line
            try:
                with contextlib.closing(line.execute(question, values)) as cur:
                    return cur.fetchall()
            except sqlite3.OperationalError:
                if left:
                    return []
                raise
            finally:
                with gate:
                    active[0] = None

        async with self.counting:
            loop = asyncio.get_running_loop()
            work = asyncio.ensure_future(loop.run_in_executor(self._pool(), ask))
            try:
                return await asyncio.shield(work)
            finally:
                with gate:
                    left = True
                    if active[0] is not None:
                        active[0].interrupt()
                while not work.done():
                    with gate:
                        if active[0] is not None:
                            active[0].interrupt()
                    await asyncio.wait({work}, timeout=0.002)

    def held(self) -> int:
        found = self.fact("messages_count")
        return found if found is not None else self.db.execute("SELECT count(*) FROM messages").fetchone()[0]

    async def apart(self, many: int, name: str, *args):
        """What a method that only reads the log says. A long answer comes from a thread and a line of its own,
        so that nobody waits while the disk looks for it and the messages are taken apart."""
        return await self.aloof(name, *args) if many > LONG else getattr(self, name)(*args)

    async def aloof(self, name: str, *args):
        if not self.path:
            return getattr(self, name)(*args)

        def ask():
            twin = copy.copy(self)
            twin.db = self._ro_conn()
            return getattr(twin, name)(*args)

        return await asyncio.get_running_loop().run_in_executor(self._pool(), ask)

    async def counts(self, query: str, chat_id: int | None, sender: int | None = None,
                     since: str = "", until: str = "", kind: str = "") -> list[tuple[int, int | None, str, int, int]]:  # fmt: skip
        if not norm(query) and query.strip():
            return []
        sender_expr = "coalesce(m.payload->>'$.from.name', m.payload->>'$.from', '')"
        out_expr = "CASE WHEN coalesce(m.payload->>'$.out', m.payload->>'$.outgoing', 0) THEN 1 ELSE 0 END"
        match = self.match(query, c=chat_id, s=sender, k=SPOKEN if kind == "voice" else kind)
        low, high = places(since, until)
        # To look into every message for its sender costs more than to count them: names are taken from two of a group,
        # and only a message of a channel or of nobody is asked whether the owner wrote it.
        return await self.aside(
            f"SELECT g.peer_id, g.from_id, coalesce(nullif((SELECT {sender_expr} FROM messages m WHERE m.id=g.last), ''), "
            f"(SELECT {sender_expr} FROM messages m WHERE m.id=g.first)), g.mine, g.n FROM ("
            f"SELECT m.peer_id, m.from_id, CASE WHEN m.from_id>0 AND :me THEN m.from_id=:me ELSE {out_expr} END AS mine, "
            "COUNT(*) AS n, MIN(m.id) AS first, MAX(m.id) AS last FROM "
            f"(SELECT rowid AS place FROM word_index WHERE {'word_index MATCH :match AND' if match else ''} "
            "rowid>=:low AND rowid<:high) CROSS JOIN messages m "
            f"ON m.id={ROW_OF_PLACE} WHERE m.deleted_at IS NULL AND m.peer_id<>{api.SERVICE_PEER} "
            "GROUP BY m.peer_id, m.from_id, mine) g",
            {"match": match, "low": low, "high": high, "me": self.owner()},
        )  # fmt: skip

    def search(self, query: str, chat_id: int | None, limit: int, sender: int | None = None,
               since: str = "", until: str = "", kind: str = "") -> list[dict]:  # fmt: skip
        if not norm(query) and (query.strip() or not (chat_id or sender or since or kind)):
            return []
        match = self.match(query, c=chat_id, s=sender, k=SPOKEN if kind == "voice" else kind)
        low, high = places(since, until)
        rows = self.db.execute(
            f"SELECT m.peer_id, m.from_id, m.payload, m.deleted_at, t.text, {PICTURE} FROM "
            f"(SELECT rowid AS place FROM word_index WHERE {'word_index MATCH :match AND' if match else ''} "
            "rowid>=:low AND rowid<:high ORDER BY rowid DESC LIMIT :limit) CROSS JOIN messages m "
            f"ON m.id={ROW_OF_PLACE} LEFT JOIN transcripts t "
            "ON t.peer_id=m.peer_id AND t.message_id=m.message_id ORDER BY place DESC",
            {"match": match, "low": low, "high": high, "limit": limit},
        ).fetchall()  # fmt: skip
        return [recall(*row) for row in rows]


def places(since: str, until: str) -> tuple[int, int]:
    return first_place(millis(since) // 1000), first_place(millis(until) // 1000) if until else 1 << 62


def millis(date: str | None) -> int:
    with contextlib.suppress(ValueError):
        return int(moment(date).timestamp()) * 1000 if date else 0
    return 0


WIRE: ContextVar[list | None] = ContextVar("wire", default=None)
PATIENCE = 30
CHANGED: ContextVar[list | None] = ContextVar("changed", default=None)
LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.(?:me|dog))/", re.IGNORECASE)
SILENCE = 20
CROWD = 1000
SHUT = types.ChannelForbidden | types.ChatForbidden
DAY = 24 * 60 * 60
HELD = 5 * 60  # seconds for which reading trusts who had a @name
PAGE = 100  # how many chats Telegram lists at once
FAST = 3000  # longer reads go page by page with a second between them, or Telegram asks for a pause
STRIDE = 90
RECOVERY = 5  # seconds before Telegram is asked again for what it failed to give
EPOCH = api.datetime.min.replace(tzinfo=UTC)
FILTERS = {"photo": types.InputMessagesFilterPhotos, "video": types.InputMessagesFilterVideo,
           "voice": types.InputMessagesFilterRoundVoice, "audio": types.InputMessagesFilterMusic,
           "video_note": types.InputMessagesFilterRoundVideo, "gif": types.InputMessagesFilterGif,
           "document": types.InputMessagesFilterDocument}  # fmt: skip


def moment(text: str, *, end: bool = False):
    if not text:
        return None
    found = api.datetime.fromisoformat(text)
    if end and len(text) == 10:
        found += timedelta(days=1)
    return found.astimezone(UTC) if found.tzinfo else found.replace(tzinfo=UTC)


def recall(peer_id, from_id, payload, deleted, spoken, pictured=None) -> dict:
    row = json.loads(payload)
    if "chat_id" not in row:
        sender = row.get("from") or {}
        row |= {"chat_id": peer_id, "from_id": from_id, "from": sender.get("name")}
    back = row.get("reply_to")
    if api.SERVICE_PEER in (row.get("reply_to_chat"), back.get("peer") if isinstance(back, dict) else None):
        row |= {k: CLOSED for k in ("quote", "quote_text") if row.get(k)}
    first = row.get("forwarded_from")
    if isinstance(first, dict) and first.get("id") == api.SERVICE_PEER:
        row["text"] = CLOSED
    row |= {"deleted": deleted, "transcript": spoken, "picture_text": pictured}
    return {k: v for k, v in row.items() if v not in (None, False, [])}


# How it looks in Telegram under Settings > Devices; every client on this login must say it.
DEVICE = {"device_model": "Telex", "system_version": {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, "Linux"),
          "app_version": ".".join(version("telex").split(".")[:2])}


class Account(TelegramClient):
    def __init__(self, alias, session, api_id, api_hash, log: Log, **extra):
        extra.setdefault("flood_sleep_threshold", 0)
        extra.setdefault("entity_cache_limit", 50_000)
        super().__init__(session, api_id, api_hash, catch_up=True, raise_last_call_error=True,
                         connection=Line.of_one(), **DEVICE, **extra)
        self._message_box = News(self._log["messagebox"])
        self._message_box.lost = self._lost
        self.torn: set[int] = set()
        self.on_lost = lambda chat: None
        self.on_own = lambda chat, message: None
        self.on_came = lambda message: None
        self.mending = asyncio.Lock()
        self.sending = asyncio.Semaphore(AT_ONCE)
        self.busy, self.quiet = 0, 0.0
        self._activity = Broadcaster()
        self.crowds: set[int] = set()
        self.alias, self.log = alias, log
        self.names: dict[int, tuple[str, str]] = {}
        self.former: dict[int, tuple[str, str]] = {}
        self.usernames: dict[int, str] = {}
        self.read_up_to: dict[int, dict[str, int]] = {}
        self.latest: dict[int, tuple] = {}
        self.kinds: dict[int, str] = {}
        self.waits: dict[int, bool] = {}
        self.pinned: set[int] = set()
        self.flagged: set[int] = set()
        self.returning = False
        self.breaks = 0
        self.named_at, self.looked_at, self.naming = 0.0, 0.0, asyncio.Lock()
        self.held: dict[str, tuple[float, object]] = {}
        self._learn_gen = 0
        self._name_idx: tuple | None = None
        self._deletions = 0
        self.pace = asyncio.Semaphore(AT_ONCE)
        self.add_event_handler(self._seen, events.NewMessage())
        self.add_event_handler(self._seen, events.MessageEdited())
        self.add_event_handler(self._served, events.Raw((types.UpdateNewMessage, types.UpdateNewChannelMessage)))
        self.add_event_handler(self._gone, events.MessageDeleted())
        self.add_event_handler(self._read, events.MessageRead(inbox=True))
        self.add_event_handler(self._read, events.MessageRead(inbox=False))
        self.add_event_handler(self._pin, events.Raw(types.UpdateDialogPinned))
        self.add_event_handler(self._flag, events.Raw(types.UpdateDialogUnreadMark))
        self.add_event_handler(self._changed, events.Raw(types.UpdateChannel))

    @property
    def _request_retries(self) -> int:
        return 0 if ERRAND.get() is Errand.CHANGE else self._tries

    @_request_retries.setter
    def _request_retries(self, tries: int) -> None:
        self._tries = tries

    def _iter_download(self, *args, **kwargs):
        wrap = VOICE_PARTS.get()
        if wrap and "request_size" not in kwargs:
            kwargs["request_size"] = PIECE
        parts = super()._iter_download(*args, **kwargs)
        return wrap(parts) if wrap else parts

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        if ERRAND.get() is Errand.BACKGROUND:
            return await self._patiently(sender, request, ordered, flood_sleep_threshold)
        self.busy += 1
        try:
            return await self._patiently(sender, request, ordered, flood_sleep_threshold)
        finally:
            self.busy, self.quiet = self.busy - 1, time.monotonic()
            if self.busy == 0:
                self._activity.notify()

    async def _patiently(self, sender, request, ordered, flood_sleep_threshold):
        trail = WIRE.get()
        trail = [] if trail is None else trail
        for r in request if isinstance(request, list) else [request]:
            what = api.name_of(type(r))
            if CHANGED.get() is not None and not api.is_read(what) and not what.startswith(("upload.", "messages.uploadMedia")):
                CHANGED.get().append(what)
        while True:
            started = time.perf_counter()
            try:
                if ERRAND.get() is not Errand.READ:
                    result = await super()._call(sender, request, ordered, flood_sleep_threshold)
                    for chat in getattr(result, "chats", None) or ():
                        if isinstance(chat, SHUT):
                            self._learn(chat)
                    self._record_own(request, result)
                    return result
                async with asyncio.timeout(2 * SILENCE):
                    async with asyncio.timeout(SILENCE):
                        while sender is self._sender and not self.online:
                            await asyncio.sleep(0.1)
                    return await super()._call(sender, request, ordered, flood_sleep_threshold)
            except errors.RPCError as e:
                waits = isinstance(e, WAITS)
                if isinstance(request, functions.updates.GetDifferenceRequest) and (waits or abs(e.code or 500) >= 500):
                    await asyncio.sleep(e.seconds if waits else 5)  # Telethon would call it done, with the news missing
                    continue
                if not waits or e.seconds > PATIENCE or ERRAND.get() is Errand.BACKGROUND:
                    if abs(e.code or 500) < 500 and CHANGED.get() and CHANGED.get()[-1] == api.name_of(type(request)):
                        CHANGED.get().pop()
                    raise
                trail.append(("wait", e.seconds * 1000))
                await asyncio.sleep(e.seconds)
            finally:
                name = "many" if isinstance(request, list) else type(request).__name__[:-7]
                trail.append((name, 1000 * (time.perf_counter() - started)))

    async def _handle_auto_reconnect(self) -> None:
        await self._return(super()._handle_auto_reconnect)

    async def _return(self, dial) -> None:
        """Telegram does not repeat what it said while nobody listened, and Telethon does not ask."""
        if self.returning:
            return
        self.returning = True
        self.breaks += 1
        try:
            await dial()
            await self.catch_up()
        finally:
            self.returning = False

    async def stay(self) -> None:
        """Telethon dials for some minutes and then gives up for good."""
        while True:
            try:
                await self.disconnected
                why = self._updates_error
            except Exception as e:  # noqa: BLE001
                why = e
            if isinstance(why, errors.UnauthorizedError | errors.AuthKeyError | errors.AuthKeyNotFound):
                print(f"{self.alias}: Telegram ended this session: {type(why).__name__}", file=sys.stderr)
                return
            try:
                await self._return(self.connect)
                print(f"{self.alias}: the line is back; it had ended with {why and type(why).__name__}", file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                print(f"{self.alias}: no line yet: {type(e).__name__}", file=sys.stderr)
            await asyncio.sleep(5)

    def behind(self) -> str:
        """What keeps the news from being whole right now."""
        return ("offline" if not self.online else "returning" if self.returning else "queue" if not self._updates_queue.empty()
                else "handlers" if self._event_handler_tasks
                else "difference" if ENTRY_ACCOUNT in self._message_box.getting_diff_for else "")  # fmt: skip

    async def caught_up(self) -> None:
        held: dict[str, float] = {}
        try:
            async with asyncio.timeout(SILENCE):
                while why := self.behind():
                    begun = time.perf_counter()
                    try:
                        await asyncio.sleep(0.05)
                    finally:
                        held[why] = held.get(why, 0) + 1000 * (time.perf_counter() - begun)
        finally:
            if (trail := WIRE.get()) is not None:
                trail.extend((f"behind: {why}", ms) for why, ms in held.items())
        if ALL_CHATS in self.torn or self.mending.locked():
            await self.mend()

    async def mend(self) -> None:
        async with self.mending:
            torn, self.torn = self.torn, set()
            try:
                if ALL_CHATS in torn:
                    await self.learn_names()
                async for _ in self.confirmed([p for p in torn - {ALL_CHATS} if p in self.log.channels or self.kinds.get(p) != "channel"], 100):
                    pass
            except BaseException:
                self.torn |= torn
                raise

    @property
    def online(self) -> bool:
        return self.is_connected() and self._sender._transport_connected()

    def can_follow(self, chat_id: int) -> bool:
        if not (self.online and not self.returning and not self.torn and not self.mending.locked()):
            return False
        if self._updates_queue.qsize() or self._event_handler_tasks or self._message_box.is_empty():
            return False
        if ENTRY_ACCOUNT in self._message_box.getting_diff_for:
            return False
        skipped = self.log.news_were_skipped_in()
        if ALL_CHATS in skipped or chat_id in skipped:
            return False
        if self.kinds.get(chat_id) == "channel" and chat_id not in self.log.channels:
            return False
        if chat_id < -1000000000000:
            cid = -chat_id - 1000000000000
            if cid not in self._message_box.map or cid in self._message_box.getting_diff_for:
                return False
        return True

    def log_is_fresh(self, chat_id: int) -> bool:
        return chat_id in self.log.follow and self.can_follow(chat_id)

    def _record_message(self, m, entities: dict) -> None:
        if not isinstance(m, (types.Message, types.MessageService)):
            return
        m._finish_init(self, entities, None)
        cid = m.chat_id
        if not cid or cid == api.SERVICE_PEER:
            return
        kept = (not getattr(m, "post", False)
                or getattr(m, "edit_date", None) and self.log.has(cid, m.id)
                or cid in self.log.channels)
        if kept:
            self.log.add([brief(m)], live=True)
        if isinstance(m, types.Message) and m.id > self.latest.get(cid, (EPOCH, 0))[1]:
            self.latest[cid] = (m.date, m.id, bool(m.out))
            self.waits[cid] = cid > 0 and not m.out

    def _record_own(self, request, result) -> None:
        if isinstance(result, types.UpdateShortSentMessage) and isinstance(request, functions.messages.SendMessageRequest):
            peer_id = None
            if isinstance(request.peer, types.InputPeerSelf):
                peer_id = types.PeerUser(self._self_id) if self._self_id else None
            else:
                with contextlib.suppress(TypeError, ValueError):
                    peer_id = utils.get_peer(request.peer)
            if peer_id:
                m = types.Message(
                    id=result.id, peer_id=peer_id, message=request.message, date=result.date,
                    out=result.out, media=result.media, entities=result.entities,
                    reply_markup=request.reply_markup, ttl_period=result.ttl_period,
                    reply_to=request.reply_to,
                )
                self._record_message(m, {})
            return
        updates = getattr(result, "updates", None)
        if updates is not None and not isinstance(updates, list):
            result, updates = updates, getattr(updates, "updates", None)
        if not isinstance(updates, list):
            return
        entities = {utils.get_peer_id(e): e for e in (
            *(getattr(result, "users", None) or ()),
            *(getattr(result, "chats", None) or ()),
        )}
        for u in updates:
            if isinstance(u, (types.UpdateNewMessage, types.UpdateNewChannelMessage,
                              types.UpdateEditMessage, types.UpdateEditChannelMessage)):
                self._record_message(u.message, entities)
                if isinstance(u, types.UpdateNewChannelMessage):  # Telethon raises no event for what this session sent
                    self.on_own(u.message.chat_id, u.message)
            elif isinstance(u, types.UpdateDeleteMessages):
                self.gone(u.messages, None)
            elif isinstance(u, types.UpdateDeleteChannelMessages):
                self.gone(u.messages, utils.get_peer_id(types.PeerChannel(u.channel_id)))

    def record_top_page(self, chat_id: int, rows: list[dict], more: bool, *, asked: bool = True) -> bool:
        """True if the log had nothing in this page that Telegram does not have."""
        if chat_id not in self.log.follow or (not rows and more):
            self.log.add(rows, asked=asked)
            return False
        high = rows[0]["id"] if rows else 0
        exact_whole = not more and (chat_id > -1000000000000 or not rows)
        low = 1 if exact_whole else rows[-1]["id"]
        if high >= low and set(self.log.within(chat_id, low, high)) - {r["id"] for r in rows}:
            self.log.add(rows, asked=asked)
            return False
        self.log.page(chat_id, rows, low, high, asked=asked)
        return True

    async def answers(self) -> bool:
        """Asked, not assumed: is_connected() stays true while Telethon dials again and nobody replies."""
        with contextlib.suppress(TimeoutError, ConnectionError):
            async with asyncio.timeout(3):
                await self(functions.PingRequest(time.time_ns()))
                return True
        return False

    async def _pin(self, event) -> None:
        if isinstance(event.peer, types.DialogPeer):
            change = self.pinned.add if event.pinned else self.pinned.discard
            change(utils.get_peer_id(event.peer.peer))

    async def _flag(self, event) -> None:
        if isinstance(event.peer, types.DialogPeer):
            change = self.flagged.add if event.unread else self.flagged.discard
            change(utils.get_peer_id(event.peer.peer))

    async def _changed(self, event) -> None:
        for chat in getattr(event, "_entities", {}).values():
            if not getattr(chat, "left", False):
                self._learn(chat)

    async def _seen(self, event) -> None:
        m = event.message
        if m.id > self.latest.get(event.chat_id, (0, 0))[1]:
            self.latest[event.chat_id] = (m.date, m.id, m.out)
            self.waits[event.chat_id] = event.chat_id > 0 and not m.out
        if chat := getattr(event, "chat", None):
            self._learn(chat)
        kept = not m.post or m.edit_date and self.log.has(event.chat_id, m.id) or event.chat_id in self.log.channels
        if event.chat_id != api.SERVICE_PEER and kept:
            self.log.add([brief(m)], live=True)
            self.on_came(m)

    async def _served(self, event) -> None:
        """Calls, joins, pins: Telethon does not count them as messages, and without them the log has holes."""
        m = event.message
        if not isinstance(m, types.MessageService):
            return
        m._finish_init(self, event._entities, None)
        if m.chat_id != api.SERVICE_PEER and (not m.post or m.chat_id in self.log.channels):
            self.log.add([brief(m)], live=True)

    def _lost(self, channel: int) -> None:
        chat = utils.get_peer_id(types.PeerChannel(channel)) if channel else ALL_CHATS
        self.torn.add(chat)
        self.on_lost(chat)
        self.log.follow = set() if chat == ALL_CHATS else self.log.follow - {chat}
        self.log.remember(f"skipped {chat}", 1)
        self.log.remember(f"unchecked {chat}", datetime.now(UTC).isoformat(timespec="seconds"))

    async def _gone(self, event) -> None:
        self.gone(event.deleted_ids, event.chat_id)

    def gone(self, ids: list[int], chat_id: int | None) -> None:
        self._deletions = getattr(self, "_deletions", 0) + 1
        self.log.deleted(ids, chat_id)
        gone = set(ids) if not chat_id else ()
        for peer, (_, last, _) in self.latest.items():
            if peer > 0 and last in gone:
                self.waits[peer] = True

    async def _read(self, event) -> None:
        who = "them" if event.outbox else "owner"
        self.read_up_to.setdefault(event.chat_id, {})[who] = event.max_id

    async def learn_names(self) -> None:
        tops, everyone = [], await self.dialogs()
        for d in everyone:
            self._learn(d.entity)
            self._note(d)
            if d.is_user and d.message and d.id != api.SERVICE_PEER:
                tops.append(brief(d.message))
        tops = [m for m in tops if millis(m["date"]) < self.log.begun]
        self.log.add(self.log.missing(tops))
        for user in (await self(functions.contacts.GetContactsRequest(hash=0))).users:
            self._learn(user)
        if not self._message_box.is_empty():
            await self._save_states_and_entities()
        self.session.save()
        self.log.remember("dates of chats", json.dumps([str(d.message.date) for d in everyone if d.message][::STRIDE]))
        self.named_at = self.looked_at = time.time()

    async def dialogs(self, limit: int = 0) -> list:
        """The newest chats, or all. One page after another takes as long as there are pages. A page can be asked for by date
        too, and memory knows how the dates lie: so they go side by side, a little over each other."""
        dates = sorted((last[0] for last in self.latest.values()), reverse=True)[::STRIDE]
        dates = dates or [moment(x) for x in json.loads(self.log.fact("dates of chats") or "[]")]
        cuts = [None, *dates[1:]]
        parts = list(zip(cuts, [*cuts[1:], None], strict=True))[:-(-limit // STRIDE) if limit else None]
        lanes, total, trouble = asyncio.Semaphore(LANES), 0, None

        async def stretch(start, end) -> list:
            nonlocal total
            rows, found = self.iter_dialogs(offset_date=start, ignore_pinned=True) if start else self.iter_dialogs(), []
            async for d in rows:
                found.append(d)
                if len(found) % PAGE == 0 and (end and d.message and d.message.date < end or len(found) >= limit > 0):
                    break
            total = max(total, getattr(rows, "total", None) or 0)
            return found

        async def attempt(part) -> list | None:
            nonlocal trouble
            async with lanes:
                if trouble:
                    return None
                try:
                    return await stretch(*part)
                except errors.RPCError as e:
                    if abs(e.code or 500) < 500:
                        raise
                    trouble = e  # Telegram fails inside, and has been asked several times: the others would only add to it
                    return None

        pages, again = await together([attempt(x) for x in parts]), 2
        while trouble:  # keep what came, and ask for the rest one by one
            if not again:
                raise trouble
            again, trouble, lanes = again - 1, None, asyncio.Semaphore(1)
            await asyncio.sleep(RECOVERY)
            left = [n for n, page in enumerate(pages) if page is None]
            for n, page in zip(left, await together([attempt(parts[n]) for n in left]), strict=True):
                pages[n] = page
        joined = lambda: {d.id: d for page in pages for d in page}
        short = lambda: len(parts) > 1 and len(joined()) < min(total, limit or total)
        if short():  # what got a message meanwhile has moved to the first page
            pages.insert(0, await stretch(*parts[0]))
        if short():
            pages = [await stretch(None, None)]
        return list(joined().values())[:limit or None]

    async def all_dialogs(self, limit: int):
        for d in await self.dialogs(limit):
            yield d

    async def look_for_new_names(self) -> None:
        """A chat that is not known yet is new, so it stands near the top. Listing every chat takes many seconds
        and makes Telegram ask for a pause: stop at the first page where every name was known."""
        fresh, seen = False, 0
        async for d in self.iter_dialogs():
            seen += 1
            before = self.names.get(d.id)
            self._learn(d.entity)
            fresh = fresh or self.names.get(d.id) != before
            if seen % PAGE == 0:
                if not fresh:
                    break
                fresh = False
        for user in (await self(functions.contacts.GetContactsRequest(hash=0))).users:
            self._learn(user)
        self.looked_at = time.time()

    async def named(self, text: str) -> list[int]:
        """Who is called so. Several questions at once about names nobody has share one look."""
        if found := self.candidates(text):
            return found
        async with self.naming:
            if not self.named_at or time.time() - self.named_at > DAY:
                await self.learn_names()
            elif time.time() - self.looked_at > 60:
                await self.look_for_new_names()
        return self.candidates(text)

    def _note(self, d) -> None:
        marks = {"owner": d.dialog.read_inbox_max_id, "them": d.dialog.read_outbox_max_id}
        self.read_up_to[d.id] = {k: v for k, v in marks.items() if v is not None}
        self.kinds[d.id], self.waits[d.id] = sort(d.entity), unanswered(d)
        (self.pinned.add if d.dialog.pinned else self.pinned.discard)(d.id)
        (self.flagged.add if d.dialog.unread_mark else self.flagged.discard)(d.id)
        if d.message:
            self.latest[d.id] = (d.message.date, d.message.id, d.message.out)

    def _learn(self, entity) -> None:
        if isinstance(entity, SHUT):
            marked = utils.get_peer_id(entity)
            self.usernames.pop(marked, None)
            if marked in self.names:
                self.former[marked] = self.names.pop(marked)
                self._learn_gen += 1
            return
        name = utils.get_display_name(entity)
        if name and entity.id != api.SERVICE_PEER:
            marked = utils.get_peer_id(entity)
            self.kinds[marked] = sort(entity)
            if getattr(entity, "username", None) or (getattr(entity, "participants_count", 0) or 0) > CROWD:
                self.crowds.add(marked)
            pair = (norm(name), name)
            if self.names.get(marked) != pair:
                self.names[marked] = pair
                self._learn_gen += 1
            self.former.pop(marked, None)
            if getattr(entity, "username", None):
                self.usernames[marked] = entity.username.lower()
            elif not getattr(entity, "min", False):
                self.usernames.pop(marked, None)

    def _word_index(self):
        ver = (len(self.names), self._learn_gen)
        if self._name_idx is not None and self._name_idx[0] == ver:
            return self._name_idx[1:]
        by_norm: dict[str, list[int]] = {}
        by_word: dict[str, set[int]] = {}
        for pid, (n, _) in self.names.items():
            by_norm.setdefault(n, []).append(pid)
            for w in n.split():
                by_word.setdefault(w, set()).add(pid)
        sorted_words = sorted(by_word)
        self._name_idx = (ver, by_norm, sorted_words, by_word)
        return by_norm, sorted_words, by_word

    def candidates(self, ref: str) -> list[int]:
        if not (want := norm(ref)):
            return [i for i, (_, name) in self.names.items() if ref.strip() == name.strip() != ""]
        if len(self.names) >= 128:
            by_norm, sorted_words, by_word = self._word_index()
            if exact := by_norm.get(want):
                return list(exact)
            sets = []
            for w in want.split():
                lo = bisect.bisect_left(sorted_words, w)
                hi = bisect.bisect_left(sorted_words, w + "\U0010ffff")
                if lo == hi:
                    return []
                hit: set[int] = set()
                for idx in range(lo, hi):
                    hit |= by_word[sorted_words[idx]]
                sets.append(hit)
            sets.sort(key=len)
            found = sets[0]
            for s in sets[1:]:
                found = found & s
            return list(found)
        exact = [i for i, (n, _) in self.names.items() if n == want]
        words = want.split()
        return exact or [i for i, (n, _) in self.names.items() if all(any(p.startswith(w) for p in n.split()) for w in words)]

    async def get_input_entity(self, peer):
        if isinstance(peer, str):
            text, picked = peer.strip(), PICKED.get()
            must_be_exact = picked is None
            link = LINK.match(text)
            path = text[link.end():] if link else ""
            if re.search(r"[?&](comment|thread)=", path):
                raise api.Refused("a comment lies in the discussion group, not in the channel of this link. To read it: chat is the "
                                  "channel, topic the number of the post. To answer: chat is the group")  # fmt: skip
            if post := re.fullmatch(r"(?:c/(\d+)|@?(?!joinchat/)(\w+))(?:/s)?(?:/\d+)?(/\d+)?/?(?:\?(?:single|t=\w+|&)*)?", path):
                channel, username, topic = post.groups()
                if topic and must_be_exact:
                    raise api.Refused("this link names a topic too: give the chat alone, and what to answer in `reply_to`")
                text = str(-1000000000000 - int(channel)) if channel else f"@{username}"
            if re.fullmatch(r"-?\d+", text):
                peer = int(text)
            elif re.match(r"@\w|\+\d", text):
                peer = await self.holder(text)
            elif text.lower() in ("me", "self", "я", "избранное", "saved messages"):
                peer = "me"
            elif not link and text.lower() in self.usernames.values() and not self.candidates(text):
                peer = await self.holder(f"@{text}")
            elif not link and not re.match(r"@|\+\d|https?://", text):
                found = await self.named(text)
                if not found:
                    if shut := [i for i, (name, _) in self.former.items() if name == norm(text)]:
                        raise api.Refused(f"{text!r} is closed to this account now. What the log kept of it: read with local, "
                                          "by id", [self.introduced(i) for i in shut])  # fmt: skip
                    raise api.Refused(f"{text!r} matches no chat")
                alike = all(self.names[i][0] == norm(text) for i in found)
                if must_be_exact:
                    alike = alike and same(text, self.names[found[0]][1])
                if len(found) > 1 or must_be_exact and not alike:
                    found.sort(key=lambda i: self.latest.get(i, (EPOCH,))[0], reverse=True)
                    rows = [self.introduced(i) for i in found[:10]]
                    if len(found) == 1:
                        raise api.Refused(f"nobody is called just {text!r}; if this is the one, pass the id", {"chats": rows})
                    if picked is None or not alike or found[0] not in self.latest:
                        raise api.Refused(f"{text!r} is not one chat; pass an id", {"chats": rows})
                    picked.append({"asked": text, "taken": rows[0], "others": rows[1:]})
                peer = found[0]
        try:
            entity = await self._addressed(peer)
        except ValueError:
            if not isinstance(peer, int):
                raise
            raise api.Refused(f"no chat {peer} is known to this account; look for it by name in `chats`") from None
        if getattr(entity, "user_id", None) == api.SERVICE_PEER:
            raise api.Refused("Telegram's login-code chat is closed")
        return entity

    async def _addressed(self, peer):
        """Numbers of people, groups and channels overlap, and Telethon's memory looks at the bare number alone."""
        entity = await super().get_input_entity(peer)
        plain = isinstance(peer, types.PeerUser | types.PeerChat | types.PeerChannel)
        if not plain and (isinstance(peer, bool) or not isinstance(peer, int)) or isinstance(entity, types.InputPeerSelf):
            return entity
        marked = utils.get_peer_id(peer) if plain else peer
        if utils.get_peer_id(entity) == marked:
            return entity
        if -1000000000000 < marked < 0:
            return types.InputPeerChat(-marked)
        entity = await utils.maybe_async(self.session.get_input_entity(marked))
        if utils.get_peer_id(entity) != marked:
            raise ValueError(f"another chat has the number {marked}")
        return entity

    def _remember_held(self, key: str, peer) -> None:
        now = time.monotonic()
        self.held.pop(key, None)
        self.held[key] = (now, peer)
        if len(self.held) > 1024:
            cutoff = now - HELD
            self.held = {k: v for k, v in self.held.items() if v[0] >= cutoff}
            while len(self.held) > 1024:
                self.held.pop(next(iter(self.held)))

    async def holder(self, address: str):
        """Who has this @name or phone now. Both change hands, so the one who had it when last seen
        is looked at first: that is cheap, and Telegram limits how often a name may be looked up.
        Reading asks once in some minutes, a change asks each time."""
        key = address.lower()
        seen, peer = self.held.get(key, (-HELD, None))
        if ERRAND.get() is Errand.READ and time.monotonic() - seen < HELD:
            return peer
        peer = await self._holder(address)
        self._remember_held(key, peer)
        return peer

    async def _holder(self, address: str):
        phone = utils.parse_phone(address) if address.startswith("+") else None
        bare = phone or address.removeprefix("@").lower()
        with contextlib.suppress(ValueError, errors.BadRequestError, errors.ForbiddenError):
            who = await self.get_entity(self.session.get_input_entity(phone and f"+{phone}" or bare))
            self._learn(who)
            if bare in addresses(who):
                return utils.get_input_peer(who)
        ask = functions.contacts
        try:
            found = await self(ask.ResolvePhoneRequest(phone) if phone else ask.ResolveUsernameRequest(bare))
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, errors.PhoneNotOccupiedError):
            raise api.Refused(f"nobody has the address {address}") from None
        who = next(e for e in (*found.users, *found.chats)
                   if utils.get_peer_id(e) == utils.get_peer_id(found.peer))  # fmt: skip
        self._learn(who)
        return utils.get_input_peer(who)

    def introduced(self, chat_id: int) -> dict:
        place, last = self.place(chat_id), self.latest.get(chat_id)
        row = {"id": chat_id, "name": place.get("name"), "username": place.get("username"),
               "last": last[0].isoformat(timespec="seconds") if last else None}  # fmt: skip
        return {k: v for k, v in row.items() if v}

    async def marked(self, peer) -> int:
        if not isinstance(peer, types.InputPeerSelf):
            return utils.get_peer_id(peer)
        return self._self_id or (await self.get_me()).id

    def place(self, chat_id: int) -> dict:
        handle = self.usernames.get(chat_id)
        link = f"https://t.me/{handle}/" if handle and chat_id < 0 else None
        if not link and chat_id < -1000000000000:
            link = f"https://t.me/c/{-1000000000000 - chat_id}/"
        row = {"name": (self.names.get(chat_id) or self.former.get(chat_id, ("", None)))[1], "username": handle, "link": link}
        return {k: v for k, v in row.items() if v}

    async def confirm(self, rows: list[dict], *, quiet: bool = False) -> set:
        places, lost = {}, set()
        for r in rows:  # outside channels the ids are unique per account and one question will do
            places.setdefault(r["chat_id"] if r["chat_id"] < -1000000000000 else None, []).append(r)

        async def ask(place, rows):
            ids = [r["id"] for r in rows]
            try:
                now = [m for i in range(0, len(ids), 100)
                       for m in await self.get_messages(place, ids=ids[i : i + 100])]  # fmt: skip
            except (ValueError, errors.BadRequestError, errors.ForbiddenError):
                lost.update((r["chat_id"], r["id"]) for r in rows)
                return
            self.log.add([brief(m) for m in now if m])
            self.log.deleted([i for i, m in zip(ids, now, strict=True) if not m], place, quiet=quiet)

        await asyncio.gather(*(ask(*x) for x in places.items()))
        return lost

    async def page(self, peer, limit: int, since=None, had: int = 0, **how) -> tuple[list, bool]:
        """`had`: how many of the newest messages are here already, when `offset_id` goes on after them."""
        if PAGE < limit <= FAST and not since and {k for k, v in how.items() if v} <= {"offset_id"}:
            return await self._pages(peer, limit, had, how.get("offset_id") or 0)
        found, rows = self.iter_messages(peer, limit, **how), []
        async for m in found:
            if since and m.date < since:
                return rows, False
            rows.append(m)
            drained = found.index == len(found.buffer)
            if drained and len(rows) >= min(found.total, limit * 0.9):
                break
        if not had and (how.get("offset_id") or how.get("offset_date") or how.get("min_id")):  # the total counts newer ones too
            return rows, found.left > 0 or len(rows) >= limit
        return rows, had + len(rows) < (found.total or 0)

    async def _pages(self, peer, limit: int, had: int, offset_id: int) -> tuple[list, bool]:
        """The older pages go side by side, each by offset from the first page's tail.
        Tail `messages.Messages` (where `p.total == len(p)`) and new arrivals above the anchor do not
        invalidate already-fetched pages; deletions or seam inversions fall back to sequential."""
        rows = await self.get_messages(peer, PAGE, offset_id=offset_id)
        lanes, total = asyncio.Semaphore(LANES), rows.total or 0
        if (left := min(limit, total - had) - len(rows)) > 0 and rows:
            anchor, dels = rows[-1].id, getattr(self, "_deletions", 0)
            slices = [(n, min(PAGE, left - n)) for n in range(0, left, PAGE)]

            async def page(skipped: int, want: int) -> list:
                async with lanes:
                    return await self.get_messages(peer, want, offset_id=anchor, add_offset=skipped)

            pages = await together([page(n, want) for n, want in slices])
            prev, joined, intact, ended, max_total = anchor, [], getattr(self, "_deletions", 0) == dels, False, total
            for p, (_, want) in zip(pages, slices, strict=True):
                if not intact:
                    break
                p_total = p.total or 0
                is_tail = len(p) < want and p_total == len(p)
                if not is_tail and (p_total < total or (offset_id and p_total != total)):
                    intact = False
                    break
                if not is_tail and p_total > max_total:
                    max_total = p_total
                if not p:
                    ended = True
                elif ended or p[0].id >= prev:
                    intact = False
                    break
                else:
                    joined.extend(p)
                    prev = p[-1].id
                    if len(p) < want:
                        ended = True
            if intact:
                rows = [*rows, *joined]
                if not offset_id and max_total > total:
                    delta = max_total - total
                    if delta <= PAGE:
                        newer = [m for m in await self.get_messages(peer, delta) if m.id > rows[0].id]
                        rows = [*newer, *rows]
                        total = max_total
                    else:
                        rows = await self.get_messages(peer, limit, offset_id=offset_id)
                        total = rows.total or 0
            else:
                rows = await self.get_messages(peer, limit, offset_id=offset_id)
                total = rows.total or 0
        if not had and offset_id:  # the total counts newer ones too
            return rows[:limit], len(rows) >= limit * 0.9
        return rows[:limit], had + min(len(rows), limit) < total

    async def waiting(self, limit: int):
        begun = time.monotonic()
        while True:
            await self.caught_up()
            breaks = self.breaks
            found = []
            async for d in self._waiting(limit):
                found.append(d)
                if len(found) > limit:
                    break
            if (found or await self.answers()) and breaks == self.breaks:
                break
            if time.monotonic() - begun > 2 * SILENCE:
                raise TimeoutError
        for d in found:
            yield d

    async def _waiting(self, limit: int):
        peers = [p for p, owner_must_answer in self.waits.items() if owner_must_answer
                 and p != api.SERVICE_PEER and self.kinds.get(p) != "bot"]  # fmt: skip
        peers = peers if self.named_at else self.log.last_word_theirs()
        async for d in self.confirmed(sorted(peers, key=self._when, reverse=True), limit):
            if unanswered(d):
                yield d

    def _when(self, peer: int):
        return peer in self.pinned, *self.latest.get(peer, (EPOCH, 0))[:2]

    async def listed(self, kind: str, *, unread: bool, limit: int):
        """Dialogs of one kind or with something unread, newest first. Telegram cannot filter, and
        listing every chat makes it ask for a pause: one page of the newest is listed, and if memory
        knows of more that fit, those are asked for by name."""
        def fits(d) -> bool:
            return (not kind or sort(d.entity) == kind) and (not unread or unread_in(d))

        def likely(peer) -> bool:
            _, last, out = self.latest[peer]
            seen = self.read_up_to.get(peer, {}).get("owner", 0)
            return peer != api.SERVICE_PEER and (not kind or self.kinds.get(peer, kind) == kind) and (
                not unread or peer in self.flagged or (last > seen and not out))  # fmt: skip

        seen = set()
        async for d in self.iter_dialogs():
            seen.add(d.id)
            if d.id != api.SERVICE_PEER and fits(d):
                yield d
            if self.named_at and len(seen) >= PAGE and len(seen) % PAGE == 0:
                await self.caught_up()
                left = [p for p in self.latest if p not in seen and likely(p)]
                break
        else:
            return
        async for d in self.confirmed(sorted(left, key=self._when, reverse=True), limit):
            if fits(d):
                yield d

    async def _asked(self, peers: list) -> list:
        """One chat that was left or closed fails them all: halve until only it is missing."""
        try:
            return [await self(functions.messages.GetPeerDialogsRequest(peers))]
        except errors.BadRequestError:
            half = len(peers) // 2
            return await self._asked(peers[:half]) + await self._asked(peers[half:]) if half else []

    async def confirmed(self, peers: list[int], limit: int):
        size = min(100, limit + 10)
        parts = [peers[start : start + size] for start in range(0, len(peers), size)]
        for near in itertools.batched(parts, LANES if limit >= PAGE else 1):
            for rows in await together([self._confirmed(x) for x in near]):
                for d in rows:
                    yield d

    async def _confirmed(self, peers: list[int]) -> list:
        asked, rows = [], []
        for peer in peers:
            with contextlib.suppress(ValueError):
                known = self._mb_entity_cache.get(peer)
                asked.append(types.InputDialogPeer(
                    known._as_input_peer() if known else self.session.get_input_entity(peer)
                ))  # fmt: skip
        for r in await self._asked(asked) if asked else ():
            entities = {utils.get_peer_id(e): e for e in (*r.users, *r.chats)}
            tops = {}
            for m in r.messages:
                m._finish_init(self, entities, None)
                tops[m.chat_id] = m
            rows += [custom.Dialog(self, d, entities, tops.get(utils.get_peer_id(d.peer)))
                     for d in r.dialogs if utils.get_peer_id(d.peer) in entities]  # fmt: skip
        rows = [d for d in rows if d.message and not getattr(d.entity, "left", False)
                and not getattr(d.entity, "deactivated", False)]  # fmt: skip
        for d in rows:
            self._note(d)
        return sorted(rows, key=lambda d: self._when(d.id), reverse=True)

    async def fetch(self, m, path: Path) -> None:
        media = m.photo or m.document
        if isinstance(media, types.Photo):
            size = max(media.sizes, key=weight)
            total, location = weight(size), types.InputPhotoFileLocation(
                media.id, media.access_hash, media.file_reference, getattr(size, "type", ""))  # fmt: skip
        else:
            total, location = getattr(media, "size", 0), media
        part_path = path.with_name(path.name + ".part")
        reorder_cap = 4 * 1024 * 1024
        try:
            with part_path.open("wb") as sink:
                pending: dict[int, bytes] = {}
                next_write = 0
                write_lock = asyncio.Lock()
                advanced = asyncio.Event()

                async def flush_contiguous() -> None:
                    nonlocal next_write
                    async with write_lock:
                        while next_write in pending:
                            chunk = pending.pop(next_write)
                            next_write += len(chunk)
                            await asyncio.to_thread(sink.write, chunk)
                            advanced.set()

                async def lane(at: int) -> int:
                    got = 0
                    pieces = self.iter_download(location, offset=at, stride=LANES * PIECE,
                                                request_size=PIECE, dc_id=media.dc_id)  # fmt: skip
                    try:
                        ahead = aiter(pieces)
                        while True:
                            while at > next_write and at - next_write >= reorder_cap:
                                advanced.clear()
                                if at - next_write >= reorder_cap:
                                    await advanced.wait()
                            async with self.pace:
                                piece = await anext(ahead, None)
                            if piece is None:
                                break
                            pending[at] = piece
                            if next_write in pending:
                                await flush_contiguous()
                            got, at = got + len(piece), at + LANES * PIECE
                            if at >= total:
                                break
                    finally:
                        await pieces.close()
                    return got

                done_fast = False
                try:
                    async with asyncio.TaskGroup() as group:
                        lanes = [group.create_task(lane(at))
                                 for at in range(0, min(total, LANES * PIECE), PIECE)]  # fmt: skip
                    if pending:
                        await flush_contiguous()
                    if total and sum(t.result() for t in lanes) == total and not pending:
                        done_fast = True
                except* WAITS as e:
                    raise e.exceptions[0] from None
                except* Exception as e:  # noqa: BLE001
                    print(f"fetch: {type(e.exceptions[0]).__name__}, the slow way", file=sys.stderr)
                if not done_fast:
                    sink.seek(0)
                    sink.truncate()
                    await self.download_media(m, sink)
            part_path.replace(path)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

    async def invoke(self, name: str, args: dict, *, write: bool):
        request = await api.build(self, api.allowed(name, write=write), args)
        if api.touches_service(request):
            raise api.Refused("Telegram's login-code chat is closed")
        return api.dump(await self(request))

    async def media(self, peer, files: list[dict]) -> list:
        """What to give to `send_file`. Telethon takes the files of an album one after another, and to each asks Telegram for
        its place: here all of them are ready before it begins."""
        async def ready(source: dict):
            file = source["url"] if "url" in source else await self.uploaded(source)
            if len(files) == 1:
                return file
            _, media, _ = await self._file_to_media(file, nosound_video=True)
            kept = await self(functions.messages.UploadMediaRequest(peer, media))
            item = getattr(kept, "photo", None) or getattr(kept, "document", None)
            if item is None:
                raise api.Refused(f"Telegram returned no media for {source.get('name', 'file')}")
            return utils.get_input_media(item)

        return await together([ready(f) for f in files])

    async def uploaded(self, source: dict, kind: str = "InputFile"):
        if ERRAND.get() is Errand.READ:
            raise api.Refused("reading takes no file: use `do`")
        if kind not in ("InputFile", "InputMedia"):
            raise api.Refused(f"an upload cannot fill {kind}")
        data, name = file_bytes(source)
        file = await self.sent_up(data, name)
        if kind == "InputFile":
            return file
        _, media, _ = await self._file_to_media(file, force_document=True)
        return media

    async def sent_up(self, data: bytes | str, name: str) -> types.TypeInputFile:
        """Telethon sends one piece at a time, and gives the whole file up when one of them is lost."""
        in_memory = isinstance(data, bytes)
        with contextlib.nullcontext() if in_memory else open(data, "rb") as source:
            before = None if in_memory else os.fstat(source.fileno())
            size = len(data) if in_memory else before.st_size
            number, parts, big = secrets.randbits(63), max(1, -(-size // PIECE)), size > BIG
            whole = None if big else await asyncio.to_thread(checksum, data)  # Telegram asks it of small ones
            fd = None if in_memory else source.fileno()
            io_lock = threading.Lock()
            use_pread = not in_memory and hasattr(os, "pread")

            def read_piece(offset: int) -> bytes:
                if in_memory:
                    return data[offset : offset + PIECE]
                if use_pread:
                    return _pread_all(fd, PIECE, offset)
                with io_lock:
                    source.seek(offset)
                    return _read_exact(source, PIECE)

            width = min(LANES, parts)
            first_wave = ([read_piece(n * PIECE) for n in range(width)] if in_memory
                          else await asyncio.to_thread(lambda: [read_piece(n * PIECE) for n in range(width)]))

            async def lane(first: int) -> None:
                ERRAND.set(Errand.READ)  # a piece that is sent twice is still one piece
                for at in range(first, parts, LANES):
                    if at < width:
                        piece, first_wave[at] = first_wave[at], b""
                    else:
                        piece = read_piece(at * PIECE) if in_memory else await asyncio.to_thread(read_piece, at * PIECE)
                    req = (functions.upload.SaveBigFilePartRequest(number, at, parts, piece) if big
                           else functions.upload.SaveFilePartRequest(number, at, piece))  # fmt: skip
                    await self._insist(req, self.sending)

            await together([lane(n) for n in range(width)])
            after = None if in_memory else os.fstat(fd)
        if before and (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise api.Refused(f"{name} changed while it was read: nothing was sent")
        return types.InputFileBig(number, parts, name) if big else custom.InputSizedFile(number, parts, name, whole, size)

    async def _insist(self, request, permit: asyncio.Semaphore | None = None) -> None:
        for left in reversed(range(STUBBORN)):
            try:
                if permit is None:
                    await self(request)
                else:
                    async with permit:
                        await self(request)
                return
            except (TimeoutError, ConnectionError, errors.ServerError, errors.TimedOutError):
                if not left:
                    raise
                await asyncio.sleep(2)


async def together(works: list) -> list:
    """If one fails, the others stop before the failure is told."""
    tasks = [asyncio.ensure_future(work) for work in works]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _pread_all(fd: int, size: int, offset: int) -> bytes:
    chunks = []
    got = 0
    while got < size:
        chunk = os.pread(fd, size - got, offset + got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    done = 0
    while done < len(view):
        done += os.pwrite(fd, view[done:], offset + done)


def _read_exact(source, size: int) -> bytes:
    chunks = []
    got = 0
    while got < size:
        chunk = source.read(size - got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def checksum(source: bytes | str):
    if isinstance(source, bytes):
        return hashlib.md5(source, usedforsecurity=False)
    with open(source, "rb") as f:
        return hashlib.file_digest(f, lambda: hashlib.md5(usedforsecurity=False))


def weight(size) -> int:
    return max(getattr(size, "sizes", None) or [getattr(size, "size", 0)])


def unread_in(dialog) -> bool:
    return bool(dialog.unread_count or dialog.dialog.unread_mark)


def unanswered(dialog) -> bool:
    last, who = dialog.message, dialog.entity
    if not dialog.is_user or not last or last.out or who.bot or who.is_self or who.deleted:
        return False
    return not isinstance(getattr(last, "action", None), types.MessageActionContactSignUp)


def file_bytes(source: dict) -> tuple[bytes | str, str]:
    name = Path(source.get("name") or "file").name
    if "text" in source:
        return source["text"].encode(), name
    if "base64" in source:
        return base64.b64decode(source["base64"], validate=True), name
    token = source.get("token", "")
    if not re.fullmatch(r"[\w-]{43}", token) or not (path := FILES / token).is_file():
        raise api.Refused("unknown or expired upload token")
    return str(path), name


async def start(accounts: list[Account]) -> None:
    await asyncio.gather(*(a.connect() for a in accounts))
    for account in list(accounts):
        if not await account.is_user_authorized():
            print(f"{account.alias}: not logged in, left out", file=sys.stderr)
            await account.disconnect()
            accounts.remove(account)
    taken = set()
    for account in list(accounts):
        me = (await account.get_me()).id
        try:
            account.log.own(me)
            if me in taken:
                raise api.Refused("the same Telegram user is here under another name")
            taken.add(me)
        except api.Refused as e:
            print(f"{account.alias}: signed in as {me}, but {e}; left out", file=sys.stderr)
            await account.disconnect()
            accounts.remove(account)
    if not accounts:  # stay and say so: a service that falls is started again for ever
        print("no account is logged in", file=sys.stderr)
        return
    await asyncio.gather(*(a.learn_names() for a in accounts))
