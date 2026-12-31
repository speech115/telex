"""What Telegram does with a copy, as seen live:

- a forward silently drops the link of an answer, and cannot land under a post in the comments;
- a random id that it knows brings the earlier message instead of a new one, unless that was deleted
  (bench: results/conformance.md). For how long it remembers is unknown, so the copy itself is read first.
"""

import asyncio
import contextlib
import copy as copying
import hashlib
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterable, Set
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple, get_args

from telethon import errors, utils
from telethon.tl import functions, types

from . import api, carry, instead, lookup, match, proof
from .carry import Unfit
from .quota import Quota

BATCH = 100
PAUSE = 2
BETWEEN = 0.3  # 2978 messages in ten minutes went through at this pace on 2026-12-17
FRESH = 600  # seconds for which the right to read a file is not asked for again
CAPTIONED = (types.MessageMediaPhoto, types.MessageMediaDocument, types.MessageMediaWebPage)
NAMED = "a forward names the author of the comment"
DELETED = "its post was deleted before anybody knew where its copy stands"
EARLIER = "an earlier run could not keep it"
TWICE = "its author rewrote it: an extra message in the copy may be its older text, or somebody's note"
GUESS = "known in the copy only by a few words or the size of a picture: it may be somebody's note, so later edits do not reach it"
ABSENT = "not in the copy where it should stand: removed by hand, refused by Telegram, or there in older words"
APART = "it stands apart from its album"
SPLIT = "longer than Telegram takes at once: it stands in several messages"
THIS_MESSAGE_REFUSED = re.compile("BROADCAST_PUBLIC_VOTERS|TODO|STORY|GIVEAWAY|IMAGE|GIF|AUDIO|EMOTICON|CUSTOM_EMOJI|MEDIA|WEBPAGE|PHOTO|VIDEO|DOCUMENT|MESSAGE_(EMPTY|TOO_LONG)|POLL|QUIZ|ENTIT|STICKER|GAME|BUTTON|REPLY_MARKUP|FILE_|LOCATION_|RICH_|PREMIUM_ACCOUNT|CHAT_FORWARDS_RESTRICTED")
MOST_REFUSED_IN_A_ROW = 3
FEWEST = 3
LONGEST_NAMED_CAPTION, LONGEST_NAMED_TEXT = 900, 3900
type Way = Literal["forward", "anew", "carried", "bare", "words", "plain words"]
WAYS: tuple[Way, ...] = get_args(Way.__value__)
EDITABLE = {"message", "entities", "media", "invert_media"}
LEDGER = """
CREATE TABLE IF NOT EXISTS clone(source INTEGER, copy INTEGER, base INTEGER);
CREATE TABLE IF NOT EXISTS auto(on_ INTEGER);
CREATE TABLE IF NOT EXISTS owner(id INTEGER);
CREATE TABLE IF NOT EXISTS sent(id INTEGER PRIMARY KEY, what TEXT);
CREATE TABLE IF NOT EXISTS marks(id INTEGER PRIMARY KEY, mark TEXT);
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY, copy INTEGER UNIQUE, left_out TEXT, losses TEXT);
CREATE TABLE IF NOT EXISTS rest(copy INTEGER PRIMARY KEY, id INTEGER);
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, new INTEGER, handle BLOB, at INTEGER);
CREATE TABLE IF NOT EXISTS pieces(name TEXT, lane INTEGER, at INTEGER, began REAL, PRIMARY KEY(name, lane));
"""


def refusal(e: errors.RPCError) -> str:
    """Telegram's own word for it. Telethon keeps that word only for the errors it does not know."""
    name = type(e).__name__.removesuffix("Error")
    return str(e.message) if name in ("BadRequest", "RPC", "Forbidden") else re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).upper()


def fault(e: Unfit | errors.RPCError) -> str:
    if isinstance(e, Unfit):
        return str(e)
    if not THIS_MESSAGE_REFUSED.match(word := refusal(e)):
        raise e
    return word


def number(source: int, copy: int, post: int, part: int = 0) -> int:
    return int.from_bytes(hashlib.sha256(f"{source}/{copy}/{post}/{part}".encode()).digest()[:8]) >> 1


class Stop(api.Refused):
    pass


class Full(Exception):
    """Telegram takes no more of this kind for now, and nothing of it was sent."""


@dataclass
class Unit:
    messages: list
    way: Way = "forward"
    reply: types.InputReplyToMessage | None = None
    losses: dict[str, str] = field(default_factory=dict)
    spared: bool = False

    @property
    def resend(self) -> bool:
        return self.way != "forward"

    @property
    def manner(self) -> tuple:
        first = self.messages[0]
        return self.resend, first.fwd_from is None, bool(first.silent)


@dataclass
class Posts:
    source: int
    copy: int
    pairs: dict[int, int]
    passed: frozenset = frozenset()
    speaks: bool = True

    def edge(self, repeats: dict[int, int]) -> float:
        last = max(self.pairs, default=0)
        return min((i for post, i in repeats.items() if post > last and post not in self.passed), default=float("inf"))


class Chats(NamedTuple):
    source: int
    copy: int
    begun_after: int


