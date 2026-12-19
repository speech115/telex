"""`tg-serve`: run `tg` commands one after another over one held session.

A parent process (an adapter such as an MCP server) starts it for one account
and session role and talks JSON lines over stdin/stdout:

    -> {"ready": true, "account": "main", "role": "mcp"}       once, after connecting
    <- {"argv": ["read", "--limit", "5", "--", "@chan"], "stdin": ""}
    -> {"exit_code": 0, "stdout": "...", "stderr": "..."}

Each request is a full `tg` invocation through `cli.main` (parsing, preflight,
readonly gates, preview -> commit, audit, the invocation journal), with
`--account`/`--session-role` fixed by the server and `--json` added. What
differs from a `tg` process: the session stays connected and locked between
requests, the coroutines run on one loop, and the parser is built once. The
server opens no socket and exits when stdin closes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import importlib
import io
import json
import math
import os
import select
import selectors
import signal
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, assert_never

from telethon import events, utils as telethon_utils
from telethon.tl import types

from telex import (
    atomic,
    cli,
    env as env_mod,
    invocations,
    keep as keep_mod,
    loop,
    output,
    pace,
    registry,
    remote,
    safety,
    session,
)
from telex.config import Account, Config, load_config, resolve_account
from telex.errors import CommandTimeoutError, ConfigError, TelexError
from telex.parser import build_parser, command_path
from telex.state_paths import connect_readonly_sqlite, ensure_state_dir

if TYPE_CHECKING:
    from telex import events as events_mod

_LAZY_MODULES = {
    "events_mod": "telex.events",
    "live_push": "telex.archive.live_push",
    "archive_commands": "telex.commands.archive",
}


def __getattr__(name: str) -> Any:
    target = _LAZY_MODULES.get(name)
    if target is not None:
        module = importlib.import_module(target)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


RESERVED_FLAGS = frozenset({"--account", "--session-role"})


def _prefix(alias: str, role: str | None) -> list[str]:
    return ["--account", alias, *(["--session-role", role] if role else [])]


def _quiet_parse(
    parser: argparse.ArgumentParser, argv: list[str]
) -> argparse.Namespace:
    with (
        output.redirect_stdout(io.StringIO()),
        output.redirect_stderr(io.StringIO()),
    ):
        return parser.parse_args(argv)


def request_argv(request: object) -> list[str]:
    """The request's command argv, or ConfigError when it is malformed."""
    if not isinstance(request, dict):
        raise ConfigError("a request is a JSON object with an argv list")
    argv = request.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) for a in argv)
    ):
        raise ConfigError("argv must be a non-empty list of strings")
    options = argv[: argv.index("--")] if "--" in argv else argv
    if any(a.split("=", 1)[0] in RESERVED_FLAGS for a in options):
        raise ConfigError("--account and --session-role are fixed by tg-serve")
    stdin = request.get("stdin", "")
    if not isinstance(stdin, str):
        raise ConfigError("stdin must be a string")
    return argv


def handle(
    line: str,
    prefix: list[str],
    parser: argparse.ArgumentParser,
    *,
    config: Config | None = None,
) -> dict:
    """Run one request line as a `tg` invocation and capture what it printed."""
    try:
        request = json.loads(line)
    except json.JSONDecodeError as exc:
        error = {"error": {"code": "USAGE", "message": f"bad request: {exc.msg}"}}
        return {
            "exit_code": 1,
            "stdout": json.dumps(error, separators=(",", ":")) + "\n",
            "stderr": "",
        }
    return _handle_request(request, prefix, parser, config=config)


_DEFAULT_HANDLE = handle


def _handle_request(
    request: object,
    prefix: list[str],
    parser: argparse.ArgumentParser,
    *,
    parsed_argv: argparse.Namespace | None = None,
    config: Config | None = None,
) -> dict:
    try:
        argv = request_argv(request)
    except TelexError as exc:
        error = {"error": {"code": "USAGE", "message": f"bad request: {exc}"}}
        return {
            "exit_code": 1,
            "stdout": json.dumps(error, separators=(",", ":")) + "\n",
            "stderr": "",
        }
    assert isinstance(request, dict)
    return invoke(
        [*prefix, "--json", *argv],
        parser,
        request.get("stdin", ""),
        parsed=parsed_argv,
        config=config,
        raw=bool(request.get("raw")),
    )


def _needs_cwd(val: object) -> bool:
    return (
        isinstance(val, str)
        and bool(val)
        and not val.startswith("~")
        and not os.path.isabs(val)
    )


def _resolve_request_cwd(args: argparse.Namespace, cwd: object) -> bool:
    """Resolve relative file path flags against the caller's cwd without chdir.

    Returns False if a relative path is present without an absolute caller cwd
    so the keeper declines instead of resolving against the keeper's own cwd.
    """
    has_abs_cwd = isinstance(cwd, str) and bool(cwd) and os.path.isabs(cwd)
    for attr in ("file", "photo", "output"):
        val = getattr(args, attr, None)
        if _needs_cwd(val):
            if not has_abs_cwd:
                return False
            assert isinstance(cwd, str) and isinstance(val, str)
            setattr(args, attr, os.path.join(cwd, val))
        elif isinstance(val, list):
            if any(_needs_cwd(item) for item in val):
                if not has_abs_cwd:
                    return False
                assert isinstance(cwd, str)
                resolved = [
                    os.path.join(cwd, item) if _needs_cwd(item) else item
                    for item in val
                ]
                setattr(args, attr, resolved)
    return True


def _fast_invoke_kept_json(
    argv: list[str],
    parser: argparse.ArgumentParser,
    *,
    parsed: argparse.Namespace | None = None,
    config: Config | None = None,
    raw: bool = False,
) -> dict | None:
    """Direct execution path for `--json` commands inside `tg-serve`."""
    if cli.HELP_TOKENS.intersection(argv):
        return None
    if parsed is None:
        try:
            parsed = _quiet_parse(parser, argv)
        except SystemExit:
            return None
    if not getattr(parsed, "json", False) or getattr(parsed, "verbose", False):
        return None
    spec = registry.lookup(parsed)
    if spec.emit == "none":
        return None
    with output.redirect_stdin(io.StringIO("")):
        return cli.run_parsed_json(
            parsed, spec, parser, argv=argv, config=config, raw=raw
        )


