"""Shared resumable download and parallel part upload."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterable,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telethon import TelegramClient, errors as telethon_errors, helpers, utils
from telethon.crypto import AuthKey
from telethon.network import MTProtoSender
from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER

from tgcli import atomic, pace, tg_errors
from tgcli.errors import ConfigError
from tgcli.media_extract import best_photo_size, photo_best_byte_size
from tgcli.state_paths import ensure_parent_dir, restrict_file, state_dir

CHUNK_SIZE = 512 * 1024
CLONE_TRANSFER_PARALLEL = 4
PROGRESS_EVERY_CHUNKS = 16
CHECKPOINT_EVERY_CHUNKS = 32
MAX_FILE_REF_REFRESHES = 2
MULTI_CONN_THRESHOLD = 2 * 1024 * 1024
MULTI_CONN_MAX_SENDERS = 6

Progress = Callable[[int, int | None], None]


def _no_progress(_done: int, _total: int | None) -> None:
    return None


def _photo_with_largest_size_last(media):
    """Return media whose Photo.sizes ends with the highest-resolution size.

    Telethon's ``iter_download`` takes ``sizes[-1]`` while ``File.size`` picks
    by byte count, so a shallow copy reorders the sizes to make both agree on
    the highest resolution without dropping ``dc_id``. Documents pass as-is.
    """
    photo = media.photo if isinstance(media, types.MessageMediaPhoto) else media
    if not isinstance(photo, types.Photo) or len(photo.sizes) <= 1:
        return media
    largest = best_photo_size(photo)
    if largest is None or photo.sizes[-1] is largest:
        return media
    new_photo = types.Photo(
        id=photo.id,
        access_hash=photo.access_hash,
        file_reference=photo.file_reference,
        date=photo.date,
        sizes=[size for size in photo.sizes if size is not largest] + [largest],
        dc_id=photo.dc_id,
        has_stickers=photo.has_stickers or None,
        video_sizes=list(photo.video_sizes) if photo.video_sizes else None,
    )
    if photo is media:
        return new_photo
    return types.MessageMediaPhoto(
        spoiler=media.spoiler,
        live_photo=getattr(media, "live_photo", None),
        photo=new_photo,
        ttl_seconds=media.ttl_seconds,
        video=getattr(media, "video", None),
    )


async def _run_workers(coros: Iterable[Coroutine[Any, Any, None]]) -> None:
    try:
        async with asyncio.TaskGroup() as group:
            for coro in coros:
                group.create_task(coro)
    except ExceptionGroup as eg:
        raise eg.exceptions[0] from eg


@dataclass
class _Every:
    """Run ``action`` once per ``every`` ticks; ``flush`` runs it for the rest."""

    every: int
    action: Callable[[], None]
    pending: int = 0

    def tick(self) -> None:
        self.pending += 1
        if self.pending >= self.every:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            self.action()
            self.pending = 0


def _step_down_wait(flood: BaseException, workers: int) -> int | None:
    """Record ``flood``; the wait to sleep before going serial, or None to raise.

    Only a short Premium speed flood on a parallel transfer steps down.
    """
    wait = max(int(getattr(flood, "seconds", 0)), 1)
    pace.record_flood(wait)
    left = pace.remaining()
    if (
        workers > 1
        and tg_errors.is_premium_flood(flood)
        and wait <= pace.FLOOD_SLEEP_THRESHOLD
        and (left is None or wait <= left)
    ):
        return wait
    return None


async def _refreshed(
    refresh_media: Callable[[], Awaitable[Any]] | None,
    used: int,
    expired: telethon_errors.FileReferenceExpiredError,
) -> Any:
    if refresh_media is None or used >= MAX_FILE_REF_REFRESHES:
        raise expired
    return _photo_with_largest_size_last(await refresh_media())


class DownloadBusyError(ConfigError):
    """Another tg process is downloading this same source right now."""


@contextmanager
def checkpoint_lock(state_path: Path, label: str) -> Generator[None]:
    """Hold the `.lock` beside a download checkpoint for the whole transfer.

    Two runs appending to one `.part` would interleave chunks and wedge every
    later run. Never waits. Re-checks the inode after locking so unlinking
    the lock on completion cannot let two callers lock different files.
    """
    ensure_parent_dir(state_path)
    lock = state_path.with_suffix(".lock")
    while True:
        handle = os.fdopen(os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600), "w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise DownloadBusyError(
                f"media download of {label} is already running in another "
                "tg process; retry when it finishes"
            ) from None
        with contextlib.suppress(FileNotFoundError):
            held, named = os.fstat(handle.fileno()), os.stat(lock)
            if (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino):
                break
        handle.close()
    try:
        yield
    finally:
        handle.close()


def keep_proven_bytes(part: Path, offset: object) -> int | None:
    """Truncate ``part`` to the checkpointed ``offset`` and return it.

    None when no partial file exists or ``offset`` is not a byte count within
    it. Bytes past a valid offset were never checkpointed, so they are cut.
    """
    on_disk = part.stat().st_size if part.is_file() else None
    if on_disk is None or type(offset) is not int or not 0 <= offset <= on_disk:
        return None
    if offset < on_disk:
        with part.open("r+b") as handle:
            handle.truncate(offset)
    return offset


async def download_resumable(
    tg,
    media,
    part: Path,
    *,
    offset: int,
    size: int | None,
    checkpoint: Callable[[int], None],
    progress: Progress | None = None,
    should_stop: Callable[[], bool] | None = None,
    refresh_media: Callable[[], Awaitable[Any]] | None = None,
) -> int:
    """Append ``media`` into ``part`` from ``offset``; return the bytes on disk.

    Serial, so every checkpointed byte survives the run. ``checkpoint`` gets
    the byte count every ``CHECKPOINT_EVERY_CHUNKS`` chunks and on every
    exit; each record is fsynced first so it never claims unwritten bytes.
    """
    report = progress or _no_progress
    ensure_parent_dir(part)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if offset else os.O_TRUNC)
    descriptor = os.open(part, flags, 0o600)
    restrict_file(part)
    with os.fdopen(descriptor, "ab" if offset else "wb") as handle:
        current = offset

        def record() -> None:
            handle.flush()
            os.fsync(handle.fileno())
            checkpoint(current)

        saves = _Every(CHECKPOINT_EVERY_CHUNKS, record)
        reports = _Every(PROGRESS_EVERY_CHUNKS, lambda: report(current, size))
        media = _photo_with_largest_size_last(media)
        refreshes = 0
        try:
            while True:
                try:
                    async for chunk in tg.iter_download(
                        media, offset=current, request_size=CHUNK_SIZE
                    ):
                        handle.write(bytes(chunk))
                        current = handle.tell()
                        saves.tick()
                        reports.tick()
                        if should_stop is not None and should_stop():
                            break
                    break
                except telethon_errors.FileReferenceExpiredError as expired:
                    media = await _refreshed(refresh_media, refreshes, expired)
                    refreshes += 1
        except BaseException:
            try:
                record()
            except Exception as exc:
                import logging

                logging.getLogger(__name__).debug("transfer checkpoint error: %s", exc)
            raise
        record()
        reports.flush()
    return current


class _StopRequested(Exception):
    """A worker saw ``should_stop``; the windowed download ends cleanly."""


class _FallbackSingleSender(Exception):
    """Multi-connection transfer needs Telethon's single-sender fallback."""


