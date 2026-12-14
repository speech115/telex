"""Member listing, moderation, admin rights, and join-request commands."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import chatref, deadline, safety
from tgcli.errors import (
    CommandTimeoutError,
    NotFoundError,
    PartialFailure,
    PolicyError,
    RateLimitError,
    TgcliError,
)
from tgcli.tg_errors import FLOOD_ERRORS

ADMIN_RIGHT_FIELDS = (
    "change_info",
    "post_messages",
    "edit_messages",
    "delete_messages",
    "ban_users",
    "invite_users",
    "pin_messages",
    "add_admins",
    "anonymous",
    "manage_call",
    "manage_topics",
)

ADMIN_PRESETS: dict[str, tuple[str, ...]] = {
    "mod": ("ban_users", "delete_messages", "pin_messages", "invite_users"),
    "full": (
        "change_info",
        "post_messages",
        "edit_messages",
        "delete_messages",
        "ban_users",
        "invite_users",
        "pin_messages",
        "manage_call",
        "manage_topics",
        "add_admins",
    ),
}

_ADMIN_POLICY_ERRORS = (
    telethon_errors.ChatAdminRequiredError,
    telethon_errors.RightForbiddenError,
    telethon_errors.UserNotMutualContactError,
    telethon_errors.AdminsTooMuchError,
)
_CHAT_LEVEL_INVITE_ERRORS = (
    telethon_errors.ChatAdminRequiredError,
    telethon_errors.ChatWriteForbiddenError,
    telethon_errors.RightForbiddenError,
    telethon_errors.PeerFloodError,
)
_INVITE_POLICY_ERRORS = (
    *_CHAT_LEVEL_INVITE_ERRORS,
    telethon_errors.InputUserDeactivatedError,
    telethon_errors.UserPrivacyRestrictedError,
    telethon_errors.UserNotMutualContactError,
    telethon_errors.UserAlreadyParticipantError,
    telethon_errors.UserChannelsTooMuchError,
    telethon_errors.UserBlockedError,
    telethon_errors.UserIsBlockedError,
    telethon_errors.YouBlockedUserError,
    telethon_errors.UserKickedError,
    telethon_errors.UserBotError,
    telethon_errors.UserIdInvalidError,
    telethon_errors.UsersTooMuchError,
    telethon_errors.ChannelsTooMuchError,
)


def _chat_summary(entity: Any) -> dict[str, Any]:
    return {
        "id": entity.id,
        "marked_id": chatref.marked_peer_id(entity),
        "name": chatref.display_name(entity),
    }


def _user_summary(entity: Any) -> dict[str, Any]:
    return {
        "id": entity.id,
        "name": chatref.display_name(entity),
        "username": getattr(entity, "username", None),
        "bot": bool(getattr(entity, "bot", False)),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


async def _resolve_chat(tg: Any, chat: str) -> tuple[Any, Any]:
    try:
        entity = await chatref.resolve(tg, chat)
        peer = await chatref.resolve_input(
            tg, chat, expected_peer_id=chatref.marked_peer_id(entity), entity=entity
        )
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    if not isinstance(peer, (types.InputPeerChannel, types.InputPeerChat)):
        raise PolicyError("members commands apply to channels and groups only")
    return entity, peer


async def _resolve_user(tg: Any, user_ref: str) -> tuple[Any, Any, Any]:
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
        return entity, peer, types.InputUser(peer.user_id, peer.access_hash)
    if isinstance(peer, types.InputPeerSelf):
        return entity, peer, types.InputUserSelf()
    raise PolicyError(f"expected a user reference, got {user_ref!r}")


def _participant_role(participant: Any) -> tuple[str, str | None]:
    if isinstance(
        participant, (types.ChannelParticipantCreator, types.ChatParticipantCreator)
    ):
        return "creator", getattr(participant, "rank", None)
    if isinstance(
        participant, (types.ChannelParticipantAdmin, types.ChatParticipantAdmin)
    ):
        return "admin", getattr(participant, "rank", None)
    return "member", None


_MEGAGROUP_FORBIDDEN_PRESET_RIGHTS = frozenset({"post_messages", "edit_messages"})


def resolve_admin_rights(
    *,
    preset: str | None = None,
    flags: dict[str, bool] | None = None,
    megagroup: bool = False,
) -> dict[str, bool]:
    """Compute explicit ChatAdminRights kwargs from an optional preset and flags."""
    rights: dict[str, bool] = {}
    if preset is not None:
        for field in ADMIN_PRESETS[preset]:
            if megagroup and field in _MEGAGROUP_FORBIDDEN_PRESET_RIGHTS:
                continue
            rights[field] = True
    for field, enabled in (flags or {}).items():
        if enabled and field in ADMIN_RIGHT_FIELDS:
            rights[field] = True
    return rights


def _missing_invitee_entries(result: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in getattr(result, "missing_invitees", ()) or ():
        uid = getattr(item, "user_id", None)
        if not isinstance(uid, int):
            continue
        entries.append(
            {
                "user_id": uid,
                "premium_would_allow_invite": bool(
                    getattr(item, "premium_would_allow_invite", False)
                ),
                "premium_required_for_pm": bool(
                    getattr(item, "premium_required_for_pm", False)
                ),
            }
        )
    return entries


def _add_failure_cause(exc: BaseException) -> TgcliError:
    if isinstance(exc, FLOOD_ERRORS):
        return RateLimitError(
            f"rate limited for {exc.seconds}s", retry_after=exc.seconds
        )
    if isinstance(exc, TgcliError):
        return exc
    return TgcliError(str(exc))


def _cause_payload(cause: TgcliError) -> dict[str, Any]:
    return {"code": cause.code, "message": str(cause), **cause.details}


def _build_partial_add(
    *,
    account: str,
    chat_summary: dict[str, Any],
    added: list[dict[str, Any]],
    missing: list[dict[str, Any]],
    errors_out: list[dict[str, Any]],
    not_attempted: list[dict[str, Any]],
    cause: TgcliError,
) -> PartialFailure:
    partial_payload: dict[str, Any] = {
        "chat": chat_summary,
        "added": added,
        "missing_invitees": missing,
        "errors": errors_out,
        "not_attempted": not_attempted,
        "cause": _cause_payload(cause),
        "status": "partial",
    }
    safety.append_audit("members-add-result", account, partial_payload)
    return PartialFailure(
        f"members add stopped after {len(added)} addition(s): {cause}",
        partial_payload,
        cause=cause,
    )


async def _add_basic_group_members(
    tg: Any,
    chat_id: int,
    chat_summary: dict[str, Any],
    resolved: list[tuple[dict[str, Any], Any]],
    *,
    account: str,
    fwd_limit: int,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    added: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    errors_out: list[dict[str, Any]] = []
    not_attempted: list[dict[str, Any]] = []
    for idx, (summary, input_user) in enumerate(resolved):
        try:
            res = await tg(
                functions.messages.AddChatUserRequest(
                    chat_id=chat_id,
                    user_id=input_user,
                    fwd_limit=fwd_limit,
                )
            )
        except _INVITE_POLICY_ERRORS as exc:
            if not added and (
                len(resolved) == 1 or isinstance(exc, _CHAT_LEVEL_INVITE_ERRORS)
            ):
                raise PolicyError(str(exc)) from None
            errors_out.append({"user": summary, "error": str(exc)})
            if isinstance(exc, _CHAT_LEVEL_INVITE_ERRORS):
                not_attempted = [s for s, _ in resolved[idx + 1 :]]
                break
            continue
        except asyncio.CancelledError:
            if not added:
                raise
            if not deadline.expired():
                safety.append_audit(
                    "members-add-result",
                    account,
                    {
                        "chat": chat_summary,
                        "added": added,
                        "missing_invitees": missing,
                        "errors": [
                            *errors_out,
                            {"user": summary, "error": "interrupted"},
                        ],
                        "not_attempted": [s for s, _ in resolved[idx + 1 :]],
                        "cause": {"code": "INTERRUPTED", "message": "interrupted"},
                        "status": "partial",
                    },
                )
                raise
            errors_out.append(
                {"user": summary, "error": "invocation deadline exceeded"}
            )
            raise _build_partial_add(
                account=account,
                chat_summary=chat_summary,
                added=added,
                missing=missing,
                errors_out=errors_out,
                not_attempted=[s for s, _ in resolved[idx + 1 :]],
                cause=CommandTimeoutError("invocation deadline exceeded"),
            ) from None
        except deadline.AlarmFired:
            if not added:
                raise
            errors_out.append(
                {"user": summary, "error": "invocation deadline exceeded"}
            )
            raise _build_partial_add(
                account=account,
                chat_summary=chat_summary,
                added=added,
                missing=missing,
                errors_out=errors_out,
                not_attempted=[s for s, _ in resolved[idx + 1 :]],
                cause=CommandTimeoutError("invocation deadline exceeded"),
            ) from None
        except Exception as exc:
            if not added:
                raise
            errors_out.append({"user": summary, "error": str(exc)})
            raise _build_partial_add(
                account=account,
                chat_summary=chat_summary,
                added=added,
                missing=missing,
                errors_out=errors_out,
                not_attempted=[s for s, _ in resolved[idx + 1 :]],
                cause=_add_failure_cause(exc),
            ) from None
        item_missing = _missing_invitee_entries(res)
        if item_missing:
            missing.extend(item_missing)
        else:
            added.append(summary)
    return added, missing, errors_out, not_attempted


async def add_members(
    tg: Any,
    chat: str,
    users: list[str],
    *,
    account: str,
    fwd_limit: int = 0,
) -> dict[str, Any]:
    """Add one or more users to an existing channel, supergroup, or basic group."""
    if not users:
        raise PolicyError("members add requires at least one user")
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    if fwd_limit > 0 and isinstance(chat_peer, types.InputPeerChannel):
        raise PolicyError("members add --fwd-limit applies to basic groups only")
    resolved: list[tuple[dict[str, Any], Any]] = []
    seen_ids: set[int] = set()
    for ref in users:
        user_entity, _, input_user = await _resolve_user(tg, ref)
        summary = _user_summary(user_entity)
        if summary["id"] in seen_ids:
            continue
        seen_ids.add(summary["id"])
        resolved.append((summary, input_user))
    chat_summary = _chat_summary(chat_entity)
    user_summaries = [summary for summary, _ in resolved]
    intent_payload: dict[str, Any] = {"chat": chat_summary, "users": user_summaries}
    if fwd_limit > 0:
        intent_payload["fwd_limit"] = fwd_limit
    safety.append_audit("members-add", account, intent_payload)
    missing: list[dict[str, Any]] = []
    errors_out: list[dict[str, Any]] = []
    not_attempted: list[dict[str, Any]] = []
    added: list[dict[str, Any]] = []
    if isinstance(chat_peer, types.InputPeerChannel):
        try:
            res = await tg(
                functions.channels.InviteToChannelRequest(
                    channel=types.InputChannel(
                        chat_peer.channel_id, chat_peer.access_hash
                    ),
                    users=[inp for _, inp in resolved],
                )
            )
        except _INVITE_POLICY_ERRORS as exc:
            raise PolicyError(str(exc)) from None
        missing = _missing_invitee_entries(res)
        missing_ids = {entry["user_id"] for entry in missing}
        added = [u for u in user_summaries if u["id"] not in missing_ids]
    else:
        added, missing, errors_out, not_attempted = await _add_basic_group_members(
            tg,
            chat_peer.chat_id,
            chat_summary,
            resolved,
            account=account,
            fwd_limit=fwd_limit,
        )
    if added and not missing and not errors_out:
        status = "added"
    elif added:
        status = "partial"
    else:
        status = "not_added"
    payload: dict[str, Any] = {
        "chat": chat_summary,
        "added": added,
        "missing_invitees": missing,
        "status": status,
    }
    if errors_out:
        payload["errors"] = errors_out
    if not_attempted:
        payload["not_attempted"] = not_attempted
    safety.append_audit("members-add-result", account, payload)
    return payload


async def list_members(
    tg: Any,
    chat: str,
    *,
    query: str = "",
    admins: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """List participants or administrators of a channel or group."""
    entity, peer = await _resolve_chat(tg, chat)
    denied = safety.denied_peers()
    part_filter = types.ChannelParticipantsAdmins() if admins else None
    try:
        participants = await tg.get_participants(
            peer, limit=limit, search=query, filter=part_filter
        )
    except telethon_errors.ChatAdminRequiredError as exc:
        raise PolicyError(f"admin rights required to list members: {exc}") from None
    members: list[dict[str, Any]] = []
    for user in participants or ():
        uid = getattr(user, "id", None)
        if uid is None or uid in denied:
            continue
        role, rank = _participant_role(getattr(user, "participant", None))
        entry = {**_user_summary(user), "role": role}
        if rank:
            entry["rank"] = rank
        members.append(entry)
    return {
        "chat": _chat_summary(entity),
        "members": members,
        "count": len(members),
    }


async def ban_member(
    tg: Any,
    chat: str,
    user: str,
    *,
    account: str,
    until: datetime | None = None,
    delete_messages: bool = False,
) -> dict[str, Any]:
    """Ban or kick a user from a channel or group."""
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    if isinstance(chat_peer, types.InputPeerChat) and until is not None:
        raise PolicyError(
            "members ban --until applies to channels and supergroups only"
        )
    user_entity, user_peer, input_user = await _resolve_user(tg, user)
    chat_summary = _chat_summary(chat_entity)
    user_summary = _user_summary(user_entity)
    safety.append_audit(
        "members-ban",
        account,
        {
            "chat": chat_summary,
            "user": user_summary,
            "until": _iso(until),
            "delete_messages": delete_messages,
        },
    )
    status = "banned"
    try:
        if isinstance(chat_peer, types.InputPeerChannel):
            channel = types.InputChannel(chat_peer.channel_id, chat_peer.access_hash)
            await tg(
                functions.channels.EditBannedRequest(
                    channel=channel,
                    participant=user_peer,
                    banned_rights=types.ChatBannedRights(
                        until_date=until, view_messages=True
                    ),
                )
            )
            if delete_messages:
                for _ in range(50):
                    del_res = await tg(
                        functions.channels.DeleteParticipantHistoryRequest(
                            channel=channel, participant=user_peer
                        )
                    )
                    if not getattr(del_res, "offset", 0):
                        break
        else:
            status = "kicked"
            await tg(
                functions.messages.DeleteChatUserRequest(
                    chat_id=chat_peer.chat_id,
                    user_id=input_user,
                    revoke_history=delete_messages or None,
                )
            )
    except _ADMIN_POLICY_ERRORS as exc:
        raise PolicyError(str(exc)) from None
    safety.append_audit(
        "members-ban-result",
        account,
        {"chat": chat_summary, "user": user_summary, "status": status},
    )
    return {"chat": chat_summary, "user": user_summary, "status": status}


async def unban_member(
    tg: Any, chat: str, user: str, *, account: str
) -> dict[str, Any]:
    """Lift a ban on a user in a channel or supergroup."""
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    if not isinstance(chat_peer, types.InputPeerChannel):
        raise PolicyError("members unban applies to channels and supergroups only")
    user_entity, user_peer, _ = await _resolve_user(tg, user)
    chat_summary = _chat_summary(chat_entity)
    user_summary = _user_summary(user_entity)
    safety.append_audit(
        "members-unban", account, {"chat": chat_summary, "user": user_summary}
    )
    try:
        await tg(
            functions.channels.EditBannedRequest(
                channel=types.InputChannel(chat_peer.channel_id, chat_peer.access_hash),
                participant=user_peer,
                banned_rights=types.ChatBannedRights(until_date=None),
            )
        )
    except _ADMIN_POLICY_ERRORS as exc:
        raise PolicyError(str(exc)) from None
    safety.append_audit(
        "members-unban-result",
        account,
        {"chat": chat_summary, "user": user_summary, "status": "unbanned"},
    )
    return {"chat": chat_summary, "user": user_summary, "status": "unbanned"}


async def set_admin(
    tg: Any,
    chat: str,
    user: str,
    *,
    account: str,
    preset: str | None = None,
    flags: dict[str, bool] | None = None,
    title: str = "",
) -> dict[str, Any]:
    """Grant administrator rights to a user in a channel or group."""
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    user_entity, _, input_user = await _resolve_user(tg, user)
    is_channel = isinstance(chat_peer, types.InputPeerChannel)
    is_megagroup = bool(getattr(chat_entity, "megagroup", False))
    rights = resolve_admin_rights(preset=preset, flags=flags, megagroup=is_megagroup)
    chat_summary = _chat_summary(chat_entity)
    user_summary = _user_summary(user_entity)
    audit_extra = {"rights": sorted(rights), "title": title} if is_channel else {}
    safety.append_audit(
        "members-admin-set",
        account,
        {"chat": chat_summary, "user": user_summary, **audit_extra},
    )
    try:
        if is_channel:
            await tg(
                functions.channels.EditAdminRequest(
                    channel=types.InputChannel(
                        chat_peer.channel_id, chat_peer.access_hash
                    ),
                    user_id=input_user,
                    admin_rights=types.ChatAdminRights(**rights),
                    rank=title,
                )
            )
        else:
            await tg(
                functions.messages.EditChatAdminRequest(
                    chat_id=chat_peer.chat_id, user_id=input_user, is_admin=True
                )
            )
    except _ADMIN_POLICY_ERRORS as exc:
        raise PolicyError(str(exc)) from None
    safety.append_audit(
        "members-admin-set-result",
        account,
        {"chat": chat_summary, "user": user_summary, "status": "admin"},
    )
    result: dict[str, Any] = {
        "chat": chat_summary,
        "user": user_summary,
        "status": "admin",
    }
    if is_channel:
        result["rights"] = sorted(rights)
        result["title"] = title
    return result


async def revoke_admin(
    tg: Any, chat: str, user: str, *, account: str
) -> dict[str, Any]:
    """Revoke administrator rights from a user in a channel or group."""
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    user_entity, _, input_user = await _resolve_user(tg, user)
    chat_summary = _chat_summary(chat_entity)
    user_summary = _user_summary(user_entity)
    safety.append_audit(
        "members-admin-revoke", account, {"chat": chat_summary, "user": user_summary}
    )
    try:
        if isinstance(chat_peer, types.InputPeerChannel):
            await tg(
                functions.channels.EditAdminRequest(
                    channel=types.InputChannel(
                        chat_peer.channel_id, chat_peer.access_hash
                    ),
                    user_id=input_user,
                    admin_rights=types.ChatAdminRights(),
                    rank="",
                )
            )
        else:
            await tg(
                functions.messages.EditChatAdminRequest(
                    chat_id=chat_peer.chat_id, user_id=input_user, is_admin=False
                )
            )
    except _ADMIN_POLICY_ERRORS as exc:
        raise PolicyError(str(exc)) from None
    safety.append_audit(
        "members-admin-revoke-result",
        account,
        {"chat": chat_summary, "user": user_summary, "status": "revoked"},
    )
    return {"chat": chat_summary, "user": user_summary, "status": "revoked"}


async def list_join_requests(tg: Any, chat: str, *, limit: int = 50) -> dict[str, Any]:
    """List pending join requests for a channel or group."""
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    denied = safety.denied_peers()
    try:
        res = await tg(
            functions.messages.GetChatInviteImportersRequest(
                peer=chat_peer,
                offset_date=None,
                offset_user=types.InputUserEmpty(),
                limit=limit,
                requested=True,
            )
        )
    except _ADMIN_POLICY_ERRORS as exc:
        raise PolicyError(str(exc)) from None
    users_by_id = {
        user.id: user for user in getattr(res, "users", ()) if getattr(user, "id", None)
    }
    requests: list[dict[str, Any]] = []
    for importer in getattr(res, "importers", ()):
        uid = getattr(importer, "user_id", None)
        if uid is None or uid in denied:
            continue
        user = users_by_id.get(uid)
        entry: dict[str, Any] = {
            "user_id": uid,
            "name": chatref.display_name(user) if user is not None else str(uid),
            "username": getattr(user, "username", None) if user is not None else None,
            "about": getattr(importer, "about", None),
            "date": _iso(getattr(importer, "date", None)),
        }
        requests.append(entry)
    return {
        "chat": _chat_summary(chat_entity),
        "requests": requests,
        "count": getattr(res, "count", len(requests)),
    }


async def decide_join_request(
    tg: Any, chat: str, user: str, *, approved: bool, account: str
) -> dict[str, Any]:
    """Approve or reject a pending join request for a user."""
    chat_entity, chat_peer = await _resolve_chat(tg, chat)
    user_entity, _, input_user = await _resolve_user(tg, user)
    chat_summary = _chat_summary(chat_entity)
    user_summary = _user_summary(user_entity)
    action = "approve" if approved else "reject"
    safety.append_audit(
        f"members-{action}", account, {"chat": chat_summary, "user": user_summary}
    )
    try:
        await tg(
            functions.messages.HideChatJoinRequestRequest(
                peer=chat_peer, user_id=input_user, approved=approved
            )
        )
    except _ADMIN_POLICY_ERRORS as exc:
        raise PolicyError(str(exc)) from None
    status = "approved" if approved else "rejected"
    safety.append_audit(
        f"members-{action}-result",
        account,
        {"chat": chat_summary, "user": user_summary, "status": status},
    )
    return {"chat": chat_summary, "user": user_summary, "status": status}
