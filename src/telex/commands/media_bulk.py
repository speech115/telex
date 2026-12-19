"""`tg media download` over many messages, and `tg media manifest`."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import assert_never

from telethon import errors as telethon_errors

from telex import chatref, pace, safety
from telex.commands import media
from telex.errors import (
    NotFoundError,
    PartialFailure,
    PolicyError,
    RateLimitError,
    TelexError,
)
from telex.messages import dialog_name, media_kind
from telex.rich_message import extract_attachments
from telex.tg_errors import FLOOD_ERRORS
from telex.transfer import Progress

BULK_DOWNLOAD_CAP = 100
BULK_MEDIA_CONCURRENCY = 3
ALBUM_NEIGHBOR_WINDOW = 10
EXISTING_OUTPUT = "output path already exists: "

type Row = dict[str, object]


def parse_message_ids(raw: str) -> list[int]:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise PolicyError("--message-ids must list at least one id")
    ids: list[int] = []
    for part in parts:
        try:
            value = int(part)
        except ValueError as exc:
            raise PolicyError(f"invalid message id in --message-ids: {part!r}") from exc
        if value < 1:
            raise PolicyError(f"invalid message id in --message-ids: {part!r}")
        ids.append(value)
    if len(ids) > BULK_DOWNLOAD_CAP:
        raise PolicyError(
            f"--message-ids accepts at most {BULK_DOWNLOAD_CAP} ids (got {len(ids)})"
        )
    return ids


@dataclass(frozen=True)
class _Downloaded:
    row: Row


@dataclass(frozen=True)
class _Skipped:
    row: Row


@dataclass(frozen=True)
class _Failed:
    """A failed row; ``cause`` set when the failure must stop the batch."""

    row: Row
    cause: BaseException | None


type _Outcome = _Downloaded | _Skipped | _Failed


@dataclass(frozen=True)
class _Job:
    source: media.MediaSource
    target: media._DownloadTarget
    path: Path


@dataclass
class _Batch:
    items: list[Row] = field(default_factory=list)
    failed: list[Row] = field(default_factory=list)
    skipped: list[Row] = field(default_factory=list)
    hard_error: BaseException | None = None

    def add(self, outcome: _Outcome) -> None:
        match outcome:
            case _Downloaded(row=row):
                self.items.append(row)
            case _Skipped(row=row):
                self.skipped.append(row)
            case _Failed(row=row, cause=cause):
                self.failed.append(row)
                if self.hard_error is None:
                    self.hard_error = cause
            case _:
                assert_never(outcome)


async def _download_one(
    tg,
    job: _Job,
    account_alias: str,
    progress: Progress | None,
    between_files: pace.Pace,
) -> _Outcome:
    await between_files.wait()
    message_id = job.source.message_id
    try:
        result = await media.download_media(
            tg,
            job.source,
            account_alias,
            output=str(job.path),
            progress=progress,
            target=job.target,
        )
    except NotFoundError as exc:
        return _Failed({"message_id": message_id, "error": str(exc)}, None)
    except FLOOD_ERRORS as exc:
        return _Failed({"message_id": message_id, "error": str(exc)}, exc)
    except telethon_errors.UnauthorizedError:
        raise
    except Exception as exc:
        if isinstance(exc, PolicyError) and str(exc).startswith(EXISTING_OUTPUT):
            return _Skipped({"message_id": message_id, "reason": str(exc)})
        return _Failed({"message_id": message_id, "error": str(exc)}, exc)
    return _Downloaded(
        {
            "message_id": message_id,
            "path": result["path"],
            "bytes": result["bytes"],
            "resumed": result["resumed"],
        }
    )


def _failure_cause(hard_error: BaseException | None) -> TelexError:
    if isinstance(hard_error, FLOOD_ERRORS):
        return RateLimitError(
            f"rate limited for {hard_error.seconds}s", retry_after=hard_error.seconds
        )
    if isinstance(hard_error, TelexError):
        return hard_error
    if hard_error is not None:
        return TelexError(str(hard_error))
    return NotFoundError("one or more media messages were not found")


async def download_media_bulk(
    tg,
    chat: str,
    account_alias: str,
    *,
    message_ids: list[int] | None = None,
    kind: str | None = None,
    since: datetime | None = None,
    limit: int | None = None,
    output: str | None = None,
    progress: Progress | None = None,
    resolved_entity=None,
    preloaded_messages: list | None = None,
    private_channel_id: int | None = None,
) -> dict:
    """Download many media messages. Raises PartialFailure if any fail."""
    if resolved_entity is not None:
        entity = resolved_entity
        safety.enforce_peer_allowed(chatref.marked_peer_id(entity))
    else:
        try:
            entity = await chatref.resolve(tg, chat)
        except ValueError:
            raise NotFoundError(f"dialog not found: {chat!r}") from None
    effective_limit = BULK_DOWNLOAD_CAP if limit is None else limit
    if effective_limit < 1:
        raise PolicyError("bulk media --limit must be positive")
    if effective_limit > BULK_DOWNLOAD_CAP:
        raise PolicyError(f"bulk media --limit may not exceed {BULK_DOWNLOAD_CAP}")
    output_dir = Path(output).expanduser() if output else Path.home() / "Downloads"
    output_dir.mkdir(parents=True, exist_ok=True)

    batch = _Batch()
    wave: list[_Job] = []
    between_files = pace.Pace(
        pace.MEDIA_INTERVAL_S,
        min_interval=pace.MEDIA_MIN_INTERVAL_S,
        max_interval=pace.MEDIA_MAX_INTERVAL_S,
    )

    async def flush() -> bool:
        """Download the wave together; True when a failure stops the batch."""
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(
                        _download_one(tg, job, account_alias, progress, between_files)
                    )
                    for job in wave
                ]
        except ExceptionGroup as eg:
            raise eg.exceptions[0] from eg
        wave.clear()
        for task in tasks:
            batch.add(task.result())
        return batch.hard_error is not None

    from telex import transfer

    used_paths: set[Path] = set()
    async with transfer.transfer_pool(tg):
        async for message_id, attachment_index, found in _candidates(
            tg,
            entity,
            message_ids=message_ids,
            kind=kind,
            since=since,
            preloaded_messages=preloaded_messages,
        ):
            if len(batch.items) >= effective_limit:
                break
            if isinstance(found, NotFoundError):
                batch.add(
                    _Failed({"message_id": message_id, "error": str(found)}, None)
                )
                continue
            source = media.MediaSource(
                chat=None if private_channel_id is not None else chat,
                message_id=message_id,
                private_channel_id=private_channel_id,
                attachment_index=attachment_index,
            )
            unprefixed = media.safe_filename(found.filename, message_id)
            path = output_dir / f"{message_id}-{unprefixed}"
            if path in used_paths and attachment_index is not None:
                path = output_dir / f"{message_id}-{attachment_index + 1}-{unprefixed}"
            used_paths.add(path)
            media._adopt_checkpoint(
                source,
                [output_dir / unprefixed, output_dir / f"media-{message_id}.bin"],
                path,
            )
            wave.append(_Job(source, found, path))
            if len(wave) >= BULK_MEDIA_CONCURRENCY or (
                len(batch.items) + len(wave) >= effective_limit
            ):
                if await flush():
                    break
        if batch.hard_error is None:
            await flush()

    data = {
        "dialog": {"id": entity.id, "name": dialog_name(entity, chat)},
        "items": batch.items,
        "count": len(batch.items),
        "failed": batch.failed,
        "skipped": batch.skipped,
    }
    if batch.failed or batch.hard_error is not None:
        raise PartialFailure(
            f"bulk media download finished with {len(batch.failed)} failure(s)",
            data,
            cause=_failure_cause(batch.hard_error),
        )
    return data


async def download_media_album(
    tg,
    source: media.MediaSource,
    account_alias: str,
    *,
    output: str | None = None,
    progress: Progress | None = None,
) -> dict:
    """Download every media message belonging to ``source``'s Telegram album."""
    if source.message_id is None:
        raise NotFoundError(f"invalid media source: {media._source_label(source)}")
    message_id = source.message_id
    low = max(1, message_id - ALBUM_NEIGHBOR_WINDOW)
    window_ids = list(range(low, message_id + ALBUM_NEIGHBOR_WINDOW + 1))

    async def fetch_window(peer):
        raw = await tg.get_messages(peer, ids=window_ids)
        items = list(raw) if raw is not None else []
        seen = next(
            (
                getattr(item, "chat", None)
                for item in items
                if item is not None and getattr(item, "chat", None) is not None
            ),
            None,
        )
        return items, seen

    try:
        if source.private_channel_id is not None:
            entity = await media._resolve_private_entity(
                tg, source.private_channel_id, account_alias
            )
            neighbors, _ = await fetch_window(entity)
        else:
            assert source.chat is not None
            entity, neighbors = await chatref.resolve_with(
                tg, source.chat, fetch_window
            )
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {source.chat!r}") from None

    anchor = next(
        (
            item
            for item in neighbors
            if item is not None and getattr(item, "id", None) == message_id
        ),
        None,
    )
    if anchor is None:
        raise NotFoundError(f"downloadable media not found: {message_id}")
    grouped_id = getattr(anchor, "grouped_id", None)
    if grouped_id is None:
        album = [anchor] if media.message_targets(anchor, anchor.id) else []
    else:
        album = sorted(
            (
                item
                for item in neighbors
                if item is not None
                and getattr(item, "grouped_id", None) == grouped_id
                and getattr(item, "media", None)
            ),
            key=lambda item: item.id,
        )
    if not album:
        raise NotFoundError(f"downloadable media not found: {message_id}")

    chat_label = (
        f"-100{source.private_channel_id}"
        if source.private_channel_id is not None
        else (source.chat or str(entity.id))
    )
    return await download_media_bulk(
        tg,
        chat_label,
        account_alias,
        message_ids=[item.id for item in album],
        output=output,
        progress=progress,
        resolved_entity=entity,
        preloaded_messages=album,
        private_channel_id=source.private_channel_id,
    )


