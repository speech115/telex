"""Per-(session, RPC method) cooldowns for long FloodWait responses."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable
from pathlib import Path
from typing import cast

from tgcli import atomic, state_paths

_CACHE: dict[Path, tuple[int, int, dict[str, float]]] = {}


def cooldown_path(session_stem: str) -> Path:
    return state_paths.state_dir() / "cooldowns" / f"{session_stem}.json"


def _load(path: Path) -> dict[str, float]:
    try:
        st = path.stat()
    except OSError:
        _CACHE.pop(path, None)
        return {}
    cached = _CACHE.get(path)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    loaded: dict[str, float] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            loaded[key] = float(value)
    _CACHE[path] = (st.st_mtime_ns, st.st_size, loaded)
    return loaded


def remaining(
    path: Path, constructor_id: int, *, now: float | None = None
) -> int | None:
    """Whole seconds left on a recorded cooldown for ``constructor_id``."""
    data = _load(path)
    if not data:
        return None
    current = time.time() if now is None else now
    deadline = data.get(str(constructor_id))
    if deadline is None or deadline <= current:
        return None
    return max(math.ceil(deadline - current), 1)


def active_cooldowns(path: Path, *, now: float | None = None) -> dict[str, int]:
    """Every active cooldown on ``path`` as ``{constructor_id: remaining_seconds}``."""
    data = _load(path)
    if not data:
        return {}
    current = time.time() if now is None else now
    return {
        key: max(math.ceil(deadline - current), 1)
        for key, deadline in data.items()
        if deadline > current
    }


def record(
    path: Path, constructor_id: int, seconds: int, *, now: float | None = None
) -> None:
    """Persist a cooldown deadline for ``constructor_id``, pruning expired rows."""
    if seconds <= 0:
        return
    current = time.time() if now is None else now
    data = {key: value for key, value in _load(path).items() if value > current}
    data[str(constructor_id)] = current + seconds
    state_paths.ensure_parent_dir(path)
    atomic.replace_text(path, json.dumps(data, sort_keys=True))
    state_paths.restrict_file(path)
    _CACHE.pop(path, None)


def request_constructor_id(request: object) -> int | None:
    """TL constructor ID of ``request``, unwrapping invoke wrappers."""
    current = request
    while type(current).__module__.startswith("telethon.tl.functions") and hasattr(
        current, "query"
    ):
        current = current.query
    cid = getattr(current, "CONSTRUCTOR_ID", None)
    return cid if isinstance(cid, int) else None


def request_constructor_ids(request: object) -> list[int]:
    from telethon import utils as telethon_utils

    items = (
        list(cast(Iterable[object], request))
        if telethon_utils.is_list_like(request)
        else [request]
    )
    seen: list[int] = []
    for item in items:
        cid = request_constructor_id(item)
        if cid is not None and cid not in seen:
            seen.append(cid)
    return seen
