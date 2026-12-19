"""Per-clone state with fail-closed validation.

Public seam: ``CloneState``, ``load``, ``save``, ``supersede``, ``clone_id``,
``path_for``, ``slot_lock``. Storage is SQLite/WAL via ``clone.statedb``.

Slot invariants:

- S1. One writer per slot across session roles (``slot_lock``).
- S2. Every saved state loads: ``load`` rejects impossible combinations
  (comments on a non-broadcast source, phase-2 progress without comments, a
  pin both set and occupied). ``save`` does not validate, so writers keep
  these by construction.
- S3. A destination is created at most once: the creation marker is saved
  before ``CreateChannel``, so a crash after it adopts the channel.
- S4. ``--replace`` supersedes only the state its preview showed; a retried
  commit that finds another state resumes it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

from telex import trace
from telex.clone import statedb
from telex.clone.ids import DestCommentId, DestPostId, SourceCommentId, SourcePostId
from telex.clone.statedb import MapTable, Pending
from telex.errors import PolicyError
from telex.output import note
from telex.state_paths import ensure_state_dir, state_dir

VERSION = 2
_TL_INT_MAX = 2_147_483_647


def _now() -> datetime:
    return datetime.now(UTC)


_PEER_CLASS = {
    "dialog": "user",
    "basic": "chat",
    "broadcast": "channel",
    "megagroup": "channel",
    "forum": "channel",
}


def clone_id(account_user_id: int, source_peer_id: int, source_kind: str) -> str:
    """Peer-class-aware clone identity."""
    return peer_clone_id(account_user_id, _PEER_CLASS[source_kind], source_peer_id)


def peer_clone_id(account_user_id: int, peer_class: str, source_peer_id: int) -> str:
    """The identity from a peer class (`user`, `chat`, `channel`) alone, for a
    caller that holds an input peer and not yet the source's kind."""
    identity = f"{account_user_id}:{peer_class}:{source_peer_id}".encode()
    return hashlib.sha256(identity).hexdigest()


def _kind_blind_clone_id(account_user_id: int, source_peer_id: int) -> str:
    """Pre-kind-aware identity; import-only migration lookup."""
    identity = f"{account_user_id}:{source_peer_id}".encode()
    return hashlib.sha256(identity).hexdigest()


def clones_dir() -> Path:
    return state_dir() / "clones"


def ensure_clones_dir() -> Path:
    """`clones/` and the state root, created or repaired to 0700."""
    return ensure_state_dir("clones")


def path_for(clone_id: str) -> Path:
    """Active SQLite state path for a clone."""
    return clones_dir() / f"{clone_id}.db"


@contextmanager
def slot_lock(clone_id: str) -> Generator[None]:
    """One writer per clone slot at a time.

    The session lock is per session file, but a slot is keyed by the account
    user id, so a `--session-role` run and a primary-session run could both
    write one clone and post every message twice. Never waits: the other run
    may be hours long. The `.lock` file stays; it holds no state.
    """
    lock = ensure_clones_dir() / f"{clone_id}.lock"
    with os.fdopen(os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600), "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PolicyError(
                f"clone {clone_id} is busy: another clone sync or init is "
                "running; retry when it finishes"
            ) from None
        yield


def _in_tl_range(pairs: Iterable[tuple[int, int]], minimum: int) -> bool:
    """Both sides of every pair are TL ints of at least ``minimum``."""
    return all(
        minimum <= source <= _TL_INT_MAX and minimum <= dest <= _TL_INT_MAX
        for source, dest in pairs
    )


class Comments(StrEnum):
    """Whether a clone copies its source's discussion group.

    ``enabled``: comments are copied. ``none``: the source has no linked
    group (or unlinked it; a relink resumes). ``unavailable``: Telegram
    refused the group, so the clone degraded to posts only. ``disabled``:
    the owner turned comments off.
    """

    ENABLED = "enabled"
    NONE = "none"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"


