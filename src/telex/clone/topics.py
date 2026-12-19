"""Forum destinations and topic maps for forum clones."""

from __future__ import annotations

from typing import Any, TypeGuard

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex import confirm, pace, safety
from telex.clone import journal, progress, state
from telex.errors import PolicyError
from telex.output import note
from telex.tg_errors import NOT_REFUSALS

GENERAL_TOPIC_ID = 1
_TOPICS_PAGE_LIMIT = 100
_TL_INT_MAX = 2_147_483_647


def _valid_topic_id(topic_id: object) -> TypeGuard[int]:
    return type(topic_id) is int and 0 < topic_id <= _TL_INT_MAX


def dest_topic_id_for(clone_state, source_topic_id: int) -> int | None:
    if source_topic_id == GENERAL_TOPIC_ID:
        return GENERAL_TOPIC_ID
    return clone_state.topic_dest_for(source_topic_id)


def is_forum_destination(entity, *, title: str | None = None) -> bool:
    active = any(
        getattr(item, "active", False)
        for item in (getattr(entity, "usernames", None) or ())
    )
    return bool(
        (title is None or getattr(entity, "title", None) == title)
        and getattr(entity, "creator", False)
        and getattr(entity, "megagroup", False)
        and not getattr(entity, "broadcast", False)
        and getattr(entity, "username", None) is None
        and not active
    )


def create_request(marker: str):
    return functions.channels.CreateChannelRequest(
        title=marker, about="", broadcast=False, megagroup=True
    )


async def ensure_forum(mutate, destination, source) -> None:
    if not getattr(destination, "forum", False):
        await mutate(
            functions.channels.ToggleForumRequest(
                channel=destination,
                enabled=True,
                tabs=bool(getattr(source, "forum_tabs", False)),
                sidebar=bool(getattr(source, "forum_sidebar", False)),
            )
        )
        destination.forum = True


async def create_topic(
    mutate,
    destination,
    clone_state,
    source_topic_id,
    *,
    account_alias: str,
    title: str,
    icon_color=None,
    icon_emoji_id=None,
    title_missing: bool | None = None,
) -> int:
    random_id = confirm.random_id()
    missing = True if title_missing else None
    request = functions.messages.CreateForumTopicRequest(
        peer=destination,
        title=title,
        title_missing=missing,
        random_id=random_id,
        icon_color=icon_color,
        icon_emoji_id=icon_emoji_id,
    )
    safety.append_audit(
        "clone-sync-topic",
        account_alias,
        {
            "clone_id": clone_state.clone_id,
            "source_topic_id": source_topic_id,
        },
    )
    journal.begin(
        clone_state,
        "posts",
        "topic",
        [source_topic_id],
        random_ids=[random_id],
        title=title,
    )
    try:
        response = await mutate(request)
    except (
        telethon_errors.PremiumAccountRequiredError,
        telethon_errors.DocumentInvalidError,
        telethon_errors.ChatAdminRequiredError,
        telethon_errors.BadRequestError,
    ) as exc:
        if icon_emoji_id is None or not _icon_emoji_refusal(exc):
            raise
        note(
            f"warning: clone forum topic {source_topic_id} custom icon skipped "
            f"({exc}); creating topic with default icon"
        )
        fallback = functions.messages.CreateForumTopicRequest(
            peer=destination,
            title=title,
            title_missing=missing,
            random_id=random_id,
            icon_color=icon_color,
            icon_emoji_id=None,
        )
        response = await mutate(fallback)
    [destination_topic_id] = confirm.confirmed_ids(
        response, [random_id], what="the complete cloned batch"
    )
    clone_state.record_topic(source_topic_id, destination_topic_id)
    journal.settle(clone_state, "posts")
    state.save(clone_state)
    return destination_topic_id


def _icon_emoji_refusal(exc: Exception) -> bool:
    if isinstance(
        exc,
        (
            telethon_errors.PremiumAccountRequiredError,
            telethon_errors.DocumentInvalidError,
        ),
    ):
        return True
    message = str(getattr(exc, "message", "") or exc).upper()
    return any(
        token in message for token in ("ICON", "EMOJI", "PREMIUM", "DOCUMENT_INVALID")
    )


