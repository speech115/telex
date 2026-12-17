"""Safe on-disk digest cache for incremental `tg clone verify` runs.

Stores only cryptographic pair fingerprints and non-sensitive aggregate counts
under ``<state>/clones/<clone_id>-verify-cache.json`` (mode ``0600``, written
atomically via ``tgcli.atomic.replace_text``). Private message text, captions,
usernames, titles, quotes, URLs, filenames, and raw media bytes are never
written to disk.

Any schema mismatch, corruption, clone identity change, mode mismatch, missing
target, unknown TL field, or ambiguity fails closed to full verification.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from telethon.tl import types

from tgcli import atomic, media_extract
from tgcli.clone import fast_media, media_hash, state, topics
from tgcli.output import note

CACHE_VERSION = 1
VALID_LEGS = ("posts", "discussion")
VALID_MODES = frozenset(
    {
        "complete:none",
        "complete:fast_media",
        "complete:hash_media",
        "sampled:none",
        "sampled:fast_media",
        "sampled:hash_media",
    }
)
_HEX64_CHARS = frozenset("0123456789abcdef")
_STRIP_VOLATILE_KEYS = frozenset({"file_reference"})
_EXTRA_READ_FIELDS = ("id", "peer_id", "noforwards", "edit_date", "action")


class _UncacheableError(Exception):
    """Raised when a live value cannot be canonically fingerprinted."""


def path_for(clone_id: str) -> Path:
    """Sidecar cache path for a clone slot."""
    return state.clones_dir() / f"{clone_id}-verify-cache.json"


def mode_key(*, complete_history: bool, hash_media: bool, fast_media: bool) -> str:
    """Strict isolation key separating history scope and media verification mode."""
    scope = "complete" if complete_history else "sampled"
    media = "fast_media" if fast_media else ("hash_media" if hash_media else "none")
    return f"{scope}:{media}"


def _is_hex64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _HEX64_CHARS for ch in value)
    )


def _is_plain_int(value: object) -> bool:
    return type(value) is int


def _is_populated(value: object) -> bool:
    return not (value is None or value is False or value == "" or value == [])


def _canonicalize(
    value: Any, *, strip_keys: frozenset[str] = _STRIP_VOLATILE_KEYS
) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if _is_plain_int(value):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return {"__t__": "float", "v": repr(value)}
        return {"__t__": "float", "v": repr(value)}
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__t__": "bytes", "v": bytes(value).hex()}
    if isinstance(value, datetime):
        return {"__t__": "dt", "v": value.isoformat()}
    if isinstance(value, list):
        return {
            "__t__": "list",
            "v": [_canonicalize(item, strip_keys=strip_keys) for item in value],
        }
    if isinstance(value, tuple):
        return {
            "__t__": "tuple",
            "v": [_canonicalize(item, strip_keys=strip_keys) for item in value],
        }
    if isinstance(value, (set, frozenset)):
        encoded = sorted(
            json.dumps(
                _canonicalize(item, strip_keys=strip_keys),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            for item in value
        )
        return {"__t__": "set", "v": encoded}
    if isinstance(value, dict):
        items = []
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            if not isinstance(k, (str, int, bool)) and k is not None:
                raise _UncacheableError("non-primitive dict key")
            key_str = str(k)
            if key_str in strip_keys:
                continue
            items.append([key_str, _canonicalize(v, strip_keys=strip_keys)])
        return {"__t__": "dict", "v": items}
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        raw = to_dict()
        if not isinstance(raw, dict):
            raise _UncacheableError("to_dict did not return dict")
        tag = f"tl:{type(value).__module__}.{type(value).__qualname__}"
        return {"__t__": tag, "v": _canonicalize(raw, strip_keys=strip_keys)}
    raise _UncacheableError(f"uncacheable type {type(value).__name__}")


def _sha256_canonical(payload: Any) -> str:
    encoded = json.dumps(
        _canonicalize(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verifier_digest(
    *,
    message_field_audit: Mapping[str, str],
    auto_detected_entities: Iterable[str],
    degradable_labels: Mapping[Any, str],
    entity_policy: Mapping[type, Any],
) -> str:
    """Stable digest of verifier rules so rule changes invalidate prior caches."""
    payload = {
        "cache_version": CACHE_VERSION,
        "message_field_audit": sorted(message_field_audit.items()),
        "auto_detected_entities": sorted(auto_detected_entities),
        "degradable_labels": sorted((str(k), v) for k, v in degradable_labels.items()),
        "entity_policy": sorted(
            (cls.__name__, str(pol)) for cls, pol in entity_policy.items()
        ),
    }
    return _sha256_canonical(payload)


def clone_identity_digest(clone_state: state.CloneState) -> str:
    """Stable digest binding the cache to a single clone incarnation and peer layout."""
    payload = {
        "clone_id": clone_state.clone_id,
        "account_user_id": clone_state.account_user_id,
        "source_peer_id": clone_state.source_peer_id,
        "source_kind": clone_state.source_kind,
        "destination_peer_id": clone_state.destination_peer_id,
        "destination_kind": clone_state.destination_kind,
        "created_at": clone_state.created_at,
        "creation_marker": clone_state.creation_marker,
        "comments": str(clone_state.comments),
        "discussion_source_peer_id": clone_state.discussion_source_peer_id,
        "discussion_destination_peer_id": clone_state.discussion_destination_peer_id,
    }
    return _sha256_canonical(payload)


def _message_payload(
    msg: Any,
    *,
    verified_fields: tuple[str, ...],
    unchecked_fields: tuple[str, ...],
    audit_keys: frozenset[str],
) -> dict[str, Any]:
    to_dict = getattr(msg, "to_dict", None)
    raw = to_dict() if callable(to_dict) else {}
    if not isinstance(raw, dict):
        raise _UncacheableError("message to_dict is not a dict")
    for key in set(raw) - audit_keys - {"_"}:
        if _is_populated(raw.get(key)):
            raise _UncacheableError(f"unknown populated field {key}")
    fields_data: dict[str, Any] = {}
    for name in _EXTRA_READ_FIELDS:
        fields_data[name] = getattr(msg, name, None)
    for name in verified_fields:
        fields_data[name] = getattr(msg, name, None)
    unchecked_flags = {
        name: _is_populated(getattr(msg, name, None)) for name in unchecked_fields
    }
    return {
        "type": f"{type(msg).__module__}.{type(msg).__qualname__}",
        "fields": fields_data,
        "unchecked": unchecked_flags,
    }


def _reply_msg_id(message: Any) -> int | None:
    header = getattr(message, "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return None
    return getattr(header, "reply_to_msg_id", None)


def _reply_deps_payload(
    *,
    leg_name: str,
    source_kind: str,
    src: Any,
    orig_dst: Any,
    id_map: Mapping[Any, Any],
    dest_by_id: Mapping[int, Any],
    source_ids: set[int] | frozenset[int],
    complete_history: bool,
    reply_ctx: Any,
) -> dict[str, Any]:
    deps: dict[str, Any] = {
        "source_peer_id": reply_ctx.source_peer_id,
        "dest_peer_id": reply_ctx.dest_peer_id,
        "other_source_peer_id": reply_ctx.other_source_peer_id,
        "other_dest_peer_id": reply_ctx.other_dest_peer_id,
    }
    if source_kind == "forum" and leg_name == "posts":
        src_topic = topics.topic_id_of(src)
        deps["forum_expected_topic"] = (
            topics.GENERAL_TOPIC_ID
            if src_topic == topics.GENERAL_TOPIC_ID
            else reply_ctx.topic_map.get(src_topic)
        )
    src_header = getattr(src, "reply_to", None)
    if isinstance(src_header, types.MessageReplyHeader):
        parent_id = src_header.reply_to_msg_id
        top_id = src_header.reply_to_top_id
        anchor_parent = (
            reply_ctx.anchor_map.get(parent_id) if parent_id is not None else None
        )
        other_mapped = (
            reply_ctx.other_id_map.get(parent_id) if parent_id is not None else None
        )
        other_anchor = (
            reply_ctx.dest_post_to_anchor.get(other_mapped)
            if other_mapped is not None
            else None
        )
        top_anchor = reply_ctx.anchor_map.get(top_id) if top_id is not None else None
        deps["header_deps"] = {
            "in_leg_mapped": id_map.get(parent_id) if parent_id is not None else None,
            "parent_in_source": (
                (parent_id in source_ids)
                if complete_history and parent_id is not None
                else None
            ),
            "anchor_parent": anchor_parent,
            "anchor_parent_group": (
                sorted(reply_ctx.anchor_groups[anchor_parent])
                if anchor_parent is not None
                and anchor_parent in reply_ctx.anchor_groups
                else None
            ),
            "other_mapped": other_mapped,
            "other_anchor": other_anchor,
            "other_anchor_group": (
                sorted(reply_ctx.anchor_groups[other_anchor])
                if other_anchor is not None and other_anchor in reply_ctx.anchor_groups
                else None
            ),
            "top_anchor": top_anchor,
            "top_anchor_group": (
                sorted(reply_ctx.anchor_groups[top_anchor])
                if top_anchor is not None and top_anchor in reply_ctx.anchor_groups
                else None
            ),
            "top_mapped": id_map.get(top_id) if top_id is not None else None,
            "top_topic": reply_ctx.topic_map.get(top_id)
            if top_id is not None
            else None,
        }
    dst_parent_id = _reply_msg_id(orig_dst)
    if dst_parent_id is not None:
        parent_msg = dest_by_id.get(dst_parent_id)
        deps["dst_parent"] = (
            None
            if parent_msg is None
            else {
                "id": parent_msg.id,
                "message": getattr(parent_msg, "message", None),
                "media": getattr(parent_msg, "media", None),
            }
        )
    return deps


def diff_pair_fingerprint(
    *,
    leg_name: str,
    source_kind: str,
    allow_speaker: bool,
    complete_history: bool,
    hash_media: bool,
    src: Any,
    orig_dest_id: int,
    orig_dst: Any,
    edit_id: int | None,
    edit_dst: Any | None,
    rest_id: int | None,
    rest_msg: Any | None,
    is_album_leading: bool,
    album_has_invert: bool,
    album_lead_dst: Any | None,
    id_map: Mapping[Any, Any],
    dest_by_id: Mapping[int, Any],
    source_ids: set[int] | frozenset[int],
    reply_ctx: Any,
    rewrite_webpage_url: Any,
    expected_speaker: Any,
    expected_forward: Any,
    verified_fields: tuple[str, ...],
    unchecked_fields: tuple[str, ...],
    audit_keys: frozenset[str],
) -> str | None:
    """Stable SHA-256 fingerprint for one diff_leg pair and its dependencies."""
    try:
        src_media = getattr(src, "media", None)
        rewritten_url = None
        if (
            rewrite_webpage_url is not None
            and isinstance(src_media, types.MessageMediaWebPage)
            and isinstance(src_media.webpage, types.WebPage)
            and isinstance(getattr(src_media.webpage, "url", None), str)
            and src_media.webpage.url
        ):
            rewritten_url = rewrite_webpage_url(src_media.webpage.url)
        payload = {
            "leg": leg_name,
            "source_kind": source_kind,
            "allow_speaker": allow_speaker,
            "complete_history": complete_history,
            "hash_media": hash_media,
            "orig_dest_id": orig_dest_id,
            "edit_id": edit_id,
            "rest_id": rest_id,
            "src": _message_payload(
                src,
                verified_fields=verified_fields,
                unchecked_fields=unchecked_fields,
                audit_keys=audit_keys,
            ),
            "orig_dst": _message_payload(
                orig_dst,
                verified_fields=verified_fields,
                unchecked_fields=unchecked_fields,
                audit_keys=audit_keys,
            ),
            "edit_dst": (
                None
                if edit_dst is None
                else _message_payload(
                    edit_dst,
                    verified_fields=verified_fields,
                    unchecked_fields=unchecked_fields,
                    audit_keys=audit_keys,
                )
            ),
            "rest_msg": (
                None
                if rest_msg is None
                else _message_payload(
                    rest_msg,
                    verified_fields=verified_fields,
                    unchecked_fields=unchecked_fields,
                    audit_keys=audit_keys,
                )
            ),
            "expected_speaker": (
                None
                if expected_speaker is None
                else (expected_speaker.lead, expected_speaker.text)
            ),
            "expected_forward": (
                None
                if expected_forward is None
                else (expected_forward.lead, expected_forward.text)
            ),
            "album": {
                "is_leading": is_album_leading,
                "has_invert": album_has_invert,
                "lead_reply_to": (
                    None
                    if album_lead_dst is None
                    else getattr(album_lead_dst, "reply_to", None)
                ),
            },
            "reply_deps": _reply_deps_payload(
                leg_name=leg_name,
                source_kind=source_kind,
                src=src,
                orig_dst=orig_dst,
                id_map=id_map,
                dest_by_id=dest_by_id,
                source_ids=source_ids,
                complete_history=complete_history,
                reply_ctx=reply_ctx,
            ),
            "rewritten_webpage_url": rewritten_url,
        }
        return _sha256_canonical(payload)
    except _UncacheableError:
        return None


def _attachment_identity(file: Any) -> tuple[Any, ...] | None:
    if isinstance(file, types.Photo):
        size = media_extract.photo_best_byte_size(file)
        best = media_extract.best_photo_size(file)
        if best is None or not size or size < 0:
            return None
        return (
            "Photo",
            file.id,
            file.access_hash,
            file.dc_id,
            best.type,
            size,
            getattr(best, "w", None),
            getattr(best, "h", None),
        )
    if isinstance(file, types.Document):
        size = file.size
        if not size or size < 0:
            return None
        return (
            "Document",
            file.id,
            file.access_hash,
            file.dc_id,
            size,
            (getattr(file, "mime_type", None) or "").lower(),
        )
    return None


def _is_same_object(x: Any, y: Any) -> bool:
    if type(x) is not type(y):
        return False
    a = fast_media._location(x)
    b = fast_media._location(y)
    if not a or not b or a[1] != b[1]:
        return False
    return bool(
        x.id == y.id and x.dc_id == y.dc_id and a[0].thumb_size == b[0].thumb_size
    )


@dataclass(frozen=True)
class MediaPairSpec:
    fp: str
    attachment_count: int
    same_object_count: int


def media_pair_spec(
    *,
    leg_name: str,
    media_mode: str,
    src: Any,
    dest_id: int,
    target: Any | None,
    blocked: bool,
) -> MediaPairSpec | None:
    """Stable media fingerprint for one pair, or None when it must run live."""
    original = dict(media_hash.attachments(src))
    copied = dict(media_hash.attachments(target))
    if not original and not copied:
        return MediaPairSpec(fp="", attachment_count=0, same_object_count=0)
    if (
        target is None
        or blocked
        or media_hash._restricted(src)
        or media_hash._restricted(target)
        or set(original) != set(copied)
    ):
        return None
    orig_specs: list[tuple[str, tuple[Any, ...]]] = []
    copy_specs: list[tuple[str, tuple[Any, ...]]] = []
    same_count = 0
    for key in sorted(original):
        orig_file = original[key]
        copy_file = copied[key]
        orig_id = _attachment_identity(orig_file)
        copy_id = _attachment_identity(copy_file)
        if orig_id is None or copy_id is None:
            return None
        orig_specs.append((key, orig_id))
        copy_specs.append((key, copy_id))
        if _is_same_object(orig_file, copy_file):
            same_count += 1
    try:
        fp = _sha256_canonical(
            {
                "leg": leg_name,
                "media_mode": media_mode,
                "src_id": src.id,
                "dest_id": dest_id,
                "blocked": blocked,
                "original": orig_specs,
                "copied": copy_specs,
            }
        )
    except _UncacheableError:
        return None
    return MediaPairSpec(
        fp=fp, attachment_count=len(original), same_object_count=same_count
    )


def _validate_diff_bucket(
    raw: Any, allowed_unchecked_keys: frozenset[str]
) -> dict[str, dict[str, Any]] | None:
    if not isinstance(raw, dict):
        return None
    validated: dict[str, dict[str, Any]] = {}
    for src_id_str, entry in raw.items():
        if not isinstance(src_id_str, str) or not src_id_str.isdigit():
            return None
        if not isinstance(entry, dict) or set(entry) != {"fp", "unchecked"}:
            return None
        fp = entry["fp"]
        unchecked = entry["unchecked"]
        if not _is_hex64(fp) or not isinstance(unchecked, dict):
            return None
        clean_unchecked: dict[str, int] = {}
        for field_name, count in unchecked.items():
            if (
                not isinstance(field_name, str)
                or field_name not in allowed_unchecked_keys
                or not _is_plain_int(count)
                or count <= 0
            ):
                return None
            clean_unchecked[field_name] = count
        validated[src_id_str] = {"fp": fp, "unchecked": clean_unchecked}
    return validated


def _validate_media_bucket(raw: Any, *, mode: str) -> dict[str, dict[str, Any]] | None:
    if not isinstance(raw, dict):
        return None
    is_fast = mode.endswith(":fast_media")
    is_none = mode.endswith(":none")
    if is_none and raw:
        return None
    validated: dict[str, dict[str, Any]] = {}
    for src_id_str, entry in raw.items():
        if not isinstance(src_id_str, str) or not src_id_str.isdigit():
            return None
        if not isinstance(entry, dict) or set(entry) != {
            "fp",
            "matched",
            "same_object",
            "server_hashes",
            "downloaded",
        }:
            return None
        fp = entry["fp"]
        matched = entry["matched"]
        same_object = entry["same_object"]
        server_hashes = entry["server_hashes"]
        downloaded = entry["downloaded"]
        if (
            not _is_hex64(fp)
            or not _is_plain_int(matched)
            or matched <= 0
            or not _is_plain_int(same_object)
            or same_object < 0
            or not _is_plain_int(server_hashes)
            or server_hashes < 0
            or not _is_plain_int(downloaded)
            or downloaded < 0
        ):
            return None
        if is_fast:
            if same_object + server_hashes + downloaded != matched:
                return None
        elif same_object != 0 or server_hashes != 0 or downloaded != 0:
            return None
        validated[src_id_str] = {
            "fp": fp,
            "matched": matched,
            "same_object": same_object,
            "server_hashes": server_hashes,
            "downloaded": downloaded,
        }
    return validated


def _empty_mode_bucket() -> dict[str, dict[str, dict[str, Any]]]:
    return {
        "diff": {leg: {} for leg in VALID_LEGS},
        "media": {leg: {} for leg in VALID_LEGS},
    }


def _validate_modes(
    raw_modes: Any, allowed_unchecked_keys: frozenset[str]
) -> dict[str, dict[str, dict[str, dict[str, Any]]]] | None:
    if not isinstance(raw_modes, dict):
        return None
    validated: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for mode, bucket in raw_modes.items():
        if mode not in VALID_MODES or not isinstance(bucket, dict):
            return None
        if set(bucket) != {"diff", "media"}:
            return None
        diff_legs = bucket["diff"]
        media_legs = bucket["media"]
        if (
            not isinstance(diff_legs, dict)
            or not isinstance(media_legs, dict)
            or set(diff_legs) != set(VALID_LEGS)
            or set(media_legs) != set(VALID_LEGS)
        ):
            return None
        clean_diff: dict[str, dict[str, Any]] = {}
        clean_media: dict[str, dict[str, Any]] = {}
        for leg in VALID_LEGS:
            v_diff = _validate_diff_bucket(diff_legs[leg], allowed_unchecked_keys)
            v_media = _validate_media_bucket(media_legs[leg], mode=mode)
            if v_diff is None or v_media is None:
                return None
            clean_diff[leg] = v_diff
            clean_media[leg] = v_media
        validated[mode] = {"diff": clean_diff, "media": clean_media}
    return validated


@dataclass
class DiffLegCache:
    session: CacheSession
    leg_name: str
    existing: dict[str, dict[str, Any]]
    inspected_min_id: int | None
    seen_ids: set[int] = field(default_factory=set)
    next_entries: dict[str, dict[str, Any]] = field(default_factory=dict)

    def lookup(self, src_id: int, fp: str) -> dict[str, int] | None:
        entry = self.existing.get(str(src_id))
        if entry is None or entry["fp"] != fp:
            return None
        return dict(entry["unchecked"])

    def record_hit(self, src_id: int, fp: str, unchecked: dict[str, int]) -> None:
        self.seen_ids.add(src_id)
        self.next_entries[str(src_id)] = {"fp": fp, "unchecked": dict(unchecked)}
        self.session.pairs_cached += 1

    def record_checked(
        self,
        src_id: int,
        fp: str | None,
        unchecked: Counter[str],
        *,
        clean: bool,
    ) -> None:
        self.seen_ids.add(src_id)
        self.session.pairs_checked += 1
        if not clean or fp is None:
            return
        clean_unchecked: dict[str, int] = {}
        for key, count in unchecked.items():
            if key not in self.session.allowed_unchecked_keys or count <= 0:
                return
            clean_unchecked[key] = int(count)
        self.next_entries[str(src_id)] = {"fp": fp, "unchecked": clean_unchecked}

    def invalidate_ids(self, src_ids: Iterable[int]) -> None:
        for src_id in src_ids:
            self.next_entries.pop(str(src_id), None)


@dataclass
class _MediaLegPlan:
    leg_name: str
    inspected_min_id: int | None
    seen_ids: set[int]
    hit_entries: dict[int, dict[str, Any]]
    checked_specs: dict[int, MediaPairSpec]


@dataclass
class CacheSession:
    clone_id: str
    verifier_digest: str
    clone_identity_digest: str
    mode_key: str
    complete_history: bool
    allowed_unchecked_keys: frozenset[str]
    modes: dict[str, dict[str, dict[str, dict[str, Any]]]]
    fallback_reason: str | None
    pairs_cached: int = 0
    pairs_checked: int = 0
    media_pairs_cached: int = 0
    media_pairs_checked: int = 0
    media_attachments_cached: int = 0
    _diff_legs: dict[str, DiffLegCache] = field(default_factory=dict)
    _media_updates: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)

    @property
    def media_mode(self) -> str:
        return self.mode_key.split(":", 1)[1]

    def diff_leg(self, leg_name: str, source_messages: list[Any]) -> DiffLegCache:
        bucket = self.modes.get(self.mode_key)
        existing = bucket["diff"][leg_name] if bucket is not None else {}
        inspected_min = min((m.id for m in source_messages), default=None)
        tracker = DiffLegCache(
            session=self,
            leg_name=leg_name,
            existing=existing,
            inspected_min_id=inspected_min,
        )
        self._diff_legs[leg_name] = tracker
        return tracker

    def prepare_media_legs(
        self,
        hash_legs: Sequence[tuple[str, list[Any], list[Any], Mapping[Any, Any]]],
        *,
        blocked_legs: set[str],
        fast: bool,
        skip_cache_ids: set[tuple[str, int]],
    ) -> tuple[
        list[tuple[str, list[Any], list[Any], Mapping[Any, Any]]], list[_MediaLegPlan]
    ]:
        bucket = self.modes.get(self.mode_key)
        filtered_legs: list[tuple[str, list[Any], list[Any], Mapping[Any, Any]]] = []
        plans: list[_MediaLegPlan] = []
        for leg_name, src_list, dst_list, mapping in hash_legs:
            existing = bucket["media"][leg_name] if bucket is not None else {}
            dst_by_id = {m.id: m for m in dst_list}
            blocked = leg_name in blocked_legs
            uncached_src: list[Any] = []
            hit_entries: dict[int, dict[str, Any]] = {}
            checked_specs: dict[int, MediaPairSpec] = {}
            seen_ids: set[int] = set()
            for src in src_list:
                seen_ids.add(src.id)
                dest_id = mapping.get(src.id)
                if not dest_id:
                    continue
                target = dst_by_id.get(dest_id)
                spec = media_pair_spec(
                    leg_name=leg_name,
                    media_mode=self.media_mode,
                    src=src,
                    dest_id=dest_id,
                    target=target,
                    blocked=blocked,
                )
                if spec is not None and spec.attachment_count == 0:
                    continue
                if spec is None:
                    uncached_src.append(src)
                    self.media_pairs_checked += 1
                    continue
                cached = (
                    None
                    if (leg_name, src.id) in skip_cache_ids
                    else existing.get(str(src.id))
                )
                if (
                    cached is not None
                    and cached["fp"] == spec.fp
                    and cached["matched"] == spec.attachment_count
                    and (not fast or cached["same_object"] == spec.same_object_count)
                ):
                    hit_entries[src.id] = dict(cached)
                    self.media_pairs_cached += 1
                    self.media_attachments_cached += cached["matched"]
                    continue
                uncached_src.append(src)
                checked_specs[src.id] = spec
                self.media_pairs_checked += 1
            filtered_legs.append((leg_name, uncached_src, dst_list, mapping))
            plans.append(
                _MediaLegPlan(
                    leg_name=leg_name,
                    inspected_min_id=min((m.id for m in src_list), default=None),
                    seen_ids=seen_ids,
                    hit_entries=hit_entries,
                    checked_specs=checked_specs,
                )
            )
        return filtered_legs, plans

    def finish_media(
        self,
        plans: list[_MediaLegPlan],
        *,
        counts: Mapping[str, int],
        new_mismatches: list[dict[str, Any]],
        fast: bool,
    ) -> None:
        failed_media = {
            (row["leg"], row["source_id"])
            for row in new_mismatches
            if row.get("field") == "media_sha256"
        }
        batch_server = counts.get("server_hashes", 0)
        batch_downloaded = counts.get("downloaded", 0)
        ambiguous_non_same = fast and batch_server > 0 and batch_downloaded > 0
        bucket = self.modes.get(self.mode_key)
        for plan in plans:
            existing = bucket["media"][plan.leg_name] if bucket is not None else {}
            next_leg = self._preserve_outside_window(
                existing, plan.inspected_min_id, plan.seen_ids
            )
            for src_id, entry in plan.hit_entries.items():
                next_leg[str(src_id)] = dict(entry)
            for src_id, spec in plan.checked_specs.items():
                if (plan.leg_name, src_id) in failed_media:
                    continue
                if fast:
                    non_same = spec.attachment_count - spec.same_object_count
                    if non_same > 0 and ambiguous_non_same:
                        continue
                    sh = non_same if (non_same > 0 and batch_downloaded == 0) else 0
                    dl = non_same if (non_same > 0 and batch_server == 0) else 0
                    next_leg[str(src_id)] = {
                        "fp": spec.fp,
                        "matched": spec.attachment_count,
                        "same_object": spec.same_object_count,
                        "server_hashes": sh,
                        "downloaded": dl,
                    }
                else:
                    next_leg[str(src_id)] = {
                        "fp": spec.fp,
                        "matched": spec.attachment_count,
                        "same_object": 0,
                        "server_hashes": 0,
                        "downloaded": 0,
                    }
            self._media_updates[plan.leg_name] = next_leg

    def merge_media_counts(
        self,
        counts: Mapping[str, int],
        plans: list[_MediaLegPlan],
        *,
        fast: bool,
    ) -> dict[str, int]:
        merged = dict(counts)
        for plan in plans:
            for entry in plan.hit_entries.values():
                merged["matched"] += entry["matched"]
                if fast:
                    merged["same_object"] += entry["same_object"]
                    merged["server_hashes"] += entry["server_hashes"]
                    merged["downloaded"] += entry["downloaded"]
        return merged

    def _preserve_outside_window(
        self,
        existing: dict[str, dict[str, Any]],
        inspected_min_id: int | None,
        seen_ids: set[int],
    ) -> dict[str, dict[str, Any]]:
        if self.complete_history:
            return {}
        preserved: dict[str, dict[str, Any]] = {}
        for src_id_str, entry in existing.items():
            src_id = int(src_id_str)
            if src_id in seen_ids:
                continue
            if inspected_min_id is not None and src_id >= inspected_min_id:
                continue
            preserved[src_id_str] = dict(entry)
        return preserved

    def save(self, *, failed_ids: set[tuple[str, int]]) -> None:
        updated_modes = {
            mode: {
                "diff": {leg: dict(entries) for leg, entries in bucket["diff"].items()},
                "media": {
                    leg: dict(entries) for leg, entries in bucket["media"].items()
                },
            }
            for mode, bucket in self.modes.items()
        }
        active = updated_modes.setdefault(self.mode_key, _empty_mode_bucket())
        for leg_name in VALID_LEGS:
            tracker = self._diff_legs.get(leg_name)
            if tracker is not None:
                preserved = self._preserve_outside_window(
                    tracker.existing, tracker.inspected_min_id, tracker.seen_ids
                )
                preserved.update(tracker.next_entries)
                active["diff"][leg_name] = preserved
            elif self.complete_history:
                active["diff"][leg_name] = {}
            if leg_name in self._media_updates:
                active["media"][leg_name] = self._media_updates[leg_name]
            elif self.complete_history and self.media_mode == "none":
                active["media"][leg_name] = {}
            elif self.complete_history and leg_name not in self._diff_legs:
                active["media"][leg_name] = {}

        for leg_name, src_id in failed_ids:
            if leg_name not in VALID_LEGS:
                continue
            key = str(src_id)
            for bucket in updated_modes.values():
                bucket["diff"][leg_name].pop(key, None)
                bucket["media"][leg_name].pop(key, None)

        payload = {
            "version": CACHE_VERSION,
            "verifier_digest": self.verifier_digest,
            "clone_identity_digest": self.clone_identity_digest,
            "modes": updated_modes,
        }
        serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        try:
            state.ensure_clones_dir()
            atomic.replace_text(path_for(self.clone_id), serialized, mode=0o600)
        except OSError as exc:
            note(f"warning: could not save verify cache: {exc}")

    def telemetry(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "cache_hit": self.fallback_reason is None,
            "pairs_cached": self.pairs_cached,
            "pairs_checked": self.pairs_checked,
            "media_pairs_cached": self.media_pairs_cached,
            "media_pairs_checked": self.media_pairs_checked,
            "media_attachments_cached": self.media_attachments_cached,
            "fallback_reason": self.fallback_reason,
        }


def load(
    clone_state: state.CloneState,
    *,
    verifier_digest_hex: str,
    mode: str,
    complete_history: bool,
    allowed_unchecked_keys: frozenset[str],
) -> CacheSession:
    """Load and validate the per-clone verify cache; fall back cleanly on doubt."""
    identity = clone_identity_digest(clone_state)
    cache_file = path_for(clone_state.clone_id)
    fallback_reason: str | None = None
    modes: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}

    if not cache_file.exists():
        fallback_reason = "missing_cache"
    else:
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            fallback_reason = "corrupt_cache"
        else:
            if not isinstance(raw, dict) or set(raw) != {
                "version",
                "verifier_digest",
                "clone_identity_digest",
                "modes",
            }:
                fallback_reason = "corrupt_cache"
            elif (
                not _is_plain_int(raw["version"])
                or not _is_hex64(raw["verifier_digest"])
                or not _is_hex64(raw["clone_identity_digest"])
            ):
                fallback_reason = "corrupt_cache"
            elif (
                raw["version"] != CACHE_VERSION
                or raw["verifier_digest"] != verifier_digest_hex
            ):
                fallback_reason = "version_mismatch"
            elif raw["clone_identity_digest"] != identity:
                fallback_reason = "identity_mismatch"
            else:
                validated = _validate_modes(raw["modes"], allowed_unchecked_keys)
                if validated is None:
                    fallback_reason = "corrupt_cache"
                else:
                    modes = validated
                    if mode not in modes:
                        fallback_reason = "mode_mismatch"

    return CacheSession(
        clone_id=clone_state.clone_id,
        verifier_digest=verifier_digest_hex,
        clone_identity_digest=identity,
        mode_key=mode,
        complete_history=complete_history,
        allowed_unchecked_keys=allowed_unchecked_keys,
        modes=modes,
        fallback_reason=fallback_reason,
    )
