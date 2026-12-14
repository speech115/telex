"""Dialog state commands: mark-read, mark-unread, mute, pin, archive."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import chatref, safety
from tgcli.errors import NotFoundError

_MUTE_FOREVER = datetime(2038, 1, 19, tzinfo=UTC)
_UNMUTE_AT = datetime(1970, 1, 1, tzinfo=UTC)


def _chat_summary(entity: Any) -> dict[str, Any]:
    return {
        "id": entity.id,
        "marked_id": chatref.marked_peer_id(entity),
        "name": chatref.display_name(entity),
    }


async def _resolve_dialog(tg: Any, chat: str) -> tuple[Any, Any]:
    try:
        entity = await chatref.resolve(tg, chat)
        peer = await chatref.resolve_input(
            tg, chat, expected_peer_id=chatref.marked_peer_id(entity), entity=entity
        )
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    return entity, peer


async def mark_read(
    tg: Any, chat: str, *, account: str, max_id: int = 0
) -> dict[str, Any]:
    """Mark messages up to ``max_id`` (or latest when 0) as read."""
    entity, peer = await _resolve_dialog(tg, chat)
    summary = _chat_summary(entity)
    safety.append_audit(
        "dialog-mark-read", account, {"chat": summary, "max_id": max_id}
    )
    if isinstance(peer, types.InputPeerChannel):
        await tg(
            functions.channels.ReadHistoryRequest(
                channel=types.InputChannel(peer.channel_id, peer.access_hash),
                max_id=max_id,
            )
        )
    else:
        await tg(functions.messages.ReadHistoryRequest(peer=peer, max_id=max_id))
    safety.append_audit(
        "dialog-mark-read-result", account, {"chat": summary, "status": "read"}
    )
    return {"chat": summary, "status": "read", "max_id": max_id}


async def mark_unread(tg: Any, chat: str, *, account: str) -> dict[str, Any]:
    """Mark a dialog as unread."""
    entity, peer = await _resolve_dialog(tg, chat)
    summary = _chat_summary(entity)
    safety.append_audit("dialog-mark-unread", account, {"chat": summary})
    await tg(
        functions.messages.MarkDialogUnreadRequest(
            peer=types.InputDialogPeer(peer=peer), unread=True
        )
    )
    safety.append_audit(
        "dialog-mark-unread-result", account, {"chat": summary, "status": "unread"}
    )
    return {"chat": summary, "status": "unread"}


async def mute_dialog(
    tg: Any,
    chat: str,
    *,
    account: str,
    until: datetime | None = None,
    unmute: bool = False,
) -> dict[str, Any]:
    """Mute or unmute notifications for a dialog."""
    entity, peer = await _resolve_dialog(tg, chat)
    summary = _chat_summary(entity)
    mute_until = _UNMUTE_AT if unmute else (until or _MUTE_FOREVER)
    safety.append_audit(
        "dialog-mute",
        account,
        {
            "chat": summary,
            "unmute": unmute,
            "until": None if unmute else mute_until.isoformat(),
        },
    )
    await tg(
        functions.account.UpdateNotifySettingsRequest(
            peer=types.InputNotifyPeer(peer=peer),
            settings=types.InputPeerNotifySettings(
                mute_until=mute_until,
                silent=not unmute,
            ),
        )
    )
    status = "unmuted" if unmute else "muted"
    safety.append_audit(
        "dialog-mute-result", account, {"chat": summary, "status": status}
    )
    result: dict[str, Any] = {"chat": summary, "status": status}
    if not unmute:
        result["until"] = mute_until.isoformat()
    return result


async def pin_dialog(
    tg: Any, chat: str, *, account: str, unpin: bool = False
) -> dict[str, Any]:
    """Pin or unpin a dialog in the chat list."""
    entity, peer = await _resolve_dialog(tg, chat)
    summary = _chat_summary(entity)
    safety.append_audit("dialog-pin", account, {"chat": summary, "unpin": unpin})
    await tg(
        functions.messages.ToggleDialogPinRequest(
            peer=types.InputDialogPeer(peer=peer), pinned=not unpin
        )
    )
    status = "unpinned" if unpin else "pinned"
    safety.append_audit(
        "dialog-pin-result", account, {"chat": summary, "status": status}
    )
    return {"chat": summary, "status": status}


async def archive_dialog(
    tg: Any, chat: str, *, account: str, unarchive: bool = False
) -> dict[str, Any]:
    """Move a dialog into or out of Telegram's Archive folder."""
    entity, peer = await _resolve_dialog(tg, chat)
    summary = _chat_summary(entity)
    folder_id = 0 if unarchive else 1
    safety.append_audit(
        "dialog-archive", account, {"chat": summary, "folder_id": folder_id}
    )
    await tg(
        functions.folders.EditPeerFoldersRequest(
            folder_peers=[types.InputFolderPeer(peer=peer, folder_id=folder_id)]
        )
    )
    status = "unarchived" if unarchive else "archived"
    safety.append_audit(
        "dialog-archive-result", account, {"chat": summary, "status": status}
    )
    return {"chat": summary, "status": status, "folder_id": folder_id}