def _before(message, since: datetime | None) -> bool:
    return since is not None and message.date is not None and message.date < since


async def _candidates(
    tg,
    entity,
    *,
    message_ids: list[int] | None,
    kind: str | None,
    since: datetime | None,
    preloaded_messages: list | None,
) -> AsyncIterator[tuple[int, int | None, media._DownloadTarget | NotFoundError]]:
    """Yield ``(message_id, attachment_index, target)``, or a NotFoundError.

    Explicit ids that are gone or carry no media fail one row each, so the
    caller records them and keeps going.
    """
    if message_ids is None:
        async for message in tg.iter_messages(
            entity, limit=None, wait_time=pace.PAGE_WAIT_S
        ):
            if _before(message, since):
                return
            targets = media.message_targets(message, message.id, kind=kind)
            multi = len(targets) > 1
            for index, target in enumerate(targets):
                yield message.id, (index if multi else None), target
        return
    fetched = (
        preloaded_messages
        if preloaded_messages is not None
        else await tg.get_messages(entity, ids=list(message_ids))
    )
    by_id = {m.id: m for m in fetched or () if m is not None}
    missing = (
        "message" if kind is not None or since is not None else "downloadable media"
    )
    for message_id in message_ids:
        message = by_id.get(message_id)
        if message is None:
            yield (
                message_id,
                None,
                NotFoundError(f"{missing} not found: {message_id}"),
            )
        elif _before(message, since):
            continue
        else:
            all_targets = media.message_targets(message, message_id)
            if not all_targets:
                if kind is not None:
                    continue
                yield (
                    message_id,
                    None,
                    NotFoundError(f"downloadable media not found: {message_id}"),
                )
                continue
            targets = (
                all_targets
                if kind is None
                else media.message_targets(message, message_id, kind=kind)
            )
            multi = len(targets) > 1
            for index, target in enumerate(targets):
                yield message_id, (index if multi else None), target