class Ledger:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path)
        self.db.executescript(LEDGER)
        self.up, self.noted = {}, 0.0  # what has gone up since the last note of it

    def close(self) -> None:
        """Python itself closes a dropped connection only at some later garbage collection."""
        self.db.close()

    @property
    def begun(self) -> bool:
        return self.db.execute("SELECT 1 FROM clone").fetchone() is not None

    @property
    def chats(self) -> Chats:
        return Chats(*self.db.execute("SELECT source, copy, base FROM clone").fetchone())

    def begin(self, source: int, copy: int, base: int) -> None:
        with self.db:
            self.db.execute("INSERT INTO clone VALUES(?,?,?)", (source, copy, base))

    @property
    def owner(self) -> int | None:
        found = self.db.execute("SELECT id FROM owner").fetchone()
        return found and found[0]

    @owner.setter
    def owner(self, account: int) -> None:
        with self.db:
            self.db.execute("INSERT INTO owner SELECT ? WHERE NOT EXISTS (SELECT 1 FROM owner)", (account,))

    @property
    def auto(self) -> bool:
        return bool(self.db.execute("SELECT on_ FROM auto").fetchone())

    @auto.setter
    def auto(self, on: bool) -> None:
        with self.db:
            self.db.execute("DELETE FROM auto")
            if on:
                self.db.execute("INSERT INTO auto VALUES(1)")

    def marks(self) -> dict[int, str]:
        return dict(self.db.execute("SELECT id, mark FROM marks"))

    def leave_out(self, id: int | list[int], why: str) -> None:
        with self.db:
            self.db.executemany(
                "INSERT INTO ledger(id, left_out) VALUES(?1,?2) "
                "ON CONFLICT(id) DO UPDATE SET left_out=?2", [(i, why) for i in (id if isinstance(id, list) else [id])],
            )  # fmt: skip

    def sending(self, messages: list) -> None:
        with self.db:
            self.db.execute("DELETE FROM sent")
            self.db.executemany("INSERT INTO sent VALUES(?,?)", [(m.id, match.likeness(m)) for m in messages])

    def sent(self) -> dict[int, str]:
        return dict(self.db.execute("SELECT id, what FROM sent"))

    def arrived(self, rows: dict[int, int], losses: dict[str, str]) -> None:
        self.learn({i: ([copy], losses) for i, copy in rows.items()})

    def learn(self, rows: dict[int, tuple[list[int], dict[str, str]]], lost: Iterable[int] = ()) -> None:
        with self.db:
            self.db.executemany("DELETE FROM sent WHERE id=?", [(i,) for i in rows])
            self.db.executemany("INSERT OR REPLACE INTO ledger(id, copy, losses) VALUES(?,?,?)",
                                [(i, copy, json.dumps(losses)) for i, ([copy, *_], losses) in rows.items()])  # fmt: skip
            self.db.executemany("INSERT OR REPLACE INTO rest VALUES(?,?)",
                                [(c, i) for i, ([_, *more], _) in rows.items() for c in more])  # fmt: skip
            self.db.executemany("INSERT OR REPLACE INTO ledger(id, left_out) VALUES(?,?)", [(i, ABSENT) for i in lost])

    def pairs(self) -> dict[int, int]:
        return dict(self.db.execute("SELECT id, copy FROM ledger WHERE copy IS NOT NULL"))

    def rest(self) -> dict[int, list[int]]:
        found = {}
        for copy, i in self.db.execute("SELECT copy, id FROM rest ORDER BY copy"):
            found.setdefault(i, []).append(copy)
        return found

    def add_rest(self, i: int, copies: list[int]) -> None:
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO rest VALUES(?,?)", [(c, i) for c in copies])

    def drop_rest(self, copies: list[int]) -> None:
        with self.db:
            self.db.executemany("DELETE FROM rest WHERE copy=?", [(c,) for c in copies])

    def files(self) -> dict[int, int]:
        return dict(self.db.execute("SELECT id, new FROM files"))

    def file(self, i: int) -> tuple[bytes, int | None] | None:
        return self.db.execute("SELECT handle, at FROM files WHERE id=?", (i,)).fetchone()

    def keep_file(self, i: int, new) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,NULL)", (i, new.id, bytes(new)))

    def file_stands(self, new: int, at: int) -> None:
        with self.db:
            self.db.execute("UPDATE files SET at=? WHERE new=?", (at, new))

    def forget_files(self, ids: list[int]) -> None:
        with self.db:
            self.db.executemany("DELETE FROM files WHERE id=?", [(i,) for i in ids])

    def pieces(self, name: str, since: float, now: float, fresh: int) -> tuple[int, dict[int, int]]:
        rows = self.db.execute("SELECT lane, at, began FROM pieces WHERE name=?", (name,)).fetchall()
        if not rows or rows[0][2] < since:
            self.forget_pieces([name])
            rows = [(-1, fresh, now)]
            with self.db:
                self.db.execute("INSERT INTO pieces VALUES(?,-1,?,?)", (name, fresh, now))
        found = {lane: at for lane, at, _ in rows}
        return found.pop(-1), found

    def piece(self, name: str, lane: int, at: int) -> None:
        """A note waits for the disk, so it is made once a second: what is not noted may go up again."""
        self.up[name, lane] = at
        if time.monotonic() - self.noted >= 1:
            self.note_pieces()

    def note_pieces(self) -> None:
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO pieces SELECT name, ?, ?, began FROM pieces "
                                "WHERE name=? AND lane=-1", [(lane, at, name) for (name, lane), at in self.up.items()])  # fmt: skip
        self.up, self.noted = {}, time.monotonic()

    def forget_pieces(self, names: list[str]) -> None:
        with self.db:
            self.db.executemany("DELETE FROM pieces WHERE name=?", [(n,) for n in names])

    @property
    def newest(self) -> int:
        return self.db.execute("SELECT coalesce(max(id), 0) FROM ledger").fetchone()[0]

    def left_out(self) -> dict[int, str]:
        return dict(self.db.execute("SELECT id, left_out FROM ledger WHERE left_out<>''"))

    def losses(self) -> dict[int, dict[str, str]]:
        rows = self.db.execute("SELECT id, losses FROM ledger WHERE losses<>'{}'")
        return {i: json.loads(text) for i, text in rows}


def mark(message, *, renditions: bool = False) -> str:
    seen = [proof.plain(getattr(message, name), renditions=renditions) for name in ("message", "entities", "media")]
    seen.append(proof.files(message.media, renditions=renditions))
    return hashlib.sha256(json.dumps(seen, default=str, sort_keys=True).encode()).hexdigest()


def handle(thing) -> Any:
    """How Telegram is told of a photo or a file that it has."""
    return utils.get_input_photo(thing) if isinstance(thing, types.Photo | types.PhotoEmpty) else utils.get_input_document(thing)


def by_reference(media):
    match media:
        case types.MessageMediaPhoto(photo=types.Photo() as p) if not media.ttl_seconds:
            moving = isinstance(media.video, types.Document) and handle(media.video)
            return types.InputMediaPhoto(handle(p), spoiler=media.spoiler, live_photo=media.live_photo,
                                         video=moving or None)  # fmt: skip
        case types.MessageMediaDocument(document=types.Document() as d) if not media.ttl_seconds:
            cover = media.video_cover and handle(media.video_cover)
            return types.InputMediaDocument(
                handle(d), spoiler=media.spoiler, video_cover=cover,
                video_timestamp=media.video_timestamp,
            )  # fmt: skip
        case types.MessageMediaWebPage(webpage=types.WebPage() as page):
            return types.InputMediaWebPage(
                page.url, force_large_media=media.force_large_media,
                force_small_media=media.force_small_media, optional=True,
            )  # fmt: skip
        case _:
            return None