def invoke(
    argv: list[str],
    parser: argparse.ArgumentParser,
    stdin: str = "",
    *,
    parsed: argparse.Namespace | None = None,
    config: Config | None = None,
    raw: bool = False,
) -> dict:
    """Run one `tg` invocation in this process and capture what it printed."""
    if not stdin:
        fast = _fast_invoke_kept_json(
            argv, parser, parsed=parsed, config=config, raw=raw
        )
        if fast is not None:
            return fast
    out, err = io.StringIO(), io.StringIO()
    with (
        output.redirect_stdout(out),
        output.redirect_stderr(err),
        output.redirect_stdin(io.StringIO(stdin)),
    ):
        if parsed is not None and not stdin:
            spec = registry.lookup(parsed)
            code, _, _, _ = cli._run_command(
                parsed, spec, parser, argv=argv, config=config, direct_json=False
            )
        else:
            code = cli.main(argv, parser=parser)
    return {"exit_code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}


def _new_event_loop() -> asyncio.AbstractEventLoop:
    try:
        uvloop = importlib.import_module("uvloop")
    except ImportError:
        return asyncio.new_event_loop()
    return uvloop.new_event_loop()


@contextlib.contextmanager
def _own_loop(name: str) -> Generator[None]:
    """Run an event loop on its own thread as the shared loop, then close it."""
    event_loop = _new_event_loop()
    thread = threading.Thread(target=event_loop.run_forever, name=name, daemon=True)
    thread.start()
    try:
        with loop.running_on(event_loop):
            yield
    finally:
        event_loop.call_soon_threadsafe(event_loop.stop)
        thread.join(timeout=5)
        if not event_loop.is_running():
            event_loop.close()


HOLD_CONNECT_TIMEOUT_SECONDS = 30.0
HOLD_DISCONNECT_TIMEOUT_SECONDS = 10.0


@contextlib.contextmanager
def _holding(
    account: Account, role: str | None, *, updates: bool = False
) -> Generator[Any]:
    """Keep the session connected on the shared loop (or a dedicated one)."""
    held = session.hold(account, role=role, updates=updates)
    with _own_loop("tg-serve") if loop._loop is None else contextlib.nullcontext():
        try:
            tg = loop.run(held.__aenter__(), timeout=HOLD_CONNECT_TIMEOUT_SECONDS)
        except TimeoutError:
            raise CommandTimeoutError(
                f"timed out connecting session {account.alias!r} "
                f"after {HOLD_CONNECT_TIMEOUT_SECONDS:g}s"
            ) from None
        try:
            yield tg
        finally:
            try:
                loop.run(
                    held.__aexit__(None, None, None),
                    timeout=HOLD_DISCONNECT_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                output.note(
                    f"serve: timed out disconnecting session {account.alias!r} "
                    f"after {HOLD_DISCONNECT_TIMEOUT_SECONDS:g}s"
                )


class _RWGate:
    """Allow concurrent read-only invocations while serializing mutations."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextlib.contextmanager
    def read(self) -> Generator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextlib.contextmanager
    def write(self) -> Generator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


def _parse_for_serve(
    parser: argparse.ArgumentParser, argv: list[str]
) -> tuple[argparse.Namespace | None, bool]:
    try:
        parsed = _quiet_parse(parser, argv)
    except (SystemExit, TelexError):
        return None, False
    cmd = command_path(parser, parsed)
    spec = registry.COMMANDS.get(cmd)
    is_read = cmd in keep_mod.SERVED_READS or (
        spec is not None and spec.kind in ("read", "local-read")
    )
    return parsed, is_read


def serve(
    alias: str | None, role: str | None, requests: IO[str], replies: IO[str]
) -> int:
    config = load_config()
    account = resolve_account(config, alias)
    prefix = _prefix(account.alias, role)
    parser = build_parser()
    reply_lock = threading.Lock()
    rw = _RWGate()
    pending: set[Any] = set()
    pending_lock = threading.Lock()

    def send(payload: dict) -> None:
        with reply_lock:
            _reply(replies, payload)

    def run_mux(
        line: str,
        request_obj: dict,
        parsed_argv: argparse.Namespace | None,
        req_id: Any,
        is_read: bool,
    ) -> None:
        scope = rw.read() if is_read else rw.write()
        with scope:
            if handle is _DEFAULT_HANDLE:
                reply = _handle_request(
                    request_obj,
                    prefix,
                    parser,
                    parsed_argv=parsed_argv,
                )
            else:
                reply = handle(line, prefix, parser)
        send({"id": req_id, **reply})

    with (
        _holding(account, role),
        output.thread_local_streams(),
        ThreadPoolExecutor(
            max_workers=KEEP_MAX_WORKERS, thread_name_prefix="tg-serve-req"
        ) as executor,
    ):
        send({"ready": True, "account": account.alias, "role": role})
        for line in requests:
            if not line.strip():
                continue
            parsed: object = None
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(line)
            if isinstance(parsed, dict) and "id" in parsed:
                req_id = parsed["id"]
                parsed_argv: argparse.Namespace | None = None
                is_read = False
                with contextlib.suppress(TelexError):
                    argv = request_argv(parsed)
                    parsed_argv, is_read = _parse_for_serve(
                        parser, [*prefix, "--json", *argv]
                    )
                fut = executor.submit(
                    run_mux, line, parsed, parsed_argv, req_id, is_read
                )
                with pending_lock:
                    pending.add(fut)
                fut.add_done_callback(
                    lambda done: _discard_pending(pending, pending_lock, done)
                )
            else:
                _wait_pending(pending, pending_lock)
                with rw.write():
                    if handle is _DEFAULT_HANDLE and parsed is not None:
                        reply = _handle_request(parsed, prefix, parser)
                    else:
                        reply = handle(line, prefix, parser)
                send(reply)
        _wait_pending(pending, pending_lock)
    return 0


def _discard_pending(pending: set[Any], lock: threading.Lock, fut: Any) -> None:
    with lock:
        pending.discard(fut)


def _wait_pending(pending: set[Any], lock: threading.Lock) -> None:
    with lock:
        snapshot = list(pending)
    for fut in snapshot:
        fut.result()


KEEP_BUSY = 75
KEEP_MAX_WORKERS = 4
WARM_OFFLINE_MAX_WORKERS = 2
SLEEP_SKEW_SECONDS = 5.0
REQUEST_WAIT_SECONDS = 5.0
RELEASE_POLL_SECONDS = 1.0
_DECLINED = {"declined": True}
_KEEPER_LIMITS: threading.local = threading.local()


@contextlib.contextmanager
def _keeper_limits(
    offline_slots: threading.Semaphore | None,
    on_kept: Callable[[], None] | None,
    rw: _RWGate | None = None,
) -> Generator[None]:
    prev = getattr(_KEEPER_LIMITS, "current", None)
    _KEEPER_LIMITS.current = (offline_slots, on_kept, rw)
    try:
        yield
    finally:
        _KEEPER_LIMITS.current = prev


def _shim_meta_text(config: Config) -> str:
    lines = [
        f"fingerprint={keep_mod.fingerprint()}",
        f"py_root={Path(keep_mod.__file__).parent}",
        f"python={sys.executable}",
    ]
    with contextlib.suppress(TelexError):
        default = resolve_account(config, None)
        lines.append(f"default={keep_mod.key(default.session, None)}")
    for alias, account in sorted(config.accounts.items()):
        lines.append(f"alias:{alias.casefold()}={keep_mod.key(account.session, None)}")
    return "\n".join(lines) + "\n"


def _write_shim_meta(config: Config, last_text: str | None = None) -> str:
    """Publish socket-routing metadata atomically for the native C shim."""
    text = _shim_meta_text(config)
    if text == last_text:
        return text
    ensure_state_dir("keep")
    with contextlib.suppress(OSError):
        atomic.replace_text(keep_mod.shim_meta_path(), text, mode=0o600)
    return text


@contextlib.contextmanager
def _listen_marker(name: str, active: bool) -> Generator[None]:
    """Hold an exclusive flock on `<name>.listen` while a push listener is live."""
    if not active:
        yield
        return
    marker_path = keep_mod.listen_lock_path(name)
    handle = marker_path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
        marker_path.unlink(missing_ok=True)


@contextlib.contextmanager
def _stop_event(
    shutdown_event: threading.Event | None, *signals: int
) -> Generator[threading.Event, None, None]:
    """Yield the stop event and restore any process signal handlers on exit."""
    if shutdown_event is not None:
        yield shutdown_event
        return
    stop = threading.Event()
    previous: list[tuple[int, Any]] = []
    if threading.current_thread() is threading.main_thread():
        for signum in signals:
            previous.append((signum, signal.signal(signum, lambda _s, _f: stop.set())))
    try:
        yield stop
    finally:
        for signum, handler in previous:
            signal.signal(signum, handler)


def keep(
    alias: str | None,
    role: str | None,
    idle: float,
    listener: Listener | None = None,
    *,
    shared_parser: argparse.ArgumentParser | None = None,
    shutdown_event: threading.Event | None = None,
) -> int:
    """Hold one session and answer kept commands until idle or asked to go.

    With a ``listener`` the client also takes Telegram's pushed updates, and
    the loop runs `archive sync` when they carry messages (ADR-0134).
    """
    config = load_config()
    account = resolve_account(config, alias)
    name = keep_mod.key(account.session, role)
    ensure_state_dir("keep")
    with keep_mod.lock_path(name).open("w") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return KEEP_BUSY
        lock = session.session_path(account, role).with_suffix(".lock")
        if session.lock_file_held(lock) is True:
            return KEEP_BUSY
        parser = shared_parser if shared_parser is not None else build_parser()
        path = keep_mod.socket_path(name)
        keep_mod.release_path(name).unlink(missing_ok=True)
        with (
            _stop_event(shutdown_event, signal.SIGTERM) as stop,
            _holding(account, role, updates=listener is not None) as tg,
            _listen_marker(name, listener is not None),
        ):
            path.unlink(missing_ok=True)
            staging = path.with_suffix(".bind")
            staging.unlink(missing_ok=True)
            if listener is not None:
                listener.attach(tg, parser)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                _write_shim_meta(config)
                started = (time.time(), time.monotonic())
                server.bind(str(staging))
                os.chmod(staging, 0o600)
                server.listen(16)
                os.replace(staging, path)
                _keep_loop(
                    server,
                    parser,
                    name,
                    idle,
                    listener,
                    shutdown_event=stop,
                    started=started,
                )
            finally:
                server.close()
                staging.unlink(missing_ok=True)
                path.unlink(missing_ok=True)
                keep_mod.release_path(name).unlink(missing_ok=True)
    return 0


def _keep_loop(
    server: socket.socket,
    parser: argparse.ArgumentParser,
    name: str,
    idle: float,
    listener: Listener | None = None,
    *,
    shutdown_event: threading.Event | None = None,
    started: tuple[float, float] | None = None,
) -> None:
    stop = shutdown_event or threading.Event()
    _Keeper(parser, name, listener, stop, started).run(server, idle)


def _send(conn: socket.socket, payload: dict) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(
            json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"), default=str
            ).encode()
            + b"\n"
        )


class _Keeper:
    """One keeper's accept loop and the clock its request threads share.

    `wall`/`mono` stamp the last activity: idle time counts from it, and a
    wall clock that ran ahead of the monotonic one means the machine slept.
    """

    def __init__(
        self,
        parser: argparse.ArgumentParser,
        name: str,
        listener: Listener | None,
        shutdown: threading.Event,
        started: tuple[float, float] | None,
    ) -> None:
        self.parser, self.name, self.listener = parser, name, listener
        self.shutdown = shutdown
        self.mark = keep_mod.fingerprint()
        self.lock = threading.Lock()
        self.wall, self.mono = started or (time.time(), time.monotonic())
        self.idle_mono = self.mono
        self.in_flight = 0
        self.offline_slots = threading.BoundedSemaphore(WARM_OFFLINE_MAX_WORKERS)
        self.rw = _RWGate()
        self.stopping = threading.Event()
        self.wake_r, self.wake_w = os.pipe()
        self.tick_thread: threading.Thread | None = None

    def run(self, server: socket.socket, idle: float) -> None:
        executor = ThreadPoolExecutor(
            max_workers=KEEP_MAX_WORKERS, thread_name_prefix="tg-keep-req"
        )
        try:
            with output.thread_local_streams():
                while not self._stopped():
                    timeout = self._poll_timeout(idle)
                    if timeout is None:
                        break
                    ready, _, _ = select.select([server, self.wake_r], [], [], timeout)
                    if self._stopped():
                        break
                    if server in ready and not self._admit(server, executor):
                        break
        finally:
            executor.shutdown(wait=True)
            if self.tick_thread is not None and self.tick_thread.is_alive():
                self.tick_thread.join(timeout=5.0)
            for fd in (self.wake_r, self.wake_w):
                with contextlib.suppress(OSError):
                    os.close(fd)

    def _stopped(self) -> bool:
        return self.stopping.is_set() or self.shutdown.is_set()

    def _touch(self) -> None:
        with self.lock:
            self.wall, self.mono = time.time(), time.monotonic()

    def _touch_kept(self) -> None:
        now_wall, now_mono = time.time(), time.monotonic()
        with self.lock:
            self.wall, self.mono, self.idle_mono = now_wall, now_mono, now_mono

    def _poll_timeout(self, idle: float) -> float | None:
        """How long to wait for a caller, or None when the keeper must go."""
        with self.lock:
            busy = self.in_flight > 0
            wall, mono, idle_mono = self.wall, self.mono, self.idle_mono
        left = idle - (time.monotonic() - idle_mono)
        if (not busy and left <= 0) or keep_mod.release_path(self.name).exists():
            return None
        if self.listener is not None and not self._listen_step(
            self.listener, wall, mono
        ):
            return None
        return (
            RELEASE_POLL_SECONDS if busy else min(max(left, 0.05), RELEASE_POLL_SECONDS)
        )

    def _listen_step(self, listener: Listener, wall: float, mono: float) -> bool:
        """Start a due listener tick; False after a sleep or a code change."""
        slept = (time.time() - wall) - (time.monotonic() - mono)
        if slept > SLEEP_SKEW_SECONDS or keep_mod.fingerprint() != self.mark:
            return False
        self._touch()
        idle_tick = self.tick_thread is None or not self.tick_thread.is_alive()
        if idle_tick and (
            listener.due(time.monotonic()) or listener.clone_due(time.monotonic())
        ):
            self.tick_thread = threading.Thread(
                target=self._tick,
                args=(listener,),
                name=f"tg-tick-{self.name}",
                daemon=True,
            )
            self.tick_thread.start()
        return True

    def _tick(self, listener: Listener) -> None:
        try:
            listener.tick()
        finally:
            self._touch()

    def _admit(self, server: socket.socket, executor: ThreadPoolExecutor) -> bool:
        """Hand one caller to a worker; False when the machine slept since."""
        try:
            conn, _ = server.accept()
        except OSError:
            return True
        with self.lock:
            slept = (time.time() - self.wall) - (time.monotonic() - self.mono)
        if slept > SLEEP_SKEW_SECONDS:
            with conn:
                _read_request(conn)
                if not _hung_up(conn):
                    _send(conn, _DECLINED)
            return False
        with self.lock:
            self.in_flight += 1
            self.wall, self.mono = time.time(), time.monotonic()
        executor.submit(self._serve_conn, conn)
        return True

    def _serve_conn(self, conn: socket.socket) -> None:
        stop = False
        try:
            with conn:
                request = _read_request(conn)
                if not _hung_up(conn):
                    reply, stop = self._answer(conn, request)
                    if reply is not None:
                        _send(conn, reply)
        finally:
            with self.lock:
                self.in_flight -= 1
                self.wall, self.mono = time.time(), time.monotonic()
            if stop:
                self.stopping.set()
                with contextlib.suppress(OSError):
                    os.write(self.wake_w, b"x")

    def _answer(self, conn: socket.socket, request: object) -> tuple[dict | None, bool]:
        try:
            with (
                loop.cancellable() as token,
                _cancel_on_hangup(conn, token),
                _keeper_limits(self.offline_slots, self._touch_kept, self.rw),
            ):
                return answer(request, self.parser, self.name, self.mark)
        except KeyboardInterrupt:
            return None, False


LISTEN_QUIET_SECONDS = 2.0
LISTEN_BURST_SECONDS = 10.0
LISTEN_GAP_SECONDS = 30.0
LISTEN_PERIOD_SECONDS = 900.0
LISTEN_RETRY_SECONDS = 5.0
LISTEN_LEND_SECONDS = keep_mod.RELEASE_GRACE_SECONDS
LISTEN_POLL_SECONDS = 0.1
LISTEN_SYNC_RUNTIME = "20"
CLONE_QUIET_SECONDS = 0.5
CLONE_PERIOD_SECONDS = 300.0
CLONE_SYNC_RUNTIME = "120"
DAEMON_SCAN_SECONDS = 30.0

_PRIVATE_UPDATES = (
    types.UpdateNewMessage,
    types.UpdateEditMessage,
    types.UpdateDeleteMessages,
    types.UpdateShortMessage,
    types.UpdateShortChatMessage,
)
_CHANNEL_UPDATES = (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)


def _archived_channels(alias: str) -> frozenset[int]:
    """Peer ids of the groups and channels opted into this account's archive."""
    from telex.commands import archive as archive_commands

    path = archive_commands.db_path(alias)
    if not path.is_file():
        return frozenset()
    try:
        with contextlib.closing(connect_readonly_sqlite(path, timeout=5.0)) as conn:
            denied = safety.denied_peers()
            return frozenset(
                int(r[0])
                for r in conn.execute("SELECT peer_id FROM scope")
                if int(r[0]) not in denied
            )
    except (sqlite3.Error, OSError):
        return frozenset()


def _account_user_id_from_archive(alias: str) -> int | None:
    from telex.commands import archive as archive_commands

    path = archive_commands.db_path(alias)
    if not path.is_file():
        return None
    try:
        with contextlib.closing(connect_readonly_sqlite(path, timeout=2.0)) as conn:
            row = conn.execute(
                "SELECT account_user_id FROM meta WHERE id = 1"
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else None
    except (sqlite3.Error, ValueError):
        return None


def _cloned_peers_for(user_id: int | None) -> dict[int, str]:
    """Map watched source and discussion peers to their clone source ref."""
    if user_id is None:
        return {}
    from telex.clone import lookup as clone_lookup

    peers: dict[int, str] = {}
    for meta in clone_lookup.loaded_meta():
        if meta.account_user_id != user_id:
            continue
        marked = clone_lookup._marked_peer_id(meta.source_kind, meta.source_peer_id)
        source_ref = str(marked)
        peers[marked] = source_ref
        if meta.comments == "enabled" and meta.discussion_source_peer_id is not None:
            disc_marked = telethon_utils.get_peer_id(
                types.PeerChannel(meta.discussion_source_peer_id)
            )
            peers[int(disc_marked)] = source_ref
    return peers


def _update_peer_id(update: object) -> int | None:
    match update:
        case (
            types.UpdateNewChannelMessage()
            | types.UpdateEditChannelMessage()
            | types.UpdateNewMessage()
            | types.UpdateEditMessage()
        ):
            peer = getattr(update.message, "peer_id", None)
            return telethon_utils.get_peer_id(peer) if peer is not None else None
        case types.UpdateDeleteChannelMessages(channel_id=channel_id):
            return telethon_utils.get_peer_id(types.PeerChannel(channel_id))
        case types.UpdateShortMessage(user_id=user_id):
            return telethon_utils.get_peer_id(types.PeerUser(user_id))
        case types.UpdateShortChatMessage(chat_id=chat_id):
            return telethon_utils.get_peer_id(types.PeerChat(chat_id))
    return None


_READ_UPDATES = (
    types.UpdateReadHistoryInbox,
    types.UpdateReadHistoryOutbox,
    types.UpdateReadChannelInbox,
    types.UpdateReadChannelOutbox,
)
_SCOPED_UPDATES = (*_CHANNEL_UPDATES, types.UpdateDeleteChannelMessages)


def archivable(update: object, channels: frozenset[int]) -> bool:
    """True when a pushed update may change what the archive holds."""
    if isinstance(update, _PRIVATE_UPDATES):
        return True
    return isinstance(update, _SCOPED_UPDATES) and _update_peer_id(update) in channels


def _elapsed(mono: float | None, wall: float, period: float, now: float) -> bool:
    """True when `period` passed on the monotonic or the wall clock."""
    return mono is None or now - mono >= period or time.time() - wall >= period


def _invoke_noted(label: str, argv: list[str], parser: argparse.ArgumentParser) -> dict:
    result = invoke(argv, parser)
    if result["exit_code"] != 0:
        output.note(
            f"listen: {label} exit {result['exit_code']}: "
            f"{result['stdout'].strip()[-300:]}"
        )
    return result


@dataclass(frozen=True)
class _SyncAll:
    """Sync every clone: the period elapsed or no source was marked."""


@dataclass(frozen=True)
class _SyncSources:
    """Sync only the marked sources, replaying queued edits where allowed."""

    sources: tuple[str, ...]
    edits: dict[str, list[Any]]


type _ClonePlan = _SyncAll | _SyncSources


class Listener:
    """Turns Telegram's pushes into `archive sync` (and optional `clone sync`) runs.

    A push is only a hint: the sync itself reads the archive's own changes
    cursor, so a push that never came, or a stretch while the session was
    lent out, is caught up by the next sync. One runs when the listener
    first takes the session, after pushes go quiet, and every
    LISTEN_PERIOD_SECONDS; taking the session back from a borrower is not a
    reason on its own. The period counts wall-clock time as well, because
    the monotonic clock stops while a Mac sleeps: a listener that wakes after
    a long sleep syncs at once instead of a period of waking time later. Each
    sync stops after LISTEN_SYNC_RUNTIME seconds,
    well inside a kept read's default timeout, so kept reads are not left
    waiting; one that stopped with work left runs again after the gap.
    """

    def __init__(
        self,
        alias: str,
        prefix: list[str],
        *,
        clone_sync: bool = False,
        auto_transcribe: bool = True,
        event_bus: events_mod.EventBus | None = None,
    ):
        self.alias, self.prefix = alias, prefix
        self.clone_sync = clone_sync
        self.auto_transcribe = auto_transcribe
        self.event_bus = event_bus
        self.channels: frozenset[int] = frozenset()
        self.cloned_peers: dict[int, str] = {}
        self.user_id: int | None = None
        self.parser: argparse.ArgumentParser | None = None
        self.first: float | None = None
        self.last: float | None = None
        self.synced: float | None = None
        self.synced_wall = 0.0
        self.clone_dirty = False
        self.clone_dirty_sources: set[str] = set()
        self.clone_pending_edits: dict[str, list[Any]] = {}
        self.clone_last: float | None = None
        self.clone_synced: float | None = None
        self.clone_synced_wall = 0.0
        self._tg: Any = None
        self._transcribe_thread: threading.Thread | None = None
        self._syncing = False
        self.guard = threading.Lock()
        self._push_lock: asyncio.Lock | None = None
        self._push_lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_push_lock(self) -> asyncio.Lock:
        running = asyncio.get_running_loop()
        if self._push_lock is None or self._push_lock_loop is not running:
            self._push_lock = asyncio.Lock()
            self._push_lock_loop = running
        return self._push_lock

    def attach(self, tg: Any, parser: argparse.ArgumentParser) -> None:
        self._tg = tg
        self.parser = parser
        self.channels = _archived_channels(self.alias)
        if self.clone_sync:
            self.user_id = _account_user_id_from_archive(self.alias)
            if self.user_id is None:
                try:
                    me = loop.run(tg.get_me())
                    if me is not None and getattr(me, "id", None) is not None:
                        self.user_id = int(me.id)
                except Exception as exc:
                    import logging

                    logging.getLogger(__name__).debug(
                        "listener attach self id error: %s", exc
                    )
            self.cloned_peers = _cloned_peers_for(self.user_id)
        tg.add_event_handler(self.on_update, events.Raw)

    async def on_update(self, update: object) -> None:
        now = time.monotonic()
        await self._push_archive(update, now)
        self._mark_clone(update, now)
        await self._publish(update)

    async def _push_archive(self, update: object, now: float) -> None:
        is_read_update = isinstance(update, _READ_UPDATES)
        if not is_read_update and not archivable(update, self.channels):
            return
        with self.guard:
            syncing = self._syncing
        outcome = "fallback"
        if not syncing:
            from telex.archive import live_push

            async with self._get_push_lock():
                outcome = await asyncio.to_thread(
                    live_push.apply_push, self.alias, update, self.channels
                )
        if not is_read_update and outcome not in ("applied", "duplicate", "ignore"):
            with self.guard:
                self.first = self.first if self.first is not None else now
                self.last = now

    def _mark_clone(self, update: object, now: float) -> None:
        peer_id = _update_peer_id(update) if self.clone_sync else None
        source_ref = self.cloned_peers.get(peer_id) if peer_id is not None else None
        if source_ref is None:
            return
        with self.guard:
            self.clone_dirty = True
            self.clone_dirty_sources.add(source_ref)
            self.clone_last = now
            if isinstance(update, types.UpdateEditChannelMessage):
                self.clone_pending_edits.setdefault(source_ref, []).append(
                    update.message
                )

    async def _publish(self, update: object) -> None:
        bus = self.event_bus
        if bus is None or safety.readonly_env():
            return
        from telex import events as events_mod

        normalized = events_mod.normalize_update(
            self.alias, update, deny_chats=safety.denied_peers()
        )
        if normalized is not None:
            stored = await asyncio.to_thread(bus.store.append, normalized)
            bus.publish(stored)

    def due(self, now: float) -> bool:
        if _elapsed(self.synced, self.synced_wall, LISTEN_PERIOD_SECONDS, now):
            return True
        with self.guard:
            if self.first is None or self.last is None:
                return False
            settled = (
                now - self.last >= LISTEN_QUIET_SECONDS
                or now - self.first >= LISTEN_BURST_SECONDS
            )
        assert self.synced is not None
        return settled and now - self.synced >= LISTEN_GAP_SECONDS

    def clone_due(self, now: float) -> bool:
        if not self.clone_sync or not self.cloned_peers:
            return False
        if _elapsed(
            self.clone_synced, self.clone_synced_wall, CLONE_PERIOD_SECONDS, now
        ):
            return True
        with self.guard:
            if not self.clone_dirty or self.clone_last is None:
                return False
            return now - self.clone_last >= CLONE_QUIET_SECONDS

    def _maybe_transcribe(self, stdout: str) -> None:
        if not self.auto_transcribe or self.parser is None:
            return
        if not _downloaded_media(stdout):
            return
        if self._transcribe_thread is not None and self._transcribe_thread.is_alive():
            return
        parser = self.parser

        def run_transcribe() -> None:
            argv = [*self.prefix, "--json", "--max-runtime", "300"]
            invoke([*argv, "archive", "transcribe", "--limit", "20"], parser)

        self._transcribe_thread = threading.Thread(
            target=run_transcribe,
            name=f"tg-transcribe-{self.alias}",
            daemon=True,
        )
        self._transcribe_thread.start()

    def tick(self) -> None:
        parser = self.parser
        if parser is None:
            return
        now = time.monotonic()
        if self.due(now):
            self._sync_archive(parser, now)
        now = time.monotonic()
        if self.clone_due(now):
            self._sync_clones(parser, self._take_clone_plan(now))
            self.cloned_peers = _cloned_peers_for(self.user_id)

    def _sync_archive(self, parser: argparse.ArgumentParser, now: float) -> None:
        with self.guard:
            self.first = self.last = None
            self._syncing = True
        self.synced, self.synced_wall = now, time.time()
        argv = [*self.prefix, "--json", "--max-runtime", LISTEN_SYNC_RUNTIME]
        try:
            result = _invoke_noted("archive sync", [*argv, "archive", "sync"], parser)
        finally:
            with self.guard:
                self._syncing = False
        if result["exit_code"] == 0:
            if _left_work(result["stdout"]):
                with self.guard:
                    self.first = self.last = time.monotonic()
            self._maybe_transcribe(result["stdout"])
        self.channels = _archived_channels(self.alias)

    def _take_clone_plan(self, now: float) -> _ClonePlan:
        periodic = _elapsed(
            self.clone_synced, self.clone_synced_wall, CLONE_PERIOD_SECONDS, now
        )
        with self.guard:
            sources = tuple(sorted(self.clone_dirty_sources))
            edits = dict(self.clone_pending_edits)
            self.clone_dirty = False
            self.clone_dirty_sources.clear()
            self.clone_pending_edits.clear()
            self.clone_last = None
        if periodic or not sources:
            return _SyncAll()
        return _SyncSources(sources, edits)

    def _sync_clones(self, parser: argparse.ArgumentParser, plan: _ClonePlan) -> None:
        argv = [*self.prefix, "--json", "--max-runtime", CLONE_SYNC_RUNTIME]
        match plan:
            case _SyncAll():
                self.clone_synced, self.clone_synced_wall = (
                    time.monotonic(),
                    time.time(),
                )
                _invoke_noted("clone sync", [*argv, "clone", "sync", "--all"], parser)
            case _SyncSources(sources=sources, edits=edits):
                for ref in sources:
                    if not self._apply_edits(ref, edits.get(ref)):
                        _invoke_noted(
                            f"clone sync {ref}", [*argv, "clone", "sync", ref], parser
                        )
            case _:
                assert_never(plan)

    def _apply_edits(self, ref: str, edits: list[Any] | None) -> bool:
        """Replay queued edits on the held client; False leaves `clone sync` to it."""
        tg = self._tg
        if not edits or tg is None:
            return False
        if safety.readonly_env() or safety.no_send_env():
            output.note(
                f"listen: clone live edit sync {ref} blocked by readonly/no-send"
            )
            return True
        from telex.clone import sync as clone_sync_mod

        pace.reset(float(CLONE_SYNC_RUNTIME))

        async def sync_edits() -> None:
            async with session.mutation_safe_scope(tg):
                await clone_sync_mod.sync_text(tg, ref, self.alias, pending_edits=edits)

        try:
            loop.run(sync_edits())
            return True
        except Exception as exc:
            output.note(f"listen: clone live edit sync {ref}: {exc}")
            return False


def _left_work(stdout: str) -> bool:
    """True when a sync stopped at its runtime cap with work left over."""
    try:
        return bool(json.loads(stdout).get("remaining"))
    except (ValueError, AttributeError):
        return False


def _downloaded_media(stdout: str) -> int:
    try:
        media = json.loads(stdout).get("media")
        return int(media.get("downloaded", 0)) if isinstance(media, dict) else 0
    except (ValueError, AttributeError, TypeError):
        return 0


def listen(
    alias: str | None,
    role: str | None,
    *,
    clone_sync: bool = False,
    shared_parser: argparse.ArgumentParser | None = None,
    event_bus: events_mod.EventBus | None = None,
    shutdown_event: threading.Event | None = None,
) -> int:
    """Hold the session for good and keep its archive current (ADR-0134).

    The session is lent to any other `tg` that asks, as a keeper's is; the
    listener takes it back once it is free. It exits
    when the installed code changes, for its supervisor to start the new one.
    """
    account = resolve_account(load_config(), alias)
    name = keep_mod.key(account.session, role)
    listener = Listener(
        account.alias,
        _prefix(account.alias, role),
        clone_sync=clone_sync,
        event_bus=event_bus,
    )
    if safety.readonly_env():
        output.note(
            "listen: TELEX_READONLY blocks archive sync, a local write; "
            "use TELEX_NO_SEND=1 to keep Telegram writes off"
        )
    mark = keep_mod.fingerprint()
    lock = session.session_path(account, role).with_suffix(".lock")
    with _stop_event(shutdown_event, signal.SIGTERM) as stop:
        while keep_mod.fingerprint() == mark and not stop.is_set():
            code = keep(
                account.alias,
                role,
                math.inf,
                listener,
                shared_parser=shared_parser,
                shutdown_event=stop,
            )
            if code != KEEP_BUSY:
                if stop.is_set() or keep_mod.fingerprint() != mark:
                    break
                _let_borrower_in(lock)
            elif keep_mod.alive(name):
                keep_mod.release_path(name).touch()
            stop.wait(LISTEN_RETRY_SECONDS)
    return 0


_DAEMON_ERRORS_LOCK = threading.Lock()
_DAEMON_WORKER_ERRORS: dict[tuple[str | None, str], tuple[str, str]] = {}


def _write_daemon_health(
    role: str | None,
    workers: dict[str, threading.Thread],
    started_at: dict[str, str],
    restarts: dict[str, int],
) -> None:
    from datetime import UTC, datetime

    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    with _DAEMON_ERRORS_LOCK:
        errors = {
            alias: val
            for (err_role, alias), val in _DAEMON_WORKER_ERRORS.items()
            if err_role == role
        }
    worker_state: dict[str, dict[str, Any]] = {}
    for alias in sorted(set(workers) | set(errors)):
        thread = workers.get(alias)
        alive = thread is not None and thread.is_alive()
        err = errors.get(alias)
        worker_state[alias] = {
            "alive": alive,
            "started_at": started_at.get(alias),
            "restarts": restarts.get(alias, 0),
            "last_error": err[0] if err else None,
            "stopped_at": err[1] if err else None,
        }
    payload = {
        "pid": os.getpid(),
        "role": role,
        "updated_at": now_iso,
        "workers": worker_state,
    }
    ensure_state_dir("keep")
    with contextlib.suppress(OSError):
        atomic.replace_text(
            keep_mod.daemon_health_path(role),
            json.dumps(payload, separators=(",", ":")) + "\n",
            mode=0o600,
            durable=False,
        )


def daemon(
    role: str | None = None,
    *,
    clone_sync: bool = False,
    clone_sync_accounts: frozenset[str] = frozenset(),
    shutdown_event: threading.Event | None = None,
) -> int:
    """Hold every configured account in one process and one asyncio event loop."""
    from datetime import UTC, datetime

    ensure_state_dir("keep")
    lock_name = "daemon" if role is None else f"daemon@{role.casefold()}"
    with keep_mod.lock_path(lock_name).open("w") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return KEEP_BUSY
        with _stop_event(shutdown_event, signal.SIGTERM, signal.SIGINT) as stop:
            mark = keep_mod.fingerprint()
            parser = build_parser()
            workers: dict[str, threading.Thread] = {}
            worker_started: dict[str, str] = {}
            worker_restarts: dict[str, int] = {}
            from telex import events as events_mod

            bus = events_mod.EventBus()
            last_shim_meta: str | None = None
            with _DAEMON_ERRORS_LOCK:
                for key_entry in [k for k in _DAEMON_WORKER_ERRORS if k[0] == role]:
                    _DAEMON_WORKER_ERRORS.pop(key_entry, None)
            with _own_loop("tg-daemon-loop"), output.thread_local_streams():
                loop.run(bus.start_unix())
                try:
                    while not stop.is_set() and keep_mod.fingerprint() == mark:
                        try:
                            config = load_config()
                        except TelexError as exc:
                            output.note(f"daemon: config error: {exc}")
                        else:
                            last_shim_meta = _write_shim_meta(config, last_shim_meta)
                            for account in config.accounts.values():
                                if stop.is_set():
                                    break
                                existing = workers.get(account.alias)
                                if (
                                    existing is not None and existing.is_alive()
                                ) or not session.session_path(account, role).is_file():
                                    continue
                                if existing is not None:
                                    worker_restarts[account.alias] = (
                                        worker_restarts.get(account.alias, 0) + 1
                                    )
                                worker_started[account.alias] = datetime.now(
                                    UTC
                                ).isoformat(timespec="seconds")
                                workers[account.alias] = thread = threading.Thread(
                                    target=_run_daemon_account,
                                    args=(account.alias, role),
                                    kwargs={
                                        "clone_sync": clone_sync
                                        or account.alias in clone_sync_accounts,
                                        "shared_parser": parser,
                                        "event_bus": bus,
                                        "shutdown_event": stop,
                                    },
                                    name=f"tg-daemon-{account.alias}",
                                    daemon=True,
                                )
                                thread.start()
                        _write_daemon_health(
                            role, workers, worker_started, worker_restarts
                        )
                        stop.wait(DAEMON_SCAN_SECONDS)
                    stop.set()
                    for thread in workers.values():
                        thread.join(timeout=10)
                finally:
                    with contextlib.suppress(OSError):
                        keep_mod.daemon_health_path(role).unlink(missing_ok=True)
                    loop.run(bus.close())
    return 0


def _run_daemon_account(
    alias: str,
    role: str | None,
    *,
    clone_sync: bool,
    shared_parser: argparse.ArgumentParser,
    event_bus: events_mod.EventBus,
    shutdown_event: threading.Event,
) -> None:
    try:
        listen(
            alias,
            role,
            clone_sync=clone_sync,
            shared_parser=shared_parser,
            event_bus=event_bus,
            shutdown_event=shutdown_event,
        )
    except Exception as exc:
        from datetime import UTC, datetime

        with _DAEMON_ERRORS_LOCK:
            _DAEMON_WORKER_ERRORS[(role, alias)] = (
                type(exc).__name__,
                datetime.now(UTC).isoformat(timespec="seconds"),
            )
        output.note(f"daemon({alias}): stopped with error: {exc}")


def _let_borrower_in(lock: Path) -> None:
    """Give the process that asked for the session time to take it."""
    deadline = time.monotonic() + LISTEN_LEND_SECONDS
    while time.monotonic() < deadline and session.lock_file_held(lock) is not True:
        time.sleep(LISTEN_POLL_SECONDS)


def _hung_up(conn: socket.socket) -> bool:
    """True when the caller closed its end: it gave up on this request."""
    conn.setblocking(False)
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        conn.setblocking(True)


class _HangupMonitor:
    """Single shared selector thread watching in-flight client sockets for hangup."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._selector = selectors.DefaultSelector()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._selector.register(self._wake_r, selectors.EVENT_READ, data=None)
        self._entries: dict[int, tuple[socket.socket, loop.CancelToken]] = {}
        self._thread = threading.Thread(
            target=self._loop, name="tg-keep-hangup", daemon=True
        )
        self._thread.start()

    def _wake(self) -> None:
        with contextlib.suppress(OSError):
            os.write(self._wake_w, b"w")

    def register(self, conn: socket.socket, token: loop.CancelToken) -> int | None:
        try:
            fd = conn.fileno()
        except OSError:
            return None
        if fd < 0:
            return None
        with self._lock:
            self._entries[fd] = (conn, token)
            with contextlib.suppress(KeyError, ValueError, OSError):
                self._selector.unregister(fd)
            try:
                self._selector.register(fd, selectors.EVENT_READ, data=(fd, token))
            except (ValueError, OSError):
                self._entries.pop(fd, None)
                return None
        self._wake()
        return fd

    def unregister(self, fd: int | None) -> None:
        if fd is None:
            return
        with self._lock:
            self._entries.pop(fd, None)
            with contextlib.suppress(KeyError, ValueError, OSError):
                self._selector.unregister(fd)
        self._wake()

    def _loop(self) -> None:
        while True:
            try:
                events = self._selector.select(timeout=1.0)
            except (OSError, ValueError):
                continue
            for key, _ in events:
                if key.data is None:
                    with contextlib.suppress(OSError):
                        os.read(self._wake_r, 4096)
                    continue
                fd, expected_token = key.data
                entry = None
                with self._lock:
                    current = self._entries.get(fd)
                    if current is not None and current[1] is expected_token:
                        entry = self._entries.pop(fd, None)
                        with contextlib.suppress(KeyError, ValueError, OSError):
                            self._selector.unregister(fd)
                if entry is not None:
                    conn, token = entry
                    with contextlib.suppress(OSError):
                        conn.recv(1, socket.MSG_DONTWAIT)
                    token.cancel()


_HANGUP_MONITOR_LOCK = threading.Lock()
_HANGUP_MONITOR: _HangupMonitor | None = None


def _hangup_monitor() -> _HangupMonitor:
    global _HANGUP_MONITOR
    if _HANGUP_MONITOR is None:
        with _HANGUP_MONITOR_LOCK:
            if _HANGUP_MONITOR is None:
                _HANGUP_MONITOR = _HangupMonitor()
    return _HANGUP_MONITOR


@contextlib.contextmanager
def _cancel_on_hangup(conn: socket.socket, token: loop.CancelToken) -> Generator[None]:
    """Cancel this request's loop task when its caller closes the socket."""
    monitor = _hangup_monitor()
    fd = monitor.register(conn, token)
    try:
        yield
    finally:
        monitor.unregister(fd)


def _read_request(conn: socket.socket) -> object:
    conn.settimeout(REQUEST_WAIT_SECONDS)
    try:
        with conn.makefile("r", encoding="utf-8") as reader:
            line = reader.readline()
            if not line or not line.endswith("\n"):
                return None
            return json.loads(line)
    except (OSError, ValueError):
        return None


def answer(
    request: object,
    parser: argparse.ArgumentParser,
    name: str,
    mark: str,
) -> tuple[dict, bool]:
    """The reply to one keeper request, and whether the keeper must exit.

    A request is declined, for the caller to run itself, unless it is a
    `keep.SERVED_READS` command from the same installed code and the same
    config and state directory (`keep.KEPT` must also match the held session).
    A clone command bound for the `[clone] remote` host is declined too: the
    shim reruns it cold after a short wait, which would ssh to the host twice.
    """
    if not isinstance(request, dict):
        return _DECLINED, False
    if request.get("release") or request.get("fingerprint") != mark:
        return _DECLINED, True
    argv, env = request.get("argv"), request.get("env")
    if not (
        isinstance(argv, list)
        and all(isinstance(a, str) for a in argv)
        and isinstance(env, dict)
        and all(
            isinstance(k, str) and k.startswith(env_mod.PREFIXES) and isinstance(v, str)
            for k, v in env.items()
        )
    ):
        return _DECLINED, False
    if any(env.get(n) != os.environ.get(n) for n in keep_mod.SHARED_ENV):
        return _DECLINED, False
    limits = getattr(_KEEPER_LIMITS, "current", None)
    if limits is not None:
        offline_slots, on_kept, rw = limits
    else:
        offline_slots, on_kept, rw = None, None, None
    transport = "shim" if request.get("transport") == "shim" else "keeper"
    req_cwd = request.get("cwd")
    with env_mod.override(env), invocations.use_transport(transport):
        matched = _parse_kept(parser, argv, name)
        if matched is None:
            return _DECLINED, False
        parsed, config, cmd = matched
        if not _resolve_request_cwd(parsed, req_cwd):
            return _DECLINED, False
        if cmd in keep_mod.WARM_OFFLINE:
            if offline_slots is not None and not offline_slots.acquire(blocking=False):
                return _DECLINED, False
            try:
                fast = _fast_invoke_kept_json(
                    argv, parser, parsed=parsed, config=config
                )
                if fast is not None:
                    return fast, False
                return invoke(argv, parser, parsed=parsed, config=config), False
            finally:
                if offline_slots is not None:
                    offline_slots.release()
        is_write = cmd in keep_mod.WARM_WRITES
        gate = (
            (rw.write() if is_write else rw.read())
            if rw is not None
            else contextlib.nullcontext()
        )
        if on_kept is not None:
            on_kept()
        try:
            with gate:
                fast = _fast_invoke_kept_json(
                    argv, parser, parsed=parsed, config=config
                )
                if fast is not None:
                    return fast, False
                return invoke(argv, parser, parsed=parsed, config=config), False
        finally:
            if on_kept is not None:
                on_kept()


def _parse_kept(
    parser: argparse.ArgumentParser, argv: list[str], name: str
) -> tuple[argparse.Namespace, Config, str] | None:
    try:
        args = _quiet_parse(parser, argv)
        cmd = command_path(parser, args)
        if cmd not in keep_mod.SERVED_COMMANDS:
            return None
        config = load_config()
        if remote.clone_host(registry.lookup(args), config) is not None:
            return None
        if cmd in keep_mod.KEPT or cmd in keep_mod.WARM_WRITES:
            account = resolve_account(config, getattr(args, "account", None))
            if (
                keep_mod.key(account.session, getattr(args, "session_role", None))
                != name
            ):
                return None
    except (SystemExit, TelexError):
        return None
    return args, config, cmd


def _reply(replies: IO[str], payload: dict) -> None:
    replies.write(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        + "\n"
    )
    replies.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tg-serve", description="Run tg commands over one held session."
    )
    parser.add_argument("--account", help="account alias from config")
    parser.add_argument(
        "--session-role",
        dest="session_role",
        metavar="NAME",
        help="session role to hold",
    )
    parser.add_argument("--keep", type=float, metavar="SECONDS", help=argparse.SUPPRESS)
    parser.add_argument(
        "--listen",
        action="store_true",
        help="hold the session for good and keep its archive current",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="hold every configured account in one process and event loop",
    )
    parser.add_argument(
        "--clone-sync",
        action="store_true",
        help="run clone sync on the held session for accounts that own clones",
    )
    parser.add_argument(
        "--clone-sync-account",
        action="append",
        default=[],
        metavar="ALIAS",
        help="run clone sync inside --daemon for the named account alias",
    )
    args = parser.parse_args(argv)
    replies = sys.stdout
    sys.stdout = sys.stderr
    try:
        if args.daemon:
            return daemon(
                args.session_role,
                clone_sync=args.clone_sync,
                clone_sync_accounts=frozenset(args.clone_sync_account),
            )
        if args.listen:
            return listen(args.account, args.session_role, clone_sync=args.clone_sync)
        if args.keep is not None:
            return keep(args.account, args.session_role, args.keep)
        return serve(args.account, args.session_role, sys.stdin, replies)
    except TelexError as err:
        sys.stdout = replies
        output.emit_error(err, as_json=True)
        return err.exit_code
    finally:
        sys.stdout = replies


def entrypoint() -> None:
    sys.exit(main())


if __name__ == "__main__":
    entrypoint()
