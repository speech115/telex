"""`clone sync`: copy new source posts and comments into the destination.

The run behind `tg clone sync`: it checks the recorded
destination, schedules posts and comments, carries pins
over and lists the roster, then reports the sync document. A run with nothing
new finishes early, and one that ends in a FloodWait
it cannot ride out remembers it in the clone, so the next run asks nothing of
Telegram until it has passed.

Invariants (tests: test_clone_sync_faults' CloneSyncFaultMachine):

- L1. A batch's cursor and map rows land in one SQLite transaction after
  Telegram confirmed every message; the cursor never passes an unmapped copy.
- L2. A copy Telegram made but telex did not record (a crash between send and
  save) is caught before the next copy. Each send first saves its leg's send
  intent; ``journal.guard_tail`` maps a tail that is exactly the copies the
  intent names, and refuses any other destination message above the highest
  mapped id (exit 2, manual repair). A split caption's rest is recorded, so it
  counts as mapped.
- L3. The reupload cache is cleared only after the batch's mapping is saved,
  so a crash resumes the download.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import types

from telex import pace, trace, transfer
from telex.clone import (
    batching,
    cdc,
    comments,
    fidelity,
    idle,
    init_peers,
    journal,
    legs,
    links,
    lookup,
    pin,
    progress as clone_progress,
    quotes,
    replies,
    resolve,
    reupload,
    roster,
    send as clone_send,
    state,
    topics,
    transport,
)
from telex.clone.state import Comments
from telex.errors import PartialFailure, PolicyError, RateLimitError, TelexError
from telex.output import note
from telex.tg_errors import FLOOD_ERRORS, RUN_ABORTING_ERRORS, TRANSIENT_ERRORS

_SKIPS_PER_SAVE = 50
_TRANSPORTS = ("forwarded", "reuploaded", "snapshots")
_COUNTERS = (
    "topics_created",
    "topics_edited",
    "skipped_service",
    "skipped_autoforward",
    "edits_replied",
    "polls_updated",
    "deleted_mirrored",
)
_CDC_COUNTERS = {"edit": "edits_replied", "poll": "polls_updated"}
_ADDITIVE_COUNTS = ("copied", *_TRANSPORTS, *_COUNTERS, "reply_flattened")
_ADDITIVE_LISTS = (
    "skipped_unsupported",
    "quote_flattened",
    "markup_dropped",
    "poll_votes",
)


def _empty_copy() -> dict[str, Any]:
    return {
        **dict.fromkeys(_ADDITIVE_COUNTS, 0),
        "skipped_unsupported": [],
        "quote_flattened": [],
        "markup_dropped": [],
        "poll_votes": [],
        "profile_synced": False,
    }


@dataclass
class FloodCarry:
    """Counters, degradations, and progress carried across flood-resume attempts."""

    copy: dict[str, Any] = field(default_factory=_empty_copy)
    has_work: bool = False
    attempt_progress: bool = False


_flood_carry: ContextVar[FloodCarry | None] = ContextVar(
    "telex_clone_flood_carry", default=None
)


@contextmanager
def flood_carry():
    """Scope a FloodCarry accumulator for one `--resume-on-flood` invocation."""
    carry = FloodCarry()
    changes = clone_progress.confirmed_changes.set(set())
    token = _flood_carry.set(carry)
    try:
        yield carry
    finally:
        clone_progress.confirmed_changes.reset(changes)
        _flood_carry.reset(token)


def _state_progress(clone_state: state.CloneState) -> tuple[Any, ...]:
    return (
        clone_state.cursor,
        clone_state.discussion_cursor,
        len(clone_state.id_map),
        len(clone_state.discussion_id_map),
        len(clone_state.topic_map),
        len(clone_state.edit_map),
        len(clone_state.discussion_edit_map),
        clone_state.source_pts,
        clone_state.discussion_pts,
        clone_state.pinned_dest_id,
        clone_state.pin_occupied,
        clone_state.comments,
    )


def _durable_poll_votes(
    poll_votes: list[dict], saved: state.CloneState | None
) -> list[dict]:
    if saved is None or not poll_votes:
        return []
    return [
        item
        for item in poll_votes
        if (msg_id := item.get("message_id")) is None
        or msg_id in saved.id_map
        or msg_id in saved.discussion_id_map
    ]


def _copy_has_work(copy: dict[str, Any]) -> bool:
    return (
        any(copy[key] for key in _ADDITIVE_COUNTS)
        or any(copy[key] for key in _ADDITIVE_LISTS)
        or bool(copy["profile_synced"])
    )


def _accumulate_copy(target: dict[str, Any], addition: dict[str, Any]) -> None:
    for key in _ADDITIVE_COUNTS:
        target[key] += addition[key]
    for key in _ADDITIVE_LISTS:
        target[key].extend(addition[key])
    target["profile_synced"] = bool(
        target["profile_synced"] or addition["profile_synced"]
    )


def merge_flood_carry(carry: FloodCarry, data: dict[str, Any]) -> dict[str, Any]:
    """Merge carried pre-flood counters and degradations into a sync document."""
    if not carry.has_work:
        return data
    sync_doc = data.get("sync")
    if not isinstance(sync_doc, dict):
        return data
    for key in _ADDITIVE_COUNTS:
        sync_doc[key] = carry.copy[key] + sync_doc.get(key, 0)
    for key in _ADDITIVE_LISTS:
        sync_doc[key] = [*carry.copy[key], *sync_doc.get(key, ())]
    sync_doc["profile_synced"] = bool(
        carry.copy["profile_synced"] or sync_doc.get("profile_synced", False)
    )
    if sync_doc.get("up_to_date"):
        sync_doc["up_to_date"] = False
    return data


def quote_fallback_failure(data: dict[str, Any], count: int) -> PartialFailure:
    return PartialFailure(
        f"clone sync finished with {count} quote fallback(s)",
        data,
        cause=PolicyError("clone planted quote fallback(s)"),
    )


def finalize_flood_carry(carry: FloodCarry, data: dict[str, Any]) -> dict[str, Any]:
    """Merge carried flood state and raise PartialFailure if any quote degraded."""
    merge_flood_carry(carry, data)
    sync_doc = data.get("sync")
    if isinstance(sync_doc, dict):
        quote_flattened = sync_doc.get("quote_flattened") or ()
        if quote_flattened:
            raise quote_fallback_failure(data, len(quote_flattened))
    return data


def _record_flood_carry(run: _Run, before_disk: tuple[Any, ...]) -> None:
    carry = _flood_carry.get()
    if carry is None:
        return
    saved = state.load(run.clone_state.clone_id)
    after_disk = _state_progress(saved) if saved is not None else before_disk
    counters = dict(run.counters)
    if run._comments_unsaved_baseline is not None and saved is not None:
        disc_before, svc_before, af_before = run._comments_unsaved_baseline
        if saved.discussion_cursor == disc_before:
            counters["skipped_service"] = svc_before
            counters["skipped_autoforward"] = af_before
    unsaved_skips = run._unsaved_skips + (
        run._pending.skipped_service if run._pending is not None else 0
    )
    counters["skipped_service"] = max(0, counters["skipped_service"] - unsaved_skips)
    profile_synced = bool(
        run.profile_synced or (run.presentation and run.presentation[1])
    )
    partial = {
        "copied": run.copied,
        "skipped_unsupported": list(run.skipped_unsupported),
        **run.transport_counts,
        **counters,
        "profile_synced": profile_synced,
        "reply_flattened": run.reply_flattened,
        "quote_flattened": list(run.quote_flattened),
        "markup_dropped": list(run.markup_dropped),
        "poll_votes": _durable_poll_votes(run.send.poll_votes, saved),
    }
    _accumulate_copy(carry.copy, partial)
    made_work = (
        _copy_has_work(partial)
        or len(clone_progress.confirmed_changes.get() or ()) > run.initial_changes
    )
    if made_work:
        carry.has_work = True
    if made_work or after_disk != before_disk:
        carry.attempt_progress = True


@dataclass
class _ForwardChunk:
    """Consecutive compatible forwarded batches waiting to go in one RPC."""

    leg: legs.AnyLeg
    source: Any
    dest: Any
    drop_author: bool
    silent: bool
    topic_dest: int | None
    batches: list[tuple[list[Any], transport.TransportPlan]] = field(
        default_factory=list
    )
    messages: list[Any] = field(default_factory=list)
    message_ids: set[int] = field(default_factory=set)
    cursor_end: int = 0
    skipped_service: int = 0

    def accepts(
        self,
        leg: legs.AnyLeg,
        drop_author: bool,
        silent: bool,
        topic_dest: int | None,
        count: int,
        *,
        max_batch: int = clone_send.FORWARD_BATCH_MAX,
    ) -> bool:
        return (
            self.leg.kind == leg.kind
            and self.drop_author == drop_author
            and self.silent == silent
            and clone_send.top_msg_id(self.topic_dest)
            == clone_send.top_msg_id(topic_dest)
            and len(self.messages) + count <= max_batch
        )

    def append(self, messages: list[Any], plan: transport.TransportPlan) -> None:
        self.batches.append((messages, plan))
        self.messages.extend(messages)
        self.message_ids.update(message.id for message in messages)
        self.cursor_end = max(self.cursor_end, messages[-1].id)


def _coalescable(plan: transport.TransportPlan) -> bool:
    return (
        plan.mode == "forwarded"
        and not plan.snapshot_fallback
        and plan.reply_to is None
        and plan.body_prefix is None
        and plan.quote_flattened is None
    )


def _references_buffered(messages, buffered_ids: set[int]) -> bool:
    header = getattr(messages[0], "reply_to", None)
    return not buffered_ids.isdisjoint(
        (
            getattr(header, "reply_to_msg_id", None),
            getattr(header, "reply_to_top_id", None),
        )
    )


async def sync_text(
    tg,
    source: str,
    account_alias: str,
    *,
    limit: int | None = None,
    known: dict[int, int] | None = None,
    posts_first: bool = False,
    pins: bool = False,
    mirror_deletes: bool = False,
    pending_edits: list[Any] | None = None,
) -> dict:
    me_id = await idle.account_id(tg)
    peer = await idle.source_peer(tg, source, me_id)
    resolved = None
    if peer is None:
        resolved = await resolve.resolve_source(tg, source, account_user_id=me_id)
        slot = state.clone_id(me_id, resolved[0].id, resolved[1])
    else:
        slot = idle.slot_id(peer, me_id)
    with state.slot_lock(slot):
        try:
            preloaded: state.CloneState | None = None
            if peer is not None:
                carry = _flood_carry.get()
                done, preloaded = await _finish_if_idle(
                    tg,
                    slot,
                    peer,
                    known,
                    force=bool(
                        posts_first
                        or pins
                        or pending_edits
                        or mirror_deletes
                        or (carry is not None and carry.has_work)
                    ),
                )
                if done is not None:
                    return done
            if resolved is None:
                resolved = await resolve.resolve_source(
                    tg, source, account_user_id=me_id
                )
            me = await tg.get_me()
            source_entity, source_kind, _ = resolved
            return await _sync_slot(
                tg,
                source,
                account_alias,
                me,
                source_entity,
                source_kind,
                limit=limit,
                preloaded=preloaded,
                posts_first=posts_first,
                pins=pins,
                mirror_deletes=mirror_deletes,
                pending_edits=pending_edits,
            )
        except FLOOD_ERRORS as flood:
            _remember_flood(slot, flood.seconds)
            raise


async def _finish_if_idle(
    tg, slot: str, peer, known: dict[int, int] | None = None, *, force: bool = False
) -> tuple[dict | None, state.CloneState | None]:
    held: state.CloneMeta | None = (
        state.load_meta(slot) if known is not None else state.load(slot)
    )
    if held is None:
        return None, None
    _refuse_during_flood(held)
    if force or not await idle.up_to_date(tg, held, peer, known):
        return None, held if isinstance(held, state.CloneState) else None
    idle.finish(held)
    return _idle_document(held), None


async def sync_all(
    tg,
    account_alias: str,
    *,
    limit: int | None = None,
    posts_first: bool = False,
    pins: bool = False,
    mirror_deletes: bool = False,
) -> dict:
    """`clone sync --all`: every clone of this account, one after another, in
    this one session.

    A FloodWait is the account's, not one clone's: while any clone of the
    account remembers one, the run asks Telegram nothing, and a flood mid-run
    stops it there, the clones after it left for the next run. A clone that
    refuses on its own (a tail needing repair, a destination gone) is reported
    and the run goes on to the next one. Newest ids for the idle check come
    from one GetPeerDialogs per 100 peers instead of a history read per peer.
    """
    me_id = await idle.account_id(tg)
    clones = sorted(
        (found for found in lookup.loaded_meta() if found.account_user_id == me_id),
        key=lambda found: found.clone_id,
    )
    waits = [left for found in clones if (left := found.flood_left()) is not None]
    if waits:
        raise RateLimitError(
            f"a clone of this account is rate limited for {max(waits)}s; "
            "no request was sent",
            retry_after=max(waits),
        )
    peers = []
    for found in clones:
        if (
            peer := await idle.source_peer(tg, lookup.source_ref(found), me_id)
        ) is not None:
            peers.append(peer)
        if (group := await idle.discussion_peer(tg, found)) is not None:
            peers.append(group)
    known = await idle.newest_ids(tg, peers)
    results: list[dict] = []
    failure: TelexError | None = None
    for index, found in enumerate(clones):
        source = lookup.source_ref(found)
        entry: dict = {
            "id": found.clone_id,
            "source": source,
            "title": found.source_title,
        }
        try:
            entry.update(
                await sync_text(
                    tg,
                    source,
                    account_alias,
                    limit=limit,
                    known=known,
                    posts_first=posts_first,
                    pins=pins,
                    mirror_deletes=mirror_deletes,
                )
            )
        except (*FLOOD_ERRORS, RateLimitError) as flood:
            seconds = int(
                getattr(flood, "seconds", None)
                or getattr(flood, "details", {}).get("retry_after")
                or 0
            )
            entry["error"] = {"code": "RATE_LIMIT", "retry_after": seconds}
            results.append(entry)
            data = {
                "clones": results,
                "deferred": [lookup.source_ref(rest) for rest in clones[index + 1 :]],
            }
            raise PartialFailure(
                f"clone sync --all stopped at {source}: rate limited for {seconds}s",
                data,
                cause=RateLimitError(
                    f"clone {source} is rate limited for {seconds}s",
                    retry_after=seconds,
                ),
            ) from flood
        except TelexError as refusal:
            entry["error"] = {"code": refusal.code, "message": str(refusal)}
            failure = failure or refusal
        results.append(entry)
    data = {"clones": results, "deferred": []}
    if failure is not None:
        raise PartialFailure(
            "clone sync --all: a clone refused; see its error", data, cause=failure
        )
    return data


def _refuse_during_flood(clone_state: state.CloneMeta) -> None:
    left = clone_state.flood_left()
    if left is not None:
        raise RateLimitError(
            f"clone is rate limited for {left}s; no request was sent", retry_after=left
        )


def _remember_flood(slot: str, seconds: int) -> None:
    """Record a flood this run could not ride out. The state is read afresh:
    what the run held in memory but never saved stays unsaved, as before."""
    clone_state = state.load(slot)
    if clone_state is not None:
        clone_state.remember_flood(seconds)
        state.save(clone_state)


async def _sync_slot(
    tg,
    source,
    account_alias,
    me,
    source_entity,
    source_kind,
    *,
    limit,
    preloaded: state.CloneState | None = None,
    posts_first: bool = False,
    pins: bool = False,
    mirror_deletes: bool = False,
    pending_edits: list[Any] | None = None,
) -> dict:
    """One clone's run, in phases: check the recorded destination, copy the
    posts and comments legs, apply CDC mutations/edits, carry pins and profile
    drift, list the roster and report."""
    clone_state, destination, warned_unstarted = await _open_slot(
        tg, source, me, source_entity, source_kind, preloaded=preloaded
    )
    before_disk = _state_progress(clone_state)
    with state.writing(clone_state.clone_id):
        async with transfer.transfer_pool(tg):
            run = _Run(
                tg,
                clone_state,
                destination,
                source_entity,
                account_alias,
                me,
                limit,
                posts_first=posts_first,
                pins=pins,
                mirror_deletes=mirror_deletes,
                pending_edits=pending_edits,
            )
            try:
                try:
                    if not pace.exhausted():
                        await cdc.recover_pending_edit_rest(
                            run.send,
                            run.destination,
                            run.posts_leg,
                            run.source_entity,
                            pending_edits=run.pending_edits,
                        )
                    await run.copy_legs()
                except pace.CapReached as paused:
                    run.progress.finish_active("paused")
                    note(str(paused))
                with trace.clone_stage("finish"):
                    return await _finish(run, warned_unstarted)
            except FLOOD_ERRORS:
                _record_flood_carry(run, before_disk)
                raise


@trace.timed_clone_stage("open")
async def _open_slot(
    tg,
    source,
    me,
    source_entity,
    source_kind,
    *,
    preloaded: state.CloneState | None = None,
):
    """Load the clone and check its destination before any copy: refused
    during a remembered flood, on a changed source or destination kind, an
    unlinked discussion group, or an unexpected destination tail."""
    slot = state.resolve_slot(me.id, source_entity.id, source_kind)
    clone_state = (
        preloaded
        if preloaded is not None and preloaded.clone_id == slot
        else state.load(slot)
    )
    if clone_state is None or clone_state.destination_peer_id is None:
        raise PolicyError("clone is not initialized; run clone init first")
    _refuse_during_flood(clone_state)
    if clone_state.source_kind != source_kind:
        raise PolicyError("clone source kind no longer matches initialized state")
    if clone_state.comments == Comments.ENABLED and not clone_state.discussion_linked:
        raise PolicyError(
            "clone discussion group is not linked yet; finish the clone with: "
            f"tg clone init {source}"
        )
    warned_unstarted = clone_progress.comments_unstarted(clone_state)
    destination = await resolve.resolve_destination(tg, clone_state.destination_peer_id)
    resolve.record_destination_name(clone_state, destination)
    state.save(clone_state)
    forum = clone_state.destination_kind == "forum"
    valid_destination = (
        (
            topics.is_forum_destination(destination)
            and getattr(destination, "forum", False)
        )
        if forum
        else init_peers.is_private_owned_broadcast(destination)
    )
    if not valid_destination:
        kind_name = "forum megagroup" if forum else "broadcast channel"
        raise PolicyError(f"clone destination is not a private owned {kind_name}")
    await journal.guard_tail(
        tg,
        destination,
        legs.posts(clone_state),
        clone_state.max_destination_id(),
        "destination",
        lambda item: (
            getattr(item, "action", None) is not None
            and not (
                isinstance(item.action, types.MessageActionTopicCreate)
                and item.id not in clone_state.topic_map.values()
            )
        ),
        source=source_entity,
    )
    return clone_state, destination, warned_unstarted


class _Run:
    """The copy phase of one clone's run and what it counts for the report."""

    def __init__(
        self,
        tg,
        clone_state,
        destination,
        source_entity,
        account_alias,
        me,
        limit,
        *,
        posts_first: bool = False,
        pins: bool = False,
        mirror_deletes: bool = False,
        pending_edits: list[Any] | None = None,
    ):
        self.tg = tg
        self.clone_state = clone_state
        self.destination = destination
        self.source_entity = source_entity
        self.account_alias = account_alias
        self.initial_changes = len(clone_progress.confirmed_changes.get() or ())
        self.limit = limit
        self.posts_first = posts_first
        self.pins = pins
        self.mirror_deletes = mirror_deletes
        self.pending_edits = list(pending_edits or ())
        self.forum = clone_state.destination_kind == "forum"
        self.copied = 0
        self.copied_batches = 0
        self.skipped_unsupported: list[dict] = []
        self.transport_counts = dict.fromkeys(_TRANSPORTS, 0)
        self.counters = dict.fromkeys(_COUNTERS, 0)
        self.profile_changed = False
        self.profile_synced = False
        self.pending_comments: set[int] = set()
        self.presentation: tuple[dict | None, bool] | None = None
        self.reply_flattened = 0
        self.quote_flattened: list[dict] = []
        self.markup_dropped: list[dict] = []
        self.more = False
        self.posts_leg = legs.posts(clone_state)
        self.resolve_ctx = quotes.ResolveContext(
            tg=tg, mutate=tg, destination=destination
        )
        self._initial_posts_cursor = clone_state.cursor
        self._initial_discussion_cursor = clone_state.discussion_cursor
        self.progress = clone_progress.SyncProgress(
            source_entity.id, copied=len(clone_state.id_map)
        )
        self.send = clone_send.SendRun(
            tg=tg,
            clone_state=clone_state,
            account_alias=account_alias,
            me=me,
            paces=clone_send.RunPace(account_alias=account_alias),
            progress=self.progress,
        )
        self._forward_batch_max = min(
            clone_send.FORWARD_BATCH_MAX,
            self.send.capabilities.forwarded_count_max,
        )
        self._unsaved_skips = 0
        self._comments_unsaved_baseline: tuple[int, int, int] | None = None
        self.posts_exhausted = False
        self.waiting_for_comment: int | None = None
        self.comments_stalled = clone_state.comments != Comments.ENABLED
        self.release_waiting = False
        self._pending: _ForwardChunk | None = None

    def _buffered_batches(self) -> int:
        return len(self._pending.batches) if self._pending is not None else 0

    def limit_reached(self, *, reserve: int = 0) -> bool:
        return (
            self.limit is not None
            and self.copied_batches + self._buffered_batches() + reserve >= self.limit
        )

    @trace.timed_clone_stage("flush")
    async def flush_forwards(self) -> None:
        """Send any buffered forwarded batches in one ``ForwardMessagesRequest``.

        When ``--max-runtime`` has already expired, raises CapReached
        before issuing a late RPC so the next run picks them up cleanly.
        If Telegram rejects a coalesced multi-batch with a non-transient
        ``RPCError``, falls back to sending each logical batch on its own.
        """
        chunk = self._pending
        self._pending = None
        if chunk is None:
            return
        if chunk.skipped_service:
            self._unsaved_skips += chunk.skipped_service
        if pace.exhausted():
            raise pace.CapReached("clone paused before flushing forwards")
        if len(chunk.batches) == 1:
            sub_messages, sub_plan = chunk.batches[0]
            await self._send_one(
                sub_messages,
                sub_plan,
                chunk.leg,
                chunk.source,
                chunk.dest,
                topic_dest=chunk.topic_dest,
                cursor_end=chunk.cursor_end,
            )
            return
        coalesced_plan = transport.TransportPlan(
            mode="forwarded",
            reply_to=None,
            reply_flattened=False,
            needs_author=False,
        )
        try:
            batch_copied, mode, _flattened, _quote = await clone_send.forward_batch(
                self.send,
                chunk.source,
                chunk.dest,
                chunk.leg,
                chunk.messages,
                coalesced_plan,
                topic_dest=chunk.topic_dest,
                cursor_end=chunk.cursor_end,
            )
        except (*RUN_ABORTING_ERRORS, *TRANSIENT_ERRORS):
            raise
        except telethon_errors.RPCError:
            journal.settle(self.clone_state, chunk.leg)
            state.save(self.clone_state)
            for index, (sub_messages, sub_plan) in enumerate(chunk.batches):
                if pace.exhausted():
                    raise pace.CapReached(
                        "clone paused during forward fallback"
                    ) from None
                await self._send_one(
                    sub_messages,
                    sub_plan,
                    chunk.leg,
                    chunk.source,
                    chunk.dest,
                    topic_dest=chunk.topic_dest,
                    cursor_end=chunk.cursor_end
                    if index == len(chunk.batches) - 1
                    else 0,
                )
            return
        if chunk.leg.kind == "posts":
            self._unsaved_skips = 0
        self.copied += batch_copied
        self.transport_counts[mode] += batch_copied
        self.reply_flattened += sum(
            int(sub_plan.reply_flattened) for _, sub_plan in chunk.batches
        )
        self.copied_batches += len(chunk.batches)
        self.progress.batch(batch_copied, mode)

    def _begin_posts_stage(self) -> None:
        self.progress.begin_stage(
            "posts",
            copied=len(self.clone_state.id_map),
            start_cursor=self._initial_posts_cursor,
            allow_eta=self.limit is None,
        )

    def _finish_posts_stage(self, status: str | None = None) -> None:
        if status is None:
            if self.more:
                status = "limited" if self.limit_reached() else "deferred"
            elif pace.exhausted():
                status = "paused"
            else:
                status = "done"
        self.progress.finish_stage("posts", status)

    def _begin_discussion_stage(self) -> None:
        self.progress.begin_stage(
            "discussion",
            copied=len(self.clone_state.discussion_id_map),
            start_cursor=self._initial_discussion_cursor,
            allow_eta=self.limit is None,
        )

    def _finish_discussion_stage(self, status: str | None = None) -> None:
        if status is None:
            if self.clone_state.comments != Comments.ENABLED:
                status = "unavailable"
            elif self.more:
                status = "limited"
            elif pace.exhausted():
                status = "paused"
            else:
                status = "done"
        self.progress.finish_stage("discussion", status)

    async def copy_legs(self) -> None:
        posts_first = self.posts_first or (
            self.limit is None and not self.clone_state.discussion_cursor
        )
        clone_state = self.clone_state
        if clone_state.comments != Comments.ENABLED:
            self._begin_posts_stage()
            with trace.clone_stage("posts"):
                await self.run_posts_window(None)
            self._finish_posts_stage()
            return
        while not self.more and not pace.exhausted():
            self._begin_posts_stage()
            self.waiting_for_comment = None
            with trace.clone_stage("posts"):
                ran = await self.run_posts_window(None if posts_first else legs.WINDOW)
            if self.more or pace.exhausted():
                self._finish_posts_stage()
                break
            self.posts_exhausted = (
                posts_first or ran < legs.WINDOW
            ) and self.waiting_for_comment is None
            if self.posts_exhausted:
                self._finish_posts_stage("done")
            else:
                self.progress.pause_stage("posts")
            if posts_first and self.posts_exhausted:
                note(
                    f"Posts copied: {len(clone_state.id_map)}. "
                    "Continuing with presentation and comments."
                )
            if self.posts_first and self.posts_exhausted:
                self.presentation = await _sync_presentation(self)
                if pace.exhausted():
                    break
            discussion_before = clone_state.discussion_cursor
            self._begin_discussion_stage()
            self._comments_unsaved_baseline = (
                discussion_before,
                self.counters["skipped_service"],
                self.counters["skipped_autoforward"],
            )
            with trace.clone_stage("comments"):
                self.more = await comments.sync_phase(
                    self.tg,
                    clone_state,
                    self.source_entity,
                    self.destination,
                    self.copy_batch,
                    self.counters,
                    self.limit_reached,
                    self.resolve_ctx,
                    posts_exhausted=self.posts_exhausted,
                    flush=self.flush_forwards,
                    through=self.waiting_for_comment if posts_first else None,
                    progress=self.progress,
                )
            self._comments_unsaved_baseline = None
            if self.posts_exhausted:
                self._finish_discussion_stage()
                break
            if clone_state.comments != Comments.ENABLED:
                self._finish_discussion_stage("unavailable")
                self.comments_stalled = True
                self._begin_posts_stage()
                await self.run_posts_window(None)
                self._finish_posts_stage()
                break
            if self.more or pace.exhausted():
                self._finish_discussion_stage()
                break
            self.progress.pause_stage("discussion")
            self.release_waiting = (
                self.waiting_for_comment is not None
                and clone_state.discussion_cursor == discussion_before
            )

    async def run_posts_window(self, max_batches: int | None) -> int:
        """Copy up to max_batches posts (None = exhaust). Sets more on --limit."""
        ran = 0
        stream = aiter(
            batching.plan(
                self.tg.iter_messages(
                    self.source_entity,
                    min_id=self.posts_leg.cursor,
                    reverse=True,
                    wait_time=pace.PAGE_WAIT_S,
                )
            )
        )
        async with self._prefetching() as prefetcher:
            with trace.clone_stage("history"):
                queued = await anext(stream, None)
            while queued is not None:
                event = queued
                if self.limit_reached():
                    self.more = True
                    break
                if pace.exhausted():
                    break
                if isinstance(event, batching.ServiceSkip):
                    await self._skip_service(event)
                    with trace.clone_stage("history"):
                        queued = await anext(stream, None)
                    continue
                if any(cdc.is_video_processing(item) for item in event.messages):
                    await self.flush_forwards()
                    self.more = True
                    note(
                        f"clone: deferring source message {event.messages[0].id} "
                        "while Telegram finishes video processing"
                    )
                    break
                if await self._waits_for_comment(event.messages):
                    break
                need_next = max_batches is None or (ran + 1) < max_batches
                with trace.clone_stage("history"):
                    queued = await anext(stream, None) if need_next else None
                if (
                    prefetcher is not None
                    and queued is not None
                    and isinstance(queued, batching.Batch)
                    and not self.limit_reached(reserve=1)
                    and not any(
                        fidelity.unsupported_kind(item) or cdc.is_video_processing(item)
                        for item in queued.messages
                    )
                ):
                    prefetcher.schedule(queued.messages)
                await self.copy_batch(
                    event.messages, self.posts_leg, self.source_entity, self.destination
                )
                ran += 1
                if max_batches is not None and ran >= max_batches:
                    break
            await self.flush_forwards()
            if self._unsaved_skips:
                self._save()
        return ran

    @asynccontextmanager
    async def _prefetching(self):
        """A media prefetcher for a protected source, which must reupload."""
        if not getattr(self.source_entity, "noforwards", False):
            yield None
            return
        prefetcher = reupload.MediaPrefetcher(
            self.tg,
            self.clone_state,
            self.source_entity,
            self.send.paces,
            self.progress,
        )
        self.send.prefetcher = prefetcher
        try:
            yield prefetcher
        finally:
            await prefetcher.close()
            self.send.prefetcher = None

    async def _waits_for_comment(self, messages) -> bool:
        """Whether this post replies to a comment not copied yet, so the posts
        window stops here and the comments leg runs first."""
        if self.release_waiting:
            self.release_waiting = False
            return False
        if self.comments_stalled:
            return False
        classified = replies.target(
            messages, self.posts_leg, self.source_entity, comments_stalled=False
        )
        if classified is None or classified.kind != "deferred":
            return False
        await self.flush_forwards()
        self.waiting_for_comment = classified.parent_id
        return True

    def _save(self) -> None:
        state.save(self.clone_state)
        self._unsaved_skips = 0

    async def _skip_service(self, event) -> None:
        clone_state = self.clone_state
        source_message = event.message
        match source_message.action:
            case types.MessageActionTopicCreate() as action if self.forum:
                await self.flush_forwards()
                if clone_state.topic_dest_for(source_message.id) is None:
                    await topics.create_topic(
                        self.tg,
                        self.destination,
                        clone_state,
                        source_message.id,
                        account_alias=self.account_alias,
                        title=action.title,
                        icon_color=getattr(action, "icon_color", None),
                        icon_emoji_id=getattr(action, "icon_emoji_id", None),
                        title_missing=getattr(action, "title_missing", None)
                        if self.posts_first
                        else None,
                    )
                    self.counters["topics_created"] += 1
                self.posts_leg.cursor = event.message_id
                self._save()
                self.progress.skip(1, stage_name="posts")
                return
            case types.MessageActionTopicEdit() as action if self.forum:
                await self.flush_forwards()
                edited = await topics.edit_topic(
                    self.tg,
                    self.destination,
                    clone_state,
                    topics.topic_id_of(source_message),
                    account_alias=self.account_alias,
                    title=getattr(action, "title", None),
                    icon_emoji_id=getattr(action, "icon_emoji_id", None),
                    closed=getattr(action, "closed", None),
                    hidden=getattr(action, "hidden", None),
                )
                if edited:
                    self.counters["topics_edited"] += 1
                self.posts_leg.cursor = event.message_id
                self._save()
                self.progress.skip(1, stage_name="posts")
                return
            case (
                types.MessageActionChatEditPhoto()
                | types.MessageActionChatDeletePhoto()
            ):
                self.profile_changed = True
        self.counters["skipped_service"] += 1
        self.progress.skip(1, stage_name="posts")
        if self._pending is not None and self._pending.leg.kind == "posts":
            self._pending.cursor_end = max(self._pending.cursor_end, event.message_id)
            self._pending.skipped_service += 1
            return
        self.posts_leg.cursor = event.message_id
        self._unsaved_skips += 1
        if self._unsaved_skips >= _SKIPS_PER_SAVE:
            self._save()

    async def copy_batch(self, messages, leg: legs.AnyLeg, source, dest) -> None:
        clone_state = self.clone_state
        tg = self.tg
        unsupported = [
            {"id": message.id, "kind": kind}
            for message in messages
            if (kind := fidelity.unsupported_kind(message)) is not None
        ]
        if unsupported:
            await self.flush_forwards()
            self.skipped_unsupported.extend(unsupported)
            leg.cursor = messages[-1].id
            state.save(clone_state)
            for item in unsupported:
                note(
                    f"warning: source message {item['id']} skipped unsupported "
                    f"{item['kind']}"
                )
            self.progress.skip(len(unsupported), stage_name=leg.kind)
            return
        if self._pending is not None and (
            self._pending.leg.kind != leg.kind
            or _references_buffered(messages, self._pending.message_ids)
        ):
            await self.flush_forwards()
        await self.progress.resolve_total(tg, source)
        with trace.clone_stage("plan"):
            plan = transport.decide(
                messages,
                leg,
                source,
                posts_cursor=clone_state.cursor,
                posts_exhausted=self.posts_exhausted,
            )
        if plan.mode == "deferred":
            await self.flush_forwards()
            return
        plan = await quotes.resolve(
            messages,
            plan,
            leg,
            source,
            self.resolve_ctx,
            posts_cursor=clone_state.cursor,
            posts_exhausted=self.posts_exhausted,
        )
        header = getattr(messages[0], "reply_to", None)
        if isinstance(header, types.MessageReplyStoryHeader):
            note(
                f"warning: clone message {messages[0].id} cannot retain reply "
                f"to story {header.story_id} in a different chat"
            )
        topic_dest = None
        if self.forum:
            topic_dest = await topics.ensure_topic(
                tg,
                source,
                dest,
                clone_state,
                topics.topic_id_of(messages[0]),
                self.counters,
                account_alias=self.account_alias,
            )
        if _coalescable(plan) and not fidelity.has_rich_message(messages):
            await self._buffer_forward(messages, plan, leg, source, dest, topic_dest)
            return
        await self.flush_forwards()
        await self._send_one(
            list(messages), plan, leg, source, dest, topic_dest=topic_dest
        )

    async def _buffer_forward(
        self, messages, plan, leg: legs.AnyLeg, source, dest, topic_dest
    ) -> None:
        """Add a plain forward to the pending chunk, flushing first if it does
        not fit and after if it is full; one batch past the cap goes alone."""
        drop_author = clone_send.drops_author(leg, messages)
        silent = clone_send.is_silent(messages)
        if self._pending is not None and not self._pending.accepts(
            leg,
            drop_author,
            silent,
            topic_dest,
            len(messages),
            max_batch=self._forward_batch_max,
        ):
            await self.flush_forwards()
        if len(messages) >= self._forward_batch_max:
            await self._send_one(
                list(messages), plan, leg, source, dest, topic_dest=topic_dest
            )
            return
        if self._pending is None:
            self._pending = _ForwardChunk(
                leg=leg,
                source=source,
                dest=dest,
                drop_author=drop_author,
                silent=silent,
                topic_dest=topic_dest,
            )
        self._pending.append(list(messages), plan)
        if len(self._pending.messages) >= self._forward_batch_max:
            await self.flush_forwards()

    @trace.timed_clone_stage("send")
    async def _send_one(
        self,
        messages,
        plan,
        leg: legs.AnyLeg,
        source,
        dest,
        *,
        topic_dest=None,
        cursor_end: int = 0,
    ) -> None:
        sent = await quotes.send_with_degrade(
            lambda active_plan: clone_send.forward_batch(
                self.send,
                source,
                dest,
                leg,
                list(messages),
                active_plan,
                topic_dest=topic_dest,
                cursor_end=cursor_end,
            ),
            list(messages),
            plan,
            leg,
            source,
            self.resolve_ctx,
        )
        if leg.kind == "posts":
            self._unsaved_skips = 0
        batch_copied, mode, flattened, flattened_quote = sent
        self.copied += batch_copied
        self.transport_counts[mode] += batch_copied
        if mode != "forwarded":
            for message in messages:
                buttons = fidelity.dropped_buttons(message)
                if buttons is None:
                    continue
                note(
                    f"warning: source message {message.id} lost {len(buttons)} "
                    "bot button(s); a keyboard belongs to the bot that "
                    "attached it and no copy can recreate one"
                )
                self.markup_dropped.append({"id": message.id, "buttons": buttons})
        self.reply_flattened += int(flattened)
        if flattened_quote is not None:
            self.quote_flattened.append(flattened_quote)
            note(
                f"warning: source message {flattened_quote['id']} planted quote "
                f"fallback ({flattened_quote['reason']})"
            )
        self.copied_batches += 1
        self.progress.batch(batch_copied, mode)


