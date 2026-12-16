"""`tg`'s entry point: ask a kept connection first, else run the command here.

Opening a session costs a process start, a TCP connect and three Telegram
round trips before the command's own request. A short read command therefore
goes to a keeper: a `tg-serve --keep` process this module starts on the first
call, which holds the account's session connected, answers over a private unix
socket and exits after `TGCLI_KEEP` idle seconds (default 300, `0` turns it
off). Everything else, and every case where no keeper answers, runs in this
process exactly as before.

This module imports only the standard library and tgcli's config, so the fast
path never pays for Telethon. `KEPT` lists the commands a keeper answers; they
only read, so a request whose answer was lost is simply run again here.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import TYPE_CHECKING

from tgcli import env

if TYPE_CHECKING:
    from pathlib import Path

    from tgcli.config import Account

KEPT = frozenset(
    {
        "contacts",
        "dialogs",
        "inbox",
        "read",
        "search",
        "message",
        "info",
        "resolve",
        "media manifest",
        "media download",
        "invite list",
        "members list",
        "members requests",
    }
)
WARM_OFFLINE = frozenset(
    {
        "status",
        "accounts list",
        "accounts show",
        "clone status",
        "archive status",
        "archive search",
        "archive read",
        "archive list",
    }
)
WARM_WRITES = frozenset(
    {
        "send",
        "edit",
        "delete",
        "forward",
        "react",
        "pin",
        "vote",
        "bot click",
        "profile set",
        "dialog mark-read",
        "dialog mark-unread",
        "dialog mute",
        "dialog pin",
        "dialog archive",
        "chat join",
        "chat leave",
        "chat create",
        "chat edit",
        "invite create",
        "invite revoke",
        "members add",
        "members ban",
        "members unban",
        "members admin-set",
        "members admin-revoke",
        "members approve",
        "members reject",
    }
)
SERVED_READS = KEPT | WARM_OFFLINE
SERVED_COMMANDS = SERVED_READS | WARM_WRITES
_KEPT_GROUPS = frozenset(cmd.split()[0] for cmd in SERVED_COMMANDS if " " in cmd)
_NO_DEFAULT_TIMEOUT = frozenset({"media manifest", "media download"})

DEFAULT_IDLE_SECONDS = 300
DEFAULT_TIMEOUT_SECONDS = 60.0
TIMEOUT_GRACE_SECONDS = 2.0
SPAWN_WAIT_SECONDS = 20.0
REPLY_WAIT_SECONDS = 200.0
RELEASE_GRACE_SECONDS = 15.0
RELEASE_ASK_SECONDS = 2.0
RELEASE_RETRY_SECONDS = 1.0
RELEASE_QUIET_SECONDS = 1.0

_VALUE_FLAGS = frozenset({"--account", "--session-role", "--timeout", "--max-runtime"})
_STOP_TOKENS = frozenset({"-h", "--help", "--version"})
SHARED_ENV = ("TGCLI_CONFIG", "TGCLI_STATE_DIR")
_LAST_FALLBACK_REASON: str | None = None


def consume_fallback_reason() -> str | None:
    """Return and clear the most recent keeper fallback reason in this process."""
    global _LAST_FALLBACK_REASON
    reason = _LAST_FALLBACK_REASON
    _LAST_FALLBACK_REASON = None
    return reason


def _record_fallback(reason: str) -> None:
    global _LAST_FALLBACK_REASON
    _LAST_FALLBACK_REASON = reason


def idle_seconds() -> int:
    """How long a keeper stays without requests; 0 means no keeper at all."""
    raw = (env.get("TGCLI_KEEP") or "").strip()
    if not raw:
        return DEFAULT_IDLE_SECONDS
    try:
        return max(int(raw), 0)
    except ValueError:
        return 0


def key(session: str, role: str | None) -> str:
    """The keeper's name for one session: its file stem, case-folded."""
    return (session if role is None else f"{session}@{role}").casefold()


def socket_path(name: str) -> Path:
    from tgcli.state_paths import state_dir

    return state_dir() / "keep" / f"{name}.sock"


def lock_path(name: str) -> Path:
    from tgcli.state_paths import state_dir

    return state_dir() / "keep" / f"{name}.lock"


def listen_lock_path(name: str) -> Path:
    from tgcli.state_paths import state_dir

    return state_dir() / "keep" / f"{name}.listen"


def release_path(name: str) -> Path:
    """A file whose presence tells the keeper to go; it looks once a second."""
    from tgcli.state_paths import state_dir

    return state_dir() / "keep" / f"{name}.release"


def shim_meta_path() -> Path:
    """Routing metadata written by `tg-serve` for the native C shim."""
    from tgcli.state_paths import state_dir

    return state_dir() / "keep" / "shim.meta"


