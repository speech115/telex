"""Chat lifecycle and invite-link commands."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import chatref, safety, transfer
from tgcli.errors import NotFoundError, PolicyError
from tgcli.tg_errors import NOT_REFUSALS

_INVITE_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)(?P<hash>[A-Za-z0-9_-]+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_RAW_INVITE_RE = re.compile(r"^\+(?P<hash>[A-Za-z0-9_-]{8,})$")


def extract_invite_hash(target: str) -> str | None:
    """Return the Telegram invite hash if ``target`` is an invite link or +HASH."""
    cleaned = target.strip()
    if cleaned.startswith("tg://join"):
        parsed = urlparse(cleaned)
        values = parse_qs(parsed.query).get("invite")
        if values and values[0]:
            return values[0].strip()
        return None
    match = _INVITE_URL_RE.match(cleaned)
    if match:
        return match.group("hash")
    raw = _RAW_INVITE_RE.match(cleaned)
    if raw:
        return raw.group("hash")
    return None


def _chat_summary(entity: Any) -> dict[str, Any]:
    return {
        "id": entity.id,
        "marked_id": chatref.marked_peer_id(entity),
        "name": chatref.display_name(entity),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _invite_to_dict(invite: Any) -> dict[str, Any]:
    return {
        "link": getattr(invite, "link", None),
        "title": getattr(invite, "title", None),
        "permanent": bool(getattr(invite, "permanent", False)),
        "revoked": bool(getattr(invite, "revoked", False)),
        "request_needed": bool(getattr(invite, "request_needed", False)),
        "usage": getattr(invite, "usage", None),
        "usage_limit": getattr(invite, "usage_limit", None),
        "requested": getattr(invite, "requested", None),
        "date": _iso(getattr(invite, "date", None)),
        "expire_date": _iso(getattr(invite, "expire_date", None)),
    }


async def _resolve_chat(tg: Any, chat: str) -> tuple[Any, Any]:
    try:
        entity = await chatref.resolve(tg, chat)
        peer = await chatref.resolve_input(
            tg, chat, expected_peer_id=chatref.marked_peer_id(entity), entity=entity
        )
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    return entity, peer


async def _resolve_user_input(tg: Any, user_ref: str) -> Any:
    try:
        entity = await chatref.resolve(tg, user_ref)
        peer = await chatref.resolve_input(
            tg,
            user_ref,
            expected_peer_id=chatref.marked_peer_id(entity),
            entity=entity,
        )
    except ValueError:
        raise NotFoundError(f"user not found: {user_ref!r}") from None
    if isinstance(peer, types.InputPeerUser):
        return types.InputUser(peer.user_id, peer.access_hash)
    if isinstance(peer, types.InputPeerSelf):
        return types.InputUserSelf()
    raise PolicyError(f"expected a user reference, got {user_ref!r}")


def _extract_created_chat(result: Any) -> Any | None:
    if isinstance(result, types.messages.ChatInviteJoinResultOk):
        result = result.updates
    chats = getattr(result, "chats", None)
    if chats:
        return chats[0]
    inner = getattr(result, "updates", None)
    inner_chats = getattr(inner, "chats", None)
    if inner_chats:
        return inner_chats[0]
    return None


def _missing_invitee_ids(result: Any) -> list[int]:
    items = getattr(result, "missing_invitees", None) or ()
    return [
        int(item.user_id)
        for item in items
        if isinstance(getattr(item, "user_id", None), int)
    ]


async def join_chat(tg: Any, target: str, *, account: str) -> dict[str, Any]:
    """Join a chat or channel by invite link or public reference."""
    invite_hash = extract_invite_hash(target)
    if invite_hash is not None:
        safety.append_audit("chat-join", account, {"target": target, "via": "invite"})
        try:
            updates = await tg(functions.messages.ImportChatInviteRequest(invite_hash))
        except telethon_errors.InviteRequestSentError:
            safety.append_audit(
                "chat-join-result",
                account,
                {"target": target, "status": "request_sent"},
            )
            return {"target": target, "status": "request_sent"}
        except telethon_errors.UserAlreadyParticipantError:
            safety.append_audit(
                "chat-join-result",
                account,
                {"target": target, "status": "already_member"},
            )
            return {"target": target, "status": "already_member"}
        except telethon_errors.InviteHashExpiredError:
            raise PolicyError("invite link has expired") from None
        except telethon_errors.InviteHashInvalidError:
            raise NotFoundError(f"invalid invite link: {target!r}") from None
        if isinstance(updates, types.messages.ChatInviteJoinResultWebView):
            safety.append_audit(
                "chat-join-result",
                account,
                {
                    "target": target,
                    "status": "webview_required",
                    "bot_id": updates.bot_id,
                },
            )
            return {
                "target": target,
                "status": "webview_required",
                "bot_id": updates.bot_id,
                "query_id": updates.query_id,
            }
        joined = _extract_created_chat(updates)
        if joined is not None:
            try:
                safety.enforce_peer_allowed(chatref.marked_peer_id(joined))
            except PolicyError:
                safety.append_audit(
                    "chat-join-result",
                    account,
                    {"target": target, "status": "blocked_denied"},
                )
                raise
            summary = _chat_summary(joined)
        else:
            summary = None
        safety.append_audit(
            "chat-join-result",
            account,
            {"target": target, "status": "joined", "chat": summary},
        )
        result: dict[str, Any] = {"target": target, "status": "joined"}
        if summary is not None:
            result["chat"] = summary
        return result

    entity, peer = await _resolve_chat(tg, target)
    if not isinstance(peer, types.InputPeerChannel):
        raise PolicyError("chat join by handle supports channels and supergroups only")
    channel = types.InputChannel(peer.channel_id, peer.access_hash)
    safety.append_audit(
        "chat-join",
        account,
        {"target": target, "via": "channel", "chat": _chat_summary(entity)},
    )
    webview: types.messages.ChatInviteJoinResultWebView | None = None
    try:
        join_res = await tg(functions.channels.JoinChannelRequest(channel))
        if isinstance(join_res, types.messages.ChatInviteJoinResultWebView):
            webview = join_res
            status = "webview_required"
        else:
            status = "joined"
    except telethon_errors.InviteRequestSentError:
        status = "request_sent"
    except telethon_errors.UserAlreadyParticipantError:
        status = "already_member"
    summary = _chat_summary(entity)
    safety.append_audit(
        "chat-join-result", account, {"status": status, "chat": summary}
    )
    out: dict[str, Any] = {"target": target, "status": status, "chat": summary}
    if webview is not None:
        out["bot_id"] = webview.bot_id
        out["query_id"] = webview.query_id
    return out


async def leave_chat(tg: Any, chat: str, *, account: str) -> dict[str, Any]:
    """Leave a channel, supergroup, or basic group."""
    entity, peer = await _resolve_chat(tg, chat)
    summary = _chat_summary(entity)
    safety.append_audit("chat-leave", account, {"chat": summary})
    if isinstance(peer, types.InputPeerChannel):
        channel = types.InputChannel(peer.channel_id, peer.access_hash)
        await tg(functions.channels.LeaveChannelRequest(channel))
    elif isinstance(peer, types.InputPeerChat):
        await tg(
            functions.messages.DeleteChatUserRequest(
                chat_id=peer.chat_id, user_id=types.InputUserSelf()
            )
        )
    else:
        raise PolicyError("chat leave applies to channels and groups only")
    safety.append_audit(
        "chat-leave-result", account, {"chat": summary, "status": "left"}
    )
    return {"chat": summary, "status": "left"}


async def create_chat(
    tg: Any,
    title: str,
    *,
    account: str,
    kind: str = "channel",
    about: str = "",
    users: list[str] | None = None,
) -> dict[str, Any]:
    """Create a channel, supergroup, or basic group."""
    user_refs = users or []
    input_users = [await _resolve_user_input(tg, ref) for ref in user_refs]
    safety.append_audit(
        "chat-create",
        account,
        {"title": title, "kind": kind, "users_count": len(input_users)},
    )
    if kind == "group":
        created_res = await tg(
            functions.messages.CreateChatRequest(users=input_users, title=title)
        )
    elif kind == "supergroup":
        created_res = await tg(
            functions.channels.CreateChannelRequest(
                title=title, about=about, megagroup=True
            )
        )
    else:
        created_res = await tg(
            functions.channels.CreateChannelRequest(
                title=title, about=about, broadcast=True
            )
        )
    created = _extract_created_chat(created_res)
    if created is None:
        raise PolicyError("Telegram did not return the created chat")
    missing = _missing_invitee_ids(created_res)
    invite_error: str | None = None
    if kind in ("channel", "supergroup") and input_users:
        access_hash = getattr(created, "access_hash", None)
        if isinstance(access_hash, int):
            try:
                inv_res = await tg(
                    functions.channels.InviteToChannelRequest(
                        channel=types.InputChannel(created.id, access_hash),
                        users=input_users,
                    )
                )
                missing.extend(_missing_invitee_ids(inv_res))
            except NOT_REFUSALS:
                raise
            except (ValueError, telethon_errors.RPCError) as exc:
                invite_error = str(exc)
    summary = _chat_summary(created)
    audit_payload: dict[str, Any] = {"chat": summary, "kind": kind}
    if invite_error is not None:
        audit_payload["invite_error"] = invite_error
    if missing:
        audit_payload["missing_invitees"] = missing
    safety.append_audit("chat-create-result", account, audit_payload)
    out: dict[str, Any] = {"chat": summary, "kind": kind}
    if invite_error is not None:
        out["invite_error"] = invite_error
    if missing:
        out["missing_invitees"] = missing
    return out


async def edit_chat(
    tg: Any,
    chat: str,
    *,
    account: str,
    title: str | None = None,
    about: str | None = None,
    photo: str | None = None,
) -> dict[str, Any]:
    """Update title, description, or photo of a channel or group."""
    photo_path: Path | None = None
    if photo is not None:
        photo_path = Path(photo).expanduser()
        if not photo_path.is_file():
            raise NotFoundError(f"file not found: {photo}")
        photo_path = photo_path.resolve()

    entity, peer = await _resolve_chat(tg, chat)
    if not isinstance(peer, (types.InputPeerChannel, types.InputPeerChat)):
        raise PolicyError("chat edit applies to channels and groups only")
    summary = _chat_summary(entity)
    updated: list[str] = []
    safety.append_audit(
        "chat-edit",
        account,
        {
            "chat": summary,
            "fields": [
                name
                for name, value in (
                    ("title", title),
                    ("about", about),
                    ("photo", photo),
                )
                if value is not None
            ],
        },
    )

    if title is not None:
        try:
            if isinstance(peer, types.InputPeerChannel):
                await tg(
                    functions.channels.EditTitleRequest(
                        channel=types.InputChannel(peer.channel_id, peer.access_hash),
                        title=title,
                    )
                )
            else:
                await tg(
                    functions.messages.EditChatTitleRequest(
                        chat_id=peer.chat_id, title=title
                    )
                )
            updated.append("title")
        except telethon_errors.ChatNotModifiedError:
            pass

    if about is not None:
        try:
            await tg(functions.messages.EditChatAboutRequest(peer=peer, about=about))
            updated.append("about")
        except telethon_errors.ChatNotModifiedError:
            pass

    if photo_path is not None:
        uploaded = await transfer.upload_parts(
            tg,
            photo_path,
            parallel=transfer.CLONE_TRANSFER_PARALLEL,
            file_name=photo_path.name,
        )
        chat_photo = types.InputChatUploadedPhoto(file=uploaded)
        if isinstance(peer, types.InputPeerChannel):
            await tg(
                functions.channels.EditPhotoRequest(
                    channel=types.InputChannel(peer.channel_id, peer.access_hash),
                    photo=chat_photo,
                )
            )
        else:
            await tg(
                functions.messages.EditChatPhotoRequest(
                    chat_id=peer.chat_id, photo=chat_photo
                )
            )
        updated.append("photo")

    safety.append_audit(
        "chat-edit-result", account, {"chat": summary, "updated": updated}
    )
    return {"chat": summary, "updated": updated}


async def list_invites(
    tg: Any,
    chat: str,
    *,
    revoked: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """List exported invite links created by the current account for a chat."""
    entity, peer = await _resolve_chat(tg, chat)
    if not isinstance(peer, (types.InputPeerChannel, types.InputPeerChat)):
        raise PolicyError("invite list applies to channels and groups only")
    res = await tg(
        functions.messages.GetExportedChatInvitesRequest(
            peer=peer,
            admin_id=types.InputUserSelf(),
            limit=limit,
            revoked=revoked or None,
        )
    )
    invites = [_invite_to_dict(item) for item in getattr(res, "invites", ())]
    return {
        "chat": _chat_summary(entity),
        "invites": invites,
        "count": getattr(res, "count", len(invites)),
    }


async def create_invite(
    tg: Any,
    chat: str,
    *,
    account: str,
    title: str | None = None,
    expire_date: datetime | None = None,
    usage_limit: int | None = None,
    request_needed: bool = False,
) -> dict[str, Any]:
    """Create a new invite link for a channel or group."""
    entity, peer = await _resolve_chat(tg, chat)
    if not isinstance(peer, (types.InputPeerChannel, types.InputPeerChat)):
        raise PolicyError("invite create applies to channels and groups only")
    summary = _chat_summary(entity)
    safety.append_audit(
        "invite-create",
        account,
        {
            "chat": summary,
            "title": title,
            "usage_limit": usage_limit,
            "request_needed": request_needed,
        },
    )
    exported = await tg(
        functions.messages.ExportChatInviteRequest(
            peer=peer,
            title=title,
            expire_date=expire_date,
            usage_limit=usage_limit,
            request_needed=request_needed or None,
        )
    )
    invite = _invite_to_dict(exported)
    safety.append_audit(
        "invite-create-result", account, {"chat": summary, "link": invite["link"]}
    )
    return {"chat": summary, "invite": invite}


async def revoke_invite(
    tg: Any, chat: str, link: str, *, account: str
) -> dict[str, Any]:
    """Revoke an existing invite link for a channel or group."""
    entity, peer = await _resolve_chat(tg, chat)
    if not isinstance(peer, (types.InputPeerChannel, types.InputPeerChat)):
        raise PolicyError("invite revoke applies to channels and groups only")
    summary = _chat_summary(entity)
    safety.append_audit("invite-revoke", account, {"chat": summary, "link": link})
    res = await tg(
        functions.messages.EditExportedChatInviteRequest(
            peer=peer, link=link, revoked=True
        )
    )
    invite = _invite_to_dict(getattr(res, "invite", res))
    safety.append_audit(
        "invite-revoke-result", account, {"chat": summary, "link": invite["link"]}
    )
    return {"chat": summary, "invite": invite}
