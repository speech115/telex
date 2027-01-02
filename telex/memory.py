import functools
import json
import re
import sqlite3
import time
from typing import NamedTuple

from . import api, words

PICTURE = ("(SELECT p.text FROM pictures JOIN picture_texts p USING(hash) "
           "WHERE peer_id=m.peer_id AND message_id=m.message_id)")  # fmt: skip
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS facts(name TEXT PRIMARY KEY, value) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS spans(peer_id INTEGER, low INTEGER, high INTEGER,
  PRIMARY KEY(peer_id, low)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS chats(peer_id INTEGER PRIMARY KEY, name TEXT, kind TEXT, username TEXT);
CREATE TABLE IF NOT EXISTS vocabulary(root TEXT, ending TEXT, PRIMARY KEY(root, ending)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pictures(peer_id INTEGER, message_id INTEGER, hash TEXT,
  PRIMARY KEY(peer_id, message_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS picture_texts(hash TEXT PRIMARY KEY, text TEXT, recogniser TEXT, at TEXT) WITHOUT ROWID;
CREATE VIRTUAL TABLE IF NOT EXISTS word_index USING fts5(text, tags, detail=column, content='',
  contentless_delete=1, prefix='2 3', tokenize='unicode61');
CREATE INDEX IF NOT EXISTS by_seq ON messages(seq, came);
CREATE INDEX IF NOT EXISTS changed_since ON messages(came, seq, peer_id, message_id) WHERE came>0 AND seq<>came;
CREATE INDEX IF NOT EXISTS unsigned ON messages(id) WHERE from_id IS NULL AND peer_id>0;
CREATE INDEX IF NOT EXISTS transcripts_active ON transcripts(status, peer_id, message_id, attempts, media_status, updated_at)
  WHERE status IN ('pending', 'retryable');
CREATE INDEX IF NOT EXISTS photos_by_date ON messages(date DESC, peer_id, message_id, edited_at, seq, came)
  WHERE payload->>'$.media'='photo' AND deleted_at IS NULL;
CREATE TRIGGER IF NOT EXISTS gone_before_it_came AFTER INSERT ON messages BEGIN
  UPDATE messages SET deleted_at=t.deleted_at FROM tombstones t WHERE messages.id=NEW.id AND t.message_id=NEW.message_id
    AND t.peer_id IN (NEW.peer_id, iif(NEW.peer_id>-1000000000000, 0, NEW.peer_id));
END;
CREATE TRIGGER IF NOT EXISTS count_messages_ins AFTER INSERT ON messages BEGIN
  INSERT INTO facts VALUES('messages_count', 1) ON CONFLICT(name) DO UPDATE SET value=value+1;
END;
CREATE TRIGGER IF NOT EXISTS count_messages_del AFTER DELETE ON messages BEGIN
  UPDATE facts SET value=max(0, value-1) WHERE name='messages_count';
END;
DROP TABLE IF EXISTS fts;
DROP INDEX IF EXISTS by_id;
DROP INDEX IF EXISTS by_sender;
DROP VIEW IF EXISTS changes;
CREATE VIEW changes AS SELECT m.seq, m.peer_id, c.name AS chat, c.kind AS chat_kind, m.message_id, m.date, m.from_id,
  coalesce(m.payload->>'$.from.name', m.payload->>'$.from') AS sender,
  CASE WHEN m.payload->>'$.forwarded_from.id'=777000 THEN NULL ELSE m.text END AS text,
  t.text AS transcript, {PICTURE} AS picture_text,
  coalesce(m.payload->>'$.media_kind', m.payload->>'$.media') AS media, m.edited_at, m.deleted_at
  FROM messages m LEFT JOIN chats c USING(peer_id) LEFT JOIN transcripts t USING(peer_id, message_id)
  WHERE m.peer_id<>777000;
"""
ROW_BITS = 28
TIME_THEN_ROW = f"(CAST(coalesce(strftime('%s', m.date), 0) AS INTEGER)<<{ROW_BITS} | m.id)"
ROW_OF_PLACE = f"place & {(1 << ROW_BITS) - 1}"
NEVER_NEWS = "(came=-seq)"
MANY = 64
END = chr(0x10FFFF)
OR = re.compile(r"\s+(?:OR|ИЛИ)\s+|\s*\|\s*")
root = functools.lru_cache(maxsize=50_000)(words.root)


def now_ms() -> int:
    return int(time.time() * 1000)


def first_place(second: int) -> int:
    return second << ROW_BITS


class Hole(NamedTuple):
    below: int
    above: int

    @property
    def between_known(self) -> bool:
        return self.above > 0


@functools.lru_cache(maxsize=4096)
def tag(sign: str, what) -> str:
    """The index knows letters and digits alone: a minus and an underscore would part a word in two."""
    return sign + re.sub(r"[\W_]", "", str(what).replace("-", "m"))


class Memory:
    """What the log of `tg.Log` knows about its rows, apart from how they are written."""

    clock = 0
    db: sqlite3.Connection

    def put(self, rows: list[dict], *, asked: bool = False, live: bool = False) -> None:
        raise NotImplementedError

    def found_out(self, key: tuple[int, int]) -> None:
        raise NotImplementedError

    def prepare(self, norm) -> None:
        self.norm = norm
        self.follow: set[int] = set()
        self.channels: set[int] = set()
        for name in {"seq", "came"} - {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}:
            self.db.execute(f"ALTER TABLE messages ADD COLUMN {name} INTEGER")
        Memory.clock = max(Memory.clock, self.head())
        if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='fts'").fetchone():
            with self.db:
                self.db.execute("UPDATE messages SET seq=NULL WHERE seq IS NOT NULL")
                self.db.execute("DROP TABLE IF EXISTS word_index")
        self.db.executescript(SCHEMA)
        if self.fact("messages_count") is None:
            self.remember("messages_count", self.db.execute("SELECT count(*) FROM messages").fetchone()[0])
        self.pieces, self.carried = True, 0
        cfg = dict(self.db.execute("SELECT k, v FROM word_index_config WHERE k IN ('automerge','usermerge','crisismerge')"))
        want = {"automerge": 0, "usermerge": 2, "crisismerge": 64}
        if any(cfg.get(k) != v for k, v in want.items()):
            with self.db:
                for k, v in want.items():
                    if cfg.get(k) != v:
                        self.db.execute("INSERT INTO word_index(word_index, rank) VALUES(?, ?)", (k, v))  # see tidy()
        self.begun = self.fact("begun") or self.remember("begun", now_ms())
        self.number(commit=True)

    def fact(self, name: str):
        found = self.db.execute("SELECT value FROM facts WHERE name=?", (name,)).fetchone()
        return found and found[0]

    def remember(self, name: str, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO facts VALUES(?,?)", (name, value))
        return value

    @staticmethod
    def tick() -> int:
        Memory.clock = max(Memory.clock + 1, now_ms())
        return Memory.clock

    def head(self) -> int:
        return self.db.execute("SELECT max(seq) FROM messages").fetchone()[0] or 0

    def busiest(self, me: int | None) -> list[int]:
        """Supergroups with news of the last day; the names of chats are not known yet after a start. The plus signs keep SQLite on the index by time."""
        return [p for (p,) in self.db.execute(
            "SELECT peer_id FROM messages WHERE seq>=? AND came>0 AND +peer_id<-1000000000000 "
            "AND NOT EXISTS(SELECT 1 FROM chats c WHERE c.peer_id=messages.peer_id AND c.kind='channel') "
            "GROUP BY +peer_id ORDER BY sum(from_id IS ?)>0 DESC, count(*) DESC", (now_ms() - 86_400_000, me))]  # fmt: skip

    def attached(self, since: str, kinds: tuple[str, ...]) -> list[tuple[int, int]]:
        """What people sent to the owner with a file, and did not delete."""
        return self.db.execute(
            "SELECT peer_id, message_id FROM messages WHERE seq>=unixepoch(?1)*1000 AND date>=?1 AND +peer_id>0 AND from_id=+peer_id "
            "AND deleted_at IS NULL AND payload->>'$.media' IN (SELECT value FROM json_each(?2)) ORDER BY seq DESC",
            (since, json.dumps(kinds))).fetchall()  # fmt: skip

    def was_deleted(self, chat: int, message: int) -> bool:
        row = self.db.execute("SELECT deleted_at FROM messages WHERE peer_id=? AND message_id=?", (chat, message)).fetchone()
        return bool(row and row[0])

    def deleted_keys(self, keys: list[tuple[int, int]]) -> set[tuple[int, int]]:
        if not keys:
            return set()
        return {keys[i] for (i,) in self.db.execute(
            "SELECT key FROM json_each(?) AS pair WHERE EXISTS ("
            "SELECT 1 FROM messages WHERE peer_id=pair.value->>0 AND message_id=pair.value->>1 AND deleted_at IS NOT NULL)",
            (json.dumps(keys),),
        )}

    def unpictured(self, history: bool, limit: int) -> list[tuple]:
        return self.db.execute(
            "SELECT peer_id, message_id, edited_at FROM messages m WHERE payload->>'$.media'='photo' AND deleted_at IS NULL "
            f"AND {'TRUE' if history else f'NOT {NEVER_NEWS}'} AND NOT EXISTS(SELECT 1 FROM pictures p "
            "WHERE p.peer_id=m.peer_id AND p.message_id=m.message_id) ORDER BY date DESC LIMIT ?", (limit,)
        ).fetchall()  # fmt: skip

    def bump(self, ids, *, quiet: bool = False) -> None:
        for i in ids:
            n = self.tick()
            self.db.execute(f"UPDATE messages SET came=CASE WHEN ?1 AND {NEVER_NEWS} THEN -?2 ELSE came END, seq=?2 "
                            "WHERE id=?3", (quiet, n, i))  # fmt: skip

    def number(self, *, commit: bool) -> None:
        while ids := [i for (i,) in self.db.execute("SELECT id FROM messages WHERE seq IS NULL LIMIT 1000")]:
            self.db.executemany("UPDATE messages SET seq=?1, came=-?1 WHERE id=?2", [(self.tick(), i) for i in ids])
            self.index(ids)
            if commit:
                self.db.commit()

    def news(self, since: int, limit: int, *, match: str = "", chat: int = 0, sender: int = 0,
             me: int = 0, skip=()) -> list[tuple]:  # fmt: skip
        few = match and len(self.db.execute("SELECT 1 FROM messages WHERE seq>? LIMIT ?", (since, MANY)).fetchall()) < MANY
        said = (f"EXISTS(SELECT 1 FROM word_index WHERE word_index MATCH :match AND rowid={TIME_THEN_ROW})" if few
                else f"m.id IN (SELECT {ROW_OF_PLACE} FROM (SELECT rowid AS place FROM word_index WHERE word_index MATCH :match))")
        rules = {"m.peer_id=:chat": chat, "m.from_id=:sender": sender, "m.from_id IS NOT :me": me,
                 said: match}  # fmt: skip
        if not chat:
            rules["m.peer_id NOT IN (SELECT value FROM json_each(:skip))"] = bool(skip)
        return self.db.execute(
            "SELECT m.seq, m.came, m.edited_at, t.updated_at, m.peer_id, m.from_id, m.payload, m.deleted_at, t.text, "
            f"{PICTURE} FROM messages m INDEXED BY by_seq LEFT JOIN transcripts t USING(peer_id, message_id) "
            f"WHERE m.seq>:since AND NOT {NEVER_NEWS} AND m.peer_id<>{api.SERVICE_PEER}"
            + "".join(f" AND {rule}" for rule, value in rules.items() if value) + " ORDER BY m.seq LIMIT :limit",
            {"since": since, "chat": chat, "sender": sender, "me": me, "match": match, "limit": limit,
             "skip": json.dumps(list(skip)) if skip else "[]"},
        ).fetchall()  # fmt: skip

    def overtaken(self, was: int, place: int) -> list[tuple[int, int]]:
        """Messages that came between these two places in the news and stand after both, because they were changed since."""
        return self.db.execute("SELECT peer_id, message_id FROM messages INDEXED BY changed_since "
                               "WHERE came>0 AND seq<>came AND came>:was AND came<=:place AND seq>:place",
                               {"was": was, "place": place}).fetchall()  # fmt: skip

    def stands_after(self, place: int, chat: int, message: int) -> bool:
        return bool(self.db.execute("SELECT 1 FROM messages WHERE peer_id=? AND message_id=? AND seq>?",
                                    (chat, message, place)).fetchone())  # fmt: skip

    def index(self, ids: list[int]) -> None:
        rows = [r for start in range(0, len(ids), 1000) for r in self.db.execute(
            f"SELECT {TIME_THEN_ROW}, m.text, t.text, {PICTURE}, m.peer_id, m.from_id, "
            "coalesce(t.media_kind, iif(t.peer_id, 'voice', NULL), m.payload->>'$.media_kind', m.payload->>'$.media') "
            "FROM json_each(?) AS batch JOIN messages m ON m.id=batch.value "
            f"LEFT JOIN transcripts t USING(peer_id, message_id) WHERE m.peer_id<>{api.SERVICE_PEER}",
            (ids[0] if len(ids) == 1 else json.dumps(ids[start:start + 1000]),))]  # fmt: skip
        found, self.pieces = set(), self.pieces or bool(rows)
        batch = []
        for place, *texts, chat, sender, kind in sorted(rows):  # out of order each row would be a file of its own
            text = self.norm(" ".join(filter(None, texts)))
            found.update(text.split())
            tags = " ".join(tag(*x) for x in (("c", chat), ("s", sender), ("k", kind)) if x[1])
            batch.append((place, text, tags))
        if batch:
            self.db.executemany("INSERT OR REPLACE INTO word_index(rowid, text, tags) VALUES(?,?,?)", batch)
        if found:
            self.db.executemany("INSERT OR IGNORE INTO vocabulary VALUES(?,?)",
                                ((r := root(w), w[len(r):]) for w in found))  # fmt: skip

    def forms(self, word: str) -> str:
        ask, mine = self.db.execute, root(word)
        alike = {word} | {mine + e for (e,) in ask("SELECT ending FROM vocabulary WHERE root=?", (mine,))}
        if len(word) < 3:
            return " OR ".join([*(f'"{w}"' for w in alike), *([f'"{word}"*'] if len(word) == 2 else [])])
        longer = {r + e for r, e in ask("SELECT root, ending FROM vocabulary WHERE root>=? AND root<? LIMIT ?",
                                        (word, word + END, MANY + 1))}  # fmt: skip
        for at in range(1, len(word)):
            if len(longer) > MANY:
                break
            head, tail = word[:at], word[at:]
            longer |= {head + e for (e,) in ask("SELECT ending FROM vocabulary WHERE root=? AND ending>=? AND ending<?",
                                                (head, tail, tail + END))}  # fmt: skip
        begins = [f'"{word}"*'] if len(longer) > MANY else [f'"{w}"' for w in longer - alike]
        return " OR ".join([*(f'"{w}"' for w in alike), *begins])

    def match(self, query: str, **tags) -> str:
        sides = [side for x in OR.split(query) if (side := self.norm(x).split())]
        said = " OR ".join("(" + " AND ".join(f"({self.forms(w)})" for w in side) + ")" for side in sides)
        parts = [f"text : ({said})"] if said else []
        for sign, wanted in tags.items():
            wanted = wanted if isinstance(wanted, tuple) else (wanted,) if wanted else ()
            if wanted:
                parts.append("tags : (" + " OR ".join(f'"{tag(sign, w)}"' for w in wanted) + ")")
        return " AND ".join(parts)

    def known_picture(self, name: str) -> bool:
        return bool(self.db.execute("SELECT 1 FROM picture_texts WHERE hash=?", (name,)).fetchone())

    def pictured(self, version: tuple[int, int, str | None], name: str, read: tuple[str, str] | None = None) -> None:
        with self.db:
            if read:
                self.db.execute("INSERT OR REPLACE INTO picture_texts VALUES(?,?,?,datetime('now'))", (name, *read))
            still = self.db.execute("INSERT OR REPLACE INTO pictures SELECT peer_id, message_id, ? FROM messages "
                                    "WHERE peer_id=? AND message_id=? AND edited_at IS ?", (name, *version)).rowcount  # fmt: skip
            if still and (self.db.execute("SELECT text FROM picture_texts WHERE hash=?", (name,)).fetchone() or [""])[0]:
                self.found_out(version[:2])

    def unfindable(self) -> int:
        lost = 0
        for place, chat, *texts in self.db.execute(
            f"SELECT {TIME_THEN_ROW}, m.peer_id, m.text, t.text, {PICTURE} FROM messages m LEFT JOIN transcripts t "
            f"USING(peer_id, message_id) WHERE m.peer_id<>{api.SERVICE_PEER}"
        ).fetchall():  # fmt: skip
            all_words = [f'text : "{w}"' for w in sorted(set(self.norm(" ".join(filter(None, texts))).split()))]
            asked = [[f'tags : "{tag("c", chat)}"'], *(all_words[i : i + 50] for i in range(0, len(all_words), 50))]
            lost += not all(self.db.execute("SELECT 1 FROM word_index WHERE word_index MATCH ? AND rowid=?",
                                            (" AND ".join(some), place)).fetchone() for some in asked)  # fmt: skip
        return lost

    def span(self, chat: int, low: int, high: int) -> None:
        near = self.db.execute("SELECT low, high FROM spans WHERE peer_id=? AND low<=? AND high>=?",
                               (chat, high + 1, low - 1)).fetchall()  # fmt: skip
        if len(near) == 1 and near[0][0] <= low and near[0][1] >= high:
            return
        self.db.executemany("DELETE FROM spans WHERE peer_id=? AND low=?", [(chat, a) for a, _ in near])
        self.db.execute("INSERT INTO spans VALUES(?,?,?)",
                        (chat, min([low, *(a for a, _ in near)]), max([high, *(b for _, b in near)])))  # fmt: skip

    def news_begin_after(self, chat: int, id: int) -> None:
        self.span(chat, id + 1, id)

    def last_skip(self, chat_id: int | None, since: str) -> str | None:
        where = "*" if chat_id is None else chat_id if chat_id < -1000000000000 else 0
        return self.db.execute("SELECT max(value) FROM facts WHERE name GLOB ? AND value>?", (f"unchecked {where}", since)).fetchone()[0]

    def news_were_skipped_in(self, what: str = "skipped") -> set[int]:
        return {int(name[len(what) + 1:]) for (name,) in self.db.execute("SELECT name FROM facts WHERE name GLOB ?", (f"{what} *",))}

    def grown(self, chat: int, id: int) -> None:
        if chat in self.follow:
            self.db.execute("UPDATE spans SET high=?2 WHERE peer_id=?1 AND high<?2 "
                            "AND low=(SELECT max(low) FROM spans WHERE peer_id=?1)", (chat, id))  # fmt: skip

    def holes(self) -> dict[int, Hole]:
        rows = self.db.execute(
            "SELECT s.peer_id, max(s.low), CASE WHEN count(*)=1 THEN 0 ELSE "
            "(SELECT high FROM spans t WHERE t.peer_id=s.peer_id ORDER BY low DESC LIMIT 1 OFFSET 1) END "
            "FROM spans s GROUP BY s.peer_id HAVING max(s.low)>1 ORDER BY s.peer_id"
        )
        return {chat: Hole(below, above) for chat, below, above in rows}

    def within(self, chat: int, low: int, high: int) -> list[int]:
        return [i for (i,) in self.db.execute(
            "SELECT message_id FROM messages WHERE peer_id=? AND message_id BETWEEN ? AND ? AND deleted_at IS NULL",
            (chat, low, high))]  # fmt: skip

    def count_within(self, chat: int, low: int, high: int) -> int:
        return self.db.execute(
            "SELECT count(*) FROM messages WHERE peer_id=? AND message_id BETWEEN ? AND ? AND deleted_at IS NULL",
            (chat, low, high),
        ).fetchone()[0]

    def top_span(self, chat: int) -> tuple[int, int] | None:
        row = self.db.execute("SELECT low, high FROM spans WHERE peer_id=? ORDER BY low DESC LIMIT 1", (chat,)).fetchone()
        return (row[0], row[1]) if row else None

    def span_containing(self, chat: int, msg_id: int) -> tuple[int, int] | None:
        row = self.db.execute("SELECT low, high FROM spans WHERE peer_id=? AND low<=? AND high>=? ORDER BY low DESC LIMIT 1",
                              (chat, msg_id, msg_id)).fetchone()  # fmt: skip
        return (row[0], row[1]) if row else None

    def covered(self, keys: list[tuple[int, int]]) -> set[tuple[int, int]]:
        if not keys:
            return set()
        return {keys[i] for (i,) in self.db.execute(
            "SELECT key FROM json_each(?) AS pair WHERE EXISTS ("
            "SELECT 1 FROM spans WHERE peer_id=pair.value->>0 AND low<=pair.value->>1 AND high>=pair.value->>1)",
            (json.dumps(keys),),
        )}

    def is_whole(self, chat: int, top_id: int) -> bool:
        return self.whole_span(self.top_span(chat), top_id)

    @staticmethod
    def whole_span(top: tuple[int, int] | None, top_id: int) -> bool:
        return bool(top and top[0] == 1 and top[1] >= top_id)

    def invalidate(self, chat: int | None = None, *, non_channels: bool = False) -> None:
        with self.db:
            if non_channels:
                self.db.execute("DELETE FROM spans WHERE peer_id>-1000000000000")
                self.follow = {p for p in self.follow if p <= -1000000000000}
            elif chat is None:
                self.db.execute("DELETE FROM spans")
                self.follow.clear()
            else:
                self.db.execute("DELETE FROM spans WHERE peer_id=?", (chat,))
                self.follow.discard(chat)

    def page(self, chat: int, rows: list[dict], low: int, high: int, *, asked: bool = False) -> None:
        with self.db:
            self.put(rows, asked=asked)
            self.span(chat, low, high)