def daemon_health_path(role: str | None = None) -> Path:
    """Heartbeat metadata written atomically by `tg-serve --daemon`."""
    from tgcli.state_paths import state_dir as _state_dir

    name = "daemon" if role is None else f"daemon@{role.casefold()}"
    return _state_dir() / "keep" / f"{name}.health.json"


def fingerprint() -> str:
    """Identifies the installed code, so an updated `tg` retires an old keeper."""
    root = os.path.dirname(__file__)
    marks = []
    for rel in ("", "__init__.py", "cli.py"):
        path = os.path.join(root, rel) if rel else root
        try:
            info = os.stat(path)
        except OSError:
            continue
        marks.append(f"{info.st_ino}:{info.st_mtime_ns}:{info.st_size}")
    return "|".join(marks)


def tgcli_env() -> dict[str, str]:
    return env.tgcli_env()


def _flock_held(path: Path) -> bool:
    import fcntl

    if not path.is_file():
        return False
    try:
        handle = path.open("r")
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        handle.close()


def alive(name: str) -> bool:
    """True while a keeper process holds this session."""
    return _flock_held(lock_path(name))


def listener_alive(name: str) -> bool:
    """True while a live push listener holds this session with updates enabled."""
    return _flock_held(listen_lock_path(name))


def _session_busy(session: str, role: str | None) -> bool:
    """True while some process holds the session lock a new keeper would need."""
    from tgcli.state_paths import state_dir

    stem = session if role is None else f"{session}@{role}"
    return _flock_held(state_dir() / "sessions" / f"{stem}.lock")


class ReplyTimeout(Exception):
    """A keeper took the request and did not answer within the wait."""


class WriteUncertain(Exception):
    """A write request reached the keeper socket but the reply was lost."""


_ASK_STATE = threading.local()


def ask(
    name: str, payload: dict, wait: float | None = REPLY_WAIT_SECONDS
) -> dict | None:
    """One request to the keeper; None when none answered.

    A refused connect (no permission to reach the socket) raises, so the
    caller does not wait for a keeper it can never talk to. A keeper that
    took the request and stays silent past `wait` raises `ReplyTimeout`;
    closing the connection then tells it to stop the request.
    """
    import json
    import socket

    _ASK_STATE.sent = False
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(
        REPLY_WAIT_SECONDS if wait is None else min(wait, REPLY_WAIT_SECONDS)
    )
    try:
        conn.connect(str(socket_path(name)))
        conn.sendall(json.dumps(payload, separators=(",", ":")).encode() + b"\n")
        _ASK_STATE.sent = True
        conn.settimeout(wait)
        chunks = []
        while chunk := conn.recv(65536):
            chunks.append(chunk)
        reply = json.loads(b"".join(chunks))
    except PermissionError:
        raise
    except TimeoutError:
        if getattr(_ASK_STATE, "sent", False):
            raise ReplyTimeout from None
        return None
    except (OSError, ValueError):
        return None
    finally:
        conn.close()
    return reply if isinstance(reply, dict) else None


def release(session_file: Path) -> bool:
    """Tell the keeper holding `session_file` to let go; True when one holds it.

    Asked over the socket, and through `release_path` when that got no answer.
    """
    name = session_file.stem.casefold()
    if not alive(name):
        return False
    _dismiss(name)
    return True


def _dismiss(name: str) -> None:
    import contextlib

    try:
        if ask(name, {"release": True}, wait=RELEASE_ASK_SECONDS) is not None:
            return
    except (OSError, ReplyTimeout):
        pass
    with contextlib.suppress(OSError):
        release_path(name).touch()


class Target:
    """What `tg` needs from argv before it hands a kept command over."""

    __slots__ = ("account", "role", "timeout", "json", "mode")

    def __init__(
        self,
        account: str | None,
        role: str | None,
        timeout: float | None,
        as_json: bool,
        mode: str = "kept",
    ) -> None:
        object.__setattr__(self, "account", account)
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "timeout", timeout)
        object.__setattr__(self, "json", as_json)
        object.__setattr__(self, "mode", mode)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"Target is immutable: cannot set {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"Target is immutable: cannot delete {name!r}")

    def __hash__(self) -> int:
        return hash((self.account, self.role, self.timeout, self.json, self.mode))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Target):
            return (self.account, self.role, self.timeout, self.json, self.mode) == (
                other.account,
                other.role,
                other.timeout,
                other.json,
                other.mode,
            )
        return NotImplemented

    def __repr__(self) -> str:
        return (
            f"Target(account={self.account!r}, role={self.role!r}, "
            f"timeout={self.timeout!r}, json={self.json!r}, mode={self.mode!r})"
        )


