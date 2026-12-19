"""Classify every Telegram TL media and entity constructor for clone fidelity."""

from __future__ import annotations

import hashlib
import json
from copy import copy
from enum import StrEnum

from telethon import utils
from telethon.tl import types
from telethon.tl.tlobject import TLObject

from telex.errors import PolicyError
from telex.rich_message import complete_layout


class MediaPolicy(StrEnum):
    """Explicit disposition for every `types.MessageMedia*` constructor."""

    NATIVE_UPLOAD = "native_upload"
    NATIVE_WEBPAGE = "native_webpage"
    NATIVE_INLINE = "native_inline"
    SNAPSHOT = "snapshot"
    EMPTY = "empty"
    UNSUPPORTED = "unsupported"


class EntityPolicy(StrEnum):
    """Explicit disposition for every `types.MessageEntity*` constructor."""

    NATIVE = "native"
    CONVERT_MENTION = "convert_mention"
    CUSTOM_EMOJI = "custom_emoji"
    SERVER_ONLY = "server_only"


MEDIA_POLICY: dict[type, MediaPolicy] = {
    types.MessageMediaPhoto: MediaPolicy.NATIVE_UPLOAD,
    types.MessageMediaDocument: MediaPolicy.NATIVE_UPLOAD,
    types.MessageMediaWebPage: MediaPolicy.NATIVE_WEBPAGE,
    types.MessageMediaGeo: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaGeoLive: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaVenue: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaContact: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaDice: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaPoll: MediaPolicy.SNAPSHOT,
    types.MessageMediaStory: MediaPolicy.SNAPSHOT,
    types.MessageMediaToDo: MediaPolicy.SNAPSHOT,
    types.MessageMediaGiveaway: MediaPolicy.SNAPSHOT,
    types.MessageMediaGiveawayResults: MediaPolicy.SNAPSHOT,
    types.MessageMediaPaidMedia: MediaPolicy.SNAPSHOT,
    types.MessageMediaEmpty: MediaPolicy.EMPTY,
    types.MessageMediaGame: MediaPolicy.SNAPSHOT,
    types.MessageMediaInvoice: MediaPolicy.SNAPSHOT,
    types.MessageMediaVideoStream: MediaPolicy.SNAPSHOT,
    types.MessageMediaWidget: MediaPolicy.SNAPSHOT,
    types.MessageMediaUnsupported: MediaPolicy.UNSUPPORTED,
}


ENTITY_POLICY: dict[type, EntityPolicy] = {
    types.MessageEntityBankCard: EntityPolicy.NATIVE,
    types.MessageEntityBlockquote: EntityPolicy.NATIVE,
    types.MessageEntityBold: EntityPolicy.NATIVE,
    types.MessageEntityBotCommand: EntityPolicy.NATIVE,
    types.MessageEntityCashtag: EntityPolicy.NATIVE,
    types.MessageEntityCode: EntityPolicy.NATIVE,
    types.MessageEntityCustomEmoji: EntityPolicy.CUSTOM_EMOJI,
    types.MessageEntityDiffDelete: EntityPolicy.SERVER_ONLY,
    types.MessageEntityDiffInsert: EntityPolicy.SERVER_ONLY,
    types.MessageEntityDiffReplace: EntityPolicy.SERVER_ONLY,
    types.MessageEntityEmail: EntityPolicy.NATIVE,
    types.MessageEntityFormattedDate: EntityPolicy.NATIVE,
    types.MessageEntityHashtag: EntityPolicy.NATIVE,
    types.MessageEntityItalic: EntityPolicy.NATIVE,
    types.MessageEntityMention: EntityPolicy.NATIVE,
    types.MessageEntityMentionName: EntityPolicy.CONVERT_MENTION,
    types.MessageEntityPhone: EntityPolicy.NATIVE,
    types.MessageEntityPre: EntityPolicy.NATIVE,
    types.MessageEntitySpoiler: EntityPolicy.NATIVE,
    types.MessageEntityStrike: EntityPolicy.NATIVE,
    types.MessageEntityTextUrl: EntityPolicy.NATIVE,
    types.MessageEntityTonAddress: EntityPolicy.NATIVE,
    types.MessageEntityUnderline: EntityPolicy.NATIVE,
    types.MessageEntityUnknown: EntityPolicy.SERVER_ONLY,
    types.MessageEntityUrl: EntityPolicy.NATIVE,
}


def media_policy(media: object) -> MediaPolicy:
    if media is None:
        return MediaPolicy.EMPTY
    return MEDIA_POLICY.get(type(media), MediaPolicy.UNSUPPORTED)


