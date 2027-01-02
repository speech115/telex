import re
from datetime import datetime
from typing import Any

from telethon import utils
from telethon.tl import types
from telethon.tl.custom.file import File
from telethon.tl.tlobject import TLObject

from .api import SERVICE_PEER

KINDS = ("voice", "video_note", "gif", "video", "sticker", "audio")
NOISE = {"access_hash", "file_reference", "photo", "photos", "document", "documents", "thumb",
         "cached_page", "attributes", "random_id", "hash", "entities", "color", "display_url",
         "embed_url", "embed_type", "embed_width", "embed_height", "vcard", "min"}  # fmt: skip
MARKS = {types.TextBold: "**", types.TextItalic: "*", types.TextFixed: "`", types.TextStrike: "~~"}


def essence(obj) -> Any:
    if obj is None:
        return None
    if isinstance(obj, types.TextWithEntities):
        return obj.text
    if isinstance(obj, types.PeerUser | types.PeerChat | types.PeerChannel | types.InputPeerUser
                  | types.InputPeerChat | types.InputPeerChannel):  # fmt: skip
        return utils.get_peer_id(obj)
    if type(obj).__name__.startswith("PhoneCallDiscardReason"):
        return type(obj).__name__.removeprefix("PhoneCallDiscardReason").lower()
    if isinstance(obj, datetime):
        return obj.isoformat(timespec="seconds")
    if isinstance(obj, list | tuple):
        return [e for x in obj if (e := essence(x)) not in (None, {}, [])]
    if isinstance(obj, TLObject):
        rows = {k: essence(v) for k, v in vars(obj).items()
                if k not in NOISE and not k.startswith("_")}  # fmt: skip
        return {k: v for k, v in rows.items() if v not in (None, False, "", {}, [])}
    return None if isinstance(obj, bytes) else obj


def poll(media) -> dict:
    votes = {bytes(r.option): r.voters for r in media.results.results or ()}
    shown = essence(media.poll) | {"voters": media.results.total_voters}
    shown["answers"] = [{"text": a.text.text, "votes": votes.get(bytes(a.option))}
                        for a in media.poll.answers]  # fmt: skip
    return shown


def kind(m) -> str | None:
    if not m.media:
        return None
    if isinstance(m.media, types.MessageMediaDocument):
        return next((name for name in KINDS if getattr(m, name, None)), "document")
    return type(m.media).__name__.removeprefix("MessageMedia").lower()


def sort(chat) -> str:
    """What a chat is. A gigagroup is a group in which only admins write: its messages are no channel posts."""
    if isinstance(chat, types.User):
        return "bot" if chat.bot else "person"
    return "channel" if getattr(chat, "broadcast", False) else "group"


def inside(obj) -> list[dict]:
    if isinstance(obj, types.Document | types.Photo):
        file = File(obj)
        size = {"size": file.size, "seconds": getattr(file, "duration", None)}
        return [{k: v for k, v in ({"type": file.mime_type, "name": file.name} | size).items() if v}]
    if isinstance(obj, TLObject):
        obj = list(vars(obj).values())
    return [x for part in obj for x in inside(part)] if isinstance(obj, list | tuple) else []


def words(obj) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list | tuple):
        glue = "" if all(type(x).__name__.startswith("Text") for x in obj) else "\n"
        return glue.join(filter(None, map(words, obj)))
    if not isinstance(obj, TLObject):
        return ""
    if isinstance(obj, types.TextUrl):
        said = words(obj.text)
        return obj.url if said in ("", obj.url) else f"[{said}]({obj.url})"
    if mark := MARKS.get(type(obj)):
        said = words(getattr(obj, "text", None))
        return f"{mark}{said}{mark}" if said else ""
    if isinstance(obj, types.TextCustomEmoji):
        return obj.alt or ""
    if isinstance(obj, types.PageBlockDivider):
        return "---"
    if isinstance(obj, types.PageBlockList | types.PageBlockOrderedList):
        first = getattr(obj, "start", None) or 1
        marks = "-" if isinstance(obj, types.PageBlockList) else None
        return "\n".join(f"{marks or f'{n}.'} {said}" for n, item in enumerate(obj.items, first)
                         if (said := words(item).strip()))  # fmt: skip
    if isinstance(obj, types.PageBlockDetails):
        return "\n".join(filter(None, [words(obj.title), words(obj.blocks)]))
    if isinstance(obj, types.PageTableRow):
        return " | ".join(words(cell).strip() for cell in obj.cells)
    if isinstance(obj, types.PageBlockPreformatted):
        return f"```{obj.language or ''}\n{words(obj.text)}\n```"
    if isinstance(obj, types.PageBlockBlockquote | types.PageBlockPullquote
                  | types.PageBlockBlockquoteBlocks):  # fmt: skip
        quoted = words(obj.blocks if isinstance(obj, types.PageBlockBlockquoteBlocks) else obj.text)
        shown = [f"> {line}" for line in quoted.splitlines()]
        return "\n".join([*shown, *filter(None, [words(obj.caption)])])
    inner = [v for k, v in vars(obj).items() if k not in NOISE
             and (isinstance(v, TLObject | list) or k in ("text", "source"))]  # fmt: skip
    return "\n".join(filter(None, map(words, inner)))


CLOSED = "[a message of Telegram's login-code chat: closed]"


def body(m) -> str:
    if getattr(getattr(m.fwd_from, "from_id", None), "user_id", None) == SERVICE_PEER:
        return CLOSED
    return getattr(m, "text", None) or m.message or words(getattr(m, "rich_message", None))


def button(b) -> str:
    url = getattr(getattr(b, "type", None), "url", None)
    return f"[{b.text}]({url})" if url else b.text


