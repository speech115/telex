"""Reproducible offline TL schema inventory and clone fidelity matrix.

Introspects the installed Telethon TL layer offline for ``Channel``,
``ChannelFull``, ``Chat``, ``ChatFull``, ``ForumTopic``, ``Message``,
``MessageReplyHeader``, ``MessageReplyStoryHeader``, ``MessageMedia*``,
``DocumentAttribute*``, ``MessageEntity*``, ``ReplyMarkup*``,
``InlineButtonType*``, ``ButtonType*``, and ``MessageAction*`` constructors,
cross-checks the classification tables against ``tgcli.clone.fidelity`` and
installed Telethon RPC definitions, separates proven, inferred, and unknown
claims with actionable evidence, and renders ``docs/clone-fidelity.md`` or JSON.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
import sys
import typing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import telethon
from telethon.tl import alltlobjects, functions, types

from tgcli.clone import fidelity as clone_fidelity

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOC = ROOT / "docs" / "clone-fidelity.md"


class Ceiling(StrEnum):
    """Best outcome achievable by a user-owned Telegram clone under MTProto."""

    NATIVE = "native"
    CONDITIONAL = "conditional"
    SNAPSHOT_ONLY = "snapshot_only"
    PROTOCOL_IMPOSSIBLE = "protocol_impossible"
    VIEWER_STATE = "viewer_state"
    UNKNOWN = "unknown"


class CurrentStatus(StrEnum):
    """Observed disposition in local ``src/tgcli/clone`` code."""

    PRESERVED = "preserved"
    PARTIAL = "partial"
    SNAPSHOT = "snapshot"
    DROPPED_REPORTED = "dropped_reported"
    NOT_IMPLEMENTED = "not_implemented"
    NOT_APPLICABLE = "not_applicable"


class Certainty(StrEnum):
    """Epistemic status separating proven, inferred, and unknown claims."""

    PROVEN = "proven"
    INFERRED = "inferred"
    UNKNOWN = "unknown"


class EvidenceBasis(StrEnum):
    """Source supporting the ceiling and current-status classification."""

    CODE_AND_TL = "code+tl"
    DOCS_AND_TL = "docs+tl"
    TL_SCHEMA_ONLY = "tl_only"
    UNVERIFIED_LIVE = "unverified_live"


class Priority(StrEnum):
    """Actionable priority for deficits below the Telegram fidelity ceiling."""

    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    NONE = "-"


_PRIORITY_RANK: dict[Priority, int] = {
    Priority.P0: 0,
    Priority.P1: 1,
    Priority.P2: 2,
    Priority.NONE: 3,
}


@dataclass(frozen=True)
class FidelityEntry:
    """One classified TL field or constructor."""

    ceiling: Ceiling
    current: CurrentStatus
    certainty: Certainty
    evidence: EvidenceBasis
    priority: Priority
    mtproto: str
    tgcli_ref: str
    evidence_ref: str
    notes: str
    unknown_question: str = ""


def _entry(
    ceiling: Ceiling,
    current: CurrentStatus,
    certainty: Certainty,
    evidence: EvidenceBasis,
    priority: Priority,
    mtproto: str,
    tgcli_ref: str,
    evidence_ref: str,
    notes: str,
    *,
    unknown_question: str = "",
) -> FidelityEntry:
    return FidelityEntry(
        ceiling=ceiling,
        current=current,
        certainty=certainty,
        evidence=evidence,
        priority=priority,
        mtproto=mtproto,
        tgcli_ref=tgcli_ref,
        evidence_ref=evidence_ref,
        notes=notes,
        unknown_question=unknown_question,
    )


def _proven(
    ceiling: Ceiling,
    current: CurrentStatus,
    evidence: EvidenceBasis,
    priority: Priority,
    mtproto: str,
    tgcli_ref: str,
    evidence_ref: str,
    notes: str,
) -> FidelityEntry:
    return _entry(
        ceiling,
        current,
        Certainty.PROVEN,
        evidence,
        priority,
        mtproto,
        tgcli_ref,
        evidence_ref,
        notes,
    )


def _inferred(
    ceiling: Ceiling,
    current: CurrentStatus,
    evidence: EvidenceBasis,
    priority: Priority,
    mtproto: str,
    tgcli_ref: str,
    evidence_ref: str,
    notes: str,
) -> FidelityEntry:
    return _entry(
        ceiling,
        current,
        Certainty.INFERRED,
        evidence,
        priority,
        mtproto,
        tgcli_ref,
        evidence_ref,
        notes,
    )


def _unknown(
    current: CurrentStatus,
    evidence: EvidenceBasis,
    mtproto: str,
    tgcli_ref: str,
    evidence_ref: str,
    notes: str,
    question: str,
) -> FidelityEntry:
    return _entry(
        Ceiling.UNKNOWN,
        current,
        Certainty.UNKNOWN,
        evidence,
        Priority.NONE,
        mtproto,
        tgcli_ref,
        evidence_ref,
        notes,
        unknown_question=question,
    )


def tl_to_dict_fields(cls: type[Any]) -> tuple[str, ...]:
    """Extract ordered TL field names from a Telethon TL class's ``to_dict``."""
    source = inspect.getsource(cls.to_dict)
    tree = ast.parse(source.strip())
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys: list[str] = []
            for key in node.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if key.value != "_":
                        keys.append(key.value)
            return tuple(keys)
    return ()


def constructor_id_hex(cls: type[Any]) -> str:
    """Return the canonical ``0x........`` TL constructor id."""
    return f"0x{int(cls.CONSTRUCTOR_ID):08x}"


def union_constructors(union_type: Any) -> tuple[type[Any], ...]:
    """Return all TL constructor classes in a Telethon ``Type*`` union."""
    return tuple(
        item
        for item in typing.get_args(union_type)
        if inspect.isclass(item) and hasattr(item, "CONSTRUCTOR_ID")
    )


def telethon_metadata() -> dict[str, Any]:
    """Installed Telethon package version and TL schema layer."""
    return {
        "telethon_version": telethon.__version__,
        "tl_layer": int(alltlobjects.LAYER),
        "channel_constructor_id": constructor_id_hex(types.Channel),
        "channel_full_constructor_id": constructor_id_hex(types.ChannelFull),
        "chat_constructor_id": constructor_id_hex(types.Chat),
        "chat_full_constructor_id": constructor_id_hex(types.ChatFull),
        "forum_topic_constructor_id": constructor_id_hex(types.ForumTopic),
        "message_constructor_id": constructor_id_hex(types.Message),
        "message_service_constructor_id": constructor_id_hex(types.MessageService),
        "message_reply_header_constructor_id": constructor_id_hex(
            types.MessageReplyHeader
        ),
        "message_reply_story_header_constructor_id": constructor_id_hex(
            types.MessageReplyStoryHeader
        ),
    }


CHANNEL_FIELDS: dict[str, FidelityEntry] = {
    "id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-assigned peer id",
        "src/tgcli/clone/state.py",
        "core.telegram.org/constructor/channel, src/tgcli/clone/state.py",
        "Destination channel gets a new server id mapped in CloneState.",
    ),
    "title": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditTitleRequest",
        "src/tgcli/commands/clone.py, src/tgcli/clone/cdc.py",
        (
            "src/tgcli/commands/clone.py:_shape_destination, "
            "src/tgcli/clone/cdc.py:sync_profile_drift"
        ),
        (
            "Copied with the intentional [Clone] safety prefix and synced on drift "
            "for posts leg. Discussion group title drift is tracked on "
            "MessageActionChatEditTitle."
        ),
    ),
    "photo": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditPhotoRequest",
        "src/tgcli/clone/init_peers.py, src/tgcli/clone/cdc.py",
        (
            "src/tgcli/clone/init_peers.py:copy_profile, "
            "src/tgcli/clone/cdc.py:sync_profile_drift"
        ),
        (
            "Static avatar copied on init and re-synced on photo_id drift. Animated "
            "video avatars, avatar deletion, and discussion drift are tracked under "
            "ChannelFull.chat_photo."
        ),
    ),
    "date": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned creation timestamp",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.createChannel",
        "Telegram sets channel creation date to the destination creation time.",
    ),
    "creator": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-managed ownership flag",
        "src/tgcli/clone/init_peers.py",
        (
            "core.telegram.org/constructor/channel, "
            "src/tgcli/clone/init_peers.py:is_private_owned_broadcast"
        ),
        "Destination must always have creator=True for the cloning account.",
    ),
    "left": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer membership flag",
        "src/tgcli/clone/resolve.py",
        "core.telegram.org/constructor/channel",
        "Per-viewer membership state on the source peer.",
    ),
    "broadcast": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.CreateChannelRequest",
        "src/tgcli/commands/clone.py",
        (
            "src/tgcli/commands/clone.py:_destination, "
            "core.telegram.org/method/channels.createChannel"
        ),
        "Broadcast sources map to private broadcast destinations.",
    ),
    "verified": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "Telegram-assigned verification badge",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "Cannot be set by users.",
    ),
    "megagroup": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.CreateChannelRequest",
        "src/tgcli/commands/clone.py, src/tgcli/clone/discussion.py",
        (
            "src/tgcli/commands/clone.py:_destination, "
            "src/tgcli/clone/topics.py:create_request"
        ),
        (
            "Forums and linked discussion groups are created as megagroups. Plain "
            "megagroup sources intentionally archive into private broadcast channels."
        ),
    ),
    "restricted": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-enforced moderation flag",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "Set only by Telegram moderation.",
    ),
    "signatures": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleSignaturesRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.toggleSignatures",
        (
            "Intentionally not mirrored because enabling signatures stamps the "
            "cloning account name onto every cloned post instead of original source "
            "admins, falsifying attribution."
        ),
    ),
    "min": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "TL min-constructor transport flag",
        "src/tgcli/clone/resolve.py",
        "core.telegram.org/constructor/channel",
        "Transport optimization flag with no channel semantics.",
    ),
    "scam": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "Telegram-assigned anti-fraud badge",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "Set only by Telegram moderation.",
    ),
    "has_link": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.SetDiscussionGroupRequest",
        "src/tgcli/clone/init_peers.py, src/tgcli/clone/discussion.py",
        "src/tgcli/clone/discussion.py:ensure_linked",
        "Set automatically when init_discussion links a cloned discussion megagroup.",
    ),
    "has_geo": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.CreateChannelRequest, channels.EditLocationRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/nearby, core.telegram.org/method/channels.editLocation",
        (
            "Intentionally not mirrored. channels.EditLocationRequest fails with "
            "MEGAGROUP_GEO_REQUIRED on normal supergroups, and creating a geogroup "
            "makes it discoverable via contacts.getLocated, breaking the "
            "private-clone invariant."
        ),
    ),
    "slowmode_enabled": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleSlowModeRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.toggleSlowMode",
        (
            "Boolean mirror of ChannelFull.slowmode_seconds. Tracked canonically on "
            "ChannelFull.slowmode_seconds."
        ),
    ),
    "call_active": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "ephemeral live call state",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channel",
        "Live group call presence is ephemeral and not archive state.",
    ),
    "call_not_empty": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "ephemeral live call state",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channel",
        "Live group call participant presence is ephemeral.",
    ),
    "fake": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "Telegram-assigned impersonation badge",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "Set only by Telegram moderation.",
    ),
    "gigagroup": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ConvertToGigagroupRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.convertToGigagroup",
        (
            "Requires a supergroup near the 200k member threshold, impossible on a "
            "private single-member clone."
        ),
    ),
    "noforwards": _proven(
        Ceiling.NATIVE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ToggleNoForwardsRequest",
        "src/tgcli/clone/verify.py",
        ("tests/test_clone_appearance.py"),
        (
            "Compare in verify only. No restrictions, purchases or paid features "
            "are applied by this policy."
        ),
    ),
    "join_to_send": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleJoinToSendRequest",
        "src/tgcli/clone/discussion.py",
        "core.telegram.org/method/channels.toggleJoinToSend",
        "Discussion join policy is irrelevant on a private creator-only clone.",
    ),
    "join_request": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleJoinRequestRequest",
        "src/tgcli/clone/discussion.py",
        "core.telegram.org/method/channels.toggleJoinRequest",
        "Join-request gating is irrelevant on a private creator-only clone.",
    ),
    "forum": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.ToggleForumRequest",
        "src/tgcli/clone/topics.py",
        (
            "core.telegram.org/method/channels.toggleForum, "
            "src/tgcli/clone/topics.py:ensure_forum"
        ),
        "Enabled on forum destinations via topics.ensure_forum.",
    ),
    "stories_hidden": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "stories.TogglePeerStoriesHiddenRequest",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/api/stories",
        "Per-viewer UI setting hiding a peer's stories.",
    ),
    "stories_hidden_min": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "TL min-constructor flag",
        "src/tgcli/clone/init_peers.py",
        "telethon.tl.types.Channel.stories_hidden_min",
        "Min-constructor transport flag for stories_hidden.",
    ),
    "stories_unavailable": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-computed story availability",
        "src/tgcli/clone/init_peers.py",
        "telethon.tl.types.Channel.stories_unavailable",
        "Derived by Telegram from active channel stories and boosts.",
    ),
    "signature_profiles": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleSignaturesRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.toggleSignatures",
        (
            "Intentionally not mirrored because profiles_enabled links the cloning "
            "user profile on every copied post instead of original source admins."
        ),
    ),
    "autotranslation": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleAutotranslationRequest",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Compare in verify only. No restrictions, purchases or paid features "
            "are applied by this policy."
        ),
    ),
    "broadcast_messages_allowed": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.UpdatePaidMessagesPriceRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.updatePaidMessagesPrice",
        (
            "Enables a linked monoforum (channel direct messages). Intentionally "
            "unset on a creator-only private archive clone."
        ),
    ),
    "monoforum": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "system-managed monoforum flag",
        "src/tgcli/clone/discussion.py",
        (
            "core.telegram.org/method/channels.updatePaidMessagesPrice, "
            "src/tgcli/clone/discussion.py:linked_chat_id"
        ),
        "Created automatically by Telegram when channel direct messages are enabled.",
    ),
    "forum_tabs": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.ToggleForumRequest",
        "src/tgcli/clone/topics.py",
        (
            "core.telegram.org/method/channels.toggleForum, "
            "src/tgcli/clone/topics.py:ensure_forum"
        ),
        ("New forum destinations request source.forum_tabs."),
    ),
    "in_news": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        (
            "per-viewer newsfeed subscription flag (TDLib channels.editChannelNews "
            "post-233)"
        ),
        "src/tgcli/commands/clone.py",
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/DialogParticipantManager.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/api/"
            "api_chat_participants.cpp, "
            "telethon.tl.types.Channel.in_news"
        ),
        (
            "Per-viewer newsfeed subscription state (TDLib "
            "is_hidden_from_chat_lists) active only on broadcast channels the viewer "
            "joined solely for the newsfeed (left=True). Not channel metadata and "
            "inapplicable to a creator-owned private clone. Layer 233 exposes "
            "Channel.in_news without a local Telethon mutator."
        ),
    ),
    "forum_sidebar": _inferred(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.ToggleForumRequest",
        "src/tgcli/clone/topics.py",
        (
            "telethon.tl.functions.channels.ToggleForumRequest, "
            "src/tgcli/clone/topics.py:ensure_forum"
        ),
        (
            "New forum destinations request "
            "source.forum_sidebar. Inferred native from layer 233 "
            "ToggleForumRequest(sidebar=...) because core.telegram.org (layer 225) "
            "does not yet document sidebar."
        ),
    ),
    "access_hash": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "session-scoped peer auth hash",
        "src/tgcli/clone/resolve.py",
        "core.telegram.org/constructor/channel",
        "Unique per session and peer.",
    ),
    "username": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.UpdateUsernameRequest",
        "src/tgcli/clone/init_peers.py",
        "src/tgcli/clone/init_peers.py:is_private_owned_broadcast",
        (
            "Globally unique handle cannot be duplicated. Private clone invariant "
            "requires username=None."
        ),
    ),
    "restriction_reason": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-enforced restriction metadata",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "Assigned only by Telegram compliance systems.",
    ),
    "admin_rights": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer admin permissions on source",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "The cloning account is always full creator on the destination.",
    ),
    "banned_rights": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer restrictions on source",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channel",
        "Per-viewer restriction state.",
    ),
    "default_banned_rights": _proven(
        Ceiling.NATIVE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.EditChatDefaultBannedRightsRequest",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Compare in verify only. No restrictions, purchases or paid features are "
            "applied by this policy."
        ),
    ),
    "participants_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-computed member count",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channel, src/tgcli/clone/roster.py:collect",
        (
            "Cannot be spoofed on Telegram. Accessible member lists are archived to "
            "the participants JSONL sidecar."
        ),
    ),
    "usernames": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.ToggleUsernameRequest",
        "src/tgcli/clone/init_peers.py",
        "src/tgcli/clone/init_peers.py:is_private_owned_broadcast",
        (
            "Collectible handles are globally unique and forbidden on private clone "
            "destinations."
        ),
    ),
    "stories_max_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed active story id",
        "src/tgcli/clone/snapshot.py",
        "core.telegram.org/api/stories",
        (
            "Channel story posting requires boosts and expires. Message story links "
            "are tracked under MessageMediaStory."
        ),
    ),
    "color": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.UpdateColorRequest",
        "src/tgcli/clone/init_peers.py",
        "tests/test_clone_appearance.py",
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "profile_color": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.UpdateColorRequest",
        "src/tgcli/clone/init_peers.py",
        "tests/test_clone_appearance.py",
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "emoji_status": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.UpdateEmojiStatusRequest",
        "src/tgcli/clone/init_peers.py",
        "tests/test_clone_appearance.py",
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "level": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed boost level",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/boost",
        "Determined solely by active Premium boosts applied to the channel.",
    ),
    "subscription_until_date": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "viewer paid subscription expiry",
        "src/tgcli/clone/resolve.py",
        "telethon.tl.types.Channel.subscription_until_date",
        "Per-viewer Stars subscription expiry.",
    ),
    "bot_verification_icon": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "third-party bot verification icon",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channelFull",
        "Assigned only by an authorized third-party verification bot.",
    ),
    "send_paid_messages_stars": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.UpdatePaidMessagesPriceRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.updatePaidMessagesPrice",
        "Monetization setting intentionally left unset on a private archive clone.",
    ),
    "linked_monoforum_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "system-assigned monoforum peer id",
        "src/tgcli/clone/discussion.py",
        "src/tgcli/clone/discussion.py:linked_chat_id",
        (
            "Explicitly ignored by discussion.linked_chat_id so monoforums are never "
            "confused with comment groups."
        ),
    ),
    "linked_community_id": _entry(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        Certainty.UNKNOWN,
        EvidenceBasis.UNVERIFIED_LIVE,
        Priority.NONE,
        "communities.TogglePeerLinkRequest, communities.CreateRequest",
        "src/tgcli/commands/clone.py",
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/CommunityManager.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_communities.cpp, "
            "telethon.tl.functions.communities.TogglePeerLinkRequest"
        ),
        (
            "TDLib and TDesktop confirm regular user accounts call "
            "communities.CreateRequest and communities.TogglePeerLinkRequest on "
            "owned chats (hidden=True restricts visibility to community admins, "
            "capped by community_peers_limit). Linking a private clone into a "
            "third-party source community requires community admin rights or sends "
            "a request to source admins, and recreating a source community requires "
            "owning all sibling peers. Verify compares the link only. "
            "Live server rollout and private-channel "
            "eligibility remain unverified."
        ),
        unknown_question=(
            "Is community creation available for a private single-member clone? "
            "Out of scope. Only compare the current linked community ID."
        ),
    ),
    "pinned_msg_id": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdatePinnedMessageRequest",
        "src/tgcli/clone/pin.py, src/tgcli/clone/sync.py",
        "src/tgcli/clone/pin.py:sync_phase, src/tgcli/clone/sync.py:_sync_presentation",
        (
            "Summary pointer for pinned messages. Canonical multi-pin, default-sync, "
            "unpin, forum, and discussion pin gaps are tracked on Message.pinned."
        ),
    ),
}