@dataclass
class CloneMeta:
    account_user_id: int
    source_peer_id: int
    source_title: str
    source_kind: str = "broadcast"
    destination_kind: str = "broadcast"
    version: int = VERSION
    destination_peer_id: int | None = None
    destination_title: str | None = None
    destination_username: str | None = None
    creation_marker: str | None = None
    cursor: int = 0
    retry_not_before: str | None = None
    created_at: str = ""
    last_synced_at: str | None = None
    discussion_source_peer_id: int | None = None
    discussion_destination_peer_id: int | None = None
    discussion_linked: bool = False
    discussion_cursor: int = 0
    comments: Comments = Comments.NONE
    pinned_dest_id: int | None = None
    pin_occupied: bool = False
    send_intents: dict[str, dict] = field(default_factory=dict)
    source_pts: int | None = None
    discussion_pts: int | None = None

    _cached_clone_key: tuple[int, int, str] | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _cached_clone_id: str = field(default="", init=False, repr=False, compare=False)

    @property
    def clone_id(self) -> str:
        key = (self.account_user_id, self.source_peer_id, self.source_kind)
        if self._cached_clone_key != key:
            self._cached_clone_id = clone_id(*key)
            self._cached_clone_key = key
        return self._cached_clone_id

    def flood_left(self) -> int | None:
        """Whole seconds until the remembered flood ends, or None once it has."""
        if self.retry_not_before is None:
            return None
        left = (datetime.fromisoformat(self.retry_not_before) - _now()).total_seconds()
        return max(math.ceil(left), 1) if left > 0 else None


