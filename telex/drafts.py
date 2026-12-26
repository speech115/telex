"""Words laid into the input field of a chat, for the owner to read, change and send himself.

Telegram keeps one draft for a chat, or for a topic of a forum, shows it on every device and has no way to
say "only if nothing has changed" (https://core.telegram.org/api/drafts). So what lies there is looked at
right before, and again after; what the owner typed in between is heard from Telegram's own news."""

import asyncio
import contextlib
import hashlib

from telethon import errors, events, utils
from telethon.extensions import markdown
from telethon.tl import functions as f
from telethon.tl import types as t

from . import api, tg
from .view import brief, essence

PATIENCE = 15
A_STORY = -1


class Kept(Exception):
    def __init__(self, text: str, there: dict):
        super().__init__(text)
        self.there = there


def mark(draft) -> str:
    return hashlib.sha256(bytes(draft)).hexdigest()[:8]


def answers(draft, topic: int = 0) -> int:
    """The message it answers. In a forum the topic itself is named there too, and is no answer."""
    found = getattr(draft.reply_to, "reply_to_msg_id", A_STORY if draft.reply_to else 0)
    return 0 if found == topic else found


def real(draft, topic: int = 0):
    if not isinstance(draft, t.DraftMessage):
        return None
    return draft if draft.message or answers(draft, topic) or draft.media or draft.rich_message else None


def styles(entities) -> list:
    return sorted((type(e).__name__, e.offset, e.length) for e in entities or ())


def links(entities) -> list:
    return sorted((e.offset, e.length, e.url) for e in entities or () if isinstance(e, t.MessageEntityTextUrl))


def shown(draft, topic: int = 0) -> dict | None:
    if not draft:
        return None
    row = {"text": markdown.unparse(draft.message, draft.entities or []), "date": draft.date.isoformat(timespec="seconds"),
           "reply_to": answers(draft, topic), "topic": topic, "media": essence(draft.media or draft.rich_message),
           "mark": mark(draft)}  # fmt: skip
    return {k: v for k, v in row.items() if v}


async def look(a, peer, topic: int = 0):
    if topic:
        r = await a(f.messages.GetForumTopicsByIDRequest(peer, [topic]))
        return real(getattr(r.topics[0], "draft", None), topic) if r.topics else None, True
    r = await a(f.messages.GetPeerDialogsRequest([t.InputDialogPeer(peer)]))
    here = await a.marked(peer)
    forum = any(getattr(c, "forum", False) for c in r.chats if utils.get_peer_id(c) == here)
    return real(r.dialogs[0].draft) if r.dialogs else None, forum


async def topic_of(a, peer, message_id: int | None) -> int:
    m = message_id and await a.get_messages(peer, ids=message_id)
    if not m:
        raise api.Refused("this group has topics, each with a field of its own: say in `reply_to` which one, by its id")
    return m.id if isinstance(m.action, t.MessageActionTopicCreate) else brief(m).get("topic") or 1


async def every(a) -> list[dict]:
    r = await a(f.messages.GetAllDraftsRequest())
    for who in (*r.users, *r.chats):
        a._learn(who)
    rows = []
    for u in (u for u in r.updates if isinstance(u, t.UpdateDraftMessage)):
        chat, topic = utils.get_peer_id(u.peer), u.top_msg_id or 0
        if chat != api.SERVICE_PEER and (draft := real(u.draft, topic)):
            rows.append({"chat": chat, "name": a.place(chat).get("name")} | shown(draft, topic))
    return sorted(rows, key=lambda r: r["date"], reverse=True)


@contextlib.contextmanager
def heard(a, chat: int, topic: int):
    said = []

    async def note(u):
        if utils.get_peer_id(u.peer) == chat and (u.top_msg_id or 0) == topic:
            said.append(real(u.draft, topic))

    a.add_event_handler(note, events.Raw(t.UpdateDraftMessage))
    try:
        yield said
    finally:
        a.remove_event_handler(note)