CHANNEL_FULL_FIELDS: dict[str, FidelityEntry] = {
    "id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-assigned peer id",
        "src/tgcli/clone/state.py",
        "core.telegram.org/constructor/channelFull, src/tgcli/clone/state.py",
        "Destination channel gets a new server id mapped in CloneState.",
    ),
    "about": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.EditChatAboutRequest",
        ("src/tgcli/clone/verify.py"),
        ("tests/test_clone_appearance.py"),
        (
            "Verification reports drift and service events. No additional "
            "changes to existing clone appearance. No avatar deletion or "
            "discussion group renaming."
        ),
    ),
    "read_inbox_max_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer read watermark",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer read state.",
    ),
    "read_outbox_max_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer outbox read watermark",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer read state.",
    ),
    "unread_count": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer unread message count",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer unread counter.",
    ),
    "chat_photo": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditPhotoRequest, InputChatUploadedPhoto, InputChatPhotoEmpty",
        "src/tgcli/clone/init_peers.py",
        ("tests/test_clone_appearance.py"),
        (
            "On creation use the current video variant and start timestamp when "
            "available. Missing video falls back to a still with a warning. "
            "Avatar bytes are not certified."
        ),
    ),
    "notify_settings": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "account.UpdateNotifySettingsRequest",
        "src/tgcli/clone/ergonomics.py",
        "src/tgcli/clone/ergonomics.py:_mute_peer",
        (
            "Viewer notification preference. Clones deliberately mute destinations in "
            "ergonomics.apply."
        ),
    ),
    "bot_info": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-derived bot member list",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channelFull",
        "Populated only by bots actually present as members of the group.",
    ),
    "pts": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "updates.GetChannelDifferenceRequest",
        "src/tgcli/clone/cdc.py",
        "src/tgcli/clone/cdc.py:collect_channel_difference",
        (
            "Source update sequence cursor tracked in CloneState.source_pts for CDC, "
            "never copied to destination."
        ),
    ),
    "can_view_participants": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "viewer capability flag",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channelFull, src/tgcli/clone/roster.py:collect",
        "Server capability bit indicating whether source roster can be read.",
    ),
    "can_set_username": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer admin capability flag",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channelFull",
        "Viewer permission bit.",
    ),
    "can_set_stickers": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server capability flag",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.setStickers",
        "Requires supergroup member threshold (>= 100 members).",
    ),
    "hidden_prehistory": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.TogglePreHistoryHiddenRequest",
        "src/tgcli/clone/discussion.py",
        "src/tgcli/clone/discussion.py:ensure_linked",
        (
            "Discussion destinations explicitly set hidden_prehistory=False so linked "
            "history is always readable."
        ),
    ),
    "can_set_location": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer capability flag",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Server permission bit.",
    ),
    "has_scheduled": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "admin-only scheduled queue flag",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        (
            "Pending scheduled posts are visible only to source admins and are not "
            "part of delivered history."
        ),
    ),
    "can_view_stats": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer stats capability flag",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Server permission bit.",
    ),
    "blocked": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer block flag",
        "src/tgcli/clone/resolve.py",
        "core.telegram.org/constructor/channelFull",
        "Viewer-specific state.",
    ),
    "can_delete_channel": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer ownership capability flag",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channelFull",
        "Server permission bit.",
    ),
    "antispam": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleAntiSpamRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.toggleAntiSpam",
        (
            "Requires a large supergroup member threshold and has no function on a "
            "private single-member clone."
        ),
    ),
    "participants_hidden": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleParticipantsHiddenRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.toggleParticipantsHidden",
        (
            "Requires supergroup member threshold (>= 100 members) and is irrelevant "
            "on a private clone."
        ),
    ),
    "translations_disabled": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.TogglePeerTranslationsRequest",
        "src/tgcli/commands/clone.py",
        (
            "core.telegram.org/api/translation, "
            "core.telegram.org/method/messages.togglePeerTranslations"
        ),
        (
            "Per-viewer UI preference dismissing the real-time chat translation popup "
            "for the current account, not a channel-wide setting. Channel "
            "autotranslation is tracked on Channel.autotranslation."
        ),
    ),
    "stories_pinned_available": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed story capability",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/stories",
        "Derived from channel boost level and active pinned stories.",
    ),
    "view_forum_as_messages": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleViewForumAsMessagesRequest",
        "src/tgcli/clone/topics.py",
        (
            "core.telegram.org/method/channels.toggleViewForumAsMessages, "
            "core.telegram.org/api/forum"
        ),
        (
            "Per-viewer local client preference synced across the current account's "
            "sessions, not a channel-wide forum default. Channel-wide forum layout is "
            "controlled by Channel.forum_tabs and Channel.forum_sidebar."
        ),
    ),
    "restricted_sponsored": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.RestrictSponsoredMessagesRequest",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Compare in verify only. No restrictions, purchases or paid features "
            "are applied by this policy."
        ),
    ),
    "can_view_revenue": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer monetization permission",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Owner revenue capability bit.",
    ),
    "paid_media_allowed": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server eligibility flag",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/paid-media",
        "Server-determined channel paid-media eligibility.",
    ),
    "can_view_stars_revenue": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer monetization permission",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Owner Stars revenue capability bit.",
    ),
    "paid_reactions_available": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatAvailableReactionsRequest",
        "src/tgcli/clone/verify.py",
        ("tests/test_clone_appearance.py"),
        (
            "Compare in verify only. No restrictions, purchases or paid features "
            "are applied by this policy."
        ),
    ),
    "stargifts_available": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-computed channel gift availability",
        "src/tgcli/commands/clone.py",
        "telethon.tl.types.ChannelFull.stargifts_available",
        "Server-managed Star Gifts availability flag.",
    ),
    "paid_messages_available": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-computed paid messages availability",
        "src/tgcli/commands/clone.py",
        "telethon.tl.types.ChannelFull.paid_messages_available",
        "Server eligibility flag.",
    ),
    "has_welcome_messages": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        (
            "ephemeral.GetWelcomeMessagesRequest, "
            "ephemeral.SendMessageRequest (welcome=True, receiver_id=InputUserEmpty)"
        ),
        "src/tgcli/clone/init_peers.py, src/tgcli/clone/verify.py",
        "tests/test_clone_welcome_and_avatar.py, tests/test_cli_clone_verify.py",
        (
            "Copy supported templates at creation with management rights on both "
            "peers. Read existing templates before writes. Report skipped content. "
            "Live server acceptance remains unverified."
        ),
    ),
    "participants_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-computed member count",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channelFull, src/tgcli/clone/roster.py:collect",
        (
            "Cannot be spoofed. Member roster is archived offline in "
            "participants.jsonl when permitted."
        ),
    ),
    "admins_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed admin count",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channelFull",
        "Server-derived member count.",
    ),
    "kicked_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed restriction count",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channelFull",
        "Server-derived moderation count.",
    ),
    "banned_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed ban count",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channelFull",
        "Server-derived moderation count.",
    ),
    "online_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "ephemeral live presence count",
        "src/tgcli/clone/roster.py",
        "core.telegram.org/constructor/channelFull",
        "Live online presence counter.",
    ),
    "exported_invite": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.ExportChatInviteRequest",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channelFull",
        "Source invite links are unique server tokens tied to the source chat.",
    ),
    "migrated_from_chat_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-recorded basic-group migration id",
        "src/tgcli/clone/attribution.py",
        "core.telegram.org/constructor/channelFull",
        "Historical migration lineage cannot be forged on a new channel.",
    ),
    "migrated_from_max_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-recorded basic-group migration boundary",
        "src/tgcli/clone/attribution.py",
        "core.telegram.org/constructor/channelFull",
        "Historical migration boundary cannot be forged.",
    ),
    "pinned_msg_id": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdatePinnedMessageRequest",
        "src/tgcli/clone/pin.py, src/tgcli/clone/sync.py",
        "src/tgcli/clone/pin.py:sync_phase, src/tgcli/clone/sync.py:_sync_presentation",
        (
            "Summary pointer for pinned messages. Canonical multi-pin, default-sync, "
            "unpin, forum, and discussion pin gaps are tracked on Message.pinned."
        ),
    ),
    "stickerset": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.SetStickersRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.setStickers",
        (
            "Returns PARTICIPANTS_TOO_FEW below the supergroup member threshold (>= "
            "100 members), impossible on a 1-member private clone."
        ),
    ),
    "available_min_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer history floor",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer visibility boundary.",
    ),
    "folder_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdateDialogFilterRequest",
        "src/tgcli/clone/ergonomics.py",
        "src/tgcli/clone/ergonomics.py:_ensure_folder",
        (
            "Viewer archive folder. Destinations are deliberately filed in the Clone "
            "dialog folder by ergonomics.py."
        ),
    ),
    "linked_chat_id": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.SetDiscussionGroupRequest",
        "src/tgcli/clone/discussion.py, src/tgcli/clone/init_peers.py",
        (
            "src/tgcli/clone/discussion.py:linked_chat_id, "
            "src/tgcli/clone/init_peers.py:init_discussion"
        ),
        (
            "Detected via linked_chat_id and replicated as a private owned discussion "
            "megagroup."
        ),
    ),
    "location": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.CreateChannelRequest, channels.EditLocationRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/nearby, core.telegram.org/method/channels.editLocation",
        (
            "Intentionally not mirrored. Geogroups require geo_point at creation time "
            "and advertise the peer publicly via contacts.getLocated, breaking the "
            "private-clone invariant."
        ),
    ),
    "slowmode_seconds": _proven(
        Ceiling.NATIVE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleSlowModeRequest",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Compare in verify only. No restrictions, purchases or paid features "
            "are applied by this policy."
        ),
    ),
    "slowmode_next_send_date": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer cooldown timestamp",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer slowmode cooldown.",
    ),
    "stats_dc": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned stats datacenter id",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Internal Telegram routing hint.",
    ),
    "call": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "ephemeral active group call handle",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/channelFull",
        "Live call reference cannot be archived natively.",
    ),
    "ttl_period": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetHistoryTTLRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/messages.setHistoryTTL",
        (
            "Intentionally not mirrored because copying an auto-delete timer would "
            "erase the cloned archive."
        ),
    ),
    "pending_suggestions": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "client UI hint list",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Admin UI prompts with no archive value.",
    ),
    "groupcall_default_join_as": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer call join preference",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer preference.",
    ),
    "theme_emoticon": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatThemeRequest",
        "src/tgcli/clone/init_peers.py",
        "tests/test_clone_appearance.py",
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "requests_pending": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "pending user join requests count",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Live moderation queue state.",
    ),
    "recent_requesters": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "pending user join requester ids",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Live moderation queue state.",
    ),
    "default_send_as": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SaveDefaultSendAsRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer send-as preference.",
    ),
    "available_reactions": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatAvailableReactionsRequest",
        "src/tgcli/clone/init_peers.py",
        (
            "core.telegram.org/method/messages.setChatAvailableReactions, "
            "core.telegram.org/api/reactions"
        ),
        (
            "New clones request the source reaction policy, "
            "subject to server approval. Custom emoji reactions require destination "
            "boosts."
        ),
    ),
    "reactions_limit": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatAvailableReactionsRequest",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/method/messages.setChatAvailableReactions",
        (
            "New clones request the per-post reaction limit alongside "
            "available_reactions without boosts."
        ),
    ),
    "stories": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "active peer stories container",
        "src/tgcli/clone/snapshot.py",
        "core.telegram.org/api/stories",
        (
            "Channel story posting requires boosts and expires. Message-linked "
            "stories are tracked under MessageMediaStory."
        ),
    ),
    "wallpaper": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatWallPaperRequest",
        "src/tgcli/clone/init_peers.py",
        ("tests/test_clone_appearance.py"),
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "boosts_applied": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer boosts applied to source",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Per-viewer boost counter.",
    ),
    "boosts_unrestrict": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.SetBoostsToUnblockRestrictionsRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Group boost-unblock threshold is irrelevant on a private creator-only clone.",
    ),
    "emojiset": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.SetEmojiStickersRequest",
        "src/tgcli/clone/init_peers.py",
        "tests/test_clone_appearance.py",
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "bot_verification": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "third-party bot verification object",
        "src/tgcli/clone/init_peers.py",
        "core.telegram.org/constructor/channelFull",
        "Assigned only by an authorized verification bot.",
    ),
    "stargifts_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed received Star Gifts count",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/constructor/channelFull",
        "Real Star Gifts cannot be duplicated.",
    ),
    "send_paid_messages_stars": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.UpdatePaidMessagesPriceRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.updatePaidMessagesPrice",
        "Monetization setting intentionally left unset on a private archive clone.",
    ),
    "main_tab": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.SetMainProfileTabRequest",
        "src/tgcli/clone/init_peers.py",
        ("tests/test_clone_appearance.py"),
        (
            "Creation only. Copy supported values without payment. Refusals are "
            "warnings. Verify compares later drift without changing settings."
        ),
    ),
    "guard_bot_id": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "channels.ToggleJoinRequestRequest (guard_bot=InputUser)",
        "src/tgcli/commands/clone.py",
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/ChatManager.cpp, "
            "telethon.tl.functions.channels.ToggleJoinRequestRequest"
        ),
        (
            "TDLib documents exact preconditions for "
            "channels.ToggleJoinRequestRequest(guard_bot=...): admin-only on "
            "source, ordinary supergroup only (not broadcast, gigagroup, or "
            "monoforum), requires can_restrict_members right, join_request=True, "
            "and a bot with User.bot_guard=True already promoted as admin with "
            "invite_users right. Intentionally not mirrored because join-request "
            "gating is irrelevant and adding a third-party admin bot violates the "
            "private creator-only clone invariant."
        ),
    ),
    "share_theme": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetShareThemeRequest, messages.GetShareThemeBackdropsRequest",
        "src/tgcli/commands/clone.py",
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/ThemeManager.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/api/"
            "api_share_themes.cpp, "
            "telethon.tl.functions.messages.SetShareThemeRequest"
        ),
        (
            "TDLib and TDesktop prove messages.SetShareThemeRequest requires a "
            "public channel username (The chat must have a username and "
            "!channel->username().isEmpty()) plus can_change_info right, and "
            "ShareThemeGift requires an upgraded StarGift owned by the chat via "
            "InputShareThemeGift(InputSavedStarGift). Intentionally not mirrored "
            "because private clone destinations must not hold a public username."
        ),
    ),
}


CHAT_FIELDS: dict[str, FidelityEntry] = {
    "id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-assigned basic-group id",
        "src/tgcli/clone/attribution.py",
        "src/tgcli/clone/attribution.py:source_kind",
        (
            "Basic groups archive into private broadcast channels with a new "
            "destination peer id."
        ),
    ),
    "title": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditTitleRequest",
        "src/tgcli/commands/clone.py, src/tgcli/clone/cdc.py",
        "src/tgcli/commands/clone.py:_shape_destination",
        (
            "Copied with the [Clone] prefix onto the destination channel and synced "
            "on drift."
        ),
    ),
    "photo": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditPhotoRequest",
        "src/tgcli/clone/init_peers.py",
        "src/tgcli/clone/init_peers.py:copy_profile",
        "Static basic-group avatar copied onto the destination channel.",
    ),
    "participants_count": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-computed member count",
        "src/tgcli/clone/roster.py",
        "src/tgcli/clone/roster.py:collect",
        "Cannot be spoofed. Basic-group members are archived in participants.jsonl.",
    ),
    "date": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned creation timestamp",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/channels.createChannel",
        "Destination gets its own creation timestamp.",
    ),
    "version": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-incremented basic-group revision",
        "src/tgcli/clone/resolve.py",
        "telethon.tl.types.Chat.version",
        "Internal Telegram version counter for legacy basic groups.",
    ),
    "creator": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-managed ownership flag",
        "src/tgcli/clone/init_peers.py",
        "src/tgcli/clone/init_peers.py:is_private_owned_broadcast",
        "Cloning account always owns the destination channel.",
    ),
    "left": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "viewer membership flag",
        "src/tgcli/clone/resolve.py",
        "telethon.tl.types.Chat.left",
        "Per-viewer membership state on the source basic group.",
    ),
    "deactivated": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server basic-group deactivation flag",
        "src/tgcli/clone/attribution.py",
        "src/tgcli/clone/attribution.py:source_kind",
        "Refused cleanly with PolicyError when the basic group is deactivated.",
    ),
    "call_active": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "ephemeral live call state",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Chat.call_active",
        "Live call presence is ephemeral.",
    ),
    "call_not_empty": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "ephemeral live call state",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Chat.call_not_empty",
        "Live call presence is ephemeral.",
    ),
    "noforwards": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ToggleNoForwardsRequest",
        "src/tgcli/clone/transport.py",
        (
            "core.telegram.org/method/messages.toggleNoForwards, "
            "src/tgcli/clone/transport.py:decide"
        ),
        (
            "Read from basic-group source to trigger reupload. Opt-in mirroring gap "
            "is tracked canonically on Channel.noforwards."
        ),
    ),
    "migrated_to": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server migration pointer",
        "src/tgcli/clone/attribution.py",
        "src/tgcli/clone/attribution.py:source_kind",
        (
            "Refused with PolicyError directing the operator to clone the target "
            "supergroup instead."
        ),
    ),
    "admin_rights": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "viewer admin permissions on source",
        "src/tgcli/clone/init_peers.py",
        "telethon.tl.types.Chat.admin_rights",
        "Viewer permission bitmask on the source basic group.",
    ),
    "default_banned_rights": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.EditChatDefaultBannedRightsRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/messages.editChatDefaultBannedRights",
        (
            "Basic groups archive into broadcast channels where member send "
            "restrictions do not apply. Megagroup gap is tracked on "
            "Channel.default_banned_rights."
        ),
    ),
}


