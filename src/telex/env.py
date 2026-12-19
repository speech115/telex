"""Per-invocation `TELEX_*` environment overrides backed by `ContextVar`.

Daemon worker threads serve concurrent requests whose callers may pass
different `TELEX_*` flags (such as `TELEX_READONLY` or `TELEX_ACCOUNT`).
Isolating those overrides in a `ContextVar` avoids mutating process-wide
`os.environ`, so background syncs and concurrent kept reads never serialize
on a global environment lock.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Generator
from contextvars import ContextVar

LEGACY = "TGCLI_"
PREFIXES = ("TELEX_", LEGACY)

_OVERRIDES: ContextVar[dict[str, str] | None] = ContextVar(
    "telex_env_overrides", default=None
)


def get(name: str, default: str | None = None) -> str | None:
    """Read `name` from the active invocation override, else `os.environ`."""
    scoped = _OVERRIDES.get()
    source = scoped if scoped is not None and name.startswith(PREFIXES) else os.environ
    if name.startswith("TELEX_") and name not in source:
        name = LEGACY + name.removeprefix("TELEX_")
    return source.get(name, default)


def telex_env() -> dict[str, str]:
    """Current `TELEX_*` variables for the active invocation."""
    scoped = _OVERRIDES.get()
    if scoped is not None:
        return dict(scoped)
    return {k: v for k, v in os.environ.items() if k.startswith(PREFIXES)}


@contextlib.contextmanager
def override(values: dict[str, str]) -> Generator[None]:
    """Run the block with `TELEX_*` variables taken exclusively from `values`."""
    token = _OVERRIDES.set(dict(values))
    try:
        yield
    finally:
        _OVERRIDES.reset(token)
