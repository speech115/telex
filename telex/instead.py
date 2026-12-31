import copy as copying
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import accumulate

from telethon.tl import functions, types

SIGN = "[Telex]"
ASSUMED_MOST_MARKS = 100
KINDS = {
    "Photo": "фото", "Document": "файл", "WebPage": "ссылка", "Geo": "место на карте",
    "GeoLive": "место на карте", "Venue": "место", "Contact": "контакт", "Poll": "опрос", "Dice": "бросок",
    "Game": "игра", "Invoice": "счёт на оплату", "Giveaway": "розыгрыш", "GiveawayResults": "итоги розыгрыша",
    "Story": "история", "PaidMedia": "платный пост", "ToDo": "список дел", "Widget": "виджет",
    "VideoStream": "трансляция",
}  # fmt: skip
CHANGED = ("words", "picture", "split", "preview", "voters", "live", "ticks", "emoji", "sticker")
# Telegram makes these by itself: https://core.telegram.org/api/entities
AUTOMATIC = (types.MessageEntityUrl, types.MessageEntityMention, types.MessageEntityHashtag, types.MessageEntityCashtag,
             types.MessageEntityPhone, types.MessageEntityEmail, types.MessageEntityBotCommand,
             types.MessageEntityBankCard)  # fmt: skip


@dataclass
class Room:
    text: int = 4096
    caption: int = 1024
    parts: int = 4000
    premium: bool = False


async def room(client) -> Room:
    """https://core.telegram.org/api/config#client-configuration"""
    premium, usual = bool(getattr(await client.get_me(), "premium", False)), Room()
    found = await client(functions.help.GetAppConfigRequest(0))
    told = {x.key: getattr(x.value, "value", None) for x in getattr(found.config, "value", None) or []}

    def most(name: str, otherwise: int) -> int:
        return int(told.get(f"{name}_{'premium' if premium else 'default'}") or otherwise)

    return Room(most("message_length_limit", usual.text), most("caption_length_limit", usual.caption),
                most("upload_max_fileparts", usual.parts), premium)  # fmt: skip


def kind(message) -> str:
    if message.rich_message:
        return "article"
    return type(message.media).__name__.removeprefix("MessageMedia").lower() if message.media else "text"


def shown(message, lost: dict, link: str):
    if not message or not lost.keys() & set(CHANGED):
        return message
    if "words" in lost:
        return told(message, link, "picture" not in lost)
    message = copying.copy(message)
    if "preview" in lost and isinstance(message.media, types.MessageMediaWebPage):
        message.media = None
    elif "live" in lost:
        message.media = types.MessageMediaGeo(message.media.geo)
    elif "ticks" in lost:
        message.media = types.MessageMediaToDo(message.media.todo)
    elif "voters" in lost:
        message.media, message.media.poll = copying.copy(message.media), copying.copy(message.media.poll)
        message.media.poll.public_voters = None
    elif "sticker" in lost:
        message.media, document = copying.copy(message.media), copying.copy(message.media.document)
        document.attributes = [loose(a) for a in document.attributes]
        message.media.document = document
    if "emoji" in lost:
        message.entities = [e for e in message.entities or [] if not isinstance(e, types.MessageEntityCustomEmoji)] or None
    return message


def loose(attribute):
    if isinstance(attribute, types.DocumentAttributeSticker):
        attribute = copying.copy(attribute)
        attribute.stickerset = types.InputStickerSetEmpty()
    return attribute


def picture(media):
    if isinstance(media, types.MessageMediaStory):
        found = getattr(media.story, "media", None)
        return found if isinstance(found, types.MessageMediaPhoto | types.MessageMediaDocument) else None
    if isinstance(media, types.MessageMediaGame) and isinstance(media.game.photo, types.Photo):
        return types.MessageMediaPhoto(photo=media.game.photo)


def told(message, link: str, pictured: bool = True):
    media, name = message.media, type(message.media).__name__.removeprefix("MessageMedia")
    what = "статья" if message.rich_message else KINDS.get(name, "сообщение неизвестного вида") if media else "текст"
    who = getattr(message, "sender", None) if isinstance(message.from_id, types.PeerUser) else None
    who = " ".join(x for x in (getattr(who, "first_name", ""), getattr(who, "last_name", "")) if x)
    head = f"{SIGN} {who + ': ' if who and not hasattr(message, 'named') else ''}{what}, оригинал: {link}/{message.id}"
    body = "\n".join(x for x in facts(message.rich_message or media) if x).strip()
    new, text = copying.copy(message), head
    marks: list[types.TypeMessageEntity] = [types.MessageEntityItalic(0, wide(head))]
    if body:
        marks.append(types.MessageEntityBlockquote(wide(text) + 1, wide(body)))
        text += f"\n{body}"
    if message.message:
        shift = wide(text) + 1
        text += f"\n{message.message}"
        for e in message.entities or []:
            marks.append(e := copying.copy(e))
            e.offset += shift
    new.message, new.entities, new.media = text, marks, picture(media) if pictured else None
    new.rich_message = new.invert_media = None
    return new


def told_of(text: str, link: str) -> int | None:
    found = re.match(rf"{re.escape(SIGN)} .*{re.escape(link)}/(\d+)$", (text or "").partition("\n")[0])
    return int(found[1]) if found else None


