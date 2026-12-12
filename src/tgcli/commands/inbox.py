"""Batch inbox read across matching dialogs in a single GetDialogs pass."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from tgcli import pace, safety
from tgcli.commands.dialogs import _kind, top_message_fields
from tgcli.messages import dialog_name, message_to_dict
from tgcli.read_receipts import (
    annotate_message,
    is_broadcast_entity,
    watermarks_from_dialog,
)

MAX_DIALOGS_CAP = 25
PER_DIALOG_LIMIT_CAP = 30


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
        mentions = (
            getattr(getattr(dialog, "dialog", None), "unread_mentions_count", 0) or 0
        )
        if unread_only and not (dialog.unread_count or mentions):
            continue
        dialog_kind = _kind(dialog)
        if kind is not None and dialog_kind != kind:
            continue
        if dialog_kind in excluded:
            continue
        last_message_out, _ = top_message_fields(dialog)
        if unanswered_only and last_message_out is not False:
            continue
        if since is not None and dialog.date is not None and dialog.date < since:
            continue
        if len(matched) >= dialog_cap:
            dialogs_more = True
            break
        watermarks = watermarks_from_dialog(getattr(dialog, "dialog", None))
        matched.append((dialog, dialog_kind, mentions, watermarks))

    messages: list[dict[str, Any]] = []
    if message_cap > 0:
        for dialog, dialog_kind, mentions, watermarks in matched:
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
            async for message in tg.iter_messages(
                peer,
                limit=message_cap,
                wait_time=pace.PAGE_WAIT_S,
            ):
                if (
                    since is not None
                    and message.date is not None
                    and message.date < since
                ):
                    break
                entry = annotate_message(
                    message_to_dict(message, entity),
                    watermarks,
                    is_broadcast=broadcast,
                )
                entry["dialog"] = dialog_meta
                messages.append(entry)

    return {
        "dialogs_matched": len(matched),
        "dialogs_more": dialogs_more,
        "messages": messages,
    }
