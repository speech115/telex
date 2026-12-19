"""Contact and dialog directory search: `tg contacts [QUERY] [--dialogs] [--live]`."""

from __future__ import annotations

from typing import Any

from telethon.tl import functions

from telex import peer_index, safety

_DIALOGS_SYNC_LIMIT = 500


async def fetch_contacts(
    tg: Any,
    account_session: str,
    *,
    query: str | None = None,
    limit: int = 50,
    include_dialogs: bool = False,
) -> dict[str, Any]:
    """Refresh local contact/dialog index from Telegram and return matching peers."""
    response = await tg(functions.contacts.GetContactsRequest(hash=0))
    users = getattr(response, "users", None) or ()
    contact_rows = [
        row
        for user in users
        if (row := peer_index.entity_to_row(user, is_contact=True)) is not None
    ]
    peer_index.upsert_peers(
        account_session,
        contact_rows,
        mark_synced="contacts",
        replace_contacts=True,
    )

    combined: dict[int, dict[str, Any]] = {
        int(row["peer_id"]): row for row in contact_rows
    }
    truncated_dialogs = False
    if include_dialogs:
        seen_dialogs: list[tuple[Any, str | None]] = []
        async for dialog in tg.iter_dialogs(limit=_DIALOGS_SYNC_LIMIT + 1):
            entity = getattr(dialog, "entity", None)
            if entity is not None:
                last_at = (
                    dialog.date.isoformat() if getattr(dialog, "date", None) else None
                )
                seen_dialogs.append((entity, last_at))
        complete = len(seen_dialogs) <= _DIALOGS_SYNC_LIMIT
        truncated_dialogs = not complete
        capped = seen_dialogs[:_DIALOGS_SYNC_LIMIT]
        peer_index.record_dialogs_entities(
            account_session, capped, mark_synced=complete
        )
        for entity, last_at in capped:
            row = peer_index.entity_to_row(
                entity, in_dialogs=True, last_message_at=last_at
            )
            if row is None:
                continue
            pid = int(row["peer_id"])
            existing = combined.get(pid)
            if existing is not None:
                merged = dict(existing)
                merged["in_dialogs"] = 1
                if last_at:
                    merged["last_message_at"] = last_at
                combined[pid] = merged
            else:
                combined[pid] = row

    ordered = sorted(
        combined.values(),
        key=lambda row: (row["name_norm"] or "", int(row["peer_id"])),
    )
    if include_dialogs:
        ordered.sort(
            key=lambda row: (row["last_message_at"] or "") if row["in_dialogs"] else "",
            reverse=True,
        )
        ordered.sort(key=lambda row: 0 if row["is_contact"] else 1)

    result = peer_index.filter_contact_rows(
        ordered,
        query,
        limit=limit,
        denied=safety.denied_peers(),
        source="live",
    )
    if truncated_dialogs:
        result["more"] = True
    return result
