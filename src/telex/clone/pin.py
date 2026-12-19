"""Pinned-message carry-over for broadcast clones.

RPC-count note. The design budgeted "two extra RPCs per completing
run (GetFullChannelRequest on the source, and the pin itself when needed)".
Decision 2 also needs the destination's current pin, which is a third
GetFullChannelRequest that estimate omits. Steady-state cost still
matches it: once ``pinned_dest_id`` or ``pin_occupied`` is set, later
completing syncs answer from state alone (zero RPCs). The destination read
happens exactly once per clone — the run the source pin first becomes
mappable — and the source is read on every completing run until then.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from telethon import errors as telethon_errors, utils
from telethon.tl import functions, types

from telex import pace, safety
from telex.clone import discussion, state as clone_state_mod
from telex.clone.ids import SourceCommentId, SourcePostId
from telex.clone.progress import confirmed
from telex.output import note
from telex.tg_errors import NOT_REFUSALS, unless_refused


@dataclass(frozen=True)
class PinState:
    pinned_dest_id: int | None = None
    pin_occupied: bool = False


@dataclass(frozen=True)
class PinDecision:
    status: str
    destination_id: int | None


def decide(
    source_pinned_msg_id: int | None,
    id_map: Mapping[SourcePostId, int],
    pin_state: PinState,
) -> PinDecision:
    """Pure intent: whether this clone should pin, and which destination id."""
    if pin_state.pin_occupied:
        return PinDecision(status="occupied", destination_id=None)
    if pin_state.pinned_dest_id is not None:
        return PinDecision(status="unchanged", destination_id=pin_state.pinned_dest_id)
    if source_pinned_msg_id is None:
        return PinDecision(status="unmapped", destination_id=None)
    mapped = id_map.get(SourcePostId(source_pinned_msg_id))
    if mapped is None:
        return PinDecision(status="unmapped", destination_id=None)
    return PinDecision(status="set", destination_id=mapped)


def snapshot(clone_state: clone_state_mod.CloneMeta) -> dict[str, Any]:
    """Report pin status from state alone — no live check this run."""
    if clone_state.pinned_dest_id is not None:
        return {
            "source_id": None,
            "destination_id": clone_state.pinned_dest_id,
            "status": "set",
        }
    if clone_state.pin_occupied:
        return {
            "source_id": None,
            "destination_id": None,
            "status": "occupied",
        }
    return {
        "source_id": None,
        "destination_id": None,
        "status": "unmapped",
    }


def _pin_state_of(clone_state) -> PinState:
    return PinState(
        pinned_dest_id=clone_state.pinned_dest_id,
        pin_occupied=clone_state.pin_occupied,
    )


async def _source_pinned_msg_id(tg, source) -> int | None:
    """Read the source's current pinned_msg_id via the matching GetFull* RPC."""
    if isinstance(source, types.User):
        input_user = utils.get_input_user(source)
        assert input_user is not None
        full = await tg(functions.users.GetFullUserRequest(input_user))
        return getattr(full.full_user, "pinned_msg_id", None)
    if isinstance(source, types.Chat):
        full = await tg(functions.messages.GetFullChatRequest(chat_id=source.id))
        return getattr(full.full_chat, "pinned_msg_id", None)
    full = await tg(functions.channels.GetFullChannelRequest(source))
    return getattr(full.full_chat, "pinned_msg_id", None)


def _existing_report(clone_state, *, source_id: int | None = None) -> dict[str, Any]:
    decision = decide(None, clone_state.id_map, _pin_state_of(clone_state))
    return {
        "source_id": source_id,
        "destination_id": decision.destination_id,
        "status": decision.status,
    }


def _save_pinned(clone_state, dest_id: int) -> None:
    if clone_state.pinned_dest_id != dest_id or clone_state.pin_occupied:
        clone_state.pinned_dest_id = dest_id
        clone_state.pin_occupied = False
        clone_state_mod.save(clone_state)


async def _iter_pinned_messages(tg, entity) -> tuple[list[Any], bool]:
    items: list[Any] = []
    seen: set[int] = set()
    if pace.exhausted():
        return items, False
    async for item in tg.iter_messages(
        entity,
        filter=types.InputMessagesFilterPinned(),
        wait_time=pace.PAGE_WAIT_S,
    ):
        if pace.exhausted():
            return items, False
        msg_id = getattr(item, "id", None)
        if (
            isinstance(msg_id, int)
            and not isinstance(msg_id, bool)
            and msg_id > 0
            and msg_id not in seen
        ):
            seen.add(msg_id)
            items.append(item)
    return items, not pace.exhausted()


