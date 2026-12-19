"""Live CDC mutations: PTS gap recovery, edit-as-reply history, poll updates,
profile drift sync, and opt-in tombstone deletions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions, types
from telethon.tl.types.updates import (
    ChannelDifference,
    ChannelDifferenceEmpty,
    ChannelDifferenceTooLong,
)

from telex import confirm, safety
from telex.clone import (
    attribution,
    fidelity,
    init_peers,
    journal,
    quote_fallback,
    send as clone_send,
    snapshot,
    state,
    topics,
    transport,
)
from telex.clone.legs import AnyLeg
from telex.errors import PolicyError
from telex.output import note
from telex.tg_errors import NOT_REFUSALS

EDIT_PREFIX = "✏️ Изменено:\n\n"


@dataclass(frozen=True)
class ChannelDelta:
    pts: int | None
    edited: list[Any]
    deleted_ids: list[int]


def is_video_processing(message: object) -> bool:
    """True while Telegram is still transcoding a freshly uploaded video."""
    return bool(getattr(message, "video_processing_pending", False))


def _edit_timestamp(message: object) -> int:
    edit_date = getattr(message, "edit_date", None)
    if edit_date is None:
        return 0
    if isinstance(edit_date, (int, float)):
        return int(edit_date)
    return int(edit_date.timestamp())


async def collect_channel_difference(tg, channel, pts: int) -> ChannelDelta:
    """Fetch edits and deletions since ``pts`` via `updates.getChannelDifference`."""
    try:
        diff = await tg(
            functions.updates.GetChannelDifferenceRequest(
                channel=channel,
                filter=types.ChannelMessagesFilterEmpty(),
                pts=pts,
                limit=100,
            )
        )
    except NOT_REFUSALS:
        raise
    except Exception:
        return ChannelDelta(pts=pts, edited=[], deleted_ids=[])

    if isinstance(diff, ChannelDifferenceEmpty):
        return ChannelDelta(pts=int(diff.pts), edited=[], deleted_ids=[])
    if isinstance(diff, ChannelDifferenceTooLong):
        dialog = getattr(diff, "dialog", None)
        next_pts = getattr(dialog, "pts", None)
        return ChannelDelta(
            pts=int(next_pts) if isinstance(next_pts, int) else pts,
            edited=[],
            deleted_ids=[],
        )
    if isinstance(diff, ChannelDifference):
        edited: list[Any] = []
        deleted_ids: list[int] = []
        for upd in getattr(diff, "other_updates", None) or ():
            if isinstance(upd, types.UpdateEditChannelMessage):
                edited.append(upd.message)
            elif isinstance(upd, types.UpdateDeleteChannelMessages):
                deleted_ids.extend(int(mid) for mid in upd.messages)
        return ChannelDelta(
            pts=int(diff.pts),
            edited=edited,
            deleted_ids=deleted_ids,
        )
    return ChannelDelta(pts=pts, edited=[], deleted_ids=[])


async def apply_edit(
    run: clone_send.SendRun,
    destination,
    leg: AnyLeg,
    source,
    message,
    *,
    topic_dest: int | None = None,
) -> str | None:
    """Apply one source edit according to the owner's policy:

    - Polls: refresh the snapshot text in-place via ``EditMessageRequest``.
    - Regular posts/comments: preserve the original copy untouched and post the
      edited version as a reply to it so edit history is never overwritten.

    Returns ``"poll"``, ``"edit"``, or ``None`` when skipped/already applied.
    """
    orig_dest_id = leg.dest_for_raw(message.id)
    if orig_dest_id is None:
        return None
    edit_ts = _edit_timestamp(message)
    prior_ts = leg.last_raw_edit_date(message.id)
    if edit_ts > 0 and edit_ts <= prior_ts:
        return None

    rich = getattr(message, "rich_message", None)
    if rich is not None and (
        getattr(message, "media", None) is not None
        or getattr(message, "noforwards", False)
        or getattr(source, "noforwards", False)
    ):
        raise PolicyError(f"cannot preserve RichMessage edit for source {message.id}")
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaToDo):
        note(f"clone checklist update {message.id} left for verification")
        return None
    if isinstance(media, types.MessageMediaPoll):
        found = await run.tg.get_messages(destination, ids=[orig_dest_id])
        current = found[0] if len(found) == 1 else None
        if current is None or current.id != orig_dest_id:
            raise PolicyError(f"poll destination {orig_dest_id} is unavailable")
        if isinstance(current.media, types.MessageMediaPoll):
            note(f"clone native poll update {message.id} left for verification")
            return None
        if current.media is not None or "📊 Результаты опроса" not in (
            current.message or ""
        ):
            raise PolicyError(f"poll destination {orig_dest_id} is not a snapshot")
        rendered, entities, poll_marker = await snapshot.render(
            run.tg, message, peer=source, account_alias=run.account_alias
        )
        if poll_marker is not None:
            run.poll_votes.append(poll_marker)
        entities = await clone_send._prepare_entities(run, entities)
        run.audit("clone-sync-poll-update", [message.id], dest_id=orig_dest_id)
        try:
            await run.paces.send.call(
                lambda: run.tg(
                    functions.messages.EditMessageRequest(
                        peer=destination,
                        id=orig_dest_id,
                        message=rendered,
                        entities=entities,
                        no_webpage=True,
                    )
                )
            )
        except telethon_errors.MessageNotModifiedError:
            pass
        if edit_ts > 0:
            leg.record_raw_edit_date(message.id, edit_ts)
            state.save(run.clone_state)
        return "poll"

    plan, author = await _edit_plan_and_author(
        run, source, leg, message, orig_dest_id, topic_dest=topic_dest
    )
    reply_to = plan.reply_to
    random_ids = [confirm.random_id()]
    overflow: list[clone_send.CaptionRest] = []
    digest = fidelity.rich_delivery_digest(message, reply_to)
    applied_ts = edit_ts if edit_ts > 0 else prior_ts + 1
    journal.begin(
        run.clone_state,
        leg,
        "edit",
        [message.id],
        random_ids=random_ids,
        edit_ts=applied_ts,
        rich_digest=digest,
    )
    run.audit("clone-sync-edit-reply", [message.id], reply_to_dest_id=orig_dest_id)
    response = await clone_send.reupload_batch(
        run,
        destination,
        [message],
        random_ids,
        reply_to,
        author,
        plan,
        source=source,
        by_reference=digest is None
        and not getattr(source, "noforwards", False)
        and not getattr(message, "noforwards", False),
        overflow=overflow,
        leg=leg,
    )
    await clone_send.check_rich_delivery(
        run.tg, destination, response, random_ids, digest, message.id
    )
    [dest_id] = confirm.confirmed_ids(response, random_ids, what="the edit reply")
    leg.record_raw_edit(message.id, dest_id, applied_ts)
    if overflow:
        journal.set_pending_rests(
            run.clone_state,
            leg,
            {item.message.id: item.limit for item in overflow},
            edit_ts=applied_ts,
        )
    else:
        journal.settle(run.clone_state, leg)
    state.save(run.clone_state)
    if overflow:
        await clone_send.send_caption_rests(
            run,
            destination,
            leg,
            overflow,
            {message.id: dest_id},
            threaded=True,
            topic_dest=topic_dest,
            edit_ts=applied_ts,
        )
    return "edit"


async def _edit_plan_and_author(
    run: clone_send.SendRun,
    source,
    leg: AnyLeg,
    message,
    orig_dest_id: int,
    *,
    topic_dest: int | None = None,
) -> tuple[transport.TransportPlan, Any]:
    reply_to = types.InputReplyToMessage(reply_to_msg_id=orig_dest_id)
    if topic_dest is not None:
        reply_to = topics.place(reply_to, topic_dest)
    plan = transport.TransportPlan(
        mode="reuploaded",
        reply_to=reply_to,
        reply_flattened=False,
        needs_author=leg.source_kind != "broadcast",
        body_prefix=EDIT_PREFIX,
    )
    author = None
    if plan.needs_author:
        author = await attribution.author_of(
            run.tg, source, message, run.me, run.author_cache
        )
    return plan, author


async def recover_pending_edit_rest(
    run: clone_send.SendRun,
    destination,
    leg: AnyLeg,
    source,
    *,
    pending_edits: Sequence[Any] = (),
) -> bool:
    """Finish an edit's caption/text rest left pending by an interrupted run."""
    clone_state = run.clone_state
    pending = clone_state.send_intents.get(leg.kind)
    if (
        pending is None
        or pending.get("kind") != "pending_rest"
        or pending.get("edit_ts") is None
    ):
        return False
    source_id = int(pending["sources"][0])
    edit_ts = int(pending["edit_ts"])
    rest_limits = pending.get("rest_limits") or {}
    raw_limit = rest_limits.get(str(source_id))
    rest_offset = int(pending.get("rest_offset") or 0)
    edit_dest_id = leg.edit_dest_for_raw(source_id)
    orig_dest_id = leg.dest_for_raw(source_id)
    if raw_limit is None or edit_dest_id is None or orig_dest_id is None:
        journal.settle(clone_state, leg)
        state.save(clone_state)
        return False
    existing_rest = leg.caption_rest_for_raw(source_id)
    if rest_offset == 0 and existing_rest is not None and existing_rest > edit_dest_id:
        journal.settle(clone_state, leg)
        state.save(clone_state)
        return False
    message = next(
        (item for item in pending_edits if getattr(item, "id", None) == source_id),
        None,
    )
    if message is None:
        raw = await run.tg.get_messages(source, ids=[source_id])
        fetched = raw if isinstance(raw, (list, tuple)) else (raw,)
        message = next(
            (item for item in fetched if getattr(item, "id", None) == source_id),
            None,
        )
    if message is None:
        note(
            f"warning: clone source message {source_id} unavailable while "
            "recovering edit continuation; skipping rest"
        )
        journal.settle(clone_state, leg)
        state.save(clone_state)
        return False
    msg_edit_ts = _edit_timestamp(message)
    if msg_edit_ts > 0 and msg_edit_ts > edit_ts:
        note(
            f"warning: clone source message {source_id} was edited again before "
            "previous edit continuation was sent; skipping stale rest"
        )
        journal.settle(clone_state, leg)
        state.save(clone_state)
        return False
    topic_dest = (
        clone_state.topic_dest_for(topics.topic_id_of(message))
        if clone_state.destination_kind == "forum"
        else None
    )
    plan, author = await _edit_plan_and_author(
        run, source, leg, message, orig_dest_id, topic_dest=topic_dest
    )
    body_text, body_entities = quote_fallback.apply_body(message, author, plan)
    body_entities = await clone_send._prepare_entities(
        run, body_entities, message_id=message.id
    )
    limit = int(raw_limit)
    recovered: list[clone_send.CaptionRest] = []
    if attribution.utf16_len(body_text or "") > limit:
        _, _, rest, rest_entities = clone_send.split_caption(
            body_text, body_entities, limit=limit
        )
        if rest:
            recovered.append(
                clone_send.CaptionRest(message, rest, rest_entities, limit)
            )
    if not recovered:
        journal.settle(clone_state, leg)
        state.save(clone_state)
        return False
    await clone_send.send_caption_rests(
        run,
        destination,
        leg,
        recovered,
        {message.id: edit_dest_id},
        threaded=True,
        topic_dest=topic_dest,
        edit_ts=edit_ts,
        start_offset=rest_offset,
    )
    if leg.kind in clone_state.send_intents:
        journal.settle(clone_state, leg)
        state.save(clone_state)
    return True