@trace.timed_clone_stage("updates")
async def _apply_cdc_mutations(run: _Run) -> None:
    """Apply buffered live edits and PTS channel-difference mutations."""
    clone_state = run.clone_state
    edits: list[Any] = list(run.pending_edits)
    deleted_ids: list[int] = []
    pending_pts: int | None = None
    if (
        clone_state.source_pts is not None
        and clone_state.source_kind in ("broadcast", "megagroup", "forum")
        and not pace.exhausted()
    ):
        delta = await cdc.collect_channel_difference(
            run.tg, run.source_entity, clone_state.source_pts
        )
        pending_pts = delta.pts
        edits.extend(delta.edited)
        deleted_ids.extend(delta.deleted_ids)

    completed_all = True
    for edited_msg in edits:
        if pace.exhausted():
            completed_all = False
            break
        topic_dest = None
        if run.forum:
            topic_dest = clone_state.topic_dest_for(topics.topic_id_of(edited_msg))
        outcome = await cdc.apply_edit(
            run.send,
            run.destination,
            run.posts_leg,
            run.source_entity,
            edited_msg,
            topic_dest=topic_dest,
        )
        if outcome is not None:
            run.counters[_CDC_COUNTERS[outcome]] += 1

    if deleted_ids:
        if pace.exhausted():
            completed_all = False
        else:
            run.counters["deleted_mirrored"] += await cdc.apply_deletes(
                run.tg,
                run.destination,
                clone_state,
                run.posts_leg,
                deleted_ids,
                run.account_alias,
                mirror_deletes=run.mirror_deletes,
            )

    if completed_all and pending_pts is not None:
        clone_state.source_pts = pending_pts
        state.save(clone_state)