def _is_not_modified(exc: Exception) -> bool:
    if isinstance(
        exc,
        (telethon_errors.ChatNotModifiedError, telethon_errors.MessageNotModifiedError),
    ):
        return True
    message = str(getattr(exc, "message", "") or exc).upper()
    return "NOT_MODIFIED" in message


def _is_pinned_limit_error(exc: Exception) -> bool:
    if isinstance(exc, telethon_errors.PinnedDialogsTooMuchError):
        return True
    message = str(getattr(exc, "message", "") or exc).upper()
    return "PINNED_TOO_MUCH" in message or "PINNED_DIALOGS_TOO_MUCH" in message


def _valid_topic_item(item: Any, source_topic_id: int) -> bool:
    if getattr(item, "id", None) != source_topic_id:
        return False
    title = getattr(item, "title", None)
    if not isinstance(title, str):
        return False
    return bool(title) or bool(getattr(item, "title_missing", False))


def topic_id_of(message) -> int:
    header = getattr(message, "reply_to", None)
    if header is None or not getattr(header, "forum_topic", False):
        return GENERAL_TOPIC_ID
    topic_id = header.reply_to_top_id
    topic_id = header.reply_to_msg_id if topic_id is None else topic_id
    if type(topic_id) is not int or not 0 < topic_id <= 2_147_483_647:
        raise PolicyError("clone topic id is invalid")
    return topic_id


def placement_only(header) -> bool:
    return bool(
        header is not None
        and getattr(header, "forum_topic", False)
        and header.reply_to_top_id is None
        and not any(
            getattr(header, k, None)
            for k in ("reply_from", "reply_media", "quote_text", "quote_rich")
        )
    )


async def ensure_topic(
    mutate,
    source,
    destination,
    clone_state,
    source_topic_id: int,
    counters: dict,
    *,
    account_alias: str,
) -> int:
    if source_topic_id == GENERAL_TOPIC_ID:
        return GENERAL_TOPIC_ID
    known = clone_state.topic_dest_for(source_topic_id)
    if known is not None:
        return known
    response = await mutate(
        functions.messages.GetForumTopicsByIDRequest(
            peer=source, topics=[source_topic_id]
        )
    )
    found = [
        item
        for item in getattr(response, "topics", ())
        if _valid_topic_item(item, source_topic_id)
    ]
    if len(found) != 1:
        raise PolicyError("Telegram did not return exactly one valid topic")
    counters["topics_created"] += 1
    return await create_topic(
        mutate,
        destination,
        clone_state,
        source_topic_id,
        account_alias=account_alias,
        title=found[0].title,
        icon_color=getattr(found[0], "icon_color", None),
        icon_emoji_id=getattr(found[0], "icon_emoji_id", None),
        title_missing=getattr(found[0], "title_missing", None),
    )


def place(reply_to, destination_topic_id: int):
    if destination_topic_id == GENERAL_TOPIC_ID:
        return reply_to
    if reply_to is None:
        return types.InputReplyToMessage(reply_to_msg_id=destination_topic_id)
    reply_to.top_msg_id = destination_topic_id
    return reply_to


async def edit_topic(
    mutate,
    destination,
    clone_state,
    source_topic_id: int,
    *,
    account_alias: str,
    title: str | None = None,
    icon_emoji_id: int | None = None,
    closed: bool | None = None,
    hidden: bool | None = None,
) -> bool:
    """Mirror a forum topic rename, close, hide, or icon change onto destination."""
    dest_topic_id = dest_topic_id_for(clone_state, source_topic_id)
    if dest_topic_id is None:
        return False
    if source_topic_id != GENERAL_TOPIC_ID and hidden is not None:
        note(
            f"warning: clone forum topic {source_topic_id} hidden state skipped "
            "(Telegram only allows hiding the General topic)"
        )
        hidden = None
    if all(v is None for v in (title, icon_emoji_id, closed, hidden)):
        return False
    request = functions.messages.EditForumTopicRequest(
        peer=destination,
        topic_id=dest_topic_id,
        title=title,
        icon_emoji_id=icon_emoji_id,
        closed=closed,
        hidden=hidden,
    )
    safety.append_audit(
        "clone-sync-topic-edit",
        account_alias,
        {"clone_id": clone_state.clone_id, "source_topic_id": source_topic_id},
    )
    try:
        await mutate(request)
    except telethon_errors.ChatNotModifiedError:
        return False
    except (
        telethon_errors.PremiumAccountRequiredError,
        telethon_errors.DocumentInvalidError,
        telethon_errors.ChatAdminRequiredError,
        telethon_errors.BadRequestError,
    ) as exc:
        if _is_not_modified(exc):
            return False
        if icon_emoji_id is None or not _icon_emoji_refusal(exc):
            raise
        if all(v is None for v in (title, closed, hidden)):
            return False
        fallback = functions.messages.EditForumTopicRequest(
            peer=destination,
            topic_id=dest_topic_id,
            title=title,
            icon_emoji_id=None,
            closed=closed,
            hidden=hidden,
        )
        try:
            await mutate(fallback)
        except telethon_errors.ChatNotModifiedError:
            return False
        except telethon_errors.BadRequestError as fallback_exc:
            if _is_not_modified(fallback_exc):
                return False
            raise
    return True