def target(argv: list[str]) -> Target | None:
    """The session flags of a keeper-routed command, or None for any other."""
    head = argv[: argv.index("--")] if "--" in argv else argv
    if _STOP_TOKENS.intersection(head):
        return None
    chosen: dict[str, str] = {}
    command = None
    subcommand = None
    index = 0
    while index < len(head):
        name, has_value, value = head[index].partition("=")
        if name in _VALUE_FLAGS:
            if not has_value:
                index += 1
                if index >= len(head):
                    return None
                value = head[index]
            chosen[name] = value
        elif not name.startswith("-"):
            if command is None:
                command = name
            elif command in _KEPT_GROUPS and subcommand is None:
                subcommand = name
        index += 1
    matched = (
        f"{command} {subcommand}"
        if command in _KEPT_GROUPS and subcommand is not None
        else command
    )
    if matched in KEPT:
        mode = "kept"
    elif matched in WARM_OFFLINE:
        mode = "warm_offline"
    elif matched in WARM_WRITES:
        mode = "warm_write"
    else:
        return None
    if "--timeout" not in chosen and matched in _NO_DEFAULT_TIMEOUT:
        timeout: float | None = None
    else:
        import math

        try:
            timeout = float(chosen.get("--timeout", DEFAULT_TIMEOUT_SECONDS))
        except ValueError:
            return None
        if not math.isfinite(timeout) or timeout <= 0:
            timeout = None
    return Target(
        chosen.get("--account"),
        chosen.get("--session-role"),
        timeout,
        "--json" in head,
        mode=mode,
    )


def _spawn(alias: str, role: str | None, idle: int):
    import subprocess

    from tgcli.state_paths import state_dir

    command = [sys.executable, "-m", "tgcli.serve", "--account", alias]
    if role is not None:
        command += ["--session-role", role]
    command += ["--keep", str(idle)]
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd=str(state_dir()),
    )


def _start_and_ask(
    name: str,
    account: Account,
    role: str | None,
    idle: int,
    payload: dict,
    deadline: float | None,
    *,
    is_write: bool = False,
) -> dict | None:
    """Ask again under the start guard, starting a keeper when none is alive."""
    from tgcli.state_paths import ensure_state_dir, state_dir

    ensure_state_dir("keep")
    with (state_dir() / "keep" / f"{name}.spawn").open("w") as guard:
        _lock_until(guard, deadline)
        keeper = None
        spawn_deadline = time.monotonic() + SPAWN_WAIT_SECONDS
        while True:
            _ASK_STATE.sent = False
            reply = ask(name, payload, _left(deadline))
            if reply is not None:
                return reply
            if is_write and getattr(_ASK_STATE, "sent", False):
                raise WriteUncertain
            if keeper is None and not alive(name):
                if _session_busy(account.session, role):
                    return None
                keeper = _spawn(account.alias, role, idle)
            elif keeper is not None and keeper.poll() is not None:
                return None
            now = time.monotonic()
            if now >= spawn_deadline or (deadline is not None and now >= deadline):
                _dismiss(name)
                if deadline is not None and now >= deadline:
                    raise ReplyTimeout
                return None
            time.sleep(0.02)


def _lock_until(guard, deadline: float | None) -> None:
    import fcntl

    while True:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if deadline is not None and time.monotonic() >= deadline:
                raise ReplyTimeout from None
            time.sleep(0.02)


