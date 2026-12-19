import asyncio

from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl import functions, types

from telex import chatref, pace, safety
from telex.errors import NotFoundError
from telex.messages import dialog_name, message_to_dict
from telex.read_receipts import (
    annotate_message,
    attach_dialog_watermarks,
    fetch_message_read_by,
    fetch_peer_watermarks,
    is_broadcast_entity,
)


async def resolve_discussion_target(tg, peer, msg_id: int):
    """Resolve the linked discussion chat and root message id for a channel post."""
    try:
        res = await tg(
            functions.messages.GetDiscussionMessageRequest(peer=peer, msg_id=msg_id)
        )
    except (
        telethon_errors.MsgIdInvalidError,
        telethon_errors.ChannelPrivateError,
        telethon_errors.PeerIdInvalidError,
    ):
        raise NotFoundError(
            f"discussion thread not found for message: {msg_id}"
        ) from None
    messages = [
        item
        for item in (getattr(res, "messages", None) or ())
        if isinstance(getattr(item, "id", None), int)
    ]
    if not messages:
        raise NotFoundError(f"discussion thread not found for message: {msg_id}")
    root = min(messages, key=lambda item: item.id)
    root_peer = getattr(root, "peer_id", None)
    raw_chat_id = (
        telethon_utils.get_peer_id(root_peer, add_mark=False)
        if root_peer is not None
        else None
    )
    chats = list(getattr(res, "chats", None) or ())
    discussion_chat = (
        next(
            (item for item in chats if getattr(item, "id", None) == raw_chat_id),
            None,
        )
        if raw_chat_id is not None
        else None
    )
    if discussion_chat is None:
        raise NotFoundError(f"discussion chat not found for message: {msg_id}")
    safety.enforce_peer_allowed(chatref.marked_peer_id(discussion_chat))
    return discussion_chat, telethon_utils.get_input_peer(discussion_chat), root.id


def _is_self_target(chat: str, peer) -> bool:
    return (
        chat.strip().casefold() in ("me", "self")
        or isinstance(peer, types.InputPeerSelf)
        or bool(getattr(peer, "is_self", False))
    )


async def fetch_message(
    tg, chat: str, message_id: int, context: int = 0, *, read_by: bool = False
) -> dict:
    batch_ids = (
        [
            item
            for item in range(message_id - context, message_id + context + 1)
            if item > 0
        ]
        if context > 0
        else None
    )

    async def fetch(peer):
        async def collect():
            if batch_ids is not None:
                raw = await tg.get_messages(peer, ids=batch_ids)
                items = list(raw) if raw is not None else []
                by_id = {
                    item.id: item
                    for item in items
                    if item is not None and getattr(item, "id", None) is not None
                }
                target = by_id.get(message_id)
                neighbors = [
                    by_id[item_id]
                    for item_id in batch_ids
                    if item_id != message_id and item_id in by_id
                ]
                seen = getattr(target, "chat", None)
                if seen is None:
                    for item in neighbors:
                        seen = getattr(item, "chat", None)
                        if seen is not None:
                            break
                return (target, neighbors), seen
            message = await tg.get_messages(peer, ids=message_id)
            return (message, []), getattr(message, "chat", None)

        if _is_self_target(chat, peer):
            (target, neighbors), seen = await collect()
            watermarks = None
        else:
            ((target, neighbors), seen), watermarks = await asyncio.gather(
                collect(), fetch_peer_watermarks(tg, peer)
            )
        return (target, neighbors, watermarks, peer), seen

    try:
        (
            entity,
            (message, neighbors, watermarks, resolved_peer),
        ) = await chatref.resolve_with(tg, chat, fetch)
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    if message is None:
        raise NotFoundError(f"message not found: {message_id}")

    broadcast = is_broadcast_entity(entity)
    msg_dict = annotate_message(
        message_to_dict(message, entity), watermarks, is_broadcast=broadcast
    )
    data = {
        "dialog": attach_dialog_watermarks(
            {"id": entity.id, "name": dialog_name(entity, chat)}, watermarks
        ),
        "message": msg_dict,
    }
    if context > 0:
        data["context"] = [
            annotate_message(
                message_to_dict(item, entity), watermarks, is_broadcast=broadcast
            )
            for item in neighbors
        ]
    if read_by:
        data["read_by"] = await fetch_message_read_by(
            tg, entity, msg_dict, peer=resolved_peer
        )
    return data


async def fetch_messages(
    tg,
    chat: str,
    limit: int = 20,
    *,
    before_id: int | None = None,
    after_id: int | None = None,
    since=None,
    until=None,
    topic: int | None = None,
    comments_of: int | None = None,
) -> dict:
    if comments_of is not None:
        try:
            _, base_peer = await chatref.resolve_peer_fast(tg, chat)
            discussion_entity, target_peer, reply_to = await resolve_discussion_target(
                tg, base_peer, comments_of
            )
            found = []
            async for message in tg.iter_messages(
                target_peer,
                limit=limit,
                offset_id=before_id or 0,
                min_id=after_id or 0,
                offset_date=until,
                reply_to=reply_to,
                wait_time=pace.INTERACTIVE_PAGE_WAIT,
            ):
                if (
                    since is not None
                    and message.date is not None
                    and message.date < since
                ):
                    break
                found.append(message)
        except (ValueError, telethon_errors.ChannelPrivateError):
            raise NotFoundError(f"dialog not found: {chat!r}") from None
        entity = discussion_entity
        watermarks = None
    else:

        async def fetch(peer):
            async def collect():
                found_items = []
                seen = None
                async for message in tg.iter_messages(
                    peer,
                    limit=limit,
                    offset_id=before_id or 0,
                    min_id=after_id or 0,
                    offset_date=until,
                    reply_to=topic,
                    wait_time=pace.INTERACTIVE_PAGE_WAIT,
                ):
                    seen = seen or getattr(message, "chat", None)
                    if (
                        since is not None
                        and message.date is not None
                        and message.date < since
                    ):
                        break
                    found_items.append(message)
                return found_items, seen

            if topic is None and not _is_self_target(chat, peer):
                (found_items, seen), wm = await asyncio.gather(
                    collect(), fetch_peer_watermarks(tg, peer)
                )
            else:
                found_items, seen = await collect()
                wm = None
            return (found_items, wm, None), seen

        try:
            entity, (found, watermarks, discussion_entity) = await chatref.resolve_with(
                tg, chat, fetch
            )
        except (ValueError, telethon_errors.ChannelPrivateError):
            raise NotFoundError(f"dialog not found: {chat!r}") from None

    display_entity = discussion_entity or entity
    broadcast = is_broadcast_entity(display_entity)
    messages = [
        annotate_message(
            message_to_dict(message, display_entity),
            watermarks,
            is_broadcast=broadcast,
        )
        for message in found
    ]
    ids = [message["id"] for message in messages]
    result = {
        "dialog": attach_dialog_watermarks(
            {"id": display_entity.id, "name": dialog_name(display_entity, chat)},
            watermarks,
        ),
        "messages": messages,
        "page": {
            "oldest_id": min(ids) if ids else None,
            "newest_id": max(ids) if ids else None,
        },
    }
    if comments_of is not None:
        result["comments_of"] = comments_of
    return result
