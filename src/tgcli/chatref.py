"""Normalize CLI chat references and verify resolved peer identity.

Telethon treats a bare digit string as a phone number, so the documented
"dialog id" form must become an int before get_entity(). Its memory cache is
keyed by bare ids, and display names can match several session rows, so reads
and writes verify negative marked ids and expected peers.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from telethon import utils
from telethon.tl import types

from tgcli import peer_index, safety
from tgcli.client import cached_peers, has_username
from tgcli.errors import PolicyError
from tgcli.tg_errors import unless_refused


def parse(chat: str) -> int | str:
    if (
        chat
        and chat.isascii()
        and (chat[1:].isdigit() if chat[0] == "-" else chat.isdigit())
    ):
        return int(chat)
    return chat


SAVED_MESSAGES = "Saved Messages"


def display_name(entity) -> str:
    """A chat's name as Telegram shows it to the owner; their own chat is
    Saved Messages, not their first name."""
    if getattr(entity, "is_self", None) is True:
        return SAVED_MESSAGES
    return (
        getattr(entity, "title", None)
        or getattr(entity, "first_name", None)
        or getattr(entity, "username", None)
        or str(getattr(entity, "id", ""))
    )


def marked_peer_id(entity) -> int | None:
    try:
        return utils.get_peer_id(entity)
    except TypeError:
        return None


async def _input_peer_id(tg, peer) -> int | None:
    if isinstance(peer, types.InputPeerSelf):
        self_id = getattr(getattr(tg, "_mb_entity_cache", None), "self_id", None)
        if self_id is not None:
            return int(self_id)
        me = await tg.get_me()
        return None if me is None else marked_peer_id(me)
    return marked_peer_id(peer)


async def resolve(tg, chat):
    """Resolve a target without accepting a different marked peer.

    Telethon's memory cache is keyed by bare ids, so even a negative marked
    id can resolve to a user or another chat type with the same bare id.
    Validate the full peer identity before a caller reads or returns data.
    Positive bare ids keep the CLI's existing, type-ambiguous resolution.
    """
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    entity = await tg.get_entity(ref)
    actual = marked_peer_id(entity)
    safety.enforce_peer_allowed(actual)
    if isinstance(ref, int) and ref < 0:
        if actual is not None and actual != ref:
            raise ValueError("resolved peer does not match the marked dialog id")
    return entity


def _entity_from_row(row: dict[str, Any], *, is_self: bool = False) -> types.TLObject:
    kind = row["kind"]
    entity_id = int(row["entity_id"])
    access_hash = row.get("access_hash")
    name = str(row.get("name") or "")
    username = row.get("username")
    if kind in ("user", "bot"):
        parts = name.split(" ", 1) if name else []
        first_name = parts[0] if parts else None
        last_name = parts[1] if len(parts) > 1 else None
        return types.User(
            id=entity_id,
            access_hash=int(access_hash) if access_hash is not None else 0,
            first_name=first_name,
            last_name=last_name,
            username=username,
            bot=bool(row.get("is_bot")),
            contact=bool(row.get("is_contact")),
            is_self=is_self,
        )
    if kind == "channel" or int(row["peer_id"]) <= -1000000000000:
        return types.Channel(
            id=entity_id,
            title=name,
            photo=types.ChatPhotoEmpty(),
            date=None,
            access_hash=int(access_hash) if access_hash is not None else 0,
            username=username,
            broadcast=(kind == "channel"),
            megagroup=(kind != "channel"),
        )
    return types.Chat(
        id=entity_id,
        title=name,
        photo=types.ChatPhotoEmpty(),
        participants_count=0,
        date=None,
        version=0,
    )


def _indexed_entity_and_peer(
    tg: Any, ref: int | str
) -> tuple[types.TLObject, types.TLObject] | None:
    session_name = getattr(tg, "_tgcli_session_name", None)
    if not session_name:
        return None
    row = peer_index.lookup_row(session_name, ref, require_access_hash=True)
    if row is None:
        return None
    peer_id = int(row["peer_id"])
    safety.enforce_peer_allowed(peer_id)
    if isinstance(ref, int) and ref < 0 and peer_id != ref:
        return None
    input_peer = _input_peer_from_row(row)
    if input_peer is None:
        return None
    cached_me = getattr(tg, "_cached_me", None)
    me_id = marked_peer_id(cached_me) if cached_me is not None else None
    is_self = (isinstance(ref, str) and ref.strip().casefold() in ("me", "self")) or (
        me_id is not None and peer_id == me_id
    )
    if not is_self:
        self_row = peer_index.lookup_row(session_name, "me")
        if self_row is not None and int(self_row["peer_id"]) == peer_id:
            is_self = True
    return _entity_from_row(row, is_self=is_self), input_peer


async def resolve_peer_fast(tg: Any, chat: str | int) -> tuple[Any, Any]:
    """Resolve `(entity, input_peer)` in 0 RPCs for immutable ids/me, else live.

    Mutable handles (`@username`, bare usernames, display names) always go
    through live `resolve` so writes never target a reassigned handle.
    """
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    is_self_ref = isinstance(ref, str) and ref.strip().casefold() in ("me", "self")
    cached_me = getattr(tg, "_cached_me", None)
    if cached_me is not None and (
        is_self_ref or (isinstance(ref, int) and marked_peer_id(cached_me) == ref)
    ):
        safety.enforce_peer_allowed(marked_peer_id(cached_me))
        return cached_me, types.InputPeerSelf()
    if isinstance(ref, int) or is_self_ref:
        hit = _indexed_entity_and_peer(tg, ref)
        if hit is not None:
            entity, peer = hit
            if is_self_ref or getattr(entity, "is_self", False):
                return entity, types.InputPeerSelf()
            return entity, peer
    entity = await resolve(tg, chat)
    peer = await resolve_input(
        tg, chat, expected_peer_id=marked_peer_id(entity), entity=entity
    )
    session_name = getattr(tg, "_tgcli_session_name", None)
    if session_name:
        peer_index.record_entity(
            session_name,
            entity,
            is_self=is_self_ref or bool(getattr(entity, "is_self", False)),
        )
    return entity, peer


async def resolve_with[T](
    tg, chat, fetch: Callable[[Any], Awaitable[tuple[T, Any]]]
) -> tuple[Any, T]:
    """Read a chat by its cached peer and take its entity from the reply.

    `fetch(peer)` returns its result and the chat entity Telegram sent with
    it, or None. A reply that names the chat replaces the lookup `resolve`
    would send; an empty one, a refusal or a username that moved falls back
    to `resolve`, so the chat that is read stays the one `resolve` finds.
    """
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    for peer, fits in await _cached_peers(tg, ref):
        if safety.is_peer_denied(await _input_peer_id(tg, peer)):
            continue
        answer, _ = await unless_refused(fetch(peer))
        if answer is None:
            continue
        result, seen = answer
        if seen is None:
            is_immutable = isinstance(ref, int) or (
                isinstance(ref, str) and ref.strip().casefold() in ("me", "self")
            )
            if is_immutable:
                indexed = _indexed_entity_and_peer(tg, ref)
                if indexed is not None and await _same_peer(tg, indexed[0], peer):
                    return indexed[0], result
            entity = await resolve(tg, ref)
            if await _same_peer(tg, entity, peer):
                return entity, result
            return entity, (await fetch(entity))[0]
        if await _same_peer(tg, seen, peer) and fits(seen):
            safety.enforce_peer_allowed(marked_peer_id(seen))
            return seen, result
    entity = await resolve(tg, ref)
    return entity, (await fetch(entity))[0]


def _input_peer_from_row(row: dict[str, Any]) -> types.TLObject | None:
    kind = row["kind"]
    entity_id = int(row["entity_id"])
    access_hash = row.get("access_hash")
    if kind in ("user", "bot"):
        if access_hash is None:
            return None
        return types.InputPeerUser(user_id=entity_id, access_hash=int(access_hash))
    if kind == "channel" or int(row["peer_id"]) <= -1000000000000:
        if access_hash is None:
            return None
        return types.InputPeerChannel(
            channel_id=entity_id, access_hash=int(access_hash)
        )
    return types.InputPeerChat(chat_id=entity_id)


def _indexed_input_peer(tg: Any, ref: int | str) -> types.TLObject | None:
    session_name = getattr(tg, "_tgcli_session_name", None)
    if not session_name:
        return None
    row = peer_index.lookup_row(
        session_name, ref, require_access_hash=True, allow_name=False
    )
    if row is None:
        return None
    safety.enforce_peer_allowed(int(row["peer_id"]))
    return _input_peer_from_row(row)


async def _cached_peers(tg, ref) -> list[tuple[Any, Callable[[Any], bool]]]:
    if isinstance(ref, int) or ref.lower() in ("me", "self"):
        if not hasattr(tg, "get_input_entity"):
            return []
        peer, refusal = await unless_refused(tg.get_input_entity(ref))
        if refusal is not None:
            return []
        if isinstance(ref, int) and ref < 0 and await _input_peer_id(tg, peer) != ref:
            return []
        return [(peer, lambda entity: True)]
    username = peer_index.lookup_username(ref)
    if username is not None:
        indexed = _indexed_input_peer(tg, ref)
        if indexed is not None:
            return [(indexed, _with_username(username))]
    session = getattr(tg, "session", None)
    if session is None:
        return []
    return [
        (peer, _with_username(username))
        for peer, username in cached_peers(session, ref)
    ]


def _with_username(username: str | None) -> Callable[[Any], bool]:
    if username is None:
        return lambda entity: True
    return lambda entity: has_username(entity, username)


async def _same_peer(tg, entity, peer) -> bool:
    actual = marked_peer_id(entity)
    return actual is not None and actual == await _input_peer_id(tg, peer)


async def resolve_input(
    tg,
    chat,
    *,
    expected_peer_id: int | None = None,
    entity: Any = None,
) -> Any:
    """Resolve an input peer, checking negative marked ids and expected peer id."""
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    peer = None
    if isinstance(entity, types.TLObject):
        try:
            peer = utils.get_input_peer(entity)
        except TypeError:
            peer = None
    if peer is None and (
        isinstance(ref, int)
        or (isinstance(ref, str) and ref.strip().casefold() in ("me", "self"))
    ):
        peer = _indexed_input_peer(tg, ref)
    if peer is None:
        peer = await tg.get_input_entity(ref)
    if isinstance(peer, types.TLObject):
        actual = await _input_peer_id(tg, peer)
        safety.enforce_peer_allowed(actual)
        if isinstance(ref, int) and ref < 0 and actual != ref:
            raise ValueError("resolved peer does not match the marked dialog id")
        if expected_peer_id is not None and actual != expected_peer_id:
            raise PolicyError("resolved peer did not match the expected target peer")
    return peer