def _supports_multi_conn(tg: Any) -> bool:
    return isinstance(tg, TelegramClient)


def _file_location(media: Any) -> tuple[int | None, Any]:
    try:
        info = utils._get_file_info(media)
    except (TypeError, ValueError, AttributeError):
        return None, None
    dc_id = getattr(info, "dc_id", None)
    location = getattr(info, "location", None)
    if not isinstance(dc_id, int) or location is None:
        return None, None
    return dc_id, location


def _dc_keys_path(tg: Any) -> Path | None:
    session = getattr(tg, "session", None)
    filename = getattr(session, "filename", None)
    if isinstance(filename, str) and filename:
        session_name = Path(filename).stem
    else:
        session_name = getattr(tg, "_tgcli_session_name", None)
    if not session_name:
        return None
    primary_key = getattr(getattr(session, "auth_key", None), "key", None)
    suffix = ""
    if isinstance(primary_key, (bytes, bytearray)) and primary_key:
        suffix = "-" + hashlib.sha256(bytes(primary_key)).hexdigest()[:12]
    return state_dir() / "dc_keys" / f"{str(session_name).casefold()}{suffix}.json"


def _load_dc_auth_key(tg: Any, dc_id: int) -> AuthKey | None:
    path = _dc_keys_path(tg)
    if path is None or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        encoded = raw.get(str(dc_id)) if isinstance(raw, dict) else None
        if not isinstance(encoded, str):
            return None
        key_bytes = base64.b64decode(encoded.encode("ascii"), validate=True)
        if len(key_bytes) != 256:
            return None
        return AuthKey(key_bytes)
    except (OSError, ValueError, TypeError):
        return None