def again(message) -> Any:
    media = message.media
    if message.rich_message or getattr(media, "ttl_seconds", None):
        raise TypeError("rich or disappearing message")
    if media is None:
        return None
    if found := by_reference(media):
        return found
    match media:
        case types.MessageMediaWebPage():
            return None
        case types.MessageMediaGeo():
            return types.InputMediaGeoPoint(utils.get_input_geo(media.geo))
        case types.MessageMediaVenue():
            return types.InputMediaVenue(
                utils.get_input_geo(media.geo), media.title, media.address, media.provider,
                media.venue_id, media.venue_type,
            )  # fmt: skip
        case types.MessageMediaContact():
            return types.InputMediaContact(media.phone_number, media.first_name, media.last_name, media.vcard)
        case types.MessageMediaToDo():
            return types.InputMediaTodo(media.todo)
        case types.MessageMediaPoll(poll=poll, results=results):
            right = {r.option for r in results.results or [] if r.correct}
            if right or not poll.quiz:
                numbers = [n for n, a in enumerate(poll.answers) if getattr(a, "option", None) in right]
                poll = copying.copy(poll)
                poll.answers = [types.InputPollAnswer(a.text, by_reference(a.media)) if a.media else a for a in poll.answers]
                return types.InputMediaPoll(
                    poll, correct_answers=numbers or None, solution=results.solution,
                    solution_entities=results.solution_entities, attached_media=by_reference(media.attached_media),
                    solution_media=by_reference(results.solution_media),
                )  # fmt: skip
        case _:
            pass
    raise TypeError(type(media).__name__)


async def group_chat(client, channel: int) -> bool:
    return bool(getattr(await client.get_entity(types.PeerChannel(channel)), "megagroup", False))


async def speaks(client, chat, channel: int) -> bool:
    found = await client(functions.channels.GetSendAsRequest(chat))
    return any(getattr(p.peer, "channel_id", None) == channel for p in found.peers)


def headed(message, name: str):
    message, shift = copying.copy(message), instead.wide(f"{name}\n")
    marks = [copying.copy(e) for e in message.entities or []]
    for e in marks:
        e.offset += shift
    message.named = True
    message.message = f"{name}\n{message.message}" if message.message else name  # Telegram trims the end
    message.entities = [types.MessageEntityBold(0, shift - 1), *marks]
    return message


def signed(source: dict, channel: int, copy: dict | None = None, pairs: dict | None = None,
           silent: bool = False) -> dict:  # fmt: skip
    copy, pairs = copy or {}, pairs or {}
    shown, albums = dict(source), set()
    for i, m in sorted(source.items()):
        if not isinstance(m, types.Message) or not m.reply_to or m.grouped_id in albums:
            continue
        if m.grouped_id:
            albums.add(m.grouped_id)
        name = utils.get_display_name(getattr(m, "sender", None)) or m.post_author or "?"
        own = getattr(m.from_id, "channel_id", None) == channel
        if own and i in pairs:
            sent = getattr(copy.get(pairs[i]), "message", None) or ""
            own = sent == m.message or not f"{sent}\n".startswith(f"{name}\n")
        elif own:
            own = not silent
        if not own and has_room_for_a_name(m):
            shown[i] = headed(m, name)
    return shown


def unlinked(message, name: int):
    """The copy without the link Telegram itself makes of a name that looks like an address."""
    message = copying.copy(message)
    message.entities = [e for e in message.entities or []
                        if e.offset + e.length > name
                        or isinstance(e, types.MessageEntityBold)]  # fmt: skip
    return message


def has_room_for_a_name(message) -> bool:
    try:
        media = again(message)
    except TypeError:
        return False
    document = getattr(message.media, "document", None)
    marks = getattr(document, "attributes", None) or []
    if any(isinstance(a, types.DocumentAttributeSticker) or getattr(a, "round_message", None)
           for a in marks):  # fmt: skip
        return False
    if media and not isinstance(message.media, CAPTIONED):
        return False
    captioned = media and not isinstance(message.media, types.MessageMediaWebPage)
    return len(message.message) <= (LONGEST_NAMED_CAPTION if captioned else LONGEST_NAMED_TEXT)


def units(messages: list, apart: frozenset = frozenset()) -> list[list]:
    found, albums = [], {}
    for m in messages:
        if m.grouped_id and m.grouped_id in albums:
            albums[m.grouped_id].append(m)
        else:
            found.append([m])
            if m.grouped_id and m.grouped_id not in apart:
                albums[m.grouped_id] = found[-1]
    return found


@dataclass
class Work:
    client: Any
    ledger: Ledger
    here: Any
    there: Any
    source: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    posts: Posts | None = None
    voices: bool = False
    twins: dict[int, int] = field(default_factory=dict)
    repeats: dict[int, int] = field(default_factory=dict)
    guarded: bool = False
    unsure: set[int] = field(default_factory=set)
    tail: dict[int, Any] = field(default_factory=dict)
    limits: instead.Room | None = None
    read: dict[int, tuple[float, Any]] = field(default_factory=dict)
    quota: Quota = field(default_factory=Quota)
    trouble: Exception | None = None

    @property
    def link(self) -> str:
        return f"https://t.me/c/{self.ledger.chats.source}"

    @property
    def pairs(self) -> dict[int, int]:
        return self.ledger.pairs() | self.twins

    async def room(self) -> instead.Room:
        self.limits = self.limits or await instead.room(self.client)
        return self.limits

    def guards(self, message) -> bool:
        return self.guarded or bool(message.noforwards)


async def makeable(work: Work, message) -> bool:
    if message.rich_message:
        return work.guards(message) and not message.rich_message.part and (await work.room()).premium
    try:
        again(message)
    except TypeError:
        return False
    return not isinstance(message.media, types.MessageMediaToDo) or (await work.room()).premium


async def possible(work: Work, messages: list, way: Way) -> bool:
    files = any(match.things([m.media, m.rich_message]) for m in messages)
    guarded, one = any(map(work.guards, messages)), len(messages) == 1
    if way == "forward":
        return not guarded
    if way in ("words", "plain words"):
        return one and (way == "words" or bool(instead.picture(messages[0].media)))
    if not all([await makeable(work, m) for m in messages]):
        return False
    if way == "bare":
        return any(isinstance(m.media, types.MessageMediaWebPage) or emoji(m) for m in messages)
    return files if way == "carried" else not (guarded and files)


async def next_way(work: Work, messages: list, after: Way | None = None) -> Way | None:
    for way in WAYS[WAYS.index(after) + 1 if after else 0 :]:
        if await possible(work, messages, way):
            return way
    return None


def emoji(message) -> bool:
    return any(isinstance(e, types.MessageEntityCustomEmoji) for e in message.entities or [])


async def changes(work: Work, messages: list, way: Way, why: str) -> dict[str, str]:
    found, media = {}, [m.media for m in messages]
    if way.endswith("words"):
        why = why or "this channel forbids forwards, and nothing else can carry it"
        found["words"] = f"{instead.kind(messages[0])} told in words: {why}"
        if way == "plain words":
            found["picture"] = why
        return found
    if any(map(emoji, messages)) and (way == "bare" or not (await work.room()).premium):
        found["emoji"] = "only Telegram Premium may send custom emoji"
    if way == "bare" and any(isinstance(m, types.MessageMediaWebPage) for m in media):
        found["preview"] = f"Telegram refuses it ({why})"
    if any(isinstance(m, types.MessageMediaPoll) and m.poll.public_voters for m in media) and not work.voices:
        found["voters"] = "a channel cannot hold a poll with open votes"
    if any(isinstance(m, types.MessageMediaGeoLive) for m in media):
        found["live"] = found["media"] = "the place stands still where it was"
    if any(isinstance(m, types.MessageMediaToDo) and m.completions for m in media):
        found["ticks"] = "only a forward shows what is done"
    marks = [a for m in media for a in getattr(getattr(m, "document", None), "attributes", None) or []]
    if way == "carried" and any(isinstance(a, types.DocumentAttributeSticker) for a in marks):
        found["sticker"] = "uploaded anew it belongs to no set"
    return found