_RICH_AUTO_WRAPPERS = (
    types.TextAutoUrl,
    types.TextAutoEmail,
    types.TextAutoPhone,
)


def _digest_block_node(node):
    if isinstance(node, list):
        return [_digest_block_node(child) for child in node]
    if isinstance(node, types.GeoPoint):
        return types.GeoPoint(
            long=node.long,
            lat=node.lat,
            access_hash=0,
            accuracy_radius=node.accuracy_radius,
        )
    if not isinstance(node, TLObject):
        return node
    result = copy(node)
    for key, value in vars(node).items():
        if isinstance(value, (TLObject, list)):
            setattr(result, key, _digest_block_node(value))
    return result


def _photo_size_digest(size) -> list:
    return [
        type(size).__name__,
        getattr(size, "type", None),
        getattr(size, "w", None),
        getattr(size, "h", None),
        getattr(size, "size", None),
        list(getattr(size, "sizes", None) or ()),
    ]


def rich_digest(message) -> str | None:
    """Hash ordered blocks, flags, and stable attachment metadata."""
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return None
    if not complete_layout(rich):
        raise PolicyError("incomplete RichMessage layout or media references")
    layout = types.RichMessage(
        blocks=_digest_block_node(rich.blocks),
        rtl=rich.rtl,
        part=rich.part,
        photos=[types.PhotoEmpty(i) for i in sorted(p.id for p in rich.photos)],
        documents=[
            types.DocumentEmpty(i) for i in sorted(d.id for d in rich.documents)
        ],
    )
    payload = {
        "layout": hashlib.sha256(bytes(layout)).hexdigest(),
        "photos": [
            [p.id, [_photo_size_digest(s) for s in (getattr(p, "sizes", None) or ())]]
            for p in sorted(rich.photos, key=lambda p: p.id)
        ],
        "documents": [
            [
                d.id,
                getattr(d, "size", None),
                getattr(d, "mime_type", None),
            ]
            for d in sorted(rich.documents, key=lambda d: d.id)
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()


def _collect_mention_ids(node, seen: set[int], out: list[int]) -> None:
    if isinstance(node, list):
        for child in node:
            _collect_mention_ids(child, seen, out)
        return
    if isinstance(node, types.TextMentionName) and node.user_id not in seen:
        seen.add(node.user_id)
        out.append(node.user_id)
    if not isinstance(node, TLObject):
        return
    for value in vars(node).values():
        if isinstance(value, (TLObject, list)):
            _collect_mention_ids(value, seen, out)


def rich_mention_user_ids(message) -> list[int]:
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return []
    seen: set[int] = set()
    out: list[int] = []
    _collect_mention_ids(rich.blocks, seen, out)
    return out


def _rich_input_node(node):
    if isinstance(node, list):
        return [_rich_input_node(child) for child in node]
    if isinstance(node, _RICH_AUTO_WRAPPERS):
        return _rich_input_node(node.text)
    if isinstance(node, types.PageBlockUnsupported):
        raise PolicyError("unsupported RichMessage block cannot be sent")
    if isinstance(node, types.TextDiff):
        raise PolicyError("server-only RichMessage diff cannot be sent")
    if isinstance(node, types.PageBlockMap):
        geo = getattr(node, "geo", None)
        if not isinstance(geo, types.GeoPoint):
            raise PolicyError("incomplete RichMessage map block cannot be sent")
        return types.InputPageBlockMap(
            geo=types.InputGeoPoint(
                lat=geo.lat,
                long=geo.long,
                accuracy_radius=getattr(geo, "accuracy_radius", None),
            ),
            zoom=node.zoom,
            w=node.w,
            h=node.h,
            caption=_rich_input_node(node.caption),
        )
    if not isinstance(node, TLObject):
        return node
    result = copy(node)
    for key, value in vars(node).items():
        if isinstance(value, (TLObject, list)):
            setattr(result, key, _rich_input_node(value))
    return result


def input_rich(message, *, users=None):
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return None
    if not complete_layout(rich):
        raise PolicyError("incomplete RichMessage cannot be sent as a reply")
    mention_ids = rich_mention_user_ids(message)
    input_users = list(users) if users else None
    if mention_ids and (not input_users or len(input_users) < len(mention_ids)):
        raise PolicyError("unresolved RichMessage user mention cannot be sent")
    return types.InputRichMessage(
        blocks=_rich_input_node(rich.blocks),
        rtl=rich.rtl,
        photos=[utils.get_input_photo(p) for p in rich.photos] or None,
        documents=[utils.get_input_document(d) for d in rich.documents] or None,
        users=input_users,
    )


def _reply_peer_id(peer, *, self_id: int | None = None) -> int | None:
    if peer is None:
        return None
    if isinstance(peer, types.InputPeerSelf):
        if self_id is None:
            raise PolicyError("cannot resolve self peer id for RichMessage reply")
        return utils.get_peer_id(types.PeerUser(self_id))
    return utils.get_peer_id(peer)


def _quote_entity_bytes(entities, *, self_id: int | None = None) -> list[str]:
    items = []
    for entity in entities or ():
        if ENTITY_POLICY.get(type(entity)) == EntityPolicy.SERVER_ONLY:
            continue
        if isinstance(entity, types.InputMessageEntityMentionName):
            user = entity.user_id
            if isinstance(user, types.InputUserSelf):
                if self_id is None:
                    raise PolicyError(
                        "cannot resolve self mention in RichMessage quote"
                    )
                user_id = self_id
            elif isinstance(user, types.InputUser):
                user_id = user.user_id
            else:
                raise PolicyError("unsupported mention user in RichMessage quote")
            entity = types.MessageEntityMentionName(
                offset=entity.offset, length=entity.length, user_id=user_id
            )
        items.append(bytes(entity).hex())
    return items


def has_rich_message(messages) -> bool:
    """True when any message in ``messages`` carries a ``RichMessage`` payload."""
    return any(getattr(item, "rich_message", None) is not None for item in messages)


def _valid_album_group_id(messages) -> int | None:
    if len(messages) < 2:
        return None
    grouped_ids = [getattr(item, "grouped_id", None) for item in messages]
    first = grouped_ids[0]
    if isinstance(first, bool) or not isinstance(first, int):
        return None
    if any(
        isinstance(gid, bool) or not isinstance(gid, int) or gid != first
        for gid in grouped_ids[1:]
    ):
        return None
    return first


def valid_album_grouping(messages) -> bool:
    """True when every item in a multi-item batch shares one valid ``grouped_id``."""
    return _valid_album_group_id(messages) is not None


def _photo_digest(photo):
    if photo is None:
        return None
    if isinstance(photo, types.PhotoEmpty):
        return ["photo_empty", photo.id]
    if isinstance(photo, types.Photo):
        return [
            "photo",
            photo.id,
            [_photo_size_digest(s) for s in (getattr(photo, "sizes", None) or ())],
        ]
    return [type(photo).__name__]


def _doc_digest(doc):
    if doc is None:
        return None
    if isinstance(doc, types.DocumentEmpty):
        return ["doc_empty", doc.id]
    if isinstance(doc, types.Document):
        return [
            "doc",
            doc.id,
            getattr(doc, "size", None),
            getattr(doc, "mime_type", None),
        ]
    return [type(doc).__name__]


def _plain_media_digest(media):
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None
    if isinstance(media, types.MessageMediaPhoto):
        return [
            "photo",
            _photo_digest(getattr(media, "photo", None)),
            bool(getattr(media, "spoiler", False)),
            bool(getattr(media, "live_photo", False)),
            _doc_digest(getattr(media, "video", None)),
            getattr(media, "ttl_seconds", None),
        ]
    if isinstance(media, types.MessageMediaDocument):
        return [
            "document",
            _doc_digest(getattr(media, "document", None)),
            bool(getattr(media, "spoiler", False)),
            _photo_digest(getattr(media, "video_cover", None)),
            getattr(media, "video_timestamp", None),
            getattr(media, "ttl_seconds", None),
        ]
    if isinstance(media, types.MessageMediaWebPage):
        return [
            "webpage",
            getattr(getattr(media, "webpage", None), "url", None),
            bool(getattr(media, "force_large_media", False)),
            bool(getattr(media, "force_small_media", False)),
            bool(getattr(media, "manual", False)),
        ]
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        geo = getattr(media, "geo", None)
        if isinstance(geo, types.GeoPoint):
            return [
                type(media).__name__,
                geo.lat,
                geo.long,
                getattr(geo, "accuracy_radius", None),
            ]
        return [type(media).__name__, "empty"]
    if isinstance(media, types.MessageMediaVenue):
        geo = getattr(media, "geo", None)
        lat = geo.lat if isinstance(geo, types.GeoPoint) else None
        lon = geo.long if isinstance(geo, types.GeoPoint) else None
        return ["venue", media.title, media.address, lat, lon]
    if isinstance(media, types.MessageMediaContact):
        return [
            "contact",
            media.phone_number,
            media.first_name,
            media.last_name,
            getattr(media, "vcard", None),
        ]
    if isinstance(media, types.MessageMediaDice):
        return ["dice", media.emoticon, getattr(media, "value", None)]
    return [type(media).__name__]


def _reply_digest_fields(reply_to, *, self_id: int | None = None) -> dict | None:
    parent = getattr(reply_to, "reply_to_msg_id", None)
    if parent is None:
        return None
    top = (
        getattr(reply_to, "top_msg_id", None)
        if isinstance(reply_to, types.InputReplyToMessage)
        else getattr(reply_to, "reply_to_top_id", None)
    )
    poll_option = getattr(reply_to, "poll_option", None)
    return {
        "parent": parent,
        "peer": _reply_peer_id(
            getattr(reply_to, "reply_to_peer_id", None), self_id=self_id
        ),
        "top": top,
        "quote_text": getattr(reply_to, "quote_text", None),
        "quote_entities": _quote_entity_bytes(
            getattr(reply_to, "quote_entities", None), self_id=self_id
        ),
        "quote_offset": getattr(reply_to, "quote_offset", None),
        "quote_rich": [
            bytes(node).hex() for node in (getattr(reply_to, "quote_rich", None) or ())
        ],
        "todo_item_id": getattr(reply_to, "todo_item_id", None),
        "poll_option": (
            bytes(poll_option).hex()
            if isinstance(poll_option, (bytes, bytearray))
            else None
        ),
    }


def _album_reply_fields(reply_to, *, self_id: int | None = None) -> dict | None:
    if reply_to is None:
        return None
    fields = _reply_digest_fields(reply_to, self_id=self_id)
    if fields is None:
        return {"unexpected_reply": type(reply_to).__name__}
    if isinstance(reply_to, types.MessageReplyHeader) and not reply_to.forum_topic:
        fields["unexpected_nonforum_reply"] = True
    return fields


def rich_delivery_digest(message, reply_to, *, self_id: int | None = None):
    layout = rich_digest(message)
    reply_fields = _reply_digest_fields(reply_to, self_id=self_id)
    if layout is None or reply_fields is None:
        return layout
    payload = {"layout": layout, **reply_fields}
    return hashlib.sha256(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()


def rich_batch_delivery_digest(
    messages, reply_to, *, self_id: int | None = None, strict: bool = True
) -> str | None:
    """Stable SHA-256 fingerprint for a standalone RichMessage or ordered album."""
    if not messages:
        return None
    if len(messages) == 1:
        item_reply = reply_to[0] if isinstance(reply_to, (list, tuple)) else reply_to
        try:
            return rich_delivery_digest(messages[0], item_reply, self_id=self_id)
        except PolicyError:
            if strict:
                raise
            return None
    if not has_rich_message(messages):
        return None
    if not valid_album_grouping(messages):
        if strict:
            raise PolicyError("RichMessage album grouping is invalid")
        return None
    if isinstance(reply_to, (list, tuple)):
        if len(reply_to) != len(messages):
            if strict:
                raise PolicyError("RichMessage album reply metadata mismatch")
            return None
        item_replies = list(reply_to)
    else:
        item_replies = [reply_to] * len(messages)
    entries = []
    try:
        for item, item_reply in zip(messages, item_replies, strict=True):
            common = {
                "message": getattr(item, "message", None) or "",
                "entities": _quote_entity_bytes(
                    getattr(item, "entities", None), self_id=self_id
                ),
                "media": _plain_media_digest(getattr(item, "media", None)),
                "invert_media": bool(getattr(item, "invert_media", False)),
                "reply": _album_reply_fields(item_reply, self_id=self_id),
            }
            if getattr(item, "rich_message", None) is not None:
                entries.append(
                    {
                        "kind": "rich",
                        "digest": rich_delivery_digest(
                            item, item_reply, self_id=self_id
                        ),
                        **common,
                    }
                )
            else:
                entries.append({"kind": "plain", **common})
    except PolicyError:
        if strict:
            raise
        return None
    payload = {"album": True, "items": entries}
    return hashlib.sha256(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()


def supports(message) -> bool:
    """True when the message travels as a rendered text snapshot."""
    media = getattr(message, "media", None)
    if media is None and getattr(message, "rich_message", None) is not None:
        return True
    return media_policy(media) == MediaPolicy.SNAPSHOT


def inline_input_media(media: object):
    """Build a direct `InputMedia*` for geo, venue, contact, dice, or web preview."""
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        geo = getattr(media, "geo", None)
        if not isinstance(geo, types.GeoPoint):
            return None
        return types.InputMediaGeoPoint(
            geo_point=types.InputGeoPoint(
                lat=geo.lat,
                long=geo.long,
                accuracy_radius=getattr(geo, "accuracy_radius", None),
            )
        )
    if isinstance(media, types.MessageMediaVenue):
        geo = getattr(media, "geo", None)
        if not isinstance(geo, types.GeoPoint):
            return None
        return types.InputMediaVenue(
            geo_point=types.InputGeoPoint(
                lat=geo.lat,
                long=geo.long,
                accuracy_radius=getattr(geo, "accuracy_radius", None),
            ),
            title=media.title or "",
            address=media.address or "",
            provider=media.provider or "",
            venue_id=media.venue_id or "",
            venue_type=media.venue_type or "",
        )
    if isinstance(media, types.MessageMediaContact):
        return types.InputMediaContact(
            phone_number=media.phone_number or "",
            first_name=media.first_name or "",
            last_name=media.last_name or "",
            vcard=media.vcard or "",
        )
    if isinstance(media, types.MessageMediaDice):
        return types.InputMediaDice(emoticon=media.emoticon)
    if isinstance(media, types.MessageMediaWebPage):
        force_large = bool(getattr(media, "force_large_media", False))
        force_small = bool(getattr(media, "force_small_media", False))
        webpage = getattr(media, "webpage", None)
        if isinstance(webpage, types.WebPageEmpty):
            return None
        url = getattr(webpage, "url", None)
        manual = bool(getattr(media, "manual", False))
        if (manual or force_large or force_small) and isinstance(url, str) and url:
            display = getattr(webpage, "display_url", None)
            if (
                manual
                and display
                and display.startswith("t.me/")
                and url in (f"http://{display}", f"https://{display}")
            ):
                url = display
            return types.InputMediaWebPage(
                url=url,
                force_large_media=force_large,
                force_small_media=force_small,
                optional=not manual,
            )
    return None


def dropped_buttons(message) -> list[dict] | None:
    """The message's keyboard buttons, or None when it carries no keyboard.

    Telegram binds a keyboard to the bot that attached it, so no copy this
    tool can make will carry one: a user account cannot send `reply_markup`,
    and `InputSingleMedia` has no markup field at all, which puts an album
    out of reach even in principle. Only a native forward keeps the rows, and
    that path is closed to a protected source. The buttons are reported so the
    loss is visible, and never reconstructed — a rebuilt callback row would
    claim a bot's behaviour the clone cannot honour.
    """
    rows = getattr(getattr(message, "reply_markup", None), "rows", None) or ()
    buttons = [
        _button_summary(button)
        for row in rows
        for button in getattr(row, "buttons", None) or ()
    ]
    return buttons or None


def _button_summary(button):
    result = {"type": _button_type(button), "text": getattr(button, "text", None)}
    payload = getattr(button, "type", button)
    if isinstance(payload, types.InlineButtonTypeUrl):
        result["url"] = payload.url
    elif isinstance(payload, types.InlineButtonTypeCopy):
        result["copy_text"] = payload.copy_text
    return result


def _button_type(button) -> str:
    if isinstance(button, types.KeyboardInlineButton):
        kind = type(button.type).__name__.removeprefix("InlineButtonType")
        return f"KeyboardButton{kind}"
    return type(button).__name__


def unsupported_kind(message) -> str | None:
    media = getattr(message, "media", None)
    if getattr(media, "ttl_seconds", None) is not None:
        return f"{type(media).__name__}TTL"
    policy = media_policy(media)
    if policy == MediaPolicy.UNSUPPORTED:
        return type(media).__name__
    if policy == MediaPolicy.NATIVE_INLINE and inline_input_media(media) is None:
        return type(media).__name__
    return None


def dropped_geolive_metadata(media: object) -> dict[str, int] | None:
    """Live-location fields dropped when downgrading GeoLive to a static map pin.

    Re-sending ``InputMediaGeoLive`` on an archive copy would start a fake
    active live-location broadcast (or fail on expired/invalid periods), so
    ``inline_input_media`` preserves the coordinates via ``InputMediaGeoPoint``
    and this helper surfaces the unavoidable metadata loss.
    """
    if not isinstance(media, types.MessageMediaGeoLive):
        return None
    dropped: dict[str, int] = {}
    for field in ("period", "heading", "proximity_notification_radius"):
        value = getattr(media, field, None)
        if value is not None:
            dropped[field] = value
    return dropped or None