def _save_dc_auth_key(tg: Any, dc_id: int, auth_key: Any) -> None:
    key_bytes = getattr(auth_key, "key", None)
    if not isinstance(key_bytes, (bytes, bytearray)) or len(key_bytes) != 256:
        return
    path = _dc_keys_path(tg)
    if path is None:
        return
    data: dict[str, str] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = {
                    str(k): str(v)
                    for k, v in raw.items()
                    if isinstance(k, str) and isinstance(v, str)
                }
        except (OSError, ValueError):
            data = {}
    data[str(dc_id)] = base64.b64encode(bytes(key_bytes)).decode("ascii")
    try:
        ensure_parent_dir(path)
        atomic.replace_text(path, json.dumps(data, sort_keys=True), durable=False)
        restrict_file(path)
    except OSError:
        pass


def _evict_dc_auth_key(tg: Any, dc_id: int) -> None:
    path = _dc_keys_path(tg)
    if path is None or not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and str(dc_id) in raw:
            raw.pop(str(dc_id), None)
            atomic.replace_text(path, json.dumps(raw, sort_keys=True), durable=False)
            restrict_file(path)
    except (OSError, ValueError):
        pass


async def _connect_sender_with_key(tg: Any, dc_id: int, auth_key: Any) -> Any:
    dc = await tg._get_dc(dc_id)
    sender = MTProtoSender(auth_key, loggers=tg._log)
    await sender.connect(
        tg._connection(
            dc.ip_address,
            dc.port,
            dc.id,
            loggers=tg._log,
            proxy=tg._proxy,
            local_addr=tg._local_addr,
        )
    )
    try:
        init_req = tg._init_request
        await sender.send(
            functions.InvokeWithLayerRequest(
                LAYER,
                functions.InitConnectionRequest(
                    api_id=init_req.api_id,
                    device_model=init_req.device_model,
                    system_version=init_req.system_version,
                    app_version=init_req.app_version,
                    system_lang_code=init_req.system_lang_code,
                    lang_pack=init_req.lang_pack,
                    lang_code=init_req.lang_code,
                    query=functions.help.GetConfigRequest(),
                ),
            )
        )
    except BaseException:
        await _close_senders([sender])
        raise
    return sender


_STALE_DC_KEY_ERRORS = (
    telethon_errors.AuthKeyUnregisteredError,
    telethon_errors.AuthKeyNotFound,
    telethon_errors.UnauthorizedError,
    telethon_errors.SecurityError,
    telethon_errors.InvalidBufferError,
)


