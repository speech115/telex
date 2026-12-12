"""Batch inbox read across matching dialogs in a single GetDialogs pass."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from tgcli import pace, safety
from tgcli.commands.dialogs import _kind, is_service_top_message, top_message_fields
from tgcli.messages import dialog_name, message_to_dict
from tgcli.read_receipts import (
    annotate_message,
    is_broadcast_entity,
    watermarks_from_dialog,
)

MAX_DIALOGS_CAP = 25
PER_DIALOG_LIMIT_CAP = 30
MAX_DIALOGS_SCAN = 200


def _is_pinned(dialog: Any) -> bool:
    pinned = getattr(dialog, "pinned", None)
    if isinstance(pinned, bool):
        return pinned
    return bool(getattr(getattr(dialog, "dialog", None), "pinned", False))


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
    requested_dialogs = max(int(max_dialogs), 0)
    requested_messages = max(int(per_dialog_limit), 0)
    dialog_cap = min(requested_dialogs, MAX_DIALOGS_CAP)
    message_cap = min(requested_messages, PER_DIALOG_LIMIT_CAP)
    capped: dict[str, int] = {}
    if requested_dialogs > MAX_DIALOGS_CAP:
        capped["max_dialogs"] = MAX_DIALOGS_CAP
    if requested_messages > PER_DIALOG_LIMIT_CAP:
        capped["per_dialog_limit"] = PER_DIALOG_LIMIT_CAP

    denied = safety.denied_peers()
    excluded = frozenset(exclude_kinds or ())

    matched: list[tuple[Any, str, int, Any]] = []
    dialogs_more = False
    scanned = 0

    async for dialog in tg.iter_dialogs(limit=MAX_DIALOGS_SCAN + 1):
        scanned += 1
        if scanned > MAX_DIALOGS_SCAN:
            dialogs_more = True
            break
        if since is not None and dialog.date is not None and dialog.date < since:
            if _is_pinned(dialog):
                continue
            break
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
        if unanswered_only and kind is None and dialog_kind == "channel":
            continue
        last_message_out, _ = top_message_fields(dialog)
        if unanswered_only and (
            last_message_out is not False or is_service_top_message(dialog)
        ):
            continue
        if len(matched) >= dialog_cap:
            dialogs_more = True
            break
        watermarks = watermarks_from_dialog(getattr(dialog, "dialog", None))
        matched.append((dialog, dialog_kind, mentions, watermarks))

    messages: list[dict[str, Any]] = []
    messages_more = False
    if message_cap > 0:
        for dialog, dialog_kind, mentions, watermarks in matched:
            entity = getattr(dialog, "entity", None)
            peer = getattr(dialog, "input_entity", None) or entity or dialog.id
            broadcast = is_broadcast_entity(entity) or dialog_kind == "channel"
            dialog_meta: dict[str, Any] = {
                "id": dialog.id,
                "name": dialog.name or dialog_name(entity, str(dialog.id)),
                "kind": dialog_kind,
                "username": getattr(entity, "username", None),
                "unread": dialog.unread_count,
                "mentions": mentions,
                "read_inbox_max_id": watermarks.read_inbox_max_id,
                "read_outbox_max_id": watermarks.read_outbox_max_id,
                "more": False,
            }
            dialog_messages: list[dict[str, Any]] = []
            async for message in tg.iter_messages(
                peer,
                limit=message_cap + 1,
                wait_time=pace.PAGE_WAIT_S,
            ):
                if (
                    since is not None
                    and message.date is not None
                    and message.date < since
                ):
                    break
                if len(dialog_messages) >= message_cap:
                    dialog_meta["more"] = True
                    messages_more = True
                    break
                entry = annotate_message(
                    message_to_dict(message, entity),
                    watermarks,
                    is_broadcast=broadcast,
                )
                entry["dialog"] = dialog_meta
                dialog_messages.append(entry)
            messages.extend(dialog_messages)

    result: dict[str, Any] = {
        "dialogs_matched": len(matched),
        "dialogs_more": dialogs_more,
        "messages_more": messages_more,
        "messages": messages,
    }
    if capped:
        result["capped"] = capped
    return result
