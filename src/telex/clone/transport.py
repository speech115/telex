"""Decide how a clone batch travels: forward, reupload, or snapshot."""

from dataclasses import dataclass, replace

from telethon.tl import types

from telex.clone import fidelity, replies, topics
from telex.clone.legs import AnyLeg
from telex.errors import PolicyError


class PreviewRefused(Exception):
    """The forward RPC was explicitly refused before delivery."""


@dataclass(frozen=True)
class TransportPlan:
    mode: str
    reply_to: object | None
    reply_flattened: bool
    needs_author: bool
    body_prefix: str | None = None
    body_prefix_entities: tuple = ()
    quote_flattened: dict | None = None
    snapshot_fallback: bool = False
    author_on_reupload: bool = True
    preview_forward: bool = False


def as_reuploaded(plan: TransportPlan) -> TransportPlan:
    """Make a plan upload-capable while preserving snapshot transport."""
    return replace(
        plan,
        mode=(
            "snapshots"
            if plan.mode == "snapshots" or plan.snapshot_fallback
            else "reuploaded"
        ),
        needs_author=plan.author_on_reupload,
        reply_flattened=False,
        snapshot_fallback=False,
    )


def _snapshot_media_protected(message, source) -> bool:
    if getattr(source, "noforwards", False) or getattr(message, "noforwards", False):
        return True
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaStory):
        return any(
            getattr(media.story, key, False)
            for key in ("noforwards", "close_friends", "contacts", "selected_contacts")
        )
    return False


def decide(
    messages,
    leg: AnyLeg,
    source,
    *,
    posts_cursor: int | None = None,
    posts_exhausted: bool = False,
) -> TransportPlan:
    classified = replies.target(
        messages,
        leg,
        source,
        posts_cursor=posts_cursor,
        posts_exhausted=posts_exhausted,
    )
    header = getattr(messages[0], "reply_to", None)
    if classified is None:
        reply_to = None
        reply_flattened = False
    elif classified.kind == "deferred":
        return TransportPlan(
            mode="deferred",
            reply_to=None,
            reply_flattened=False,
            needs_author=False,
        )
    elif classified.kind == "mapped-in-leg":
        reply_to = replies.input_reply(classified, leg)
        reply_flattened = False
    elif classified.kind == "flatten":
        reply_to = None
        reply_flattened = not (
            leg.destination_kind == "forum" and topics.placement_only(header)
        )
    else:
        reply_to = None
        reply_flattened = True
    snapshot_fallback = False
    if fidelity.has_rich_message(messages):
        first_rich = next(
            m for m in messages if getattr(m, "rich_message", None) is not None
        )
        placement = leg.destination_kind == "forum" and topics.placement_only(header)
        protected = any(_snapshot_media_protected(m, source) for m in messages)
        if len(messages) > 1:
            if (
                protected
                or (header is not None and not placement)
                or not fidelity.valid_album_grouping(messages)
            ):
                raise PolicyError(
                    f"cannot preserve RichMessage {first_rich.id} by forwarding"
                )
            mode = "forwarded"
        else:
            resolvable = classified is not None and (
                classified.kind in ("mapped-cross-leg", "foreign-peer")
                or (
                    leg.kind == "discussion"
                    and classified.kind == "flatten"
                    and classified.parent_id is not None
                    and classified.top_id is None
                )
            )
            if protected or (
                header is not None
                and not placement
                and (
                    (reply_to is None and not resolvable)
                    or getattr(messages[0], "media", None) is not None
                )
            ):
                raise PolicyError(
                    f"cannot preserve RichMessage {messages[0].id} by forwarding"
                )
            mode = "forwarded" if header is None or placement else "reuploaded"
    elif len(messages) == 1 and fidelity.supports(messages[0]):
        if not _snapshot_media_protected(messages[0], source) and reply_to is None:
            mode = "forwarded"
            snapshot_fallback = True
        else:
            mode = "snapshots"
    elif (
        getattr(source, "noforwards", False)
        or reply_to is not None
        or any(getattr(message, "noforwards", False) for message in messages)
    ):
        mode = "reuploaded"
    else:
        mode = "forwarded"
    author_on_reupload = (
        leg.source_kind != "broadcast"
        or getattr(messages[0], "fwd_from", None) is not None
    )
    needs_author = mode != "forwarded" and author_on_reupload
    return TransportPlan(
        mode=mode,
        reply_to=reply_to,
        reply_flattened=reply_flattened,
        needs_author=needs_author,
        snapshot_fallback=snapshot_fallback,
        author_on_reupload=author_on_reupload,
    )
