"""Structured extraction for non-file Telegram media, service actions, and metadata."""

from __future__ import annotations

from typing import Any

from telethon import utils
from telethon.tl import types


def _photo_size_rank(size: object) -> tuple[int, int]:
    """Rank downloadable photo sizes by pixel area first, then byte count."""
    if isinstance(
        size, types.PhotoCachedSize | types.PhotoStrippedSize | types.PhotoPathSize
    ):
        return (-1, -1)
    byte_count = utils._photo_size_byte_count(size) or 0
    if byte_count <= 0:
        return (-1, -1)
    area = int(getattr(size, "w", 0) or 0) * int(getattr(size, "h", 0) or 0)
    return (area, int(byte_count))


def best_photo_size(photo: object) -> Any | None:
    """Return the highest-resolution downloadable size from a ``types.Photo``."""
    best = max(getattr(photo, "sizes", None) or (), key=_photo_size_rank, default=None)
    return best if best is not None and _photo_size_rank(best)[1] > 0 else None


def photo_best_byte_size(photo: object) -> int | None:
    """Byte count of the photo size chosen by ``best_photo_size``."""
    best = best_photo_size(photo)
    return None if best is None else _photo_size_rank(best)[1]


MEDIA_EXTRACTION_POLICY: dict[type, str] = {
    types.MessageMediaPhoto: "file",
    types.MessageMediaDocument: "file",
    types.MessageMediaPoll: "structured",
    types.MessageMediaToDo: "structured",
    types.MessageMediaContact: "structured",
    types.MessageMediaGeo: "structured",
    types.MessageMediaGeoLive: "structured",
    types.MessageMediaVenue: "structured",
    types.MessageMediaStory: "structured",
    types.MessageMediaWebPage: "structured",
    types.MessageMediaInvoice: "structured",
    types.MessageMediaPaidMedia: "structured",
    types.MessageMediaDice: "structured",
    types.MessageMediaGame: "structured",
    types.MessageMediaGiveaway: "structured",
    types.MessageMediaGiveawayResults: "structured",
    types.MessageMediaVideoStream: "structured",
    types.MessageMediaWidget: "structured",
    types.MessageMediaEmpty: "empty",
    types.MessageMediaUnsupported: "empty",
}

MESSAGE_FIELD_DISPOSITION: dict[str, str] = {
    "id": "serialized",
    "date": "serialized",
    "from_id": "serialized",
    "message": "serialized",
    "media": "serialized",
    "edit_date": "serialized",
    "out": "serialized",
    "fwd_from": "serialized",
    "reactions": "serialized",
    "entities": "serialized",
    "reply_to": "serialized",
    "grouped_id": "serialized",
    "media_unread": "serialized",
    "rich_message": "serialized",
    "views": "serialized",
    "forwards": "serialized",
    "reply_markup": "serialized",
    "factcheck": "serialized",
    "action": "serialized",
    "peer_id": "protocol_meta",
    "mentioned": "protocol_meta",
    "silent": "protocol_meta",
    "post": "protocol_meta",
    "from_scheduled": "protocol_meta",
    "legacy": "protocol_meta",
    "edit_hide": "protocol_meta",
    "pinned": "protocol_meta",
    "noforwards": "protocol_meta",
    "invert_media": "protocol_meta",
    "offline": "protocol_meta",
    "video_processing_pending": "protocol_meta",
    "paid_suggested_post_stars": "protocol_meta",
    "paid_suggested_post_ton": "protocol_meta",
    "from_boosts_applied": "protocol_meta",
    "from_rank": "protocol_meta",
    "saved_peer_id": "protocol_meta",
    "via_bot_id": "protocol_meta",
    "via_business_bot_id": "protocol_meta",
    "guestchat_via_from": "protocol_meta",
    "replies": "protocol_meta",
    "post_author": "protocol_meta",
    "restriction_reason": "protocol_meta",
    "ttl_period": "protocol_meta",
    "quick_reply_shortcut_id": "protocol_meta",
    "effect": "protocol_meta",
    "report_delivery_until_date": "protocol_meta",
    "paid_message_stars": "protocol_meta",
    "suggested_post": "protocol_meta",
    "schedule_repeat_period": "protocol_meta",
    "summary_from_language": "protocol_meta",
    "reactions_are_possible": "protocol_meta",
}


def _plain(value: object) -> str | None:
    if isinstance(value, str):
        return value
    inner = getattr(value, "text", None)
    return inner if isinstance(inner, str) else None


def _compact(data: dict[str, object]) -> dict[str, object] | None:
    cleaned = {k: v for k, v in data.items() if v is not None and v != ""}
    return cleaned or None