async def apply_deletes(
    tg,
    destination,
    clone_state: state.CloneState,
    leg: AnyLeg,
    deleted_ids: list[int],
    account_alias: str,
    *,
    mirror_deletes: bool,
) -> int:
    """Keep deleted messages as an archive by default; mirror deletions only
    when ``mirror_deletes=True``."""
    if not mirror_deletes or not deleted_ids:
        return 0
    matched_sources: list[int] = []
    dest_ids: list[int] = []
    seen_dests: set[int] = set()
    for sid in deleted_ids:
        owned = [
            did
            for did in (
                leg.dest_for_raw(sid),
                leg.caption_rest_for_raw(sid),
                leg.edit_dest_for_raw(sid),
            )
            if did is not None
        ]
        if not owned:
            continue
        matched_sources.append(sid)
        for did in owned:
            if did not in seen_dests:
                seen_dests.add(did)
                dest_ids.append(did)
    if not dest_ids:
        return 0
    safety.append_audit(
        "clone-sync-tombstone-delete",
        account_alias,
        {"clone_id": clone_state.clone_id, "destination_ids": dest_ids},
    )
    await tg.delete_messages(destination, dest_ids)
    for sid in matched_sources:
        leg.delete_raw_mapping(sid)
    state.save(clone_state)
    return len(dest_ids)