CHAT_FULL_FIELDS: dict[str, FidelityEntry] = {
    "id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-assigned basic-group id",
        "src/tgcli/clone/state.py",
        "src/tgcli/clone/state.py",
        "Destination channel gets a new server peer id.",
    ),
    "about": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.EditChatAboutRequest",
        "src/tgcli/clone/init_peers.py",
        "src/tgcli/clone/init_peers.py:copy_profile",
        (
            "Copied via GetFullChatRequest on init. Drift and empty-clear gaps are "
            "tracked canonically on ChannelFull.about."
        ),
    ),
    "participants": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-managed basic-group member list",
        "src/tgcli/clone/roster.py",
        "src/tgcli/clone/roster.py:collect",
        "Cannot be replicated on a private clone. Archived in participants.jsonl.",
    ),
    "notify_settings": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "account.UpdateNotifySettingsRequest",
        "src/tgcli/clone/ergonomics.py",
        "src/tgcli/clone/ergonomics.py:_mute_peer",
        "Per-viewer notification preference. Destination is muted by ergonomics.py.",
    ),
    "can_set_username": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "viewer capability flag",
        "src/tgcli/clone/init_peers.py",
        "telethon.tl.types.ChatFull.can_set_username",
        "Viewer permission bit.",
    ),
    "has_scheduled": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "admin-only scheduled queue flag",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.ChatFull.has_scheduled",
        "Pending scheduled queue is not delivered history.",
    ),
    "translations_disabled": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.TogglePeerTranslationsRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/translation",
        "Per-viewer translation popup dismissal.",
    ),
    "has_welcome_messages": _inferred(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "ephemeral.GetWelcomeMessagesRequest",
        "src/tgcli/clone/verify.py",
        "telethon.tl.types.ChatFull.has_welcome_messages",
        (
            "Basic group template support cannot be inferred from ChannelFull. "
            "The channel verifier does not fetch ChatFull for basic groups."
        ),
    ),
    "chat_photo": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditPhotoRequest",
        "src/tgcli/clone/init_peers.py",
        "src/tgcli/clone/init_peers.py:copy_profile",
        (
            "Static avatar copied on init. Animated and deletion gaps are tracked "
            "canonically on ChannelFull.chat_photo."
        ),
    ),
    "exported_invite": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "messages.ExportChatInviteRequest",
        "src/tgcli/clone/init_peers.py",
        "telethon.tl.types.ChatFull.exported_invite",
        "Invite link token bound to the source chat.",
    ),
    "bot_info": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-derived bot member list",
        "src/tgcli/clone/init_peers.py",
        "telethon.tl.types.ChatFull.bot_info",
        "Populated only by bots present in the group.",
    ),
    "pinned_msg_id": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdatePinnedMessageRequest",
        "src/tgcli/clone/pin.py",
        "src/tgcli/clone/pin.py:_source_pinned_msg_id",
        (
            "Basic groups sync only the single latest pinned_msg_id. Multi-pin gap is "
            "tracked canonically on Message.pinned."
        ),
    ),
    "folder_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdateDialogFilterRequest",
        "src/tgcli/clone/ergonomics.py",
        "src/tgcli/clone/ergonomics.py:_ensure_folder",
        "Per-viewer folder placement.",
    ),
    "call": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "ephemeral active group call handle",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.ChatFull.call",
        "Live call reference cannot be archived natively.",
    ),
    "ttl_period": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetHistoryTTLRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/messages.setHistoryTTL",
        "Intentionally not mirrored because auto-delete would erase the archive.",
    ),
    "groupcall_default_join_as": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "viewer call join preference",
        "src/tgcli/commands/clone.py",
        "telethon.tl.types.ChatFull.groupcall_default_join_as",
        "Per-viewer preference.",
    ),
    "theme_emoticon": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatThemeRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/api/themes",
        (
            "Mirror of ChannelFull.theme_emoticon, tracked canonically on "
            "ChannelFull.theme_emoticon."
        ),
    ),
    "requests_pending": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "pending user join requests count",
        "src/tgcli/commands/clone.py",
        "telethon.tl.types.ChatFull.requests_pending",
        "Live moderation queue state.",
    ),
    "recent_requesters": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "pending user join requester ids",
        "src/tgcli/commands/clone.py",
        "telethon.tl.types.ChatFull.recent_requesters",
        "Live moderation queue state.",
    ),
    "available_reactions": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatAvailableReactionsRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/messages.setChatAvailableReactions",
        (
            "Mirror of ChannelFull.available_reactions, tracked canonically on "
            "ChannelFull.available_reactions."
        ),
    ),
    "reactions_limit": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_IMPLEMENTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SetChatAvailableReactionsRequest",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/messages.setChatAvailableReactions",
        (
            "Mirror of ChannelFull.reactions_limit, tracked canonically on "
            "ChannelFull.reactions_limit."
        ),
    ),
}


FORUM_TOPIC_FIELDS: dict[str, FidelityEntry] = {
    "id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-assigned topic root message id",
        "src/tgcli/clone/topics.py, src/tgcli/clone/state.py",
        "src/tgcli/clone/topics.py:create_topic",
        (
            "Destination assigns a new topic id mapped in CloneState.topic_map "
            "(except General topic id 1)."
        ),
    ),
    "date": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned topic creation timestamp",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Topic creation timestamp cannot be backdated.",
    ),
    "peer": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "destination forum peer",
        "src/tgcli/clone/topics.py",
        "src/tgcli/clone/topics.py:create_topic",
        "Always points to the cloned destination forum megagroup.",
    ),
    "title": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.CreateForumTopicRequest, messages.EditForumTopicRequest",
        "src/tgcli/clone/topics.py, src/tgcli/clone/sync.py",
        "src/tgcli/clone/topics.py:create_topic, src/tgcli/clone/topics.py:edit_topic",
        (
            "Copied on topic creation, lazy ensure_topic discovery, and "
            "MessageActionTopicEdit."
        ),
    ),
    "icon_color": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.CreateForumTopicRequest",
        "src/tgcli/clone/topics.py, src/tgcli/clone/sync.py",
        "core.telegram.org/api/forum, src/tgcli/clone/topics.py:ensure_topic",
        (
            "Copied from MessageActionTopicCreate and "
            "during lazy topic creation from "
            "GetForumTopicsByIDRequest."
        ),
    ),
    "top_message": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed latest message id in topic",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Automatically updated by Telegram as messages arrive.",
    ),
    "read_inbox_max_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer topic read watermark",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Per-viewer read state.",
    ),
    "read_outbox_max_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer topic outbox read watermark",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Per-viewer read state.",
    ),
    "unread_count": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer unread counter",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Per-viewer unread counter.",
    ),
    "unread_mentions_count": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer unread mentions counter",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Per-viewer unread counter.",
    ),
    "unread_reactions_count": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer unread reactions counter",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Per-viewer unread counter.",
    ),
    "unread_poll_votes_count": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "viewer unread poll votes counter",
        "src/tgcli/clone/topics.py",
        "telethon.tl.types.ForumTopic.unread_poll_votes_count",
        "Per-viewer unread poll votes counter.",
    ),
    "from_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned topic creator peer",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Destination topics are always created by the cloning account.",
    ),
    "notify_settings": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "account.UpdateNotifySettingsRequest",
        "src/tgcli/clone/ergonomics.py",
        "core.telegram.org/api/forum",
        "Per-viewer topic notification setting.",
    ),
    "my": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer topic ownership flag",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Always True for the cloning account on destination.",
    ),
    "closed": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.EditForumTopicRequest",
        "src/tgcli/clone/topics.py",
        "tests/test_clone_topics.py",
        (
            "With --posts-first reconcile mapped topics after backfill, "
            "including closed state and General visibility. Use --pins for pin order. "
            "Preserve manual pins. Copy title_missing at topic creation."
        ),
    ),
    "pinned": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        (
            "messages.UpdatePinnedForumTopicRequest, "
            "messages.ReorderPinnedForumTopicsRequest"
        ),
        "src/tgcli/clone/topics.py",
        "tests/test_clone_topics.py",
        (
            "With --posts-first reconcile mapped topics after backfill, "
            "including closed state and General visibility. Use --pins for pin order. "
            "Preserve manual pins. Copy title_missing at topic creation."
        ),
    ),
    "short": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "TL short-constructor transport flag",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Transport hint indicating omitted topic metadata fields.",
    ),
    "hidden": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.EditForumTopicRequest",
        "src/tgcli/clone/topics.py",
        "tests/test_clone_topics.py",
        (
            "With --posts-first reconcile mapped topics after backfill, "
            "including closed state and General visibility. Use --pins for pin order. "
            "Preserve manual pins. Copy title_missing at topic creation."
        ),
    ),
    "title_missing": _inferred(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.CreateForumTopicRequest",
        "src/tgcli/clone/topics.py",
        ("tests/test_clone_topics.py"),
        (
            "With --posts-first reconcile mapped topics after backfill, "
            "including closed state and General visibility. Use --pins for pin order. "
            "Preserve manual pins. Copy title_missing at topic creation."
        ),
    ),
    "icon_emoji_id": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.CreateForumTopicRequest, messages.EditForumTopicRequest",
        "src/tgcli/clone/topics.py, src/tgcli/clone/sync.py",
        "core.telegram.org/api/forum, src/tgcli/clone/topics.py:ensure_topic",
        (
            "Non-Premium accounts can use default topic icons and Premium accounts "
            "can use any custom emoji. Copied from MessageActionTopicCreate and "
            "MessageActionTopicEdit with refusal fallback, also copied by "
            "topics.ensure_topic."
        ),
    ),
    "draft": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer local draft state",
        "src/tgcli/clone/topics.py",
        "core.telegram.org/api/forum",
        "Per-viewer unsent draft message.",
    ),
}


MESSAGE_FIELDS: dict[str, FidelityEntry] = {
    "id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-assigned sequential message id",
        "src/tgcli/clone/statedb.py",
        "src/tgcli/clone/statedb.py",
        "Destination assigns sequential ids mapped in SQLite id_map.",
    ),
    "peer_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "destination peer replaces source peer",
        "src/tgcli/clone/send.py",
        "src/tgcli/clone/send.py",
        "Always the destination channel or discussion group.",
    ),
    "date": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned send timestamp",
        "src/tgcli/clone/send.py",
        (
            "core.telegram.org/method/messages.sendMessage, "
            "core.telegram.org/method/messages.initHistoryImport"
        ),
        (
            "Original send timestamp cannot be spoofed on SendMessage, SendMedia, or "
            "ForwardMessages. messages.initHistoryImport only supports foreign-app "
            "export formats into eligible chats."
        ),
    ),
    "message": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.SendMessageRequest, messages.SendMediaRequest",
        "src/tgcli/clone/send.py",
        "src/tgcli/clone/send.py:_send, src/tgcli/clone/send.py:split_caption",
        (
            "Preserved verbatim with UTF-16 boundary splitting into CaptionRest "
            "messages when text or caption exceeds account limits."
        ),
    ),
    "out": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "viewer direction flag",
        "src/tgcli/clone/attribution.py",
        "src/tgcli/clone/attribution.py:author_of",
        (
            "Read from source for dialog author attribution, always outgoing in "
            "destination."
        ),
    ),
    "mentioned": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer mention badge flag",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Per-viewer notification state.",
    ),
    "media_unread": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "viewer played-media badge flag",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Per-viewer state.",
    ),
    "silent": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        (
            "messages.SendMessageRequest, messages.SendMediaRequest, "
            "messages.SendMultiMediaRequest, messages.ForwardMessagesRequest"
        ),
        "src/tgcli/clone/send.py",
        ("tests/test_clone_send_fidelity.py"),
        (
            "Split forward batches by silent flag. Preserve silent on forwards, "
            "standalone sends, albums, snapshots and continuations. Verify "
            "checks the copied flag."
        ),
    ),
    "post": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "broadcast channel post flag",
        "src/tgcli/clone/send.py",
        "src/tgcli/clone/send.py",
        (
            "Automatically True on broadcast destinations and False on forum and "
            "discussion megagroups."
        ),
    ),
    "from_scheduled": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server historical delivery flag",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Cannot be set retroactively on regular sends.",
    ),
    "legacy": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "deprecated Telegram flag",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Legacy client compatibility flag.",
    ),
    "edit_hide": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-controlled silent edit flag",
        "src/tgcli/clone/cdc.py",
        "core.telegram.org/constructor/message",
        "Cannot be set by client sends.",
    ),
    "pinned": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdatePinnedMessageRequest",
        "src/tgcli/clone/pin.py",
        "tests/test_clone_pin.py",
        (
            "With --pins mirror mapped pins for posts and linked "
            "discussions, including auto-forward anchors. Preserve manual pins."
        ),
    ),
    "noforwards": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SendMessageRequest (bot-only flag)",
        "src/tgcli/clone/transport.py",
        (
            "core.telegram.org/method/messages.sendMessage, "
            "src/tgcli/clone/transport.py:decide"
        ),
        (
            "Per-message noforwards is documented as bot-only on Send* requests. Read "
            "from source to force reupload."
        ),
    ),
    "invert_media": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        (
            "messages.SendMessageRequest, messages.SendMediaRequest, "
            "messages.SendMultiMediaRequest"
        ),
        "src/tgcli/clone/send.py, src/tgcli/clone/verify.py",
        "src/tgcli/clone/send.py:_send, src/tgcli/clone/verify.py",
        (
            "Forwarded explicitly on text, media, and album sends and audited by "
            "clone verify."
        ),
    ),
    "offline": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "local client offline queue flag",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.offline",
        "Transient client-local state.",
    ),
    "video_processing_pending": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "transient server transcoding flag",
        "src/tgcli/clone/cdc.py, src/tgcli/clone/sync.py",
        (
            "src/tgcli/clone/cdc.py:is_video_processing, "
            "src/tgcli/clone/sync.py:run_posts_window"
        ),
        (
            "sync.py defers cloning batches with video_processing_pending=True until "
            "transcoding completes."
        ),
    ),
    "paid_suggested_post_stars": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-assigned Stars payment flag",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.paid_suggested_post_stars",
        "Escrow payment state cannot be forged.",
    ),
    "paid_suggested_post_ton": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-assigned TON payment flag",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.paid_suggested_post_ton",
        "Escrow payment state cannot be forged.",
    ),
    "from_id": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.SNAPSHOT,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest",
        "src/tgcli/clone/attribution.py, src/tgcli/clone/send.py",
        (
            "src/tgcli/clone/attribution.py:author_of, "
            "src/tgcli/clone/send.py:drops_author"
        ),
        (
            "Preserved as fwd_from on unprotected forwards with drop_author=False. "
            "Telegram forbids spoofing from_id on new sends, so reuploads render an "
            "author prefix with optional mention."
        ),
    ),
    "from_boosts_applied": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed sender boost badge",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/api/boost",
        "Cannot be set by sender.",
    ),
    "from_rank": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-computed sender admin rank badge",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.from_rank",
        "Tied to source group admin titles and cannot be set per message.",
    ),
    "saved_peer_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "Saved Messages sub-dialog peer",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Only used inside Saved Messages.",
    ),
    "fwd_from": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest",
        (
            "src/tgcli/clone/send.py, src/tgcli/clone/reforward.py, "
            "src/tgcli/clone/attribution.py"
        ),
        (
            "src/tgcli/clone/reforward.py:locate, "
            "src/tgcli/clone/attribution.py:forwarded_author_of"
        ),
        (
            "Native on unprotected forwards and proven discussion re-forwards. "
            "Protected reuploads render a truthful text attribution prefix because "
            "Telegram forbids forging fwd_from headers."
        ),
    ),
    "via_bot_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SendInlineBotResultRequest",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/method/messages.sendInlineBotResult",
        (
            "Preserved only on unprotected forwards. Inline bot query_id is ephemeral "
            "and cannot be reconstructed on reupload."
        ),
    ),
    "via_business_bot_id": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-assigned Telegram Business bot id",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/api/business",
        "Set only by connected Business bots.",
    ),
    "guestchat_via_from": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-assigned guest chat relay metadata",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.guestchat_via_from",
        "Cannot be set on user sends.",
    ),
    "reply_to": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage, InputReplyToStory, messages.ForwardMessagesRequest",
        (
            "src/tgcli/clone/replies.py, src/tgcli/clone/quotes.py, "
            "src/tgcli/clone/quote_fallback.py"
        ),
        (
            "src/tgcli/clone/replies.py:_classify_header, "
            "src/tgcli/clone/quotes.py:resolve"
        ),
        (
            "Classified exhaustively per field in the MessageReplyHeader and "
            "MessageReplyStoryHeader tables below."
        ),
    ),
    "media": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMedia*",
        (
            "src/tgcli/clone/fidelity.py, src/tgcli/clone/reupload.py, "
            "src/tgcli/clone/snapshot.py"
        ),
        "src/tgcli/clone/fidelity.py:MEDIA_POLICY",
        (
            "Classified exhaustively per constructor and field in the MessageMedia "
            "tables below."
        ),
    ),
    "reply_markup": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SendMessageRequest (bot-only), messages.ForwardMessagesRequest",
        (
            "src/tgcli/clone/fidelity.py, src/tgcli/clone/sync.py, "
            "src/tgcli/clone/verify.py"
        ),
        (
            "core.telegram.org/method/messages.sendMessage, "
            "src/tgcli/clone/fidelity.py:dropped_buttons"
        ),
        (
            "Bot-only on SendMessage and SendMedia, absent on InputSingleMedia, "
            "preserved only on unprotected forwards. Non-forward drops are reported "
            "in markup_dropped. Classified per constructor below."
        ),
    ),
    "entities": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntity*, InputMessageEntityMentionName",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        (
            "src/tgcli/clone/fidelity.py:ENTITY_POLICY, "
            "src/tgcli/clone/send.py:_prepare_entities"
        ),
        "Classified exhaustively per constructor in the MessageEntity table below.",
    ),
    "views": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed view counter",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Cannot be set by users.",
    ),
    "forwards": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-computed forward counter",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Cannot be set by users.",
    ),
    "replies": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.SetDiscussionGroupRequest",
        "src/tgcli/clone/comments.py, src/tgcli/clone/discussion.py",
        "src/tgcli/clone/comments.py:sync_phase",
        (
            "Counter and recent_repliers cannot be spoofed, while actual comment "
            "threads are replicated when the linked discussion group is readable."
        ),
    ),
    "edit_date": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.SNAPSHOT,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.EditMessageRequest",
        "src/tgcli/clone/cdc.py",
        "src/tgcli/clone/cdc.py:apply_edit",
        (
            "Original edit timestamp cannot be backdated. Live and PTS edits are "
            "preserved as edit-reply history, and poll edits refresh in place."
        ),
    ),
    "post_author": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.SNAPSHOT,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.ToggleSignaturesRequest",
        "src/tgcli/clone/attribution.py",
        "src/tgcli/clone/attribution.py:author_of",
        (
            "Arbitrary post_author strings cannot be spoofed on send. "
            "attribution.author_of renders post_author in the prefix when from_id is "
            "absent."
        ),
    ),
    "grouped_id": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.SendMultiMediaRequest, messages.ForwardMessagesRequest",
        "src/tgcli/clone/batching.py, src/tgcli/clone/send.py",
        "src/tgcli/clone/batching.py, src/tgcli/clone/send.py:_send",
        "Album grouping is preserved on both forward and reupload paths.",
    ),
    "reactions": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.SendReactionRequest",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/api/reactions",
        (
            "A single user account cannot reproduce other users' reaction counts or "
            "reactors."
        ),
    ),
    "restriction_reason": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-enforced restriction metadata",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Assigned only by Telegram compliance systems.",
    ),
    "ttl_period": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "inherited from chat history TTL",
        "src/tgcli/commands/clone.py",
        "core.telegram.org/method/messages.setHistoryTTL",
        (
            "Intentionally not mirrored because auto-deletion would destroy archived "
            "messages."
        ),
    ),
    "quick_reply_shortcut_id": _proven(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "Telegram Business quick-reply slot",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/api/business",
        "Account-private Business template reference.",
    ),
    "effect": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        (
            "messages.SendMessageRequest, messages.SendMediaRequest, "
            "messages.SendMultiMediaRequest"
        ),
        "src/tgcli/clone/send.py",
        (
            "core.telegram.org/api/effects, "
            "core.telegram.org/method/messages.sendMessage, "
            "src/tgcli/clone/send.py:_send_request"
        ),
        (
            "Telegram restricts effects to 1-on-1 private chats (EFFECT_CHAT_INVALID "
            "in groups and channels). On EFFECT_CHAT_INVALID the sender retries once "
            "without the effect using the same random IDs and records the fallback."
        ),
    ),
    "factcheck": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "restricted independent fact-checker annotation",
        "src/tgcli/clone/sync.py",
        "core.telegram.org/constructor/message",
        "Cannot be set by regular user accounts.",
    ),
    "report_delivery_until_date": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server delivery-receipt tracking window",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.report_delivery_until_date",
        "Transient delivery-report metadata.",
    ),
    "paid_message_stars": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-recorded Stars fee paid by sender",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.paid_message_stars",
        "Real payment receipt metadata cannot be forged.",
    ),
    "suggested_post": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "monoforum suggested-post workflow state",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.suggested_post",
        "Approval and escrow workflow metadata cannot be duplicated.",
    ),
    "schedule_repeat_period": _inferred(
        Ceiling.VIEWER_STATE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "scheduled-message recurrence interval",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.schedule_repeat_period",
        "Only applies to pending scheduled messages, not delivered history.",
    ),
    "summary_from_language": _inferred(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "server-generated AI summary language hint",
        "src/tgcli/clone/sync.py",
        "telethon.tl.types.Message.summary_from_language",
        "Computed by Telegram servers.",
    ),
    "rich_message": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.P1,
        (
            "messages.ForwardMessagesRequest, messages.SendMessageRequest, "
            "messages.EditMessageRequest"
        ),
        ("src/tgcli/clone/send.py"),
        "tests/test_clone_rich_layout.py, tests/test_clone_rich_album.py",
        (
            "Forward eligible posts and albums. Verify the group, item order and "
            "each member before advancing. Use InputRichMessage for mapped "
            "replies, discussion anchors and reachable unprotected foreign "
            "parents. Read back blocks, attachments, parent, thread and quote. "
            "Protected content and albums requiring a remapped reply fail closed."
        ),
    ),
}