async def _list_forum_topics(tg, peer) -> tuple[list[Any], bool]:
    if pace.exhausted():
        return [], False
    page_pace = pace.Pace(pace.PAGE_WAIT_S, free=1)
    collected: list[Any] = []
    seen_ids: set[int] = set()
    offset_date = None
    offset_id = 0
    offset_topic = 0
    last_cursor: tuple[Any, int, int] | None = None
    while True:
        if pace.exhausted():
            return collected, False
        request = functions.messages.GetForumTopicsRequest(
            peer=peer,
            offset_date=offset_date,
            offset_id=offset_id,
            offset_topic=offset_topic,
            limit=_TOPICS_PAGE_LIMIT,
        )
        response = await page_pace.call(lambda req=request: tg(req))
        page_topics = list(getattr(response, "topics", ()) or ())
        if not page_topics:
            break
        added = 0
        for item in page_topics:
            if isinstance(item, types.ForumTopicDeleted):
                continue
            tid = getattr(item, "id", None)
            if _valid_topic_id(tid) and tid not in seen_ids:
                seen_ids.add(tid)
                collected.append(item)
                added += 1
        total = getattr(response, "count", None)
        if len(page_topics) < _TOPICS_PAGE_LIMIT or (
            isinstance(total, int) and total > 0 and len(collected) >= total
        ):
            break
        if added == 0:
            return collected, False
        last = page_topics[-1]
        last_id = getattr(last, "id", 0) or 0
        top_msg_id = getattr(last, "top_message", 0) or 0
        msg_dates = {
            getattr(m, "id", None): getattr(m, "date", None)
            for m in (getattr(response, "messages", ()) or ())
        }
        next_date = msg_dates.get(top_msg_id) or getattr(last, "date", None)
        cursor = (next_date, top_msg_id, last_id)
        if cursor == last_cursor or last_id == 0:
            return collected, False
        last_cursor = cursor
        offset_date, offset_id, offset_topic = cursor
    return collected, not pace.exhausted()


async def _safe_list_forum_topics(tg, peer, warn) -> tuple[list[Any], bool]:
    try:
        return await _list_forum_topics(tg, peer)
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as exc:
        warn(f"warning: clone forum topic state sync skipped ({exc})")
        return [], False