async def _iter_pinned_ids(tg, entity) -> tuple[list[int], bool]:
    items, completed = await _iter_pinned_messages(tg, entity)
    return [item.id for item in items], completed


async def _safe_iter_pinned(tg, entity, label: str) -> tuple[list[Any], bool]:
    try:
        return await _iter_pinned_messages(tg, entity)
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as exc:
        note(f"warning: clone {label}pins skipped ({exc})")
        return [], False


async def _apply_pin_writes(
    mutate,
    dest_peer,
    clone_state,
    to_pin: list[tuple[int, int]],
    account_alias: str,
    *,
    on_pinned: Callable[[int], None] | None,
    leg: str | None,
    label: str,
    progress=None,
) -> tuple[tuple[int, int] | None, set[int], bool]:
    pin_pace = pace.Pace(
        pace.SEND_INTERVAL_S,
        min_interval=pace.SEND_MIN_INTERVAL_S,
        max_interval=pace.SEND_MAX_INTERVAL_S,
        bucket="send",
        account_alias=account_alias,
    )
    last_pinned: tuple[int, int] | None = None
    failed_dests: set[int] = set()
    stopped_early = False
    for src_id, dst_id in to_pin:
        if pace.exhausted():
            stopped_early = True
            break

        async def _pin_one(src: int = src_id, dst: int = dst_id) -> bool:
            if pace.exhausted():
                return False
            details: dict[str, Any] = {
                "clone_id": clone_state.clone_id,
                "source_message_id": src,
                "destination_message_id": dst,
            }
            if leg is not None:
                details["leg"] = leg
            safety.append_audit("clone-sync-pin", account_alias, details)
            await mutate(
                functions.messages.UpdatePinnedMessageRequest(
                    peer=dest_peer,
                    id=dst,
                    silent=True,
                )
            )
            confirmed(leg or "posts-pin", dst)
            return True

        try:
            sent = await pin_pace.call(_pin_one)
        except telethon_errors.MessageNotModifiedError:
            if progress is not None:
                progress.step(skipped=1, stage_name="pins", scope=leg)
            continue
        except NOT_REFUSALS:
            raise
        except telethon_errors.RPCError as exc:
            failed_dests.add(dst_id)
            note(
                f"warning: clone {label}pin for source message {src_id} -> "
                f"{dst_id} skipped ({exc})"
            )
            if progress is not None:
                progress.step(skipped=1, stage_name="pins", scope=leg)
            continue
        if not sent:
            stopped_early = True
            break
        last_pinned = (src_id, dst_id)
        if on_pinned is not None:
            on_pinned(dst_id)
        if progress is not None:
            progress.step(copied=1, stage_name="pins", scope=leg)
    return last_pinned, failed_dests, stopped_early


def _report_pin_outcome(progress, status: str, *, leg: str | None = None) -> None:
    if progress is not None:
        progress.report_stage_outcome(
            "pins", status, scope=leg, exact_total=True, total=0
        )