MESSAGE_REPLY_HEADER_FIELDS: dict[str, FidelityEntry] = {
    "reply_to_scheduled": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "scheduled-queue reply flag",
        "src/tgcli/clone/replies.py",
        (
            "core.telegram.org/constructor/messageReplyHeader, "
            "src/tgcli/clone/replies.py:_classify_header"
        ),
        "Scheduled replies cannot reference delivered history and are flattened.",
    ),
    "forum_topic": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.top_msg_id",
        "src/tgcli/clone/topics.py, src/tgcli/clone/replies.py",
        "core.telegram.org/api/forum, src/tgcli/clone/topics.py:place",
        "Preserved on forum destinations via topic_id_of and topics.place.",
    ),
    "quote": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.quote_text",
        "src/tgcli/clone/quotes.py, src/tgcli/clone/quote_fallback.py",
        (
            "core.telegram.org/constructor/inputReplyToMessage, "
            "src/tgcli/clone/quotes.py:resolve"
        ),
        (
            "Derived automatically by Telegram when quote_text is sent. Quote "
            "degradation gaps are tracked on quote_entities, reply_from, and "
            "reply_media."
        ),
    ),
    "reply_to_ephemeral": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "InputReplyToEphemeralMessage (ephemeral.SendMessageRequest only)",
        "src/tgcli/clone/replies.py, src/tgcli/clone/verify.py",
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/MessagesManager.cpp, "
            "tdlib/td:td/telegram/RepliedMessageInfo.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/data/components/"
            "ephemeral_messages.cpp, "
            "src/tgcli/clone/replies.py:_classify_header"
        ),
        (
            "TDLib and TDesktop prove ephemeral messages (EphemeralMessage) are "
            "transient session-scoped bot exchanges delivered only via "
            "UpdateNewEphemeralMessage and never stored in server history returned "
            "by messages.GetHistoryRequest. InputReplyToEphemeralMessage is used "
            "only inside ephemeral.SendMessageRequest targeting a bot (and exposed "
            "as bot-only in td_api), never on regular history sends. replies.py "
            "and verify.py already flatten it defensively."
        ),
    ),
    "reply_to_msg_id": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.reply_to_msg_id",
        "src/tgcli/clone/replies.py, src/tgcli/clone/quotes.py",
        "src/tgcli/clone/replies.py:input_reply, src/tgcli/clone/quotes.py:resolve",
        (
            "Remapped for in-leg, cross-leg, and reachable foreign-peer replies, with "
            "fallback when parent is deleted or unreachable."
        ),
    ),
    "reply_to_peer_id": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.reply_to_peer_id",
        "src/tgcli/clone/quotes.py, src/tgcli/clone/quote_fallback.py",
        (
            "core.telegram.org/constructor/inputReplyToMessage, "
            "src/tgcli/clone/quotes.py:_foreign_native"
        ),
        (
            "Remapped for cross-leg replies and preserved natively for reachable "
            "foreign peers, with blockquote fallback when unreachable or rejected."
        ),
    ),
    "reply_from": _proven(
        Ceiling.SNAPSHOT_ONLY,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server-populated foreign reply attribution",
        "src/tgcli/clone/quote_fallback.py",
        ("tests/test_cli_clone_sync_copy.py"),
        (
            "Use embedded author names when the quoted peer is unavailable. A "
            "fallback prefix is not a native foreign reply."
        ),
    ),
    "reply_media": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.P2,
        "server-populated foreign reply media preview",
        "src/tgcli/clone/quotes.py",
        "tests/test_clone_preview_delivery.py",
        (
            "Forward eligible detached photo and document previews with readback. "
            "A changed preview blocks progress. Threaded replies that require a "
            "different parent cannot attach an arbitrary preview. Report the loss "
            "and leave embedded bytes unchecked."
        ),
    ),
    "reply_to_top_id": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.top_msg_id",
        "src/tgcli/clone/quotes.py, src/tgcli/clone/topics.py",
        "src/tgcli/clone/quotes.py:_place_thread, src/tgcli/clone/topics.py:place",
        "Remapped to destination discussion anchor or forum topic id.",
    ),
    "quote_text": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.quote_text",
        (
            "src/tgcli/clone/replies.py, src/tgcli/clone/quotes.py, "
            "src/tgcli/clone/quote_fallback.py"
        ),
        (
            "src/tgcli/clone/replies.py:input_reply, "
            "src/tgcli/clone/quote_fallback.py:drop_stale_quote"
        ),
        (
            "Preserved natively on in-leg, cross-leg, and reachable foreign quotes, "
            "stripped cleanly on QUOTE_TEXT_INVALID after parent edits, and rendered "
            "as a blockquote on unreachable fallback."
        ),
    ),
    "quote_entities": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.quote_entities",
        ("src/tgcli/clone/send.py"),
        ("tests/test_cli_clone_sync_comments.py"),
        (
            "Normalize native quote entities and rebase fallback spans using "
            "UTF-16. Verify fallback styling independently."
        ),
    ),
    "quote_offset": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.quote_offset",
        "src/tgcli/clone/replies.py, src/tgcli/clone/quotes.py",
        "src/tgcli/clone/replies.py:input_reply",
        "Preserved on native quote replies.",
    ),
    "todo_item_id": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.todo_item_id",
        "src/tgcli/clone/replies.py",
        "core.telegram.org/api/todo, src/tgcli/clone/replies.py:_classify_header",
        (
            "Mapped snapshots retain the parent reply. The selector is reported "
            "as a degradation. Native external targets retain the selector."
        ),
    ),
    "poll_option": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.poll_option",
        "src/tgcli/clone/replies.py",
        (
            "core.telegram.org/constructor/inputReplyToMessage, "
            "src/tgcli/clone/replies.py:_classify_header"
        ),
        (
            "Mapped snapshots retain the parent reply. The selector is reported "
            "as a degradation. Native external targets retain the selector."
        ),
    ),
    "quote_rich": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputReplyToMessage.quote_rich",
        (
            "src/tgcli/clone/replies.py, src/tgcli/clone/quotes.py, "
            "src/tgcli/clone/quote_fallback.py, src/tgcli/clone/verify.py"
        ),
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/MessageQuote.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/data/"
            "data_histories.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/history/"
            "history_item_components.cpp, "
            "src/tgcli/clone/replies.py:_validate_parent_and_quote"
        ),
        (
            "TDLib and TDesktop prove regular user clients send "
            "InputReplyToMessage.quote_rich (up to 32 allowed inline RichText "
            "items, mutually exclusive with quote_text because Telegram rejects "
            "flat copies of rich quotes) when replying to a RichMessage post. "
            "replies.py validates mutual exclusivity and quote_offset without "
            "quote_text, quotes.py forwards quote_rich, quote_fallback.py renders "
            "rich excerpts and strips stale quote_rich on QUOTE_ errors, and "
            "verify.py checks read-back equality. Live server acceptance against "
            "a cloned RichMessage remains unverified."
        ),
    ),
}


MESSAGE_REPLY_STORY_HEADER_FIELDS: dict[str, FidelityEntry] = {
    key: _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "InputReplyToStory",
        "src/tgcli/clone/verify.py",
        "core.telegram.org/api/stories#replying-to-stories",
        (
            "Telegram requires the destination to be the story author. A "
            "separate clone cannot reproduce this reply. Verify reports the "
            "original peer and story ID without contacting the author."
        ),
    )
    for key in ("peer", "story_id")
}


MESSAGE_MEDIA_CONSTRUCTORS: dict[str, FidelityEntry] = {
    "MessageMediaEmpty": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.SendMessageRequest",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "src/tgcli/clone/fidelity.py:MEDIA_POLICY",
        "Treated as plain text message and never skipped.",
    ),
    "MessageMediaPhoto": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedPhoto, InputMediaPhoto",
        (
            "src/tgcli/clone/reupload.py, src/tgcli/clone/fidelity.py, "
            "src/tgcli/clone/send.py"
        ),
        (
            "core.telegram.org/constructor/inputMediaPhoto, "
            "src/tgcli/clone/reupload.py:uploaded_media"
        ),
        (
            "Preserves largest photo size and spoiler. TTL photos are skipped as "
            "MessageMediaPhotoTTL. Live Photo video and flag gaps are tracked on "
            "MessageMediaPhoto.video."
        ),
    ),
    "MessageMediaGeo": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaGeoPoint",
        "src/tgcli/clone/fidelity.py",
        "src/tgcli/clone/fidelity.py:inline_input_media",
        (
            "Copies lat, long, and accuracy_radius without file transfer. "
            "GeoPointEmpty is skipped and reported."
        ),
    ),
    "MessageMediaContact": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaContact",
        "src/tgcli/clone/fidelity.py",
        "src/tgcli/clone/fidelity.py:inline_input_media",
        (
            "Copies phone_number, first_name, last_name, and vcard. Telegram resolves "
            "user_id from phone_number."
        ),
    ),
    "MessageMediaUnsupported": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "opaque future-layer placeholder",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/sync.py",
        "src/tgcli/clone/fidelity.py:MEDIA_POLICY",
        "Skipped and reported in skipped_unsupported.",
    ),
    "MessageMediaDocument": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument, InputMediaDocument",
        "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
        (
            "src/tgcli/clone/reupload.py:uploaded_media, "
            "src/tgcli/clone/send.py:_input_media_from"
        ),
        (
            "Preserves bytes, mime_type, attributes, still thumb, spoiler, "
            "nosound_video, video_cover, and video_timestamp within 2 GB and 4 GB "
            "account limits. Sticker-pack reupload loss is tracked under "
            "DocumentAttributeSticker."
        ),
    ),
    "MessageMediaWebPage": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaWebPage, messages.SendMessageRequest",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "src/tgcli/clone/fidelity.py:inline_input_media",
        (
            "Uses InputMediaWebPage for manual previews and explicit sizes. Preview "
            "content is re-fetched live by Telegram."
        ),
    ),
    "MessageMediaVenue": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaVenue",
        "src/tgcli/clone/fidelity.py",
        "src/tgcli/clone/fidelity.py:inline_input_media",
        (
            "Copies geo, accuracy_radius, title, address, provider, venue_id, and "
            "venue_type."
        ),
    ),
    "MessageMediaGame": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        ("tests/test_clone_interactive_forward.py"),
        (
            "Eligible broadcasts retry once with attribution on explicit "
            "copy refusal. Readback checks identity and available content. "
            "References alone cannot certify story details. A labeled snapshot "
            "preserves visible metadata only. Server parity is unverified."
        ),
    ),
    "MessageMediaInvoice": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        ("tests/test_clone_interactive_forward.py"),
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaGeoLive": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaGeoLive, InputMediaGeoPoint",
        "src/tgcli/clone/fidelity.py",
        ("tests/test_clone_special_media_fidelity.py"),
        (
            "Preserve the static map location on reconstruction. Report lost "
            "live metadata. Do not start a new live location session."
        ),
    ),
    "MessageMediaPoll": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        ("tests/test_clone_interactive_forward.py"),
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaDice": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaDice, messages.ForwardMessagesRequest",
        "src/tgcli/clone/fidelity.py",
        "src/tgcli/clone/fidelity.py:inline_input_media",
        (
            "Unprotected forwards keep rolled value. Reuploads send "
            "InputMediaDice(emoticon), which rolls a new server-generated value "
            "because Telegram forbids setting dice outcomes."
        ),
    ),
    "MessageMediaStory": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        "tests/test_clone_interactive_forward.py",
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaGiveaway": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        "tests/test_clone_interactive_forward.py",
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaGiveawayResults": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        "tests/test_clone_interactive_forward.py",
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaPaidMedia": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        ("tests/test_clone_interactive_forward.py"),
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaToDo": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        "tests/test_clone_interactive_forward.py",
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaVideoStream": _inferred(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.TL_SCHEMA_ONLY,
        Priority.NONE,
        "messages.ForwardMessagesRequest or labeled snapshot",
        "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
        ("tests/test_clone_interactive_forward.py"),
        (
            "Attempt native forward with readback when permitted. A labeled "
            "snapshot preserves only visible metadata on refusal or when a "
            "mapped reply is required. Server parity is unverified."
        ),
    ),
    "MessageMediaWidget": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        ("messages.ForwardMessagesRequest or labeled snapshot"),
        ("src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py"),
        ("tests/test_clone_interactive_forward.py"),
        (
            "Forward with attribution and verify public state and payload "
            "digest. Private state and query capability are not guaranteed. The "
            "snapshot excludes payloads."
        ),
    ),
}


