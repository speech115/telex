"""Send intents: adopt what a crashed run sent but never recorded.

Before a batch or a caption rest goes out, its leg's intent (the source ids
and idempotency `random_ids` it copies) is saved; the save that maps the
confirmed copies clears it. A run killed between Telegram's send and that save
leaves the intent behind, and the next run's tail guard would otherwise refuse
the unrecorded copies.

``guard_tail`` settles a leftover intent first. Past the recorded tail it
finds either nothing (the send never landed, so the intent is dropped and the
batch is sent again) or exactly the copies the intent names, which it maps in
id order. Anything else stays unexplained and the tail guard refuses it, as
before: manual repair.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from copy import copy
from itertools import pairwise

from telethon import utils
from telethon.tl import types

from tgcli.clone import discussion, fidelity, state
from tgcli.clone.legs import AnyLeg
from tgcli.errors import PolicyError
from tgcli.output import note

_UNSET = object()


def _json_default(value):
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, dt.datetime):
        return int(value.timestamp())
    return type(value).__name__


def _dt_key(value) -> int | None:
    if isinstance(value, dt.datetime):
        return int(value.timestamp())
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _peer_key(peer):
    if isinstance(peer, types.PeerUser):
        return ["user", peer.user_id]
    if isinstance(peer, types.PeerChat):
        return ["chat", peer.chat_id]
    if isinstance(peer, types.PeerChannel):
        return ["channel", peer.channel_id]
    return None


def _entities_key(entities) -> list:
    items = []
    for entity in entities or ():
        if (
            fidelity.ENTITY_POLICY.get(type(entity))
            == fidelity.EntityPolicy.SERVER_ONLY
        ):
            continue
        to_dict = getattr(entity, "to_dict", None)
        items.append(to_dict() if callable(to_dict) else type(entity).__name__)
    return items


def _text_with_entities_key(value) -> list:
    if isinstance(value, types.TextWithEntities):
        return [value.text or "", _entities_key(value.entities)]
    if isinstance(value, str):
        return [value, []]
    return ["", []]


def _photo_key(photo):
    if photo is None:
        return None
    if isinstance(photo, types.PhotoEmpty):
        return ["photo_empty", photo.id]
    if isinstance(photo, types.Photo):
        return ["photo", photo.id]
    return [type(photo).__name__]


def _document_key(doc):
    if doc is None:
        return None
    if isinstance(doc, types.DocumentEmpty):
        return ["doc_empty", doc.id]
    if isinstance(doc, types.Document):
        return [
            "doc",
            doc.id,
            getattr(doc, "mime_type", None),
            getattr(doc, "size", None),
        ]
    return [type(doc).__name__]


def _web_doc_key(doc):
    if doc is None:
        return None
    if isinstance(doc, (types.WebDocument, types.WebDocumentNoProxy)):
        return [
            type(doc).__name__,
            getattr(doc, "url", None),
            getattr(doc, "size", None),
            getattr(doc, "mime_type", None),
        ]
    return [type(doc).__name__]


def _nested_media_key(media):
    if media is None:
        return None
    if isinstance(media, types.MessageMediaPhoto):
        return [
            "photo",
            _photo_key(getattr(media, "photo", None)),
            bool(getattr(media, "spoiler", False)),
            bool(getattr(media, "live_photo", False)),
            _document_key(getattr(media, "video", None)),
            getattr(media, "ttl_seconds", None),
        ]
    if isinstance(media, types.MessageMediaDocument):
        return [
            "document",
            _document_key(getattr(media, "document", None)),
            bool(getattr(media, "spoiler", False)),
            _photo_key(getattr(media, "video_cover", None)),
            getattr(media, "video_timestamp", None),
            getattr(media, "ttl_seconds", None),
        ]
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        geo = getattr(media, "geo", None)
        if isinstance(geo, types.GeoPoint):
            return [type(media).__name__, geo.lat, geo.long]
        return [type(media).__name__, "empty"]
    if isinstance(media, types.MessageMediaVenue):
        geo = getattr(media, "geo", None)
        lat = geo.lat if isinstance(geo, types.GeoPoint) else None
        lon = geo.long if isinstance(geo, types.GeoPoint) else None
        return ["venue", media.title, media.address, lat, lon]
    if isinstance(media, types.MessageMediaContact):
        return ["contact", media.phone_number, media.first_name, media.last_name]
    if isinstance(media, types.MessageMediaWebPage):
        return ["webpage", getattr(getattr(media, "webpage", None), "url", None)]
    if isinstance(media, types.MessageMediaDice):
        return ["dice", media.emoticon, getattr(media, "value", None)]
    return [type(media).__name__]


def _extended_media_key(item):
    if item is None:
        return None
    if isinstance(item, types.MessageExtendedMedia):
        return ["unlocked", _nested_media_key(item.media)]
    if isinstance(item, types.MessageExtendedMediaPreview):
        return ["preview", item.w, item.h, item.video_duration]
    return [type(item).__name__]


def _poll_payload(media: types.MessageMediaPoll) -> dict | None:
    poll = getattr(media, "poll", None)
    if poll is None:
        return None
    return {
        "type": "MessageMediaPoll",
        "question": _text_with_entities_key(poll.question),
        "answers": [
            [
                _text_with_entities_key(answer.text),
                bytes(answer.option).hex(),
                _nested_media_key(getattr(answer, "media", None)),
            ]
            for answer in (poll.answers or ())
        ],
        "flags": [
            bool(getattr(poll, flag, False))
            for flag in (
                "closed",
                "public_voters",
                "multiple_choice",
                "quiz",
                "open_answers",
                "revoting_disabled",
                "shuffle_answers",
                "hide_results_until_close",
                "subscribers_only",
            )
        ],
        "close_period": getattr(poll, "close_period", None),
        "close_date": _dt_key(getattr(poll, "close_date", None)),
        "countries_iso2": list(getattr(poll, "countries_iso2", None) or ()),
        "attached_media": _nested_media_key(getattr(media, "attached_media", None)),
    }


def _story_payload(media: types.MessageMediaStory) -> dict:
    story = getattr(media, "story", None)
    if isinstance(story, types.StoryItemDeleted):
        story_key: list = ["deleted", story.id]
    elif isinstance(story, types.StoryItemSkipped):
        story_key = ["skipped", story.id]
    elif isinstance(story, types.StoryItem):
        story_key = [
            "item",
            story.id,
            _nested_media_key(getattr(story, "media", None)),
            getattr(story, "caption", None) or "",
            _entities_key(getattr(story, "entities", None)),
            _document_key(getattr(story, "music", None)),
        ]
    else:
        story_key = ["none"]
    return {
        "type": "MessageMediaStory",
        "peer": _peer_key(media.peer),
        "id": media.id,
        "story": story_key,
        **({"via_mention": True} if media.via_mention else {}),
    }


def _todo_payload(media: types.MessageMediaToDo) -> dict | None:
    todo = getattr(media, "todo", None)
    if todo is None:
        return None
    return {
        "type": "MessageMediaToDo",
        "title": _text_with_entities_key(todo.title),
        "items": [
            [item.id, _text_with_entities_key(item.title)] for item in (todo.list or ())
        ],
        "others_can_append": bool(getattr(todo, "others_can_append", False)),
        "others_can_complete": bool(getattr(todo, "others_can_complete", False)),
        "completions": [
            [
                comp.id,
                _peer_key(getattr(comp, "completed_by", None)),
                _dt_key(getattr(comp, "date", None)),
            ]
            for comp in (getattr(media, "completions", None) or ())
        ],
    }


def _giveaway_payload(media: types.MessageMediaGiveaway) -> dict:
    return {
        "type": "MessageMediaGiveaway",
        "channels": list(getattr(media, "channels", None) or ()),
        "quantity": getattr(media, "quantity", 0),
        "until_date": _dt_key(getattr(media, "until_date", None)),
        "only_new_subscribers": bool(getattr(media, "only_new_subscribers", False)),
        "winners_are_visible": bool(getattr(media, "winners_are_visible", False)),
        "countries_iso2": list(getattr(media, "countries_iso2", None) or ()),
        "prize_description": getattr(media, "prize_description", None) or "",
        "months": getattr(media, "months", None),
        "stars": getattr(media, "stars", None),
    }


def _giveaway_results_payload(media: types.MessageMediaGiveawayResults) -> dict:
    return {
        "type": "MessageMediaGiveawayResults",
        "channel_id": getattr(media, "channel_id", None),
        "launch_msg_id": getattr(media, "launch_msg_id", None),
        "winners_count": getattr(media, "winners_count", 0),
        "unclaimed_count": getattr(media, "unclaimed_count", 0),
        "winners": list(getattr(media, "winners", None) or ()),
        "until_date": _dt_key(getattr(media, "until_date", None)),
        "only_new_subscribers": bool(getattr(media, "only_new_subscribers", False)),
        "refunded": bool(getattr(media, "refunded", False)),
        "additional_peers_count": getattr(media, "additional_peers_count", None),
        "months": getattr(media, "months", None),
        "stars": getattr(media, "stars", None),
        "prize_description": getattr(media, "prize_description", None) or "",
    }


def _paid_media_payload(media: types.MessageMediaPaidMedia) -> dict:
    return {
        "type": "MessageMediaPaidMedia",
        "stars_amount": getattr(media, "stars_amount", 0),
        "extended_media": [
            _extended_media_key(item)
            for item in (getattr(media, "extended_media", None) or ())
        ],
    }


def _game_payload(media: types.MessageMediaGame) -> dict | None:
    game = getattr(media, "game", None)
    if game is None:
        return None
    return {
        "type": "MessageMediaGame",
        "id": game.id,
        "short_name": game.short_name,
        "title": game.title,
        "description": game.description,
        "photo": _photo_key(getattr(game, "photo", None)),
        "document": _document_key(getattr(game, "document", None)),
    }


def _invoice_payload(media: types.MessageMediaInvoice) -> dict:
    return {
        "type": "MessageMediaInvoice",
        "title": getattr(media, "title", None) or "",
        "description": getattr(media, "description", None) or "",
        "currency": getattr(media, "currency", None) or "",
        "total_amount": getattr(media, "total_amount", None),
        "shipping_address_requested": bool(
            getattr(media, "shipping_address_requested", False)
        ),
        "test": bool(getattr(media, "test", False)),
        "photo": _web_doc_key(getattr(media, "photo", None)),
        "extended_media": _extended_media_key(getattr(media, "extended_media", None)),
    }


def _video_stream_payload(media: types.MessageMediaVideoStream) -> dict:
    call = getattr(media, "call", None)
    if isinstance(call, types.InputGroupCall):
        call_key: list = ["id", call.id]
    elif isinstance(call, types.InputGroupCallSlug):
        call_key = ["slug", call.slug]
    elif isinstance(call, types.InputGroupCallInviteMessage):
        call_key = ["invite", call.msg_id]
    else:
        call_key = [type(call).__name__]
    return {
        "type": "MessageMediaVideoStream",
        "rtmp_stream": bool(getattr(media, "rtmp_stream", False)),
        "call": call_key,
    }


def _widget_payload(media: types.MessageMediaWidget) -> dict | None:
    payload = getattr(media, "payload", None)
    if not isinstance(payload, (bytes, bytearray)):
        return None
    return {
        "type": "MessageMediaWidget",
        "width": media.width,
        "height": media.height,
        "payload_sha256": hashlib.sha256(bytes(payload)).hexdigest(),
        "public_data": getattr(media, "public_data", None),
        "public_data_hash": getattr(media, "public_data_hash", None),
        "widget_id": getattr(media, "widget_id", None),
    }


_MEDIA_PAYLOAD_BUILDERS = {
    types.MessageMediaPoll: _poll_payload,
    types.MessageMediaStory: _story_payload,
    types.MessageMediaToDo: _todo_payload,
    types.MessageMediaGiveaway: _giveaway_payload,
    types.MessageMediaGiveawayResults: _giveaway_results_payload,
    types.MessageMediaPaidMedia: _paid_media_payload,
    types.MessageMediaGame: _game_payload,
    types.MessageMediaInvoice: _invoice_payload,
    types.MessageMediaVideoStream: _video_stream_payload,
    types.MessageMediaWidget: _widget_payload,
}


def _interactive_media_payload(media) -> dict | None:
    builder = _MEDIA_PAYLOAD_BUILDERS.get(type(media))
    return None if builder is None else builder(media)


def _forum_topic_id(message) -> int | None:
    header = getattr(message, "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader) or not getattr(
        header, "forum_topic", False
    ):
        return None
    topic_id = header.reply_to_top_id
    topic_id = header.reply_to_msg_id if topic_id is None else topic_id
    return topic_id if isinstance(topic_id, int) and topic_id > 1 else None


def _stable_preview(value):
    if isinstance(value, list):
        return [_stable_preview(v) for v in value]
    if isinstance(value, dict):
        return {
            k: _stable_preview(v)
            for k, v in value.items()
            if k not in {"file_reference", "access_hash", "dc_id"}
        }
    return value


def interactive_delivery_digest(
    message, *, topic_id: int | None | object = _UNSET
) -> str | None:
    """Stable SHA-256 fingerprint of a forwarded interactive media message."""
    media_payload = _interactive_media_payload(getattr(message, "media", None))
    if media_payload is None:
        header = getattr(message, "reply_to", None)
        if (
            not isinstance(header, types.MessageReplyHeader)
            or not header.reply_media
            or getattr(message, "rich_message", None)
        ):
            return None
        outer = getattr(message, "media", None)
        preview_header = header.to_dict()
        if (
            header.forum_topic
            and header.reply_to_top_id is None
            and header.reply_to_peer_id is None
        ):
            preview_header.pop("reply_to_msg_id", None)
        media_payload = {
            "embedded_reply": _stable_preview(preview_header),
            "outer": _stable_preview(outer.to_dict()) if outer is not None else None,
            "invert": bool(getattr(message, "invert_media", False)),
        }
    resolved_topic = _forum_topic_id(message) if topic_id is _UNSET else topic_id
    envelope = {
        "media": media_payload,
        "message": getattr(message, "message", None) or "",
        "entities": _entities_key(getattr(message, "entities", None)),
        "topic_id": resolved_topic,
    }
    encoded = json.dumps(
        envelope, sort_keys=True, separators=(",", ":"), default=_json_default
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def story_reference(message, *, topic_id=_UNSET):
    media = getattr(message, "media", None)
    if not isinstance(media, types.MessageMediaStory):
        return None
    story = media.story
    if isinstance(story, types.StoryItemDeleted) or (
        story is not None and story.id != media.id
    ):
        return None
    ref = copy(message)
    ref.media = copy(media)
    ref.media.story = None
    return interactive_delivery_digest(ref, topic_id=topic_id)


def delivery_fingerprints(message, topic_id):
    reference = story_reference(message, topic_id=topic_id)
    if reference and isinstance(message.media.story, types.StoryItemSkipped):
        return reference, reference
    return interactive_delivery_digest(message, topic_id=topic_id), reference


def matches_delivery(message, intent, source_peer_id):
    digest = intent.get("media_digest")
    if digest is None:
        return False
    if intent.get("story_author"):
        origin = getattr(message, "fwd_from", None)
        if not (
            origin
            and origin.from_id == types.PeerChannel(source_peer_id)
            and origin.channel_post == intent["sources"][0]
        ):
            return False
    actual = interactive_delivery_digest(message)
    if actual == digest:
        return True
    reference = intent.get("story_reference")
    if not reference or story_reference(message) != reference:
        return False
    if digest != reference and isinstance(message.media.story, types.StoryItem):
        return False
    note("warning: story reference matches but story details were unavailable")
    return True


def _leg_key(leg: AnyLeg | str) -> str:
    return leg if isinstance(leg, str) else leg.kind


def begin(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    kind: str,
    sources,
    *,
    random_ids=None,
    rich_digest: str | None = None,
    media_digest: str | None = None,
    story_ref: str | None = None,
    story_author: bool = False,
    edit_ts: int | None = None,
    rest_sources=None,
    rest_limits: dict[int, int] | None = None,
    rest_offset: int | None = None,
    next_rest_offset: int | None = None,
    title: str | None = None,
) -> None:
    """Save the intent and its idempotency random_ids before the send it names."""
    record: dict = {"kind": kind, "sources": list(sources)}
    if rich_digest is not None:
        record["rich_digest"] = rich_digest
    if media_digest is not None:
        record["media_digest"] = media_digest
        if story_ref:
            record["story_reference"] = story_ref
        if story_author:
            record["story_author"] = True
    if random_ids is not None:
        record["random_ids"] = [int(rid) for rid in random_ids]
    if edit_ts is not None:
        record["edit_ts"] = int(edit_ts)
    if rest_sources:
        record["rest_sources"] = [int(sid) for sid in rest_sources]
    if rest_limits:
        record["rest_limits"] = {str(int(k)): int(v) for k, v in rest_limits.items()}
    if rest_offset is not None and rest_offset > 0:
        record["rest_offset"] = int(rest_offset)
    if next_rest_offset is not None:
        record["next_rest_offset"] = int(next_rest_offset)
    if title is not None:
        record["title"] = title
    clone_state.send_intents[_leg_key(leg)] = record
    state.save(clone_state)


def mark_rest_pending(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    rest_limits: dict[int, int],
) -> None:
    """Record that the active send intent has split caption/text rests to follow."""
    key = _leg_key(leg)
    intent = clone_state.send_intents.get(key)
    if intent is None or not rest_limits or intent.get("kind") not in ("batch", "edit"):
        return
    intent["rest_sources"] = [int(sid) for sid in rest_limits]
    intent["rest_limits"] = {str(int(k)): int(v) for k, v in rest_limits.items()}
    state.save(clone_state)


def set_pending_rests(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    rest_limits: dict[int, int],
    *,
    edit_ts: int | None = None,
    rest_offset: int | None = None,
) -> None:
    """Stage exact split limits for already-landed posts or edits awaiting rests."""
    if not rest_limits:
        return
    record: dict = {
        "kind": "pending_rest",
        "sources": [int(sid) for sid in rest_limits],
        "rest_limits": {str(int(k)): int(v) for k, v in rest_limits.items()},
    }
    if edit_ts is not None:
        record["edit_ts"] = int(edit_ts)
    if rest_offset is not None and rest_offset > 0:
        record["rest_offset"] = int(rest_offset)
    clone_state.send_intents[_leg_key(leg)] = record


def record_pending_rests(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    rest_limits: dict[int, int],
    *,
    edit_ts: int | None = None,
    rest_offset: int | None = None,
) -> None:
    """Persist exact split limits for already-landed posts awaiting caption rests."""
    if not rest_limits:
        return
    set_pending_rests(
        clone_state,
        leg,
        rest_limits,
        edit_ts=edit_ts,
        rest_offset=rest_offset,
    )
    state.save(clone_state)


def update_rest_next_offset(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    next_rest_offset: int | None,
) -> None:
    """Update the continuation offset on an active rest intent before retrying."""
    intent = clone_state.send_intents.get(_leg_key(leg))
    if intent is None or intent.get("kind") != "rest":
        return
    if next_rest_offset is None:
        intent.pop("next_rest_offset", None)
    else:
        intent["next_rest_offset"] = int(next_rest_offset)
    state.save(clone_state)


def settle(clone_state: state.CloneState, leg: AnyLeg | str) -> None:
    """Drop the intent; the caller's next save makes that durable together
    with the mapping it recorded."""
    clone_state.send_intents.pop(_leg_key(leg), None)


def _matches_topic_create(item, expected_title: str | None) -> bool:
    action = getattr(item, "action", None)
    if not isinstance(action, types.MessageActionTopicCreate):
        return False
    return expected_title is None or action.title == expected_title


def _int_rest_limits(raw_limits: dict | None, allowed=None) -> dict[int, int]:
    if not raw_limits:
        return {}
    if allowed is None:
        return {int(k): int(v) for k, v in raw_limits.items()}
    return {
        int(sid): int(raw_limits[str(int(sid))])
        for sid in allowed
        if str(int(sid)) in raw_limits
    }


def _prior_rich_digest(rich, header):
    layout = types.RichMessage(
        blocks=rich.blocks,
        rtl=rich.rtl,
        part=rich.part,
        photos=[types.PhotoEmpty(i) for i in sorted(p.id for p in rich.photos)],
        documents=[
            types.DocumentEmpty(i) for i in sorted(d.id for d in rich.documents)
        ],
    )
    digest = hashlib.sha256(bytes(layout)).hexdigest()
    if header is None:
        return digest
    identity = f"{digest}:{header.reply_to_msg_id}"
    if header.reply_to_peer_id is not None:
        identity += f":{utils.get_peer_id(header.reply_to_peer_id)}"
    return hashlib.sha256(identity.encode()).hexdigest()


def _map_prior_parent(leg, expected, header):
    if (
        not isinstance(expected, types.MessageReplyHeader)
        or not expected.reply_to_msg_id
    ):
        return False
    if expected.reply_to_top_id or header.reply_to_top_id:
        return False
    parent_leg = leg
    if expected.reply_to_peer_id is not None:
        if (
            getattr(expected.reply_to_peer_id, "channel_id", None)
            != leg.other.source_peer_id
            or not leg.other.source_peer_id
        ):
            return False
        parent_leg = leg.other
        target = (
            leg.clone_state.discussion_destination_peer_id
            if leg.kind == "posts"
            else leg.clone_state.destination_peer_id
        )
        if not target:
            return False
        expected.reply_to_peer_id = types.PeerChannel(target)
    expected.reply_to_msg_id = parent_leg.dest_for_raw(expected.reply_to_msg_id)
    return expected.reply_to_msg_id is not None


async def _matches_rich_intent(tg, source, leg, intent, items):
    digest = intent["rich_digest"]
    if len(items) > 1:
        if any(left.id >= right.id for left, right in pairwise(items)):
            return False
        current = fidelity.rich_batch_delivery_digest(
            items,
            [getattr(item, "reply_to", None) for item in items],
            strict=False,
        )
        return current == digest
    item = items[0]
    header = getattr(item, "reply_to", None)
    try:
        current = fidelity.rich_delivery_digest(item, header)
    except PolicyError:
        return False
    if current == digest:
        return True
    if (
        source is None
        or current is None
        or (header is not None and not isinstance(header, types.MessageReplyHeader))
    ):
        return False
    if _prior_rich_digest(item.rich_message, header) != digest:
        return False
    [source_id] = intent["sources"]
    rows = await tg.get_messages(source, ids=[source_id])
    original = rows[0] if rows else None
    if getattr(original, "id", None) != source_id:
        return False
    expected = copy(getattr(original, "reply_to", None))
    if intent["kind"] == "edit":
        expected = types.MessageReplyHeader(reply_to_msg_id=source_id)
    if (expected is None) != (header is None):
        return False
    if expected is not None and not _map_prior_parent(leg, expected, header):
        return False
    try:
        return fidelity.rich_delivery_digest(original, expected) == current
    except PolicyError:
        return False


async def _verify_rich_intent(tg, source, leg, intent, unexpected) -> None:
    if "rich_digest" not in intent:
        return
    if await _matches_rich_intent(tg, source, leg, intent, unexpected):
        return
    sources = intent["sources"]
    if len(sources) == 1:
        raise PolicyError(f"RichMessage {sources[0]} does not match {unexpected[0].id}")
    raise PolicyError(
        f"RichMessage album {sources} does not match {[item.id for item in unexpected]}"
    )


async def guard_tail(
    tg, destination, leg: AnyLeg, recorded_last_id, label, expected, *, source=None
) -> list:
    """The tail guard, after adopting what a leftover intent explains.

    Returns the full destination tail read during the guard check so callers
    can reuse it (e.g. indexing discussion auto-forward anchors) with zero
    extra RPCs.
    """
    clone_state = leg.clone_state
    intent = clone_state.send_intents.get(leg.kind)
    unexpected, scanned = await discussion.scan_tail(
        tg, destination, recorded_last_id, label, expected
    )
    if intent is not None:
        sources = intent["sources"]
        if intent["kind"] == "pending_rest":
            if not unexpected:
                return scanned
        elif not unexpected:
            if intent["kind"] == "rest" and intent.get("rest_limits"):
                set_pending_rests(
                    clone_state,
                    leg,
                    _int_rest_limits(intent["rest_limits"]),
                    edit_ts=intent.get("edit_ts"),
                    rest_offset=intent.get("rest_offset"),
                )
            else:
                settle(clone_state, leg)
            state.save(clone_state)
            return scanned
        elif len(unexpected) == len(sources):
            await _verify_rich_intent(tg, source, leg, intent, unexpected)
            if "media_digest" in intent and not matches_delivery(
                unexpected[0], intent, leg.source_peer_id
            ):
                raise PolicyError(
                    f"forwarded interactive media {sources[0]} does not match "
                    f"{unexpected[0].id}"
                )
            if intent["kind"] == "topic":
                if not _matches_topic_create(unexpected[0], intent.get("title")):
                    raise PolicyError(
                        f"clone {label} has unexpected tail messages; "
                        "manual repair is required",
                        unexpected=len(unexpected),
                    )
                clone_state.record_topic(sources[0], unexpected[0].id)
                settle(clone_state, leg)
            elif intent["kind"] == "rest":
                leg.record_raw_caption_rest(sources[0], unexpected[0].id)
                next_offset = intent.get("next_rest_offset")
                pending_limits = _int_rest_limits(intent.get("rest_limits"))
                if next_offset is not None and pending_limits:
                    set_pending_rests(
                        clone_state,
                        leg,
                        pending_limits,
                        edit_ts=intent.get("edit_ts"),
                        rest_offset=next_offset,
                    )
                else:
                    settle(clone_state, leg)
            elif intent["kind"] == "edit":
                adopted_ts = intent.get("edit_ts")
                if not isinstance(adopted_ts, int):
                    adopted_ts = leg.last_raw_edit_date(sources[0])
                leg.record_raw_edit(sources[0], unexpected[0].id, adopted_ts)
                rest_sources = intent.get("rest_sources") or []
                pending_limits = _int_rest_limits(
                    intent.get("rest_limits"), rest_sources
                )
                if pending_limits:
                    set_pending_rests(
                        clone_state,
                        leg,
                        pending_limits,
                        edit_ts=adopted_ts,
                    )
                else:
                    settle(clone_state, leg)
            else:
                for source_id, item in zip(sources, unexpected, strict=True):
                    leg.record_raw_mapping(source_id, item.id)
                rest_sources = intent.get("rest_sources") or []
                if rest_sources:
                    first_rest = min(int(sid) for sid in rest_sources)
                    advance_to = max(
                        (sid for sid in sources if sid < first_rest), default=0
                    )
                    if advance_to:
                        leg.cursor = max(leg.cursor, advance_to)
                    rest_limits = intent.get("rest_limits") or {}
                    clone_state.send_intents[leg.kind] = {
                        "kind": "pending_rest",
                        "sources": [int(sid) for sid in rest_sources],
                        "rest_limits": {
                            str(int(sid)): int(rest_limits[str(int(sid))])
                            for sid in rest_sources
                            if str(int(sid)) in rest_limits
                        },
                    }
                else:
                    leg.cursor = max(leg.cursor, sources[-1])
                    settle(clone_state, leg)
            state.save(clone_state)
            note(
                f"clone {label}: adopted {len(sources)} message(s) an interrupted "
                "run sent but did not record"
            )
            return scanned
    if unexpected:
        raise PolicyError(
            f"clone {label} has unexpected tail messages; manual repair is required",
            unexpected=len(unexpected),
        )
    return scanned