async def _open_dc_sender(tg: Any, dc_id: int) -> Any:
    """Open an independent TCP MTProtoSender bound to ``dc_id``."""
    if dc_id == getattr(tg.session, "dc_id", None):
        return await _connect_sender_with_key(tg, dc_id, tg.session.auth_key)
    cached_key = _load_dc_auth_key(tg, dc_id)
    if cached_key is not None:
        try:
            return await _connect_sender_with_key(tg, dc_id, cached_key)
        except (*_STALE_DC_KEY_ERRORS, ValueError):
            _evict_dc_auth_key(tg, dc_id)
    sender = await tg._create_exported_sender(dc_id)
    _save_dc_auth_key(tg, dc_id, getattr(sender, "auth_key", None))
    return sender


async def _close_senders(senders: list[Any]) -> None:
    await asyncio.gather(*(s.disconnect() for s in senders), return_exceptions=True)


class _TransferPool:
    """Per-DC MTProtoSender pool, scoped to one transfer or a whole sync run."""

    def __init__(self, tg: Any) -> None:
        self.tg = tg
        self._idle: dict[int, list[Any]] = {}
        self._export_locks: dict[int, asyncio.Lock] = {}

    async def acquire(self, dc_id: int | None, count: int) -> list[Any]:
        """Up to ``count`` senders on ``dc_id``; [] unless at least two open."""
        if dc_id is None:
            return []
        bucket = self._idle.setdefault(dc_id, [])
        taken = [bucket.pop() for _ in range(min(count, len(bucket)))]
        need = count - len(taken)
        opened: list[Any] = []
        failures: list[BaseException] = []
        session = getattr(self.tg, "session", None)
        try:
            if (
                need > 1
                and session is not None
                and dc_id != getattr(session, "dc_id", None)
                and _load_dc_auth_key(self.tg, dc_id) is None
            ):
                lock = self._export_locks.setdefault(dc_id, asyncio.Lock())
                async with lock:
                    if _load_dc_auth_key(self.tg, dc_id) is None:
                        try:
                            first = await _open_dc_sender(self.tg, dc_id)
                            opened.append(first)
                            need -= 1
                        except tg_errors.RUN_ABORTING_ERRORS:
                            raise
                        except Exception as exc:
                            failures.append(exc)
                            need = 0
            if need > 0:
                results = await asyncio.gather(
                    *(_open_dc_sender(self.tg, dc_id) for _ in range(need)),
                    return_exceptions=True,
                )
                failures.extend(r for r in results if isinstance(r, BaseException))
                opened.extend(r for r in results if not isinstance(r, BaseException))
            if not failures and len(taken) + len(opened) >= 2:
                return taken + opened
        except BaseException:
            bucket.extend(taken)
            await _close_senders(opened)
            raise
        bucket.extend(taken)
        await _close_senders(opened)
        for failure in failures:
            if not isinstance(failure, Exception):
                raise failure
            if isinstance(failure, tg_errors.RUN_ABORTING_ERRORS):
                raise failure
        return []

    async def release(
        self, dc_id: int | None, senders: list[Any], *, healthy: bool
    ) -> None:
        if dc_id is None or not senders:
            return
        if healthy:
            self._idle.setdefault(dc_id, []).extend(senders)
        else:
            await _close_senders(senders)

    async def close(self) -> None:
        senders = [s for bucket in self._idle.values() for s in bucket]
        self._idle.clear()
        await _close_senders(senders)


_ACTIVE_POOL: ContextVar[_TransferPool | None] = ContextVar(
    "tgcli_transfer_pool", default=None
)


@asynccontextmanager
async def transfer_pool(tg: Any) -> AsyncGenerator[_TransferPool]:
    """Keep multi-connection DC senders open across files in a sync run."""
    existing = _ACTIVE_POOL.get()
    if existing is not None and existing.tg is tg:
        yield existing
        return
    pool = _TransferPool(tg)
    token = _ACTIVE_POOL.set(pool)
    try:
        yield pool
    finally:
        _ACTIVE_POOL.reset(token)
        await pool.close()