MESSAGE_MEDIA_FIELDS: dict[str, dict[str, FidelityEntry]] = {
    "MessageMediaEmpty": {},
    "MessageMediaPhoto": {
        "spoiler": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedPhoto.spoiler, InputMediaPhoto.spoiler",
            "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
            "src/tgcli/clone/reupload.py:uploaded_media",
            "Preserved on single reuploads, by-reference sends, and albums.",
        ),
        "live_photo": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedPhoto.live_photo, InputMediaPhoto.live_photo",
            "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
            (
                "core.telegram.org/constructor/inputMediaPhoto, "
                "core.telegram.org/constructor/inputMediaUploadedPhoto"
            ),
            (
                "Validated with the paired video. Live server validation is "
                "tracked canonically on MessageMediaPhoto.video."
            ),
        ),
        "photo": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedPhoto.file, InputMediaPhoto.id",
            "src/tgcli/clone/reupload.py",
            "src/tgcli/clone/reupload.py:download_for_reupload",
            "Downloaded at largest PhotoSize and uploaded as JPEG.",
        ),
        "ttl_seconds": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedPhoto.ttl_seconds (one-to-one only)",
            "src/tgcli/clone/fidelity.py",
            (
                "core.telegram.org/constructor/inputMediaUploadedPhoto, "
                "src/tgcli/clone/fidelity.py:unsupported_kind"
            ),
            (
                "Skipped as MessageMediaPhotoTTL because self-destructing photos are "
                "restricted to private chats and incompatible with permanent "
                "archives."
            ),
        ),
        "video": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaPhoto.video, InputMediaUploadedPhoto.video (InputDocument)",
            "src/tgcli/clone/reupload.py",
            ("tests/test_clone_live_photo.py"),
            (
                "Transfer motion and still together, including reference refresh "
                "and album registration. Reject incomplete pairs. Tested on "
                "local TL wire only."
            ),
        ),
    },
    "MessageMediaGeo": {
        "geo": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaGeoPoint.geo_point",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copies lat, long, and accuracy_radius.",
        ),
    },
    "MessageMediaContact": {
        "phone_number": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaContact.phone_number",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "first_name": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaContact.first_name",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "last_name": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaContact.last_name",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "vcard": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaContact.vcard",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "user_id": _inferred(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "server-resolved from phone_number",
            "src/tgcli/clone/fidelity.py",
            "telethon.tl.types.InputMediaContact",
            (
                "InputMediaContact has no user_id field. Telegram populates it "
                "automatically when phone_number matches an account."
            ),
        ),
    },
    "MessageMediaUnsupported": {},
    "MessageMediaDocument": {
        "nopremium": _inferred(
            Ceiling.VIEWER_STATE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "viewer tier hint",
            "src/tgcli/clone/reupload.py",
            "telethon.tl.types.MessageMediaDocument.nopremium",
            "Server flag reflecting viewer Premium status.",
        ),
        "spoiler": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedDocument.spoiler, InputMediaDocument.spoiler",
            "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
            "src/tgcli/clone/reupload.py:uploaded_media",
            "Preserved on single reuploads, by-reference sends, and albums.",
        ),
        "video": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "DocumentAttributeVideo, InputMediaUploadedDocument.nosound_video",
            "src/tgcli/clone/reupload.py",
            "src/tgcli/clone/reupload.py:uploaded_media",
            "Preserved through document attributes and nosound_video.",
        ),
        "round": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "DocumentAttributeVideo(round_message=True)",
            "src/tgcli/clone/reupload.py",
            "src/tgcli/clone/reupload.py:uploaded_media",
            "Preserved through copied document attributes.",
        ),
        "voice": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "DocumentAttributeAudio(voice=True)",
            "src/tgcli/clone/reupload.py",
            "src/tgcli/clone/reupload.py:uploaded_media",
            "Preserved through copied document attributes.",
        ),
        "document": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedDocument.file, InputMediaDocument.id",
            "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
            (
                "src/tgcli/clone/reupload.py:uploaded_media, "
                "src/tgcli/clone/send.py:reupload_batch"
            ),
            (
                "Copied by reference on unprotected sources or downloaded and "
                "reuploaded with still thumb and attributes within account file-size "
                "limits."
            ),
        ),
        "alt_documents": _inferred(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "server-generated adaptive bitrate streams",
            "src/tgcli/clone/reupload.py",
            "telethon.tl.types.MessageMediaDocument.alt_documents",
            (
                "Telegram generates HLS alternative bitrates server-side after video "
                "upload."
            ),
        ),
        "video_cover": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedDocument.video_cover, InputMediaDocument.video_cover",
            "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
            (
                "src/tgcli/clone/reupload.py:uploaded_video_cover, "
                "src/tgcli/clone/send.py:_input_media_from"
            ),
            (
                "Reference sends and albums retain the cover. Uploads register a "
                "separate photo via UploadMediaRequest and fall back without cover on "
                "refusal."
            ),
        ),
        "video_timestamp": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            (
                "InputMediaUploadedDocument.video_timestamp, "
                "InputMediaDocument.video_timestamp"
            ),
            "src/tgcli/clone/reupload.py, src/tgcli/clone/send.py",
            (
                "src/tgcli/clone/reupload.py:uploaded_media, "
                "src/tgcli/clone/send.py:_input_media_from"
            ),
            (
                "Reference sends, uploads, and album conversion carry the start time. "
                "Verification compares the resulting timestamp."
            ),
        ),
        "ttl_seconds": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaUploadedDocument.ttl_seconds (one-to-one only)",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:unsupported_kind",
            (
                "Skipped as MessageMediaDocumentTTL because self-destructing media is "
                "restricted to one-to-one chats and incompatible with archives."
            ),
        ),
    },
    "MessageMediaWebPage": {
        "webpage": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaWebPage.url",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            (
                "Telegram re-fetches live preview content from webpage.url. Rendering "
                "depends on live origin availability."
            ),
        ),
        "force_large_media": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaWebPage.force_large_media",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Passed through via fidelity.inline_input_media.",
        ),
        "force_small_media": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaWebPage.force_small_media",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Passed through via fidelity.inline_input_media.",
        ),
        "manual": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaWebPage(url=..., optional=False)",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Preserves manual preview selection even without size flags.",
        ),
        "safe": _inferred(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "server-computed safe preview flag",
            "src/tgcli/clone/fidelity.py",
            "telethon.tl.types.MessageMediaWebPage.safe",
            "Set by Telegram link-preview servers.",
        ),
    },
    "MessageMediaVenue": {
        "geo": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaVenue.geo_point",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim with accuracy_radius.",
        ),
        "title": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaVenue.title",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "address": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaVenue.address",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "provider": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaVenue.provider",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "venue_id": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaVenue.venue_id",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "venue_type": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaVenue.venue_type",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
    },
    "MessageMediaGame": {
        "game": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
    },
    "MessageMediaInvoice": {
        "title": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "description": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "currency": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "total_amount": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "start_param": _proven(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "bot payment deep-link token",
            "src/tgcli/clone/fidelity.py",
            "core.telegram.org/constructor/inputMediaInvoice",
            "Bound to the originating payment bot.",
        ),
        "shipping_address_requested": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "test": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "photo": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "receipt_msg_id": _proven(
            Ceiling.VIEWER_STATE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "viewer payment receipt link",
            "src/tgcli/clone/fidelity.py",
            "core.telegram.org/constructor/messageMediaInvoice",
            "Per-viewer purchase receipt reference.",
        ),
        "extended_media": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaGeoLive": {
        "geo": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaGeoPoint.geo_point",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Last known coordinates preserved as static geo pin.",
        ),
        "period": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaGeoLive.period",
            "src/tgcli/clone/fidelity.py",
            "core.telegram.org/constructor/inputMediaGeoLive",
            ("Reported as dropped metadata on static location fallback."),
        ),
        "heading": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaGeoLive.heading",
            "src/tgcli/clone/fidelity.py",
            "core.telegram.org/constructor/inputMediaGeoLive",
            ("Reported as dropped metadata on static location fallback."),
        ),
        "proximity_notification_radius": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaGeoLive.proximity_notification_radius",
            "src/tgcli/clone/fidelity.py",
            "core.telegram.org/constructor/inputMediaGeoLive",
            ("Reported as dropped metadata on static location fallback."),
        ),
    },
    "MessageMediaPoll": {
        "poll": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            ("tests/test_clone_interactive_forward.py"),
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "results": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            ("tests/test_clone_interactive_forward.py"),
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "attached_media": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            ("tests/test_clone_interactive_forward.py"),
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaDice": {
        "value": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "server-rolled on InputMediaDice, preserved on ForwardMessagesRequest",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Reupload rolls a fresh server value. Original roll cannot be set.",
        ),
        "emoticon": _proven(
            Ceiling.NATIVE,
            CurrentStatus.PRESERVED,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "InputMediaDice.emoticon",
            "src/tgcli/clone/fidelity.py",
            "src/tgcli/clone/fidelity.py:inline_input_media",
            "Copied verbatim.",
        ),
        "game_outcome": _inferred(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "server-computed stake dice outcome",
            "src/tgcli/clone/fidelity.py",
            "telethon.tl.types.MessageMediaDice.game_outcome",
            "Cryptographic server outcome cannot be forged.",
        ),
    },
    "MessageMediaStory": {
        "peer": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "id": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "via_mention": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/journal.py, src/tgcli/clone/verify.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Delivery, recovery and verification compare the mention flag "
                "even when only the story reference is available. Server "
                "preservation remains unverified."
            ),
        ),
        "story": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaGiveaway": {
        "channels": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "quantity": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "until_date": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "only_new_subscribers": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "winners_are_visible": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "countries_iso2": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "prize_description": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "months": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "stars": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
    },
    "MessageMediaGiveawayResults": {
        "channel_id": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "launch_msg_id": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "winners_count": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "unclaimed_count": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "winners": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "until_date": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "only_new_subscribers": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "refunded": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "additional_peers_count": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "months": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "stars": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "prize_description": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaPaidMedia": {
        "stars_amount": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a textual "
                "representation only. See the constructor and CLI tests for losses."
            ),
        ),
        "extended_media": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.CODE_AND_TL,
            Priority.NONE,
            ("messages.ForwardMessagesRequest or labeled snapshot"),
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaToDo": {
        "todo": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "completions": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaVideoStream": {
        "call": _inferred(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
        "rtmp_stream": _inferred(
            Ceiling.CONDITIONAL,
            CurrentStatus.PARTIAL,
            EvidenceBasis.TL_SCHEMA_ONLY,
            Priority.NONE,
            "messages.ForwardMessagesRequest or labeled snapshot",
            "src/tgcli/clone/send.py, src/tgcli/clone/snapshot.py",
            "tests/test_clone_interactive_forward.py",
            (
                "Covered by the native forwarding attempt. The fallback is a "
                "textual representation only. See the constructor and CLI tests "
                "for losses."
            ),
        ),
    },
    "MessageMediaWidget": {
        "width": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.SNAPSHOT,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            (
                "messages.ForwardMessagesRequest (drop_author=False), "
                "InputMediaWidget (bot-only)"
            ),
            "src/tgcli/clone/snapshot.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Widget width in CSS pixels (0 means full bubble width). Included "
                "in snapshot text and preserved on unprotected "
                "ForwardMessagesRequest(drop_author=False). Tracked at constructor "
                "level on MessageMediaWidget."
            ),
        ),
        "height": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.SNAPSHOT,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            (
                "messages.ForwardMessagesRequest (drop_author=False), "
                "InputMediaWidget (bot-only)"
            ),
            "src/tgcli/clone/snapshot.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Widget height in CSS pixels (0 means auto height). Included in "
                "snapshot text and preserved on unprotected "
                "ForwardMessagesRequest(drop_author=False). Tracked at constructor "
                "level on MessageMediaWidget."
            ),
        ),
        "payload": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            (
                "messages.ForwardMessagesRequest (drop_author=False), "
                "InputMediaWidget.html (bot-only)"
            ),
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Zlib-compressed HTML widget code (up to 32768 bytes uncompressed, "
                "4096 bytes compressed). Preserved on unprotected "
                "ForwardMessagesRequest(drop_author=False). Tracked at constructor "
                "level on MessageMediaWidget."
            ),
        ),
        "is_copy": _proven(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "server-managed widget copy flag",
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            "Server-managed flag forced to True on every forwarded widget copy.",
        ),
        "can_query": _proven(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "InputMediaWidget.allow_queries (bot-only)",
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Bot-query capability forced to False on forwarded widget copies "
                "and settable only by bots on InputMediaWidget."
            ),
        ),
        "background_query": _proven(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "server-managed widget query flag",
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Server-managed background-query flag forced to False on forwarded "
                "widget copies."
            ),
        ),
        "public_data": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            (
                "messages.ForwardMessagesRequest (drop_author=False), "
                "InputMediaWidget.public_data (bot-only)"
            ),
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Shared widget data preserved in forwards of the message. Tracked "
                "at constructor level on MessageMediaWidget."
            ),
        ),
        "public_data_hash": _proven(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "server-computed widget state hash",
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/telegram/MessageContent.cpp, "
                "telegramdesktop/tdesktop:Telegram/SourceFiles/tgw/tgw_media.cpp"
            ),
            (
                "Server-computed hash of public_data carried alongside forwarded "
                "public_data."
            ),
        ),
        "chat_data": _proven(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            "messages.EditMessageWidgetDataRequest (bot-only)",
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Per-chat widget state explicitly cleared on forward and editable "
                "only by the originating bot."
            ),
        ),
        "widget_id": _proven(
            Ceiling.CONDITIONAL,
            CurrentStatus.DROPPED_REPORTED,
            EvidenceBasis.DOCS_AND_TL,
            Priority.NONE,
            (
                "messages.ForwardMessagesRequest (drop_author=False), "
                "InputMediaWidgetId (bot-only)"
            ),
            "src/tgcli/clone/fidelity.py",
            (
                "tdlib/td:td/generate/scheme/td_api.tl, "
                "tdlib/td:td/telegram/MessageContent.cpp"
            ),
            (
                "Shared widget identifier preserved on unprotected "
                "ForwardMessagesRequest(drop_author=False). InputMediaWidgetId is "
                "bot-only. Tracked at constructor level on MessageMediaWidget."
            ),
        ),
    },
}


DOCUMENT_ATTRIBUTE_CONSTRUCTORS: dict[str, FidelityEntry] = {
    "DocumentAttributeImageSize": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument.attributes",
        "src/tgcli/clone/reupload.py",
        "src/tgcli/clone/reupload.py:uploaded_media",
        (
            "Copied verbatim in document attributes on reupload and preserved on "
            "reference sends."
        ),
    ),
    "DocumentAttributeAnimated": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument.attributes",
        "src/tgcli/clone/reupload.py",
        "src/tgcli/clone/reupload.py:_plain_video",
        "Preserved verbatim and used to distinguish GIFs from plain videos.",
    ),
    "DocumentAttributeSticker": _inferred(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaDocument (by-reference), InputMediaUploadedDocument.attributes",
        "src/tgcli/clone/reupload.py",
        ("tests/test_clone_send_fidelity.py"),
        (
            "Native transfers retain the set. Fresh uploads detach the foreign "
            "set with a warning and retain alt, mask and coordinates."
        ),
    ),
    "DocumentAttributeVideo": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument.attributes",
        "src/tgcli/clone/reupload.py",
        "src/tgcli/clone/reupload.py:uploaded_media",
        (
            "Preserves duration, dimensions, round_message, supports_streaming, "
            "nosound, video_start_ts, and video_codec."
        ),
    ),
    "DocumentAttributeAudio": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument.attributes",
        "src/tgcli/clone/reupload.py",
        "src/tgcli/clone/reupload.py:uploaded_media",
        "Preserves duration, voice flag, title, performer, and waveform.",
    ),
    "DocumentAttributeFilename": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument.attributes",
        "src/tgcli/clone/reupload.py",
        "src/tgcli/clone/reupload.py:uploaded_media",
        "Preserved verbatim across reupload and reference sends.",
    ),
    "DocumentAttributeHasStickers": _inferred(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMediaUploadedDocument.stickers, InputMediaUploadedPhoto.stickers",
        "src/tgcli/clone/reupload.py",
        (
            "telethon.tl.types.InputMediaUploadedDocument.stickers, "
            "src/tgcli/clone/reupload.py:uploaded_media"
        ),
        (
            "Preserved on forwards and reference sends. Attached mask stickers are "
            "not fetched via messages.getAttachedStickers on protected reuploads."
        ),
    ),
    "DocumentAttributeCustomEmoji": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityCustomEmoji, InputMediaDocument",
        "src/tgcli/clone/send.py",
        (
            "core.telegram.org/api/custom-emoji, "
            "src/tgcli/clone/send.py:_unavailable_emoji"
        ),
        (
            "Inspected by send.py to verify stickerset availability on "
            "DOCUMENT_INVALID fallback. Non-Premium warning gap is tracked on "
            "MessageEntityCustomEmoji."
        ),
    ),
}


MESSAGE_ENTITY_CONSTRUCTORS: dict[str, FidelityEntry] = {
    "MessageEntityUnknown": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "stripped on send",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        (
            "src/tgcli/clone/fidelity.py:ENTITY_POLICY, "
            "src/tgcli/clone/send.py:_prepare_entities"
        ),
        "Classified SERVER_ONLY and stripped in _prepare_entities.",
    ),
    "MessageEntityMention": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively and re-parsed from verbatim @username text.",
    ),
    "MessageEntityHashtag": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively and re-parsed from verbatim #tag text.",
    ),
    "MessageEntityBotCommand": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively and re-parsed from verbatim /command text.",
    ),
    "MessageEntityUrl": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        (
            "src/tgcli/clone/fidelity.py, src/tgcli/clone/links.py, "
            "src/tgcli/clone/sync.py"
        ),
        "src/tgcli/clone/links.py:rewrite, src/tgcli/clone/sync.py:_sync_presentation",
        (
            "Passed natively and re-parsed from text. Internal link rewriting in "
            "links.py currently runs only on --posts-first broadcast syncs and skips "
            "default syncs, forums, and discussions."
        ),
    ),
    "MessageEntityEmail": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively and re-parsed from verbatim email text.",
    ),
    "MessageEntityBold": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityBold",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively with UTF-16 offset shifting.",
    ),
    "MessageEntityItalic": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityItalic",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively with UTF-16 offset shifting.",
    ),
    "MessageEntityCode": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityCode",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively with UTF-16 offset shifting.",
    ),
    "MessageEntityPre": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityPre(language=...)",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "core.telegram.org/api/entities, src/tgcli/clone/fidelity.py:ENTITY_POLICY",
        "Passed natively, preserving language attribute across offset shifts.",
    ),
    "MessageEntityTextUrl": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityTextUrl(url=...)",
        (
            "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py, "
            "src/tgcli/clone/links.py"
        ),
        "src/tgcli/clone/links.py:rewrite, src/tgcli/clone/sync.py:_sync_presentation",
        (
            "Passed natively across offset shifts. Internal URL rewriting in links.py "
            "currently runs only on --posts-first broadcast syncs and skips default "
            "syncs, forums, and discussions."
        ),
    ),
    "MessageEntityMentionName": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMessageEntityMentionName(user_id=InputUser)",
        "src/tgcli/clone/send.py",
        "tests/test_clone_send_fidelity.py",
        (
            "Convert resolvable mentions, warn about missing peers and "
            "non-Premium emoji, and report missing formatting during "
            "verification."
        ),
    ),
    "InputMessageEntityMentionName": _proven(
        Ceiling.NATIVE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "InputMessageEntityMentionName (input-only counterpart)",
        "src/tgcli/clone/send.py",
        "src/tgcli/clone/send.py:_prepare_entities",
        (
            "Input-side TL constructor produced by _prepare_entities from "
            "MessageEntityMentionName. Never received in message history."
        ),
    ),
    "MessageEntityPhone": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively and re-parsed from verbatim phone number text.",
    ),
    "MessageEntityCashtag": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively and re-parsed from verbatim $TAG text.",
    ),
    "MessageEntityUnderline": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityUnderline",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively with UTF-16 offset shifting.",
    ),
    "MessageEntityStrike": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityStrike",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively with UTF-16 offset shifting.",
    ),
    "MessageEntityBankCard": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "server auto-parsed from text",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively and re-parsed from verbatim card text.",
    ),
    "MessageEntitySpoiler": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntitySpoiler",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/api/entities",
        "Passed natively with UTF-16 offset shifting.",
    ),
    "MessageEntityCustomEmoji": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "MessageEntityCustomEmoji(document_id=...) (Premium or free attribute)",
        ("src/tgcli/clone/send.py"),
        ("tests/test_clone_send_fidelity.py"),
        (
            "Convert resolvable mentions, warn about missing peers and "
            "non-Premium emoji, and report missing formatting during "
            "verification."
        ),
    ),
    "MessageEntityBlockquote": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "MessageEntityBlockquote(collapsed=...)",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "core.telegram.org/api/entities",
        (
            "Passed natively, preserving collapsed (expandable quote) across copy and "
            "offset shifts."
        ),
    ),
    "MessageEntityFormattedDate": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "MessageEntityFormattedDate(date=..., relative=..., ...)",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "core.telegram.org/api/entities, core.telegram.org/method/messages.sendMessage",
        (
            "Passed natively with all date formatting flags intact within Telegram "
            "date range and UTF-16 length limits."
        ),
    ),
    "MessageEntityDiffInsert": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "AI composer diff entity",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "core.telegram.org/api/entities",
        (
            "Documented as AI-composer only and unusable in normal messages. "
            "Classified SERVER_ONLY and stripped in _prepare_entities."
        ),
    ),
    "MessageEntityDiffReplace": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "AI composer diff entity",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "core.telegram.org/api/entities",
        (
            "Documented as AI-composer only and unusable in normal messages. "
            "Classified SERVER_ONLY and stripped in _prepare_entities."
        ),
    ),
    "MessageEntityDiffDelete": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "AI composer diff entity",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py",
        "core.telegram.org/api/entities",
        (
            "Documented as AI-composer only and unusable in normal messages. "
            "Classified SERVER_ONLY and stripped in _prepare_entities."
        ),
    ),
    "MessageEntityTonAddress": _entry(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        Certainty.UNKNOWN,
        EvidenceBasis.UNVERIFIED_LIVE,
        Priority.NONE,
        "server auto-parsed from text (TDLib and TDesktop strip outgoing entity)",
        (
            "src/tgcli/clone/fidelity.py, src/tgcli/clone/send.py, "
            "src/tgcli/clone/verify.py"
        ),
        (
            "tdlib/td:td/telegram/MessageEntity.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_text_entities.cpp, "
            "telethon.tl.types.MessageEntityTonAddress, "
            "src/tgcli/clone/fidelity.py:ENTITY_POLICY"
        ),
        (
            "TDLib (get_user_entities_mask, match_ton_addresses) and TDesktop "
            "(ConvertOption::SkipLocal) prove MessageEntityTonAddress is an "
            "auto-parsed non-user entity stripped before outgoing sends and "
            "re-parsed from verbatim TON address text, giving Ceiling.NATIVE. "
            "Verification requires exact UTF-16 spans on both sides. "
            "Because send._prepare_entities currently passes explicit "
            "MessageEntityTonAddress on SendMessageRequest.entities, live server "
            "acceptance versus rejection of the explicit outgoing entity remains "
            "unverified."
        ),
        unknown_question=(
            "Verify live whether Telegram servers silently ignore or reject an "
            "explicit outgoing MessageEntityTonAddress in "
            "SendMessageRequest.entities (TDLib and TDesktop both strip it before "
            "send and rely on text auto-parsing)."
        ),
    ),
}