async def _sync_pinned_stream(
    tg,
    clone_state,
    source_entity,
    destination,
    mutate,
    account_alias: str,
    *,
    resolve_dest: Callable[[Any], int | None],
    fallback_report: Callable[[int | None], dict[str, Any]],
    on_pinned: Callable[[int], None] | None = None,
    leg: str | None = None,
    progress=None,
) -> dict[str, Any]:
    label = f"{leg} " if leg else ""
    source_items, completed = await _safe_iter_pinned(tg, source_entity, label)
    if not completed or not source_items:
        result = fallback_report(None)
        status = (
            "paused"
            if pace.exhausted()
            else ("unavailable" if not completed else result["status"])
        )
        _report_pin_outcome(progress, status, leg=leg)
        return result

    latest_source_id = max(item.id for item in source_items)
    mapped_pairs: list[tuple[int, int]] = []
    for item in source_items:
        dest_id = resolve_dest(item)
        if dest_id is None:
            note(
                f"warning: clone {label}pin skipped for unmapped source message "
                f"{item.id}"
            )
            continue
        mapped_pairs.append((item.id, dest_id))
    mapped_pairs.sort(key=lambda pair: pair[0])
    if not mapped_pairs:
        result = fallback_report(latest_source_id)
        _report_pin_outcome(progress, result["status"], leg=leg)
        return result

    dest_items, completed = await _safe_iter_pinned(tg, destination, label)
    if not completed:
        result = fallback_report(latest_source_id)
        status = "paused" if pace.exhausted() else "unavailable"
        _report_pin_outcome(progress, status, leg=leg)
        return result

    seen_dest = {item.id for item in dest_items}
    to_pin: list[tuple[int, int]] = []
    for src_id, dst_id in mapped_pairs:
        if dst_id not in seen_dest:
            seen_dest.add(dst_id)
            to_pin.append((src_id, dst_id))

    latest_src, latest_dst = mapped_pairs[-1]
    if not to_pin:
        if on_pinned is not None:
            on_pinned(latest_dst)
        _report_pin_outcome(progress, "unchanged", leg=leg)
        return {
            "source_id": latest_src,
            "destination_id": latest_dst,
            "status": "unchanged",
        }

    dest_peer = await tg.get_input_entity(destination)
    if progress is not None:
        progress.begin_stage(
            "pins",
            scope=leg,
            total=len(to_pin),
            exact_total=True,
            allow_eta=True,
        )
    last_pinned, failed_dests, stopped_early = await _apply_pin_writes(
        mutate,
        dest_peer,
        clone_state,
        to_pin,
        account_alias,
        on_pinned=on_pinned,
        leg=leg,
        label=label,
        progress=progress,
    )
    if progress is not None:
        progress.finish_stage("pins", "paused" if stopped_early else "done", scope=leg)
    if not stopped_early and latest_dst not in failed_dests:
        if on_pinned is not None:
            on_pinned(latest_dst)
        return {
            "source_id": latest_src,
            "destination_id": latest_dst,
            "status": "set" if last_pinned is not None else "unchanged",
        }

    if last_pinned is not None:
        return {
            "source_id": last_pinned[0],
            "destination_id": last_pinned[1],
            "status": "set",
        }
    return fallback_report(latest_source_id)


async def _sync_all_pins(
    tg,
    clone_state,
    source_entity,
    destination,
    mutate,
    account_alias: str,
    *,
    progress=None,
) -> dict[str, Any]:
    return await _sync_pinned_stream(
        tg,
        clone_state,
        source_entity,
        destination,
        mutate,
        account_alias,
        resolve_dest=lambda item: clone_state.id_map.get(SourcePostId(item.id)),
        fallback_report=lambda source_id: _existing_report(
            clone_state, source_id=source_id
        ),
        on_pinned=lambda dst_id: _save_pinned(clone_state, dst_id),
        progress=progress,
    )


async def sync_discussion_pins(
    tg,
    clone_state,
    source_channel,
    mutate,
    account_alias: str,
    *,
    source_group=None,
    destination_group=None,
    anchor_cache: Mapping[int, int] | None = None,
    resolve_ctx=None,
    progress=None,
) -> dict[str, Any]:
    """Mirror mapped discussion-group pins without unpinning manual pins.

    Resolves comments via ``discussion_id_map`` and auto-forward anchors via
    ``anchor_map`` or ``anchor_cache``. Does not mutate ``pinned_dest_id`` on
    ``clone_state`` (which tracks the posts destination).
    """
    if resolve_ctx is not None:
        if source_group is None:
            source_group = getattr(resolve_ctx, "source_group", None)
        if destination_group is None:
            destination_group = getattr(resolve_ctx, "destination_group", None)
        if anchor_cache is None:
            anchor_cache = getattr(resolve_ctx, "anchor_cache", None)

    def _unmapped(source_id: int | None) -> dict[str, Any]:
        return {
            "source_id": source_id,
            "destination_id": None,
            "status": "unmapped",
        }

    if pace.exhausted():
        _report_pin_outcome(progress, "paused", leg="discussion")
        return _unmapped(None)

    if source_group is None:
        if clone_state.discussion_source_peer_id is None:
            _report_pin_outcome(progress, "unmapped", leg="discussion")
            return _unmapped(None)
        source_group, refusal = await unless_refused(
            tg.get_entity(types.PeerChannel(clone_state.discussion_source_peer_id))
        )
        if refusal is not None:
            note(f"warning: clone discussion pins skipped ({refusal})")
            _report_pin_outcome(progress, "unavailable", leg="discussion")
            return _unmapped(None)
    if destination_group is None:
        if clone_state.discussion_destination_peer_id is None:
            _report_pin_outcome(progress, "unmapped", leg="discussion")
            return _unmapped(None)
        destination_group = await discussion.destination_group(
            tg, clone_state.discussion_destination_peer_id
        )

    source_channel_id = getattr(source_channel, "id", None)

    def _resolve_discussion_dest(item: Any) -> int | None:
        comment_id = SourceCommentId(item.id)
        mapped = clone_state.discussion_id_map.get(comment_id)
        if mapped is not None:
            return mapped
        mapped_anchor = clone_state.anchor_map.get(comment_id)
        if mapped_anchor is not None:
            return mapped_anchor
        if source_channel_id is not None and anchor_cache:
            post_id = discussion.autoforward_post_id(item, source_channel_id)
            if post_id is not None:
                dest_post_id = clone_state.id_map.get(SourcePostId(post_id))
                if dest_post_id is not None:
                    return anchor_cache.get(dest_post_id)
        return None

    return await _sync_pinned_stream(
        tg,
        clone_state,
        source_group,
        destination_group,
        mutate,
        account_alias,
        resolve_dest=_resolve_discussion_dest,
        fallback_report=_unmapped,
        on_pinned=None,
        leg="discussion",
        progress=progress,
    )