async def _sender_chunks(
    sender: Any,
    location: Any,
    position: int,
    stride: int,
    *,
    tg: Any = None,
    dc_id: int | None = None,
) -> AsyncIterator[bytes]:
    is_foreign_dc = (
        tg is not None
        and dc_id is not None
        and dc_id != getattr(getattr(tg, "session", None), "dc_id", None)
    )
    while True:
        try:
            result = await sender.send(
                functions.upload.GetFileRequest(
                    location=location, offset=position, limit=CHUNK_SIZE
                )
            )
        except telethon_errors.FileMigrateError as exc:
            raise _FallbackSingleSender from exc
        except _STALE_DC_KEY_ERRORS as exc:
            if is_foreign_dc and dc_id is not None:
                _evict_dc_auth_key(tg, dc_id)
                raise _FallbackSingleSender from exc
            raise
        if isinstance(result, types.upload.FileCdnRedirect):
            raise _FallbackSingleSender
        yield getattr(result, "bytes", b"")
        position += stride


@dataclass(frozen=True)
class _Finished:
    """Every lane ran out of file, or ``should_stop`` asked to end."""


@dataclass(frozen=True)
class _Replan:
    """Start a new round of lanes at the proven prefix."""

    pooled: bool


@dataclass(frozen=True)
class _GoSerial:
    """Finish the rest with :func:`download_resumable` after ``wait_s``."""

    wait_s: int


type _Round = _Finished | _Replan | _GoSerial