def _extract_poll(media: types.MessageMediaPoll) -> dict[str, object] | None:
    poll = getattr(media, "poll", None)
    if poll is None:
        return None
    results = getattr(media, "results", None)
    counts = {
        bytes(r.option): r.voters
        for r in (getattr(results, "results", None) or ())
        if getattr(r, "option", None) is not None
    }
    answers = []
    for answer in getattr(poll, "answers", None) or ():
        option = getattr(answer, "option", None)
        row: dict[str, object] = {"text": _plain(getattr(answer, "text", None)) or ""}
        if option is not None and bytes(option) in counts:
            row["voters"] = counts[bytes(option)]
        answers.append(row)
    return {
        "question": _plain(getattr(poll, "question", None)) or "",
        "answers": answers,
        "total_voters": getattr(results, "total_voters", None),
        "closed": bool(getattr(poll, "closed", False)),
        "quiz": bool(getattr(poll, "quiz", False)),
    }


def _extract_todo(media: types.MessageMediaToDo) -> dict[str, object] | None:
    todo = getattr(media, "todo", None)
    if todo is None:
        return None
    done_ids = {
        item.id
        for item in (getattr(media, "completions", None) or ())
        if isinstance(getattr(item, "id", None), int)
    }
    items = [
        {
            "id": item.id,
            "text": _plain(getattr(item, "title", None)) or "",
            "completed": item.id in done_ids,
        }
        for item in (getattr(todo, "list", None) or ())
    ]
    return {
        "title": _plain(getattr(todo, "title", None)) or "",
        "items": items,
    }


def _extract_geo(
    media: types.MessageMediaGeo | types.MessageMediaGeoLive | types.MessageMediaVenue,
) -> dict[str, object] | None:
    geo = getattr(media, "geo", None)
    lat = getattr(geo, "lat", None)
    lon = getattr(geo, "long", None)
    data: dict[str, object] = {"lat": lat, "long": lon}
    if isinstance(media, types.MessageMediaGeoLive):
        data["period"] = getattr(media, "period", None)
    elif isinstance(media, types.MessageMediaVenue):
        data["title"] = getattr(media, "title", None)
        data["address"] = getattr(media, "address", None)
        data["provider"] = getattr(media, "provider", None)
    return _compact(data)


def _extract_webpage(media: types.MessageMediaWebPage) -> dict[str, object] | None:
    page = getattr(media, "webpage", None)
    if not isinstance(page, types.WebPage):
        return None
    return _compact(
        {
            "url": getattr(page, "url", None),
            "site_name": getattr(page, "site_name", None),
            "title": getattr(page, "title", None),
            "description": getattr(page, "description", None),
            "type": getattr(page, "type", None),
        }
    )


def _extract_story(media: types.MessageMediaStory) -> dict[str, object] | None:
    peer = getattr(media, "peer", None)
    peer_id = utils.get_peer_id(peer) if peer is not None else None
    story = getattr(media, "story", None)
    return _compact(
        {
            "peer_id": peer_id,
            "story_id": getattr(media, "id", None),
            "via_mention": bool(getattr(media, "via_mention", False)) or None,
            "caption": getattr(story, "caption", None) if story is not None else None,
        }
    )


def _extract_paid_media(media: types.MessageMediaPaidMedia) -> dict[str, object] | None:
    extended = list(getattr(media, "extended_media", None) or ())
    return _compact(
        {
            "stars_amount": getattr(media, "stars_amount", None),
            "media_count": len(extended),
            "types": [type(item).__name__ for item in extended] or None,
        }
    )


def _extract_giveaway(
    media: types.MessageMediaGiveaway | types.MessageMediaGiveawayResults,
) -> dict[str, object] | None:
    until = getattr(media, "until_date", None)
    data: dict[str, object] = {
        "months": getattr(media, "months", None),
        "stars": getattr(media, "stars", None),
        "prize_description": getattr(media, "prize_description", None),
        "until_date": until.isoformat() if until is not None else None,
    }
    if isinstance(media, types.MessageMediaGiveaway):
        data["quantity"] = getattr(media, "quantity", None)
    else:
        data["winners_count"] = getattr(media, "winners_count", None)
        data["unclaimed_count"] = getattr(media, "unclaimed_count", None)
    return _compact(data)