async def sync_profile_drift(
    tg,
    source_entity,
    destination,
    clone_state: state.CloneState,
    account_alias: str,
    *,
    force_check: bool = False,
) -> bool:
    """Sync source title, description, and avatar drift onto destination with
    zero extra RPCs when nothing changed."""
    current_title = attribution.display_name(source_entity)
    photo = getattr(source_entity, "photo", None)
    photo_id = getattr(photo, "photo_id", None)
    title_drifted = bool(current_title and current_title != clone_state.source_title)
    avatar_drifted = (
        photo_id is not None
        and clone_state.avatar_for(source_entity.id) is not None
        and clone_state.avatar_for(source_entity.id) != photo_id
    )
    if not (force_check or title_drifted or avatar_drifted):
        return False

    changed = False
    if title_drifted:
        new_dest_title = attribution.destination_title(current_title)
        if getattr(destination, "title", None) != new_dest_title:
            safety.append_audit(
                "clone-sync-title-drift",
                account_alias,
                {"clone_id": clone_state.clone_id, "title": new_dest_title},
            )
            try:
                await tg(
                    functions.channels.EditTitleRequest(
                        channel=destination, title=new_dest_title
                    )
                )
                destination.title = new_dest_title
                changed = True
            except telethon_errors.ChatNotModifiedError:
                pass
        clone_state.source_title = current_title
        clone_state.destination_title = getattr(destination, "title", new_dest_title)
        state.save(clone_state)

    if force_check or avatar_drifted:
        try:
            await init_peers.copy_profile(
                tg, source_entity, destination, account_alias, clone_state
            )
            changed = True
        except NOT_REFUSALS:
            raise
        except Exception as exc:
            note(f"warning: clone profile drift sync skipped: {exc}")
    return changed