@dataclass
class _Window:
    """One windowed download: its file, lanes and the proven prefix."""

    tg: Any
    media: Any
    descriptor: int
    prefix: int
    size: int
    parallel: int
    checkpoint: Callable[[int], None]
    report: Progress
    should_stop: Callable[[], bool] | None
    refresh_media: Callable[[], Awaitable[Any]] | None
    finished: dict[int, int] = field(default_factory=dict)
    refreshes: int = 0

    def __post_init__(self) -> None:
        self.saves = _Every(CHECKPOINT_EVERY_CHUNKS, self.record)
        self.reports = _Every(
            PROGRESS_EVERY_CHUNKS, lambda: self.report(self.prefix, self.size)
        )

    def record(self) -> None:
        os.fsync(self.descriptor)
        self.checkpoint(self.prefix)

    async def lane(self, chunks: AsyncIterator[Any], at: int, stride: int) -> None:
        async for chunk in chunks:
            data = bytes(chunk)
            if not data:
                return
            os.pwrite(self.descriptor, data, at)
            self.finished[at] = len(data)
            while self.prefix in self.finished:
                self.prefix += self.finished.pop(self.prefix)
            self.saves.tick()
            self.reports.tick()
            if self.should_stop is not None and self.should_stop():
                raise _StopRequested
            at += stride
            if at >= self.size or len(data) < CHUNK_SIZE:
                return

    async def run_round(self, pool: _TransferPool, pooled: bool) -> _Round:
        start = self.prefix
        workers = max(1, min(self.parallel, -(-(self.size - start) // CHUNK_SIZE)))
        dc_id, location = (
            _file_location(self.media) if pooled and workers > 1 else (None, None)
        )
        senders = await pool.acquire(dc_id, min(workers, MULTI_CONN_MAX_SENDERS))
        lanes = senders or [None] * workers
        stride = len(lanes) * CHUNK_SIZE

        def chunks(at: int, sender: Any) -> AsyncIterator[Any]:
            if sender is None:
                return self.tg.iter_download(
                    self.media, offset=at, stride=stride, request_size=CHUNK_SIZE
                )
            return _sender_chunks(sender, location, at, stride, tg=self.tg, dc_id=dc_id)

        healthy = True
        try:
            await _run_workers(
                self.lane(chunks(at, sender), at, stride)
                for at, sender in zip(itertools.count(start, CHUNK_SIZE), lanes)
            )
            return _Finished()
        except _StopRequested:
            return _Finished()
        except _FallbackSingleSender:
            healthy = False
            return _Replan(pooled=False)
        except telethon_errors.FileReferenceExpiredError as expired:
            self.media = await _refreshed(self.refresh_media, self.refreshes, expired)
            self.refreshes += 1
            return _Replan(pooled=bool(senders))
        except tg_errors.FLOOD_ERRORS as flood:
            wait = _step_down_wait(flood, workers)
            if wait is None:
                raise
            return _GoSerial(wait)
        except BaseException:
            healthy = False
            raise
        finally:
            await pool.release(dc_id, senders, healthy=healthy)

    async def run(self) -> _Round:
        """Run rounds until one ends the window; always leave a checkpoint."""
        outcome: _Round = _Replan(
            pooled=_supports_multi_conn(self.tg) and self.size >= MULTI_CONN_THRESHOLD
        )
        try:
            async with transfer_pool(self.tg) as pool:
                while isinstance(outcome, _Replan):
                    self.finished.clear()
                    if self.prefix >= self.size:
                        outcome = _Finished()
                    elif self.prefix % CHUNK_SIZE:
                        outcome = _GoSerial(0)
                    else:
                        outcome = await self.run_round(pool, outcome.pooled)
        except BaseException:
            try:
                self.record()
            except Exception as exc:
                import logging

                logging.getLogger(__name__).debug("transfer checkpoint error: %s", exc)
            raise
        finally:
            with contextlib.suppress(OSError):
                os.ftruncate(self.descriptor, self.prefix)
        self.record()
        return outcome


async def download_resumable_windowed(
    tg,
    media,
    part: Path,
    *,
    offset: int,
    size: int,
    parallel: int,
    checkpoint: Callable[[int], None],
    progress: Progress | None = None,
    should_stop: Callable[[], bool] | None = None,
    refresh_media: Callable[[], Awaitable[Any]] | None = None,
) -> int:
    """:func:`download_resumable` with ``parallel`` chunk requests in flight.

    Large files on a real ``TelegramClient`` stream over up to
    ``MULTI_CONN_MAX_SENDERS`` sockets to the file's DC; anything else uses
    Telethon's ``iter_download`` with a stride. Only the contiguous prefix of
    finished chunks is checkpointed, so the resume contract is the serial one.
    An error on one lane cancels the others, records the prefix and re-raises.
    """
    window: _Window | None = None
    if offset % CHUNK_SIZE == 0:
        ensure_parent_dir(part)
        descriptor = os.open(part, os.O_WRONLY | os.O_CREAT, 0o600)
        restrict_file(part)
        try:
            os.ftruncate(descriptor, offset)
            window = _Window(
                tg,
                _photo_with_largest_size_last(media),
                descriptor,
                offset,
                size,
                parallel,
                checkpoint,
                progress or _no_progress,
                should_stop,
                refresh_media,
            )
            outcome = await window.run()
        finally:
            os.close(descriptor)
        match outcome:
            case _GoSerial(wait_s=wait_s) if window.prefix < size:
                if wait_s:
                    await asyncio.sleep(wait_s)
                offset, media = window.prefix, window.media
            case _:
                window.reports.flush()
                return window.prefix
    return await download_resumable(
        tg,
        media,
        part,
        offset=offset,
        size=size,
        checkpoint=checkpoint,
        progress=progress,
        should_stop=should_stop,
        refresh_media=refresh_media,
    )


async def upload_parts(
    tg,
    path: Path | str,
    *,
    parallel: int = CLONE_TRANSFER_PARALLEL,
    file_name: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> types.TypeInputFile:
    """Upload ``path`` with up to ``parallel`` concurrent Save*FilePart RPCs.

    Any failure cancels sibling workers; a short Premium flood finishes the
    remaining parts serially.
    """
    if parallel < 1:
        raise ValueError("parallel must be positive")
    path = Path(path)
    file_size = path.stat().st_size
    part_size = (
        CHUNK_SIZE
        if file_size >= 1024 * 1024
        else int(utils.get_appropriated_part_size(file_size) * 1024)
    )
    part_count = max(1, -(-file_size // part_size))
    file_id = helpers.generate_random_long()
    is_big = file_size > 10 * 1024 * 1024
    done: set[int] = set()
    uploaded = 0
    reports = _Every(
        PROGRESS_EVERY_CHUNKS,
        lambda: progress(uploaded, file_size) if progress is not None else None,
    )

    async def worker(first: int, step: int, send: Callable[[Any], Awaitable[Any]]):
        nonlocal uploaded
        with path.open("rb") as handle:
            for index in range(first, part_count, step):
                if index in done:
                    continue
                handle.seek(index * part_size)
                data = handle.read(part_size)
                request = (
                    functions.upload.SaveBigFilePartRequest(
                        file_id, index, part_count, data
                    )
                    if is_big
                    else functions.upload.SaveFilePartRequest(file_id, index, data)
                )
                if not await send(request):
                    raise RuntimeError(f"Failed to upload file part {index}")
                done.add(index)
                uploaded += len(data)
                reports.tick()

    workers = min(parallel, part_count)
    dc_id = getattr(getattr(tg, "session", None), "dc_id", None)
    pool_dc = (
        dc_id
        if isinstance(dc_id, int)
        and _supports_multi_conn(tg)
        and file_size >= MULTI_CONN_THRESHOLD
        and workers > 1
        else None
    )
    async with transfer_pool(tg) as pool:
        senders = await pool.acquire(pool_dc, min(workers, MULTI_CONN_MAX_SENDERS))
        lanes = [sender.send for sender in senders] or [tg] * workers
        healthy = True
        try:
            await _run_workers(
                worker(index, len(lanes), send) for index, send in enumerate(lanes)
            )
        except tg_errors.FLOOD_ERRORS as flood:
            wait = _step_down_wait(flood, workers)
            if wait is None:
                raise
            await asyncio.sleep(wait)
            await worker(0, 1, tg)
        except BaseException:
            healthy = False
            raise
        finally:
            await pool.release(pool_dc, senders, healthy=healthy)
    reports.flush()
    name = file_name or path.name or str(file_id)
    if is_big:
        return types.InputFileBig(file_id, part_count, name)
    with path.open("rb") as digest_handle:
        md5_hex = hashlib.file_digest(digest_handle, "md5").hexdigest()
    return types.InputFile(
        id=file_id,
        parts=part_count,
        name=name,
        md5_checksum=md5_hex,
    )


def media_identity(media) -> int | None:
    """Telegram's own id for a media object, or None when it has none.

    A source can replace the file behind a message, and byte length cannot
    tell the two apart (#169, #180); the document/photo id changes with the
    file. The last fallback reads ``media.id``: right for a bare ``Document``,
    wrong for ``MessageMediaStory`` (a story id), which is harmless only
    because Telethon cannot download such media at all.
    """
    for candidate in (
        getattr(media, "document", None),
        getattr(media, "photo", None),
        media,
    ):
        value = getattr(candidate, "id", None)
        if type(value) is int:
            return value
    return None


def media_byte_size(message) -> int | None:
    """Best-effort media size matching the PhotoSize chosen for download."""
    media = getattr(message, "media", None)
    photo = getattr(media, "photo", None)
    for size in (
        photo_best_byte_size(photo) if isinstance(photo, types.Photo) else None,
        getattr(getattr(message, "file", None), "size", None),
        getattr(getattr(media, "document", None), "size", None),
    ):
        if isinstance(size, int) and size > 0:
            return size
    return None
