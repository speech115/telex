"""The common update cursor behind archive sync.

One ``updates.getDifference`` pass per run brings new and edited messages and,
above all, deletions in private chats, which arrive without a peer and only
through this cursor. Channels are not polled one by one: a channel that falls
behind shows up as ``channel_activity`` and archive sync reads it by
``min_id``. When Telegram answers ``differenceTooLong`` the cursor jumps to
the current state and the pass reports ``too_long``; archive sync then finds
the chats that moved through a dialog poll.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from telethon import errors as telethon_errors, utils
from telethon.tl import types
from telethon.tl.functions.updates import (
    GetChannelDifferenceRequest,
    GetDifferenceRequest,
    GetStateRequest,
)
from telethon.tl.types import (
    ChannelMessagesFilterEmpty,
    MessageEmpty,
    UpdateChannelTooLong,
    UpdateDeleteChannelMessages,
    UpdateDeleteMessages,
    UpdateEditChannelMessage,
    UpdateEditMessage,
    UpdateNewChannelMessage,
    UpdateNewMessage,
    UpdateReadChannelInbox,
    UpdateReadChannelOutbox,
    UpdateReadHistoryInbox,
    UpdateReadHistoryOutbox,
)
from telethon.tl.types.updates import (
    ChannelDifference,
    ChannelDifferenceEmpty,
    ChannelDifferenceTooLong,
    Difference,
    DifferenceEmpty,
    DifferenceSlice,
    DifferenceTooLong,
)

from telex.archive import scope as scope_mod
from telex.archive.changes_cursor import ChangesCursor
from telex.messages import message_to_dict
from telex.tg_errors import RUN_ABORTING_ERRORS

PTS_TOTAL_LIMIT = 100_000


def _peer_id(entity_or_peer) -> int:
    return int(utils.get_peer_id(entity_or_peer))


def _unix(dt) -> int:
    if dt is None:
        return 0
    if isinstance(dt, (int, float)):
        return int(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def _from_state(state) -> ChangesCursor:
    return ChangesCursor(
        pts=int(state.pts),
        qts=int(state.qts),
        date=_unix(state.date),
        seq=int(state.seq),
    )


def _bump_skipped(skipped: dict[str, int], name: str, n: int = 1) -> None:
    skipped[name] = skipped.get(name, 0) + n


def _message_event(kind: str, message, *, chats) -> dict:
    peer = (
        _peer_id(message.peer_id)
        if getattr(message, "peer_id", None) is not None
        else None
    )
    if isinstance(message, MessageEmpty) or not hasattr(message, "date"):
        return {
            "type": kind,
            "peer": peer,
            "message": {"id": getattr(message, "id", None)},
            "truncated": True,
        }
    entity = None
    if peer is not None:
        for chat in chats or ():
            try:
                if _peer_id(chat) == peer:
                    entity = chat
                    break
            except (TypeError, ValueError, AttributeError):
                continue
    return {
        "type": kind,
        "peer": peer,
        "message": message_to_dict(message, entity),
        "truncated": False,
    }


def _map_update(
    update,
    *,
    chats,
    skipped: dict,
    private_deletes: bool = False,
) -> list[dict]:
    if isinstance(update, (UpdateNewMessage, UpdateNewChannelMessage)):
        return [_message_event("message_new", update.message, chats=chats)]
    if isinstance(update, (UpdateEditMessage, UpdateEditChannelMessage)):
        return [_message_event("message_edit", update.message, chats=chats)]
    if isinstance(update, UpdateDeleteChannelMessages):
        peer = _peer_id(types.PeerChannel(update.channel_id))
        return [{"type": "message_delete", "peer": peer, "ids": list(update.messages)}]
    if isinstance(update, UpdateDeleteMessages):
        if private_deletes:
            return [
                {"type": "message_delete", "peer": None, "ids": list(update.messages)}
            ]
        _bump_skipped(skipped, type(update).__name__, len(update.messages) or 1)
        return []
    if isinstance(update, UpdateChannelTooLong):
        peer = _peer_id(types.PeerChannel(update.channel_id))
        return [{"type": "channel_activity", "peer": peer}]
    if isinstance(update, (UpdateReadHistoryInbox, UpdateReadChannelInbox)):
        peer = (
            _peer_id(types.PeerChannel(update.channel_id))
            if isinstance(update, UpdateReadChannelInbox)
            else _peer_id(update.peer)
        )
        return [
            {
                "type": "read_inbox",
                "peer": peer,
                "max_id": int(update.max_id),
                "still_unread_count": int(update.still_unread_count),
            }
        ]
    if isinstance(update, (UpdateReadHistoryOutbox, UpdateReadChannelOutbox)):
        peer = (
            _peer_id(types.PeerChannel(update.channel_id))
            if isinstance(update, UpdateReadChannelOutbox)
            else _peer_id(update.peer)
        )
        return [
            {
                "type": "read_outbox",
                "peer": peer,
                "max_id": int(update.max_id),
            }
        ]
    _bump_skipped(skipped, type(update).__name__)
    return []


def _map_difference_events(
    result,
    *,
    skipped: dict,
    private_deletes: bool = False,
) -> list[dict]:
    chats = list(getattr(result, "chats", None) or ())
    events = [
        _message_event("message_new", message, chats=chats)
        for message in getattr(result, "new_messages", None) or ()
    ]
    for update in getattr(result, "other_updates", None) or ():
        events.extend(
            _map_update(
                update,
                chats=chats,
                skipped=skipped,
                private_deletes=private_deletes,
            )
        )
    return events


def _extract_users(result) -> dict[int, dict[str, Any]]:
    extracted: dict[int, dict[str, Any]] = {}
    for user in getattr(result, "users", None) or ():
        uid = getattr(user, "id", None)
        if not isinstance(uid, int):
            continue
        title = scope_mod.entity_title(user)
        username = getattr(user, "username", None)
        extracted[uid] = {"title": title, "username": username}
    return extracted


CHANNEL_LOST_ERRORS = (
    telethon_errors.ChannelPrivateError,
    telethon_errors.ChannelInvalidError,
    telethon_errors.ChannelBannedError,
)


async def once(
    tg, cursor: ChangesCursor, *, private_deletes: bool = False
) -> tuple[dict, ChangesCursor, list]:
    """One difference pass. Returns document body, cursor, requests made.

    When ``private_deletes`` is true, ``UpdateDeleteMessages`` becomes
    ``message_delete`` events with ``peer: null`` (archive resolves peers
    from the local store). Without it they are skipped. ``interrupted`` holds
    the flood or connection error that cut the pass short after its first
    slice; the events and cursor then cover the slices read before it.
    """
    skipped: dict[str, int] = {}
    events: list[dict] = []
    users: dict[int, dict[str, Any]] = {}
    too_long = False
    requests: list = []
    interrupted: BaseException | None = None
    while True:
        request = GetDifferenceRequest(
            pts=cursor.pts,
            date=datetime.fromtimestamp(cursor.date, tz=UTC),
            qts=cursor.qts,
            pts_total_limit=PTS_TOTAL_LIMIT,
        )
        requests.append(request)
        try:
            result = await tg(request)
        except RUN_ABORTING_ERRORS as exc:
            if len(requests) == 1:
                raise
            interrupted = exc
            break
        if isinstance(result, DifferenceEmpty):
            cursor = replace(cursor, date=_unix(result.date), seq=int(result.seq))
            break
        if isinstance(result, DifferenceTooLong):
            too_long = True
            state_req = GetStateRequest()
            requests.append(state_req)
            cursor = _from_state(await tg(state_req))
            break
        if not isinstance(result, (Difference, DifferenceSlice)):
            _bump_skipped(skipped, type(result).__name__)
            break
        users.update(_extract_users(result))
        events.extend(
            _map_difference_events(
                result, skipped=skipped, private_deletes=private_deletes
            )
        )
        if isinstance(result, Difference):
            cursor = _from_state(result.state)
            break
        cursor = _from_state(result.intermediate_state)
    return (
        {
            "events": events,
            "users": users,
            "too_long": too_long,
            "skipped": skipped,
            "interrupted": interrupted,
        },
        cursor,
        requests,
    )


def _channel_page(
    events: list[dict[str, Any]], pts: int | None, *, final: bool, too_long: bool
) -> dict[str, Any]:
    return {"events": events, "pts": pts, "final": final, "too_long": too_long}


async def poll_channel(
    tg,
    input_channel,
    channel_pts: int,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """Read one ``updates.getChannelDifference`` page for a channel/supergroup.

    Unlike ``messages.getHistory``, channel difference carries edits and
    deletions alongside new messages. When Telegram answers
    ``channelDifferenceTooLong``, ``too_long`` is True and ``pts`` holds the
    dialog's current pts so the caller can fall back to history catch-up and
    re-anchor its cursor.
    """
    request = GetChannelDifferenceRequest(
        channel=input_channel,
        filter=ChannelMessagesFilterEmpty(),
        pts=channel_pts,
        limit=limit,
    )
    result = await tg(request)
    if isinstance(result, ChannelDifferenceEmpty):
        return _channel_page([], int(result.pts), final=True, too_long=False)
    if isinstance(result, ChannelDifference):
        return _channel_page(
            _map_difference_events(result, skipped={}),
            int(result.pts),
            final=bool(getattr(result, "final", True)),
            too_long=False,
        )
    if isinstance(result, ChannelDifferenceTooLong):
        pts = getattr(getattr(result, "dialog", None), "pts", None)
        return _channel_page(
            [], int(pts) if isinstance(pts, int) else None, final=False, too_long=True
        )
    return _channel_page([], channel_pts, final=True, too_long=False)


async def init_changes(tg) -> ChangesCursor:
    return _from_state(await tg(GetStateRequest()))