REPLY_MARKUP_CONSTRUCTORS: dict[str, FidelityEntry] = {
    "ReplyInlineMarkup": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.PARTIAL,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        (
            "messages.ForwardMessagesRequest (unprotected only), Send* reply_markup "
            "is bot-only"
        ),
        ("src/tgcli/clone/fidelity.py"),
        ("tests/test_cli_clone_sync_media.py"),
        (
            "Report dropped URLs and copy text, without printing private "
            "callback payloads. Compare markup and button payloads in verify."
        ),
    ),
    "ReplyKeyboardMarkup": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "Send* reply_markup is bot-only",
        "src/tgcli/clone/fidelity.py, src/tgcli/clone/sync.py",
        (
            "core.telegram.org/method/messages.sendMessage, "
            "src/tgcli/clone/fidelity.py:dropped_buttons"
        ),
        (
            "Bot-only custom reply keyboard. Dropped buttons are reported in "
            "markup_dropped."
        ),
    ),
    "ReplyKeyboardHide": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "bot-only UI directive",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/method/messages.sendMessage",
        (
            "Transient bot directive to hide a custom keyboard. Carries no rows or "
            "archive content."
        ),
    ),
    "ReplyKeyboardForceReply": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "bot-only UI directive",
        "src/tgcli/clone/fidelity.py",
        "core.telegram.org/method/messages.sendMessage",
        "Transient bot prompt directive. Carries no rows or archive content.",
    ),
}


def _action_system(
    names: tuple[str, ...],
    *,
    notes: str,
    certainty: Certainty = Certainty.PROVEN,
    evidence: EvidenceBasis = EvidenceBasis.CODE_AND_TL,
    evidence_ref: str = "src/tgcli/clone/sync.py:_skip_service",
) -> dict[str, FidelityEntry]:
    return {
        name: _entry(
            Ceiling.PROTOCOL_IMPOSSIBLE,
            CurrentStatus.NOT_APPLICABLE,
            certainty,
            evidence,
            Priority.NONE,
            "server-generated MessageService action",
            "src/tgcli/clone/sync.py, src/tgcli/clone/comments.py",
            evidence_ref,
            notes,
        )
        for name in names
    }


MESSAGE_ACTION_CONSTRUCTORS: dict[str, FidelityEntry] = {
    "MessageActionTopicCreate": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.CreateForumTopicRequest",
        "src/tgcli/clone/sync.py, src/tgcli/clone/topics.py",
        "src/tgcli/clone/sync.py:_skip_service, src/tgcli/clone/topics.py:create_topic",
        (
            "Handled in sync._skip_service to create destination forum topics with "
            "title, icon_color, and icon_emoji_id."
        ),
    ),
    "MessageActionTopicEdit": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PRESERVED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.EditForumTopicRequest",
        "src/tgcli/clone/sync.py, src/tgcli/clone/topics.py",
        "src/tgcli/clone/sync.py:_skip_service, src/tgcli/clone/topics.py:edit_topic",
        (
            "Handled in sync._skip_service to mirror topic rename, icon change, "
            "close, and hide."
        ),
    ),
    "MessageActionPinMessage": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.UpdatePinnedMessageRequest",
        "src/tgcli/clone/sync.py, src/tgcli/clone/comments.py",
        (
            "src/tgcli/clone/sync.py:_skip_service, "
            "src/tgcli/clone/comments.py:_Phase.copy"
        ),
        (
            "Sets pin_changed=True on the posts leg only, ignored on the discussion "
            "leg. Canonical pinning gap is tracked on Message.pinned."
        ),
    ),
    "MessageActionChatEditPhoto": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditPhotoRequest",
        "src/tgcli/clone/sync.py, src/tgcli/clone/comments.py",
        "src/tgcli/clone/sync.py:_skip_service",
        (
            "Sets profile_changed=True on the posts leg, ignored on the discussion "
            "leg. Avatar gaps are tracked on ChannelFull.chat_photo."
        ),
    ),
    "MessageActionChatDeletePhoto": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditPhotoRequest, InputChatPhotoEmpty",
        ("src/tgcli/clone/verify.py"),
        ("tests/test_clone_appearance.py"),
        (
            "Verification reports drift and service events. No additional "
            "changes to existing clone appearance. No avatar deletion or "
            "discussion group renaming."
        ),
    ),
    "MessageActionChatEditTitle": _proven(
        Ceiling.NATIVE,
        CurrentStatus.PARTIAL,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "channels.EditTitleRequest",
        "src/tgcli/clone/verify.py",
        ("tests/test_clone_appearance.py"),
        (
            "Verification reports drift and service events. No additional "
            "changes to existing clone appearance. No avatar deletion or "
            "discussion group renaming."
        ),
    ),
    "MessageActionTodoCompletions": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.ToggleTodoCompletedRequest, messages.EditMessageRequest",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionTodoAppendTasks": _proven(
        Ceiling.CONDITIONAL,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "messages.AppendTodoListRequest, messages.EditMessageRequest",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionPollAppendAnswer": _inferred(
        Ceiling.SNAPSHOT_ONLY,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.AddPollAnswerRequest, messages.EditMessageRequest",
        "src/tgcli/clone/verify.py",
        ("tests/test_clone_appearance.py"),
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionPollDeleteAnswer": _inferred(
        Ceiling.SNAPSHOT_ONLY,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "messages.DeletePollAnswerRequest, messages.EditMessageRequest",
        "src/tgcli/clone/verify.py",
        ("tests/test_clone_appearance.py"),
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionPhoneCall": _proven(
        Ceiling.SNAPSHOT_ONLY,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "snapshot text",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionGroupCall": _proven(
        Ceiling.SNAPSHOT_ONLY,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "snapshot text",
        "src/tgcli/clone/verify.py",
        "tests/test_clone_appearance.py",
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionConferenceCall": _inferred(
        Ceiling.SNAPSHOT_ONLY,
        CurrentStatus.DROPPED_REPORTED,
        EvidenceBasis.CODE_AND_TL,
        Priority.NONE,
        "snapshot text",
        "src/tgcli/clone/verify.py",
        ("tests/test_clone_appearance.py"),
        (
            "Report the source action with leg and message ID in "
            "metadata.source_events. No extra message or replay of user "
            "activity."
        ),
    ),
    "MessageActionChangeCommunity": _proven(
        Ceiling.PROTOCOL_IMPOSSIBLE,
        CurrentStatus.NOT_APPLICABLE,
        EvidenceBasis.DOCS_AND_TL,
        Priority.NONE,
        "server-generated service message (communities.TogglePeerLinkRequest)",
        "src/tgcli/clone/sync.py",
        (
            "tdlib/td:td/generate/scheme/td_api.tl, "
            "tdlib/td:td/telegram/MessageContent.cpp, "
            "telegramdesktop/tdesktop:Telegram/SourceFiles/history/history_item.cpp, "
            "telethon.tl.types.MessageActionChangeCommunity"
        ),
        (
            "TDLib and TDesktop prove MessageActionChangeCommunity is a "
            "server-generated lifecycle service message (messageChatAddedToCommunity "
            "when community_id is present, messageChatRemovedFromCommunity when "
            "absent) that cannot be forwarded or forged natively. Steady-state "
            "community membership is tracked canonically on "
            "Channel.linked_community_id."
        ),
    ),
    **_action_system(
        (
            "MessageActionEmpty",
            "MessageActionChatCreate",
            "MessageActionChannelCreate",
            "MessageActionChatMigrateTo",
            "MessageActionChannelMigrateFrom",
            "MessageActionHistoryClear",
            "MessageActionSetMessagesTTL",
            "MessageActionSetChatTheme",
            "MessageActionSetChatWallPaper",
            "MessageActionNewCreatorPending",
            "MessageActionChangeCreator",
            "MessageActionNoForwardsToggle",
            "MessageActionNoForwardsRequest",
            "MessageActionPaidMessagesPrice",
        ),
        notes=(
            "Chat lifecycle or setting change service message. Relevant steady-state "
            "channel settings are classified in Channel and ChannelFull."
        ),
    ),
    **_action_system(
        (
            "MessageActionChatAddUser",
            "MessageActionChatDeleteUser",
            "MessageActionChatJoinedByLink",
            "MessageActionChatJoinedByRequest",
            "MessageActionChatJoinedViaCommunity",
            "MessageActionContactSignUp",
            "MessageActionInviteToGroupCall",
            "MessageActionGroupCallScheduled",
            "MessageActionGeoProximityReached",
            "MessageActionScreenshotTaken",
            "MessageActionSuggestProfilePhoto",
            "MessageActionSuggestBirthday",
            "MessageActionBoostApply",
            "MessageActionCustomAction",
            "MessageActionGameScore",
        ),
        notes=(
            "Membership, presence, or ephemeral social event that cannot be forged "
            "natively on a private single-owner clone."
        ),
    ),
    **_action_system(
        (
            "MessageActionBotAllowed",
            "MessageActionSecureValuesSentMe",
            "MessageActionSecureValuesSent",
            "MessageActionWebViewDataSentMe",
            "MessageActionWebViewDataSent",
            "MessageActionRequestedPeer",
            "MessageActionRequestedPeerSentMe",
            "MessageActionManagedBotCreated",
            "MessageActionWalletTonConnectRequest",
        ),
        notes=(
            "Bot, Passport, Mini App, or TON Connect interaction service message "
            "bound to an external bot or session."
        ),
    ),
    **_action_system(
        (
            "MessageActionPaymentSentMe",
            "MessageActionPaymentSent",
            "MessageActionPaymentRefunded",
            "MessageActionGiftPremium",
            "MessageActionGiftCode",
            "MessageActionGiveawayLaunch",
            "MessageActionGiveawayResults",
            "MessageActionGiftStars",
            "MessageActionPrizeStars",
            "MessageActionStarGift",
            "MessageActionStarGiftUnique",
            "MessageActionPaidMessagesRefunded",
            "MessageActionSuggestedPostApproval",
            "MessageActionSuggestedPostSuccess",
            "MessageActionSuggestedPostRefund",
            "MessageActionGiftTon",
            "MessageActionStarGiftPurchaseOffer",
            "MessageActionStarGiftPurchaseOfferDeclined",
            "MessageActionGramTransfer",
            "MessageActionNoPaidMessagesTokenUsed",
        ),
        notes=(
            "Server-issued payment, gift, giveaway-notice, or escrow transaction "
            "receipt that cannot be forged natively."
        ),
    ),
}


_ALL_NAMED_SECTIONS: tuple[tuple[str, dict[str, FidelityEntry]], ...] = (
    ("Channel", CHANNEL_FIELDS),
    ("ChannelFull", CHANNEL_FULL_FIELDS),
    ("Chat", CHAT_FIELDS),
    ("ChatFull", CHAT_FULL_FIELDS),
    ("ForumTopic", FORUM_TOPIC_FIELDS),
    ("Message", MESSAGE_FIELDS),
    ("MessageReplyHeader", MESSAGE_REPLY_HEADER_FIELDS),
    ("MessageReplyStoryHeader", MESSAGE_REPLY_STORY_HEADER_FIELDS),
    ("MessageMedia", MESSAGE_MEDIA_CONSTRUCTORS),
    ("DocumentAttribute", DOCUMENT_ATTRIBUTE_CONSTRUCTORS),
    ("MessageEntity", MESSAGE_ENTITY_CONSTRUCTORS),
    ("ReplyMarkup", REPLY_MARKUP_CONSTRUCTORS),
    ("MessageAction", MESSAGE_ACTION_CONSTRUCTORS),
)


def _check_exact_keys(
    section: str, actual: set[str], classified: set[str], errors: list[str]
) -> None:
    missing = sorted(actual - classified)
    stale = sorted(classified - actual)
    if missing:
        errors.append(f"{section}: missing classifications for {missing}")
    if stale:
        errors.append(f"{section}: stale classifications for {stale}")


def _check_certainty_invariants(
    label: str, entry: FidelityEntry, errors: list[str]
) -> None:
    is_unknown = (
        entry.ceiling == Ceiling.UNKNOWN
        or entry.evidence == EvidenceBasis.UNVERIFIED_LIVE
    )
    if is_unknown and entry.certainty != Certainty.UNKNOWN:
        errors.append(
            f"{label}: unknown ceiling/unverified evidence needs UNKNOWN certainty"
        )
    if entry.certainty == Certainty.UNKNOWN and not is_unknown:
        errors.append(
            f"{label}: UNKNOWN certainty requires UNKNOWN ceiling or "
            "UNVERIFIED_LIVE evidence"
        )
    if entry.certainty == Certainty.PROVEN:
        if entry.evidence not in (EvidenceBasis.CODE_AND_TL, EvidenceBasis.DOCS_AND_TL):
            errors.append(
                f"{label}: PROVEN certainty requires code+tl or docs+tl evidence"
            )
        if not entry.evidence_ref.strip():
            errors.append(f"{label}: PROVEN certainty must cite evidence_ref")
    if entry.certainty == Certainty.INFERRED:
        if entry.evidence == EvidenceBasis.UNVERIFIED_LIVE:
            errors.append(
                f"{label}: INFERRED certainty cannot use unverified_live evidence"
            )
        if not entry.evidence_ref.strip():
            errors.append(f"{label}: INFERRED certainty must cite evidence_ref")
    if entry.certainty == Certainty.UNKNOWN and not entry.unknown_question.strip():
        errors.append(f"{label}: UNKNOWN certainty must state unknown_question")


def _check_entry_invariants(
    section: str, key: str, entry: FidelityEntry, errors: list[str]
) -> None:
    label = f"{section}.{key}"
    _check_certainty_invariants(label, entry, errors)
    if entry.ceiling == Ceiling.UNKNOWN:
        if entry.evidence not in (
            EvidenceBasis.UNVERIFIED_LIVE,
            EvidenceBasis.TL_SCHEMA_ONLY,
        ):
            errors.append(f"{label}: UNKNOWN ceiling must use unverified/tl evidence")
        if entry.priority != Priority.NONE:
            errors.append(f"{label}: UNKNOWN ceiling must have priority '-'")
        if not entry.unknown_question.strip():
            errors.append(f"{label}: UNKNOWN ceiling must state unknown_question")
    if entry.priority != Priority.NONE:
        if entry.ceiling in (
            Ceiling.PROTOCOL_IMPOSSIBLE,
            Ceiling.VIEWER_STATE,
            Ceiling.UNKNOWN,
        ):
            errors.append(
                f"{label}: cannot assign priority {entry.priority} "
                f"to ceiling {entry.ceiling}"
            )
        if entry.certainty == Certainty.UNKNOWN:
            errors.append(f"{label}: cannot assign priority to UNKNOWN certainty")
        if entry.current in (CurrentStatus.PRESERVED, CurrentStatus.NOT_APPLICABLE):
            errors.append(
                f"{label}: cannot assign priority {entry.priority} "
                f"to status {entry.current}"
            )
    if entry.current == CurrentStatus.NOT_IMPLEMENTED and entry.ceiling not in (
        Ceiling.NATIVE,
        Ceiling.CONDITIONAL,
        Ceiling.SNAPSHOT_ONLY,
    ):
        errors.append(
            f"{label}: NOT_IMPLEMENTED requires native, conditional, "
            "or snapshot_only ceiling"
        )
    for part in entry.tgcli_ref.split(","):
        rel = part.strip()
        if rel.startswith("src/") and not (ROOT / rel).is_file():
            errors.append(f"{label}: cited file does not exist: {rel}")


def _check_media_priority_exclusivity(errors: list[str]) -> None:
    for media_name, constructor_entry in MESSAGE_MEDIA_CONSTRUCTORS.items():
        field_priorities = [
            f"{media_name}.{field}"
            for field, entry in MESSAGE_MEDIA_FIELDS.get(media_name, {}).items()
            if entry.priority != Priority.NONE
        ]
        if constructor_entry.priority != Priority.NONE and field_priorities:
            errors.append(
                f"MessageMedia.{media_name}: constructor priority overlaps "
                f"field priorities {field_priorities}"
            )


def _check_parent_child_exclusivity(errors: list[str]) -> None:
    for field_name in ("reply_to", "media", "entities", "reply_markup"):
        if MESSAGE_FIELDS[field_name].priority != Priority.NONE:
            errors.append(
                f"Message.{field_name}: container field must keep priority '-' "
                "because deficits live in child tables"
            )
    for scope, entry in (
        ("Channel.pinned_msg_id", CHANNEL_FIELDS["pinned_msg_id"]),
        ("ChannelFull.pinned_msg_id", CHANNEL_FULL_FIELDS["pinned_msg_id"]),
        ("ChatFull.pinned_msg_id", CHAT_FULL_FIELDS["pinned_msg_id"]),
        ("Channel.slowmode_enabled", CHANNEL_FIELDS["slowmode_enabled"]),
        (
            "MessageMediaPhoto.live_photo",
            MESSAGE_MEDIA_FIELDS["MessageMediaPhoto"]["live_photo"],
        ),
    ):
        if entry.priority != Priority.NONE:
            errors.append(
                f"{scope}: mirror field must keep priority '-' "
                "to avoid duplicate deficits"
            )


def _check_tgcli_policy_alignment(errors: list[str]) -> None:
    media_policy_map = {
        cls.__name__: policy for cls, policy in clone_fidelity.MEDIA_POLICY.items()
    }
    _check_exact_keys(
        "tgcli.clone.fidelity.MEDIA_POLICY",
        set(media_policy_map),
        set(MESSAGE_MEDIA_CONSTRUCTORS),
        errors,
    )
    for name, policy in media_policy_map.items():
        entry = MESSAGE_MEDIA_CONSTRUCTORS.get(name)
        if entry is None:
            continue
        if (
            policy == clone_fidelity.MediaPolicy.SNAPSHOT
            and entry.current != CurrentStatus.PARTIAL
        ):
            errors.append(f"MessageMedia.{name}: expected PARTIAL for {policy}")
        if (
            policy == clone_fidelity.MediaPolicy.UNSUPPORTED
            and entry.current != CurrentStatus.DROPPED_REPORTED
        ):
            errors.append(
                f"MessageMedia.{name}: expected DROPPED_REPORTED for {policy}"
            )
        if (
            policy == clone_fidelity.MediaPolicy.EMPTY
            and entry.current != CurrentStatus.PRESERVED
        ):
            errors.append(f"MessageMedia.{name}: expected PRESERVED for {policy}")
        if policy in (
            clone_fidelity.MediaPolicy.NATIVE_UPLOAD,
            clone_fidelity.MediaPolicy.NATIVE_WEBPAGE,
            clone_fidelity.MediaPolicy.NATIVE_INLINE,
        ) and entry.current not in (CurrentStatus.PRESERVED, CurrentStatus.PARTIAL):
            errors.append(
                f"MessageMedia.{name}: expected PRESERVED/PARTIAL for {policy}"
            )

    entity_policy_map = {
        cls.__name__: policy for cls, policy in clone_fidelity.ENTITY_POLICY.items()
    }
    expected_entity_keys = set(MESSAGE_ENTITY_CONSTRUCTORS) - {
        "InputMessageEntityMentionName"
    }
    _check_exact_keys(
        "tgcli.clone.fidelity.ENTITY_POLICY",
        set(entity_policy_map),
        expected_entity_keys,
        errors,
    )
    for name, policy in entity_policy_map.items():
        entry = MESSAGE_ENTITY_CONSTRUCTORS.get(name)
        if entry is None:
            continue
        if (
            policy == clone_fidelity.EntityPolicy.SERVER_ONLY
            and entry.current != CurrentStatus.DROPPED_REPORTED
        ):
            errors.append(
                f"MessageEntity.{name}: expected DROPPED_REPORTED for {policy}"
            )
        if (
            policy == clone_fidelity.EntityPolicy.NATIVE
            and entry.current != CurrentStatus.PRESERVED
        ):
            errors.append(f"MessageEntity.{name}: expected PRESERVED for {policy}")
        if (
            policy
            in (
                clone_fidelity.EntityPolicy.CONVERT_MENTION,
                clone_fidelity.EntityPolicy.CUSTOM_EMOJI,
            )
            and entry.current != CurrentStatus.PARTIAL
        ):
            errors.append(f"MessageEntity.{name}: expected PARTIAL for {policy}")


