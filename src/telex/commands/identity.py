"""Peer discovery: `tg resolve REF` (contacts.resolvePhone / entity lookup)."""

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex import chatref, peer_index, safety
from telex.errors import NotFoundError


def _is_phone(stripped_ref: str) -> bool:
    """`stripped_ref` must already be `ref.lstrip()`d by the caller."""
    return stripped_ref.startswith("+") and stripped_ref[1:].isdigit()


def peer_to_dict(entity) -> dict:
    """Project a Telethon user/chat/channel entity into the `peer` JSON shape."""
    is_bot = bool(getattr(entity, "bot", False))
    if is_bot:
        entity_type = "bot"
    elif getattr(entity, "broadcast", False):
        entity_type = "channel"
    elif getattr(entity, "megagroup", False) or getattr(entity, "title", None):
        entity_type = "group"
    else:
        entity_type = "user"

    display_name = getattr(entity, "title", None)
    if not display_name:
        display_name = (
            " ".join(
                part
                for part in (
                    getattr(entity, "first_name", None),
                    getattr(entity, "last_name", None),
                )
                if part
            )
            or None
        )

    return {
        "id": entity.id,
        "type": entity_type,
        "username": getattr(entity, "username", None),
        "display_name": display_name,
        "is_contact": bool(getattr(entity, "contact", False)),
        "is_bot": is_bot,
    }


def _entity_from_resolved_peer(response):
    peer = response.peer
    if isinstance(peer, types.PeerUser):
        wanted_id, pool = peer.user_id, response.users
    elif isinstance(peer, types.PeerChat):
        wanted_id, pool = peer.chat_id, response.chats
    elif isinstance(peer, types.PeerChannel):
        wanted_id, pool = peer.channel_id, response.chats
    else:
        return None
    return next((item for item in pool if item.id == wanted_id), None)


async def resolve(tg, ref: str, *, account_session: str | None = None) -> dict:
    stripped = ref.lstrip()
    if _is_phone(stripped):
        phone = stripped[1:]
        try:
            response = await tg(functions.contacts.ResolvePhoneRequest(phone=phone))
        except telethon_errors.PhoneNotOccupiedError:
            raise NotFoundError(f"phone not found: {ref!r}") from None
        entity = _entity_from_resolved_peer(response)
        if entity is None:
            raise NotFoundError(f"phone not found: {ref!r}")
        marked = chatref.marked_peer_id(entity)
        if marked is not None:
            safety.enforce_peer_allowed(marked)
        if account_session:
            peer_index.record_entity(account_session, entity)
        return {"peer": peer_to_dict(entity)}
    try:
        entity = await chatref.resolve(tg, ref)
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {ref!r}") from None
    if account_session:
        peer_index.record_entity(
            account_session,
            entity,
            is_self=stripped.casefold() in ("me", "self"),
        )
    return {"peer": peer_to_dict(entity)}