def unsigned(messages: list, named: bool) -> dict[str, str]:
    """What tells who wrote it, and gets lost when it is sent anew. `named`: a name should stand above the words."""
    first, found = messages[0], {}
    if first.fwd_from:
        found["fwd_from"] = "a message sent anew cannot name its first author"
    if any(m.reply_markup for m in messages):
        found["reply_markup"] = "only bots can send buttons"
    if any(m.via_bot_id for m in messages):
        found["via_bot_id"] = "only the bot can sign"
    if named and isinstance(first.from_id, types.PeerUser) and not hasattr(first, "named"):
        found["from_id"] = "there is no room for the author's name"
    return found


async def plan(work: Work, messages: list, pairs: dict[int, int], way: Way | None = None, why: str = "") -> Unit:
    way = way or await next_way(work, messages) or "words"
    unit, first, talk = Unit(messages, way), messages[0], work.voices
    if any(m.post_author for m in messages):
        unit.losses["post_author"] = "Telegram signs only with your own name"
    if work.unsure & {m.id for m in messages}:
        unit.losses["twice"] = TWICE
    if first.grouped_id and len(messages) == 1:
        unit.losses["grouped_id"] = APART
    if any(m.from_id for m in messages):
        unit.losses["from_id"] = "the copy speaks for the channel, not for a person"
    if way == "forward" and not all([await makeable(work, m) for m in messages]):
        if first.reply_to:
            unit.losses["reply_to"] = "this kind of message can only be forwarded"
        if talk and not first.fwd_from:
            unit.losses["fwd_from"] = NAMED
        return unit
    if first.reply_to:
        anew = way if unit.resend else await next_way(work, messages, "forward") or "plain words"
        try:
            unit.reply, unit.way = await answer(work.client, first.reply_to, pairs), anew
        except LookupError as e:
            unit.losses["reply_to"] = e.args[0]
            if talk:
                unit.way = anew
                if root := pairs.get(getattr(first.reply_to, "reply_to_top_id", None) or 0):
                    unit.reply = types.InputReplyToMessage(root)
    if unit.resend:
        unit.losses |= unsigned(messages, talk and not unit.way.endswith("words")) | await changes(work, messages, unit.way, why)
    elif talk and not first.fwd_from:
        unit.losses["fwd_from"] = NAMED
    return unit


async def answer(client, header, pairs: dict[int, int]) -> types.InputReplyToMessage:
    parent, where = getattr(header, "reply_to_msg_id", None), None
    if not parent:
        raise LookupError("an answer to a story or a hidden message")
    if header.reply_to_peer_id is None:
        if (parent := pairs.get(parent)) is None:
            raise LookupError("the message it answers does not exist any more")
    else:
        try:
            where = await client.get_input_entity(header.reply_to_peer_id)
            await client.get_messages(where, ids=[parent])
        except (ValueError, errors.RPCError):
            raise LookupError("the chat it answers in cannot be reached") from None
    return types.InputReplyToMessage(
        parent, reply_to_peer_id=where, quote_text=header.quote_text,
        quote_entities=header.quote_entities, quote_offset=header.quote_offset,
    )  # fmt: skip


async def request(work: Work, batch: list[Unit], messages: list, randoms: list[int]):
    client, posts, first = work.client, work.posts, messages[0]
    if not batch[0].resend:
        named = batch[0].losses.get("fwd_from") == NAMED
        return functions.messages.ForwardMessagesRequest(
            work.here, [m.id for m in messages], work.there, random_id=randoms,
            silent=first.silent, drop_author=first.fwd_from is None and not named,
        )  # fmt: skip
    common = {"silent": first.silent, "reply_to": batch[0].reply}
    if posts and posts.speaks and getattr(first.from_id, "channel_id", None) == posts.source:
        common["send_as"] = await client.get_input_entity(types.PeerChannel(posts.copy))
    if article := first.rich_message:
        rich = types.InputRichMessage(article.blocks, rtl=article.rtl, noautolink=True,
                                      photos=[*map(handle, article.photos)], documents=[*map(handle, article.documents)])  # fmt: skip
        return functions.messages.SendMessageRequest(work.there, first.message, random_id=randoms[0], rich_message=rich, **common)
    common["invert_media"] = first.invert_media
    marks = [await written(client, m.entities) for m in messages]
    if len(messages) > 1:
        parts = [types.InputSingleMedia(again(m), m.message, r, e)
                 for m, r, e in zip(messages, randoms, marks, strict=True)]  # fmt: skip
        return functions.messages.SendMultiMediaRequest(work.there, parts, **common)
    common |= {"message": first.message, "entities": marks[0], "random_id": randoms[0]}
    media, link = again(first), isinstance(first.media, types.MessageMediaWebPage)
    chosen = link and (first.media.manual or first.media.force_large_media
                       or first.media.force_small_media)  # fmt: skip
    if media and (chosen or not link):
        return functions.messages.SendMediaRequest(work.there, media, **common)
    return functions.messages.SendMessageRequest(work.there, no_webpage=not link, **common)


async def ready(work: Work, messages: list, losses: dict[str, str], carried: bool) -> tuple[list, dict[int, list]]:
    if any(match.things([m.media, m.rich_message]) for m in messages):
        messages = await renewed(work, messages)  # https://core.telegram.org/api/file-references
    messages, rest = [instead.shown(m, losses, work.link) for m in messages], {}
    if carried and any(match.things([m.media, m.rich_message]) for m in messages):
        carrier = carry.Carrier(work.client, work.ledger, work.here, work.there, await work.room())
        messages = [await carrier.message(m) for m in messages]
    for n, m in enumerate(messages):
        if (pieces := await parts(work, m)) and len(pieces) > 1:
            messages[n] = m = copying.copy(m)
            (m.message, m.entities), *rest[m.id] = pieces
    return messages, rest


async def parts(work: Work, message) -> list[tuple[str, list]]:
    text, marks, usual = message.message, message.entities, instead.Room()
    room = await work.room() if len(text) > usual.caption else usual
    return instead.cut(text, marks, room.caption if match.things(message.media) else room.text, room.text)