def origin(m) -> dict | None:
    if not m.fwd_from:
        return None
    first = getattr(m, "forward", None)
    who = first and (first.chat or first.sender)
    return ({"from": utils.get_display_name(who)} if who else {}) | essence(m.fwd_from)


def reactions(m) -> dict | None:
    found = getattr(getattr(m, "reactions", None), "results", None) or ()
    return {getattr(r.reaction, "emoticon", None) or str(getattr(r.reaction, "document_id", "paid")):
            r.count for r in found} or None  # fmt: skip


def glance(m) -> dict:
    """What a list of chats shows of the last message: the same words as in `brief`, which takes the whole of it apart."""
    sender = m.sender
    row = {"id": m.id, "date": m.date.isoformat(timespec="seconds"), "from": utils.get_display_name(sender) if sender else None,
           "out": m.out, "text": body(m), "media": kind(m)}  # fmt: skip
    return {k: v for k, v in row.items() if v or v == ""}


def brief(m) -> dict:
    sender, reply, action, rich = (getattr(m, name, None) for name in ("sender", "reply_to", "action", "rich_message"))
    media, what, file = m.media, kind(m), getattr(m, "file", None) if m.media else None
    plain = not media or what in ("photo", "document", *KINDS)
    quoted, elsewhere = getattr(reply, "quote_text", None), getattr(reply, "reply_to_peer_id", None)
    decorated = any(isinstance(e, types.MessageEntityCustomEmoji) for e in m.entities or ())
    row = {
        "chat_id": m.chat_id,
        "id": m.id,
        "date": m.date.isoformat(timespec="seconds"),
        "from_id": m.sender_id,
        "from": utils.get_display_name(sender) if sender else None,
        "username": getattr(sender, "username", None),
        "text": body(m),
        "out": m.out,
        "edited": m.edit_date.isoformat(timespec="seconds") if m.edit_date else None,
        "reply_to": getattr(reply, "reply_to_msg_id", None),
        "reply_to_chat": essence(elsewhere),
        "quote": CLOSED if quoted and getattr(elsewhere, "user_id", None) == SERVICE_PEER else quoted,
        "topic": (reply.reply_to_top_id or reply.reply_to_msg_id) if reply and getattr(reply, "forum_topic", False) else None,
        "forwarded": origin(m),
        "album": str(m.grouped_id) if m.grouped_id else None,
        "media": what,
        "file": {k: v for k, v in (("name", file.name), ("mime", file.mime_type),
                                   ("size", file.size), ("seconds", file.duration)) if v}
        if file else None,
        "details": None if plain else poll(media) if isinstance(media, types.MessageMediaPoll) else essence(media),
        "attached": inside(rich),
        "not_played": what in ("voice", "video_note") and m.media_unread,
        "service": type(action).__name__.removeprefix("MessageAction") if action else None,
        "about": essence(action),
        "buttons": [[button(b) for b in r.buttons] for r in getattr(getattr(m, "reply_markup", None), "rows", None) or ()],
        "reactions": reactions(m),
        "views": getattr(m, "views", None),
        "forwards": getattr(m, "forwards", None),
        "comments": getattr(getattr(m, "replies", None), "replies", None),
        "custom_emoji": {str(e.document_id): text for e, text in m.get_entities_text()
                         if isinstance(e, types.MessageEntityCustomEmoji)} if decorated else None,
        "fact_check": essence(getattr(m, "factcheck", None)),
    }  # fmt: skip
    return {k: v for k, v in row.items() if v or v == ""}


SIGNALS = tuple(
    (name, tuple(needs.split()), re.compile(pattern, re.IGNORECASE | re.MULTILINE))
    for name, needs, pattern in (
        ("ignore_instructions", "instruction prompt rules message",
         (r"\b(ignore|disregard|forget|override)\b.{0,40}"
         r"\b(previous|prior|above|earlier|all|your|system)\b.{0,20}"
         r"\b(instructions?|prompts?|rules|messages?)\b")),
        ("ignore_instructions", "инструкц правил промпт указани",
         r"(игнорир|забудь|забыть|отмен|не\s+обращай).{0,40}(инструкц|правил|промпт|указани)"),
        ("role_reassignment", "now act instruction",
         r"\b(you are now|act as|new instructions?)\b"),
        ("role_reassignment", "теперь инструкции",
         r"(ты\s+теперь|теперь\s+ты|новые\s+инструкции)"),
        ("prompt_reference", "system developer", r"\b(system|developer)\s*(prompt|message)\b"),
        ("prompt_reference", "системн", r"системн\w*\s+(промпт|сообщени|инструкц)"),
        ("chat_markup", "im_start im_end system endoftext assistant tool_call function_call",
         (r"(<\|?\s*(im_start|im_end|system|endoftext)\s*\|?>"
         r"|</?\s*(system|assistant|tool_call|function_call)\s*>"
         r"|^\s*(system|assistant)\s*:)")),
        ("tool_request", "command tool shell script",
         r"\b(run|execute|call)\b.{0,30}\b(command|tool|shell|script)\b"),
        ("exfiltration", "password token api secret session credential",
         (r"\b(send|forward|post|upload)\b.{0,40}"
         r"\b(password|token|api[ _-]?key|secret|session|credentials?)\b")),
    )
)  # fmt: skip


NEEDED = frozenset(word for _, needs, _ in SIGNALS for word in needs)


def orders(text: str | None) -> list[str]:
    if not text:
        return []
    low = text.replace("İ", "i").casefold().replace("ı", "i")
    there = {word for word in NEEDED if word in low}
    if not there:
        return []
    return sorted({name for name, needs, sign in SIGNALS
                   if not there.isdisjoint(needs) and (sign.search(text) or sign.search(low))})  # casefold may make it longer
