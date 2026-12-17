"""Resolve clone reply classifications into native quotes or fallbacks.

Client-bound: reachability probes, cross-leg anchor walks, and send-time
retry live here. ``replies`` stays a pure classifier; rendered degradation
lives in ``quote_fallback``.
"""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass, field, replace
from typing import Any, cast

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import pace
from tgcli.clone import attribution, discussion, quote_fallback, replies, transport
from tgcli.clone.ids import DestCommentId, DestPostId, SourceCommentId, SourcePostId
from tgcli.clone.legs import AnyLeg, DiscussionLeg
from tgcli.errors import PolicyError
from tgcli.tg_errors import NOT_REFUSALS, TRANSIENT_ERRORS


@dataclass
class ResolveContext:
    """Per-sync-run state shared by both clone legs."""

    tg: Any
    mutate: Any
    destination: object | None = None
    source_group: object | None = None
    destination_group: object | None = None
    source_channel_id: int | None = None
    anchors: dict[SourceCommentId, SourcePostId | None] = field(default_factory=dict)
    anchor_cache: dict[DestPostId, DestCommentId | None] = field(default_factory=dict)
    peer_reachable: dict = field(default_factory=dict)
    peer_entities: dict = field(default_factory=dict)
    peer_titles: dict = field(default_factory=dict)
    peer_targets: dict = field(default_factory=dict)


def _quote_fields(classified: replies.Classification):
    return (
        classified.quote_text,
        list(classified.quote_entities) or None,
        classified.quote_offset,
    )


FOREIGN_SEND_ERRORS = (
    telethon_errors.ChannelPrivateError,
    telethon_errors.ChatAdminRequiredError,
    telethon_errors.ChannelInvalidError,
)

FOREIGN_PEER_SEND_ERRORS = (
    *FOREIGN_SEND_ERRORS,
    telethon_errors.ChatForbiddenError,
    telethon_errors.ChatIdInvalidError,
    telethon_errors.PeerIdInvalidError,
)

FOREIGN_MESSAGE_SEND_ERRORS = (
    telethon_errors.MessageIdInvalidError,
    telethon_errors.MsgIdInvalidError,
)

_REPLY_REFUSAL_MESSAGES = frozenset(
    {
        "REPLY_MESSAGE_ID_INVALID",
        "REPLY_TO_INVALID",
        "REPLY_TO_USER_INVALID",
        "REPLY_TO_MSG_ID_INVALID",
        "REPLY_TO_PEER_ID_INVALID",
    }
)


def is_foreign_message_refusal(exc: BaseException) -> bool:
    if isinstance(exc, FOREIGN_MESSAGE_SEND_ERRORS):
        return True
    if not isinstance(exc, telethon_errors.BadRequestError):
        return False
    return str(getattr(exc, "message", "") or "").upper() in _REPLY_REFUSAL_MESSAGES


async def _probe_reachable(ctx: ResolveContext, peer) -> tuple[bool, object | None]:
    key = attribution.peer_key(peer)
    if key in ctx.peer_reachable:
        return ctx.peer_reachable[key], ctx.peer_entities.get(key)
    entity = None
    try:
        entity = await ctx.tg.get_entity(peer)
        await ctx.tg.get_messages(entity, limit=1)
        reachable = True
    except NOT_REFUSALS:
        raise
    except (ValueError, PolicyError, *FOREIGN_PEER_SEND_ERRORS):
        reachable = False
    ctx.peer_reachable[key] = reachable
    ctx.peer_entities[key] = entity
    return reachable, entity


