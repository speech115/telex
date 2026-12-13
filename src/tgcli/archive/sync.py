"""Archive sync: the common update cursor plus catch-ups by ``min_id``.

Each run takes one ``getDifference`` pass and applies every event it brings.
A chat the pass cannot follow (``channel_activity``, or every chat after a
``differenceTooLong``) is read forward from its ``newest_id`` instead. Until
that catch-up finishes the chat's ``newest_id`` is its "complete up to"
watermark: events of later passes are stored but do not move it, or a
catch-up from it would skip the stretch it was meant to fill.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, assert_never

from telethon import errors as telethon_errors
from telethon.tl import functions

from tgcli import pace, safety
from tgcli.archive import (
    changes as changes_engine,
    changes_cursor,
    dialogs_cache,
    gaps as gaps_mod,
    media as media_mod,
    scope as scope_mod,
    store as store_mod,
)
from tgcli.archive.changes_cursor import ChangesCursor
from tgcli.commands import media as media_cmd
from tgcli.errors import PolicyError, RateLimitError
from tgcli.messages import message_to_dict
from tgcli.output import note
from tgcli.read_receipts import watermarks_from_dialog
from tgcli.tg_errors import FLOOD_ERRORS, RUN_ABORTING_ERRORS
from tgcli.transfer import CLONE_TRANSFER_PARALLEL, DownloadBusyError

CATCHUP_LIMIT = 100
_COMMIT_BATCH = 100
ARCHIVE_MEDIA_CONCURRENCY = 3


def _in_archive_scope(
    conn: sqlite3.Connection,
    peer_id: int,
    kind: str | None,
    *,
    deny_chats: frozenset[int] | None = None,
) -> bool:
    if safety.is_peer_denied(peer_id, deny_chats=deny_chats):
        return False
    if kind == "user":
        return True
    if store_mod.in_explicit_scope(conn, peer_id):
        return True
    state = store_mod.get_sync_state(conn, peer_id)
    return state is not None and state.get("kind") == "user"


_APPLIED_COUNTS = (
    "events",
    "inserted",
    "updated",
    "edits",
    "tombstones",
    "skipped_out_of_scope",
    "channel_activity",
)


def _apply_message(
    conn: sqlite3.Connection,
    etype: str,
    event: dict[str, Any],
    behind: frozenset[int],
    *,
    deny_chats: frozenset[int] | None = None,
) -> tuple[str, ...] | None:
    if event.get("truncated"):
        return None
    peer = event.get("peer")
    message = event.get("message") or {}
    if peer is None or not isinstance(message, dict) or message.get("id") is None:
        return None
    peer_id = int(peer)
    kind = "user" if peer_id > 0 else None
    if not _in_archive_scope(conn, peer_id, kind, deny_chats=deny_chats):
        return ("skipped_out_of_scope",)
    moved_id = (
        int(message["id"]) if etype == "message_new" and peer_id not in behind else None
    )
    action = store_mod.upsert_message(conn, peer_id, message)
    state = store_mod.get_sync_state(conn, peer_id)
    known = state or {}
    store_mod.upsert_sync_state(
        conn,
        peer_id,
        oldest_id=moved_id,
        newest_id=moved_id,
        more=True if state is None else bool(state["more"]),
        last_error=None,
        touch_sync=True,
        kind=known.get("kind") or kind,
        title=known.get("title"),
        username=known.get("username"),
        chat_ref=known.get("chat_ref") or str(peer_id),
    )
    if action == "inserted":
        return ("inserted",)
    if action == "updated":
        return ("updated", "edits")
    return ("edits",) if etype == "message_edit" else ()


def _apply_delete(
    conn: sqlite3.Connection,
    event: dict[str, Any],
    *,
    deny_chats: frozenset[int] | None = None,
) -> tuple[str, ...]:
    peer = event.get("peer")
    ids = [int(mid) for mid in (event.get("ids") or [])]
    if peer is None:
        targets = [
            (peer_id, mid)
            for peer_id, mid in store_mod.find_message_peers(conn, ids)
            if not safety.is_peer_denied(peer_id, deny_chats=deny_chats)
        ]
    elif _in_archive_scope(conn, int(peer), None, deny_chats=deny_chats):
        targets = [(int(peer), mid) for mid in ids]
    else:
        return ("skipped_out_of_scope",)
    return tuple(
        "tombstones"
        for peer_id, mid in targets
        if store_mod.insert_tombstone(conn, peer_id, mid)
    )


def apply_events(
    conn: sqlite3.Connection,
    events: list[dict[str, Any]],
    *,
    behind: frozenset[int] = frozenset(),
    commit: bool = True,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    """Apply every event from a difference pass (never truncate).

    Difference events are already paid for on the wire; dropping a tail while
    advancing the changes cursor would silently lose archive history. Caps
    belong on catch-up RPCs, not on local SQLite applies. A message in a chat
    that is ``behind`` (waiting for a catch-up) is stored without moving the
    chat's ``newest_id``. Pass ``commit=False`` when the caller already owns
    the enclosing SQLite transaction.
    """
    applied: dict[str, Any] = dict.fromkeys(_APPLIED_COUNTS, 0)
    activity_peers: list[int] = []
    with conn if commit else contextlib.nullcontext():
        for event in events:
            match event.get("type"):
                case "message_new" | "message_edit" as etype:
                    counts = _apply_message(
                        conn, etype, event, behind, deny_chats=deny_chats
                    )
                    if counts is None:
                        continue
                case "message_delete":
                    counts = _apply_delete(conn, event, deny_chats=deny_chats)
                case "channel_activity":
                    peer = event.get("peer")
                    if (
                        peer is not None
                        and not safety.is_peer_denied(int(peer), deny_chats=deny_chats)
                        and store_mod.in_explicit_scope(conn, int(peer))
                    ):
                        activity_peers.append(int(peer))
                        counts = ("channel_activity",)
                    else:
                        counts = ("skipped_out_of_scope",)
                case "read_inbox":
                    peer = event.get("peer")
                    max_id = event.get("max_id")
                    still_unread = event.get("still_unread_count")
                    if (
                        peer is not None
                        and max_id is not None
                        and still_unread is not None
                        and not safety.is_peer_denied(int(peer), deny_chats=deny_chats)
                    ):
                        dialogs_cache.mark_read(
                            conn,
                            int(peer),
                            still_unread_count=int(still_unread),
                            max_id=int(max_id),
                        )
                    counts = ()
                case "read_outbox":
                    peer = event.get("peer")
                    max_id = event.get("max_id")
                    if (
                        peer is not None
                        and max_id is not None
                        and not safety.is_peer_denied(int(peer), deny_chats=deny_chats)
                    ):
                        dialogs_cache.mark_outbox_read(
                            conn,
                            int(peer),
                            max_id=int(max_id),
                        )
                    counts = ()
                case _:
                    counts = ()
            for name in ("events", *counts):
                applied[name] += 1
    applied["activity_peers"] = activity_peers
    return applied


async def _fetch_channel_pts(tg, entity) -> int | None:
    try:
        input_ch = await tg.get_input_entity(entity)
        full = await tg(functions.channels.GetFullChannelRequest(channel=input_ch))
    except RUN_ABORTING_ERRORS:
        raise
    except Exception:
        return None
    full_chat = getattr(full, "full_chat", None)
    pts = getattr(full_chat, "pts", None)
    return int(pts) if isinstance(pts, int) and pts > 0 else None


def _keep_error(
    conn: sqlite3.Connection,
    peer_id: int,
    state: dict[str, Any] | None,
    ids: list[int],
    error: str,
) -> None:
    with conn:
        store_mod.upsert_sync_state(
            conn,
            peer_id,
            oldest_id=(state or {}).get("oldest_id"),
            newest_id=max(ids) if ids else (state or {}).get("newest_id"),
            more=True if state is None else bool(state["more"]),
            last_error=error,
            touch_sync=True,
        )


def _flood_stop(
    conn: sqlite3.Connection,
    peer_id: int,
    state: dict[str, Any] | None,
    ids: list[int],
    *,
    chat: str,
    seconds: int,
) -> RateLimitError:
    _keep_error(conn, peer_id, state, ids, f"FLOOD_WAIT:{seconds}")
    return RateLimitError(
        f"rate limited during archive sync catch-up of {chat!r}",
        retry_after=seconds,
    )


def _keep_progress(
    conn: sqlite3.Connection,
    peer_id: int,
    state: dict[str, Any] | None,
    entity,
    *,
    chat: str,
    newest_id: int | None,
    more: bool,
    channel_pts: int | None,
    commit: bool = True,
) -> None:
    with conn if commit else contextlib.nullcontext():
        store_mod.upsert_sync_state(
            conn,
            peer_id,
            oldest_id=(state or {}).get("oldest_id"),
            newest_id=newest_id,
            more=more,
            last_error=None,
            touch_sync=True,
            kind=scope_mod.classify_entity(entity),
            title=scope_mod.entity_title(entity),
            username=getattr(entity, "username", None),
            chat_ref=chat,
            channel_pts=channel_pts,
        )


@dataclass(frozen=True)
class _Reanchor:
    pts: int | None


async def _catch_up_by_difference(
    tg,
    conn: sqlite3.Connection,
    peer_id: int,
    state: dict[str, Any] | None,
    entity,
    *,
    pts: int,
    chat: str,
    limit: int,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any] | _Reanchor:
    try:
        input_ch = await tg.get_input_entity(entity)
        diff = await changes_engine.poll_channel(tg, input_ch, pts, limit=limit)
    except FLOOD_ERRORS as exc:
        raise _flood_stop(
            conn, peer_id, state, [], chat=chat, seconds=int(exc.seconds)
        ) from exc
    except changes_engine.CHANNEL_LOST_ERRORS:
        _keep_error(conn, peer_id, state, [], "channelUnavailable")
        return {"peer_id": peer_id, "stored": 0, "error": "channelUnavailable"}
    except ValueError:
        return _Reanchor(None)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if not _scoped(conn, peer_id, deny_chats=deny_chats):
            return {"peer_id": peer_id, "stored": 0}
        current = store_mod.get_sync_state(conn, peer_id)
        if current is None or current["channel_pts"] != pts:
            return {"peer_id": peer_id, "stored": 0, "more": True}
        if diff["too_long"]:
            return _Reanchor(diff["pts"])
        applied = apply_events(
            conn, diff["events"], commit=False, deny_chats=deny_chats
        )
        _keep_progress(
            conn,
            peer_id,
            current,
            entity,
            chat=chat,
            newest_id=None,
            more=current["more"],
            channel_pts=diff["pts"],
            commit=False,
        )
    return {
        "peer_id": peer_id,
        "stored": applied["inserted"] + applied["updated"],
        "edits": applied["edits"],
        "tombstones": applied["tombstones"],
        "more": not diff["final"],
        "via": "channel_difference",
    }


def _store_page(
    conn: sqlite3.Connection, peer_id: int, page: list[dict[str, Any]]
) -> list[int]:
    with conn:
        for item in page:
            store_mod.upsert_message(conn, peer_id, item)
    return [int(item["id"]) for item in page]


async def _catch_up_peer(
    tg,
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    message_budget: int,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    if message_budget <= 0:
        return {"peer_id": peer_id, "stored": 0, "skipped_budget": True}
    state = store_mod.get_sync_state(conn, peer_id)
    min_id = int(state["newest_id"]) if state and state.get("newest_id") else 0
    chat = (state or {}).get("chat_ref") or str(peer_id)
    try:
        entity = await tg.get_entity(peer_id)
    except ValueError:
        return {"peer_id": peer_id, "stored": 0, "error": "unresolvable"}
    except changes_engine.CHANNEL_LOST_ERRORS:
        return {"peer_id": peer_id, "stored": 0, "error": "channelUnavailable"}
    limit = min(CATCHUP_LIMIT, message_budget)
    is_channel = peer_id <= -1_000_000_000_000
    seed_pts: int | None = None
    stored_pts = (state or {}).get("channel_pts")
    resumed_reanchor = is_channel and isinstance(stored_pts, int) and stored_pts < 0
    if is_channel and isinstance(stored_pts, int) and stored_pts > 0:
        caught = await _catch_up_by_difference(
            tg,
            conn,
            peer_id,
            state,
            entity,
            pts=stored_pts,
            chat=chat,
            limit=limit,
            deny_chats=deny_chats,
        )
        if not isinstance(caught, _Reanchor):
            return caught
        seed_pts = caught.pts
    elif resumed_reanchor and isinstance(stored_pts, int):
        seed_pts = -stored_pts

    if is_channel and seed_pts is None:
        seed_pts = await _fetch_channel_pts(tg, entity)

    ids: list[int] = []
    page: list[dict[str, Any]] = []
    forward = min_id > 0
    try:
        async for message in tg.iter_messages(
            entity,
            limit=limit,
            min_id=min_id,
            reverse=forward,
            wait_time=pace.PAGE_WAIT_S,
        ):
            page.append(message_to_dict(message, entity))
            if len(page) >= _COMMIT_BATCH:
                ids += _store_page(conn, peer_id, page)
                page = []
    except FLOOD_ERRORS as exc:
        ids += _store_page(conn, peer_id, page)
        raise _flood_stop(
            conn, peer_id, state, ids, chat=chat, seconds=int(exc.seconds)
        ) from exc
    except changes_engine.CHANNEL_LOST_ERRORS:
        ids += _store_page(conn, peer_id, page)
        _keep_error(conn, peer_id, state, ids, "channelUnavailable")
        return {"peer_id": peer_id, "stored": len(ids), "error": "channelUnavailable"}
    ids += _store_page(conn, peer_id, page)
    full_page = len(ids) >= limit
    more_forward = forward and full_page
    _keep_progress(
        conn,
        peer_id,
        state,
        entity,
        chat=chat,
        newest_id=max(ids) if ids else (state or {}).get("newest_id"),
        more=bool(state and state["more"]) or (not forward and full_page),
        channel_pts=-seed_pts
        if (is_channel and more_forward and seed_pts)
        else seed_pts,
    )
    if resumed_reanchor and not more_forward and seed_pts:
        tail_budget = min(CATCHUP_LIMIT, message_budget - len(ids))
        if tail_budget > 0:
            state = store_mod.get_sync_state(conn, peer_id)
            tail = await _catch_up_by_difference(
                tg,
                conn,
                peer_id,
                state,
                entity,
                pts=seed_pts,
                chat=chat,
                limit=tail_budget,
                deny_chats=deny_chats,
            )
            if not isinstance(tail, _Reanchor):
                return {**tail, "stored": len(ids) + int(tail.get("stored") or 0)}
            if tail.pts:
                _keep_progress(
                    conn,
                    peer_id,
                    state,
                    entity,
                    chat=chat,
                    newest_id=(state or {}).get("newest_id"),
                    more=True if state is None else bool(state["more"]),
                    channel_pts=-tail.pts,
                )
        return {"peer_id": peer_id, "stored": len(ids), "more": True}
    return {"peer_id": peer_id, "stored": len(ids), "more": more_forward}


def _store_path(raw: object) -> Path | None:
    path = Path(str(raw))
    return None if path.is_absolute() or ".." in path.parts else path


def _media_candidates(
    conn: sqlite3.Connection,
    account_dir: Path,
    limit: int,
    *,
    deny_chats: frozenset[int] | None = None,
) -> list[sqlite3.Row]:
    if limit <= 0:
        return []
    denied = sorted(safety.denied_peers(deny_chats))
    denied_placeholders = ", ".join("?" for _ in denied)
    base = (
        "SELECT t.peer_id, t.message_id, t.media_path, t.media_kind, m.payload "
        "FROM transcripts AS t JOIN messages AS m "
        "ON m.peer_id = t.peer_id AND m.message_id = t.message_id "
        "WHERE t.media_kind IN ('voice', 'video_note') "
    )
    order = "ORDER BY m.date DESC, t.peer_id DESC, t.message_id DESC"
    pending = conn.execute(
        base
        + f"AND t.peer_id NOT IN ({denied_placeholders}) "
        + "AND (t.media_path IS NULL OR t.media_path = '') "
        + "AND t.media_status IN ('pending', 'retryable') "
        + "AND t.media_attempts < ? "
        + order
        + " LIMIT ?",
        [*denied, media_mod.MAX_MEDIA_ATTEMPTS, limit],
    ).fetchall()
    if len(pending) >= limit:
        return pending

    path_rows = conn.execute(
        "SELECT peer_id, message_id, media_path "
        "FROM transcripts "
        "WHERE media_kind IN ('voice', 'video_note') "
        f"AND peer_id NOT IN ({denied_placeholders}) "
        "AND media_path IS NOT NULL AND media_path <> '' "
        "AND media_status IN ('pending', 'retryable', 'done') "
        "AND media_attempts < ?",
        [*denied, media_mod.MAX_MEDIA_ATTEMPTS],
    ).fetchall()
    vanished: list[tuple[int, int]] = []
    for row in path_rows:
        relative = _store_path(row["media_path"])
        if relative is None or not (account_dir / relative).is_file():
            vanished.append((int(row["peer_id"]), int(row["message_id"])))
    if not vanished:
        return pending
    needed = limit - len(pending)
    missing_rows: list[sqlite3.Row] = []
    for offset in range(0, len(vanished), 200):
        chunk = vanished[offset : offset + 200]
        clauses = " OR ".join("(t.peer_id = ? AND t.message_id = ?)" for _ in chunk)
        params = [value for pair in chunk for value in pair]
        missing_rows.extend(
            conn.execute(
                base
                + "AND t.media_path IS NOT NULL AND t.media_path <> '' "
                + f"AND ({clauses}) "
                + order,
                params,
            ).fetchall()
        )
    missing_rows.sort(
        key=lambda row: (
            json.loads(row["payload"]).get("date") or "",
            int(row["peer_id"]),
            int(row["message_id"]),
        ),
        reverse=True,
    )
    pending.extend(missing_rows[:needed])
    return pending


@dataclass(frozen=True)
class _Saved:
    peer_id: int
    message_id: int
    path: str
    media_kind: str
    fetched: bool


@dataclass(frozen=True)
class _Busy:
    pass


@dataclass(frozen=True)
class _Flooded:
    message_id: int
    seconds: int
    error: BaseException


@dataclass(frozen=True)
class _Aborted:
    error: BaseException


@dataclass(frozen=True)
class _Transient:
    peer_id: int
    message_id: int
    error: BaseException


@dataclass(frozen=True)
class _Failed:
    peer_id: int
    message_id: int
    error: str


type _MediaOutcome = _Saved | _Busy | _Flooded | _Aborted | _Transient | _Failed


async def _download_one(
    tg,
    row: sqlite3.Row,
    *,
    account_alias: str,
    account_dir: Path,
    between_files: pace.Pace,
) -> _MediaOutcome:
    peer_id = int(row["peer_id"])
    message_id = int(row["message_id"])
    try:
        info = json.loads(row["payload"]).get("media_info") or {}
        media_kind = str(row["media_kind"])
        relative = _store_path(
            row["media_path"]
            or media_mod.media_relative_path(
                peer_id, message_id, media_kind=media_kind, mime=info.get("mime")
            )
        )
        if relative is None:
            raise PolicyError("archive media path escapes the account store")
        destination = account_dir / relative
        if destination.exists():
            return _Saved(peer_id, message_id, str(relative), media_kind, False)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        await between_files.wait()
        await media_cmd.download_media(
            tg,
            media_cmd.MediaSource(
                chat=str(peer_id), message_id=message_id, private_channel_id=None
            ),
            account_alias,
            output=str(destination),
            parallel=CLONE_TRANSFER_PARALLEL,
        )
        if not destination.is_file():
            raise RuntimeError("media downloader returned without publishing a file")
        return _Saved(peer_id, message_id, str(relative), media_kind, True)
    except FLOOD_ERRORS as exc:
        return _Flooded(message_id, int(exc.seconds), exc)
    except DownloadBusyError:
        return _Busy()
    except RUN_ABORTING_ERRORS as exc:
        return _Aborted(exc)
    except (telethon_errors.ServerError, telethon_errors.TimedOutError) as exc:
        return _Transient(peer_id, message_id, exc)
    except Exception as exc:
        return _Failed(peer_id, message_id, f"{type(exc).__name__}:{exc}")


async def fetch_media(
    tg,
    conn: sqlite3.Connection,
    *,
    account_alias: str,
    account_user_id: int,
    account_dir: Path,
    limit: int,
    should_stop: Callable[[], bool] | None = None,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    """Download queued voice/video-note media into the account archive.

    The database row is the queue checkpoint; media is published by the
    existing resumable download seam and only then recorded as available.
    An ordinary failed item is retryable until its media attempt cap; a
    permanently unavailable item then becomes terminal.
    """
    counts = {"downloaded": 0, "skipped": 0}
    failed: list[dict[str, Any]] = []
    rows = _media_candidates(conn, account_dir, limit, deny_chats=deny_chats)
    between_files = pace.Pace(
        pace.MEDIA_INTERVAL_S,
        min_interval=pace.MEDIA_MIN_INTERVAL_S,
        max_interval=pace.MEDIA_MAX_INTERVAL_S,
    )
    for offset in range(0, len(rows), ARCHIVE_MEDIA_CONCURRENCY):
        if should_stop is not None and should_stop():
            break
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(
                    _download_one(
                        tg,
                        row,
                        account_alias=account_alias,
                        account_dir=account_dir,
                        between_files=between_files,
                    )
                )
                for row in rows[offset : offset + ARCHIVE_MEDIA_CONCURRENCY]
            ]
        outcomes = [task.result() for task in tasks]
        for outcome in outcomes:
            match outcome:
                case _Saved():
                    with conn:
                        media_mod.set_media_path(
                            conn,
                            outcome.peer_id,
                            outcome.message_id,
                            path=outcome.path,
                            media_kind=outcome.media_kind,
                        )
                    counts["downloaded" if outcome.fetched else "skipped"] += 1
                case _Busy():
                    counts["skipped"] += 1
                case _Failed(peer_id=peer_id, message_id=message_id, error=error):
                    with conn:
                        media_mod.record_media_failure(
                            conn, peer_id, message_id, error=error
                        )
                    failed.append(
                        {"peer_id": peer_id, "message_id": message_id, "error": error}
                    )
                case _Transient(peer_id=peer_id, message_id=message_id, error=error):
                    note(
                        f"archive sync: media pass stopped at {peer_id}/{message_id}: "
                        f"{type(error).__name__}: {error}"
                    )
                case _Flooded() | _Aborted():
                    pass
                case _:
                    assert_never(outcome)
        for outcome in outcomes:
            if isinstance(outcome, _Aborted):
                raise outcome.error
        for outcome in outcomes:
            if isinstance(outcome, _Flooded):
                raise RateLimitError(
                    f"rate limited during archive media fetch of {outcome.message_id}",
                    retry_after=outcome.seconds,
                ) from outcome.error
        if any(isinstance(outcome, _Transient) for outcome in outcomes):
            break
    return {
        "limit": limit,
        "queued": len(rows),
        **counts,
        "failed": failed,
        "remaining": bool(
            _media_candidates(conn, account_dir, 1, deny_chats=deny_chats)
        ),
    }


def _scoped(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    deny_chats: frozenset[int] | None = None,
) -> bool:
    if safety.is_peer_denied(peer_id, deny_chats=deny_chats):
        return False
    return peer_id > 0 or store_mod.in_explicit_scope(conn, peer_id)


def _scoped_queue(
    conn: sqlite3.Connection,
    peers: list[int],
    *,
    deny_chats: frozenset[int] | None = None,
) -> list[int]:
    queue: list[int] = []
    for peer in peers:
        if peer not in queue and _scoped(conn, peer, deny_chats=deny_chats):
            queue.append(int(peer))
    return queue


async def _dialogs_behind(
    tg,
    conn: sqlite3.Connection,
    *,
    stored_only: bool = False,
    deny_chats: frozenset[int] | None = None,
    watermarks: list[tuple[int, int, int | None, int | None]] | None = None,
) -> list[int]:
    """Chats in scope whose newest message is past the stored ``newest_id``.

    The recovery for a lost stretch of updates: one GetDialogs page per 100
    chats, then a catch-up for each chat that moved. ``stored_only`` leaves
    out a chat the archive has never seen: one with no messages stored and
    no backfill. Also refreshes cached read watermarks for every dialog seen.
    """
    moved: list[int] = []
    refreshed: list[tuple[int, int, int | None, int | None]] = []
    async for dialog in pace.paged(tg.iter_dialogs(), pace.DIALOGS_PAGE):
        peer_id = int(dialog.id)
        if safety.is_peer_denied(peer_id, deny_chats=deny_chats):
            continue
        wm = watermarks_from_dialog(getattr(dialog, "dialog", None))
        unread = int(getattr(dialog, "unread_count", 0) or 0)
        refreshed.append((peer_id, unread, wm.read_inbox_max_id, wm.read_outbox_max_id))
        top = int(getattr(getattr(dialog, "message", None), "id", 0) or 0)
        if not top or not _scoped(conn, peer_id, deny_chats=deny_chats):
            continue
        state = store_mod.get_sync_state(conn, peer_id)
        newest = int((state or {}).get("newest_id") or 0)
        if top > newest and (state is not None or not stored_only):
            moved.append(peer_id)
    if watermarks is not None:
        watermarks.extend(refreshed)
    else:
        dialogs_cache.refresh_watermarks(conn, refreshed)
    return moved


def _keep_partial_pass(
    conn: sqlite3.Connection,
    cursor,
    behind: list[int],
    *,
    deny_chats: frozenset[int] | None = None,
) -> None:
    """Store the cursor of a pass cut short, with its chats still to catch up.

    Its events are already applied; without the cursor a later
    ``differenceTooLong`` would drop the edits and deletions they held.
    """
    store_mod.write_account_sync(
        conn,
        changes_cursor=changes_cursor.encode(cursor),
        pending_catchups=_scoped_queue(conn, behind, deny_chats=deny_chats),
    )


async def _start_cursor(
    tg, account: dict[str, Any], new_gaps: list[dict[str, Any]]
) -> tuple[ChangesCursor, bool]:
    if account["changes_cursor"]:
        try:
            return changes_cursor.decode(account["changes_cursor"]), False
        except PolicyError as exc:
            note(f"archive sync: {exc}; starting a new cursor")
            new_gaps.append(gaps_mod.gap("common", reason="cursorUnreadable"))
    return await changes_engine.init_changes(tg), not new_gaps


async def _run_catchups(
    tg,
    conn: sqlite3.Connection,
    queue: list[int],
    *,
    budget: int,
    max_dialogs: int,
    should_stop: Callable[[], bool],
    deny_chats: frozenset[int] | None = None,
) -> tuple[list[dict[str, Any]], list[int], bool]:
    catchups: list[dict[str, Any]] = []
    unfinished: list[int] = []
    between_peers = pace.Pace(pace.PAGE_WAIT_S)
    for index, peer in enumerate(queue):
        if index >= max_dialogs:
            return catchups, unfinished + queue[index:], False
        if should_stop():
            return catchups, unfinished + queue[index:], True
        await between_peers.wait()
        result = await _catch_up_peer(
            tg, conn, peer, message_budget=budget, deny_chats=deny_chats
        )
        catchups.append(result)
        budget = max(0, budget - int(result.get("stored") or 0))
        if result.get("skipped_budget") or result.get("more"):
            unfinished.append(peer)
    return catchups, unfinished, False


async def sync_archive(
    tg,
    conn: sqlite3.Connection,
    *,
    account_user_id: int,
    max_events: int,
    max_dialogs: int,
    max_media: int,
    account_alias: str,
    account_dir: Path,
    should_stop: Callable[[], bool] | None = None,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any]:
    """Apply a full difference pass, then budgeted catch-ups.

    ``max_events`` caps catch-up *message fetches* (network), not how many
    difference events are applied locally: those are always applied in full
    before the changes cursor advances.
    """
    stop = should_stop or (lambda: False)
    account = store_mod.read_account_sync(conn)
    new_gaps: list[dict[str, Any]] = []
    cursor, initialized = await _start_cursor(tg, account, new_gaps)
    doc, cursor, requests = await changes_engine.once(tg, cursor, private_deletes=True)
    interrupted = doc.get("interrupted")
    if interrupted is not None and (new_gaps or initialized):
        raise interrupted
    if doc["too_long"]:
        new_gaps.append(gaps_mod.gap("common", reason="differenceTooLong"))
    events = list(doc.get("events") or [])
    skipped = dict(doc.get("skipped") or {})
    if truncated := sum(1 for event in events if event.get("truncated")):
        skipped["truncated"] = skipped.get("truncated", 0) + truncated
    behind = [
        *account["pending_catchups"],
        *(
            int(event["peer"])
            for event in events
            if event.get("type") == "channel_activity"
            and event.get("peer") is not None
            and not safety.is_peer_denied(int(event["peer"]), deny_chats=deny_chats)
            and store_mod.in_explicit_scope(conn, int(event["peer"]))
        ),
    ]
    recovered: list[int] = []
    refreshed_watermarks: list[tuple[int, int, int | None, int | None]] = []
    if interrupted is None and (new_gaps or initialized):
        recovered = await _dialogs_behind(
            tg,
            conn,
            stored_only=not new_gaps,
            deny_chats=deny_chats,
            watermarks=refreshed_watermarks,
        )
        behind.extend(recovered)
    applied = apply_events(
        conn, events, behind=frozenset(behind), deny_chats=deny_chats
    )
    if interrupted is None and (new_gaps or initialized):
        dialogs_cache.invalidate_watermarks(conn)
        dialogs_cache.refresh_watermarks(conn, refreshed_watermarks)
    if interrupted is not None:
        _keep_partial_pass(conn, cursor, behind, deny_chats=deny_chats)
        raise interrupted
    await _enrich_private_identity(
        tg,
        conn,
        events,
        known_users=doc.get("users") or {},
        deny_chats=deny_chats,
    )
    queued = _scoped_queue(conn, behind, deny_chats=deny_chats)
    catchups, unfinished, stopped = await _run_catchups(
        tg,
        conn,
        queued,
        budget=max_events,
        max_dialogs=max_dialogs,
        should_stop=stop,
        deny_chats=deny_chats,
    )
    stopped = stop() or stopped
    completed = [peer for peer in behind if peer not in set(unfinished)]
    persisted = store_mod.write_account_sync(
        conn,
        changes_cursor=changes_cursor.encode(cursor),
        gaps=new_gaps,
        clear_gap=not unfinished,
        touch_sync=True,
        pending_catchups=unfinished,
        completed_catchups=completed,
    )
    assert persisted is not None
    gaps = store_mod.read_account_sync(conn)["gaps"]
    media = await fetch_media(
        tg,
        conn,
        account_alias=account_alias,
        account_user_id=account_user_id,
        account_dir=account_dir,
        limit=max_media,
        should_stop=should_stop,
        deny_chats=deny_chats,
    )
    stopped = stop() or stopped
    return {
        "initialized": initialized,
        "applied": {
            **{name: applied[name] for name in _APPLIED_COUNTS},
            "received": len(events),
        },
        "catchups": catchups,
        "recovered": len(recovered),
        "media": media,
        "gap": gaps[-1] if gaps else None,
        "gaps": gaps,
        "skipped": skipped,
        "next_cursor": persisted,
        "requests": len(requests),
        "remaining": bool(stopped or unfinished or media["remaining"]),
    }


async def _enrich_private_identity(
    tg,
    conn: sqlite3.Connection,
    events: list[dict[str, Any]],
    *,
    known_users: dict[int, dict[str, Any]] | None = None,
    deny_chats: frozenset[int] | None = None,
) -> None:
    peers = {
        int(event["peer"])
        for event in events
        if event.get("type") in ("message_new", "message_edit")
        and isinstance(event.get("peer"), int)
        and int(event["peer"]) > 0
        and not safety.is_peer_denied(int(event["peer"]), deny_chats=deny_chats)
    }
    known = known_users or {}
    for peer_id in peers:
        state = store_mod.get_sync_state(conn, peer_id)
        if state is None:
            continue
        if state.get("username") and state.get("title"):
            continue
        info = known.get(peer_id)
        if info is not None and (info.get("title") or info.get("username")):
            username = info.get("username")
            title = info.get("title") or state.get("title")
        else:
            try:
                entity = await tg.get_entity(peer_id)
            except RUN_ABORTING_ERRORS:
                raise
            except Exception:
                continue
            username = getattr(entity, "username", None)
            title = scope_mod.entity_title(entity)
        with conn:
            store_mod.upsert_sync_state(
                conn,
                peer_id,
                oldest_id=state.get("oldest_id"),
                newest_id=state.get("newest_id"),
                more=bool(state.get("more")),
                last_error=state.get("last_error"),
                touch_sync=True,
                kind="user",
                title=title,
                username=username,
                chat_ref=f"@{username}" if username else str(peer_id),
            )