@trace.timed_clone_stage("presentation")
async def _sync_presentation(run: _Run) -> tuple[dict | None, bool]:
    pinned = None if run.forum else pin.snapshot(run.clone_state)
    if run.pins:
        pinned = await pin.sync_phase(
            run.tg,
            run.clone_state,
            run.source_entity,
            run.destination,
            run.tg,
            run.account_alias,
            all_pins=True,
            progress=run.progress,
        )
    synced = False
    if not pace.exhausted():
        synced = await cdc.sync_profile_drift(
            run.tg,
            run.source_entity,
            run.destination,
            run.clone_state,
            run.account_alias,
            force_check=run.profile_changed,
        )
    if synced:
        run.profile_synced = True
    if run.posts_first and run.clone_state.source_kind == "broadcast":
        run.pending_comments = await links.sync(
            run.send, run.source_entity, run.destination
        )
    return pinned, synced


async def _finish_changes(run: _Run):
    """Apply CDC, pins and profile changes before collecting the roster."""
    clone_state = run.clone_state
    tg = run.tg
    destination = run.destination
    more = run.more
    previous_edits = clone_state.edit_map.copy() if run.presentation else {}
    if not pace.exhausted():
        await _apply_cdc_mutations(run)
    if run.presentation is not None:
        pinned_result, profile_synced = run.presentation
        if clone_state.source_kind == "broadcast" and (
            previous_edits != clone_state.edit_map
            or any(i in clone_state.discussion_id_map for i in run.pending_comments)
        ):
            await links.sync(run.send, run.source_entity, run.destination)
    elif not more and not pace.exhausted():
        pinned_result, profile_synced = await _sync_presentation(run)
    else:
        pinned_result = None if run.forum else pin.snapshot(clone_state)
        profile_synced = False
    if (run.posts_first or run.pins) and not more and not pace.exhausted():
        if run.forum:
            await topics.sync_topic_states(
                tg,
                run.source_entity,
                destination,
                clone_state,
                tg,
                account_alias=run.account_alias,
                counters=run.counters,
                pins=run.pins,
                states=run.posts_first,
            )
        if (
            run.pins
            and clone_state.comments == Comments.ENABLED
            and not pace.exhausted()
        ):
            await pin.sync_discussion_pins(
                tg,
                clone_state,
                run.source_entity,
                tg,
                run.account_alias,
                resolve_ctx=run.resolve_ctx,
                progress=run.progress,
            )
    return pinned_result, profile_synced


