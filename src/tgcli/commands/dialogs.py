from tgcli import safety
from tgcli.read_receipts import watermarks_from_dialog


def _kind(dialog) -> str:
    if dialog.is_group:
        return "group"
    if dialog.is_channel or getattr(dialog, "is_community", False):
        return "channel"
    return "user"


async def fetch_dialogs(
    tg, limit: int = 50, *, unread_only: bool = False, kind: str | None = None
) -> dict:
    dialogs = []
    more = False
    denied = safety.denied_peers()
    skipped_denied = 0
    unfiltered = not unread_only and kind is None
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
        if kind is not None and _kind(dialog) != kind:
            continue
        if len(dialogs) >= limit:
            more = True
            break
        watermarks = watermarks_from_dialog(getattr(dialog, "dialog", None))
        dialogs.append(
            {
                "id": dialog.id,
                "name": dialog.name,
                "kind": _kind(dialog),
                "username": getattr(dialog.entity, "username", None),
                "unread": dialog.unread_count,
                "mentions": mentions,
                "last_message_at": dialog.date.isoformat() if dialog.date else None,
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
