from collections.abc import Collection

from tgcli import safety
from tgcli.messages import body_text
from tgcli.read_receipts import watermarks_from_dialog

PREVIEW_MAX_CHARS = 120


def format_preview(text: str | None) -> str | None:
    """Collapse whitespace and truncate a dialog top-message preview to 120 chars."""
    if not isinstance(text, str) or not text:
        return None
    collapsed = " ".join(text.split())
    if not collapsed:
        return None
    if len(collapsed) <= PREVIEW_MAX_CHARS:
        return collapsed
    return collapsed[:PREVIEW_MAX_CHARS]


def top_message_fields(dialog) -> tuple[bool | None, str | None]:
    """Return ``(last_message_out, last_message_preview)`` from a Telethon Dialog."""
    top_msg = getattr(dialog, "message", None)
    if top_msg is None:
        return None, None
    raw_out = getattr(top_msg, "out", None)
    last_message_out = raw_out if isinstance(raw_out, bool) else None
    preview = format_preview(body_text(top_msg))
    return last_message_out, preview


def _kind(dialog) -> str:
    if dialog.is_group:
        return "group"
    if dialog.is_channel or getattr(dialog, "is_community", False):
        return "channel"
    return "user"


async def fetch_dialogs(
    tg,
    limit: int = 50,
    *,
    unread_only: bool = False,
    unanswered_only: bool = False,
    kind: str | None = None,
    exclude_kinds: Collection[str] | None = None,
) -> dict:
    dialogs = []
    more = False
    denied = safety.denied_peers()
    excluded = frozenset(exclude_kinds or ())
    skipped_denied = 0
    unfiltered = (
        not unread_only and not unanswered_only and kind is None and not excluded
    )
    fetch_limit = limit + 1 + len(denied) if unfiltered else None
    stream = (
        tg.iter_dialogs(limit=fetch_limit)
        if fetch_limit is not None
        else tg.iter_dialogs()
    )
    async for dialog in stream:
        if dialog.id in denied:
            skipped_denied += 1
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
        last_message_out, last_message_preview = top_message_fields(dialog)
        if unanswered_only and last_message_out is not False:
            continue
        if len(dialogs) >= limit:
            more = True
            break
        watermarks = watermarks_from_dialog(getattr(dialog, "dialog", None))
        dialogs.append(
            {
                "id": dialog.id,
                "name": dialog.name,
                "kind": dialog_kind,
                "username": getattr(dialog.entity, "username", None),
                "unread": dialog.unread_count,
                "mentions": mentions,
                "last_message_at": dialog.date.isoformat() if dialog.date else None,
                "last_message_out": last_message_out,
                "last_message_preview": last_message_preview,
                "read_inbox_max_id": watermarks.read_inbox_max_id,
                "read_outbox_max_id": watermarks.read_outbox_max_id,
            }
        )
        if unfiltered and len(dialogs) >= limit:
            total = getattr(stream, "total", None)
            if isinstance(total, int):
                remaining_on_server = total - (len(dialogs) + skipped_denied)
                if remaining_on_server <= 0:
                    more = False
                    break
                if remaining_on_server > len(denied) - skipped_denied:
                    more = True
                    break
    return {"dialogs": dialogs, "more": more}
