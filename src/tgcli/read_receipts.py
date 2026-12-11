"""Read-receipt watermarks, derived read state, and on-demand read-by lookups."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl import functions, types

from tgcli.tg_errors import RUN_ABORTING_ERRORS

_INPUT_PEER_TYPES = (
    types.InputPeerEmpty,
    types.InputPeerSelf,
    types.InputPeerChat,
    types.InputPeerUser,
    types.InputPeerChannel,
    types.InputPeerUserFromMessage,
    types.InputPeerChannelFromMessage,
)

_RPC_MESSAGE_MAP: dict[str, tuple[str, str | None]] = {
    "USER_PRIVACY_RESTRICTED": ("unavailable", "privacy_restricted"),
    "YOUR_PRIVACY_RESTRICTED": ("unavailable", "own_privacy_restricted"),
    "CHAT_TOO_BIG": ("unavailable", "chat_too_big"),
    "MESSAGE_TOO_OLD": ("unavailable", "expired"),
    "MSG_TOO_OLD": ("unavailable", "expired"),
    "MESSAGE_NOT_READ": ("unread", None),
    "USER_NOT_PARTICIPANT": ("unavailable", "permission_denied"),
    "CHAT_ADMIN_REQUIRED": ("unavailable", "permission_denied"),
    "MESSAGE_ID_INVALID": ("unavailable", "message_unavailable"),
    "MSG_ID_INVALID": ("unavailable", "message_unavailable"),
    "PEER_ID_INVALID": ("unavailable", "peer_unavailable"),
    "CHAT_ID_INVALID": ("unavailable", "peer_unavailable"),
}

_RPC_TYPE_MAP: tuple[tuple[type[BaseException], tuple[str, str | None]], ...] = (
    (telethon_errors.UserPrivacyRestrictedError, ("unavailable", "privacy_restricted")),
    (telethon_errors.ChatTooBigError, ("unavailable", "chat_too_big")),
    (telethon_errors.MsgTooOldError, ("unavailable", "expired")),
    (telethon_errors.UserNotParticipantError, ("unavailable", "permission_denied")),
    (telethon_errors.ChatAdminRequiredError, ("unavailable", "permission_denied")),
    (telethon_errors.MessageIdInvalidError, ("unavailable", "message_unavailable")),
    (telethon_errors.PeerIdInvalidError, ("unavailable", "peer_unavailable")),
    (telethon_errors.ChatIdInvalidError, ("unavailable", "peer_unavailable")),
)


@dataclass(frozen=True, slots=True)
class ReadWatermarks:
    """Inbox and outbox read watermark message IDs for one dialog."""

    read_inbox_max_id: int | None = None
    read_outbox_max_id: int | None = None


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def watermarks_from_dialog(dialog_obj: object) -> ReadWatermarks:
    """Extract inbox and outbox read watermarks from a Telegram Dialog object."""
    if dialog_obj is None:
        return ReadWatermarks()
    return ReadWatermarks(
        read_inbox_max_id=_non_negative_int(
            getattr(dialog_obj, "read_inbox_max_id", None)
        ),
        read_outbox_max_id=_non_negative_int(
            getattr(dialog_obj, "read_outbox_max_id", None)
        ),
    )


def is_broadcast_entity(entity: object) -> bool:
    """True when the Telegram entity is a broadcast channel rather than a megagroup."""
    return bool(getattr(entity, "broadcast", False)) and not bool(
        getattr(entity, "megagroup", False)
    )


def is_broadcast_kind(kind: str | None) -> bool:
    """True when an archive dialog kind represents a broadcast channel."""
    return kind in ("channel", "broadcast")


def message_read_status(
    message: dict[str, Any],
    watermarks: ReadWatermarks | None,
    *,
    is_broadcast: bool = False,
) -> bool | None:
    """Derive whether a message has been read from dialog watermarks."""
    if watermarks is None:
        return None
    msg_id = message.get("id")
    if isinstance(msg_id, bool) or not isinstance(msg_id, int):
        return None
    if message.get("outgoing"):
        if is_broadcast or watermarks.read_outbox_max_id is None:
            return None
        return msg_id <= watermarks.read_outbox_max_id
    if watermarks.read_inbox_max_id is None:
        return None
    return msg_id <= watermarks.read_inbox_max_id


def attach_dialog_watermarks(
    dialog: dict[str, Any],
    watermarks: ReadWatermarks | None,
) -> dict[str, Any]:
    """Return a copy of dialog metadata with inbox and outbox read watermarks."""
    return {
        **dialog,
        "read_inbox_max_id": (
            watermarks.read_inbox_max_id if watermarks is not None else None
        ),
        "read_outbox_max_id": (
            watermarks.read_outbox_max_id if watermarks is not None else None
        ),
    }


def annotate_message(
    message: dict[str, Any],
    watermarks: ReadWatermarks | None,
    *,
    is_broadcast: bool = False,
) -> dict[str, Any]:
    """Return a copy of a serialized message annotated with derived read state."""
    return {
        **message,
        "read": message_read_status(message, watermarks, is_broadcast=is_broadcast),
    }


async def _resolve_input_peer(tg: Any, peer: Any) -> Any:
    if isinstance(peer, _INPUT_PEER_TYPES):
        return peer
    try:
        return telethon_utils.get_input_peer(peer)
    except TypeError:
        return await tg.get_input_entity(peer)


async def fetch_peer_watermarks(tg: Any, peer: Any) -> ReadWatermarks | None:
    """Fetch inbox and outbox read watermarks for one peer via GetPeerDialogsRequest."""
    try:
        input_peer = await _resolve_input_peer(tg, peer)
        result = await tg(
            functions.messages.GetPeerDialogsRequest(
                peers=[types.InputDialogPeer(peer=input_peer)]
            )
        )
    except RUN_ABORTING_ERRORS:
        raise
    except Exception:
        return None
    dialogs = getattr(result, "dialogs", None) or ()
    if not dialogs:
        return None
    return watermarks_from_dialog(dialogs[0])


def _format_read_date(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return dt.isoformat()
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return datetime.fromtimestamp(raw, tz=UTC).isoformat()
    return None


def _is_group_entity(entity: object) -> bool:
    if isinstance(entity, (types.Chat, types.ChatForbidden)):
        return True
    if getattr(entity, "megagroup", False):
        return True
    return (
        not isinstance(entity, types.User)
        and getattr(entity, "title", None) is not None
        and not is_broadcast_entity(entity)
    )


def _rpc_error_result(exc: telethon_errors.RPCError) -> dict[str, Any]:
    code = str(getattr(exc, "message", "") or "").upper()
    mapped = _RPC_MESSAGE_MAP.get(code)
    if mapped is None:
        for exc_type, entry in _RPC_TYPE_MAP:
            if isinstance(exc, exc_type):
                mapped = entry
                break
    if mapped is None:
        fallback = (getattr(exc, "message", None) or type(exc).__name__).lower()
        mapped = ("unavailable", fallback)
    status, reason = mapped
    if reason is None:
        return {"status": status}
    return {"status": status, "reason": reason}


def _parse_participants(raw: object) -> list[dict[str, Any]]:
    participants: list[dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return participants
    for item in raw:
        if hasattr(item, "user_id"):
            participants.append(
                {
                    "user_id": int(item.user_id),
                    "read_at": _format_read_date(getattr(item, "date", None)),
                }
            )
        elif isinstance(item, int) and not isinstance(item, bool):
            participants.append({"user_id": int(item), "read_at": None})
    return participants


async def fetch_message_read_by(
    tg: Any,
    entity: Any,
    message: dict[str, Any],
    *,
    peer: Any = None,
) -> dict[str, Any]:
    """Fetch exact read-receipt timestamp (outgoing DM) or readers list (group)."""
    if getattr(entity, "is_self", False):
        return {"status": "not_applicable", "reason": "saved_messages"}
    if is_broadcast_entity(entity):
        return {"status": "not_applicable", "reason": "broadcast_channel"}
    msg_id = message.get("id")
    if isinstance(msg_id, bool) or not isinstance(msg_id, int):
        return {"status": "unavailable", "reason": "message_unavailable"}
    is_group = _is_group_entity(entity)
    if not is_group and not message.get("outgoing"):
        return {"status": "not_applicable", "reason": "incoming_message"}
    target = peer if peer is not None else entity
    try:
        input_peer = await _resolve_input_peer(tg, target)
        if is_group:
            raw = await tg(
                functions.messages.GetMessageReadParticipantsRequest(
                    peer=input_peer,
                    msg_id=msg_id,
                )
            )
            return {"status": "ok", "participants": _parse_participants(raw)}
        result = await tg(
            functions.messages.GetOutboxReadDateRequest(
                peer=input_peer,
                msg_id=msg_id,
            )
        )
    except RUN_ABORTING_ERRORS:
        raise
    except telethon_errors.RPCError as exc:
        return _rpc_error_result(exc)
    except ValueError:
        return {"status": "unavailable", "reason": "peer_unavailable"}
    read_at = _format_read_date(getattr(result, "date", None))
    if read_at is not None:
        return {"status": "ok", "read_at": read_at}
    return {"status": "unread"}