def facts(media) -> list[str]:
    match media:
        case types.MessageMediaDice():
            return [f"{media.emoticon} {media.value}"]
        case types.MessageMediaGame(game=g):
            return [g.title, g.description]
        case types.MessageMediaInvoice():
            return [media.title, media.description, f"{media.total_amount} {media.currency}"]
        case types.MessageMediaGiveaway():
            prize = media.prize_description or (f"{media.stars} ⭐" if media.stars else f"Premium, {media.months} мес." if media.months else "")
            return [f"{media.quantity} × {prize}" if prize else f"победителей: {media.quantity}",
                    f"до {media.until_date:%Y-%m-%d %H:%M} UTC" if media.until_date else ""]  # fmt: skip
        case types.MessageMediaGiveawayResults():
            return [f"победителей: {media.winners_count}", media.prize_description or ""]
        case types.MessageMediaStory():
            return [getattr(media.story, "caption", None) or ""]
        case types.MessageMediaPaidMedia():
            return [f"{len(media.extended_media)} шт., {media.stars_amount} ⭐"]
        case types.MessageMediaPoll(poll=poll, results=results):
            votes = {r.option: r for r in results.results or []} if poll.closed else {}
            rows = [(a.text.text, votes.get(getattr(a, "option", b""))) for a in poll.answers]
            return [poll.question.text, *(
                f"{'✓' if r and r.correct else '•'} {text}{f' — {r.voters}' if r and r.voters else ''}" for text, r in rows)]
        case types.MessageMediaToDo(todo=todo, completions=done):
            ready = {c.id for c in done or []}
            return [todo.title.text, *(f"{'☑' if x.id in ready else '☐'} {x.title.text}" for x in todo.list)]
        case types.MessageMediaContact():
            return [f"{media.first_name} {media.last_name}".strip(), media.phone_number]
        case types.MessageMediaVenue():
            return [media.title, media.address, *facts(types.MessageMediaGeo(media.geo))]
        case types.MessageMediaGeo(geo=types.GeoPoint() as at) | types.MessageMediaGeoLive(geo=types.GeoPoint() as at):
            return [f"{at.lat:.6f}, {at.long:.6f}"]
        case types.MessageMediaDocument(document=types.Document() as d):
            names = [getattr(a, "file_name", None) or getattr(a, "title", None) for a in d.attributes]
            return [*(n for n in names if n), f"{d.mime_type}, {d.size} B"]
        case types.RichMessage():
            return [line for block in media.blocks for line in words(block).splitlines()]
        case _:
            return []


def words(node) -> str:
    if isinstance(node, list):
        return "\n".join(filter(None, map(words, node)))
    if isinstance(node, str) or not hasattr(node, "to_dict"):
        return ""
    if isinstance(node, types.TextPlain):
        return node.text
    if isinstance(node, types.TextConcat):
        return "".join(map(words, node.texts))
    parts = [node.source if hasattr(node, "source") else "", getattr(node, "alt", None) or ""]
    parts += [words(getattr(node, k, None)) for k in ("title", "text", "blocks", "items", "rows", "cells", "caption", "credit")]
    return (" | " if isinstance(node, types.PageTableRow) else "\n").join(p for p in parts if p)


def wide(text: str) -> int:
    """UTF-16 units: https://core.telegram.org/api/entities#entity-length"""
    return len(text) if text.isascii() else len(text.encode("utf-16-le", "surrogatepass")) // 2


def piece(text: str, marks, start: int, end: int) -> tuple[str, list]:
    words = text[start:end].strip()
    low = wide(text[:end]) - wide(text[start:end].lstrip())
    high, found = low + wide(words), []
    for e in marks or []:
        a, b = max(e.offset, low), min(e.offset + e.length, high)
        if a < b:
            found.append(e := copying.copy(e))
            e.offset, e.length = a - low, b - a
    return words, found


def cut(text: str, marks, first: int, rest: int) -> list[tuple[str, list]]:
    if len(text) <= first and len(marks or []) <= ASSUMED_MOST_MARKS:
        return [(text, marks)]
    starts = sorted(e.offset for e in marks or [])
    offsets = list(accumulate((wide(c) for c in text), initial=0))
    pieces, at = [], 0
    while text[at:].strip():
        end = at + (rest if pieces else first)  # the limit counts code points: https://core.telegram.org/constructor/config
        crowd = bisect_left(starts, offsets[at]) + ASSUMED_MOST_MARKS
        if crowd < len(starts):
            end = max(at + 1, min(end, bisect_right(offsets, starts[crowd]) - 1))
        if end < len(text):
            window, span = text[at : end + 1], end - at
            stops = (window.rfind(pause) + (pause == ". ") for pause in ("\n\n", "\n", ". ", " "))
            end = at + next((n for n in stops if n > span // 2), span)
        if (found := piece(text, marks, at, end))[0]:
            pieces.append(found)
        at = end
    return pieces


def whole(source, parts: list) -> bool:
    at, text = 0, source.message
    for m in parts:
        start = text.find(m.message, at)
        if start < 0 or text[at:start].strip():
            return False
        end = start + len(m.message)
        if [bytes(e) for e in piece(text, source.entities, start, end)[1]] != [bytes(e) for e in m.entities or []]:
            return False
        at = end
    return not text[at:].strip()
