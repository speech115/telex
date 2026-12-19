"""Private metadata-only JSONL journal for completed CLI invocations."""

import json
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from telex.output import note
from telex.state_paths import (
    ensure_state_dir,
    open_private_append,
    restrict_file,
    state_dir,
)

_ACTIVE_TRANSPORT: ContextVar[str | None] = ContextVar(
    "telex_active_transport", default=None
)
_ENSURED_DIRS: set[str] = set()


@contextmanager
def use_transport(transport: str | None) -> Generator[None]:
    """Scope the active invocation transport (`shim` or `keeper`) for logging."""
    token = _ACTIVE_TRANSPORT.set(transport)
    try:
        yield
    finally:
        _ACTIVE_TRANSPORT.reset(token)


def active_transport() -> str | None:
    return _ACTIVE_TRANSPORT.get()


def log_invocation(
    *,
    command: str,
    exit_code: int,
    duration_ms: int,
    account: str | None = None,
    error: str | None = None,
    error_site: str | None = None,
    error_type: str | None = None,
    role: str | None = None,
    retry_after: int | None = None,
    stop_reason: str | None = None,
    source: str | None = None,
    transport: str | None = None,
    fallback_reason: str | None = None,
) -> None:
    """Append one completed invocation.

    ``retry_after`` is the wait a flood error asked for; ``stop_reason`` says
    why a run stopped normally before its work was done. ``error_site``
    (``module:function``) and ``error_type`` (an exception class name) tell
    failures apart without their text. ``source``, ``transport``, and
    ``fallback_reason`` record fast-path routing metadata without message
    content, chat refs, or request parameters.
    """
    entry = {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "command": command,
        "account": account,
        "role": role,
        "exit_code": exit_code,
        "error": error,
        "error_site": error_site,
        "error_type": error_type,
        "duration_ms": duration_ms,
        "retry_after": retry_after,
        "stop_reason": stop_reason,
        "source": source,
        "transport": transport,
        "fallback_reason": fallback_reason,
    }
    root = state_dir()
    path = root / "invocations.jsonl"
    try:
        root_key = str(root)
        needs_check = root_key not in _ENSURED_DIRS or not path.exists()
        if needs_check:
            ensure_state_dir()
            _ENSURED_DIRS.add(root_key)
        with open_private_append(path) as handle:
            if needs_check:
                restrict_file(path)
            handle.write(
                json.dumps(
                    {key: value for key, value in entry.items() if value is not None}
                )
                + "\n"
            )
    except OSError as exc:
        _ENSURED_DIRS.discard(str(root))
        note(f"warning: invocation journal not written: {exc}")