async def sync_phase(
    tg,
    clone_state,
    source_entity,
    destination,
    mutate,
    account_alias: str,
    *,
    force_refresh: bool = False,
    all_pins: bool = False,
    progress=None,
) -> dict[str, Any]:
    """Carry the source pin onto a destination when first mappable,
    re-sync when ``force_refresh`` signals a new pin service message, or sync
    every mapped source pin without unpinning manual destination pins when
    ``all_pins`` is true (supports broadcast, megagroup, basic, dialog, and
    forum clones).

    Returns the ``pinned`` JSON sub-object.
    """
    if all_pins:
        return await _sync_all_pins(
            tg,
            clone_state,
            source_entity,
            destination,
            mutate,
            account_alias,
            progress=progress,
        )
    existing = _pin_state_of(clone_state)
    if existing.pin_occupied or (
        existing.pinned_dest_id is not None and not force_refresh
    ):
        decision = decide(None, clone_state.id_map, existing)
        _report_pin_outcome(progress, decision.status)
        return {
            "source_id": None,
            "destination_id": decision.destination_id,
            "status": decision.status,
        }

    source_pinned = await _source_pinned_msg_id(tg, source_entity)
    effective_state = (
        PinState(pinned_dest_id=None, pin_occupied=existing.pin_occupied)
        if force_refresh
        else existing
    )
    decision = decide(source_pinned, clone_state.id_map, effective_state)
    if decision.status != "set":
        status = "unchanged" if clone_state.pinned_dest_id else "unmapped"
        _report_pin_outcome(progress, status)
        return {
            "source_id": source_pinned,
            "destination_id": clone_state.pinned_dest_id,
            "status": status,
        }
    if force_refresh and decision.destination_id == clone_state.pinned_dest_id:
        _report_pin_outcome(progress, "unchanged")
        return {
            "source_id": source_pinned,
            "destination_id": decision.destination_id,
            "status": "unchanged",
        }

    if not force_refresh:
        dest_full = await tg(functions.channels.GetFullChannelRequest(destination))
        dest_pinned = getattr(dest_full.full_chat, "pinned_msg_id", None)
        if dest_pinned == decision.destination_id:
            clone_state.pinned_dest_id = decision.destination_id
            clone_state_mod.save(clone_state)
            _report_pin_outcome(progress, "unchanged")
            return {
                "source_id": source_pinned,
                "destination_id": decision.destination_id,
                "status": "unchanged",
            }
        if dest_pinned is not None:
            clone_state.pin_occupied = True
            clone_state_mod.save(clone_state)
            _report_pin_outcome(progress, "occupied")
            return {
                "source_id": source_pinned,
                "destination_id": None,
                "status": "occupied",
            }

    safety.append_audit(
        "clone-sync-pin",
        account_alias,
        {
            "clone_id": clone_state.clone_id,
            "source_message_id": source_pinned,
            "destination_message_id": decision.destination_id,
        },
    )
    assert decision.destination_id is not None
    dest_peer = await tg.get_input_entity(destination)
    if progress is not None:
        progress.begin_stage("pins", total=1, exact_total=True, allow_eta=True)
    await mutate(
        functions.messages.UpdatePinnedMessageRequest(
            peer=dest_peer,
            id=decision.destination_id,
            silent=True,
        )
    )
    clone_state.pinned_dest_id = decision.destination_id
    clone_state_mod.save(clone_state)
    if progress is not None:
        progress.step(copied=1, stage_name="pins")
        progress.finish_stage("pins", "done")
    return {
        "source_id": source_pinned,
        "destination_id": decision.destination_id,
        "status": "set",
    }