def _plan_topic_sync(
    source_topics: list[Any],
    dest_topics: list[Any],
    clone_state,
    warn,
) -> tuple[
    list[tuple[int, int]], list[tuple[int, bool | None, bool | None]], list[int]
]:
    dest_by_id = {
        item.id: item
        for item in dest_topics
        if _valid_topic_id(getattr(item, "id", None))
    }
    initial_dest_pinned = [
        item.id
        for item in dest_topics
        if _valid_topic_id(getattr(item, "id", None))
        and bool(getattr(item, "pinned", False))
    ]
    desired_pinned: list[tuple[int, int]] = []
    seen_desired: set[int] = set()
    state_edits: list[tuple[int, bool | None, bool | None]] = []

    for src in source_topics:
        src_id = getattr(src, "id", None)
        if not _valid_topic_id(src_id):
            continue
        src_pinned = bool(getattr(src, "pinned", False))
        src_closed = bool(getattr(src, "closed", False))
        src_hidden = bool(getattr(src, "hidden", False))
        dst_id = dest_topic_id_for(clone_state, src_id)
        if dst_id is None:
            active = [
                label
                for label, flag in (
                    ("pinned", src_pinned),
                    ("closed", src_closed),
                    ("hidden", src_hidden),
                )
                if flag
            ]
            if active:
                warn(
                    f"warning: clone forum topic {src_id} {'/'.join(active)} "
                    "state skipped (topic is not mapped on destination)"
                )
            continue
        dst = dest_by_id.get(dst_id)
        if dst is None:
            if src_pinned or src_closed or src_hidden:
                warn(
                    f"warning: clone forum topic {src_id} -> {dst_id} state "
                    "skipped (destination topic not found)"
                )
            continue
        dst_closed = bool(getattr(dst, "closed", False))
        want_closed = src_closed if src_closed != dst_closed else None
        want_hidden = None
        if src_id == GENERAL_TOPIC_ID:
            dst_hidden = bool(getattr(dst, "hidden", False))
            if src_hidden != dst_hidden:
                want_hidden = src_hidden
        elif src_hidden:
            warn(
                f"warning: clone forum topic {src_id} hidden state skipped "
                "(Telegram only allows hiding the General topic)"
            )
        if want_closed is not None or want_hidden is not None:
            state_edits.append((src_id, want_closed, want_hidden))
        if src_pinned and dst_id not in seen_desired:
            seen_desired.add(dst_id)
            desired_pinned.append((src_id, dst_id))

    return desired_pinned, state_edits, initial_dest_pinned


async def _pin_missing_topics(
    mutate,
    destination,
    clone_state,
    desired_pinned: list[tuple[int, int]],
    initial_dest_pinned: list[int],
    topic_pace: pace.Pace,
    account_alias: str,
    warn,
) -> tuple[set[int], set[int], int]:
    current_pinned_set = set(initial_dest_pinned)
    pinned_now: set[int] = set()
    pinned_count = 0
    hit_limit = False

    for src_id, dst_id in desired_pinned:
        if dst_id in current_pinned_set:
            continue
        if pace.exhausted():
            break
        if hit_limit:
            warn(
                f"warning: clone forum topic {src_id} -> {dst_id} pin skipped "
                "(destination pinned topic limit reached while preserving "
                "existing pins)"
            )
            continue

        async def _pin_topic(src: int = src_id, dst: int = dst_id) -> bool:
            if pace.exhausted():
                return False
            safety.append_audit(
                "clone-sync-topic-pin",
                account_alias,
                {
                    "clone_id": clone_state.clone_id,
                    "source_topic_id": src,
                    "destination_topic_id": dst,
                },
            )
            await mutate(
                functions.messages.UpdatePinnedForumTopicRequest(
                    peer=destination,
                    topic_id=dst,
                    pinned=True,
                )
            )
            progress.confirmed("topic-pin", dst)
            return True

        try:
            sent = await topic_pace.call(_pin_topic)
        except NOT_REFUSALS:
            raise
        except telethon_errors.RPCError as exc:
            if _is_not_modified(exc):
                current_pinned_set.add(dst_id)
                continue
            if _is_pinned_limit_error(exc):
                hit_limit = True
                warn(
                    f"warning: clone forum topic {src_id} -> {dst_id} pin "
                    f"skipped ({exc}; destination pinned topic limit reached "
                    "while preserving existing pins)"
                )
                continue
            warn(f"warning: clone forum topic {src_id} -> {dst_id} pin skipped ({exc})")
            continue
        if not sent:
            break
        current_pinned_set.add(dst_id)
        pinned_now.add(dst_id)
        pinned_count += 1

    return current_pinned_set, pinned_now, pinned_count


async def _reorder_pinned_topics(
    mutate,
    destination,
    clone_state,
    desired_pinned: list[tuple[int, int]],
    initial_dest_pinned: list[int],
    current_pinned_set: set[int],
    pinned_now: set[int],
    topic_pace: pace.Pace,
    account_alias: str,
    warn,
) -> bool:
    desired_present = [
        dst_id for _, dst_id in desired_pinned if dst_id in current_pinned_set
    ]
    desired_set = set(desired_present)
    preserved_manual = [tid for tid in initial_dest_pinned if tid not in desired_set]
    target_order = [*desired_present, *preserved_manual]
    relative_initial = [tid for tid in initial_dest_pinned if tid in desired_set]
    need_reorder = len(desired_present) >= 2 and (
        bool(pinned_now) or relative_initial != desired_present
    )
    if not need_reorder or pace.exhausted():
        return False

    async def _reorder_topics() -> bool:
        if pace.exhausted():
            return False
        safety.append_audit(
            "clone-sync-topic-reorder",
            account_alias,
            {"clone_id": clone_state.clone_id, "order": target_order},
        )
        await mutate(
            functions.messages.ReorderPinnedForumTopicsRequest(
                peer=destination,
                order=target_order,
                force=False,
            )
        )
        progress.confirmed("topic-order", destination.id)
        return True

    try:
        return await topic_pace.call(_reorder_topics)
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as exc:
        if not _is_not_modified(exc):
            warn(f"warning: clone forum pinned topic reorder skipped ({exc})")
        return False