def _check_cited_telethon_symbols(errors: list[str]) -> None:
    namespaces = {
        "channels": functions.channels,
        "messages": functions.messages,
        "account": functions.account,
        "updates": functions.updates,
        "communities": functions.communities,
        "ephemeral": functions.ephemeral,
        "stories": functions.stories,
    }
    all_entries: list[tuple[str, FidelityEntry]] = []
    for section_name, mapping in _ALL_NAMED_SECTIONS:
        for key, entry in mapping.items():
            all_entries.append((f"{section_name}.{key}", entry))
    for media_name, fields in MESSAGE_MEDIA_FIELDS.items():
        for field_name, entry in fields.items():
            all_entries.append((f"{media_name}.{field_name}", entry))

    for label, entry in all_entries:
        for raw_token in entry.mtproto.replace(",", " ").replace(";", " ").split():
            token = raw_token.split("(", 1)[0].strip(".)")
            if "." not in token:
                continue
            prefix, attr = token.split(".", 1)
            if prefix in namespaces and attr.endswith("Request"):
                if not hasattr(namespaces[prefix], attr):
                    errors.append(
                        f"{label}: cited Telethon RPC does not exist: {prefix}.{attr}"
                    )


def validate_matrix() -> list[str]:
    """Validate 100% TL coverage, policy alignment, and domain invariants."""
    errors: list[str] = []

    _check_exact_keys(
        "Channel", set(tl_to_dict_fields(types.Channel)), set(CHANNEL_FIELDS), errors
    )
    _check_exact_keys(
        "ChannelFull",
        set(tl_to_dict_fields(types.ChannelFull)),
        set(CHANNEL_FULL_FIELDS),
        errors,
    )
    _check_exact_keys(
        "Chat", set(tl_to_dict_fields(types.Chat)), set(CHAT_FIELDS), errors
    )
    _check_exact_keys(
        "ChatFull",
        set(tl_to_dict_fields(types.ChatFull)),
        set(CHAT_FULL_FIELDS),
        errors,
    )
    _check_exact_keys(
        "ForumTopic",
        set(tl_to_dict_fields(types.ForumTopic)),
        set(FORUM_TOPIC_FIELDS),
        errors,
    )
    _check_exact_keys(
        "Message", set(tl_to_dict_fields(types.Message)), set(MESSAGE_FIELDS), errors
    )
    _check_exact_keys(
        "MessageReplyHeader",
        set(tl_to_dict_fields(types.MessageReplyHeader)),
        set(MESSAGE_REPLY_HEADER_FIELDS),
        errors,
    )
    _check_exact_keys(
        "MessageReplyStoryHeader",
        set(tl_to_dict_fields(types.MessageReplyStoryHeader)),
        set(MESSAGE_REPLY_STORY_HEADER_FIELDS),
        errors,
    )

    media_classes = union_constructors(types.TypeMessageMedia)
    _check_exact_keys(
        "MessageMedia",
        {cls.__name__ for cls in media_classes},
        set(MESSAGE_MEDIA_CONSTRUCTORS),
        errors,
    )
    _check_exact_keys(
        "MessageMediaFields",
        {cls.__name__ for cls in media_classes},
        set(MESSAGE_MEDIA_FIELDS),
        errors,
    )
    for cls in media_classes:
        _check_exact_keys(
            cls.__name__,
            set(tl_to_dict_fields(cls)),
            set(MESSAGE_MEDIA_FIELDS.get(cls.__name__, {})),
            errors,
        )

    doc_attr_classes = union_constructors(types.TypeDocumentAttribute)
    _check_exact_keys(
        "DocumentAttribute",
        {cls.__name__ for cls in doc_attr_classes},
        set(DOCUMENT_ATTRIBUTE_CONSTRUCTORS),
        errors,
    )

    entity_classes = union_constructors(types.TypeMessageEntity)
    _check_exact_keys(
        "MessageEntity",
        {cls.__name__ for cls in entity_classes},
        set(MESSAGE_ENTITY_CONSTRUCTORS),
        errors,
    )

    markup_classes = union_constructors(types.TypeReplyMarkup)
    _check_exact_keys(
        "ReplyMarkup",
        {cls.__name__ for cls in markup_classes},
        set(REPLY_MARKUP_CONSTRUCTORS),
        errors,
    )

    action_classes = union_constructors(types.TypeMessageAction)
    _check_exact_keys(
        "MessageAction",
        {cls.__name__ for cls in action_classes},
        set(MESSAGE_ACTION_CONSTRUCTORS),
        errors,
    )

    for section_name, mapping in _ALL_NAMED_SECTIONS:
        for key, entry in mapping.items():
            _check_entry_invariants(section_name, key, entry, errors)
    for media_name, fields in MESSAGE_MEDIA_FIELDS.items():
        for field_name, entry in fields.items():
            _check_entry_invariants(media_name, field_name, entry, errors)

    _check_media_priority_exclusivity(errors)
    _check_parent_child_exclusivity(errors)
    _check_tgcli_policy_alignment(errors)
    _check_cited_telethon_symbols(errors)
    return errors


def _effective_media_priority(media_name: str) -> Priority:
    base = MESSAGE_MEDIA_CONSTRUCTORS[media_name].priority
    child_priorities = [
        entry.priority for entry in MESSAGE_MEDIA_FIELDS.get(media_name, {}).values()
    ]
    return min([base, *child_priorities], key=lambda item: _PRIORITY_RANK[item])


def _serialize_entry(
    name: str,
    entry: FidelityEntry,
    *,
    priority_override: Priority | None = None,
    **extra: Any,
) -> dict[str, Any]:
    effective = entry.priority if priority_override is None else priority_override
    return {
        "name": name,
        **extra,
        "ceiling": entry.ceiling.value,
        "current": entry.current.value,
        "certainty": entry.certainty.value,
        "evidence": entry.evidence.value,
        "priority": effective.value,
        "mtproto": entry.mtproto,
        "tgcli_ref": entry.tgcli_ref,
        "evidence_ref": entry.evidence_ref,
        "notes": entry.notes,
        **(
            {"unknown_question": entry.unknown_question}
            if entry.unknown_question
            else {}
        ),
    }


def _collect_deficits() -> list[dict[str, Any]]:
    items: list[tuple[int, str, str, FidelityEntry]] = []
    for section, mapping in _ALL_NAMED_SECTIONS:
        for key, entry in mapping.items():
            if entry.priority != Priority.NONE:
                items.append((_PRIORITY_RANK[entry.priority], section, key, entry))
    for media_name, fields in MESSAGE_MEDIA_FIELDS.items():
        for field_name, entry in fields.items():
            if entry.priority != Priority.NONE:
                items.append(
                    (_PRIORITY_RANK[entry.priority], media_name, field_name, entry)
                )
    items.sort(key=lambda row: (row[0], row[1], row[2]))
    return [
        {
            "priority": entry.priority.value,
            "scope": f"{section}.{key}",
            "ceiling": entry.ceiling.value,
            "current": entry.current.value,
            "certainty": entry.certainty.value,
            "evidence": entry.evidence.value,
            "mtproto": entry.mtproto,
            "tgcli_ref": entry.tgcli_ref,
            "evidence_ref": entry.evidence_ref,
            "notes": entry.notes,
        }
        for _, section, key, entry in items
    ]


def _collect_unknowns() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    unknown_media_constructors: set[str] = set()
    for section, mapping in _ALL_NAMED_SECTIONS:
        for key, entry in mapping.items():
            if entry.certainty == Certainty.UNKNOWN:
                if section == "MessageMedia":
                    unknown_media_constructors.add(key)
                items.append(
                    {
                        "scope": f"{section}.{key}",
                        "ceiling": entry.ceiling.value,
                        "current": entry.current.value,
                        "certainty": entry.certainty.value,
                        "evidence": entry.evidence.value,
                        "mtproto": entry.mtproto,
                        "evidence_ref": entry.evidence_ref,
                        "question": entry.unknown_question or entry.notes,
                    }
                )
    for media_name, fields in MESSAGE_MEDIA_FIELDS.items():
        if media_name in unknown_media_constructors:
            continue
        for field_name, entry in fields.items():
            if entry.certainty == Certainty.UNKNOWN:
                items.append(
                    {
                        "scope": f"{media_name}.{field_name}",
                        "ceiling": entry.ceiling.value,
                        "current": entry.current.value,
                        "certainty": entry.certainty.value,
                        "evidence": entry.evidence.value,
                        "mtproto": entry.mtproto,
                        "evidence_ref": entry.evidence_ref,
                        "question": entry.unknown_question or entry.notes,
                    }
                )
    return items


def _all_entries_flat() -> list[FidelityEntry]:
    entries: list[FidelityEntry] = []
    for _, mapping in _ALL_NAMED_SECTIONS:
        entries.extend(mapping.values())
    for fields in MESSAGE_MEDIA_FIELDS.values():
        entries.extend(fields.values())
    return entries


def _reachable_schema():
    pending = ["TypeMessage", "TypeChat", "TypeChatFull", "TypeForumTopic"]
    visited: set[str] = set()
    unresolved: list[str] = []
    rows = []
    while pending:
        family = pending.pop()
        if family in visited:
            continue
        visited.add(family)
        union = getattr(types, family, None)
        if family == "TypeEmojiGameOutcome" and union is None:
            union = types.messages.EmojiGameOutcome
        constructors = union_constructors(union)
        if not constructors and hasattr(union, "CONSTRUCTOR_ID"):
            constructors = (union,)
        if not constructors:
            unresolved.append(family)
        for cls in constructors:
            rows.append(
                {
                    "family": family,
                    "name": cls.__name__,
                    "constructor_id": constructor_id_hex(cls),
                    "fields": list(tl_to_dict_fields(cls)),
                }
            )
            for param in inspect.signature(cls.__init__).parameters.values():
                pending.extend(re.findall(r"\bType[A-Z]\w+", str(param.annotation)))
    return sorted(rows, key=lambda row: (row["family"], row["name"])), sorted(
        unresolved
    )


def build_inventory() -> dict[str, Any]:
    """Build the complete deterministic fidelity inventory dictionary."""
    errors = validate_matrix()
    if errors:
        raise ValueError("fidelity matrix validation failed:\n" + "\n".join(errors))

    channel_rows = [
        _serialize_entry(field, CHANNEL_FIELDS[field])
        for field in tl_to_dict_fields(types.Channel)
    ]
    channel_full_rows = [
        _serialize_entry(field, CHANNEL_FULL_FIELDS[field])
        for field in tl_to_dict_fields(types.ChannelFull)
    ]
    chat_rows = [
        _serialize_entry(field, CHAT_FIELDS[field])
        for field in tl_to_dict_fields(types.Chat)
    ]
    chat_full_rows = [
        _serialize_entry(field, CHAT_FULL_FIELDS[field])
        for field in tl_to_dict_fields(types.ChatFull)
    ]
    forum_topic_rows = [
        _serialize_entry(field, FORUM_TOPIC_FIELDS[field])
        for field in tl_to_dict_fields(types.ForumTopic)
    ]
    message_rows = [
        _serialize_entry(field, MESSAGE_FIELDS[field])
        for field in tl_to_dict_fields(types.Message)
    ]
    reply_header_rows = [
        _serialize_entry(field, MESSAGE_REPLY_HEADER_FIELDS[field])
        for field in tl_to_dict_fields(types.MessageReplyHeader)
    ]
    reply_story_header_rows = [
        _serialize_entry(field, MESSAGE_REPLY_STORY_HEADER_FIELDS[field])
        for field in tl_to_dict_fields(types.MessageReplyStoryHeader)
    ]
    message_service_fields = list(tl_to_dict_fields(types.MessageService))
    message_mixin_only = sorted(
        set(inspect.signature(types.Message.__init__).parameters)
        - {"self"}
        - set(tl_to_dict_fields(types.Message))
    )

    media_rows = []
    media_field_rows = []
    for cls in union_constructors(types.TypeMessageMedia):
        fields = list(tl_to_dict_fields(cls))
        media_rows.append(
            _serialize_entry(
                cls.__name__,
                MESSAGE_MEDIA_CONSTRUCTORS[cls.__name__],
                priority_override=_effective_media_priority(cls.__name__),
                constructor_id=constructor_id_hex(cls),
                fields=fields,
                tgcli_policy=clone_fidelity.MEDIA_POLICY[cls].value,
            )
        )
        for field in fields:
            media_field_rows.append(
                _serialize_entry(
                    f"{cls.__name__}.{field}",
                    MESSAGE_MEDIA_FIELDS[cls.__name__][field],
                    constructor=cls.__name__,
                    field=field,
                )
            )

    doc_attr_rows = [
        _serialize_entry(
            cls.__name__,
            DOCUMENT_ATTRIBUTE_CONSTRUCTORS[cls.__name__],
            constructor_id=constructor_id_hex(cls),
            fields=list(tl_to_dict_fields(cls)),
        )
        for cls in union_constructors(types.TypeDocumentAttribute)
    ]

    entity_rows = []
    for cls in union_constructors(types.TypeMessageEntity):
        policy = clone_fidelity.ENTITY_POLICY.get(cls)
        entity_rows.append(
            _serialize_entry(
                cls.__name__,
                MESSAGE_ENTITY_CONSTRUCTORS[cls.__name__],
                constructor_id=constructor_id_hex(cls),
                fields=list(tl_to_dict_fields(cls)),
                tgcli_policy=policy.value if policy is not None else "input_only",
            )
        )

    markup_rows = [
        _serialize_entry(
            cls.__name__,
            REPLY_MARKUP_CONSTRUCTORS[cls.__name__],
            constructor_id=constructor_id_hex(cls),
            fields=list(tl_to_dict_fields(cls)),
        )
        for cls in union_constructors(types.TypeReplyMarkup)
    ]

    inline_button_types = [
        {
            "name": cls.__name__,
            "constructor_id": constructor_id_hex(cls),
            "fields": list(tl_to_dict_fields(cls)),
        }
        for cls in union_constructors(types.TypeInlineButtonType)
    ]

    button_types = [
        {
            "name": cls.__name__,
            "constructor_id": constructor_id_hex(cls),
            "fields": list(tl_to_dict_fields(cls)),
        }
        for cls in union_constructors(types.TypeButtonType)
    ]

    action_rows = [
        _serialize_entry(
            cls.__name__,
            MESSAGE_ACTION_CONSTRUCTORS[cls.__name__],
            constructor_id=constructor_id_hex(cls),
            fields=list(tl_to_dict_fields(cls)),
        )
        for cls in union_constructors(types.TypeMessageAction)
    ]

    deficits = _collect_deficits()
    unknowns = _collect_unknowns()
    flat = _all_entries_flat()
    reachable, unresolved = _reachable_schema()

    return {
        "reachable_schema": reachable,
        "unresolved_types": unresolved,
        "meta": telethon_metadata(),
        "counts": {
            "reachable_constructors": len(reachable),
            "reachable_fields": sum(len(row["fields"]) for row in reachable),
            "channel_fields": len(channel_rows),
            "channel_full_fields": len(channel_full_rows),
            "chat_fields": len(chat_rows),
            "chat_full_fields": len(chat_full_rows),
            "forum_topic_fields": len(forum_topic_rows),
            "message_fields": len(message_rows),
            "message_service_fields": len(message_service_fields),
            "message_reply_header_fields": len(reply_header_rows),
            "message_reply_story_header_fields": len(reply_story_header_rows),
            "message_media_constructors": len(media_rows),
            "message_media_fields": len(media_field_rows),
            "document_attribute_constructors": len(doc_attr_rows),
            "message_entity_constructors": len(entity_rows),
            "reply_markup_constructors": len(markup_rows),
            "inline_button_types": len(inline_button_types),
            "button_types": len(button_types),
            "message_action_constructors": len(action_rows),
            "entries_total": len(flat),
            "certainty_proven": sum(
                1 for item in flat if item.certainty == Certainty.PROVEN
            ),
            "certainty_inferred": sum(
                1 for item in flat if item.certainty == Certainty.INFERRED
            ),
            "certainty_unknown": sum(
                1 for item in flat if item.certainty == Certainty.UNKNOWN
            ),
            "deficits_total": len(deficits),
            "deficits_p0": sum(1 for item in deficits if item["priority"] == "P0"),
            "deficits_p1": sum(1 for item in deficits if item["priority"] == "P1"),
            "deficits_p2": sum(1 for item in deficits if item["priority"] == "P2"),
            "deficits_proven": sum(
                1 for item in deficits if item["certainty"] == "proven"
            ),
            "deficits_inferred": sum(
                1 for item in deficits if item["certainty"] == "inferred"
            ),
            "unknowns_total": len(unknowns),
        },
        "message_service_note": {
            "service_fields": message_service_fields,
            "telethon_mixin_extra_init_params": message_mixin_only,
        },
        "channel": channel_rows,
        "channel_full": channel_full_rows,
        "chat": chat_rows,
        "chat_full": chat_full_rows,
        "forum_topic": forum_topic_rows,
        "message": message_rows,
        "message_reply_header": reply_header_rows,
        "message_reply_story_header": reply_story_header_rows,
        "message_media": media_rows,
        "message_media_fields": media_field_rows,
        "document_attribute": doc_attr_rows,
        "message_entity": entity_rows,
        "reply_markup": markup_rows,
        "inline_button_types": inline_button_types,
        "button_types": button_types,
        "message_action": action_rows,
        "deficits": deficits,
        "unknowns": unknowns,
    }


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _field_table(rows: list[dict[str, Any]]) -> list[str]:
    lines = [
        (
            "| Field | Ceiling | tgcli | Certainty | Evidence | Priority | "
            "MTProto mechanism | tgcli reference | Proof | Notes |"
        ),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    f"`{row['name']}`",
                    f"`{row['ceiling']}`",
                    f"`{row['current']}`",
                    f"`{row['certainty']}`",
                    f"`{row['evidence']}`",
                    f"`{row['priority']}`",
                    _md_escape(row["mtproto"]),
                    _md_escape(row["tgcli_ref"]),
                    _md_escape(row["evidence_ref"]),
                    _md_escape(row["notes"]),
                )
            )
            + " |"
        )
    return lines