async def _finish(run: _Run, warned_unstarted) -> dict:
    clone_state = run.clone_state
    tg = run.tg
    destination = run.destination
    more = run.more
    try:
        pinned_result, profile_synced = await _finish_changes(run)
        capped = pace.exhausted()
    except pace.CapReached as paused:
        note(str(paused))
        run.progress.finish_active("paused")
        pinned_result, profile_synced = run.presentation or (
            None if run.forum else pin.snapshot(clone_state),
            run.profile_synced,
        )
        capped = True
    if not warned_unstarted:
        clone_progress.comments_unstarted(clone_state)
    if capped:
        participants = roster.deferred(clone_state, "wall_clock_cap")
    elif not roster.due(clone_state):
        participants = roster.fresh(clone_state)
    else:
        run.progress.phase("roster")
        participants = await roster.collect(tg, clone_state, run.source_entity)
    clone_state.last_synced_at = datetime.now(UTC).isoformat()
    clone_state.retry_not_before = None
    state.save(clone_state)
    data = _document(
        clone_state,
        {"id": destination.id, "title": destination.title},
        {
            "copied": run.copied,
            "skipped_unsupported": run.skipped_unsupported,
            **run.transport_counts,
            **run.counters,
            "profile_synced": profile_synced,
            "reply_flattened": run.reply_flattened,
            "quote_flattened": run.quote_flattened,
            "markup_dropped": run.markup_dropped,
            "poll_votes": run.send.poll_votes,
        },
        more=more,
        participants=participants,
        pinned=pinned_result,
    )
    data["remaining"] = bool(more or capped)
    if run.quote_flattened:
        raise quote_fallback_failure(data, len(run.quote_flattened))
    if capped and not more:
        data["stop_reason"] = "wall_clock_cap"
        data["resume"] = {"cursor": clone_state.cursor}
    return data