async def renewed(work: Work, messages: list) -> list:
    ids, now = [m.id for m in messages], time.monotonic()
    if any(i not in work.read or now - work.read[i][0] > FRESH for i in ids):
        pairs = work.ledger.pairs()
        ahead = [i for i, m in sorted(work.raw.items()) if i > max(ids) and i not in pairs and isinstance(m, types.Message)
                 and match.things([m.media, m.rich_message])]  # fmt: skip
        asked = [*ids, *ahead[: BATCH - len(ids)]]
        found = await work.client.get_messages(work.here, ids=asked)
        work.read |= {i: (now, m) for i, m in zip(asked, found, strict=True)}
    fresh = [work.read[i][1] for i in ids]
    if None in fresh:
        raise Stop("a post was deleted while it was being copied; run again")
    messages = [copying.copy(m) for m in messages]
    for m, new in zip(messages, fresh, strict=True):
        m.media, m.rich_message = new.media, new.rich_message
    return messages


async def written(client, entities) -> list:
    found = []
    for e in entities or []:
        if isinstance(e, types.MessageEntityMentionName):
            try:
                user: Any = utils.get_input_user(await client.get_input_entity(e.user_id))
            except (ValueError, errors.RPCError):
                continue
            e = types.InputMessageEntityMentionName(e.offset, e.length, user)
        found.append(e)
    return found


def confirmed(result, randoms: list[int]) -> list[int]:
    updates = getattr(result, "updates", [result])
    if any(isinstance(u, types.UpdateNewScheduledMessage) for u in updates):
        raise Stop("Telegram is still converting a video and will put it into the copy by itself; run again later")
    where = {u.random_id: u.id for u in updates if isinstance(u, types.UpdateMessageID)}
    if set(where) != set(randoms):
        raise Stop("Telegram did not confirm every message; run again to match the copy")
    return [where[r] for r in randoms]


async def deliver(work: Work, call, messages: int):
    kind = "forward" if isinstance(call, functions.messages.ForwardMessagesRequest) else "send"
    await work.quota.room(kind, messages)
    work.quota.spend(kind, messages)
    try:
        return await work.client(call)
    except (errors.FloodWaitError, errors.FloodPremiumWaitError) as e:
        print(f"clone: Telegram takes no {kind} for {e.seconds} s, hours {work.quota.hours}", file=sys.stderr)
        work.quota.refused(kind, e.seconds)
        raise Full from e


async def send(work: Work, batch: list[Unit], rejected: tuple = ()) -> None:
    client, ledger, first = work.client, work.ledger, batch[0]
    here, there, _ = ledger.chats
    messages, rest = [m for u in batch for m in u.messages], {}
    randoms, carried = [number(here, there, m.id) for m in messages], first.way not in ("forward", "anew")
    made = messages
    if first.resend:
        made, rest = await ready(work, messages, first.losses, carried)
        if rest:
            first.losses["split"] = SPLIT
    call = await request(work, batch, made, randoms)
    ledger.sending(made)
    try:
        result = await deliver(work, call, len(messages))
    except errors.BadRequestError as e:
        if not first.reply or not re.match("REPLY_(?!MARKUP)|QUOTE_|TOPIC_", word := refusal(e)):
            raise
        rejected = (*rejected, first.reply)
        if word.startswith("QUOTE_") and first.reply.quote_text:
            first.reply = types.InputReplyToMessage(first.reply.reply_to_msg_id, reply_to_peer_id=first.reply.reply_to_peer_id)
            first.losses["reply_to"] = "the words it quotes are not in the copy"
        else:
            stands = await lookup.every_id(client, there)
            alive = {s: d for s, d in work.pairs.items() if stands.get(d)}
            unit = await plan(work, first.messages, alive, first.way)
            first.reply, first.losses = unit.reply, unit.losses | first.losses
        if first.reply in rejected:
            raise
        return await send(work, batch, rejected)
    places, at = confirmed(result, randoms), 0
    for u in batch:
        ledger.arrived({m.id: places[at + n] for n, m in enumerate(u.messages)}, u.losses)
        at += len(u.messages)
    if carried:
        for m, place in zip(made, places, strict=True):
            for thing in match.things([m.media, m.rich_message]):
                ledger.file_stands(thing.id, place)
    await add_parts(work, rest)
    if stood := {m.id: place for m, place in zip(messages, places, strict=True) if place in work.tail}:
        work.unsure -= stood.keys()
        more = ledger.rest()
        ledger.learn(await taken(work, {i: [place, *more.get(i, [])] for i, place in stood.items()}))


async def add_parts(work: Work, rest: dict[int, list]) -> None:
    here, there, _ = work.ledger.chats
    for i, pieces in rest.items():
        first, begun = work.source[i], len(work.ledger.rest().get(i, []))
        under = types.InputReplyToMessage(work.ledger.pairs()[i]) if work.posts else None
        for n, (text, marks) in enumerate(pieces[begun:], begun + 1):
            random = number(here, there, i, n)
            call = functions.messages.SendMessageRequest(
                work.there, text, random_id=random, entities=await written(work.client, marks), reply_to=under,
                no_webpage=True, silent=first.silent)  # fmt: skip
            while True:
                try:
                    result = await deliver(work, call, 1)
                    break
                except Full:
                    continue
            work.ledger.add_rest(i, confirmed(result, [random]))
            await asyncio.sleep(work.client.pause and BETWEEN)


def unfinished(work: Work) -> list[int]:
    pairs, losses = work.ledger.pairs(), work.ledger.losses()
    if not pairs or not (last := work.source.get(max(pairs, key=pairs.__getitem__))):
        return []
    return [i for i, m in work.source.items() if m and i in pairs and "split" in losses.get(i, {})
            and (i == last.id or last.grouped_id and m.grouped_id == last.grouped_id)]  # fmt: skip


async def finish(work: Work) -> None:
    for i in unfinished(work):
        pieces = await parts(work, instead.shown(work.source[i], work.ledger.losses()[i], work.link))
        await add_parts(work, {i: pieces[1:]})


async def climb(work: Work, unit: Unit) -> dict[int, str]:
    smaller = renewed_once = reread = False
    while True:
        try:
            await send(work, [unit])
            return {}
        except (Unfit, errors.RPCError) as e:
            why = fault(e)
            work.trouble = e
        if why.startswith("FILE_REFERENCE") and unit.resend and not reread:
            reread = True
            for m in unit.messages:
                work.read.pop(m.id, None)
            continue
        if unit.spared:
            unit = await plan(work, unit.messages, work.pairs)
            continue
        if why == "CHAT_FORWARDS_RESTRICTED" and not unit.resend:
            work.guarded = True
        if "TOO_LONG" in why and unit.resend and not smaller:
            smaller, room = True, await work.room()
            work.limits = instead.Room(parts=room.parts, premium=room.premium)
            continue
        ids = [x.id for m in unit.messages for x in match.things([m.media, m.rich_message])]
        if why.startswith("FILE_REFERENCE") and unit.way not in ("forward", "anew") and not renewed_once:
            renewed_once = True
            work.ledger.forget_files(ids)
            continue
        if not (way := await next_way(work, unit.messages, unit.way)):
            break
        unit = await plan(work, unit.messages, work.pairs, way, why)
    if len(unit.messages) == 1:
        return {unit.messages[0].id: why}
    refused = {}
    for m in unit.messages:
        one = await plan(work, [m], work.pairs)
        one.losses["grouped_id"] = f"Telegram refuses the album as a whole ({why})"
        refused |= await climb(work, one)
    return refused