def _constructor_table(
    rows: list[dict[str, Any]], *, include_policy: bool
) -> list[str]:
    header = [
        "Constructor",
        "TL id",
        "TL fields",
        *(["tgcli policy"] if include_policy else []),
        "Ceiling",
        "tgcli",
        "Certainty",
        "Evidence",
        "Priority",
        "MTProto mechanism",
        "Proof",
        "Notes",
    ]
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    for row in rows:
        field_list = ", ".join(f"`{name}`" for name in row["fields"]) or "(none)"
        cells = [
            f"`{row['name']}`",
            f"`{row['constructor_id']}`",
            field_list,
            *([f"`{row['tgcli_policy']}`"] if include_policy else []),
            f"`{row['ceiling']}`",
            f"`{row['current']}`",
            f"`{row['certainty']}`",
            f"`{row['evidence']}`",
            f"`{row['priority']}`",
            _md_escape(row["mtproto"]),
            _md_escape(row["evidence_ref"]),
            _md_escape(row["notes"]),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def render_markdown(inventory: dict[str, Any] | None = None) -> str:
    """Render the deterministic auditable Markdown report."""
    data = build_inventory() if inventory is None else inventory
    meta = data["meta"]
    counts = data["counts"]
    svc = data["message_service_note"]

    lines: list[str] = [
        "# Telegram clone fidelity ceiling and TL schema audit",
        "",
        (
            "Generated offline from the installed Telethon TL schema and cross-checked "
            "against `src/tgcli/clone/` and `core.telegram.org`."
        ),
        (
            "Regenerate this document with `uv run --frozen python "
            "scripts/clone_fidelity.py --write`."
        ),
        (
            "Verify zero drift with `uv run --frozen python scripts/clone_fidelity.py "
            "--check`."
        ),
        "",
        "## Scope and schema baseline",
        "",
        (
            "This audit defines the theoretical fidelity ceiling for cloning Telegram "
            "channels, supergroups, forums, basic groups, and dialogs into user-owned "
            "private channels, forum megagroups, and linked discussion groups using "
            "MTProto."
        ),
        (
            "Every claim carries an explicit epistemic label (`proven`, `inferred`, or "
            "`unknown`) with a verifiable code, TL, or documentation reference."
        ),
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Telethon version | `{meta['telethon_version']}` |",
        f"| TL schema layer | `{meta['tl_layer']}` |",
        (
            f"| `Channel` fields (`{meta['channel_constructor_id']}`) | "
            f"`{counts['channel_fields']}` |"
        ),
        (
            f"| `ChannelFull` fields (`{meta['channel_full_constructor_id']}`) | "
            f"`{counts['channel_full_fields']}` |"
        ),
        (
            f"| `Chat` fields (`{meta['chat_constructor_id']}`) | "
            f"`{counts['chat_fields']}` |"
        ),
        (
            f"| `ChatFull` fields (`{meta['chat_full_constructor_id']}`) | "
            f"`{counts['chat_full_fields']}` |"
        ),
        (
            f"| `ForumTopic` fields (`{meta['forum_topic_constructor_id']}`) | "
            f"`{counts['forum_topic_fields']}` |"
        ),
        (
            f"| `Message` TL fields (`{meta['message_constructor_id']}`) | "
            f"`{counts['message_fields']}` |"
        ),
        (
            f"| `MessageService` TL fields "
            f"(`{meta['message_service_constructor_id']}`) | "
            f"`{counts['message_service_fields']}` |"
        ),
        (
            f"| `MessageReplyHeader` and `MessageReplyStoryHeader` fields "
            f"(`{meta['message_reply_header_constructor_id']}`, "
            f"`{meta['message_reply_story_header_constructor_id']}`) | "
            f"`{counts['message_reply_header_fields']}` and "
            f"`{counts['message_reply_story_header_fields']}` |"
        ),
        (
            f"| `MessageMedia` constructors and fields | "
            f"`{counts['message_media_constructors']}` constructors, "
            f"`{counts['message_media_fields']}` fields |"
        ),
        (
            "| `DocumentAttribute` constructors (`TypeDocumentAttribute`) | "
            f"`{counts['document_attribute_constructors']}` |"
        ),
        (
            "| `MessageEntity` constructors (`TypeMessageEntity`) | "
            f"`{counts['message_entity_constructors']}` |"
        ),
        (
            "| `ReplyMarkup` constructors (`TypeReplyMarkup`) | "
            f"`{counts['reply_markup_constructors']}` |"
        ),
        (
            "| `InlineButtonType` and `ButtonType` constructors | "
            f"`{counts['inline_button_types']}` inline, "
            f"`{counts['button_types']}` reply |"
        ),
        (
            "| `MessageAction` constructors (`TypeMessageAction`) | "
            f"`{counts['message_action_constructors']}` |"
        ),
        (
            f"| Classified entries by certainty | `{counts['entries_total']}` total "
            f"(`{counts['certainty_proven']}` proven, "
            f"`{counts['certainty_inferred']}` inferred, "
            f"`{counts['certainty_unknown']}` unknown) |"
        ),
        (
            f"| Actionable deficits (deduplicated P0, P1, P2) | "
            f"`{counts['deficits_total']}` (`{counts['deficits_p0']}` P0, "
            f"`{counts['deficits_p1']}` P1, `{counts['deficits_p2']}` P2, "
            f"`{counts['deficits_proven']}` proven, "
            f"`{counts['deficits_inferred']}` inferred) |"
        ),
        f"| Separated unknowns (deduplicated scopes) | `{counts['unknowns_total']}` |",
        "",
        "## Classification taxonomy",
        "",
        "Each field and constructor carries five orthogonal labels.",
        "",
        (
            "- Ceiling values: `native` (settable by a regular user account on a clone "
            "destination), `conditional` (requires unprotected forward, Premium, "
            "channel boosts, peer reachability, or an unlocked item), `snapshot_only` "
            "(native recreation cannot preserve votes, payments, or expired state, so "
            "text or media snapshot is the ceiling), `protocol_impossible` "
            "(server-generated or bot-only in MTProto), `viewer_state` (session-local "
            "or per-viewer state with no archive meaning), `unknown` (unverified on "
            "layer 233)."
        ),
        (
            "- Current `tgcli` values: `preserved`, `partial`, `snapshot`, "
            "`dropped_reported`, `not_implemented`, `not_applicable`."
        ),
        (
            "- Certainty values: `proven` (verified against `src/tgcli/clone/` or "
            "`core.telegram.org` primary docs and Telethon layer 233), `inferred` "
            "(deduced from Telethon layer 233 TL signatures or code without explicit "
            "`core.telegram.org` confirmation), `unknown` (missing official "
            "documentation or live Telegram verification)."
        ),
        ("- Evidence values: `code+tl`, `docs+tl`, `tl_only`, `unverified_live`."),
        (
            "- Priority values: `P0` (user-visible content loss or send failure on "
            "common posts with a direct MTProto fix), `P1` (material fidelity gap on "
            "common channel, forum, reply, or media shapes), `P2` (niche, boost-gated, "
            "service-log, or reporting-completeness gap), `-` (at ceiling, "
            "protocol-impossible, viewer-local, mirror field tracked canonically "
            "elsewhere, or blocked on unknown verification)."
        ),
        "",
        "## Prioritized deficits",
        "",
        (
            "These items sit below the Telegram MTProto ceiling in current "
            "`src/tgcli/clone/` code."
        ),
        (
            "Each gap appears once at its canonical actionable level with its "
            "certainty and verifiable proof."
        ),
        "",
        (
            "| Priority | Scope | Ceiling | tgcli | Certainty | MTProto mechanism "
            "| Proof | Deficit |"
        ),
        "|---|---|---|---|---|---|---|---|",
    ]

    for item in data["deficits"]:
        lines.append(
            "| "
            + " | ".join(
                (
                    f"`{item['priority']}`",
                    f"`{item['scope']}`",
                    f"`{item['ceiling']}`",
                    f"`{item['current']}`",
                    f"`{item['certainty']}`",
                    _md_escape(item["mtproto"]),
                    _md_escape(item["evidence_ref"]),
                    _md_escape(item["notes"]),
                )
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "## Separated unknowns",
            "",
            (
                "These layer 233 fields and constructors lack explicit "
                "`core.telegram.org` user-account documentation or live verification."
            ),
            (
                "Do not classify them as actionable deficits until the listed "
                "verification question is answered."
            ),
            "",
            (
                "| Scope | Ceiling | tgcli | Evidence | MTProto hint | Proof | "
                "Verification question |"
            ),
            "|---|---|---|---|---|---|---|",
        ]
    )
    for item in data["unknowns"]:
        lines.append(
            "| "
            + " | ".join(
                (
                    f"`{item['scope']}`",
                    f"`{item['ceiling']}`",
                    f"`{item['current']}`",
                    f"`{item['evidence']}`",
                    _md_escape(item["mtproto"]),
                    _md_escape(item["evidence_ref"]),
                    _md_escape(item["question"]),
                )
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "## Cross-cutting lifecycle notes",
            "",
            (
                "- Internal link rewriting (`src/tgcli/clone/links.py:sync`) runs "
                "only when `--posts-first` is set on a broadcast clone "
                "(`src/tgcli/clone/sync.py:_sync_presentation`). Default syncs, "
                "forum topic links, and discussion comments are not rewritten."
            ),
            (
                "- The snapshot policy describes the fallback. Eligible single "
                "interactive messages first use native forwarding with readback. "
                "No vote, payment or story view is triggered by the fallback."
            ),
            (
                "- RichMessage replies use InputRichMessage and require readback. "
                "A partial source, unsupported layout or failed check stops copying."
            ),
            "",
            "## Channel fields",
            "",
            (
                f"All `{counts['channel_fields']}` TL fields of "
                f"`telethon.tl.types.Channel` (`{meta['channel_constructor_id']}`)."
            ),
            "",
            *_field_table(data["channel"]),
            "",
            "## ChannelFull fields",
            "",
            (
                f"All `{counts['channel_full_fields']}` TL fields of "
                "`telethon.tl.types.ChannelFull` "
                f"(`{meta['channel_full_constructor_id']}`)."
            ),
            "",
            *_field_table(data["channel_full"]),
            "",
            "## Chat fields",
            "",
            (
                f"All `{counts['chat_fields']}` TL fields of "
                f"`telethon.tl.types.Chat` (`{meta['chat_constructor_id']}`) for "
                "basic-group sources."
            ),
            "",
            *_field_table(data["chat"]),
            "",
            "## ChatFull fields",
            "",
            (
                f"All `{counts['chat_full_fields']}` TL fields of "
                f"`telethon.tl.types.ChatFull` (`{meta['chat_full_constructor_id']}`) "
                "for basic-group sources."
            ),
            "",
            *_field_table(data["chat_full"]),
            "",
            "## ForumTopic fields",
            "",
            (
                f"All `{counts['forum_topic_fields']}` TL fields of "
                "`telethon.tl.types.ForumTopic` "
                f"(`{meta['forum_topic_constructor_id']}`)."
            ),
            "",
            *_field_table(data["forum_topic"]),
            "",
            "## Message fields",
            "",
            (
                f"All `{counts['message_fields']}` TL fields serialized by "
                f"`telethon.tl.types.Message` (`{meta['message_constructor_id']}`)."
            ),
            (
                "Telethon patches `types.Message.__init__` with its `custom.Message` "
                "mixin, adding two `MessageService`-only parameters ("
            )
            + ", ".join(f"`{name}`" for name in svc["telethon_mixin_extra_init_params"])
            + ").",
            (
                f"Service messages (`types.MessageService`, "
                f"`{meta['message_service_constructor_id']}`, "
                f"`{counts['message_service_fields']}` TL fields) carry "
                "`action: TypeMessageAction`, classified exhaustively across all "
                f"`{counts['message_action_constructors']}` constructors below."
            ),
            "",
            *_field_table(data["message"]),
            "",
            "## MessageReplyHeader fields",
            "",
            (
                f"All `{counts['message_reply_header_fields']}` TL fields of "
                "`telethon.tl.types.MessageReplyHeader` "
                f"(`{meta['message_reply_header_constructor_id']}`)."
            ),
            "",
            *_field_table(data["message_reply_header"]),
            "",
            "## MessageReplyStoryHeader fields",
            "",
            (
                f"All `{counts['message_reply_story_header_fields']}` TL fields of "
                "`telethon.tl.types.MessageReplyStoryHeader` "
                f"(`{meta['message_reply_story_header_constructor_id']}`)."
            ),
            "",
            *_field_table(data["message_reply_story_header"]),
            "",
            "## MessageMedia constructors",
            "",
            (
                f"All `{counts['message_media_constructors']}` constructors in "
                "`telethon.tl.types.TypeMessageMedia`, cross-checked against "
                "`src/tgcli/clone/fidelity.py:MEDIA_POLICY`."
            ),
            (
                "Constructor priority reflects the highest priority across the "
                "constructor and its fields."
            ),
            "",
            *_constructor_table(data["message_media"], include_policy=True),
            "",
            "## MessageMedia field inventory",
            "",
            (
                f"All `{counts['message_media_fields']}` TL fields across the "
                f"`{counts['message_media_constructors']}` `MessageMedia*` "
                "constructors."
            ),
            "",
            *_field_table(data["message_media_fields"]),
            "",
            "## DocumentAttribute constructors",
            "",
            (
                f"All `{counts['document_attribute_constructors']}` constructors in "
                "`telethon.tl.types.TypeDocumentAttribute` carried inside "
                "`Document.attributes`."
            ),
            "",
            *_constructor_table(data["document_attribute"], include_policy=False),
            "",
            "## MessageEntity constructors",
            "",
            (
                f"All `{counts['message_entity_constructors']}` constructors in "
                "`telethon.tl.types.TypeMessageEntity` (25 `MessageEntity*` "
                "constructors checked by "
                "`src/tgcli/clone/fidelity.py:ENTITY_POLICY` plus input-only "
                "`InputMessageEntityMentionName`)."
            ),
            "",
            *_constructor_table(data["message_entity"], include_policy=True),
            "",
            "## ReplyMarkup constructors",
            "",
            (
                f"All `{counts['reply_markup_constructors']}` constructors in "
                "`telethon.tl.types.TypeReplyMarkup`."
            ),
            (
                "In `core.telegram.org/method/messages.sendMessage`, `reply_markup` is "
                "documented as bot-only."
            ),
            "`InputSingleMedia` has no `reply_markup` field at all.",
            (
                "Only unprotected `messages.ForwardMessagesRequest` can preserve "
                "inline keyboards natively, and Telegram still strips chat-bound "
                "buttons where required."
            ),
            "",
            *_constructor_table(data["reply_markup"], include_policy=False),
            "",
            "### InlineButtonType constructors",
            "",
            (
                f"All `{counts['inline_button_types']}` constructors in "
                "`telethon.tl.types.TypeInlineButtonType` carried inside "
                "`ReplyInlineMarkup.rows` (`KeyboardInlineButton.type`, paired with "
                "`KeyboardButtonStyle`)."
            ),
            "",
            "| Constructor | TL id | TL fields |",
            "|---|---|---|",
        ]
    )
    for row in data["inline_button_types"]:
        field_list = ", ".join(f"`{name}`" for name in row["fields"]) or "(none)"
        lines.append(f"| `{row['name']}` | `{row['constructor_id']}` | {field_list} |")

    lines.extend(
        [
            "",
            "### ButtonType constructors",
            "",
            (
                f"All `{counts['button_types']}` constructors in "
                "`telethon.tl.types.TypeButtonType` carried inside "
                "`ReplyKeyboardMarkup.rows` (`KeyboardButton.type`, paired with "
                "`KeyboardButtonStyle`)."
            ),
            "",
            "| Constructor | TL id | TL fields |",
            "|---|---|---|",
        ]
    )
    for row in data["button_types"]:
        field_list = ", ".join(f"`{name}`" for name in row["fields"]) or "(none)"
        lines.append(f"| `{row['name']}` | `{row['constructor_id']}` | {field_list} |")

    lines.extend(
        [
            "",
            "## MessageAction constructors",
            "",
            (
                f"All `{counts['message_action_constructors']}` constructors in "
                "`telethon.tl.types.TypeMessageAction` carried inside "
                "`MessageService.action`."
            ),
            "",
            *_constructor_table(data["message_action"], include_policy=False),
            "",
        ]
    )

    lines.extend(
        [
            "## Recursive schema inventory",
            "",
            "Starting at Message, Chat, ChatFull and ForumTopic, follow each "
            "annotated TL field type through unions and single constructors.",
            f"The traversal finds {counts['reachable_constructors']} constructors "
            f"and {counts['reachable_fields']} field occurrences. "
            "This measures schema discovery only. Nested fields have no implied "
            "copy or comparison guarantee.",
            f"Unresolved type aliases: {data['unresolved_types'] or 'none'}.",
            "",
            "| Family | Constructor | TL id | Fields |",
            "|---|---|---|---|",
        ]
    )
    for row in data["reachable_schema"]:
        fields = ", ".join(row["fields"]) or "(none)"
        lines.append(
            f"| {row['family']} | {row['name']} | {row['constructor_id']} | {fields} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for checking, writing, or dumping the fidelity inventory."""
    parser = argparse.ArgumentParser(
        description="Offline Telegram TL schema fidelity ceiling inventory."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help=(
            "verify matrix invariants and check that docs/clone-fidelity.md is up to "
            "date"
        ),
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="regenerate docs/clone-fidelity.md from the installed Telethon TL schema",
    )
    mode.add_argument(
        "--json",
        action="store_true",
        help="print the full fidelity inventory as JSON",
    )
    mode.add_argument(
        "--summary",
        action="store_true",
        help="print summary counts for the fidelity inventory",
    )
    parser.add_argument(
        "--doc",
        type=Path,
        default=DEFAULT_DOC,
        help="target Markdown path (default: docs/clone-fidelity.md)",
    )
    args = parser.parse_args(argv)

    errors = validate_matrix()
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1

    inventory = build_inventory()
    if args.json:
        print(json.dumps(inventory, indent=2, sort_keys=False))
        return 0
    if args.summary:
        print(json.dumps(inventory["counts"], indent=2))
        return 0

    rendered = render_markdown(inventory)
    if args.write:
        args.doc.parent.mkdir(parents=True, exist_ok=True)
        args.doc.write_text(rendered, encoding="utf-8")
        print(f"wrote {args.doc}")
        return 0

    if args.check:
        if not args.doc.is_file():
            print(
                f"error: {args.doc} is missing; run scripts/clone_fidelity.py --write",
                file=sys.stderr,
            )
            return 1
        current = args.doc.read_text(encoding="utf-8")
        if current != rendered:
            print(
                f"error: {args.doc} is out of date; run "
                "uv run --frozen python scripts/clone_fidelity.py --write",
                file=sys.stderr,
            )
            return 1
        print(f"ok: {args.doc} matches Telethon layer {inventory['meta']['tl_layer']}")
        return 0

    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
