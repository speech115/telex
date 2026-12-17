"""Phase 2 of clone sync: copy a source discussion group into the clone's own.

Anchors are Telegram's auto-forwards of channel posts into the linked group.
They already exist on both sides, so they are never copied — they are only read,
as the source-anchor -> source-post map that lets a comment find the destination
thread it belongs to.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any, cast

from telethon import errors as telethon_errors
from telethon.tl import types

from tgcli import pace, trace
from tgcli.clone import batching, discussion, journal, legs, replies, state
from tgcli.clone.ids import SourceCommentId, SourcePostId
from tgcli.clone.state import Comments
from tgcli.errors import PolicyError
from tgcli.tg_errors import NOT_REFUSALS, unless_refused


def _anchor_posts(
    messages, source_channel_id
) -> dict[SourceCommentId, SourcePostId] | None:
    """Anchor id -> source post id for a batch of Telegram's own auto-forwards,
    or None when the batch is real content. A channel album auto-forwards as an
    album, so an anchor batch can carry several messages."""
    found = {
        SourceCommentId(message.id): discussion.autoforward_post_id(
            message, source_channel_id
        )
        for message in messages
    }
    if all(post_id is None for post_id in found.values()):
        return None
    if any(post_id is None for post_id in found.values()):
        raise PolicyError("clone discussion anchor album is incomplete")
    return cast(dict[SourceCommentId, SourcePostId], found)


_SKIPS_PER_SAVE = 50


class _Stop(Enum):
    DONE = "done"
    LIMITED = "limited"
    UNREADABLE = "unreadable"


def _degrade(clone_state) -> None:
    clone_state.require_empty_discussion()
    clone_state.comments = Comments.UNAVAILABLE
    state.save(clone_state)


async def sync_phase(
    tg,
    clone_state,
    source_channel,
    destination,
    copy_batch,
    counters,
    limited,
    resolve_ctx,
    *,
    posts_exhausted: bool = False,
    flush=None,
    through: int | None = None,
    progress=None,
) -> bool:
    """Copy the source discussion group into the clone's. Parent posts that
    this phase needs must already be mapped, or a cross-leg comment whose
    parent sits beyond the posts cursor defers instead of
    flattening — unless the posts leg is already exhausted, in which case
    that parent is permanently gone and flattens. Returns True when the
    --limit stop landed inside this phase."""
    leg = legs.discussion(clone_state)
    source_group = getattr(resolve_ctx, "source_group", None)
    if source_group is None:
        source_group, refusal = await unless_refused(
            tg.get_entity(types.PeerChannel(clone_state.discussion_source_peer_id))
        )
        if refusal is not None:
            _degrade(clone_state)
            return False
    group = getattr(resolve_ctx, "destination_group", None)
    if group is None:
        group = await discussion.destination_group(
            tg, clone_state.discussion_destination_peer_id
        )
        resolve_ctx.destination_group = group
    tail = await journal.guard_tail(
        tg,
        group,
        leg,
        clone_state.max_discussion_destination_id(),
        "discussion destination",
        lambda item: (
            getattr(item, "action", None) is not None
            or discussion.autoforward_post_id(item, destination.id) is not None
        ),
        source=source_group,
    )
    if (anchor_cache := getattr(resolve_ctx, "anchor_cache", None)) is not None:
        discussion.index_anchors(tail, destination.id, anchor_cache)
    resolve_ctx.source_group = source_group
    resolve_ctx.source_channel_id = source_channel.id
    resolve_ctx.destination = destination
    phase = _Phase(
        clone_state,
        leg,
        source_group,
        group,
        source_channel.id,
        posts_exhausted,
        flush,
        progress=progress,
    )
    stop = await phase.copy(
        tg.iter_messages(
            source_group, min_id=leg.cursor, reverse=True, wait_time=pace.PAGE_WAIT_S
        ),
        copy_batch,
        counters,
        limited,
        resolve_ctx,
        through,
    )
    await phase.flush_and_save()
    if stop is _Stop.UNREADABLE:
        _degrade(clone_state)
    return stop is _Stop.LIMITED


@dataclass
class _Phase:
    """One read of the source group, and the cursor moves made only by skips,
    saved every ``_SKIPS_PER_SAVE`` of them."""

    clone_state: Any
    leg: legs.DiscussionLeg
    source_group: Any
    group: Any
    source_channel_id: int
    posts_exhausted: bool
    flush: Any
    progress: Any = None
    unsaved_skips: int = 0

    async def flush_buffered(self) -> None:
        if self.flush is not None:
            await self.flush()

    async def flush_and_save(self) -> None:
        await self.flush_buffered()
        if self.unsaved_skips:
            state.save(self.clone_state)
            self.unsaved_skips = 0

    def skipped_to(self, cursor: int) -> None:
        self.leg.cursor = cursor
        self.unsaved_skips += 1
        if self.unsaved_skips >= _SKIPS_PER_SAVE:
            state.save(self.clone_state)
            self.unsaved_skips = 0

    async def copy(self, messages, copy_batch, counters, limited, resolve_ctx, through):
        """Copy until the stream ends or a stop: --limit, the wall clock, a
        read refusal, or an anchor or comment that waits on the posts leg."""
        events = aiter(batching.plan(messages))
        while True:
            try:
                with trace.clone_stage("history"):
                    event = await anext(events)
            except StopAsyncIteration:
                return _Stop.DONE
            except NOT_REFUSALS:
                raise
            except (ValueError, telethon_errors.RPCError):
                return _Stop.UNREADABLE
            if limited():
                return _Stop.LIMITED
            if pace.exhausted():
                return _Stop.DONE
            if isinstance(event, batching.ServiceSkip):
                await self.flush_buffered()
                counters["skipped_service"] += 1
                self.skipped_to(event.message_id)
                if self.progress is not None:
                    self.progress.skip(1, stage_name="discussion")
            elif (
                posts := _anchor_posts(event.messages, self.source_channel_id)
            ) is not None:
                await self.flush_buffered()
                if not self.posts_exhausted and any(
                    post_id > self.clone_state.cursor for post_id in posts.values()
                ):
                    return _Stop.DONE
                resolve_ctx.anchors.update(posts)
                counters["skipped_autoforward"] += len(posts)
                self.skipped_to(event.messages[-1].id)
                if self.progress is not None:
                    self.progress.skip(len(posts), stage_name="discussion")
            else:
                classified = replies.target(
                    event.messages,
                    self.leg,
                    self.source_group,
                    posts_cursor=self.clone_state.cursor,
                    posts_exhausted=self.posts_exhausted,
                )
                if classified is not None and classified.kind == "deferred":
                    return _Stop.DONE
                self.unsaved_skips = 0
                await copy_batch(
                    event.messages, self.leg, self.source_group, self.group
                )
            if through is not None:
                last = (
                    event.message_id
                    if isinstance(event, batching.ServiceSkip)
                    else event.messages[-1].id
                )
                if last >= through:
                    return _Stop.DONE
