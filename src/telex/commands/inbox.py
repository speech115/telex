"""Batch inbox read across matching dialogs in a single GetDialogs pass."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import datetime
from typing import Any

from telex import pace, safety
from telex.commands.dialogs import match_dialog
from telex.messages import dialog_name, message_to_dict
from telex.read_receipts import (
    annotate_message,
    is_broadcast_entity,
    watermarks_from_dialog,
)

MAX_DIALOGS_CAP = 25
PER_DIALOG_LIMIT_CAP = 30
INBOX_FETCH_CONCURRENCY = 8


async def fetch_inbox(
    tg,
    *,
    unread_only: bool = True,
    unanswered_only: bool = False,
    kind: str | None = None,
    exclude_kinds: Collection[str] | None = None,
    since: datetime | None = None,
    max_dialogs: int = 10,
    per_dialog_limit: int = 10,
) -> dict[str, Any]:
    """List matching dialogs once and fetch recent messages with GetDialogs
    watermarks."""
    dialog_cap = min(max(int(max_dialogs), 0), MAX_DIALOGS_CAP)
    message_cap = min(max(int(per_dialog_limit), 0), PER_DIALOG_LIMIT_CAP)
    denied = safety.denied_peers()
    excluded = frozenset(exclude_kinds or ())

    matched: list[tuple[Any, str, int, Any]] = []
    dialogs_more = False

    async for dialog in tg.iter_dialogs():
        if dialog.id in denied:
            continue
        match = match_dialog(dialog, unread_only, unanswered_only, kind, excluded)
        if match is None:
            continue
        dialog_kind, mentions, _ = match
        if since is not None and dialog.date is not None and dialog.date < since:
            continue
        if len(matched) >= dialog_cap:
            dialogs_more = True
            break
        watermarks = watermarks_from_dialog(getattr(dialog, "dialog", None))
        matched.append((dialog, dialog_kind, mentions, watermarks))

    messages: list[dict[str, Any]] = []
    if message_cap > 0 and matched:
        sem = asyncio.Semaphore(INBOX_FETCH_CONCURRENCY)

        async def _fetch_one(
            entry_tuple: tuple[Any, str, int, Any],
        ) -> list[dict[str, Any]]:
            dialog, dialog_kind, mentions, watermarks = entry_tuple
            entity = getattr(dialog, "entity", None)
            peer = getattr(dialog, "input_entity", None) or entity or dialog.id
            broadcast = is_broadcast_entity(entity) or dialog_kind == "channel"
            dialog_meta = {
                "id": dialog.id,
                "name": dialog.name or dialog_name(entity, str(dialog.id)),
                "kind": dialog_kind,
                "username": getattr(entity, "username", None),
                "unread": dialog.unread_count,
                "mentions": mentions,
                "read_inbox_max_id": watermarks.read_inbox_max_id,
                "read_outbox_max_id": watermarks.read_outbox_max_id,
            }
            top = getattr(dialog, "message", None)
            if (
                message_cap == 1
                and top is not None
                and getattr(top, "id", None) is not None
                and (since is None or (top.date is not None and top.date >= since))
            ):
                row = annotate_message(
                    message_to_dict(top, entity),
                    watermarks,
                    is_broadcast=broadcast,
                )
                row["dialog"] = dialog_meta
                return [row]
            batch: list[dict[str, Any]] = []
            async with sem:
                async for message in tg.iter_messages(
                    peer,
                    limit=message_cap,
                    wait_time=pace.INTERACTIVE_PAGE_WAIT,
                ):
                    if (
                        since is not None
                        and message.date is not None
                        and message.date < since
                    ):
                        break
                    row = annotate_message(
                        message_to_dict(message, entity),
                        watermarks,
                        is_broadcast=broadcast,
                    )
                    row["dialog"] = dialog_meta
                    batch.append(row)
            return batch

        per_dialog_batches = await asyncio.gather(
            *(_fetch_one(item) for item in matched)
        )
        for batch in per_dialog_batches:
            messages.extend(batch)

    return {
        "dialogs_matched": len(matched),
        "dialogs_more": dialogs_more,
        "messages": messages,
    }