def _document(
    clone_state: state.CloneMeta,
    destination: dict,
    copy: dict,
    *,
    more: bool,
    participants: dict,
    pinned: dict | None,
    up_to_date: bool = False,
) -> dict:
    return {
        "clone": {
            "id": clone_state.clone_id,
            "source": {
                "id": clone_state.source_peer_id,
                "title": clone_state.source_title,
                "kind": clone_state.source_kind,
            },
            "destination": destination,
        },
        "sync": {
            **copy,
            "cursor": clone_state.cursor,
            "discussion_cursor": clone_state.discussion_cursor,
            "more": more,
            "up_to_date": up_to_date,
            "participants": participants,
            **({"pinned": pinned} if pinned is not None else {}),
        },
    }


def _idle_document(clone_state: state.CloneMeta) -> dict:
    data = _document(
        clone_state,
        {"id": clone_state.destination_peer_id, "title": clone_state.destination_title},
        {
            "copied": 0,
            "skipped_unsupported": [],
            **dict.fromkeys((*_TRANSPORTS, *_COUNTERS), 0),
            "profile_synced": False,
            "reply_flattened": 0,
            "quote_flattened": [],
            "markup_dropped": [],
            "poll_votes": [],
        },
        more=False,
        participants=roster.fresh(clone_state),
        pinned=(
            None
            if clone_state.destination_kind == "forum"
            else pin.snapshot(clone_state)
        ),
        up_to_date=True,
    )
    data["remaining"] = False
    return data