async def reading(work: Work) -> match.Found:
    ledger, base = work.ledger, work.ledger.chats.begun_after
    pairs, skipped, rest = ledger.pairs(), ledger.left_out(), ledger.rest()
    last = max([base, *pairs.values(), *(c for row in rest.values() for c in row)])
    work.tail = {m.id: m for m in reversed(await work.client.get_messages(work.there, limit=None, min_id=last))
                 if isinstance(m, types.Message) and not (work.posts and lookup.repeated({m.id: m}, work.posts.copy))}  # fmt: skip
    if not work.tail:
        return match.Found()
    never, begun = {*skipped, *work.repeats.values()}, unfinished(work)
    waiting = [i for i, m in sorted(work.source.items()) if isinstance(m, types.Message) and (i in begun or i not in pairs)
               and i not in never and not getattr(m.media, "ttl_seconds", None)]  # fmt: skip
    posts = [p for p in await looks(work, waiting) if p.id not in pairs or p.part > len(rest.get(p.id, []))]
    return match.align(posts, list(work.tail.values()), work.link, recorded=bool(pairs or ledger.sent()))


async def recall(work: Work) -> None:
    found, ledger = await reading(work), work.ledger
    pairs, losses, rows = ledger.pairs(), ledger.losses(), {i: [m.id for m in row] for i, row in found.pairs.items()}
    begun = {i: ([pairs[i], *rows.pop(i)], losses[i] | ({"guess": GUESS} if i in found.guessed else {}))
             for i in rows.keys() & pairs.keys()}  # fmt: skip
    ledger.learn(begun | await taken(work, rows, found.guessed, known=pairs | work.twins), found.lost)
    work.unsure = found.unsure


async def taken(
    work: Work, found: dict[int, list[int]], guessed: Set[int] = frozenset(), *, known: dict[int, int] | None = None
) -> dict[int, tuple]:
    pairs = (work.pairs if known is None else known) | {i: first for i, [first, *_] in found.items()}
    rows = {}
    for album in units([work.source[i] for i in sorted(found)]):
        unit = await plan(work, album, pairs)
        if len({work.tail[found[m.id][0]].grouped_id or m.id for m in album}) > 1:
            unit.losses["grouped_id"] = APART
        for m in album:
            place, *rest = found[m.id]
            losses = remembered(work, m, work.tail[place], bool(rest), dict(unit.losses), pairs)
            if m.id in guessed:
                losses = {k: v for k, v in losses.items() if k != "file"} | {"guess": GUESS}
            rows[m.id] = found[m.id], losses
    return rows


async def looks(work: Work, ids: list[int]) -> list[match.Post]:
    both = [(work.raw[i], work.source[i]) if work.source[i] is not work.raw[i] else (work.raw[i],) for i in ids]
    usual = instead.Room()
    room = await work.room() if any(len(m.message or "") > usual.caption for row in both for m in row) else usual
    return match.posts(both, work.ledger.files(), work.ledger.sent(), room.text, room.caption)


def remembered(work: Work, message, there, cut: bool, losses: dict[str, str], pairs: dict[int, int]) -> dict[str, str]:
    if instead.told_of(there.message, work.link):
        losses["words"] = f"{instead.kind(message)} told in words: {EARLIER}"
        if not there.media:
            losses["picture"] = EARLIER
    elif cut or (len(there.message) > 500 and message.message.startswith(there.message) and there.message != message.message.strip()):
        losses["split"] = SPLIT

    def differ(lost: dict) -> set[str]:
        return set(proof.differences(instead.shown(message, lost, work.link), there, pairs, Counter()))

    fields = differ(losses)
    for change in ("preview", "live", "ticks", "voters", "emoji", "sticker") if "words" not in losses else ():
        try:
            less = differ(losses | {change: EARLIER})
        except AttributeError:
            continue
        if less < fields:
            losses[change], fields = EARLIER, less
    if "live" in losses:
        losses["media"] = EARLIER
    for name in fields & {"reply_to", "fwd_from", "from_id", "post_author", "reply_markup", "via_bot_id"}:
        losses.setdefault(name, EARLIER)
    new, held = work.ledger.files(), [x.id for x in match.things(there.media)]
    was = [x.id for x in match.things(message.media)]
    if "words" not in losses and held not in (was, [new.get(i, i) for i in was]):
        losses["file"] = "uploaded anew by an earlier run; bytes not compared"
    return losses


async def opened(client, ledger: Ledger, posts: Posts | None = None, raw: dict | None = None) -> Work:
    here, there, _ = ledger.chats
    allowed = getattr(client, "quota", None) or Quota()
    whole = [await client.get_entity(types.PeerChannel(c)) for c in (here, there)]
    if whole[1].username or whole[1].usernames:
        raise Stop("the copy must be private")
    raw = raw or await lookup.every_id(client, here, at_least=ledger.newest)
    work = Work(client, ledger, *(utils.get_input_peer(c) for c in whole), source=raw, raw=raw, posts=posts, quota=allowed,
                voices=bool(posts or whole[0].megagroup), guarded=bool(whole[0].noforwards))  # fmt: skip
    if work.voices:
        copy = await lookup.every_id(client, there)
        if posts:
            posts.speaks = await speaks(client, work.there, posts.copy)
            work.repeats = lookup.repeated(raw, posts.source)
            work.twins = mirrored(work.repeats, copy, posts)
        work.source = signed(raw, posts.source if posts else here, copy, ledger.pairs(), silent=not (posts and posts.speaks))
    return work


async def recognised(client, source: int, copy: int, posts: Posts | None = None) -> bool:
    with contextlib.closing(Ledger(":memory:")) as ledger:
        ledger.begin(source, copy, 0)
        work = await opened(client, ledger, posts)
        found = await reading(work)
    known = bool(posts) or found.alike >= FEWEST and found.placed >= 0
    return known and found.alike * 2 >= len(work.tail)


