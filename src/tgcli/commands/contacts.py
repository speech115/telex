"""Contact and dialog directory search: `tg contacts [QUERY] [--dialogs] [--live]`."""

from __future__ import annotations

from typing import Any

from telethon.tl import functions, types

from tgcli import peer_index, safety


async def fetch_contacts(
    tg: Any,
    account_session: str,
    *,
    query: str | None = None,
    limit: int = 50,
    include_dialogs: bool = False,
    live: bool = False,
) -> dict[str, Any]:
    """Refresh local contact/dialog index from Telegram and return matching peers."""
    response = await tg(functions.contacts.GetContactsRequest(hash=0))
    if isinstance(response, types.contacts.ContactsNotModified):
        peer_index.upsert_peers(
            account_session,
            [],
            mark_synced="contacts",
        )
    else:
        users = getattr(response, "users", None) or ()
        rows = [
            row
            for user in users
            if (row := peer_index.entity_to_row(user, is_contact=True)) is not None
        ]
        peer_index.upsert_peers(
            account_session,
            rows,
            mark_synced="contacts",
            replace_contacts=True,
        )

    if include_dialogs:
        seen_dialogs: list[tuple[Any, str | None]] = []
        async for dialog in tg.iter_dialogs(limit=200):
            entity = getattr(dialog, "entity", None)
            if entity is not None:
                last_at = (
                    dialog.date.isoformat() if getattr(dialog, "date", None) else None
                )
                seen_dialogs.append((entity, last_at))
        peer_index.record_dialogs_entities(
            account_session, seen_dialogs, mark_synced=True
        )

    denied = safety.denied_peers()
    result = peer_index.search_contacts(
        account_session,
        query,
        limit=limit,
        include_dialogs=include_dialogs,
        denied=denied,
        ttl=max(peer_index.ttl_seconds(), 60.0),
    )
    if result is None:
        return {"contacts": [], "more": False, "source": "live"}
    return {**result, "source": "live"}