@dataclass
class CloneState(CloneMeta):
    topic_map: dict[int, int] = field(default_factory=dict)
    id_map: dict[SourcePostId, DestPostId] = field(default_factory=dict)
    discussion_id_map: dict[SourceCommentId, DestCommentId] = field(
        default_factory=dict
    )
    avatar_photo_ids: dict[int, int] = field(default_factory=dict)
    anchor_map: dict[SourceCommentId, DestCommentId] = field(default_factory=dict)
    caption_rest_map: dict[SourcePostId, DestPostId] = field(default_factory=dict)
    discussion_caption_rest_map: dict[SourceCommentId, DestCommentId] = field(
        default_factory=dict
    )
    edit_map: dict[SourcePostId, DestPostId] = field(default_factory=dict)
    discussion_edit_map: dict[SourceCommentId, DestCommentId] = field(
        default_factory=dict
    )
    edit_dates: dict[SourcePostId, int] = field(default_factory=dict)
    discussion_edit_dates: dict[SourceCommentId, int] = field(default_factory=dict)
    _pending: list[Pending] = field(
        default_factory=list, init=False, repr=False, compare=False
    )

    @classmethod
    def new(
        cls,
        *,
        account_user_id: int,
        source_peer_id: int,
        source_title: str,
        source_kind: str = "broadcast",
    ) -> CloneState:
        return cls(
            account_user_id=account_user_id,
            source_peer_id=source_peer_id,
            source_title=source_title,
            source_kind=source_kind,
            destination_kind="forum" if source_kind == "forum" else "broadcast",
            created_at=datetime.now(UTC).isoformat(),
        )

    def record_mapping(
        self, source_id: SourcePostId, destination_id: DestPostId
    ) -> None:
        self.id_map[source_id] = destination_id
        self._pending.append((MapTable.ID_MAP, source_id, destination_id))

    def record_avatar(self, source_peer_id: int, photo_id: int) -> None:
        self.avatar_photo_ids[source_peer_id] = photo_id
        self._pending.append((MapTable.AVATAR_PHOTO_IDS, source_peer_id, photo_id))

    def avatar_for(self, source_peer_id: int) -> int | None:
        return self.avatar_photo_ids.get(source_peer_id)

    def record_anchor(
        self, source_anchor_id: SourceCommentId, destination_anchor_id: DestCommentId
    ) -> None:
        self.anchor_map[source_anchor_id] = destination_anchor_id
        self._pending.append(
            (MapTable.ANCHOR_MAP, source_anchor_id, destination_anchor_id)
        )

    def record_caption_rest(
        self, source_id: SourcePostId, destination_id: DestPostId
    ) -> None:
        self.caption_rest_map[source_id] = destination_id
        self._pending.append((MapTable.CAPTION_REST_MAP, source_id, destination_id))

    def record_discussion_caption_rest(
        self, source_id: SourceCommentId, destination_id: DestCommentId
    ) -> None:
        self.discussion_caption_rest_map[source_id] = destination_id
        self._pending.append(
            (MapTable.DISCUSSION_CAPTION_REST_MAP, source_id, destination_id)
        )

    def record_edit(
        self,
        source_id: SourcePostId,
        destination_id: DestPostId,
        edit_ts: int,
    ) -> None:
        self.edit_map[source_id] = destination_id
        self.edit_dates[source_id] = edit_ts
        self._pending.append((MapTable.EDIT_MAP, source_id, destination_id))
        self._pending.append((MapTable.EDIT_DATES, source_id, edit_ts))

    def record_edit_date(self, source_id: SourcePostId, edit_ts: int) -> None:
        self.edit_dates[source_id] = edit_ts
        self._pending.append((MapTable.EDIT_DATES, source_id, edit_ts))

    def record_discussion_edit(
        self,
        source_id: SourceCommentId,
        destination_id: DestCommentId,
        edit_ts: int,
    ) -> None:
        self.discussion_edit_map[source_id] = destination_id
        self.discussion_edit_dates[source_id] = edit_ts
        self._pending.append((MapTable.DISCUSSION_EDIT_MAP, source_id, destination_id))
        self._pending.append((MapTable.DISCUSSION_EDIT_DATES, source_id, edit_ts))

    def record_discussion_edit_date(
        self, source_id: SourceCommentId, edit_ts: int
    ) -> None:
        self.discussion_edit_dates[source_id] = edit_ts
        self._pending.append((MapTable.DISCUSSION_EDIT_DATES, source_id, edit_ts))

    def anchor_dest_for(
        self, source_anchor_id: SourceCommentId
    ) -> DestCommentId | None:
        return self.anchor_map.get(source_anchor_id)

    def dest_for(self, source_id: SourcePostId) -> DestPostId | None:
        return self.id_map.get(source_id)

    def record_topic(self, source_topic_id: int, destination_topic_id: int) -> None:
        if (
            type(source_topic_id) is not int
            or type(destination_topic_id) is not int
            or not 2 <= source_topic_id <= _TL_INT_MAX
            or not 2 <= destination_topic_id <= _TL_INT_MAX
            or any(
                value == destination_topic_id and key != source_topic_id
                for key, value in self.topic_map.items()
            )
        ):
            raise ValueError("invalid topic mapping")
        self.topic_map[source_topic_id] = destination_topic_id
        self._pending.append(
            (MapTable.TOPIC_MAP, source_topic_id, destination_topic_id)
        )

    def topic_dest_for(self, source_topic_id: int) -> int | None:
        return self.topic_map.get(source_topic_id)

    def record_discussion_mapping(
        self, source_id: SourceCommentId, destination_id: DestCommentId
    ) -> None:
        self.discussion_id_map[source_id] = destination_id
        self._pending.append((MapTable.DISCUSSION_ID_MAP, source_id, destination_id))

    def discussion_dest_for(self, source_id: SourceCommentId) -> DestCommentId | None:
        return self.discussion_id_map.get(source_id)

    def caption_rest_for(self, source_id: SourcePostId) -> DestPostId | None:
        return self.caption_rest_map.get(source_id)

    def discussion_caption_rest_for(
        self, source_id: SourceCommentId
    ) -> DestCommentId | None:
        return self.discussion_caption_rest_map.get(source_id)

    def delete_mapping(self, source_id: SourcePostId) -> None:
        if source_id in self.id_map:
            del self.id_map[source_id]
            self._pending.append((MapTable.ID_MAP, source_id, None))
        if source_id in self.caption_rest_map:
            del self.caption_rest_map[source_id]
            self._pending.append((MapTable.CAPTION_REST_MAP, source_id, None))
        if source_id in self.edit_map:
            del self.edit_map[source_id]
            self._pending.append((MapTable.EDIT_MAP, source_id, None))

    def delete_discussion_mapping(self, source_id: SourceCommentId) -> None:
        if source_id in self.discussion_id_map:
            del self.discussion_id_map[source_id]
            self._pending.append((MapTable.DISCUSSION_ID_MAP, source_id, None))
        if source_id in self.discussion_caption_rest_map:
            del self.discussion_caption_rest_map[source_id]
            self._pending.append(
                (MapTable.DISCUSSION_CAPTION_REST_MAP, source_id, None)
            )
        if source_id in self.discussion_edit_map:
            del self.discussion_edit_map[source_id]
            self._pending.append((MapTable.DISCUSSION_EDIT_MAP, source_id, None))

    def require_empty_discussion(self) -> None:
        if (
            self.discussion_cursor
            or self.discussion_id_map
            or self.discussion_edit_map
            or self.discussion_caption_rest_map
            or "discussion" in self.send_intents
        ):
            raise PolicyError(
                "source discussion changed or unreadable; previous progress preserved"
            )

    def clear_discussion_progress(self) -> None:
        """Drop phase-2 cursor/map so comments can degrade to unavailable."""
        self._pending.extend(
            (MapTable.DISCUSSION_ID_MAP, source, None)
            for source in self.discussion_id_map
        )
        self.discussion_id_map.clear()
        self.discussion_cursor = 0
        self.send_intents.pop("discussion", None)

    def remember_flood(self, seconds: int) -> None:
        self.retry_not_before = (_now() + timedelta(seconds=seconds)).isoformat()

    def max_destination_id(self) -> int | None:
        return max(
            [
                *self.id_map.values(),
                *self.topic_map.values(),
                *self.caption_rest_map.values(),
                *self.edit_map.values(),
            ],
            default=None,
        )

    def max_discussion_destination_id(self) -> int | None:
        return max(
            [
                *self.discussion_id_map.values(),
                *self.discussion_caption_rest_map.values(),
                *self.discussion_edit_map.values(),
            ],
            default=None,
        )