def _extract_other_media(media: object) -> dict[str, object] | None:
    if isinstance(media, types.MessageMediaContact):
        return _compact(
            {
                "first_name": getattr(media, "first_name", None),
                "last_name": getattr(media, "last_name", None),
                "phone_number": getattr(media, "phone_number", None),
                "user_id": getattr(media, "user_id", None) or None,
            }
        )
    if isinstance(media, types.MessageMediaInvoice):
        return _compact(
            {
                "title": getattr(media, "title", None),
                "description": getattr(media, "description", None),
                "currency": getattr(media, "currency", None),
                "total_amount": getattr(media, "total_amount", None),
                "test": bool(getattr(media, "test", False)) or None,
            }
        )
    if isinstance(media, types.MessageMediaDice):
        return _compact(
            {
                "emoticon": getattr(media, "emoticon", None),
                "value": getattr(media, "value", None),
            }
        )
    if isinstance(media, types.MessageMediaGame):
        game = getattr(media, "game", None)
        if game is None:
            return None
        return _compact(
            {
                "title": getattr(game, "title", None),
                "short_name": getattr(game, "short_name", None),
                "description": getattr(game, "description", None),
            }
        )
    if isinstance(media, types.MessageMediaVideoStream):
        return _compact({"rtmp_stream": bool(getattr(media, "rtmp_stream", False))})
    if isinstance(media, types.MessageMediaWidget):
        return _compact(
            {
                "widget_id": getattr(media, "widget_id", None),
                "width": getattr(media, "width", None),
                "height": getattr(media, "height", None),
            }
        )
    return None


def extract_media_info(media: object) -> dict[str, object] | None:
    """Extract structured metadata for non-file ``types.MessageMedia*`` objects."""
    if media is None or MEDIA_EXTRACTION_POLICY.get(type(media)) != "structured":
        return None
    if isinstance(media, types.MessageMediaPoll):
        return _extract_poll(media)
    if isinstance(media, types.MessageMediaToDo):
        return _extract_todo(media)
    if isinstance(
        media,
        types.MessageMediaGeo | types.MessageMediaGeoLive | types.MessageMediaVenue,
    ):
        return _extract_geo(media)
    if isinstance(media, types.MessageMediaWebPage):
        return _extract_webpage(media)
    if isinstance(media, types.MessageMediaStory):
        return _extract_story(media)
    if isinstance(media, types.MessageMediaPaidMedia):
        return _extract_paid_media(media)
    if isinstance(
        media, types.MessageMediaGiveaway | types.MessageMediaGiveawayResults
    ):
        return _extract_giveaway(media)
    return _extract_other_media(media)


_ACTION_SCALAR_FIELDS = (
    "title",
    "duration",
    "video",
    "user_id",
    "channel_id",
    "chat_id",
    "message_id",
    "emoticon",
    "stars",
    "amount",
    "total_amount",
    "currency",
    "months",
    "period",
)


def extract_service_action(action: object) -> dict[str, object] | None:
    """Summarize a ``MessageService.action`` into a compact JSON dictionary."""
    if action is None or isinstance(action, types.MessageActionEmpty):
        return None
    data: dict[str, object] = {"type": type(action).__name__}
    for field in _ACTION_SCALAR_FIELDS:
        value = getattr(action, field, None)
        if isinstance(value, str | int | bool) and value != "":
            data[field] = value
    users = getattr(action, "users", None)
    if isinstance(users, list) and users:
        data["users"] = [u for u in users if isinstance(u, int)]
    reason = getattr(action, "reason", None)
    if reason is not None:
        data["reason"] = type(reason).__name__
    text = _plain(getattr(action, "message", None)) or _plain(
        getattr(action, "text", None)
    )
    if text:
        data["text"] = text
    return data


def extract_buttons(reply_markup: object) -> list[list[dict[str, str]]] | None:
    """Extract inline or reply keyboard button labels and URLs."""
    rows_raw = getattr(reply_markup, "rows", None)
    if not rows_raw:
        return None
    rows: list[list[dict[str, str]]] = []
    for row in rows_raw:
        buttons = []
        for button in getattr(row, "buttons", None) or ():
            label = getattr(button, "text", None)
            if not isinstance(label, str) or not label:
                continue
            item: dict[str, str] = {"text": label}
            url = getattr(button, "url", None) or getattr(
                getattr(button, "type", None), "url", None
            )
            if isinstance(url, str) and url:
                item["url"] = url
            buttons.append(item)
        if buttons:
            rows.append(buttons)
    return rows or None


def extract_factcheck(factcheck: object) -> str | None:
    """Extract plain text from a Telegram ``FactCheck`` annotation."""
    if factcheck is None:
        return None
    text = _plain(getattr(factcheck, "text", None))
    return text if text else None
