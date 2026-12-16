"""Session files, per-account locks, Telethon client lifecycle."""

from __future__ import annotations

import asyncio
import fcntl
import platform
import time
from collections.abc import Generator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from tgcli import __version__, keep, pace, trace
from tgcli.config import Account
from tgcli.errors import ConfigError
from tgcli.output import note
from tgcli.session_paths import (
    _role_stem as _role_stem,
    list_roles as list_roles,
    lock_file_held as lock_file_held,
    lock_held as lock_held,
    role_session_files as role_session_files,
    session_label as session_label,
    session_path as session_path,
)
from tgcli.state_paths import create_private, ensure_state_dir, restrict_file

if TYPE_CHECKING:
    from telethon import TelegramClient

Client: Any = None


def _client_factory() -> Any:
    if Client is not None:
        return Client
    from tgcli.client import Client as real_client

    return real_client


BUSY_WAIT_SECONDS = 120.0
_BUSY_POLL_SECONDS = 0.1


@contextmanager
def session_file_lock(
    session_file: Path,
    *,
    label: str | None = None,
    busy_error: type[BaseException] = ConfigError,
    wait: float = 0.0,
) -> Generator[IO[str]]:
    """Acquire the ``.lock`` beside ``session_file``.

    ``LOCK_EX``, polling up to ``wait`` seconds while another process holds
    it. The wait counts against `--timeout` like any other time, and it never
    outlasts `--max-runtime`. Past it, raises
    ``busy_error`` (default ``ConfigError``; mutation paths pass
    ``PolicyError``). Callers must not open the flock themselves.
    """

    name = label if label is not None else session_file.stem
    remaining_runtime = pace.remaining()
    if remaining_runtime is not None:
        wait = min(wait, max(remaining_runtime, 0.0))
    deadline = time.monotonic() + wait
    announced = False
    next_release = quiet_until = 0.0
    handle = session_file.with_suffix(".lock").open("w")
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                now = time.monotonic()
                if now >= next_release:
                    if keep.release(session_file) and not quiet_until:
                        quiet_until = now + keep.RELEASE_QUIET_SECONDS
                        grace = keep.RELEASE_GRACE_SECONDS
                        rem = pace.remaining()
                        if rem is not None:
                            grace = min(grace, max(rem, 0.0))
                        deadline = max(deadline, now + grace)
                    next_release = now + keep.RELEASE_RETRY_SECONDS
                left = deadline - time.monotonic()
                if left <= 0:
                    remedy = (
                        f"still busy after {wait:g}s"
                        if wait
                        else "retry in a few seconds"
                    )
                    raise busy_error(
                        f"session {name!r} is busy (another tg process is using "
                        f"it); {remedy}"
                    ) from exc
            if not announced and time.monotonic() >= quiet_until:
                note(f"session {name!r} is busy; waiting up to {wait:g}s")
                announced = True
            time.sleep(min(_BUSY_POLL_SECONDS, left))
        yield handle
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


_NO_RESEND = {"request_retries": 0, "flood_sleep_threshold": 0}


def client_identity() -> tuple[str, str, str]:
    """Stable Telegram Devices identity for every tgcli connection."""
    return "tgcli", platform.system(), __version__


def build_client(path: Path, api_id: int, api_hash: str, **extra: Any) -> Any:
    """The one TelegramClient constructor: every client, login included.

    `raise_last_call_error=True`: see TRANSIENT_ERRORS.
    """
    device_model, system_version, app_version = client_identity()
    options: dict[str, Any] = {
        "flood_sleep_threshold": pace.FLOOD_SLEEP_THRESHOLD,
        "raise_last_call_error": True,
        "device_model": device_model,
        "system_version": system_version,
        "app_version": app_version,
        **extra,
    }
    return _client_factory()(str(path), api_id, api_hash, **options)


def _make_client(
    path: Path, account: Account, *, mutation_safe: bool = False, updates: bool = False
) -> TelegramClient:
    from tgcli import cooldown

    extra = {"receive_updates": updates, **(_NO_RESEND if mutation_safe else {})}
    tg = build_client(path, account.api_id, account.api_hash, **extra)
    tg._cooldown_path = cooldown.cooldown_path(path.stem)
    return tg


_held: dict[Path, TelegramClient] = {}
_held_locks: dict[Path, asyncio.Lock] = {}
_held_mutation_locks: dict[Path, asyncio.Lock] = {}


@asynccontextmanager
async def hold(account: Account, *, role: str | None = None, updates: bool = False):
    """Keep one session connected for the life of the block.

    Every `client()` for the same session file inside it gets this client
    instead of opening, locking and connecting the file again. The lock is held
    for the whole block, so other `tg` processes on that file wait or fail as
    they would against any long command. With ``updates`` the client takes
    the updates Telegram pushes, for a listener (ADR-0134).
    """
    path = session_path(account, role)
    if path in _held:
        raise ConfigError(f"session {session_label(account, role)!r} is already held")
    async with client(account, role=role, updates=updates) as tg:
        _held[path] = tg
        _held_locks[path] = asyncio.Lock()
        _held_mutation_locks[path] = asyncio.Lock()
        try:
            yield tg
        finally:
            _held.pop(path, None)
            _held_locks.pop(path, None)
            _held_mutation_locks.pop(path, None)