def _has_preview_media(messages) -> bool:
    if len(messages) != 1:
        return False
    header = getattr(messages[0], "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return False
    preview = header.reply_media
    return not getattr(preview, "ttl_seconds", None) and (
        isinstance(getattr(preview, "photo", None), types.Photo)
        or isinstance(getattr(preview, "document", None), types.Document)
    )


async def _probe_foreign_target(
    ctx: ResolveContext, peer, entity, parent_id: int
) -> str:
    target_key = (attribution.peer_key(peer), parent_id)
    if target_key in ctx.peer_targets:
        return ctx.peer_targets[target_key]
    try:
        target = await ctx.tg.get_messages(entity, ids=parent_id)
    except NOT_REFUSALS:
        raise
    except (
        ValueError,
        PolicyError,
        *FOREIGN_PEER_SEND_ERRORS,
        *FOREIGN_MESSAGE_SEND_ERRORS,
    ):
        status = "unavailable"
    else:
        if isinstance(target, (list, tuple)):
            target = target[0] if len(target) == 1 else None
        if target is None or isinstance(target, types.MessageEmpty):
            status = "unavailable"
        elif getattr(target, "noforwards", False):
            status = "protected"
        else:
            status = "available"
    ctx.peer_targets[target_key] = status
    return status


async def _peer_title(ctx: ResolveContext, peer, message) -> str | None:
    """Title of a peer the account cannot open, read off the enclosing response.

    Telegram ships ``ChannelForbidden`` / ``ChatForbidden`` — id and title, no
    access hash — in the same history response that carried the quoting
    message. That is how official clients label a quote from a channel the
    account is banned from, and it is the only place the title is available:
    resolving the bare ``PeerChannel`` raises ``ChannelPrivateError``.
    """
    key = attribution.peer_key(peer)
    if key in ctx.peer_titles:
        return ctx.peer_titles[key]
    history = None
    try:
        history = await ctx.tg(
            functions.messages.GetHistoryRequest(
                peer=message.peer_id,
                offset_id=message.id + 1,
                offset_date=None,
                add_offset=0,
                limit=1,
                max_id=0,
                min_id=0,
                hash=0,
            )
        )
    except TRANSIENT_ERRORS:
        raise
    except (ValueError, TypeError, telethon_errors.RPCError):
        history = None
    title = None
    for chat in getattr(history, "chats", None) or ():
        if getattr(chat, "id", None) == key[1]:
            title = getattr(chat, "title", None) or None
            break
    ctx.peer_titles[key] = title
    return title


async def _destination_anchor(
    ctx: ResolveContext, destination_post_id: DestPostId
) -> DestCommentId | None:
    if ctx.destination is None:
        return None
    try:
        return await discussion.anchor_for(
            ctx.mutate, ctx.destination, destination_post_id, ctx.anchor_cache
        )
    except (telethon_errors.MsgIdInvalidError, telethon_errors.MessageIdInvalidError):
        channel_id = getattr(ctx.destination, "id", None)
        if ctx.destination_group is None or not isinstance(channel_id, int):
            raise
    indexed: dict[DestPostId, DestCommentId | None] = {}
    async for item in ctx.tg.iter_messages(
        ctx.destination_group, reverse=True, wait_time=pace.PAGE_WAIT_S
    ):
        if pace.exhausted():
            raise pace.CapReached("paused during discussion anchor lookup")
        post = discussion.autoforward_post_id(item, channel_id)
        if post is None:
            continue
        key = DestPostId(post)
        indexed[key] = None if key in indexed else DestCommentId(item.id)
    for key, anchor in indexed.items():
        if anchor is not None:
            ctx.anchor_cache.setdefault(key, anchor)
    if not indexed.get(destination_post_id):
        raise PolicyError(
            f"missing or ambiguous discussion anchor for post {destination_post_id}"
        )
    return indexed[destination_post_id]


async def _cross_leg_reply(
    classified: replies.Classification, leg: AnyLeg, ctx: ResolveContext
) -> types.InputReplyToMessage | None:
    assert classified.parent_id is not None
    reply_to_peer_id = None
    if isinstance(leg, DiscussionLeg):
        destination_post_id = leg.other.dest_for_raw(classified.parent_id)
        if destination_post_id is None:
            return None
        found = await _destination_anchor(ctx, destination_post_id)
        if found is None:
            return None
        reply_to_msg_id = found
    else:
        destination_comment_id = leg.other.dest_for_raw(classified.parent_id)
        if destination_comment_id is None:
            return None
        if ctx.destination_group is None:
            peer_id = leg.clone_state.discussion_destination_peer_id
            if peer_id is None:
                return None
            ctx.destination_group = await discussion.destination_group(ctx.tg, peer_id)
        reply_to_msg_id = destination_comment_id
        reply_to_peer_id = await ctx.tg.get_input_entity(ctx.destination_group)
    quote_text, quote_entities, quote_offset = _quote_fields(classified)
    top_destination_id = None
    if classified.top_id is not None:
        top_destination_id = leg.dest_for_raw(classified.top_id)
    return types.InputReplyToMessage(
        reply_to_msg_id=reply_to_msg_id,
        todo_item_id=classified.todo_item_id,
        poll_option=classified.poll_option,
        reply_to_peer_id=reply_to_peer_id,
        top_msg_id=top_destination_id,
        quote_text=quote_text,
        quote_entities=quote_entities,
        quote_offset=quote_offset,
        quote_rich=list(classified.quote_rich) or None,
    )


async def _foreign_native(
    classified: replies.Classification, leg: AnyLeg, ctx: ResolveContext
) -> types.InputReplyToMessage | None:
    assert classified.parent_id is not None and classified.peer is not None
    input_peer = await ctx.tg.get_input_entity(classified.peer)
    quote_text, quote_entities, quote_offset = _quote_fields(classified)
    top_destination_id = (
        leg.dest_for_raw(classified.top_id) if classified.top_id is not None else None
    )
    return types.InputReplyToMessage(
        reply_to_msg_id=classified.parent_id,
        todo_item_id=classified.todo_item_id,
        poll_option=classified.poll_option,
        reply_to_peer_id=input_peer,
        top_msg_id=top_destination_id,
        quote_text=quote_text,
        quote_entities=quote_entities,
        quote_offset=quote_offset,
        quote_rich=list(classified.quote_rich) or None,
    )


async def _source_post(
    ctx: ResolveContext, anchor_id: SourceCommentId
) -> SourcePostId | None:
    if ctx.source_group is None or ctx.source_channel_id is None:
        return None
    if anchor_id not in ctx.anchors:
        found = await ctx.tg.get_messages(ctx.source_group, ids=anchor_id)
        post_id = (
            None
            if found is None
            else discussion.autoforward_post_id(found, ctx.source_channel_id)
        )
        ctx.anchors[anchor_id] = None if post_id is None else SourcePostId(post_id)
    return ctx.anchors[anchor_id]


async def _place_thread(
    messages, plan: transport.TransportPlan, leg: AnyLeg, ctx: ResolveContext
) -> transport.TransportPlan:
    """Re-point a comment's thread root at the destination's own anchor.

    Folded from ``comments._remap`` so both legs share one resolution walk.
    """
    if leg.kind != "discussion":
        return plan
    if ctx.source_group is None or ctx.source_channel_id is None:
        return plan
    header = getattr(messages[0], "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return plan
    top = header.reply_to_top_id
    peer = header.reply_to_peer_id
    root = top
    if root is None and (peer is None or attribution.same_peer(peer, ctx.source_group)):
        root = header.reply_to_msg_id
    if root is None:
        return plan
    anchor_id = SourceCommentId(root)
    found = leg.clone_state.anchor_dest_for(anchor_id)
    if found is None:
        post_id = await _source_post(ctx, anchor_id)
        destination_post_id = (
            None if post_id is None else leg.clone_state.dest_for(post_id)
        )
        if destination_post_id is None:
            if (
                plan.body_prefix is not None
                and top is not None
                and (mapped_top := leg.dest_for_raw(top)) is not None
                and plan.reply_to is None
            ):
                return transport.as_reuploaded(
                    replace(
                        plan,
                        reply_to=types.InputReplyToMessage(reply_to_msg_id=mapped_top),
                    )
                )
            return plan
        found = await _destination_anchor(ctx, destination_post_id)
        if found is None:
            return plan
        leg.clone_state.record_anchor(anchor_id, found)
    if top is None:
        reply_to = types.InputReplyToMessage(
            reply_to_msg_id=found,
            todo_item_id=header.todo_item_id,
            poll_option=header.poll_option,
            quote_text=header.quote_text,
            quote_entities=list(header.quote_entities or ()) or None,
            quote_offset=header.quote_offset,
            quote_rich=header.quote_rich,
        )
    elif plan.reply_to is None:
        placed = replace(
            plan, reply_to=types.InputReplyToMessage(reply_to_msg_id=found)
        )
        return replace(
            transport.as_reuploaded(placed), reply_flattened=plan.reply_flattened
        )
    else:
        reply_to = cast(types.InputReplyToMessage, copy(plan.reply_to))
        reply_to.top_msg_id = found
    return transport.as_reuploaded(replace(plan, reply_to=reply_to))


def _posts_thread_placement(
    classified: replies.Classification, leg: AnyLeg
) -> int | None:
    if (
        leg.kind == "posts"
        and leg.destination_kind != "forum"
        and classified.top_id is not None
    ):
        return leg.dest_for_raw(classified.top_id)
    return None


async def _unreachable_fallback(
    messages,
    plan: transport.TransportPlan,
    classified: replies.Classification,
    ctx: ResolveContext,
    entity=None,
    *,
    placement: int | None = None,
) -> transport.TransportPlan:
    title = (
        None
        if entity is not None
        else await _peer_title(ctx, classified.peer, messages[0])
    )
    return quote_fallback.fallback_plan(
        messages,
        plan,
        classified,
        reason="unreachable",
        entity=entity,
        peer_title=title,
        placement=placement,
    )


def _has_rich_message(messages) -> bool:
    return any(getattr(m, "rich_message", None) is not None for m in messages)


async def _check_rich_foreign_target(
    ctx: ResolveContext, entity, parent_id: int, source_id: int
) -> None:
    if getattr(entity, "noforwards", False):
        raise PolicyError(
            f"cannot preserve RichMessage {source_id} reply to protected foreign peer"
        )
    try:
        target = await ctx.tg.get_messages(entity, ids=parent_id)
    except TRANSIENT_ERRORS:
        raise
    except (ValueError, PolicyError, *FOREIGN_SEND_ERRORS) as exc:
        raise PolicyError(
            f"cannot preserve RichMessage {source_id} foreign reply"
        ) from exc
    if isinstance(target, (list, tuple)):
        target = target[0] if len(target) == 1 else None
    if target is None or getattr(target, "noforwards", False):
        raise PolicyError(
            f"cannot preserve RichMessage {source_id} foreign reply target"
        )


async def resolve(
    messages,
    plan: transport.TransportPlan,
    leg: AnyLeg,
    source,
    ctx: ResolveContext,
    *,
    posts_cursor: int | None = None,
    posts_exhausted: bool = False,
) -> transport.TransportPlan:
    """Turn ``transport.decide``'s plan into a sendable reply or fallback."""
    if plan.mode == "deferred":
        return plan
    classified = replies.target(
        messages,
        leg,
        source,
        posts_cursor=posts_cursor,
        posts_exhausted=posts_exhausted,
    )
    if classified is None:
        return plan

    if classified.kind == "deferred":
        return transport.TransportPlan(
            mode="deferred",
            reply_to=None,
            reply_flattened=False,
            needs_author=False,
        )
    is_rich = _has_rich_message(messages)
    if classified.kind == "mapped-in-leg":
        reply_to = replies.input_reply(classified, leg)
        if reply_to is not None:
            plan = replace(plan, reply_to=reply_to, reply_flattened=False)
    elif classified.kind == "mapped-cross-leg":
        reply_to = await _cross_leg_reply(classified, leg, ctx)
        if reply_to is not None:
            plan = transport.as_reuploaded(replace(plan, reply_to=reply_to))
    elif classified.kind == "detached":
        if is_rich:
            raise PolicyError(f"cannot resolve RichMessage parent for {messages[0].id}")
        plan = quote_fallback.fallback_plan(
            messages, plan, classified, reason="missing_parent"
        )
    elif classified.kind == "foreign-peer":
        reachable, entity = await _probe_reachable(ctx, classified.peer)
        if is_rich:
            if not reachable or entity is None or classified.parent_id is None:
                raise PolicyError(
                    f"cannot preserve RichMessage {messages[0].id} foreign reply"
                )
            await _check_rich_foreign_target(
                ctx, entity, classified.parent_id, messages[0].id
            )
            try:
                reply_to = await _foreign_native(classified, leg, ctx)
            except ValueError as exc:
                raise PolicyError(
                    f"cannot preserve RichMessage {messages[0].id} foreign reply"
                ) from exc
            if reply_to is None:
                raise PolicyError(
                    f"cannot preserve RichMessage {messages[0].id} foreign reply"
                )
            plan = transport.as_reuploaded(replace(plan, reply_to=reply_to))
        elif reachable:
            target_available = True
            if (
                entity is not None
                and classified.parent_id is not None
                and _has_preview_media(messages)
            ):
                status = await _probe_foreign_target(
                    ctx, classified.peer, entity, classified.parent_id
                )
                target_available = status != "unavailable"
            if target_available:
                try:
                    reply_to = await _foreign_native(classified, leg, ctx)
                except ValueError:
                    reply_to = None
            else:
                reply_to = None
            if reply_to is not None:
                plan = transport.as_reuploaded(replace(plan, reply_to=reply_to))
            else:
                plan = await _unreachable_fallback(
                    messages,
                    plan,
                    classified,
                    ctx,
                    entity=entity,
                    placement=_posts_thread_placement(classified, leg),
                )
        else:
            plan = await _unreachable_fallback(
                messages,
                plan,
                classified,
                ctx,
                placement=_posts_thread_placement(classified, leg),
            )

    return await _place_thread(messages, plan, leg, ctx)


def degrade_to_fallback(
    messages,
    plan: transport.TransportPlan,
    leg: AnyLeg,
    source,
    ctx: ResolveContext,
    *,
    cache_peer_unreachable: bool = True,
) -> transport.TransportPlan:
    """A reachable foreign send that Telegram rejected → rendered fallback."""
    classified = replies.target(messages, leg, source)
    if classified is None or classified.kind != "foreign-peer":
        return plan
    key = attribution.peer_key(classified.peer)
    if cache_peer_unreachable:
        ctx.peer_reachable[key] = False
    elif (
        classified.parent_id is not None
        and ctx.peer_targets.get((key, classified.parent_id)) != "protected"
    ):
        ctx.peer_targets[(key, classified.parent_id)] = "unavailable"
    entity = ctx.peer_entities.get(key)
    return quote_fallback.fallback_plan(
        messages,
        plan,
        classified,
        reason="rejected",
        entity=entity,
        placement=_degraded_placement(plan, classified, leg),
    )


def _degraded_placement(
    plan, classified: replies.Classification, leg: AnyLeg
) -> int | None:
    """Keep the thread the rejected send had already resolved.

    ``_place_thread`` walks source anchor -> post -> destination anchor, and a
    discussion top is itself an auto-forward anchor that never enters the leg's
    map — so ``dest_for`` alone cannot recover the placement it found.
    """
    resolved_top = getattr(plan.reply_to, "top_msg_id", None)
    if resolved_top is not None:
        return resolved_top
    if classified.top_id is not None:
        return leg.dest_for_raw(classified.top_id)
    return None


def foreign_quote_reply(plan) -> bool:
    reply_to = plan.reply_to
    return (
        isinstance(reply_to, types.InputReplyToMessage)
        and reply_to.reply_to_peer_id is not None
    )


def _foreign_preview_protected(header, ctx: ResolveContext | None) -> bool:
    if ctx is None or header.reply_to_peer_id is None:
        return False
    key = attribution.peer_key(header.reply_to_peer_id)
    entity = ctx.peer_entities.get(key)
    if getattr(entity, "noforwards", False):
        return True
    if header.reply_to_msg_id is not None:
        return ctx.peer_targets.get((key, header.reply_to_msg_id)) == "protected"
    return False


def _can_forward_preview(
    messages, plan, leg, source, ctx: ResolveContext | None = None
):
    if (
        len(messages) != 1
        or leg.kind != "posts"
        or not plan.quote_flattened
        or plan.reply_to is not None
    ):
        return False
    item = messages[0]
    header = getattr(item, "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return False
    if _foreign_preview_protected(header, ctx):
        return False
    preview = header.reply_media
    media = getattr(item, "media", None)
    return (
        plan.quote_flattened.get("reason")
        in {"missing_parent", "unreachable", "rejected"}
        and not getattr(source, "noforwards", False)
        and not getattr(item, "noforwards", False)
        and not getattr(item, "rich_message", None)
        and not getattr(item, "grouped_id", None)
        and (
            media is None
            or isinstance(media, (types.MessageMediaPhoto, types.MessageMediaDocument))
        )
        and not getattr(media, "ttl_seconds", None)
        and not getattr(media, "live_photo", False)
        and (
            not getattr(header, "forum_topic", False)
            or (
                leg.destination_kind == "forum"
                and header.reply_to_peer_id is None
                and header.reply_to_msg_id is not None
            )
        )
        and not getattr(header, "reply_to_top_id", None)
        and not getattr(preview, "ttl_seconds", None)
        and (
            isinstance(getattr(preview, "photo", None), types.Photo)
            or isinstance(getattr(preview, "document", None), types.Document)
        )
    )


async def _send_preview(send, plan):
    native = replace(
        plan,
        mode="forwarded",
        needs_author=False,
        reply_flattened=False,
        quote_flattened=None,
        body_prefix=None,
        body_prefix_entities=(),
        preview_forward=True,
    )
    try:
        return await send(native)
    except transport.PreviewRefused:
        return await send(
            replace(
                plan,
                quote_flattened={**plan.quote_flattened, "reason": "preview_refused"},
            )
        )


async def send_with_degrade(send, messages, plan, leg: AnyLeg, source, ctx):
    """Retry once with fallback when a native foreign quote is rejected."""
    if _can_forward_preview(messages, plan, leg, source, ctx):
        return await _send_preview(send, plan)
    is_rich = _has_rich_message(messages)
    try:
        return await send(plan)
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as error:
        if isinstance(error, telethon_errors.BadRequestError):
            stripped = quote_fallback.drop_stale_quote(messages, plan, error)
            if stripped is not None:
                if is_rich:
                    raise PolicyError(
                        f"cannot preserve RichMessage {messages[0].id} reply quote"
                    ) from error
                return await send(stripped)
        peer_refused = isinstance(error, FOREIGN_PEER_SEND_ERRORS)
        message_refused = not peer_refused and is_foreign_message_refusal(error)
        if not (peer_refused or message_refused) or not foreign_quote_reply(plan):
            raise
        if is_rich:
            raise PolicyError(
                f"cannot preserve RichMessage {messages[0].id} foreign reply"
            ) from error
        degraded = degrade_to_fallback(
            messages,
            plan,
            leg,
            source,
            ctx,
            cache_peer_unreachable=peer_refused,
        )
        if degraded is plan:
            raise
        if _can_forward_preview(messages, degraded, leg, source, ctx):
            return await _send_preview(send, degraded)
        return await send(degraded)