async def spared(work: Work, unit: Unit) -> Unit | None:
    """The same post sent anew, when nobody could tell it from the forward."""
    if unit.resend or any(m.rich_message or m.media and not isinstance(m.media, CAPTIONED)
                          or any(isinstance(e, types.MessageEntityMentionName) for e in m.entities or [])
                          for m in unit.messages):  # fmt: skip
        return None
    if not await possible(work, unit.messages, "anew"):
        return None
    anew = await plan(work, unit.messages, work.pairs, "anew")
    if anew.losses != unit.losses or any([len(await parts(work, m)) > 1 for m in unit.messages]):
        return None
    anew.spared = True
    return anew


async def run(client, ledger: Ledger, limit: int | None = None, posts: Posts | None = None):
    work, before = await opened(client, ledger, posts), ledger.pairs()
    await copy_new(work, limit)
    await pin(client, ledger, work.source, work.there)
    read = await both(client, ledger, ledger.chats, work.raw if ledger.pairs() == before else None)
    report = await prove(client, ledger, posts, read)
    rest = ledger.rest()
    places = {i: [place, *rest.get(i, [])] for i, place in ledger.pairs().items()}
    if touched := await amend(work, report):
        read = await both(client, ledger, ledger.chats, *read, touched, [c for i in touched for c in places[i]])
        report = await prove(client, ledger, posts, read)
    return report


async def both(client, ledger: Ledger, chats, source: dict | None = None, copy: dict | None = None,
               changed=(), places=()) -> tuple[dict, dict]:  # fmt: skip
    """The source and the copy, whole. Of what was read a moment ago only what has changed since is asked for again."""
    here, there, _ = chats
    if source is None:
        source = await lookup.every_id(client, here, at_least=ledger.newest)
    if copy is None:
        return source, await lookup.every_id(client, there, at_least=max(ledger.pairs().values(), default=0))
    return await lookup.renewed(client, here, source, changed), await lookup.renewed(client, there, copy, places)


async def catch_up(client, ledger: Ledger) -> bool:
    """Copies what was posted just now and reads only the newest page for it. Checks nothing: a whole run does that.
    False: this page does not tell enough, a whole run is needed. Posts are copied in order, so all before the last is done."""
    here, pairs = types.PeerChannel(ledger.chats.source), ledger.pairs()
    if not pairs or (await client.get_entity(here)).megagroup:
        return False
    page = await client.get_messages(await client.get_input_entity(here), limit=BATCH)
    if not page or len(page) == BATCH and page[-1].id > max(pairs):
        return False
    await copy_new(await opened(client, ledger, raw={m.id: m for m in reversed(page)}))
    return True


def fresh(work: Work) -> list:
    """What is not copied yet, in order; what can never be copied is noted as left out."""
    ledger, posts, source, found = work.ledger, work.posts, work.source, []
    edge = posts.edge(work.repeats) if posts else float("inf")
    for i in sorted(set(source) - set(ledger.pairs()) - set(ledger.left_out())):
        if i >= edge:
            break
        if isinstance(source[i], types.MessageService):
            ledger.leave_out(i, f"service: {type(source[i].action).__name__}")
        elif i in work.repeats.values():
            continue  # Telegram itself puts the post there
        elif source[i] and getattr(source[i].media, "ttl_seconds", None):
            ledger.leave_out(i, f"post {i}: its author made it to disappear")
        elif source[i]:
            found.append(source[i])
    return found


async def copy_new(work: Work, limit: int | None = None) -> None:
    client, ledger, source = work.client, work.ledger, work.source
    await recall(work)
    await finish(work)
    waiting = units(fresh(work), frozenset(source[i].grouped_id for i in ledger.pairs() if source.get(i)))[:limit]
    alone, refused = 0, []
    while waiting:
        unit, room = await plan(work, waiting.pop(0), work.pairs), work.quota
        ahead = {"forward": sum(len(u) for u in waiting if u[0].fwd_from and not u[0].reply_to),
                 "send": sum(len(u) for u in waiting if u[0].reply_to)}  # fmt: skip
        many = len(unit.messages)
        if room.choose(many, ahead) == "send" and (anew := await spared(work, unit)):
            unit = anew
        batch = [unit]
        most = min(BATCH, max(many, room.left("forward") - ahead["forward"]))
        while waiting and not batch[0].resend and not alone:
            size = sum(len(u.messages) for u in batch) + len(waiting[0])
            after = await plan(work, waiting[0], work.pairs | {m.id: 0 for u in batch for m in u.messages})
            if size > most or after.manner != batch[0].manner:
                break
            batch.append(after)
            waiting.pop(0)
        bad = {}
        try:
            if len(batch) == 1:
                bad = await climb(work, batch[0])
            else:
                await send(work, batch)
        except Full:
            waiting[:0] = [u.messages for u in batch]
            continue
        except errors.RPCError as e:
            if len(batch) == 1:
                raise
            fault(e)
            waiting[:0], alone = [u.messages for u in batch], len(batch)
            continue
        alone = max(0, alone - 1)
        if bad:
            refused.append(bad)
            if len(refused) > MOST_REFUSED_IN_A_ROW:
                assert work.trouble
                raise work.trouble
        else:
            leave_out(ledger, refused)
        await asyncio.sleep(client.pause and BETWEEN)
    leave_out(ledger, refused)


def leave_out(ledger: Ledger, refused: list[dict[int, str]]) -> None:
    for i, why in ((i, why) for row in refused for i, why in row.items()):
        ledger.leave_out(i, f"post {i}: Telegram refuses it ({why})")
    refused.clear()


def mirrored(repeats: dict[int, int], copy: dict, posts: Posts) -> dict[int, int]:
    there = lookup.repeated(copy, posts.copy)
    twins = {i: there.get(posts.pairs.get(post, 0)) for post, i in repeats.items()}
    return {i: twin for i, twin in twins.items() if twin}


async def amend(work: Work, report: proof.Report) -> set[int]:
    client, ledger, done = work.client, work.ledger, set()
    pairs, rest, losses, new = ledger.pairs(), ledger.rest(), ledger.losses(), ledger.files()
    ours = {i for i in pairs if work.source.get(i) and "guess" not in losses.get(i, {})}
    stale = ours & ({i for i, names in report.different.items() if EDITABLE & set(names)} | report.rehash)
    for i, names in report.different.items():
        if i in ours and "pinned" in names and not work.source[i].pinned:
            await client(functions.messages.UpdatePinnedMessageRequest(
                work.there, pairs[i], unpin=True))  # fmt: skip
            done.add(i)
    for i in sorted(stale):
        lost, media = losses.get(i, {}), None
        m = instead.shown(work.source[i], lost, work.link)
        try:
            if i in report.rehash or "media" in report.different.get(i, ()):
                carried = work.guards(m) or any(x.id in new for x in match.things(m.media))
                [m], _ = await ready(work, [work.source[i]], lost, carried)
                media = again(m)
                m.message, m.entities = (whole := instead.shown(work.source[i], lost, work.link)).message, whole.entities
            pieces = await parts(work, m) if "split" in lost else [(m.message, m.entities)]
            if spare := rest.get(i, [])[max(0, len(pieces) - 1) :]:
                await client(functions.channels.DeleteMessagesRequest(work.there, spare))
                ledger.drop_rest(spare)
                done.add(i)
            for n, (place, (text, marks)) in enumerate(zip([pairs[i], *rest.get(i, [])], pieces, strict=False)):
                await rewrite(work, place, text, marks, media if not n else None, m if not n else None)
            for x in match.things(m.media) if media else ():
                ledger.file_stands(x.id, pairs[i])
            done.add(i)
        except (TypeError, Unfit, errors.BadRequestError, errors.ForbiddenError):
            continue
        await asyncio.sleep(client.pause and PAUSE)
    return done