def lock_free(session_file: Path) -> bool:
    """True when a client here can open this session: no process holds its
    lock, or this one does through `hold` and `client()` reuses it."""
    return session_file in _held or lock_held(session_file) is False


def _mutation_lock_for(tg: Any) -> asyncio.Lock:
    for path, held_tg in _held.items():
        if held_tg is tg:
            lock = _held_mutation_locks.get(path)
            if lock is not None:
                return lock
    lock = vars(tg).get("_tgcli_mutation_lock")
    if lock is None:
        lock = asyncio.Lock()
        tg._tgcli_mutation_lock = lock
    return lock


@asynccontextmanager
async def mutation_safe_scope(tg: Any, *, lock: asyncio.Lock | None = None):
    """Serialize mutation-safe retry suppression on a shared client."""
    from tgcli import client as client_mod

    guard = lock if lock is not None else _mutation_lock_for(tg)
    async with guard:
        token = client_mod.set_mutation_safe(True)
        prev_retries = getattr(tg, "_request_retries", None)
        prev_flood = getattr(tg, "flood_sleep_threshold", None)
        prev_call = vars(tg).get("_call")
        if prev_retries is not None:
            tg._request_retries = _NO_RESEND["request_retries"]
        if prev_flood is not None:
            tg.flood_sleep_threshold = _NO_RESEND["flood_sleep_threshold"]
        try:
            yield tg
        finally:
            if prev_retries is not None:
                tg._request_retries = prev_retries
            if prev_flood is not None:
                tg.flood_sleep_threshold = prev_flood
            if vars(tg).get("_call") is not prev_call:
                if prev_call is None:
                    vars(tg).pop("_call", None)
                else:
                    tg._call = prev_call
            client_mod.reset_mutation_safe(token)


@asynccontextmanager
async def _reuse(
    tg: TelegramClient,
    label: str,
    *,
    mutation_safe: bool,
    connect_lock: asyncio.Lock | None = None,
    mutation_lock: asyncio.Lock | None = None,
):
    from telethon import errors as telethon_errors

    with trace.span("session_reuse"):
        if not tg.is_connected():
            if connect_lock is not None:
                async with connect_lock:
                    if not tg.is_connected():
                        await tg.connect()
            else:
                await tg.connect()
        vars(tg).pop("_cached_me", None)
    async with (
        mutation_safe_scope(tg, lock=mutation_lock) if mutation_safe else nullcontext()
    ):
        try:
            yield tg
        except telethon_errors.UnauthorizedError as exc:
            vars(tg).pop("_cached_me", None)
            raise ConfigError(
                f"session {label!r} needs reauthentication; authorize it again"
            ) from exc


@asynccontextmanager
async def client(
    account: Account,
    *,
    mutation_safe: bool = False,
    role: str | None = None,
    updates: bool = False,
):
    from telethon import errors as telethon_errors

    path = session_path(account, role)
    label = session_label(account, role)
    if path in _held:
        held_tg = _held[path]
        vars(held_tg)["_tgcli_session_name"] = account.session
        async with _reuse(
            held_tg,
            label,
            mutation_safe=mutation_safe,
            connect_lock=_held_locks.get(path),
            mutation_lock=_held_mutation_locks.get(path),
        ) as tg:
            yield tg
        return
    if role is not None and not path.is_file():
        raise ConfigError(
            f"session role {role!r} for account {account.alias!r} is not authorized; "
            f"run: tg accounts login {account.alias} --role {role} --phone PHONE"
        )
    with trace.span("session_lock"):
        ensure_state_dir("sessions")
        lock_ctx = session_file_lock(path, label=label, wait=BUSY_WAIT_SECONDS)
        lock_ctx.__enter__()
    try:
        with trace.span("mtproto_connect"):
            create_private(path)
            tg = (
                _make_client(path, account, mutation_safe=mutation_safe, updates=True)
                if updates
                else _make_client(path, account, mutation_safe=mutation_safe)
            )
            vars(tg)["_tgcli_session_name"] = account.session
            restrict_file(path)
            try:
                await tg.connect()
            except telethon_errors.UnauthorizedError as exc:
                if (done := tg.disconnect()) is not None:
                    await done
                raise ConfigError(
                    f"session {label!r} needs reauthentication; authorize it again"
                ) from exc
        try:
            with trace.span("auth_check"):
                authorized = await tg.is_user_authorized()
            if not authorized:
                if role is not None:
                    raise ConfigError(
                        f"session role {role!r} for account {account.alias!r} "
                        "is not authorized; "
                        f"run: tg accounts login {account.alias} --role {role} "
                        "--phone PHONE"
                    )
                raise ConfigError(
                    f"session {account.session!r} is not authorized; "
                    f"run: tg setup {account.alias} "
                    f"(or tg accounts login {account.alias} --phone PHONE)"
                )
            yield tg
        except telethon_errors.UnauthorizedError as exc:
            raise ConfigError(
                f"session {label!r} needs reauthentication; authorize it again"
            ) from exc
        finally:
            with trace.span("session_disconnect"):
                if (done := tg.disconnect()) is not None:
                    await done
    finally:
        lock_ctx.__exit__(None, None, None)