def _left(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(deadline - time.monotonic(), 0.01) + TIMEOUT_GRACE_SECONDS


def _write_blocked_locally(argv: list[str]) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    if "--readonly" in head:
        return True
    if (env.get("TGCLI_READONLY") or "").strip() == "1":
        return True
    return (env.get("TGCLI_NO_SEND") or "").strip() == "1"


def _build_payload(argv: list[str]) -> dict[str, object]:
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    payload: dict[str, object] = {
        "argv": argv,
        "env": tgcli_env(),
        "fingerprint": fingerprint(),
        "transport": "keeper",
    }
    if cwd:
        payload["cwd"] = cwd
    return payload


def _ask_timeout(found: Target, deadline: float | None) -> float | None:
    left = _left(deadline)
    if found.mode == "warm_offline":
        return 2.0 if left is None else min(2.0, left)
    return left


def try_kept(argv: list[str]) -> int | None:
    """Run `argv` on a kept connection; None means run it in this process.

    Writes enforce strict at-most-once delivery: once bytes reach the keeper
    socket, a dropped or corrupt reply never falls back to cold re-execution.
    """
    global _LAST_FALLBACK_REASON
    _LAST_FALLBACK_REASON = None
    started = time.monotonic()
    found = target(argv)
    if found is None:
        return None
    idle = idle_seconds()
    if idle <= 0:
        _record_fallback("keeper:keep_disabled")
        return None
    from tgcli.config import load_config, resolve_account, validate_role_name

    deadline = None if found.timeout is None else started + found.timeout
    try:
        account = resolve_account(load_config(), found.account)
    except Exception as exc:
        _record_fallback(f"keeper:config:{type(exc).__name__}")
        return None
    is_write = found.mode == "warm_write"
    try:
        if found.role is not None:
            validate_role_name(found.role)
        name = key(account.session, found.role)
        payload = _build_payload(argv)
        _ASK_STATE.sent = False
        reply = ask(name, payload, _ask_timeout(found, deadline))
        if reply is None and is_write and getattr(_ASK_STATE, "sent", False):
            raise WriteUncertain
        if reply is None:
            if found.mode == "warm_offline":
                _record_fallback("keeper:not_running")
                return None
            if is_write and _write_blocked_locally(argv):
                _record_fallback("keeper:readonly_no_spawn")
                return None
            reply = _start_and_ask(
                name,
                account,
                found.role,
                idle,
                payload,
                deadline,
                is_write=is_write,
            )
    except ReplyTimeout:
        if found.mode == "warm_offline":
            _record_fallback("keeper:warm_timeout")
            return None
        return _timed_out(argv, found, account.alias, started)
    except WriteUncertain:
        return _write_uncertain(argv, found, account.alias, started)
    except Exception as exc:
        if is_write and getattr(_ASK_STATE, "sent", False):
            return _write_uncertain(argv, found, account.alias, started)
        _record_fallback(f"keeper:{type(exc).__name__}")
        return None
    if reply is None:
        _record_fallback("keeper:no_reply")
        return None
    if "exit_code" not in reply:
        if reply.get("declined"):
            _record_fallback("keeper:declined")
            return None
        if is_write:
            return _write_uncertain(argv, found, account.alias, started)
        _record_fallback("keeper:declined")
        return None
    return _emit(reply)


def _write_uncertain(argv: list[str], found: Target, alias: str, started: float) -> int:
    from tgcli import invocations, output
    from tgcli.errors import TgcliError
    from tgcli.parser import build_parser, command_path

    error = TgcliError(
        "keeper connection dropped after write was sent; "
        "not retrying to prevent duplicate mutation"
    )
    output.emit_error(error, as_json=found.json)
    parser = build_parser()
    invocations.log_invocation(
        command=command_path(parser, parser.parse_args(argv)),
        account=alias,
        role=found.role,
        exit_code=error.exit_code,
        error=error.code,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    return error.exit_code


def _timed_out(argv: list[str], found: Target, alias: str, started: float) -> int:
    from tgcli import invocations, output
    from tgcli.errors import CommandTimeoutError
    from tgcli.parser import build_parser, command_path

    error = CommandTimeoutError(
        f"invocation exceeded the --timeout deadline of {found.timeout}s"
    )
    output.emit_error(error, as_json=found.json)
    parser = build_parser()
    invocations.log_invocation(
        command=command_path(parser, parser.parse_args(argv)),
        account=alias,
        role=found.role,
        exit_code=error.exit_code,
        error=error.code,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    return error.exit_code


def _emit(reply: dict) -> int:
    import contextlib

    sys.stderr.write(reply.get("stderr", ""))
    sys.stderr.flush()
    try:
        sys.stdout.write(reply.get("stdout", ""))
        sys.stdout.flush()
    except BrokenPipeError:
        with contextlib.suppress(OSError, ValueError):
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        return 0
    return int(reply["exit_code"])


AUTO_UPDATE_INTERVAL_SECONDS = 600


def _state_dir_str() -> str:
    return os.path.expanduser(env.get("TGCLI_STATE_DIR") or "~/.local/state/tgcli")


def _maybe_auto_update() -> None:
    if os.environ.get("TGCLI_AUTO_UPDATE") == "0":
        return
    interval = AUTO_UPDATE_INTERVAL_SECONDS
    raw = os.environ.get("TGCLI_AUTO_UPDATE_INTERVAL")
    if raw:
        try:
            interval = int(raw)
        except ValueError:
            pass
    if interval <= 0:
        return
    root = _state_dir_str()
    stamp = os.path.join(root, "auto-update.stamp")
    try:
        if time.time() - os.stat(stamp).st_mtime < interval:
            return
    except OSError:
        pass
    updater = os.path.join(root, "auto-update")
    if not (os.path.isfile(updater) and os.access(updater, os.X_OK)):
        return
    try:
        fd = os.open(stamp, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        os.utime(stamp, None)
    except OSError:
        pass
    try:
        import subprocess

        subprocess.Popen(
            [updater],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        pass


def entrypoint() -> None:
    _maybe_auto_update()
    try:
        code = try_kept(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    if code is not None:
        sys.exit(code)
    from tgcli import cli

    cli.entrypoint()


if __name__ == "__main__":
    entrypoint()