async def _apply_topic_state_edits(
    mutate,
    destination,
    clone_state,
    state_edits: list[tuple[int, bool | None, bool | None]],
    topic_pace: pace.Pace,
    account_alias: str,
    counters: dict[str, int] | None,
    warn,
) -> int:
    edited_count = 0
    for src_id, want_closed, want_hidden in state_edits:
        if pace.exhausted():
            break

        async def _edit_state(
            src: int = src_id,
            closed_val: bool | None = want_closed,
            hidden_val: bool | None = want_hidden,
        ) -> bool:
            if pace.exhausted():
                return False
            return await edit_topic(
                mutate,
                destination,
                clone_state,
                src,
                account_alias=account_alias,
                closed=closed_val,
                hidden=hidden_val,
            )

        try:
            changed = await topic_pace.call(_edit_state)
        except NOT_REFUSALS:
            raise
        except telethon_errors.RPCError as exc:
            warn(f"warning: clone forum topic {src_id} state edit skipped ({exc})")
            continue
        if changed:
            edited_count += 1
            if counters is not None:
                counters["topics_edited"] = counters.get("topics_edited", 0) + 1
    return edited_count


async def sync_topic_states(
    tg,
    source,
    destination,
    clone_state,
    mutate,
    *,
    account_alias: str,
    counters: dict[str, int] | None = None,
    pins: bool = True,
    states: bool = True,
) -> dict[str, Any]:
    """Mirror forum topic pinned state, pinned order, closed, and General hidden.

    Never unpins topics on destination (preserves hand-set pinned topics) and
    uses ``force=False`` on ``ReorderPinnedForumTopicsRequest``. Intended to run
    after message backfill and message pinning so closed topics do not block
    backfill.
    """
    warnings: list[str] = []

    def _warn(message: str) -> None:
        note(message)
        warnings.append(message)

    source_topics, completed = await _safe_list_forum_topics(tg, source, _warn)
    if not completed or not source_topics:
        return {"edited": 0, "pinned": 0, "reordered": False, "warnings": warnings}

    dest_topics, completed = await _safe_list_forum_topics(tg, destination, _warn)
    if not completed:
        return {"edited": 0, "pinned": 0, "reordered": False, "warnings": warnings}

    desired_pinned, state_edits, initial_dest_pinned = _plan_topic_sync(
        source_topics, dest_topics, clone_state, _warn
    )
    topic_pace = pace.Pace(
        pace.SEND_INTERVAL_S,
        min_interval=pace.SEND_MIN_INTERVAL_S,
        max_interval=pace.SEND_MAX_INTERVAL_S,
        bucket="send",
        account_alias=account_alias,
    )
    pinned_count = 0
    reordered = False
    if pins:
        current_pinned_set, pinned_now, pinned_count = await _pin_missing_topics(
            mutate,
            destination,
            clone_state,
            desired_pinned,
            initial_dest_pinned,
            topic_pace,
            account_alias,
            _warn,
        )
        reordered = await _reorder_pinned_topics(
            mutate,
            destination,
            clone_state,
            desired_pinned,
            initial_dest_pinned,
            current_pinned_set,
            pinned_now,
            topic_pace,
            account_alias,
            _warn,
        )
    edited_count = await _apply_topic_state_edits(
        mutate,
        destination,
        clone_state,
        state_edits if states else [],
        topic_pace,
        account_alias,
        counters,
        _warn,
    )
    return {
        "edited": edited_count,
        "pinned": pinned_count,
        "reordered": reordered,
        "warnings": warnings,
    }
