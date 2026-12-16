from collections.abc import Collection

from tgcli import peer_index, safety
from tgcli.messages import body_text
from tgcli.read_receipts import watermarks_from_dialog

PREVIEW_MAX_CHARS = 120


def format_preview(text: str | None) -> str | None:
    """Collapse whitespace and truncate a dialog top-message preview to 120 chars."""
    if not isinstance(text, str) or not text:
        return None
    collapsed = " ".join(text.split())
    return collapsed[:PREVIEW_MAX_CHARS] or None


def match_dialog(
    dialog,
    unread_only: bool,
    unanswered_only: bool,
    kind: str | None,
    excluded: Collection[str],
) -> tuple[str, int, bool | None] | None:
    """Select a dialog without rendering the top message."""
    mentions = getattr(getattr(dialog, "dialog", None), "unread_mentions_count", 0) or 0
    if unread_only and not (dialog.unread_count or mentions):
        return None
    actual = _kind(dialog)
    if (kind is not None and kind != actual) or actual in excluded:
        return None
    outgoing = getattr(getattr(dialog, "message", None), "out", None)
    if unanswered_only and outgoing is not False:
        return None
    return actual, mentions, outgoing if isinstance(outgoing, bool) else None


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
    account_session: str | None = None,
) -> dict:
    dialogs = []
    seen_entities: list[tuple[object, str | None]] = []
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
        match = match_dialog(dialog, unread_only, unanswered_only, kind, excluded)
        if match is None:
            continue
        dialog_kind, mentions, last_message_out = match
        if len(dialogs) >= limit:
            more = True
            break
        watermarks = watermarks_from_dialog(getattr(dialog, "dialog", None))
        top = getattr(dialog, "message", None)
        last_at = dialog.date.isoformat() if dialog.date else None
        if account_session and getattr(dialog, "entity", None) is not None:
            seen_entities.append((dialog.entity, last_at))
        dialogs.append(
            {
                "id": dialog.id,
                "name": dialog.name,
                "kind": dialog_kind,
                "username": getattr(dialog.entity, "username", None),
                "unread": dialog.unread_count,
                "mentions": mentions,
                "last_message_at": last_at,
                "last_message_out": last_message_out,
                "last_message_preview": format_preview(body_text(top))
                if top is not None
                else None,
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
    if account_session and seen_entities:
        peer_index.record_dialogs_entities(
            account_session, seen_entities, mark_synced=(unfiltered and not more)
        )
    return {"dialogs": dialogs, "more": more}