async def rewrite(work: Work, place: int, text: str, marks, media, first) -> None:
    try:
        await work.client(functions.messages.EditMessageRequest(
            work.there, place, message=text, entities=await written(work.client, marks), media=media,
            invert_media=first and first.invert_media,
            no_webpage=not (first and isinstance(first.media, types.MessageMediaWebPage)),
        ))  # fmt: skip
    except errors.MessageNotModifiedError:
        if first is None or media:
            return
        raise


async def pin(client, ledger: Ledger, source: dict, copy) -> None:
    losses = ledger.losses()
    wanted = [d for s, d in sorted(ledger.pairs().items()) if source[s] and source[s].pinned and "guess" not in losses.get(s, {})]
    for first in range(0, len(wanted), 100):
        ids = wanted[first : first + 100]
        for m in await client.get_messages(copy, ids=ids):
            if m and not m.pinned:
                await client(functions.messages.UpdatePinnedMessageRequest(copy, m.id, silent=True))
                await asyncio.sleep(client.pause and PAUSE)


async def prove(client, ledger: Ledger, posts: Posts | None = None, read: tuple[dict, dict] | None = None) -> proof.Report:
    here, there, base = chats = ledger.chats
    pairs, skipped, rest = ledger.pairs(), ledger.left_out(), ledger.rest()
    raw, copy = read or await both(client, ledger, chats)
    source, copy = raw, dict(copy)
    known = ledger.losses()
    for i, old in ledger.marks().items():
        if i not in known or not source.get(i):
            continue
        if mark(source[i]) != old and mark(source[i], renditions=True) != old:
            known[i] = {k: v for k, v in known[i].items() if k not in EDITABLE | {"file"}}
    helpers, twins, repeats = set(range(base + 1)) | {c for row in rest.values() for c in row}, {}, {}
    voices = bool(posts) or await group_chat(client, here)
    if voices:
        source = signed(source, posts.source if posts else here, copy, pairs)
        for i in pairs:
            if hasattr(source.get(i), "named") and copy.get(pairs[i]):
                copy[pairs[i]] = unlinked(copy[pairs[i]], source[i].entities[0].length)
    if posts:
        repeats = lookup.repeated(source, posts.source)
        twins = mirrored(repeats, copy, posts)
        helpers |= set(lookup.repeated(copy, posts.copy).values())
        edge = posts.edge(repeats)
        skipped |= {i: "a post without comments in the copy" if post in posts.pairs or post in posts.passed else DELETED
                    for post, i in repeats.items() if i not in twins and i < edge}  # fmt: skip
    waiting = [i for i, m in source.items()
               if m and i not in pairs and i not in skipped and i not in twins]  # fmt: skip
    top = max([min(waiting, default=max(source, default=0) + 1) - 1, *pairs])
    work = Work(client, ledger, None, None, source=dict(source), raw=raw, posts=posts, voices=voices)
    claimed = helpers | set(pairs.values()) | set(twins.values())
    notes = await own_notes(work, [m for d, m in copy.items() if isinstance(m, types.Message) and d not in claimed])
    if source is raw:
        source = dict(raw)
    files = ledger.files()
    link = None
    for i, place in pairs.items():
        if source.get(i) and copy.get(place):
            link = link or work.link
            more = [copy[c] for c in rest.get(i, []) if copy.get(c)]
            source[i], copy[place] = level(source[i], copy[place], more, known.get(i, {}), files, link)
    report = proof.audit(source, copy, pairs, top=top, reasons=skipped, mirrored=twins, notes=notes,
                         helpers=frozenset(helpers), allowed=known)  # fmt: skip
    for i in pairs:
        if changed := {k: v for k, v in known.get(i, {}).items() if k in (*instead.CHANGED, "twice", "guess")}:
            report.explained[i] = report.explained.get(i, {}) | changed
    report.waiting = len(waiting)
    return report


async def own_notes(work: Work, spare: list) -> frozenset[int]:
    if not spare:
        return frozenset()
    every = {way for post in await looks(work, [i for i, m in work.raw.items() if isinstance(m, types.Message)])
             for way in post.looks}  # fmt: skip
    return frozenset(m.id for m in spare if match.known(m, every, work.link) is None)


def level(message, there, more: list, lost: dict[str, str], files: dict[int, int], link: str) -> tuple:
    message = instead.shown(message, lost, link)
    if "words" in lost:
        message, there, *more = (copying.copy(m) for m in (message, there, *more))
        for m in (message, there, *more):
            m.entities = [e for e in m.entities or [] if not isinstance(e, instead.AUTOMATIC)] or None
    if more:
        pieces, there = [there, *more], copying.copy(there)
        if instead.whole(message, pieces):
            there.message, there.entities = message.message, message.entities
        else:
            there.message = [m.message for m in pieces]
    held = {x.id for x in match.things([there.media, there.rich_message])}
    new = {x.id: files[x.id] for x in match.things([message.media, message.rich_message]) if files.get(x.id) in held}
    return (recast(message, new), recast(there, {})) if new or "file" in lost else (message, there)


def recast(message, new: dict[int, int]):
    message, files = copying.copy(message), {}
    for x in match.things([message.media, message.rich_message]):
        files[x.id] = x = copying.copy(x)
        x.id = new.get(x.id, x.id)
        if isinstance(x, types.Photo):
            size = match.measure(x)
            sizes: list[types.TypePhotoSize] = [types.PhotoSize("", size[0], size[1], 0)] if size else []
            x.sizes, x.has_stickers = sizes, None
        else:
            x.attributes = [a for a in x.attributes if not isinstance(a, types.DocumentAttributeHasStickers)]
    message.media, message.rich_message = carry.swapped(message.media, files), carry.swapped(message.rich_message, files)
    if isinstance(message.media, types.MessageMediaDocument):
        message.media.alt_documents = None
    return message


async def group(client, channel: int) -> int | None:
    peer = await client.get_input_entity(types.PeerChannel(channel))
    full = await client(functions.channels.GetFullChannelRequest(peer))
    return full.full_chat.linked_chat_id