def _allows_discussion_progress(meta: CloneMeta) -> bool:
    return meta.comments == Comments.ENABLED or (
        meta.comments == Comments.NONE
        and meta.discussion_linked
        and meta.discussion_source_peer_id is not None
        and meta.source_kind == "broadcast"
    )


def _check_meta(meta: CloneMeta) -> None:
    """The metadata invariants the schema cannot express; a slot failing one
    is never handed to a caller."""
    if meta.source_kind not in _PEER_CLASS:
        raise ValueError("invalid source kind")
    if meta.destination_kind != (
        "forum" if meta.source_kind == "forum" else "broadcast"
    ):
        raise ValueError("inconsistent forum state")
    if (
        meta.discussion_cursor < 0
        or (
            meta.comments == Comments.ENABLED
            and (
                meta.discussion_source_peer_id is None
                or meta.source_kind != "broadcast"
            )
        )
        or (meta.discussion_cursor and not _allows_discussion_progress(meta))
        or (meta.discussion_linked and meta.discussion_destination_peer_id is None)
    ):
        raise ValueError("inconsistent discussion state")
    if (
        meta.pinned_dest_id is not None and not 1 <= meta.pinned_dest_id <= _TL_INT_MAX
    ) or (meta.pin_occupied and meta.pinned_dest_id is not None):
        raise ValueError("inconsistent pin state")
    if (
        meta.retry_not_before is not None
        and datetime.fromisoformat(meta.retry_not_before).utcoffset() is None
    ):
        raise ValueError("invalid cooldown deadline")
    if not isinstance(meta.send_intents, dict):
        raise ValueError("invalid send intents")
    for leg, intent in meta.send_intents.items():
        if not isinstance(intent, dict):
            raise ValueError("invalid send intent")
        sources = intent.get("sources")
        random_ids = intent.get("random_ids")
        edit_ts = intent.get("edit_ts")
        rest_sources = intent.get("rest_sources")
        rest_limits = intent.get("rest_limits")
        rest_offset = intent.get("rest_offset")
        next_rest_offset = intent.get("next_rest_offset")
        topic_title = intent.get("title")
        allowed_keys = {"kind", "sources"}
        if "rich_digest" in intent:
            digest = intent["rich_digest"]
            if (
                intent.get("kind") not in ("batch", "edit")
                or not isinstance(sources, list)
                or not sources
                or not all(type(item) is int and item > 0 for item in sources)
                or (intent.get("kind") == "edit" and len(sources) != 1)
                or (
                    len(sources) > 1
                    and any(left >= right for left, right in pairwise(sources))
                )
                or not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise ValueError("invalid RichMessage intent")
            allowed_keys.add("rich_digest")
        if "media_digest" in intent:
            media_digest = intent["media_digest"]
            if (
                "rich_digest" in intent
                or intent.get("kind") != "batch"
                or not isinstance(sources, list)
                or len(sources) != 1
                or not isinstance(media_digest, str)
                or len(media_digest) != 64
                or any(c not in "0123456789abcdef" for c in media_digest)
            ):
                raise ValueError("invalid media delivery intent")
            allowed_keys.add("media_digest")
            if "story_reference" in intent:
                ref = intent["story_reference"]
                if (
                    not isinstance(ref, str)
                    or len(ref) != 64
                    or any(c not in "0123456789abcdef" for c in ref)
                ):
                    raise ValueError("invalid story reference")
                allowed_keys.add("story_reference")
            if "story_author" in intent:
                if (
                    intent["story_author"] is not True
                    or leg != "posts"
                    or "story_reference" not in intent
                ):
                    raise ValueError("invalid story attribution")
                allowed_keys.add("story_author")
        for opt in (
            "random_ids",
            "edit_ts",
            "rest_sources",
            "rest_limits",
            "rest_offset",
            "next_rest_offset",
            "title",
        ):
            if opt in intent:
                allowed_keys.add(opt)
        if (
            leg not in ("posts", "discussion")
            or set(intent) != allowed_keys
            or intent["kind"] not in ("batch", "rest", "pending_rest", "edit", "topic")
            or not isinstance(sources, list)
            or not sources
            or not all(type(item) is int and item > 0 for item in sources)
            or (intent["kind"] in ("rest", "edit", "topic") and len(sources) != 1)
            or (
                random_ids is not None
                and (
                    not isinstance(random_ids, list)
                    or len(random_ids) != len(sources)
                    or not all(type(item) is int and item > 0 for item in random_ids)
                )
            )
            or (
                edit_ts is not None
                and (
                    intent["kind"] not in ("edit", "rest", "pending_rest")
                    or len(sources) != 1
                    or type(edit_ts) is not int
                    or edit_ts < 0
                )
            )
            or (
                topic_title is not None
                and (intent["kind"] != "topic" or not isinstance(topic_title, str))
            )
            or (
                rest_sources is not None
                and (
                    intent["kind"] not in ("batch", "edit")
                    or not isinstance(rest_sources, list)
                    or not rest_sources
                    or len(set(rest_sources)) != len(rest_sources)
                    or not all(
                        type(item) is int and item in sources for item in rest_sources
                    )
                )
            )
            or (
                rest_limits is not None
                and (
                    intent["kind"] not in ("batch", "edit", "rest", "pending_rest")
                    or not isinstance(rest_limits, dict)
                    or not all(
                        isinstance(k, str)
                        and k.isdigit()
                        and int(k) in sources
                        and type(v) is int
                        and v > 0
                        for k, v in rest_limits.items()
                    )
                )
            )
            or (
                rest_offset is not None
                and (
                    intent["kind"] not in ("rest", "pending_rest")
                    or len(sources) != 1
                    or type(rest_offset) is not int
                    or rest_offset < 0
                )
            )
            or (
                next_rest_offset is not None
                and (
                    intent["kind"] != "rest"
                    or len(sources) != 1
                    or type(next_rest_offset) is not int
                    or next_rest_offset <= (rest_offset or 0)
                )
            )
        ):
            raise ValueError("invalid send intent")


def _check(state: CloneState) -> None:
    """The invariants the schema cannot express; a state failing one is never
    handed to a caller."""
    _check_meta(state)
    if not _in_tl_range(state.topic_map.items(), 2):
        raise ValueError("invalid topic map")
    if state.topic_map and state.source_kind != "forum":
        raise ValueError("inconsistent forum state")
    if not _in_tl_range(state.discussion_id_map.items(), 1) or (
        state.discussion_id_map and not _allows_discussion_progress(state)
    ):
        raise ValueError("inconsistent discussion state")
    if not all(
        _in_tl_range(mapping.items(), 1)
        for mapping in (
            state.id_map,
            state.anchor_map,
            state.caption_rest_map,
            state.discussion_caption_rest_map,
            state.edit_map,
            state.discussion_edit_map,
        )
    ):
        raise ValueError("invalid id map")


def _meta_fields(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        **meta,
        "comments": Comments(meta["comments"]),
        "discussion_linked": bool(meta["discussion_linked"]),
        "pin_occupied": bool(meta["pin_occupied"]),
        "send_intents": json.loads(meta["send_intents"] or "{}"),
    }


def _from_rows(
    meta: dict[str, Any], maps: dict[MapTable, dict[int, int]]
) -> CloneState:
    loaded = CloneState(
        **_meta_fields(meta),
        topic_map=maps[MapTable.TOPIC_MAP],
        id_map=cast("dict[SourcePostId, DestPostId]", maps[MapTable.ID_MAP]),
        discussion_id_map=cast(
            "dict[SourceCommentId, DestCommentId]", maps[MapTable.DISCUSSION_ID_MAP]
        ),
        avatar_photo_ids=maps[MapTable.AVATAR_PHOTO_IDS],
        anchor_map=cast(
            "dict[SourceCommentId, DestCommentId]", maps[MapTable.ANCHOR_MAP]
        ),
        caption_rest_map=cast(
            "dict[SourcePostId, DestPostId]", maps[MapTable.CAPTION_REST_MAP]
        ),
        discussion_caption_rest_map=cast(
            "dict[SourceCommentId, DestCommentId]",
            maps[MapTable.DISCUSSION_CAPTION_REST_MAP],
        ),
        edit_map=cast("dict[SourcePostId, DestPostId]", maps[MapTable.EDIT_MAP]),
        discussion_edit_map=cast(
            "dict[SourceCommentId, DestCommentId]",
            maps[MapTable.DISCUSSION_EDIT_MAP],
        ),
        edit_dates=cast("dict[SourcePostId, int]", maps[MapTable.EDIT_DATES]),
        discussion_edit_dates=cast(
            "dict[SourceCommentId, int]", maps[MapTable.DISCUSSION_EDIT_DATES]
        ),
    )
    _check(loaded)
    return loaded


def load_meta(clone_id: str) -> CloneMeta | None:
    """The slot's validated metadata without loading map tables, or None."""
    db_path = path_for(clone_id)
    if not db_path.exists():
        return None
    try:
        loaded = CloneMeta(**_meta_fields(statedb.load_meta(db_path)))
        _check_meta(loaded)
        return loaded
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(
            f"clone state {db_path.name} is invalid; manual repair is required"
        ) from exc


def load_status_summary(clone_id: str) -> tuple[CloneMeta, int] | None:
    """Validated metadata and copied-post count without loading map tables."""
    db_path = path_for(clone_id)
    if not db_path.exists():
        return None
    try:
        meta_row, copied = statedb.load_status_summary(db_path)
        loaded = CloneMeta(**_meta_fields(meta_row))
        _check_meta(loaded)
        return loaded, copied
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(
            f"clone state {db_path.name} is invalid; manual repair is required"
        ) from exc


def finish_idle(clone_id: str, last_synced_at: str) -> None:
    """Persist an idle sync timestamp and clear any flood deadline."""
    statedb.update_idle_sync(path_for(clone_id), last_synced_at)


def load(clone_id: str) -> CloneState | None:
    """The slot's state, or None when the slot has no database."""
    db_path = path_for(clone_id)
    if not db_path.exists():
        return None
    try:
        return _from_rows(*statedb.load(db_path))
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(
            f"clone state {db_path.name} is invalid; manual repair is required"
        ) from exc


def resolve_slot(account_user_id: int, source_peer_id: int, source_kind: str) -> str:
    """Canonical clone id, migrating a same-class legacy slot onto it once
    ; a different-class legacy slot is left for its own class."""
    canonical = clone_id(account_user_id, source_peer_id, source_kind)
    legacy = _kind_blind_clone_id(account_user_id, source_peer_id)
    canonical_taken = path_for(canonical).exists()
    legacy_present = path_for(legacy).exists()
    if legacy == canonical or canonical_taken or not legacy_present:
        return canonical
    try:
        legacy_state = load(legacy)
    except PolicyError:
        return canonical
    same_class = legacy_state and _PEER_CLASS.get(
        legacy_state.source_kind
    ) == _PEER_CLASS.get(source_kind)
    if not same_class:
        return canonical
    legacy_db, canonical_db = path_for(legacy), path_for(canonical)
    os.replace(legacy_db, canonical_db)
    for src, dst in zip(
        statedb.sidecar_paths(legacy_db),
        statedb.sidecar_paths(canonical_db),
        strict=True,
    ):
        if src.exists():
            os.replace(src, dst)
    note(f"migrated clone state {legacy} -> {canonical}")
    return canonical


def probe(clone_id: str) -> dict:
    """Local status probe: schema version + integrity without raising."""
    return statedb.probe_path(path_for(clone_id))


def supersede(clone_id: str, sidecars: tuple[Path, ...] = ()) -> list[Path]:
    """Archive active state (+ sidecars) out of the slot; renames, never deletes."""
    db_path = path_for(clone_id)
    wal, shm = statedb.sidecar_paths(db_path)
    return statedb.archive_paths(db_path, wal, shm, *sidecars)


@contextmanager
def writing(clone_id: str) -> Generator[None]:
    """Hold one SQLite writer connection open across saves for ``clone_id``."""
    ensure_clones_dir()
    with statedb.open_writer(path_for(clone_id)):
        yield


def save(state: CloneState) -> None:
    """Persist the meta row and every pending map write in one transaction."""
    db_path = path_for(state.clone_id)
    if not statedb.has_writer(db_path):
        ensure_clones_dir()
    meta = {name: getattr(state, name) for name in statedb.META_FIELDS}
    meta["send_intents"] = (
        json.dumps(state.send_intents, sort_keys=True) if state.send_intents else None
    )
    with trace.clone_stage("persist"):
        statedb.persist(db_path, meta, state._pending)
    state._pending.clear()