async def manifest(
    tg,
    source: str,
    *,
    kind: str | None = None,
    since: datetime | None = None,
    limit: int = 100,
) -> dict:
    async def fetch(peer):
        found = []
        seen = None
        async for message in tg.iter_messages(
            peer, limit=limit, wait_time=pace.INTERACTIVE_PAGE_WAIT
        ):
            seen = seen or getattr(message, "chat", None)
            if _before(message, since):
                break
            found.append(message)
        return found, seen

    try:
        entity, messages = await chatref.resolve_with(tg, source, fetch)
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {source!r}") from None

    items = []
    for message in messages:
        if getattr(message, "media", None):
            found = media_kind(message)
            if found is None or (kind is not None and found != kind):
                continue
            file = getattr(message, "file", None)
            items.append(
                {
                    "message_id": message.id,
                    "type": found,
                    "size": getattr(file, "size", None),
                    "mime": getattr(file, "mime_type", None),
                    "filename": getattr(file, "name", None),
                }
            )
            continue
        for attachment in extract_attachments(getattr(message, "rich_message", None)):
            if kind is not None and attachment.kind != kind:
                continue
            items.append(
                {
                    "message_id": message.id,
                    "type": attachment.kind,
                    "size": attachment.size,
                    "mime": attachment.mime,
                    "filename": attachment.name,
                }
            )
    return {
        "dialog": {"id": entity.id, "name": dialog_name(entity, source)},
        "items": items,
        "count": len(items),
    }