@contextlib.contextmanager
def reading():
    errand = tg.ERRAND.set(tg.Errand.READ)
    try:
        yield
    finally:
        tg.ERRAND.reset(errand)


class Drafts:
    def __init__(self):
        self.own: dict[tuple, t.DraftMessage] = {}

    async def save(self, a, peer, text: str, reply_to: int | None = None, format: str = "", replace: str = "", topic: int = 0) -> dict:
        words, entities = await a._parse_message_text(text, format or None)
        words, chat = words.strip() and words, await a.marked(peer)

        def alike(draft) -> bool:
            if not (words and draft):
                return not (words or draft)
            wanted = 0 if reply_to == topic else reply_to or 0
            return (draft.message.strip() == words.strip() and answers(draft, topic) == wanted
                    and links(draft.entities) == links(entities))

        with reading():
            old, forum = await look(a, peer)
            if forum:
                topic = topic or await topic_of(a, peer, reply_to)
        place = a.alias, chat, topic
        with heard(a, chat, topic) as said:
            if forum:
                with reading():
                    old, _ = await look(a, peer, topic)
            if alike(old) and (not old or styles(old.entities) == styles(entities)):
                return {"draft": shown(old, topic), "note": "it was there already" if old else "the field was empty already"}
            if old and mark(old) != replace and not (place in self.own and mark(old) == mark(self.own[place])):
                raise Kept("nothing was saved: this lies in the field already, and you did not put it there. Tell the owner; "
                           "only if he wants it gone, repeat with its `mark` in `replace`", shown(old, topic))  # fmt: skip
            under = words and reply_to or topic
            back = t.InputReplyToMessage(under, top_msg_id=topic or None) if under else None
            lost = None
            try:
                async with asyncio.timeout(PATIENCE):
                    await a(f.messages.SaveDraftRequest(peer, words, reply_to=back, entities=entities or None))
            except (TimeoutError, ConnectionError, errors.RPCError) as e:
                if isinstance(e, errors.RPCError) and abs(e.code or 0) < 500:
                    raise
                lost = e
            try:
                with reading():
                    now, _ = await look(a, peer, topic)
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(2):
                            await a.caught_up()
            except (TimeoutError, ConnectionError, errors.RPCError):
                raise api.Refused(f"{'it is not known whether the draft was saved' if lost else 'Telegram took the draft, but it could not be looked at'}"
                                  ": the line broke. Look with `read_draft`") from None  # fmt: skip
        if not alike(now):
            if lost:
                raise api.Refused("Telegram did not answer, and the draft is not in the field; it may still get there. "
                                  "Look with `read_draft` before you repeat it")  # fmt: skip
            raise Kept("not saved: something else is in the field now. The owner may be typing there", shown(now, topic) or {})
        self.own.pop(place, None)
        if now:
            self.own[place] = now
        typed = [x for x in said if x and not alike(x) and (not old or mark(x) != mark(old))]
        row = {"draft": shown(now, topic), "note": "it lies in the field of the chat; nothing was sent" if now else "the field is empty now"}
        if typed:
            row["overwritten"] = shown(typed[-1], topic)
            row["note"] = "the owner typed the words under `overwritten` at that very moment, and they are gone from the field: tell him"
        return row | ({"replaced": shown(old, topic)} if old else {})

    async def sent(self, a, peer, text: str, topic: int) -> dict | str:
        chat = await a.marked(peer)
        for field in (0, topic or 1):
            if (mine := self.own.get((a.alias, chat, field))) and mine.message.strip() == text.strip():
                try:
                    async with asyncio.timeout(5):
                        done = await self.save(a, peer, "", topic=field)
                    return {k: done[k] for k in ("note", "overwritten")} if "overwritten" in done else ""
                except Kept:
                    return ""
                except Exception:  # noqa: BLE001
                    return "sent, but the same words may still lie in the field of the chat: look with `read_draft`"
        return ""
