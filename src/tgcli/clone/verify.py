"""Differential oracle (`tg clone verify`): independent source-vs-destination audit.

Reads both source and destination histories directly from Telegram without
trusting clone sync counters, checks completeness, media kind equivalence,
exact text/caption fidelity (including split-caption continuations, edit
replies, and attribution/quote-fallback prefixes), formatting entities, layout
flags, reply links, album grouping, genuine duplicates, monotonic ordering, and
metadata drift.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass, field
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import media_extract, pace
from tgcli.clone import (
    attribution,
    cdc,
    discussion,
    fidelity,
    links,
    media_hash,
    quote_fallback,
    resolve,
    reupload,
    state,
    topics,
    verify_cache,
)
from tgcli.clone.state import Comments
from tgcli.errors import PartialFailure, PolicyError
from tgcli.tg_errors import NOT_REFUSALS

_SPEAKER_PREFIX_RE = re.compile(r"^[^\n]+: ?\n\n")
_SPEAKER_BARE_RE = re.compile(r"^[^\n]+: ?$")
_FORWARD_PREFIX_RE = re.compile(
    rf"^(?:{re.escape(attribution.FORWARD_LEAD)}[^\n]+|Переслано)\n\n"
)
_FORWARD_BARE_RE = re.compile(
    rf"^(?:{re.escape(attribution.FORWARD_LEAD)}[^\n]+|Переслано)$"
)
_QUOTE_HEAD_RE = re.compile(
    rf"^{re.escape(quote_fallback.FALLBACK_SOURCE_LABEL)} [^\n]+"
)
_EDIT_BARE = cdc.EDIT_PREFIX.rstrip()

_AUTO_DETECTED_ENTITY_NAMES = frozenset(
    {
        types.MessageEntityBankCard.__name__,
        types.MessageEntityBotCommand.__name__,
        types.MessageEntityCashtag.__name__,
        types.MessageEntityEmail.__name__,
        types.MessageEntityHashtag.__name__,
        types.MessageEntityMention.__name__,
        types.MessageEntityPhone.__name__,
        types.MessageEntityUrl.__name__,
    }
)
_ENTITY_POLICY_BY_NAME = {
    cls.__name__: policy for cls, policy in fidelity.ENTITY_POLICY.items()
}
_DEGRADABLE_ENTITY_LABELS = {
    fidelity.EntityPolicy.SERVER_ONLY: "server_only_entities_dropped",
    fidelity.EntityPolicy.CUSTOM_EMOJI: "custom_emoji_dropped",
    fidelity.EntityPolicy.CONVERT_MENTION: "mention_name_dropped",
}

MESSAGE_FIELD_AUDIT: dict[str, str] = {
    "message": "verified",
    "entities": "verified",
    "media": "verified",
    "invert_media": "verified",
    "grouped_id": "verified",
    "reply_to": "verified",
    "reply_markup": "verified",
    "fwd_from": "verified",
    "from_id": "verified",
    "rich_message": "verified",
    "pinned": "verified",
    "effect": "verified",
    "post_author": "verified",
    "id": "expected_diff",
    "peer_id": "expected_diff",
    "date": "expected_diff",
    "out": "expected_diff",
    "mentioned": "expected_diff",
    "media_unread": "expected_diff",
    "post": "expected_diff",
    "from_scheduled": "expected_diff",
    "legacy": "expected_diff",
    "edit_hide": "expected_diff",
    "noforwards": "expected_diff",
    "offline": "expected_diff",
    "video_processing_pending": "expected_diff",
    "saved_peer_id": "expected_diff",
    "edit_date": "expected_diff",
    "replies": "expected_diff",
    "quick_reply_shortcut_id": "expected_diff",
    "report_delivery_until_date": "expected_diff",
    "schedule_repeat_period": "expected_diff",
    "action": "expected_diff",
    "reactions_are_possible": "expected_diff",
    "silent": "verified",
    "paid_suggested_post_stars": "unchecked",
    "paid_suggested_post_ton": "unchecked",
    "from_boosts_applied": "unchecked",
    "from_rank": "unchecked",
    "via_bot_id": "unchecked",
    "via_business_bot_id": "unchecked",
    "guestchat_via_from": "unchecked",
    "views": "unchecked",
    "forwards": "unchecked",
    "reactions": "unchecked",
    "restriction_reason": "unchecked",
    "ttl_period": "unchecked",
    "factcheck": "unchecked",
    "paid_message_stars": "unchecked",
    "suggested_post": "unchecked",
    "summary_from_language": "unchecked",
}
_UNCHECKED_MESSAGE_FIELDS = tuple(
    sorted(
        name for name, status in MESSAGE_FIELD_AUDIT.items() if status == "unchecked"
    )
)
_VERIFIED_MESSAGE_FIELDS = tuple(
    sorted(name for name, status in MESSAGE_FIELD_AUDIT.items() if status == "verified")
)
_AUDIT_FIELD_KEYS = frozenset(MESSAGE_FIELD_AUDIT)
_ALLOWED_UNCHECKED_CACHE_KEYS = frozenset(_UNCHECKED_MESSAGE_FIELDS) | {
    "post_author",
    "media_bytes",
}
_VERIFIER_DIGEST = verify_cache.verifier_digest(
    message_field_audit=MESSAGE_FIELD_AUDIT,
    auto_detected_entities=_AUTO_DETECTED_ENTITY_NAMES,
    degradable_labels=_DEGRADABLE_ENTITY_LABELS,
    entity_policy=fidelity.ENTITY_POLICY,
)

EntityKey = tuple[str, int, int, tuple[tuple[str, Any], ...]]


@dataclass(frozen=True)
class _PrefixCandidate:
    prefix: str
    author_kind: str | None = None
    author_label: str | None = None
    has_quote_fallback: bool = False


@dataclass(frozen=True)
class _TextMatch:
    ok: bool
    prefix_utf16: int = 0
    head_body_utf16: int | None = None
    rest_start_utf16: int | None = None
    author_kind: str | None = None
    author_label: str | None = None
    has_quote_fallback: bool = False


@dataclass(frozen=True)
class _TargetView:
    dest_id: int
    dst: Any
    is_edit: bool
    rest_id: int | None
    rest_msg: Any | None


@dataclass(frozen=True)
class _ReplyContext:
    source_peer_id: int | None = None
    dest_peer_id: int | None = None
    other_source_peer_id: int | None = None
    other_dest_peer_id: int | None = None
    other_id_map: dict[Any, Any] = field(default_factory=dict)
    anchor_map: dict[int, int] = field(default_factory=dict)
    anchor_groups: dict[int, frozenset[int]] = field(default_factory=dict)
    dest_post_to_anchor: dict[int, int] = field(default_factory=dict)
    topic_map: dict[Any, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _ReplyOutcome:
    foreign_fallback_required: bool = False
    foreign_native_matched: bool = False


def _rich_structure(rich):
    if rich is None:
        return None
    return (
        bool(rich.rtl),
        bool(rich.part),
        tuple(_structured_content(block.to_dict()) for block in rich.blocks),
        tuple(
            _structured_content(photo.to_dict())
            for photo in sorted(rich.photos, key=lambda p: p.id)
        ),
        tuple(
            _structured_content(doc.to_dict())
            for doc in sorted(rich.documents, key=lambda d: d.id)
        ),
    )


def _rich_summary(rich) -> dict:
    if rich is None:
        return {}
    return {
        "blocks": [type(block).__name__ for block in rich.blocks],
        "photos": len(rich.photos),
        "documents": len(rich.documents),
    }


def _media_family(media: object) -> str:
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return "none"
    if isinstance(media, types.MessageMediaPhoto):
        return "photo"
    if isinstance(media, types.MessageMediaDocument):
        return "document"
    if isinstance(media, types.MessageMediaWebPage):
        return "webpage"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        return "geo"
    if isinstance(media, types.MessageMediaVenue):
        return "venue"
    if isinstance(media, types.MessageMediaContact):
        return "contact"
    if isinstance(media, types.MessageMediaDice):
        return "dice"
    return type(media).__name__


def _normalize_newlines(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n")


def _reply_msg_id(message: Any) -> int | None:
    header = getattr(message, "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return None
    return getattr(header, "reply_to_msg_id", None)


def _match_quote_prefix(
    tail: str, quote_text: str | None, *, empty_body: bool, allow_bare: bool
) -> str | None:
    head = _QUOTE_HEAD_RE.match(tail)
    if head is None:
        return None
    after = tail[head.end() :]
    if quote_text:
        expected = f"\n{quote_text}\n\n"
        if after.startswith(expected):
            return tail[: head.end() + len(expected)]
        if (empty_body or allow_bare) and after == f"\n{quote_text}":
            return tail
        return None
    if after.startswith("\n\n\n"):
        return tail[: head.end() + 3]
    if after.startswith("\n\n"):
        return tail[: head.end() + 2]
    if (empty_body or allow_bare) and after == "":
        return tail
    return None


def _extract_speaker_label(prefix: str) -> str:
    stripped = prefix.rstrip("\n")
    if stripped.endswith(": "):
        return stripped[:-2]
    if stripped.endswith(":"):
        return stripped[:-1]
    return stripped


def _extract_forward_label(prefix: str) -> str:
    stripped = prefix.rstrip("\n")
    if stripped.startswith(attribution.FORWARD_LEAD):
        return stripped[len(attribution.FORWARD_LEAD) :]
    return ""


def _candidate_prefixes(
    dst_text: str,
    *,
    allow_speaker: bool,
    allow_forward: bool,
    allow_quote_fallback: bool,
    quote_text: str | None,
    require_edit: bool,
    empty_body: bool,
    allow_bare_split: bool,
) -> list[_PrefixCandidate]:
    bare_ok = empty_body or allow_bare_split
    author_candidates: list[_PrefixCandidate] = []
    if allow_speaker:
        if (match := _SPEAKER_PREFIX_RE.match(dst_text)) is not None:
            raw = match.group(0)
            author_candidates.append(
                _PrefixCandidate(
                    prefix=raw,
                    author_kind="speaker",
                    author_label=_extract_speaker_label(raw),
                )
            )
        elif (
            bare_ok
            and not require_edit
            and not allow_quote_fallback
            and _SPEAKER_BARE_RE.match(dst_text) is not None
        ):
            author_candidates.append(
                _PrefixCandidate(
                    prefix=dst_text,
                    author_kind="speaker",
                    author_label=_extract_speaker_label(dst_text),
                )
            )
    if allow_forward and not require_edit:
        if (match := _FORWARD_PREFIX_RE.match(dst_text)) is not None:
            raw = match.group(0)
            author_candidates.append(
                _PrefixCandidate(
                    prefix=raw,
                    author_kind="forward",
                    author_label=_extract_forward_label(raw),
                )
            )
        elif (
            bare_ok
            and not allow_quote_fallback
            and _FORWARD_BARE_RE.match(dst_text) is not None
        ):
            author_candidates.append(
                _PrefixCandidate(
                    prefix=dst_text,
                    author_kind="forward",
                    author_label=_extract_forward_label(dst_text),
                )
            )
    author_candidates.append(_PrefixCandidate(prefix=""))

    prefixes: list[_PrefixCandidate] = []
    for cand in author_candidates:
        tail = dst_text[len(cand.prefix) :]
        if require_edit:
            if tail.startswith(cdc.EDIT_PREFIX):
                prefixes.append(
                    _PrefixCandidate(
                        prefix=cand.prefix + cdc.EDIT_PREFIX,
                        author_kind=cand.author_kind,
                        author_label=cand.author_label,
                    )
                )
            elif bare_ok and tail == _EDIT_BARE:
                prefixes.append(
                    _PrefixCandidate(
                        prefix=cand.prefix + tail,
                        author_kind=cand.author_kind,
                        author_label=cand.author_label,
                    )
                )
            continue
        if allow_quote_fallback:
            quoted = _match_quote_prefix(
                tail, quote_text, empty_body=empty_body, allow_bare=allow_bare_split
            )
            if quoted is not None:
                prefixes.append(
                    _PrefixCandidate(
                        prefix=cand.prefix + quoted,
                        author_kind=cand.author_kind,
                        author_label=cand.author_label,
                        has_quote_fallback=True,
                    )
                )
        prefixes.append(cand)
    return prefixes


def _split_seam_is_whitespace(src_text: str, head_body: str, rest_text: str) -> bool:
    if len(head_body) + len(rest_text) > len(src_text):
        return False
    if not src_text.startswith(head_body) or not src_text.endswith(rest_text):
        return False
    seam = src_text[len(head_body) : len(src_text) - len(rest_text)]
    return seam == "" or seam.isspace()


def _match_text(
    src: Any,
    dst_text: str,
    *,
    rest_text: str | None,
    allow_speaker: bool,
    allow_forward: bool,
    allow_quote_fallback: bool,
    require_edit: bool,
) -> _TextMatch:
    src_norm = _normalize_newlines(getattr(src, "message", None))
    dst_norm = _normalize_newlines(dst_text)
    rest_norm = None if rest_text is None else _normalize_newlines(rest_text)
    header = getattr(src, "reply_to", None)
    quote_text = (
        _normalize_newlines(header.quote_text)
        if allow_quote_fallback
        and isinstance(header, types.MessageReplyHeader)
        and header.quote_text is not None
        else None
    )
    if (
        allow_quote_fallback
        and header is not None
        and getattr(header, "quote_rich", None)
    ):
        quote_text = quote_fallback.rich_excerpt(header.quote_rich)[0]
    prefixes = _candidate_prefixes(
        dst_norm,
        allow_speaker=allow_speaker or (allow_quote_fallback and not allow_forward),
        allow_forward=allow_forward,
        allow_quote_fallback=allow_quote_fallback,
        quote_text=quote_text,
        require_edit=require_edit,
        empty_body=(src_norm == "" and rest_norm is None),
        allow_bare_split=(rest_norm is not None),
    )
    for cand in prefixes:
        head_body = dst_norm[len(cand.prefix) :]
        shift = attribution.utf16_len(cand.prefix)
        if rest_norm is None:
            if head_body == src_norm:
                return _TextMatch(
                    ok=True,
                    prefix_utf16=shift,
                    author_kind=cand.author_kind,
                    author_label=cand.author_label,
                    has_quote_fallback=cand.has_quote_fallback,
                )
        elif _split_seam_is_whitespace(src_norm, head_body, rest_norm):
            return _TextMatch(
                ok=True,
                prefix_utf16=shift,
                head_body_utf16=attribution.utf16_len(head_body),
                rest_start_utf16=attribution.utf16_len(src_norm)
                - attribution.utf16_len(rest_norm),
                author_kind=cand.author_kind,
                author_label=cand.author_label,
                has_quote_fallback=cand.has_quote_fallback,
            )
    return _TextMatch(ok=False)


def _entity_key(entity: Any, *, shift: int = 0) -> EntityKey:
    raw = entity.to_dict() if callable(getattr(entity, "to_dict", None)) else {}
    name = str(raw.get("_") or type(entity).__name__)
    offset = int(getattr(entity, "offset", 0)) - shift
    length = int(getattr(entity, "length", 0))
    extras = tuple(
        sorted(
            (key, value)
            for key, value in raw.items()
            if key not in ("_", "offset", "length")
            and value is not None
            and value is not False
            and value != ""
        )
    )
    return (name, offset, length, extras)


def _format_entity_key(key: EntityKey) -> str:
    name, offset, length, extras = key
    if not extras:
        return f"{name}@{offset}:{length}"
    detail = ",".join(f"{k}={v}" for k, v in extras)
    return f"{name}@{offset}:{length}({detail})"


def _split_entities(
    entities: list[Any], head_end: int, rest_start: int
) -> tuple[list[Any], list[Any]]:
    head_entities: list[Any] = []
    rest_entities: list[Any] = []
    for entity in entities:
        stop = entity.offset + entity.length
        if entity.offset < head_end:
            clipped = copy(entity)
            clipped.length = min(stop, head_end) - entity.offset
            head_entities.append(clipped)
        if stop > rest_start:
            moved = copy(entity)
            moved.offset = max(entity.offset, rest_start) - rest_start
            moved.length = stop - rest_start - moved.offset
            rest_entities.append(moved)
    return head_entities, rest_entities


def _diff_entities(
    expected_entities: list[Any], actual_entities: list[Any], *, shift: int = 0
) -> tuple[list[str], list[str], list[str]]:
    src_counts = Counter(_entity_key(entity) for entity in expected_entities)
    dst_counts = Counter(
        _entity_key(entity, shift=shift)
        for entity in actual_entities
        if int(getattr(entity, "offset", 0)) + int(getattr(entity, "length", 0)) > shift
    )
    missing = src_counts - dst_counts
    extra = dst_counts - src_counts

    extra_spans = {(key[0], key[1], key[2]) for key in extra}
    hard_missing: list[str] = []
    degraded: Counter[str] = Counter()
    for key, count in sorted(missing.items()):
        policy = _ENTITY_POLICY_BY_NAME.get(key[0], fidelity.EntityPolicy.NATIVE)
        label = _DEGRADABLE_ENTITY_LABELS.get(policy)
        if label is not None and (key[0], key[1], key[2]) not in extra_spans:
            degraded[label] += count
        else:
            hard_missing.extend([_format_entity_key(key)] * count)

    hard_extra: list[str] = []
    for key, count in sorted(extra.items()):
        if key[0] in _AUTO_DETECTED_ENTITY_NAMES and key[1] >= 0:
            continue
        hard_extra.extend([_format_entity_key(key)] * count)

    degradation_reasons = [
        f"{label}({count})" for label, count in sorted(degraded.items())
    ]
    return hard_missing, hard_extra, degradation_reasons


def _media_matches(src_family: str, dst_family: str) -> bool:
    if src_family == dst_family:
        return True
    if src_family == "webpage" and dst_family == "none":
        return True
    return False


def _peer_id(peer: object) -> int | None:
    return attribution.peer_key(peer)[1]


def _reply_top_id(message: Any) -> int | None:
    header = getattr(message, "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return None
    return getattr(header, "reply_to_top_id", None)


def _check_reply_quote(
    *,
    leg_name: str,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    src_header: types.MessageReplyHeader,
    dst_header: types.MessageReplyHeader | None,
    dest_by_id: dict[int, Any],
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    src_quote = (
        None
        if src_header.quote_text is None
        else _normalize_newlines(src_header.quote_text)
    )
    dst_quote = (
        None
        if dst_header is None or dst_header.quote_text is None
        else _normalize_newlines(dst_header.quote_text)
    )
    if src_quote is None and dst_quote is not None:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": orig_dest_id,
                "field": "reply_quote",
                "source": None,
                "destination": dst_quote,
            }
        )
        return
    if src_quote is not None and dst_quote is None:
        parent_msg = (
            dest_by_id.get(_reply_msg_id(orig_dst))
            if dst_header is not None and dst_header.reply_to_peer_id is None
            else None
        )
        if parent_msg is not None and src_quote not in _normalize_newlines(
            getattr(parent_msg, "message", None)
        ):
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": "stale_quote_dropped",
                }
            )
        else:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_quote",
                    "source": src_quote,
                    "destination": None,
                }
            )
        return
    if (
        dst_header is not None
        and (src_quote is not None or src_header.quote_rich)
        and src_header.quote_offset != dst_header.quote_offset
    ):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": orig_dest_id,
                "field": "reply_quote_offset",
                "source": src_header.quote_offset,
                "destination": dst_header.quote_offset,
            }
        )
    if src_quote is None or dst_quote is None:
        return
    if src_quote != dst_quote:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": orig_dest_id,
                "field": "reply_quote",
                "source": src_quote,
                "destination": dst_quote,
            }
        )
        return
    hard_missing, hard_extra, entity_degs = _diff_entities(
        list(getattr(src_header, "quote_entities", None) or ()),
        list(getattr(dst_header, "quote_entities", None) or ()),
        shift=0,
    )
    if hard_missing or hard_extra:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": orig_dest_id,
                "field": "reply_quote_entities",
                "missing": hard_missing,
                "extra": hard_extra,
            }
        )
    for reason in entity_degs:
        expected_degradations.append(
            {"leg": leg_name, "source_id": src.id, "reason": reason}
        )


def _same_dest_peer(
    dst_header: types.MessageReplyHeader | None, dest_peer_id: int | None
) -> bool:
    dst_peer = getattr(dst_header, "reply_to_peer_id", None)
    return dst_peer is None or (
        dest_peer_id is not None and _peer_id(dst_peer) == dest_peer_id
    )


def _anchor_matches(
    actual: int | None, expected: int, reply_ctx: _ReplyContext
) -> bool:
    if actual is None:
        return False
    group = reply_ctx.anchor_groups.get(expected)
    return actual == expected or (group is not None and actual == min(group))


def _same_reply_parent(item: Any, lead: Any) -> bool:
    dst_header = getattr(item, "reply_to", None)
    lead_header = getattr(lead, "reply_to", None)
    if dst_header == lead_header:
        return True
    if not (
        isinstance(dst_header, types.MessageReplyHeader)
        and isinstance(lead_header, types.MessageReplyHeader)
    ):
        return False
    return (
        dst_header.reply_to_msg_id == lead_header.reply_to_msg_id
        and dst_header.reply_to_top_id == lead_header.reply_to_top_id
        and attribution.peer_key(dst_header.reply_to_peer_id)
        == attribution.peer_key(lead_header.reply_to_peer_id)
        and bool(dst_header.forum_topic) == bool(lead_header.forum_topic)
        and dst_header.quote_text in (None, lead_header.quote_text)
        and dst_header.quote_rich in (None, lead_header.quote_rich)
        and dst_header.reply_from in (None, lead_header.reply_from)
        and dst_header.reply_media in (None, lead_header.reply_media)
    )


def _check_in_leg_reply(
    *,
    leg_name: str,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    src_header: types.MessageReplyHeader,
    dst_header: types.MessageReplyHeader | None,
    expected_top: int | None,
    expected_top_is_anchor: bool,
    id_map: dict[Any, Any],
    dest_by_id: dict[int, Any],
    source_ids: set[int],
    complete_history: bool,
    reply_ctx: _ReplyContext,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> _ReplyOutcome:
    if getattr(src_header, "forum_topic", False) and src_header.reply_to_top_id is None:
        return _ReplyOutcome()
    actual_reply = _reply_msg_id(orig_dst)
    actual_top = _reply_top_id(orig_dst)
    parent_src_id = src_header.reply_to_msg_id
    dst_same_peer = _same_dest_peer(dst_header, reply_ctx.dest_peer_id)
    if (
        leg_name == "discussion"
        and src_header.reply_to_top_id is None
        and parent_src_id is not None
        and parent_src_id in reply_ctx.anchor_map
    ):
        expected_anchor = reply_ctx.anchor_map[parent_src_id]
        if (
            not _anchor_matches(actual_reply, expected_anchor, reply_ctx)
            or not dst_same_peer
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": expected_anchor,
                    "destination": actual_reply,
                }
            )
        else:
            _check_reply_quote(
                leg_name=leg_name,
                src=src,
                orig_dest_id=orig_dest_id,
                orig_dst=orig_dst,
                src_header=src_header,
                dst_header=dst_header,
                dest_by_id=dest_by_id,
                mismatches=mismatches,
                expected_degradations=expected_degradations,
            )
        return _ReplyOutcome()

    mapped_parent = id_map.get(parent_src_id) if parent_src_id is not None else None
    if mapped_parent is not None and mapped_parent < orig_dest_id:
        if actual_reply != mapped_parent or not dst_same_peer:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": mapped_parent,
                    "destination": actual_reply,
                }
            )
        else:
            top_ok = (
                _anchor_matches(actual_top, expected_top, reply_ctx)
                if expected_top is not None and expected_top_is_anchor
                else actual_top == expected_top
            )
            if expected_top is not None and not top_ok:
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": orig_dest_id,
                        "field": "reply_to_top_id",
                        "source": expected_top,
                        "destination": actual_top,
                    }
                )
            _check_reply_quote(
                leg_name=leg_name,
                src=src,
                orig_dest_id=orig_dest_id,
                orig_dst=orig_dst,
                src_header=src_header,
                dst_header=dst_header,
                dest_by_id=dest_by_id,
                mismatches=mismatches,
                expected_degradations=expected_degradations,
            )
        return _ReplyOutcome()

    parent_missing = (
        complete_history
        and parent_src_id
        and parent_src_id not in source_ids
        and parent_src_id not in id_map
    )
    if leg_name == "discussion" and expected_top is not None and expected_top_is_anchor:
        if (
            not _anchor_matches(actual_reply, expected_top, reply_ctx)
            or not dst_same_peer
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": expected_top,
                    "destination": actual_reply,
                }
            )
        if parent_missing:
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "parent_id": parent_src_id,
                    "reason": "reply_parent_unavailable",
                }
            )
        return _ReplyOutcome()

    if parent_missing and not getattr(src_header, "forum_topic", False):
        if actual_reply:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": None,
                    "destination": actual_reply,
                }
            )
        expected_degradations.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "parent_id": parent_src_id,
                "reason": "reply_parent_unavailable",
            }
        )
    return _ReplyOutcome()


def _check_cross_leg_reply(
    *,
    leg_name: str,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    src_header: types.MessageReplyHeader,
    dst_header: types.MessageReplyHeader | None,
    expected_top: int | None,
    expected_top_is_anchor: bool,
    dest_by_id: dict[int, Any],
    reply_ctx: _ReplyContext,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> _ReplyOutcome:
    actual_reply = _reply_msg_id(orig_dst)
    actual_top = _reply_top_id(orig_dst)
    parent_src_id = src_header.reply_to_msg_id
    if leg_name == "discussion":
        dst_post_id = (
            reply_ctx.other_id_map.get(parent_src_id)
            if parent_src_id is not None
            else None
        )
        expected_anchor = (
            reply_ctx.dest_post_to_anchor.get(dst_post_id)
            if dst_post_id is not None
            else None
        )
        if expected_anchor is None:
            return _ReplyOutcome()
        if not _anchor_matches(
            actual_reply, expected_anchor, reply_ctx
        ) or not _same_dest_peer(dst_header, reply_ctx.dest_peer_id):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": expected_anchor,
                    "destination": actual_reply,
                }
            )
            return _ReplyOutcome()
        if expected_top is not None and not _anchor_matches(
            expected_top, expected_anchor, reply_ctx
        ):
            top_ok = (
                _anchor_matches(actual_top, expected_top, reply_ctx)
                if expected_top_is_anchor
                else actual_top == expected_top
            )
            if actual_top is None:
                expected_degradations.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "reason": "cross_thread_top_id_dropped",
                    }
                )
            elif not top_ok:
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": orig_dest_id,
                        "field": "reply_to_top_id",
                        "source": expected_top,
                        "destination": actual_top,
                    }
                )
    else:
        expected_comment = (
            reply_ctx.other_id_map.get(parent_src_id)
            if parent_src_id is not None
            else None
        )
        if expected_comment is None or reply_ctx.other_dest_peer_id is None:
            return _ReplyOutcome()
        dst_peer = getattr(dst_header, "reply_to_peer_id", None)
        if (
            actual_reply != expected_comment
            or _peer_id(dst_peer) != reply_ctx.other_dest_peer_id
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": {
                        "peer_id": reply_ctx.other_dest_peer_id,
                        "msg_id": expected_comment,
                    },
                    "destination": {
                        "peer_id": _peer_id(dst_peer),
                        "msg_id": actual_reply,
                    },
                }
            )
            return _ReplyOutcome()
    _check_reply_quote(
        leg_name=leg_name,
        src=src,
        orig_dest_id=orig_dest_id,
        orig_dst=orig_dst,
        src_header=src_header,
        dst_header=dst_header,
        dest_by_id=dest_by_id,
        mismatches=mismatches,
        expected_degradations=expected_degradations,
    )
    return _ReplyOutcome()


def _story_target(header):
    return {
        "story_id": header.story_id,
        "story_peer": attribution.peer_key(header.peer),
    }


def _parent_photo_match(src_header, dst_header, reply_ctx, dest_by_id):
    peer = src_header.reply_to_peer_id
    if (
        not isinstance(peer, types.PeerChannel)
        or peer.channel_id != reply_ctx.other_source_peer_id
        or not src_header.reply_to_msg_id
        or not isinstance(src_header.reply_media, types.MessageMediaPhoto)
        or dst_header is None
        or dst_header.reply_to_peer_id is not None
        or dst_header.reply_media is not None
    ):
        return None
    post = reply_ctx.other_id_map.get(src_header.reply_to_msg_id)
    parent_id = dst_header.reply_to_msg_id
    if (
        not post
        or not parent_id
        or reply_ctx.dest_post_to_anchor.get(post) != parent_id
    ):
        return None
    media = getattr(dest_by_id.get(parent_id), "media", None)
    if not isinstance(media, types.MessageMediaPhoto):
        return None
    a, b = src_header.reply_media.photo, media.photo
    if not isinstance(a, types.Photo) or not isinstance(b, types.Photo):
        return None
    left = media_extract.best_photo_size(a)
    right = media_extract.best_photo_size(b)
    if (
        a.id
        and a.id == b.id
        and a.dc_id == b.dc_id
        and left is not None
        and right is not None
        and left.type == right.type
        and _photo_dims(a)
        and _photo_dims(a) == _photo_dims(b)
        and media_extract.photo_best_byte_size(a)
        == media_extract.photo_best_byte_size(b)
    ):
        return {"match": "same_object", "dest_id": parent_id}
    return None


def _check_reply_preview(
    src_header,
    dst_header,
    leg,
    source_id,
    dest_id,
    mismatches,
    degradations,
    reply_ctx,
    dest_by_id,
):
    native = (
        dst_header is not None
        and not topics.placement_only(dst_header)
        and (
            src_header.reply_to_peer_id is None
            or dst_header.reply_to_peer_id is not None
        )
    )
    for key in ("reply_from", "reply_media"):
        original = getattr(src_header, key, None)
        copied = getattr(dst_header, key, None)
        if original is not None and not native:
            detail: dict[str, Any] = {
                "leg": leg,
                "source_id": source_id,
                "reason": f"{key}_dropped",
                "kind": type(original).__name__,
            }
            if leg == "discussion" and key == "reply_media":
                parent = _parent_photo_match(
                    src_header, dst_header, reply_ctx, dest_by_id
                )
                if parent:
                    detail["parent_photo"] = parent
            degradations.append(detail)
            continue
        left = _structured_content(original.to_dict()) if original is not None else None
        right = _structured_content(copied.to_dict()) if copied is not None else None
        if left != right:
            mismatches.append(
                {"leg": leg, "source_id": source_id, "dest_id": dest_id, "field": key}
            )


def _check_foreign_reply(
    *,
    leg_name: str,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    src_header: types.MessageReplyHeader,
    dst_header: types.MessageReplyHeader | None,
    expected_top: int | None,
    expected_top_is_anchor: bool,
    dest_by_id: dict[int, Any],
    reply_ctx: _ReplyContext,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> _ReplyOutcome:
    actual_reply = _reply_msg_id(orig_dst)
    actual_top = _reply_top_id(orig_dst)
    src_peer = src_header.reply_to_peer_id
    dst_peer = getattr(dst_header, "reply_to_peer_id", None)
    forum_placement = bool(
        src_header.forum_topic
        and src_peer is None
        and src_header.reply_to_top_id is None
    )
    embedded = (
        dst_header is not None
        and dst_header.reply_media is not None
        and (forum_placement or src_header.reply_to_msg_id is None)
    )
    if dst_peer is not None or embedded:
        wrong_parent = (
            not getattr(dst_header, "forum_topic", False) or actual_top is not None
            if forum_placement
            else actual_reply != src_header.reply_to_msg_id
        )
        if (
            attribution.peer_key(dst_peer) != attribution.peer_key(src_peer)
            or wrong_parent
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": {
                        "peer": attribution.peer_key(src_peer),
                        "msg_id": src_header.reply_to_msg_id,
                    },
                    "destination": {
                        "peer": attribution.peer_key(dst_peer),
                        "msg_id": actual_reply,
                    },
                }
            )
        else:
            top_ok = (
                _anchor_matches(actual_top, expected_top, reply_ctx)
                if expected_top is not None and expected_top_is_anchor
                else actual_top == expected_top
            )
            if expected_top is not None and not top_ok:
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": orig_dest_id,
                        "field": "reply_to_top_id",
                        "source": expected_top,
                        "destination": actual_top,
                    }
                )
            _check_reply_quote(
                leg_name=leg_name,
                src=src,
                orig_dest_id=orig_dest_id,
                orig_dst=orig_dst,
                src_header=src_header,
                dst_header=dst_header,
                dest_by_id=dest_by_id,
                mismatches=mismatches,
                expected_degradations=expected_degradations,
            )
        return _ReplyOutcome(foreign_native_matched=True)

    placement_ok = (
        _anchor_matches(actual_reply, expected_top, reply_ctx)
        if expected_top is not None and expected_top_is_anchor
        else actual_reply == expected_top
    )
    if leg_name == "discussion" and expected_top is not None and not placement_ok:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": orig_dest_id,
                "field": "reply_to",
                "source": expected_top,
                "destination": actual_reply,
            }
        )
    return _ReplyOutcome(foreign_fallback_required=True)


def _check_reply_tree(
    *,
    leg_name: str,
    source_kind: str,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    id_map: dict[Any, Any],
    dest_by_id: dict[int, Any],
    source_ids: set[int],
    complete_history: bool,
    reply_ctx: _ReplyContext,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> _ReplyOutcome:
    is_forum = source_kind == "forum" and leg_name == "posts"
    if is_forum:
        src_topic = topics.topic_id_of(src)
        dst_topic = topics.topic_id_of(orig_dst)
        expected_topic = (
            topics.GENERAL_TOPIC_ID
            if src_topic == topics.GENERAL_TOPIC_ID
            else reply_ctx.topic_map.get(src_topic)
        )
        if expected_topic is None or dst_topic != expected_topic:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "topic",
                    "source": expected_topic,
                    "destination": dst_topic,
                }
            )

    src_header = getattr(src, "reply_to", None)
    dst_header = getattr(orig_dst, "reply_to", None)
    dst_reply_header = (
        dst_header if isinstance(dst_header, types.MessageReplyHeader) else None
    )
    actual_reply = _reply_msg_id(orig_dst)

    if src_header is None:
        if dst_header is not None:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": None,
                    "destination": actual_reply,
                }
            )
        return _ReplyOutcome()

    is_flattened = isinstance(src_header, types.MessageReplyStoryHeader) or (
        isinstance(src_header, types.MessageReplyHeader)
        and (
            src_header.reply_to_scheduled
            or getattr(src_header, "reply_to_ephemeral", False)
        )
    )
    if is_flattened:
        if isinstance(src_header, types.MessageReplyStoryHeader):
            if (
                isinstance(dst_header, types.MessageReplyStoryHeader)
                and src_header == dst_header
            ):
                return _ReplyOutcome()
            detail = _story_target(src_header)
        else:
            detail = {
                "ephemeral": bool(getattr(src_header, "reply_to_ephemeral", False))
            }
        if dst_header is None or (is_forum and topics.placement_only(dst_header)):
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": "reply_flattened",
                    **detail,
                }
            )
        else:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "reply_to",
                    "source": detail,
                    "destination": _story_target(dst_header)
                    if isinstance(dst_header, types.MessageReplyStoryHeader)
                    else actual_reply,
                }
            )
        return _ReplyOutcome()

    if not isinstance(src_header, types.MessageReplyHeader):
        return _ReplyOutcome()

    _check_reply_preview(
        src_header,
        dst_reply_header,
        leg_name,
        src.id,
        orig_dest_id,
        mismatches,
        expected_degradations,
        reply_ctx,
        dest_by_id,
    )
    for key in ("todo_item_id", "poll_option", "quote_rich"):
        original = getattr(src_header, key, None)
        copied = getattr(dst_reply_header, key, None)
        if original == copied:
            continue
        if key != "quote_rich" and copied is None:
            expected_degradations.append(
                {"leg": leg_name, "source_id": src.id, "reason": f"{key}_dropped"}
            )
        else:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": key,
                }
            )

    expected_top: int | None = None
    expected_top_is_anchor = False
    if leg_name == "discussion" and src_header.reply_to_top_id is not None:
        anchor_top = reply_ctx.anchor_map.get(src_header.reply_to_top_id)
        if anchor_top is not None:
            expected_top = anchor_top
            expected_top_is_anchor = True
        else:
            expected_top = id_map.get(src_header.reply_to_top_id)
    elif is_forum and src_header.forum_topic and src_header.reply_to_top_id is not None:
        expected_top = reply_ctx.topic_map.get(src_header.reply_to_top_id)

    src_peer = src_header.reply_to_peer_id
    src_peer_id = _peer_id(src_peer)
    detached_topic = (
        is_forum
        and src_header.forum_topic
        and src_header.reply_to_top_id is None
        and src_peer is None
        and not topics.placement_only(src_header)
    )
    if (
        not detached_topic
        and src_header.reply_to_msg_id is not None
        and (
            src_peer is None
            or (
                reply_ctx.source_peer_id is not None
                and src_peer_id == reply_ctx.source_peer_id
            )
        )
    ):
        return _check_in_leg_reply(
            leg_name=leg_name,
            src=src,
            orig_dest_id=orig_dest_id,
            orig_dst=orig_dst,
            src_header=src_header,
            dst_header=dst_reply_header,
            expected_top=expected_top,
            expected_top_is_anchor=expected_top_is_anchor,
            id_map=id_map,
            dest_by_id=dest_by_id,
            source_ids=source_ids,
            complete_history=complete_history,
            reply_ctx=reply_ctx,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
        )
    if (
        src_header.reply_to_msg_id is not None
        and reply_ctx.other_source_peer_id is not None
        and src_peer_id == reply_ctx.other_source_peer_id
    ):
        return _check_cross_leg_reply(
            leg_name=leg_name,
            src=src,
            orig_dest_id=orig_dest_id,
            orig_dst=orig_dst,
            src_header=src_header,
            dst_header=dst_reply_header,
            expected_top=expected_top,
            expected_top_is_anchor=expected_top_is_anchor,
            dest_by_id=dest_by_id,
            reply_ctx=reply_ctx,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
        )
    return _check_foreign_reply(
        leg_name=leg_name,
        src=src,
        orig_dest_id=orig_dest_id,
        orig_dst=orig_dst,
        src_header=src_header,
        dst_header=dst_reply_header,
        expected_top=expected_top,
        expected_top_is_anchor=expected_top_is_anchor,
        dest_by_id=dest_by_id,
        reply_ctx=reply_ctx,
        mismatches=mismatches,
        expected_degradations=expected_degradations,
    )


def _has_edit_prefix(message: Any, *, allow_speaker: bool) -> bool:
    text = _normalize_newlines(getattr(message, "message", None))
    if text.startswith(cdc.EDIT_PREFIX) or text == _EDIT_BARE:
        return True
    if allow_speaker and (match := _SPEAKER_PREFIX_RE.match(text)) is not None:
        tail = text[match.end() :]
        return tail.startswith(cdc.EDIT_PREFIX) or tail == _EDIT_BARE
    return False


def _content_fingerprint(message: Any) -> tuple[Any, ...] | None:
    family = _media_family(getattr(message, "media", None))
    text = _normalize_newlines(getattr(message, "message", None))
    entities = tuple(
        sorted(
            _entity_key(entity)
            for entity in (getattr(message, "entities", None) or ())
            if type(entity).__name__ not in _AUTO_DETECTED_ENTITY_NAMES
        )
    )
    if text:
        return (family, text, entities)
    media = getattr(message, "media", None)
    for attr in ("photo", "document"):
        carried = getattr(media, attr, None)
        carried_id = getattr(carried, "id", None)
        if carried is not None and carried_id is not None:
            return (family, attr, carried_id)
    return None


def _closest_id(candidates: list[int], target: int) -> int:
    earlier = [item for item in candidates if item < target]
    if earlier:
        return max(earlier)
    return min(candidates, key=lambda item: abs(item - target))


def _collect_eligible(
    *,
    leg_name: str,
    source_messages: list[Any],
    dest_by_id: dict[int, Any],
    id_map: dict[Any, Any],
    cursor: int,
    skip_autoforward_from: int | None,
    missing: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> list[tuple[Any, int, Any]]:
    eligible: list[tuple[Any, int, Any]] = []
    for src in sorted(source_messages, key=lambda msg: msg.id):
        if src.id > cursor or getattr(src, "action", None) is not None:
            continue
        if (
            skip_autoforward_from is not None
            and discussion.autoforward_post_id(src, skip_autoforward_from) is not None
        ):
            continue
        if (unsupported := fidelity.unsupported_kind(src)) is not None:
            expected_degradations.append(
                {"leg": leg_name, "source_id": src.id, "reason": unsupported}
            )
            continue
        dest_id = id_map.get(src.id)
        if dest_id is None:
            missing.append({"leg": leg_name, "source_id": src.id, "reason": "unmapped"})
            continue
        if (dst := dest_by_id.get(dest_id)) is None:
            missing.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": dest_id,
                    "reason": "missing_in_destination",
                }
            )
            continue
        eligible.append((src, dest_id, dst))
    return eligible


def _resolve_target(
    *,
    leg_name: str,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    dest_by_id: dict[int, Any],
    caption_rest_map: dict[Any, Any],
    edit_map: dict[Any, Any],
    missing: list[dict[str, Any]],
    mismatches: list[dict[str, Any]],
) -> _TargetView | None:
    edit_id = edit_map.get(src.id)
    if edit_id is not None:
        edit_dst = dest_by_id.get(edit_id)
        if edit_dst is None:
            missing.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": edit_id,
                    "reason": "missing_edit_reply",
                }
            )
            return None
        if edit_id <= orig_dest_id:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": edit_id,
                    "field": "order",
                    "previous_source_id": src.id,
                    "previous_dest_id": orig_dest_id,
                }
            )
        if (edit_reply := _reply_msg_id(edit_dst)) != orig_dest_id:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": edit_id,
                    "field": "reply_to",
                    "source": orig_dest_id,
                    "destination": edit_reply,
                }
            )
        target_dest_id, target_dst, is_edit = edit_id, edit_dst, True
    else:
        target_dest_id, target_dst, is_edit = orig_dest_id, orig_dst, False

    raw_rest_id = caption_rest_map.get(src.id)
    rest_id = (
        raw_rest_id
        if raw_rest_id is not None and (not is_edit or raw_rest_id > target_dest_id)
        else None
    )
    rest_msg = None
    if rest_id is not None:
        rest_msg = dest_by_id.get(rest_id)
        if rest_msg is None:
            missing.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": rest_id,
                    "reason": "missing_caption_rest",
                }
            )
        elif rest_id <= target_dest_id:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": rest_id,
                    "field": "order",
                    "previous_source_id": src.id,
                    "previous_dest_id": target_dest_id,
                }
            )
    return _TargetView(
        dest_id=target_dest_id,
        dst=target_dst,
        is_edit=is_edit,
        rest_id=rest_id,
        rest_msg=rest_msg,
    )


def _button_key(button: Any) -> Any:
    to_dict = getattr(button, "to_dict", None)
    return to_dict() if callable(to_dict) else repr(button)


def _is_url_inline_button(button: Any) -> bool:
    return isinstance(button, types.KeyboardInlineButton) and isinstance(
        getattr(button, "type", None), types.InlineButtonTypeUrl
    )


def _markup_flags(markup: Any) -> dict[str, Any]:
    return {
        key: getattr(markup, key, None)
        for key in (
            "resize",
            "single_use",
            "selective",
            "persistent",
            "placeholder",
            "force_reply",
        )
        if hasattr(markup, key)
    }


def _match_button_rows_subsequence(
    src_rows: list[list[Any]], dst_rows: list[list[Any]]
) -> list[Any] | None:
    dropped: list[Any] = []
    dst_idx = 0
    for src_row in src_rows:
        if dst_idx < len(dst_rows):
            dst_row = dst_rows[dst_idx]
            sub_idx = 0
            row_dropped: list[Any] = []
            for button in src_row:
                if sub_idx < len(dst_row) and _button_key(button) == _button_key(
                    dst_row[sub_idx]
                ):
                    sub_idx += 1
                else:
                    row_dropped.append(button)
            if sub_idx == len(dst_row):
                dropped.extend(row_dropped)
                dst_idx += 1
                continue
        dropped.extend(src_row)
    if dst_idx != len(dst_rows):
        return None
    return dropped


def _check_buttons(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    src_markup = getattr(src, "reply_markup", None)
    dst_markup = getattr(target.dst, "reply_markup", None)
    if src_markup is None and dst_markup is None:
        return
    if src_markup is None and dst_markup is not None:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "reply_markup",
                "reason": "unexpected_reply_markup",
                "destination": type(dst_markup).__name__,
            }
        )
        return
    if src_markup is not None and dst_markup is None:
        buttons = fidelity.dropped_buttons(src)
        reason = (
            f"bot_buttons_dropped({len(buttons)})"
            if buttons is not None
            else f"reply_markup_dropped({type(src_markup).__name__})"
        )
        expected_degradations.append(
            {"leg": leg_name, "source_id": src.id, "reason": reason}
        )
        return
    if type(src_markup) is not type(dst_markup):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "reply_markup",
                "reason": "markup_type_mismatch",
                "source": type(src_markup).__name__,
                "destination": type(dst_markup).__name__,
            }
        )
        return
    src_raw_rows = getattr(src_markup, "rows", None)
    dst_raw_rows = getattr(dst_markup, "rows", None)
    if src_raw_rows is None and dst_raw_rows is None:
        if _button_key(src_markup) != _button_key(dst_markup):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "reply_markup",
                    "reason": "markup_flags_mismatch",
                }
            )
        return
    src_rows = [list(getattr(row, "buttons", None) or ()) for row in src_raw_rows or ()]
    dst_rows = [list(getattr(row, "buttons", None) or ()) for row in dst_raw_rows or ()]
    if _markup_flags(src_markup) != _markup_flags(dst_markup):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "reply_markup",
                "reason": "markup_flags_mismatch",
            }
        )
        return
    src_keys = [[_button_key(b) for b in row] for row in src_rows]
    dst_keys = [[_button_key(b) for b in row] for row in dst_rows]
    if src_keys == dst_keys:
        return
    dropped = _match_button_rows_subsequence(src_rows, dst_rows)
    if (
        dropped is not None
        and dropped
        and isinstance(src_markup, types.ReplyInlineMarkup)
        and not any(_is_url_inline_button(btn) for btn in dropped)
    ):
        expected_degradations.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "reason": f"bot_buttons_dropped({len(dropped)})",
            }
        )
        return
    mismatches.append(
        {
            "leg": leg_name,
            "source_id": src.id,
            "dest_id": target.dest_id,
            "field": "reply_markup",
            "reason": "buttons_mismatch",
        }
    )


def _photo_dims(photo: object) -> tuple[int, int] | None:
    if not isinstance(photo, types.Photo):
        return None
    best = media_extract.best_photo_size(photo)
    if best is None:
        return None
    w = int(getattr(best, "w", 0) or 0)
    h = int(getattr(best, "h", 0) or 0)
    return (w, h) if w > 0 and h > 0 else None


def _doc_attr_profile(doc: types.Document) -> dict[str, Any]:
    attrs = list(getattr(doc, "attributes", None) or ())
    profile: dict[str, Any] = {
        "filename": None,
        "video": None,
        "video_duration": None,
        "audio": None,
        "audio_duration": None,
        "animated": False,
        "sticker": None,
        "image_size": None,
        "custom_emoji": None,
    }
    for attr in attrs:
        if isinstance(attr, types.DocumentAttributeFilename):
            if attr.file_name:
                profile["filename"] = attr.file_name
        elif isinstance(attr, types.DocumentAttributeVideo):
            profile["video"] = (
                bool(getattr(attr, "round_message", False)),
                int(getattr(attr, "w", 0) or 0),
                int(getattr(attr, "h", 0) or 0),
                bool(getattr(attr, "nosound", False)),
            )
            profile["video_duration"] = float(getattr(attr, "duration", 0) or 0)
        elif isinstance(attr, types.DocumentAttributeAudio):
            profile["audio"] = (
                bool(getattr(attr, "voice", False)),
                getattr(attr, "title", None) or "",
                getattr(attr, "performer", None) or "",
            )
            profile["audio_duration"] = float(getattr(attr, "duration", 0) or 0)
        elif isinstance(attr, types.DocumentAttributeAnimated):
            profile["animated"] = True
        elif isinstance(attr, types.DocumentAttributeSticker):
            profile["sticker"] = (
                getattr(attr, "alt", None) or "",
                bool(getattr(attr, "mask", False)),
            )
        elif isinstance(attr, types.DocumentAttributeImageSize):
            profile["image_size"] = (
                int(getattr(attr, "w", 0) or 0),
                int(getattr(attr, "h", 0) or 0),
            )
        elif isinstance(attr, types.DocumentAttributeCustomEmoji):
            profile["custom_emoji"] = getattr(attr, "alt", None) or ""
    return profile


def _doc_attr_diffs(src_doc: types.Document, dst_doc: types.Document) -> list[str]:
    before = _doc_attr_profile(src_doc)
    after = _doc_attr_profile(dst_doc)
    changed: list[str] = []
    if before["filename"] is not None and before["filename"] != after["filename"]:
        changed.append("filename")
    for key in ("video", "audio", "animated", "sticker", "image_size", "custom_emoji"):
        if before[key] != after[key]:
            changed.append(key)
    if (
        before["video_duration"] is not None
        and after["video_duration"] is not None
        and abs(before["video_duration"] - after["video_duration"]) > 1.0
    ):
        changed.append("video_duration")
    if (
        before["audio_duration"] is not None
        and after["audio_duration"] is not None
        and abs(before["audio_duration"] - after["audio_duration"]) > 1.0
    ):
        changed.append("audio_duration")
    return changed


def _geo_matches(src_geo: object, dst_geo: object) -> bool:
    if not isinstance(src_geo, types.GeoPoint) or not isinstance(
        dst_geo, types.GeoPoint
    ):
        return type(src_geo) is type(dst_geo)
    if not math.isclose(src_geo.lat, dst_geo.lat, abs_tol=1e-5):
        return False
    if not math.isclose(src_geo.long, dst_geo.long, abs_tol=1e-5):
        return False
    src_acc = getattr(src_geo, "accuracy_radius", None)
    dst_acc = getattr(dst_geo, "accuracy_radius", None)
    if src_acc is not None and dst_acc != src_acc:
        return False
    return True


def _normalize_phone(phone: str | None) -> str:
    raw = (phone or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    return digits or raw


def _album_identity(item):
    media = getattr(item, "media", None)
    file = getattr(media, "photo", None) or getattr(media, "document", None)
    if isinstance(file, (types.Photo, types.Document)):
        return type(file).__name__, file.id
    return None


def _album_reordered(items):
    for key in (_album_identity, _album_item_key):
        before = [key(src) for src, _ in items]
        after = [key(dst) for _, dst in items]
        if before == after:
            continue
        left, right = Counter(before), Counter(after)
        if left == right:
            return True
        if key is _album_identity:
            unique = {k for k in left if k is not None and left[k] == right[k] == 1}
            if [k for k in before if k in unique] != [k for k in after if k in unique]:
                return True
    return False


def _album_item_key(message: Any) -> tuple[Any, ...]:
    media = getattr(message, "media", None)
    family = _media_family(media)
    spoiler = bool(getattr(media, "spoiler", False))
    if isinstance(media, types.MessageMediaPhoto):
        dims = _photo_dims(getattr(media, "photo", None))
        return (family, dims, spoiler)
    if isinstance(media, types.MessageMediaDocument):
        doc = getattr(media, "document", None)
        if isinstance(doc, types.Document):
            profile = _doc_attr_profile(doc)
            return (
                family,
                (getattr(doc, "mime_type", None) or "").lower(),
                getattr(doc, "size", None),
                profile["filename"],
                profile["video"],
                profile["audio"],
                profile["animated"],
                profile["sticker"],
                profile["image_size"],
                spoiler,
            )
    return (family, spoiler)


def _check_photo_media(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    src_media: types.MessageMediaPhoto,
    dst_media: types.MessageMediaPhoto,
    mismatches: list[dict[str, Any]],
) -> None:
    if bool(getattr(src_media, "live_photo", False)) != bool(
        getattr(dst_media, "live_photo", False)
    ):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "live_photo_mismatch",
            }
        )
    if bool(getattr(src_media, "video", None)) != bool(
        getattr(dst_media, "video", None)
    ):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "live_photo_video_mismatch",
            }
        )
    src_photo = getattr(src_media, "photo", None)
    dst_photo = getattr(dst_media, "photo", None)
    if isinstance(src_photo, types.Photo) != isinstance(dst_photo, types.Photo):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "photo_missing",
            }
        )
        return
    if not (isinstance(src_photo, types.Photo) and isinstance(dst_photo, types.Photo)):
        return
    src_dims = _photo_dims(src_photo)
    dst_dims = _photo_dims(dst_photo)
    if (src_dims is None) != (dst_dims is None):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "photo_sizes_missing",
            }
        )
    elif src_dims is not None and dst_dims is not None and src_dims != dst_dims:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "photo_dimensions",
                "source": list(src_dims),
                "destination": list(dst_dims),
            }
        )
    if bool(getattr(src_photo, "video_sizes", None)) != bool(
        getattr(dst_photo, "video_sizes", None)
    ):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "photo_video_sizes",
            }
        )


def _check_document_media(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    src_media: types.MessageMediaDocument,
    dst_media: types.MessageMediaDocument,
    mismatches: list[dict[str, Any]],
) -> None:
    src_cover = getattr(src_media, "video_cover", None)
    dst_cover = getattr(dst_media, "video_cover", None)
    if isinstance(src_cover, types.Photo) and isinstance(dst_cover, types.Photo):
        src_c_dims = _photo_dims(src_cover)
        dst_c_dims = _photo_dims(dst_cover)
        if (
            src_c_dims is not None
            and dst_c_dims is not None
            and src_c_dims != dst_c_dims
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "video_cover",
                    "source": list(src_c_dims),
                    "destination": list(dst_c_dims),
                }
            )
    src_doc = getattr(src_media, "document", None)
    dst_doc = getattr(dst_media, "document", None)
    if isinstance(src_doc, types.Document) != isinstance(dst_doc, types.Document):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "media_content",
                "reason": "document_missing",
            }
        )
        return
    if not (
        isinstance(src_doc, types.Document) and isinstance(dst_doc, types.Document)
    ):
        return
    if (getattr(src_doc, "mime_type", None) or "").lower() != (
        getattr(dst_doc, "mime_type", None) or ""
    ).lower():
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "document_mime_type",
                "source": getattr(src_doc, "mime_type", None),
                "destination": getattr(dst_doc, "mime_type", None),
            }
        )
    if getattr(src_doc, "size", None) != getattr(dst_doc, "size", None):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "document_size",
                "source": getattr(src_doc, "size", None),
                "destination": getattr(dst_doc, "size", None),
            }
        )
    attr_diffs = _doc_attr_diffs(src_doc, dst_doc)
    flag_diffs = [
        flag
        for flag in ("video", "round", "voice")
        if bool(getattr(src_media, flag, False))
        != bool(getattr(dst_media, flag, False))
    ]
    if attr_diffs or flag_diffs:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "document_attributes",
                "changed": sorted(set(attr_diffs + flag_diffs)),
            }
        )
    if (
        reupload.document_thumb(src_doc) is not None
        and reupload.document_thumb(dst_doc) is None
    ):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "document_thumb",
                "reason": "document_thumb_missing",
            }
        )


def _interactive_state(info):
    if info["_"] == "MessageMediaInvoice":
        info.pop("receipt_msg_id", None)
    if info["_"] != "MessageMediaPoll":
        return None
    for key in ("id", "hash", "creator"):
        info["poll"].pop(key, None)
    results = info["results"]
    counts = [
        results.pop(k, None)
        for k in (
            "total_voters",
            "recent_voters",
            "has_unread_votes",
            "can_view_stats",
            "min",
        )
    ]
    answers = results.pop("results", None) or []
    results["correct"] = sorted(a["option"] for a in answers if a.get("correct"))
    return counts, answers


def _structured_content(value):
    if isinstance(value, list):
        return [_structured_content(v) for v in value]
    if not isinstance(value, dict):
        return value
    return {
        k: _structured_content(v)
        for k, v in value.items()
        if k not in {"access_hash", "file_reference", "dc_id"}
    }


def _compare_story_details(src, dst, left, right, leg, source_id, degradations):
    for info in (left, right):
        info["via_mention"] = bool(info.get("via_mention"))
    if any(
        m.story is not None
        and (isinstance(m.story, types.StoryItemDeleted) or m.story.id != m.id)
        for m in (src, dst)
    ):
        return
    if not all(isinstance(m.story, types.StoryItem) for m in (src, dst)):
        left.pop("story", None)
        right.pop("story", None)
        degradations.append(
            {"leg": leg, "source_id": source_id, "reason": "story_details_unchecked"}
        )


def _check_inline_media(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    src_media: Any,
    dst_media: Any,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    if isinstance(
        src_media, (types.MessageMediaGeo, types.MessageMediaGeoLive)
    ) and isinstance(dst_media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        if not _geo_matches(
            getattr(src_media, "geo", None), getattr(dst_media, "geo", None)
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "media_content",
                    "reason": "geo_mismatch",
                }
            )
        elif isinstance(src_media, types.MessageMediaGeoLive) and isinstance(
            dst_media, types.MessageMediaGeo
        ):
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": "geo_live_downgraded",
                    "dropped": fidelity.dropped_geolive_metadata(src_media),
                }
            )
        return

    if isinstance(src_media, types.MessageMediaVenue) and isinstance(
        dst_media, types.MessageMediaVenue
    ):
        fields_ok = all(
            (getattr(src_media, key, None) or "")
            == (getattr(dst_media, key, None) or "")
            for key in ("title", "address", "provider", "venue_id", "venue_type")
        )
        if not fields_ok or not _geo_matches(src_media.geo, dst_media.geo):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "media_content",
                    "reason": "venue_mismatch",
                }
            )
        return

    if isinstance(src_media, types.MessageMediaContact) and isinstance(
        dst_media, types.MessageMediaContact
    ):
        contact_ok = _normalize_phone(src_media.phone_number) == _normalize_phone(
            dst_media.phone_number
        ) and all(
            (getattr(src_media, key, None) or "")
            == (getattr(dst_media, key, None) or "")
            for key in ("first_name", "last_name", "vcard")
        )
        if not contact_ok:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "media_content",
                    "reason": "contact_mismatch",
                }
            )
        return

    if isinstance(src_media, types.MessageMediaDice) and isinstance(
        dst_media, types.MessageMediaDice
    ):
        if src_media.emoticon != dst_media.emoticon:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "media_content",
                    "reason": "dice_emoticon_mismatch",
                    "source": src_media.emoticon,
                    "destination": dst_media.emoticon,
                }
            )
        elif src_media.value != dst_media.value:
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": "dice_value_rerolled",
                }
            )
        return

    if type(src_media) is type(dst_media) and src_media is not None:
        if fidelity.media_policy(src_media) == fidelity.MediaPolicy.SNAPSHOT:
            src_info = _structured_content(src_media.to_dict())
            dst_info = _structured_content(dst_media.to_dict())
            if _interactive_state(src_info) != _interactive_state(dst_info):
                expected_degradations.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "reason": "poll_results_changed",
                    }
                )
            if isinstance(src_media, types.MessageMediaStory):
                _compare_story_details(
                    src_media,
                    dst_media,
                    src_info,
                    dst_info,
                    leg_name,
                    src.id,
                    expected_degradations,
                )
            if isinstance(src_media, types.MessageMediaWidget):
                for key in ("chat_data", "is_copy", "can_query", "background_query"):
                    left, right = src_info.get(key), dst_info.get(key)
                    if left != right and (
                        right is True if key == "is_copy" else not right
                    ):
                        expected_degradations.append(
                            {
                                "leg": leg_name,
                                "source_id": src.id,
                                "reason": f"widget_{key}_reset",
                            }
                        )
                        src_info[key] = right
        else:
            src_info = media_extract.extract_media_info(src_media)
            dst_info = media_extract.extract_media_info(dst_media)
        if src_info is not None and src_info != dst_info:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "media_content",
                    "reason": f"{type(src_media).__name__}_mismatch",
                }
            )


def _check_media_content(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    src_media: Any,
    dst_media: Any,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    if isinstance(src_media, types.MessageMediaPhoto) and isinstance(
        dst_media, types.MessageMediaPhoto
    ):
        _check_photo_media(
            leg_name=leg_name,
            src=src,
            target=target,
            src_media=src_media,
            dst_media=dst_media,
            mismatches=mismatches,
        )
        return
    if isinstance(src_media, types.MessageMediaDocument) and isinstance(
        dst_media, types.MessageMediaDocument
    ):
        _check_document_media(
            leg_name=leg_name,
            src=src,
            target=target,
            src_media=src_media,
            dst_media=dst_media,
            mismatches=mismatches,
        )
        return
    _check_inline_media(
        leg_name=leg_name,
        src=src,
        target=target,
        src_media=src_media,
        dst_media=dst_media,
        mismatches=mismatches,
        expected_degradations=expected_degradations,
    )


def _check_effect(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    src_effect = getattr(src, "effect", None)
    dst_effect = getattr(target.dst, "effect", None)
    if src_effect == dst_effect:
        return
    if src_effect is not None and dst_effect is None:
        expected_degradations.append(
            {"leg": leg_name, "source_id": src.id, "reason": "effect_dropped"}
        )
        return
    mismatches.append(
        {
            "leg": leg_name,
            "source_id": src.id,
            "dest_id": target.dest_id,
            "field": "effect",
            "source": src_effect,
            "destination": dst_effect,
        }
    )


def _check_media_and_layout(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    album_propagated_invert: bool,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
    rewrite_webpage_url: Any = None,
) -> None:
    _check_effect(
        leg_name=leg_name,
        src=src,
        target=target,
        mismatches=mismatches,
        expected_degradations=expected_degradations,
    )
    src_media = getattr(src, "media", None)
    dst_media = getattr(target.dst, "media", None)
    src_family = _media_family(src_media)
    dst_family = _media_family(dst_media)
    lost_preview = isinstance(
        getattr(src_media, "webpage", None), types.WebPage
    ) and not isinstance(getattr(dst_media, "webpage", None), types.WebPage)
    if lost_preview or not _media_matches(src_family, dst_family):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "webpage_missing" if lost_preview else "media",
                "source": src_family,
                "destination": dst_family,
            }
        )
    elif src_family in ("photo", "document") and dst_family == src_family:
        for field in ("spoiler", "video_cover", "video_timestamp"):
            before = getattr(src_media, field, None)
            after = getattr(dst_media, field, None)
            if field != "video_timestamp":
                before, after = bool(before), bool(after)
            if before != after:
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": target.dest_id,
                        "field": field,
                        "source": before,
                        "destination": after,
                    }
                )
        _check_media_content(
            leg_name=leg_name,
            src=src,
            target=target,
            src_media=src_media,
            dst_media=dst_media,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
        )
    elif isinstance(src_media, types.MessageMediaWebPage) and isinstance(
        dst_media, types.MessageMediaWebPage
    ):
        before_page, after_page = src_media.webpage, dst_media.webpage
        if isinstance(before_page, types.WebPage) and isinstance(
            after_page, types.WebPage
        ):
            expected_url = getattr(before_page, "url", None)
            if (
                rewrite_webpage_url is not None
                and isinstance(expected_url, str)
                and expected_url
            ):
                expected_url = rewrite_webpage_url(expected_url)
            changed = []
            if expected_url != getattr(after_page, "url", None):
                changed.append("url")
            for key in ("title", "description", "site_name", "author", "type"):
                if getattr(before_page, key, None) != getattr(after_page, key, None):
                    changed.append(key)
            changed.extend(
                key
                for key in ("photo", "document")
                if getattr(getattr(before_page, key, None), "id", None)
                != getattr(getattr(after_page, key, None), "id", None)
            )
            if changed:
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": target.dest_id,
                        "field": "webpage_content",
                        "changed": changed,
                    }
                )
        src_wp = (
            bool(getattr(src_media, "force_large_media", False)),
            bool(getattr(src_media, "force_small_media", False)),
        )
        dst_wp = (
            bool(getattr(dst_media, "force_large_media", False)),
            bool(getattr(dst_media, "force_small_media", False)),
        )
        if src_wp != dst_wp:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "webpage_layout",
                    "source": {
                        "force_large_media": src_wp[0],
                        "force_small_media": src_wp[1],
                    },
                    "destination": {
                        "force_large_media": dst_wp[0],
                        "force_small_media": dst_wp[1],
                    },
                }
            )
    else:
        _check_media_content(
            leg_name=leg_name,
            src=src,
            target=target,
            src_media=src_media,
            dst_media=dst_media,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
        )

    webpage_dropped = src_family == "webpage" and dst_family == "none"
    if webpage_dropped:
        return
    src_invert = bool(getattr(src, "invert_media", False))
    dst_invert = bool(getattr(target.dst, "invert_media", False))
    invert_mismatch = (
        (src_invert and not dst_invert)
        if album_propagated_invert
        else (src_invert != dst_invert)
    )
    if invert_mismatch:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "invert_media",
                "source": src_invert,
                "destination": dst_invert,
            }
        )


def _entity_has_display_name(entity: object) -> bool:
    if entity is None:
        return False
    return bool(
        getattr(entity, "title", None)
        or getattr(entity, "first_name", None)
        or getattr(entity, "last_name", None)
        or getattr(entity, "username", None)
        or any(
            getattr(item, "active", False) and getattr(item, "username", None)
            for item in (getattr(entity, "usernames", None) or ())
        )
    )


def _expected_speaker_author(src: Any, me: Any) -> attribution.Author | None:
    peer = getattr(src, "from_id", None)
    if (
        isinstance(peer, types.PeerUser)
        and me is not None
        and peer.user_id == getattr(me, "id", None)
    ):
        if _entity_has_display_name(me):
            return attribution._identify(me, None)
        return None
    if peer is not None:
        sender = getattr(src, "sender", None)
        if (
            sender is not None
            and attribution._entity_matches_peer(sender, peer)
            and _entity_has_display_name(sender)
        ):
            return attribution._identify(sender, None)
        return None
    signature = getattr(src, "post_author", None)
    if isinstance(signature, str) and signature:
        return attribution.Author(text=signature)
    return None


def _expected_forward_author(src: Any) -> attribution.Author | None:
    fwd = getattr(src, "fwd_from", None)
    if fwd is None:
        return None
    peer = getattr(fwd, "from_id", None)
    if peer is not None:
        forward = getattr(src, "forward", None)
        for attr in ("_chat", "_sender"):
            entity = getattr(forward, attr, None)
            if (
                entity is not None
                and attribution._entity_matches_peer(entity, peer)
                and _entity_has_display_name(entity)
            ):
                return attribution._with_forward_lead(
                    attribution._identify(entity, None)
                )
        return None
    from_name = getattr(fwd, "from_name", None)
    if isinstance(from_name, str) and from_name:
        return attribution.Author(text=from_name, lead=attribution.FORWARD_LEAD)
    post_author = getattr(fwd, "post_author", None)
    if isinstance(post_author, str) and post_author:
        return attribution.Author(text=post_author, lead=attribution.FORWARD_LEAD)
    return attribution.Author(text="", lead="Переслано")


def _fwd_origin_matches(src_fwd: Any, dst_fwd: Any) -> bool:
    src_peer = getattr(src_fwd, "from_id", None)
    dst_peer = getattr(dst_fwd, "from_id", None)
    if src_peer is not None:
        if dst_peer is not None:
            if attribution.peer_key(src_peer) != attribution.peer_key(dst_peer):
                return False
        elif not getattr(dst_fwd, "from_name", None):
            return False
    elif dst_peer is not None:
        return False
    else:
        src_name = getattr(src_fwd, "from_name", None)
        dst_name = getattr(dst_fwd, "from_name", None)
        if src_name != dst_name:
            return False
    src_post = getattr(src_fwd, "channel_post", None)
    dst_post = getattr(dst_fwd, "channel_post", None)
    if src_post is not None and dst_post is not None and src_post != dst_post:
        return False
    src_author = getattr(src_fwd, "post_author", None)
    dst_author = getattr(dst_fwd, "post_author", None)
    if src_author is not None and dst_author is not None and src_author != dst_author:
        return False
    return True


def _check_prefix_mention_user(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    expected_peer: object,
    prefix_utf16: int,
    mismatches: list[dict[str, Any]],
) -> None:
    if not isinstance(expected_peer, types.PeerUser) or prefix_utf16 <= 0:
        return
    for entity in getattr(target.dst, "entities", None) or ():
        if (
            isinstance(entity, types.MessageEntityMentionName)
            and int(getattr(entity, "offset", 0)) < prefix_utf16
            and entity.user_id != expected_peer.user_id
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "attribution",
                    "reason": "mention_user_mismatch",
                    "source": expected_peer.user_id,
                    "destination": entity.user_id,
                }
            )
            return


def _check_broadcast_attribution(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    is_album_leading: bool,
    text_match: _TextMatch,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    src_fwd = getattr(src, "fwd_from", None)
    dst_fwd = getattr(target.dst, "fwd_from", None)
    if src_fwd is None:
        if (
            isinstance(src.media, (types.MessageMediaWidget, types.MessageMediaStory))
            and dst_fwd is not None
            and isinstance(src.peer_id, types.PeerChannel)
            and dst_fwd.from_id == src.peer_id
            and dst_fwd.channel_post == src.id
        ):
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": "story_attribution_retained"
                    if isinstance(src.media, types.MessageMediaStory)
                    else "widget_attribution_retained",
                }
            )
            return
        if dst_fwd is not None:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "attribution",
                    "reason": "unexpected_fwd_from",
                }
            )
        return
    if dst_fwd is not None:
        if not _fwd_origin_matches(src_fwd, dst_fwd):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "attribution",
                    "reason": "fwd_from_mismatch",
                }
            )
        return
    if not is_album_leading:
        return
    if text_match.author_kind != "forward":
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "attribution",
                "reason": "missing_forward_attribution",
            }
        )
        return
    expected_fwd = _expected_forward_author(src)
    if expected_fwd is not None and text_match.author_label != expected_fwd.text:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "attribution",
                "reason": "forward_author_mismatch",
                "source": expected_fwd.text,
                "destination": text_match.author_label,
            }
        )
    _check_prefix_mention_user(
        leg_name=leg_name,
        src=src,
        target=target,
        expected_peer=getattr(src_fwd, "from_id", None),
        prefix_utf16=text_match.prefix_utf16,
        mismatches=mismatches,
    )


def _check_speaker_attribution(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    is_album_leading: bool,
    text_match: _TextMatch,
    me: Any,
    mismatches: list[dict[str, Any]],
) -> None:
    src_fwd = getattr(src, "fwd_from", None)
    dst_fwd = getattr(target.dst, "fwd_from", None)
    if dst_fwd is not None:
        if src_fwd is not None:
            if not _fwd_origin_matches(src_fwd, dst_fwd):
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": target.dest_id,
                        "field": "attribution",
                        "reason": "fwd_from_mismatch",
                    }
                )
            return
        src_from = getattr(src, "from_id", None)
        dst_from = getattr(dst_fwd, "from_id", None)
        if src_from is not None and (
            (
                dst_from is not None
                and attribution.peer_key(src_from) != attribution.peer_key(dst_from)
            )
            or (dst_from is None and not getattr(dst_fwd, "from_name", None))
        ):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "attribution",
                    "reason": "fwd_from_mismatch",
                }
            )
        return
    if not is_album_leading:
        return
    if text_match.author_kind != "speaker":
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "attribution",
                "reason": "missing_speaker_attribution",
            }
        )
        return
    expected_speaker = _expected_speaker_author(src, me)
    if (
        expected_speaker is not None
        and text_match.author_label != expected_speaker.text
    ):
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "attribution",
                "reason": "speaker_mismatch",
                "source": expected_speaker.text,
                "destination": text_match.author_label,
            }
        )
    _check_prefix_mention_user(
        leg_name=leg_name,
        src=src,
        target=target,
        expected_peer=getattr(src, "from_id", None),
        prefix_utf16=text_match.prefix_utf16,
        mismatches=mismatches,
    )


def _check_fallback_entities(src, target, prefix_length, leg_name, mismatches):
    header = src.reply_to
    raw = target.dst.message.encode("utf-16-le")[: 2 * prefix_length]
    prefix = raw.decode("utf-16-le")
    if header.reply_to_msg_id is None and header.reply_from is not None:
        name = header.reply_from.from_name or header.reply_from.post_author
        label = quote_fallback.peer_label(
            header.reply_to_peer_id,
            None,
            " ".join(name.splitlines()).strip() if name else None,
        )
        if f"{quote_fallback.FALLBACK_SOURCE_LABEL} {label}" not in prefix.splitlines():
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "reply_from",
                }
            )
    quote, quote_entities = (
        quote_fallback.rich_excerpt(header.quote_rich)
        if header.quote_rich
        else (header.quote_text, header.quote_entities)
    )
    if not quote or not quote_entities:
        return
    start = prefix.rfind("\n" + quote)
    if start < 0:
        return
    offset = attribution.utf16_len(prefix[: start + 1])
    stop = offset + attribution.utf16_len(quote)
    entities = [
        e
        for e in target.dst.entities or ()
        if offset <= e.offset < stop
        and not isinstance(e, types.MessageEntityBlockquote)
    ]
    expected = [
        e for e in quote_entities if not isinstance(e, types.MessageEntityBlockquote)
    ]
    missing, extra, degraded = _diff_entities(expected, entities, shift=offset)
    if missing or extra or degraded:
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "reply_quote_entities",
            }
        )


def _check_text_and_entities(
    *,
    leg_name: str,
    src: Any,
    target: _TargetView,
    allow_speaker: bool,
    is_album_leading: bool,
    reply_outcome: _ReplyOutcome,
    me: Any,
    mismatches: list[dict[str, Any]],
    expected_degradations: list[dict[str, Any]],
) -> None:
    dst_text = getattr(target.dst, "message", None) or ""
    rest_text = (
        getattr(target.rest_msg, "message", None) or ""
        if target.rest_msg is not None
        else None
    )
    src_fwd = getattr(src, "fwd_from", None)
    dst_fwd = getattr(target.dst, "fwd_from", None)
    allow_forward = (
        not allow_speaker
        and src_fwd is not None
        and dst_fwd is None
        and is_album_leading
    )
    allow_speaker_prefix = (allow_speaker and dst_fwd is None and is_album_leading) or (
        reply_outcome.foreign_fallback_required and not allow_forward
    )
    allow_quote_fallback = (
        reply_outcome.foreign_fallback_required and not target.is_edit
    )
    text_match = _match_text(
        src,
        dst_text,
        rest_text=rest_text,
        allow_speaker=allow_speaker_prefix,
        allow_forward=allow_forward,
        allow_quote_fallback=allow_quote_fallback,
        require_edit=target.is_edit,
    )
    if not text_match.ok:
        src_text = getattr(src, "message", None) or ""
        combined_dest = dst_text if rest_text is None else f"{dst_text}\n{rest_text}"
        mismatches.append(
            {
                "leg": leg_name,
                "source_id": src.id,
                "dest_id": target.dest_id,
                "field": "text",
                "source_len": len(src_text),
                "destination_len": len(combined_dest),
            }
        )
        return

    if allow_quote_fallback:
        if text_match.has_quote_fallback:
            _check_fallback_entities(
                src, target, text_match.prefix_utf16, leg_name, mismatches
            )
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": "foreign_quote_fallback",
                }
            )
        else:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": target.dest_id,
                    "field": "reply_to",
                    "reason": "missing_quote_fallback",
                }
            )

    if not target.is_edit:
        if allow_speaker:
            _check_speaker_attribution(
                leg_name=leg_name,
                src=src,
                target=target,
                is_album_leading=is_album_leading,
                text_match=text_match,
                me=me,
                mismatches=mismatches,
            )
        else:
            _check_broadcast_attribution(
                expected_degradations=expected_degradations,
                leg_name=leg_name,
                src=src,
                target=target,
                is_album_leading=is_album_leading,
                text_match=text_match,
                mismatches=mismatches,
            )

    src_entities = list(getattr(src, "entities", None) or ())
    dst_entities = list(getattr(target.dst, "entities", None) or ())
    if (
        target.rest_msg is not None
        and target.rest_id is not None
        and text_match.head_body_utf16 is not None
        and text_match.rest_start_utf16 is not None
    ):
        exp_head, exp_rest = _split_entities(
            src_entities,
            text_match.head_body_utf16,
            text_match.rest_start_utf16,
        )
        rest_entities = list(getattr(target.rest_msg, "entities", None) or ())
        parts = [
            (target.dest_id, exp_head, dst_entities, text_match.prefix_utf16),
            (target.rest_id, exp_rest, rest_entities, 0),
        ]
    else:
        parts = [(target.dest_id, src_entities, dst_entities, text_match.prefix_utf16)]
    for part_dest_id, exp_ents, act_ents, shift in parts:
        hard_missing, hard_extra, entity_degs = _diff_entities(
            exp_ents, act_ents, shift=shift
        )
        if hard_missing or hard_extra:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": part_dest_id,
                    "field": "entities",
                    "missing": hard_missing,
                    "extra": hard_extra,
                }
            )
        for reason in entity_degs:
            expected_degradations.append(
                {"leg": leg_name, "source_id": src.id, "reason": reason}
            )


def _check_albums(
    *,
    leg_name: str,
    eligible: list[tuple[Any, int, Any]],
    dest_messages: list[Any],
    src_albums: dict[int, list[tuple[Any, Any]]],
    mismatches: list[dict[str, Any]],
) -> None:
    dst_albums_all: dict[int, list[int]] = defaultdict(list)
    for dst in sorted(dest_messages, key=lambda msg: msg.id):
        if (gid := getattr(dst, "grouped_id", None)) is not None:
            dst_albums_all[gid].append(dst.id)

    dst_gid_to_src_gids: dict[int, set[int]] = defaultdict(set)
    for src, orig_dest_id, orig_dst in eligible:
        src_gid = getattr(src, "grouped_id", None)
        dst_gid = getattr(orig_dst, "grouped_id", None)
        if src_gid is None:
            if dst_gid is not None:
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": orig_dest_id,
                        "field": "album",
                        "reason": "unexpected_grouping",
                        "destination_grouped_id": dst_gid,
                    }
                )
        elif dst_gid is not None:
            dst_gid_to_src_gids[dst_gid].add(src_gid)

    for src_gid, items in src_albums.items():
        if len(items) < 2:
            continue
        dst_gids = [getattr(dst, "grouped_id", None) for _, dst in items]
        distinct = {gid for gid in dst_gids if gid is not None}
        if any(gid is None for gid in dst_gids) or len(distinct) != 1:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": items[0][0].id,
                    "dest_id": items[0][1].id,
                    "field": "album",
                    "reason": "split_or_ungrouped",
                    "source_grouped_id": src_gid,
                    "source_ids": [src.id for src, _ in items],
                    "destination_grouped_ids": dst_gids,
                }
            )
            continue
        dst_gid = next(iter(distinct))
        expected_ids = [dst.id for _, dst in items]
        actual_ids = dst_albums_all.get(dst_gid, [])
        extra_ids = sorted(set(actual_ids) - set(expected_ids))
        if extra_ids and len(dst_gid_to_src_gids.get(dst_gid, ())) == 1:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": items[0][0].id,
                    "dest_id": items[0][1].id,
                    "field": "album",
                    "reason": "extra_album_members",
                    "destination_grouped_id": dst_gid,
                    "extra_dest_ids": extra_ids,
                }
            )
        if expected_ids == sorted(expected_ids):
            if _album_reordered(items):
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": items[0][0].id,
                        "dest_id": items[0][1].id,
                        "field": "album",
                        "reason": "item_order_mismatch",
                        "source_grouped_id": src_gid,
                        "source_ids": [src.id for src, _ in items],
                        "dest_ids": expected_ids,
                    }
                )

    for dst_gid, src_gids in sorted(dst_gid_to_src_gids.items()):
        if len(src_gids) > 1:
            first_src, first_dst = next(
                (src, dst)
                for src, _, dst in eligible
                if getattr(dst, "grouped_id", None) == dst_gid
            )
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": first_src.id,
                    "dest_id": first_dst.id,
                    "field": "album",
                    "reason": "merged_albums",
                    "destination_grouped_id": dst_gid,
                    "source_grouped_ids": sorted(src_gids),
                }
            )


def _is_populated(value: object) -> bool:
    if value is None or value is False or value == "" or value == []:
        return False
    return True


def _record_unchecked_fields(
    *,
    src: Any,
    orig_dst: Any,
    target: _TargetView,
    allow_speaker: bool,
    hash_media: bool,
    unchecked_counts: Counter[str],
) -> None:
    for field_name in _UNCHECKED_MESSAGE_FIELDS:
        src_val = getattr(src, field_name, None)
        dst_val = getattr(target.dst, field_name, None)
        if _is_populated(src_val) or _is_populated(dst_val):
            unchecked_counts[field_name] += 1

    src_dict = src.to_dict() if callable(getattr(src, "to_dict", None)) else {}
    dst_dict = (
        target.dst.to_dict() if callable(getattr(target.dst, "to_dict", None)) else {}
    )
    for key in (set(src_dict) | set(dst_dict)) - set(MESSAGE_FIELD_AUDIT) - {"_"}:
        src_val = src_dict.get(key)
        dst_val = dst_dict.get(key)
        if _is_populated(src_val) or _is_populated(dst_val):
            unchecked_counts[key] += 1

    if not allow_speaker:
        src_author = getattr(src, "post_author", None)
        dst_author = getattr(target.dst, "post_author", None)
        if _is_populated(src_author) and src_author != dst_author:
            unchecked_counts["post_author"] += 1

    if not hash_media:
        count = sum(1 for _ in media_hash.attachments(src))
        if count:
            unchecked_counts["media_bytes"] += count


def _collect_unexpected(
    *,
    leg_name: str,
    dest_messages: list[Any],
    dest_by_id: dict[int, Any],
    id_map: dict[Any, Any],
    edit_map: dict[Any, Any],
    known_dest_ids: set[int],
    skip_autoforward_from: int | None,
    allow_speaker: bool,
) -> list[dict[str, Any]]:
    dest_to_orig_src = {dest_id: src_id for src_id, dest_id in id_map.items()}
    known_fingerprints: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    for dst in dest_messages:
        if dst.id in known_dest_ids and getattr(dst, "action", None) is None:
            if (fp := _content_fingerprint(dst)) is not None:
                known_fingerprints[fp].append(dst.id)

    seen_superseded_edits: dict[int, set[tuple[Any, ...]]] = defaultdict(set)
    for src_id, edit_id in edit_map.items():
        orig_id = id_map.get(src_id)
        latest = dest_by_id.get(edit_id)
        if orig_id is not None and latest is not None:
            if (fp := _content_fingerprint(latest)) is not None:
                seen_superseded_edits[orig_id].add(fp)

    unexpected: list[dict[str, Any]] = []
    for dst in sorted(dest_messages, key=lambda msg: msg.id):
        if getattr(dst, "action", None) is not None:
            continue
        if (
            skip_autoforward_from is not None
            and discussion.autoforward_post_id(dst, skip_autoforward_from) is not None
        ):
            continue
        if dst.id in known_dest_ids:
            continue
        reply_target = _reply_msg_id(dst)
        orig_src_id = (
            dest_to_orig_src.get(reply_target) if reply_target is not None else None
        )
        latest_edit_id = edit_map.get(orig_src_id) if orig_src_id is not None else None
        if (
            reply_target is not None
            and latest_edit_id is not None
            and dst.id < latest_edit_id
            and _has_edit_prefix(dst, allow_speaker=allow_speaker)
        ):
            edit_fp = _content_fingerprint(dst)
            seen = seen_superseded_edits[reply_target]
            if edit_fp is not None and edit_fp not in seen:
                seen.add(edit_fp)
                continue
        entry: dict[str, Any] = {"leg": leg_name, "dest_id": dst.id}
        fp = _content_fingerprint(dst)
        if fp is not None and (matches := known_fingerprints.get(fp)):
            entry["reason"] = "duplicate"
            entry["duplicate_of"] = _closest_id(matches, dst.id)
        unexpected.append(entry)
    return unexpected


def _failed_pair_ids(
    missing: list[dict[str, Any]], mismatches: list[dict[str, Any]]
) -> set[tuple[str, int]]:
    failed: set[tuple[str, int]] = set()
    for row in (*missing, *mismatches):
        leg = row.get("leg")
        if leg not in verify_cache.VALID_LEGS:
            continue
        source_id = row.get("source_id")
        if type(source_id) is int:
            failed.add((leg, source_id))
        for member_id in row.get("source_ids") or ():
            if type(member_id) is int:
                failed.add((leg, member_id))
    return failed


def diff_leg(
    *,
    leg_name: str,
    source_messages: list[Any],
    dest_messages: list[Any],
    id_map: dict[Any, Any],
    caption_rest_map: dict[Any, Any],
    edit_map: dict[Any, Any],
    cursor: int,
    extra_dest_ids: set[int] | frozenset[int] = frozenset(),
    skip_autoforward_from: int | None = None,
    skip_dest_autoforward_from: int | None = None,
    source_kind: str = "broadcast",
    complete_history: bool = False,
    reply_ctx: _ReplyContext | None = None,
    me: Any = None,
    hash_media: bool = False,
    rewrite_webpage_url: Any = None,
    diff_cache: verify_cache.DiffLegCache | None = None,
) -> dict[str, Any]:
    """Pure differential comparison of one clone leg (posts or comments)."""
    allow_speaker = leg_name == "discussion" or source_kind != "broadcast"
    ctx = reply_ctx or _ReplyContext()
    dest_by_id = {msg.id: msg for msg in dest_messages}
    known_dest_ids = (
        set(id_map.values())
        | set(caption_rest_map.values())
        | set(edit_map.values())
        | set(extra_dest_ids)
    )
    missing: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    expected_degradations: list[dict[str, Any]] = []
    unchecked_counts: Counter[str] = Counter()

    eligible = _collect_eligible(
        leg_name=leg_name,
        source_messages=source_messages,
        dest_by_id=dest_by_id,
        id_map=id_map,
        cursor=cursor,
        skip_autoforward_from=skip_autoforward_from,
        missing=missing,
        expected_degradations=expected_degradations,
    )

    dest_to_sources: dict[int, list[int]] = defaultdict(list)
    for src_id, dest_id in id_map.items():
        dest_to_sources[dest_id].append(src_id)
    aux_dest_ids = set(caption_rest_map.values()) | set(edit_map.values())

    src_albums: dict[int, list[tuple[Any, Any]]] = defaultdict(list)
    for src, _, orig_dst in eligible:
        if (src_gid := getattr(src, "grouped_id", None)) is not None:
            src_albums[src_gid].append((src, orig_dst))
    album_has_invert = {
        gid: any(bool(getattr(s, "invert_media", False)) for s, _ in items)
        for gid, items in src_albums.items()
    }
    album_leading_ids = {items[0][0].id for items in src_albums.values()}

    max_src_id: int | None = None
    max_dest_id: int | None = None
    reported_dup_dests: set[int] = set()
    source_ids = {m.id for m in source_messages} if complete_history else set()

    for src, orig_dest_id, orig_dst in eligible:
        precheck_error = False
        if bool(getattr(src, "silent", False)) != bool(
            getattr(orig_dst, "silent", False)
        ):
            precheck_error = True
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "silent",
                }
            )
        dup_sources = dest_to_sources.get(orig_dest_id, [])
        is_duplicate_map = len(dup_sources) > 1 or orig_dest_id in aux_dest_ids
        if is_duplicate_map:
            precheck_error = True
            if orig_dest_id not in reported_dup_dests:
                reported_dup_dests.add(orig_dest_id)
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": orig_dest_id,
                        "field": "duplicate",
                        "mapped_sources": sorted(dup_sources),
                    }
                )
        elif max_dest_id is not None and orig_dest_id < max_dest_id:
            precheck_error = True
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": orig_dest_id,
                    "field": "order",
                    "previous_source_id": max_src_id,
                    "previous_dest_id": max_dest_id,
                }
            )
        else:
            max_src_id, max_dest_id = src.id, orig_dest_id

        src_gid = getattr(src, "grouped_id", None)
        is_album_leading = src_gid is None or src.id in album_leading_ids
        pair_fp: str | None = None
        if diff_cache is not None:
            edit_id = edit_map.get(src.id)
            edit_dst = dest_by_id.get(edit_id) if edit_id is not None else None
            peek_dest_id = edit_id if edit_id is not None else orig_dest_id
            peek_is_edit = edit_id is not None
            raw_rest_id = caption_rest_map.get(src.id)
            rest_id = (
                raw_rest_id
                if raw_rest_id is not None
                and (not peek_is_edit or raw_rest_id > peek_dest_id)
                else None
            )
            rest_msg = dest_by_id.get(rest_id) if rest_id is not None else None
            target_ok = (
                edit_id is None
                or (
                    edit_dst is not None
                    and edit_id > orig_dest_id
                    and _reply_msg_id(edit_dst) == orig_dest_id
                )
            ) and (rest_id is None or (rest_msg is not None and rest_id > peek_dest_id))
            if target_ok:
                pair_fp = verify_cache.diff_pair_fingerprint(
                    leg_name=leg_name,
                    source_kind=source_kind,
                    allow_speaker=allow_speaker,
                    complete_history=complete_history,
                    hash_media=hash_media,
                    src=src,
                    orig_dest_id=orig_dest_id,
                    orig_dst=orig_dst,
                    edit_id=edit_id,
                    edit_dst=edit_dst,
                    rest_id=rest_id,
                    rest_msg=rest_msg,
                    is_album_leading=is_album_leading,
                    album_has_invert=(
                        album_has_invert.get(src_gid, False)
                        if src_gid is not None
                        else False
                    ),
                    album_lead_dst=(
                        src_albums[src_gid][0][1]
                        if src_gid is not None and not is_album_leading
                        else None
                    ),
                    id_map=id_map,
                    dest_by_id=dest_by_id,
                    source_ids=source_ids,
                    reply_ctx=ctx,
                    rewrite_webpage_url=rewrite_webpage_url,
                    expected_speaker=_expected_speaker_author(src, me),
                    expected_forward=_expected_forward_author(src),
                    verified_fields=_VERIFIED_MESSAGE_FIELDS,
                    unchecked_fields=_UNCHECKED_MESSAGE_FIELDS,
                    audit_keys=_AUDIT_FIELD_KEYS,
                )
            if not precheck_error and pair_fp is not None:
                cached_unchecked = diff_cache.lookup(src.id, pair_fp)
                if cached_unchecked is not None:
                    unchecked_counts.update(cached_unchecked)
                    diff_cache.record_hit(src.id, pair_fp, cached_unchecked)
                    continue

        m_before = len(mismatches)
        miss_before = len(missing)
        deg_before = len(expected_degradations)

        reply_outcome = _ReplyOutcome()
        repeated_parent = (
            not is_album_leading
            and getattr(src, "reply_to", None) is None
            and _same_reply_parent(orig_dst, src_albums[src_gid][0][1])
        )
        if not repeated_parent and (
            is_album_leading
            or getattr(orig_dst, "reply_to", None) is not None
            or getattr(getattr(src, "reply_to", None), "reply_media", None) is not None
        ):
            reply_outcome = _check_reply_tree(
                leg_name=leg_name,
                source_kind=source_kind,
                src=src,
                orig_dest_id=orig_dest_id,
                orig_dst=orig_dst,
                id_map=id_map,
                dest_by_id=dest_by_id,
                source_ids=source_ids,
                complete_history=complete_history,
                reply_ctx=ctx,
                mismatches=mismatches,
                expected_degradations=expected_degradations,
            )

        target = _resolve_target(
            leg_name=leg_name,
            src=src,
            orig_dest_id=orig_dest_id,
            orig_dst=orig_dst,
            dest_by_id=dest_by_id,
            caption_rest_map=caption_rest_map,
            edit_map=edit_map,
            missing=missing,
            mismatches=mismatches,
        )
        if target is None:
            if diff_cache is not None:
                diff_cache.record_checked(src.id, pair_fp, Counter(), clean=False)
            continue

        original = getattr(src, "rich_message", None)
        copied = getattr(target.dst, "rich_message", None)
        if original is not None or copied is not None:
            if (
                not fidelity.complete_layout(original)
                or not fidelity.complete_layout(copied)
                or _rich_structure(original) != _rich_structure(copied)
            ):
                mismatches.append(
                    {
                        "leg": leg_name,
                        "source_id": src.id,
                        "dest_id": target.dest_id,
                        "field": "rich_message",
                        "source": _rich_summary(original),
                        "destination": _rich_summary(copied),
                    }
                )
        album_propagated_invert = (
            not target.is_edit
            and src_gid is not None
            and album_has_invert.get(src_gid, False)
        )
        _check_media_and_layout(
            leg_name=leg_name,
            src=src,
            target=target,
            album_propagated_invert=album_propagated_invert,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
            rewrite_webpage_url=rewrite_webpage_url,
        )
        _check_buttons(
            leg_name=leg_name,
            src=src,
            target=target,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
        )
        _check_text_and_entities(
            leg_name=leg_name,
            src=src,
            target=target,
            allow_speaker=allow_speaker,
            is_album_leading=is_album_leading,
            reply_outcome=reply_outcome,
            me=me,
            mismatches=mismatches,
            expected_degradations=expected_degradations,
        )
        if diff_cache is not None:
            pair_unchecked: Counter[str] = Counter()
            _record_unchecked_fields(
                src=src,
                orig_dst=orig_dst,
                target=target,
                allow_speaker=allow_speaker,
                hash_media=hash_media,
                unchecked_counts=pair_unchecked,
            )
            unchecked_counts.update(pair_unchecked)
            pair_clean = (
                not precheck_error
                and len(mismatches) == m_before
                and len(missing) == miss_before
                and len(expected_degradations) == deg_before
            )
            diff_cache.record_checked(src.id, pair_fp, pair_unchecked, clean=pair_clean)
        else:
            _record_unchecked_fields(
                src=src,
                orig_dst=orig_dst,
                target=target,
                allow_speaker=allow_speaker,
                hash_media=hash_media,
                unchecked_counts=unchecked_counts,
            )

    album_m_before = len(mismatches)
    _check_albums(
        leg_name=leg_name,
        eligible=eligible,
        dest_messages=dest_messages,
        src_albums=src_albums,
        mismatches=mismatches,
    )
    if diff_cache is not None and len(mismatches) > album_m_before:
        bad_album_ids = {
            src_id
            for leg, src_id in _failed_pair_ids([], mismatches[album_m_before:])
            if leg == leg_name
        }
        diff_cache.invalidate_ids(bad_album_ids)
    unexpected = _collect_unexpected(
        leg_name=leg_name,
        dest_messages=dest_messages,
        dest_by_id=dest_by_id,
        id_map=id_map,
        edit_map=edit_map,
        known_dest_ids=known_dest_ids,
        skip_autoforward_from=(
            skip_dest_autoforward_from
            if skip_dest_autoforward_from is not None
            else skip_autoforward_from
        ),
        allow_speaker=allow_speaker,
    )

    return {
        "checked": len(eligible),
        "missing": missing,
        "unexpected": unexpected,
        "mismatches": mismatches,
        "expected_degradations": expected_degradations,
        "unchecked_fields": dict(sorted(unchecked_counts.items())),
    }


async def _collect_messages(tg, entity, *, limit: int | None) -> list[Any]:
    rows: list[Any] = []
    async for item in tg.iter_messages(entity, limit=limit, wait_time=pace.PAGE_WAIT_S):
        rows.append(item)
    return rows


def _has_chat_photo(entity: object) -> bool:
    photo = getattr(entity, "photo", None)
    return bool(photo) and not isinstance(photo, types.ChatPhotoEmpty)


_FULL_CHAT_DRIFT_FIELDS = (
    "guard_bot_id",
    "has_welcome_messages",
    "share_theme",
    "about",
    "available_reactions",
    "reactions_limit",
    "slowmode_seconds",
    "paid_reactions_available",
    "restricted_sponsored",
    "theme_emoticon",
    "emojiset",
    "stickerset",
    "main_tab",
    "wallpaper",
    "hidden_prehistory",
    "view_forum_as_messages",
)


def _full_chat_field_value(
    key: str, value: Any, *, side: str, leg: str, source: Any, clone_state: Any
) -> Any:
    if key == "about":
        text = value or ""
        if side == "source" and leg == "channel" and isinstance(text, str) and text:
            return links._POST.sub(
                lambda m: links.rewrite_url(m[0], source, clone_state), text
            )
        return text
    if key == "theme_emoticon":
        return value or None
    if key in (
        "has_welcome_messages",
        "paid_reactions_available",
        "restricted_sponsored",
        "hidden_prehistory",
        "view_forum_as_messages",
    ):
        return bool(value)
    if key == "slowmode_seconds":
        return value or 0
    if key in ("emojiset", "stickerset"):
        return getattr(value, "id", None)
    if key == "wallpaper":
        return (getattr(value, "id", None), getattr(value, "settings", None))
    return value


def _linked_chat_drift(
    before: Any, after: Any, clone_state: Any, *, leg: str
) -> list[dict[str, Any]]:
    before_linked = discussion.linked_chat_id(before)
    after_linked = discussion.linked_chat_id(after)
    if before_linked is None and after_linked is None:
        return []
    if (
        leg == "channel"
        and clone_state.comments == Comments.ENABLED
        and clone_state.discussion_destination_peer_id is not None
        and after_linked != clone_state.discussion_destination_peer_id
    ):
        return [{"leg": leg, "field": "linked_chat_id"}]
    if (
        leg == "discussion"
        and clone_state.destination_peer_id is not None
        and after_linked != clone_state.destination_peer_id
    ):
        return [{"leg": leg, "field": "linked_chat_id"}]
    return []


def _check_top_pin_drift(
    *,
    posts: list[Any],
    posts_by_id: dict[int, Any],
    copies_by_id: dict[int, Any],
    mapping: dict[Any, Any],
    before_full: Any,
    after_full: Any,
    cursor: int,
    add_diff: Any,
) -> None:
    src_top_pin = getattr(before_full, "pinned_msg_id", None)
    dst_top_pin = getattr(after_full, "pinned_msg_id", None)
    if type(src_top_pin) is int and src_top_pin > 0:
        target = mapping.get(src_top_pin)
        if target is not None:
            if target in copies_by_id:
                if not bool(getattr(copies_by_id[target], "pinned", False)):
                    add_diff(src_top_pin, target, True, False)
            elif dst_top_pin != target:
                add_diff(src_top_pin, target, True, False)
        elif cursor == 0 or src_top_pin <= cursor:
            add_diff(src_top_pin, None, True, False)

    if type(dst_top_pin) is int and dst_top_pin > 0:
        src_for_dst = next((s for s, d in mapping.items() if d == dst_top_pin), None)
        if src_for_dst is None:
            return
        if src_for_dst in posts_by_id:
            if not bool(getattr(posts_by_id[src_for_dst], "pinned", False)):
                add_diff(src_for_dst, dst_top_pin, False, True)
        elif src_top_pin is None and not posts:
            add_diff(src_for_dst, dst_top_pin, False, True)


def _pinned_drift(
    posts: list[Any],
    copies: list[Any],
    mapping: dict[Any, Any],
    *,
    leg: str,
    before_full: Any = None,
    after_full: Any = None,
    source_channel_id: int | None = None,
    post_id_map: dict[Any, Any] | None = None,
    cursor: int = 0,
) -> list[dict[str, Any]]:
    pin_leg = "posts" if leg == "channel" else leg
    posts_by_id = {m.id: m for m in posts}
    copies_by_id = {m.id: m for m in copies}
    differences: list[dict[str, Any]] = []
    reported: set[tuple[int | None, int | None]] = set()
    dst_top_pin = getattr(after_full, "pinned_msg_id", None)

    def _add(src_id: int | None, dst_id: int | None, src_pin: bool, dst_pin: bool):
        key = (src_id, dst_id)
        if key in reported:
            return
        reported.add(key)
        differences.append(
            {
                "leg": pin_leg,
                "field": "pinned",
                "source_id": src_id,
                "dest_id": dst_id,
                "source": src_pin,
                "destination": dst_pin,
            }
        )

    for post in sorted(posts, key=lambda m: m.id):
        src_pin = bool(getattr(post, "pinned", False))
        target = mapping.get(post.id)
        if target is not None:
            copy_msg = copies_by_id.get(target)
            if copy_msg is not None:
                dst_pin = bool(getattr(copy_msg, "pinned", False))
                if src_pin != dst_pin:
                    _add(post.id, target, src_pin, dst_pin)
            elif src_pin and dst_top_pin != target:
                _add(post.id, target, True, False)
        elif (
            leg == "discussion"
            and src_pin
            and source_channel_id is not None
            and post_id_map is not None
        ):
            src_post_id = discussion.autoforward_post_id(post, source_channel_id)
            if src_post_id is not None and src_post_id in post_id_map:
                _add(post.id, None, True, False)

    _check_top_pin_drift(
        posts=posts,
        posts_by_id=posts_by_id,
        copies_by_id=copies_by_id,
        mapping=mapping,
        before_full=before_full,
        after_full=after_full,
        cursor=cursor,
        add_diff=_add,
    )
    return differences


async def _fetch_forum_topics(
    tg, peer, *, side: str
) -> tuple[list[Any], dict[str, Any] | None]:
    if pace.exhausted():
        return [], {
            "leg": "topics",
            "field": "topics",
            "side": side,
            "reason": "pace_exhausted",
        }
    try:
        items, completed = await topics._list_forum_topics(tg, peer)
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as exc:
        return [], {
            "leg": "topics",
            "field": "topics",
            "side": side,
            "reason": type(exc).__name__,
        }
    if not completed:
        return items, {
            "leg": "topics",
            "field": "topics",
            "side": side,
            "reason": "pace_exhausted" if pace.exhausted() else "incomplete_pagination",
        }
    if not items:
        return [], {
            "leg": "topics",
            "field": "topics",
            "side": side,
            "reason": "empty",
        }
    return items, None


def _diff_topic_pair(
    src: Any, dst: Any, src_id: int, dst_id: int
) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    comparisons = (
        (
            "topic_title",
            getattr(src, "title", None) or "",
            getattr(dst, "title", None) or "",
        ),
        (
            "topic_title_missing",
            bool(getattr(src, "title_missing", False)),
            bool(getattr(dst, "title_missing", False)),
        ),
        (
            "topic_closed",
            bool(getattr(src, "closed", False)),
            bool(getattr(dst, "closed", False)),
        ),
        (
            "topic_hidden",
            bool(getattr(src, "hidden", False)),
            bool(getattr(dst, "hidden", False)),
        ),
        (
            "topic_pinned",
            bool(getattr(src, "pinned", False)),
            bool(getattr(dst, "pinned", False)),
        ),
    )
    for field_name, left, right in comparisons:
        if left != right:
            diffs.append(
                {
                    "leg": "topics",
                    "field": field_name,
                    "source_topic_id": src_id,
                    "dest_topic_id": dst_id,
                    "source": left,
                    "destination": right,
                }
            )
    src_icon = {
        "icon_color": getattr(src, "icon_color", None),
        "icon_emoji_id": getattr(src, "icon_emoji_id", None) or None,
    }
    dst_icon = {
        "icon_color": getattr(dst, "icon_color", None),
        "icon_emoji_id": getattr(dst, "icon_emoji_id", None) or None,
    }
    if src_icon != dst_icon:
        diffs.append(
            {
                "leg": "topics",
                "field": "topic_icon",
                "source_topic_id": src_id,
                "dest_topic_id": dst_id,
                "source": src_icon,
                "destination": dst_icon,
            }
        )
    return diffs


def _diff_forum_topics(
    source_topics: list[Any], dest_topics: list[Any], clone_state: Any
) -> list[dict[str, Any]]:
    differences: list[dict[str, Any]] = []
    dest_by_id = {
        item.id: item
        for item in dest_topics
        if topics._valid_topic_id(getattr(item, "id", None))
    }
    dest_pinned_ids = [
        item.id
        for item in dest_topics
        if topics._valid_topic_id(getattr(item, "id", None))
        and bool(getattr(item, "pinned", False))
    ]
    dest_pinned_set = set(dest_pinned_ids)
    expected_pinned_order: list[int] = []
    seen_expected_pinned: set[int] = set()

    for src in source_topics:
        src_id = getattr(src, "id", None)
        if not topics._valid_topic_id(src_id):
            continue
        dst_id = topics.dest_topic_id_for(clone_state, src_id)
        dst = dest_by_id.get(dst_id) if dst_id is not None else None
        if dst_id is None or dst is None:
            differences.append(
                {
                    "leg": "topics",
                    "field": "topic_missing",
                    "source_topic_id": src_id,
                    "dest_topic_id": dst_id,
                    "title": getattr(src, "title", None),
                }
            )
            continue
        differences.extend(_diff_topic_pair(src, dst, src_id, dst_id))
        if (
            bool(getattr(src, "pinned", False))
            and dst_id in dest_pinned_set
            and dst_id not in seen_expected_pinned
        ):
            seen_expected_pinned.add(dst_id)
            expected_pinned_order.append(dst_id)

    expected_pinned_set = set(expected_pinned_order)
    actual_pinned_order = [tid for tid in dest_pinned_ids if tid in expected_pinned_set]
    if len(expected_pinned_order) >= 2 and actual_pinned_order != expected_pinned_order:
        differences.append(
            {
                "leg": "topics",
                "field": "topic_pinned_order",
                "source": expected_pinned_order,
                "destination": actual_pinned_order,
            }
        )
    return differences


async def _forum_topics_drift(
    tg, source, destination, clone_state
) -> list[dict[str, Any]]:
    source_topics, source_error = await _fetch_forum_topics(tg, source, side="source")
    if source_error is not None:
        return [source_error]
    dest_topics, dest_error = await _fetch_forum_topics(
        tg, destination, side="destination"
    )
    if dest_error is not None:
        return [dest_error]
    return _diff_forum_topics(source_topics, dest_topics, clone_state)


async def _welcome_content(tg, peer):
    try:
        response = await tg(functions.ephemeral.GetWelcomeMessagesRequest(peer, hash=0))
    except NOT_REFUSALS:
        raise
    except telethon_errors.ChatAdminRequiredError:
        raise
    except telethon_errors.RPCError:
        return None
    rows = []
    for item in getattr(response, "messages", None) or ():
        if not item.welcome_template:
            return None
        data = item.to_dict()
        for flag in ("invert_media", "noforwards"):
            data[flag] = bool(data.get(flag))
        data["entities"] = data.get("entities") or []
        rows.append(
            _structured_content(
                {
                    k: data.get(k)
                    for k in (
                        "message",
                        "entities",
                        "media",
                        "invert_media",
                        "noforwards",
                        "reply_markup",
                        "rich_message",
                    )
                }
            )
        )
    return rows or None


async def _welcome_drift(tg, source, destination):
    try:
        left = await _welcome_content(tg, source)
        right = await _welcome_content(tg, destination)
    except telethon_errors.ChatAdminRequiredError:
        return "admin_required"
    if not left or not right:
        return "unavailable"
    return "different" if left != right else None


async def _fresh_profile(tg, peer):
    response = await tg(functions.channels.GetFullChannelRequest(peer))
    for candidate in getattr(response, "chats", None) or ():
        if (
            isinstance(candidate, types.Channel)
            and candidate.id == peer.id
            and not candidate.min
        ):
            return response.full_chat, candidate
    return response.full_chat, peer


async def _channel_drift(
    tg,
    source,
    destination,
    posts,
    copies,
    mapping,
    clone_state,
    *,
    leg="channel",
    source_channel_id: int | None = None,
    post_id_map: dict[Any, Any] | None = None,
    cursor: int = 0,
):
    before, fresh_source = await _fresh_profile(tg, source)
    after, fresh_destination = await _fresh_profile(tg, destination)
    differences = []
    for key in _FULL_CHAT_DRIFT_FIELDS:
        left = _full_chat_field_value(
            key,
            getattr(before, key, None),
            side="source",
            leg=leg,
            source=source,
            clone_state=clone_state,
        )
        right = _full_chat_field_value(
            key,
            getattr(after, key, None),
            side="destination",
            leg=leg,
            source=source,
            clone_state=clone_state,
        )
        if left != right:
            differences.append({"leg": leg, "field": key})
    if getattr(before, "has_welcome_messages", False) and getattr(
        after, "has_welcome_messages", False
    ):
        reason = await _welcome_drift(tg, source, destination)
        if reason:
            differences.append(
                {"leg": leg, "field": "welcome_messages", "reason": reason}
            )
    differences.extend(_linked_chat_drift(before, after, clone_state, leg=leg))
    src_photo_id = getattr(getattr(source, "photo", None), "photo_id", None)
    recorded_avatar = clone_state.avatar_for(source.id)
    if _has_chat_photo(source) != _has_chat_photo(destination) or (
        recorded_avatar is not None
        and src_photo_id is not None
        and src_photo_id != recorded_avatar
    ):
        differences.append({"leg": leg, "field": "photo"})
    for key in (
        "color",
        "profile_color",
        "emoji_status",
        "default_banned_rights",
        "linked_community_id",
    ):
        if getattr(fresh_source, key, None) != getattr(fresh_destination, key, None):
            differences.append({"leg": leg, "field": key})
    if bool(getattr(getattr(source, "photo", None), "has_video", False)) != bool(
        getattr(getattr(destination, "photo", None), "has_video", False)
    ):
        differences.append({"leg": leg, "field": "video_avatar"})
    for key in (
        "signatures",
        "signature_profiles",
        "autotranslation",
        "noforwards",
        "forum",
        "forum_tabs",
        "forum_sidebar",
    ):
        if bool(getattr(source, key, None)) != bool(getattr(destination, key, None)):
            differences.append({"leg": leg, "field": key})
    if leg == "discussion" and getattr(destination, "title", None) not in (
        getattr(source, "title", None),
        attribution.destination_title(attribution.display_name(source)),
    ):
        differences.append({"leg": leg, "field": "title"})
    differences.extend(
        _pinned_drift(
            posts,
            copies,
            mapping,
            leg=leg,
            before_full=before,
            after_full=after,
            source_channel_id=source_channel_id,
            post_id_map=post_id_map,
            cursor=cursor,
        )
    )
    if leg == "channel" and clone_state.source_kind == "forum":
        differences.extend(
            await _forum_topics_drift(tg, source, destination, clone_state)
        )
    return differences


def _history_coverage(legs, clone_state, mismatches, degradations, missing):
    counts = {}
    for name, source, copies, mapping in legs:
        posts = name == "posts"
        cursor = clone_state.cursor if posts else clone_state.discussion_cursor
        source_ids = {
            m.id
            for m in source
            if not getattr(m, "action", None)
            and (
                posts
                or discussion.autoforward_post_id(m, clone_state.source_peer_id) is None
            )
        }
        pending = {sid for sid in source_ids if sid > cursor}
        present = {m.id for m in copies}
        paired = {sid for sid in source_ids - pending if mapping.get(sid) in present}
        problems = {
            r.get("source_id") for r in mismatches + missing if r["leg"] == name
        }
        changed = {r.get("source_id") for r in degradations if r["leg"] == name}
        counts[name] = {
            "source_items": len(source_ids),
            "paired": len(paired),
            "pending": len(pending),
            "unpaired": len(source_ids - pending - paired),
            "paired_with_mismatches": len(paired & problems),
            "paired_with_degradations": len(paired & changed),
            "paired_without_reported_differences": len(paired - problems - changed),
        }
    return counts


def _source_event(name, item):
    action = item.action
    row = {"leg": name, "source_id": item.id, "action": type(action).__name__}
    parent = _reply_msg_id(item)
    if parent:
        row["parent_id"] = parent
    if isinstance(
        action,
        (
            types.MessageActionPhoneCall,
            types.MessageActionConferenceCall,
            types.MessageActionGroupCall,
        ),
    ):
        for field_name in ("duration", "video", "missed", "active"):
            value = getattr(action, field_name, None)
            if value is not None:
                row[field_name] = value
        if getattr(action, "other_participants", None) is not None:
            row["participant_count"] = len(action.other_participants)
        if (
            isinstance(action, types.MessageActionPhoneCall)
            and action.reason is not None
        ):
            row["discard_reason"] = type(action.reason).__name__
    elif isinstance(
        action,
        (types.MessageActionPollAppendAnswer, types.MessageActionPollDeleteAnswer),
    ):
        row["option_hex"] = action.answer.option.hex()
    elif isinstance(action, types.MessageActionTodoCompletions):
        row.update(completed=len(action.completed), incompleted=len(action.incompleted))
    elif isinstance(action, types.MessageActionTodoAppendTasks):
        row["added"] = len(action.list)
        row["task_ids"] = [task.id for task in action.list]
    return row


def _build_discussion_anchors(
    src_comments: list[Any],
    dst_comments: list[Any],
    *,
    source_channel_id: int,
    dest_channel_id: int,
    clone_state: Any,
) -> tuple[dict[int, int], dict[int, frozenset[int]], dict[int, int]]:
    src_anchor_to_post: dict[int, int] = {}
    for item in src_comments:
        if (
            post_id := discussion.autoforward_post_id(item, source_channel_id)
        ) is not None:
            src_anchor_to_post[item.id] = post_id
    dst_post_to_anchor: dict[int, int] = {}
    dst_anchor_by_group: dict[int, list[int]] = defaultdict(list)
    for item in sorted(dst_comments, key=lambda m: m.id):
        if (
            post_id := discussion.autoforward_post_id(item, dest_channel_id)
        ) is not None:
            dst_post_to_anchor.setdefault(post_id, item.id)
            if (gid := getattr(item, "grouped_id", None)) is not None:
                dst_anchor_by_group[gid].append(item.id)
    dst_anchor_groups: dict[int, frozenset[int]] = {}
    for ids in dst_anchor_by_group.values():
        if len(ids) >= 2:
            group_set = frozenset(ids)
            for anchor_id in ids:
                dst_anchor_groups[anchor_id] = group_set
    resolved_anchor_map: dict[int, int] = {
        int(src_a): int(dst_a) for src_a, dst_a in clone_state.anchor_map.items()
    }
    for src_anchor_id, src_post_id in src_anchor_to_post.items():
        dst_post_id = clone_state.id_map.get(src_post_id)
        if (
            dst_post_id is not None
            and (dst_anchor_id := dst_post_to_anchor.get(dst_post_id)) is not None
        ):
            resolved_anchor_map[src_anchor_id] = dst_anchor_id
    return resolved_anchor_map, dst_anchor_groups, dst_post_to_anchor


async def verify_clone(
    tg,
    source: str,
    *,
    limit: int | None = None,
    hash_media: bool = False,
    fast_media: bool = False,
    incremental: bool = False,
) -> dict[str, Any]:
    """Independently read source and destination and report any fidelity drift."""
    me = await tg.get_me()
    source_entity, source_kind, _ = await resolve.resolve_source(
        tg, source, account_user_id=me.id
    )
    clone_state = state.load(state.resolve_slot(me.id, source_entity.id, source_kind))
    if clone_state is None or clone_state.destination_peer_id is None:
        raise PolicyError("clone is not initialized; run clone init first")
    destination = await resolve.resolve_destination(tg, clone_state.destination_peer_id)

    cache_session = (
        verify_cache.load(
            clone_state,
            verifier_digest_hex=_VERIFIER_DIGEST,
            mode=verify_cache.mode_key(
                complete_history=limit is None,
                hash_media=hash_media,
                fast_media=fast_media,
            ),
            complete_history=limit is None,
            allowed_unchecked_keys=_ALLOWED_UNCHECKED_CACHE_KEYS,
        )
        if incremental
        else None
    )

    dest_limit = None if limit is None else max(limit * 2, limit + 20)
    source_msgs, dest_msgs = await asyncio.gather(
        _collect_messages(tg, source_entity, limit=limit),
        _collect_messages(tg, destination, limit=dest_limit),
    )

    if limit is not None and source_msgs:
        oldest_checked_src = min(m.id for m in source_msgs)
        min_dest = min(
            (
                clone_state.id_map[s]
                for s in clone_state.id_map
                if s >= oldest_checked_src
            ),
            default=0,
        )
        dest_msgs = [m for m in dest_msgs if m.id >= min_dest]

    rewrite_webpage_url = None
    if clone_state.source_kind == "broadcast":
        source_msgs = [
            links.rewrite(m, source_entity, clone_state) for m in source_msgs
        ]

        def rewrite_webpage_url(url: str) -> str:
            return links.rewrite_url(url, source_entity, clone_state)

    posts_reply_ctx = _ReplyContext(
        source_peer_id=source_entity.id,
        dest_peer_id=destination.id,
        other_source_peer_id=clone_state.discussion_source_peer_id,
        other_dest_peer_id=clone_state.discussion_destination_peer_id,
        other_id_map=clone_state.discussion_id_map,
        topic_map=clone_state.topic_map,
    )
    posts_diff = diff_leg(
        leg_name="posts",
        source_messages=source_msgs,
        complete_history=limit is None,
        dest_messages=dest_msgs,
        id_map=clone_state.id_map,
        caption_rest_map=clone_state.caption_rest_map,
        edit_map=clone_state.edit_map,
        cursor=clone_state.cursor,
        extra_dest_ids=set(clone_state.topic_map.values()),
        source_kind=clone_state.source_kind,
        reply_ctx=posts_reply_ctx,
        me=me,
        hash_media=hash_media or fast_media,
        rewrite_webpage_url=rewrite_webpage_url,
        diff_cache=(
            cache_session.diff_leg("posts", source_msgs)
            if cache_session is not None
            else None
        ),
    )

    blocked_legs = set()
    if getattr(source_entity, "noforwards", False) or getattr(
        destination, "noforwards", False
    ):
        blocked_legs.add("posts")
    hash_legs = [
        ("posts", source_msgs, dest_msgs, clone_state.id_map | clone_state.edit_map)
    ]
    comments_checked = 0
    comments_audited = False
    pending_comments = 0
    missing = list(posts_diff["missing"])
    unexpected = list(posts_diff["unexpected"])
    mismatches = list(posts_diff["mismatches"])
    degradations = list(posts_diff["expected_degradations"])
    unchecked_totals: Counter[str] = Counter(posts_diff["unchecked_fields"])

    if (
        clone_state.comments == Comments.ENABLED
        and clone_state.discussion_source_peer_id is not None
        and clone_state.discussion_destination_peer_id is not None
    ):
        comments_audited = True
        src_group, dst_group = await asyncio.gather(
            tg.get_entity(types.PeerChannel(clone_state.discussion_source_peer_id)),
            discussion.destination_group(
                tg, clone_state.discussion_destination_peer_id
            ),
        )
        if getattr(src_group, "noforwards", False) or getattr(
            dst_group, "noforwards", False
        ):
            blocked_legs.add("discussion")
        src_comments, dst_comments = await asyncio.gather(
            _collect_messages(tg, src_group, limit=limit),
            _collect_messages(tg, dst_group, limit=dest_limit),
        )
        if limit is not None and src_comments:
            oldest_c = min(m.id for m in src_comments)
            min_dc = min(
                (
                    clone_state.discussion_id_map[s]
                    for s in clone_state.discussion_id_map
                    if s >= oldest_c
                ),
                default=0,
            )
            dst_comments = [m for m in dst_comments if m.id >= min_dc]

        resolved_anchor_map, dst_anchor_groups, dst_post_to_anchor = (
            _build_discussion_anchors(
                src_comments,
                dst_comments,
                source_channel_id=source_entity.id,
                dest_channel_id=destination.id,
                clone_state=clone_state,
            )
        )

        disc_reply_ctx = _ReplyContext(
            source_peer_id=clone_state.discussion_source_peer_id,
            dest_peer_id=clone_state.discussion_destination_peer_id,
            other_source_peer_id=source_entity.id,
            other_dest_peer_id=destination.id,
            other_id_map=clone_state.id_map,
            anchor_map=resolved_anchor_map,
            anchor_groups=dst_anchor_groups,
            dest_post_to_anchor=dst_post_to_anchor,
        )
        disc_diff = diff_leg(
            leg_name="discussion",
            source_messages=src_comments,
            complete_history=limit is None,
            dest_messages=dst_comments,
            id_map=clone_state.discussion_id_map,
            caption_rest_map=clone_state.discussion_caption_rest_map,
            edit_map=clone_state.discussion_edit_map,
            cursor=clone_state.discussion_cursor,
            skip_autoforward_from=source_entity.id,
            skip_dest_autoforward_from=destination.id,
            source_kind="megagroup",
            reply_ctx=disc_reply_ctx,
            me=me,
            hash_media=hash_media or fast_media,
            diff_cache=(
                cache_session.diff_leg("discussion", src_comments)
                if cache_session is not None
                else None
            ),
        )
        hash_legs.append(
            (
                "discussion",
                src_comments,
                dst_comments,
                clone_state.discussion_id_map | clone_state.discussion_edit_map,
            )
        )
        mismatches.extend(
            await _channel_drift(
                tg,
                src_group,
                dst_group,
                src_comments,
                dst_comments,
                resolved_anchor_map | clone_state.discussion_id_map,
                clone_state,
                leg="discussion",
                source_channel_id=source_entity.id,
                post_id_map=clone_state.id_map,
                cursor=clone_state.discussion_cursor,
            )
        )
        comments_checked = disc_diff["checked"]
        pending_comments = sum(
            1
            for m in src_comments
            if m.id > clone_state.discussion_cursor
            and not getattr(m, "action", None)
            and discussion.autoforward_post_id(m, source_entity.id) is None
        )
        missing.extend(disc_diff["missing"])
        unexpected.extend(disc_diff["unexpected"])
        mismatches.extend(disc_diff["mismatches"])
        degradations.extend(disc_diff["expected_degradations"])
        unchecked_totals.update(disc_diff["unchecked_fields"])

    expected_title = attribution.destination_title(
        attribution.display_name(source_entity)
    )
    title_ok = getattr(destination, "title", None) == expected_title
    if not title_ok:
        mismatches.append({"leg": "channel", "field": "title"})
    if clone_state.source_kind in ("broadcast", "forum", "megagroup"):
        mismatches.extend(
            await _channel_drift(
                tg,
                source_entity,
                destination,
                source_msgs,
                dest_msgs,
                clone_state.id_map,
                clone_state,
                cursor=clone_state.cursor,
            )
        )
    else:
        mismatches.extend(
            _pinned_drift(
                source_msgs,
                dest_msgs,
                clone_state.id_map,
                leg="posts",
                cursor=clone_state.cursor,
            )
        )
    hash_stats = {}
    hashed = False
    if hash_media or fast_media:
        if cache_session is not None:
            filtered_legs, media_plan = cache_session.prepare_media_legs(
                hash_legs,
                blocked_legs=blocked_legs,
                fast=fast_media,
                skip_cache_ids=_failed_pair_ids(missing, mismatches),
            )
            media_m_start = len(mismatches)
            counts = await media_hash.compare(
                tg,
                filtered_legs,
                mismatches,
                blocked_legs=blocked_legs,
                fast=fast_media,
            )
            cache_session.finish_media(
                media_plan,
                counts=counts,
                new_mismatches=mismatches[media_m_start:],
                fast=fast_media,
            )
            counts = cache_session.merge_media_counts(
                counts, media_plan, fast=fast_media
            )
        else:
            counts = await media_hash.compare(
                tg, hash_legs, mismatches, blocked_legs=blocked_legs, fast=fast_media
            )
        hash_stats["media_hashes"] = counts
        hashed = (
            bool(counts["matched"] or counts["different"])
            and not counts["unchecked"]
            and not counts.get("same_object")
        )
        if counts["unchecked"]:
            unchecked_totals["media_bytes"] += counts["unchecked"]
    incremental_stats = {}
    if cache_session is not None:
        cache_session.save(failed_ids=_failed_pair_ids(missing, mismatches))
        incremental_stats["incremental"] = cache_session.telemetry()
    ok = not missing and not unexpected and not mismatches
    report = {
        "ok": ok,
        "clone": {
            "id": clone_state.clone_id,
            "source": {
                "id": clone_state.source_peer_id,
                "title": attribution.display_name(source_entity),
                "kind": clone_state.source_kind,
            },
            "destination": {
                "id": destination.id,
                "title": getattr(destination, "title", None),
            },
        },
        "checked_posts": posts_diff["checked"],
        "checked_comments": comments_checked,
        "missing": missing,
        "unexpected": unexpected,
        "mismatches": mismatches,
        "expected_degradations": degradations,
        "metadata": {
            "source_events": [
                _source_event(name, item)
                for name, history, _, _ in hash_legs
                for item in history
                if getattr(item, "action", None) is not None
            ],
            "pending_posts": sum(
                1
                for m in source_msgs
                if m.id > clone_state.cursor and not getattr(m, "action", None)
            ),
            **hash_stats,
            **incremental_stats,
            "pending_comments": pending_comments,
            "sample_limit": limit,
            "title_ok": title_ok,
            "expected_title": expected_title,
            "pinned_dest_id": clone_state.pinned_dest_id,
            "topics_mapped": len(clone_state.topic_map),
            "unchecked_fields": dict(sorted(unchecked_totals.items())),
            "coverage": {
                "histories": _history_coverage(
                    hash_legs, clone_state, mismatches, degradations, missing
                ),
                "rendering_checked": False,
                "complete_history": limit is None,
                "comments_checked": comments_audited,
                "comments_mode": str(clone_state.comments),
                "media_bytes_hashed": hashed,
                "verified_message_fields": list(_VERIFIED_MESSAGE_FIELDS),
                "unchecked_message_fields": list(_UNCHECKED_MESSAGE_FIELDS),
            },
        },
    }
    if not ok:
        raise PartialFailure(
            f"clone verify found {len(missing)} missing, "
            f"{len(unexpected)} unexpected, {len(mismatches)} mismatch(es)",
            report,
            cause=PolicyError("clone verification failed"),
        )
    return report
