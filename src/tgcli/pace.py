"""Request spacing for bulk loops, per-bucket AIMD, and the `--max-runtime` cap.

Telethon sleeps a FloodWait of up to `FLOOD_SLEEP_THRESHOLD` seconds and
raises a longer one, which exits 5 with `retry_after`. Neither keeps a loop
from drawing the flood, so every loop that sends many requests spaces them
here. A command that sends a handful never waits.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import threading
import time
import weakref
from collections import deque
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Sequence,
)
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from tgcli import state_paths, trace
from tgcli.errors import ConfigError

FLOOD_SLEEP_THRESHOLD = 30
FLOOD_MAX_RETRIES = 2

PAGE_WAIT_S = 1.0
INTERACTIVE_PAGE_WAIT = None
SEND_INTERVAL_S = 0.5
SEND_MIN_INTERVAL_S = 0.3
SEND_MAX_INTERVAL_S = 15.0
FORWARD_PER_ITEM_S = 0.08
FORWARD_HOURLY_BUDGET = 2400
BUDGET_WINDOW_S = 3600.0
MEDIA_INTERVAL_S = 0.3
MEDIA_MIN_INTERVAL_S = 0.15
MEDIA_MAX_INTERVAL_S = 6.0

BACKOFF_FACTOR = 2.0
RECOVER_AFTER = 10
RECOVER_FACTOR = 0.75
PERSIST_TTL_SECONDS = 3600.0

DIALOGS_PAGE = 100
PARTICIPANTS_PAGE = 200

_flood_epoch = 0
_last_flood_seconds = 0.0
_bucket_epochs: dict[str, int] = {}
_bucket_flood_seconds: dict[str, float] = {}
_budget_thread_locks_guard = threading.Lock()
_budget_thread_locks: weakref.WeakValueDictionary[Path, threading.Lock] = (
    weakref.WeakValueDictionary()
)


def _default_wall_clock() -> float:
    return time.time()


def record_flood(seconds: float, *, bucket: str | None = None) -> None:
    """Broadcast an observed FloodWait so matching adaptive loops back off."""
    global _flood_epoch, _last_flood_seconds
    wait = max(float(seconds), 0.0)
    if bucket is not None:
        _bucket_epochs[bucket] = _bucket_epochs.get(bucket, 0) + 1
        _bucket_flood_seconds[bucket] = wait
        return
    _flood_epoch += 1
    _last_flood_seconds = wait


def pace_state_path(account_alias: str) -> Path:
    return state_paths.state_dir() / "pace" / f"{account_alias}.json"


def pace_budget_path(account_alias: str, bucket: str) -> Path:
    return state_paths.state_dir() / "pace" / f"{account_alias}.{bucket}.budget.json"


@contextmanager
def _budget_lock(path: Path) -> Generator[None]:
    """Serialize read-modify-write of ``path`` across threads and processes.

    Never held across sleeps or network calls; protects a separate ``.lock``
    inode so atomic replacements of ``path`` never split waiters across inodes.
    """
    lock_path = path.with_suffix(".lock")
    state_paths.ensure_parent_dir(lock_path)
    key = lock_path.resolve()
    with _budget_thread_locks_guard:
        thread_lock = _budget_thread_locks.get(key)
        if thread_lock is None:
            thread_lock = threading.Lock()
            _budget_thread_locks[key] = thread_lock
    with thread_lock:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        state_paths.restrict_file(lock_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)


def _coalesce_budget_entries(
    entries: list[tuple[float, int]],
) -> list[tuple[float, int]]:
    merged: list[tuple[float, int]] = []
    for stamp, count in entries:
        if merged and merged[-1][0] == stamp:
            merged[-1] = (stamp, merged[-1][1] + count)
        else:
            merged.append((stamp, count))
    return merged


def _read_budget_entries(
    path: Path, *, now: float, window_s: float = BUDGET_WINDOW_S
) -> list[tuple[float, int]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or raw.get("version") != 1
            or not isinstance(raw.get("entries"), list)
        ):
            raise ValueError
        active = []
        for stamp, count in raw["entries"]:
            if (
                type(stamp) not in (int, float)
                or not math.isfinite(stamp)
                or stamp < 0
                or type(count) is not int
                or count <= 0
            ):
                raise ValueError
            if stamp + window_s > now:
                active.append((float(stamp), count))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        raise ConfigError(f"cannot validate forwarding budget at {path}") from exc
    return _coalesce_budget_entries(sorted(active))


def _append_budget_entry(
    entries: list[tuple[float, int]], stamp: float, weight: int
) -> list[tuple[float, int]]:
    if entries and entries[-1][0] == stamp:
        return [*entries[:-1], (stamp, entries[-1][1] + weight)]
    updated = [*entries, (stamp, weight)]
    if len(updated) >= 2 and updated[-2][0] > stamp:
        updated.sort(key=lambda item: item[0])
        return _coalesce_budget_entries(updated)
    return updated


def _write_budget_entries(
    path: Path, entries: list[tuple[float, int]], *, durable: bool = False
) -> None:
    from tgcli import atomic

    payload = {
        "version": 1,
        "entries": [[stamp, count] for stamp, count in entries],
    }
    state_paths.ensure_parent_dir(path)
    atomic.replace_text(
        path,
        json.dumps(payload, separators=(",", ":")),
        durable=durable,
    )
    state_paths.restrict_file(path)


def _compute_budget_delay(
    entries: Sequence[tuple[float, int]],
    *,
    now: float,
    weight: int,
    hourly_budget: int,
    window_s: float = BUDGET_WINDOW_S,
) -> float:
    if weight <= 0:
        return 0.0
    active = [entry for entry in entries if entry[0] + window_s > now]
    if not active:
        return 0.0
    used = sum(count for _, count in active)
    if used + weight <= hourly_budget:
        return 0.0
    excess = (used + weight) - hourly_budget
    freed = 0
    for stamp, count in active:
        freed += count
        if freed >= excess:
            return max(0.0, (stamp + window_s) - now)
    return max(0.0, (active[-1][0] + window_s) - now)


def load_budget_entries(
    account_alias: str,
    bucket: str,
    *,
    now: float | None = None,
    window_s: float = BUDGET_WINDOW_S,
) -> list[tuple[float, int]]:
    """Return active sliding-window budget entries for ``(account_alias, bucket)``."""
    current = _default_wall_clock() if now is None else float(now)
    return _read_budget_entries(
        pace_budget_path(account_alias, bucket), now=current, window_s=window_s
    )


def budget_delay(
    account_alias: str,
    bucket: str,
    weight: int,
    hourly_budget: int,
    *,
    now: float | None = None,
    window_s: float = BUDGET_WINDOW_S,
) -> float:
    """Lock-free estimate of seconds until ``weight`` fits the shared budget."""
    if weight <= 0:
        return 0.0
    current = _default_wall_clock() if now is None else float(now)
    entries = _read_budget_entries(
        pace_budget_path(account_alias, bucket), now=current, window_s=window_s
    )
    return _compute_budget_delay(
        entries,
        now=current,
        weight=weight,
        hourly_budget=hourly_budget,
        window_s=window_s,
    )


def try_reserve_budget(
    account_alias: str,
    bucket: str,
    weight: int,
    hourly_budget: int,
    *,
    now: float | None = None,
    wall_clock: Callable[[], float] = _default_wall_clock,
    window_s: float = BUDGET_WINDOW_S,
    durable: bool = False,
) -> float:
    """Reserve ``weight`` from the shared budget if room exists, else return delay.

    Acquires the per-bucket lock only for the local read, check, and atomic
    write. Returns ``0.0`` when reserved or a positive wait in seconds.
    """
    if weight <= 0:
        return 0.0
    path = pace_budget_path(account_alias, bucket)
    with _budget_lock(path):
        current = wall_clock() if now is None else float(now)
        entries = _read_budget_entries(path, now=current, window_s=window_s)
        delay = _compute_budget_delay(
            entries,
            now=current,
            weight=weight,
            hourly_budget=hourly_budget,
            window_s=window_s,
        )
        if delay > 0.0:
            return delay
        entries = _append_budget_entry(entries, current, weight)
        _write_budget_entries(path, entries, durable=durable)
        return 0.0


def load_bucket_interval(
    account_alias: str, bucket: str, *, now: float | None = None
) -> float | None:
    """Return a non-expired persisted AIMD interval for `(account_alias, bucket)`."""
    path = pace_state_path(account_alias)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    entry = raw.get(bucket)
    if not isinstance(entry, dict):
        return None
    updated = entry.get("updated_at")
    interval = entry.get("interval")
    current = time.time() if now is None else now
    if (
        isinstance(updated, bool)
        or isinstance(interval, bool)
        or not isinstance(updated, (int, float))
        or not isinstance(interval, (int, float))
        or current - float(updated) > PERSIST_TTL_SECONDS
    ):
        return None
    return float(interval)


def save_bucket_interval(
    account_alias: str,
    bucket: str,
    interval: float,
    *,
    now: float | None = None,
    durable: bool = True,
) -> None:
    """Persist a learned AIMD interval for `(account_alias, bucket)`."""
    path = pace_state_path(account_alias)
    current = time.time() if now is None else now
    data: dict[str, dict[str, float]] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, val in raw.items():
                    if (
                        isinstance(key, str)
                        and isinstance(val, dict)
                        and isinstance(val.get("updated_at"), (int, float))
                        and current - float(val["updated_at"]) <= PERSIST_TTL_SECONDS
                    ):
                        data[key] = {
                            "interval": float(val["interval"]),
                            "updated_at": float(val["updated_at"]),
                        }
        except (OSError, ValueError, TypeError):
            data = {}
    data[bucket] = {"interval": float(interval), "updated_at": current}
    from tgcli import atomic

    state_paths.ensure_parent_dir(path)
    atomic.replace_text(path, json.dumps(data, sort_keys=True), durable=durable)
    state_paths.restrict_file(path)


class Pace:
    """Adaptive request spacing with finish-to-start anchoring, batch weight,
    per-bucket AIMD, and optional sliding-window hourly item budget.
    """

    def __init__(
        self,
        interval: float,
        *,
        free: int = 5,
        min_interval: float | None = None,
        max_interval: float | None = None,
        per_item_interval: float = 0.0,
        hourly_budget: int | None = None,
        bucket: str | None = None,
        account_alias: str | None = None,
        backoff_factor: float = BACKOFF_FACTOR,
        recover_after: int = RECOVER_AFTER,
        recover_factor: float = RECOVER_FACTOR,
        sleep=None,
        clock=time.monotonic,
        wall_clock: Callable[[], float] | None = None,
        budget_window_s: float = BUDGET_WINDOW_S,
    ) -> None:
        if sleep is None:
            import asyncio

            sleep = asyncio.sleep
        self._interval = interval
        self._free = free
        self._min_interval = interval if min_interval is None else min_interval
        self._max_interval = interval if max_interval is None else max_interval
        self._adaptive = min_interval is not None or max_interval is not None
        self._per_item_interval = max(float(per_item_interval), 0.0)
        self._min_per_item_interval = self._per_item_interval
        self._hourly_budget = hourly_budget
        self._budget_window_s = float(budget_window_s)
        self._bucket = bucket
        self._account_alias = account_alias
        self._backoff_factor = backoff_factor
        self._recover_after = recover_after
        self._recover_factor = recover_factor
        self._sleep = sleep
        self._clock = clock
        self._wall_clock: Callable[[], float] = (
            (_default_wall_clock if clock is time.monotonic else clock)
            if wall_clock is None
            else wall_clock
        )
        self._calls = 0
        self._clean = 0
        self._last: float | None = None
        self._last_weight = 1
        self._seen_flood_epoch = _flood_epoch
        self._seen_bucket_epoch = (
            _bucket_epochs.get(bucket, 0) if bucket is not None else 0
        )
        self._window: deque[tuple[float, int]] = deque()
        if self._adaptive and account_alias and bucket:
            persisted = load_bucket_interval(account_alias, bucket)
            if persisted is not None:
                self._interval = min(
                    self._max_interval, max(self._min_interval, persisted)
                )

    @property
    def interval(self) -> float:
        return self._interval

    def _persist(self, *, durable: bool = True) -> None:
        if self._adaptive and self._account_alias and self._bucket:
            save_bucket_interval(
                self._account_alias, self._bucket, self._interval, durable=durable
            )

    def backoff(self, seconds: float = 0.0) -> None:
        """Multiplicatively widen the interval after a FloodWait."""
        if not self._adaptive:
            return
        bumped = max(self._interval * self._backoff_factor, float(seconds))
        self._interval = min(self._max_interval, max(self._min_interval, bumped))
        if self._per_item_interval > 0:
            self._per_item_interval = min(
                self._max_interval,
                self._per_item_interval * self._backoff_factor,
            )
        self._clean = 0
        self._persist()

    def _sync_flood(self) -> bool:
        reacted = False
        if self._seen_flood_epoch != _flood_epoch:
            self._seen_flood_epoch = _flood_epoch
            self.backoff(_last_flood_seconds)
            reacted = True
        if self._bucket is not None:
            current = _bucket_epochs.get(self._bucket, 0)
            if self._seen_bucket_epoch != current:
                self._seen_bucket_epoch = current
                self.backoff(_bucket_flood_seconds.get(self._bucket, 0.0))
                reacted = True
        return reacted

    def _note_clean(self) -> None:
        if not self._adaptive:
            return
        self._clean += 1
        if self._clean >= self._recover_after:
            self._clean = 0
            updated = max(self._min_interval, self._interval * self._recover_factor)
            if self._per_item_interval > self._min_per_item_interval:
                self._per_item_interval = max(
                    self._min_per_item_interval,
                    self._per_item_interval * self._recover_factor,
                )
            if updated != self._interval:
                self._interval = updated
                self._persist(durable=False)

    def _effective_interval(self, weight: int) -> float:
        if self._per_item_interval <= 0 or weight <= 1:
            return self._interval
        return min(
            self._max_interval,
            max(self._interval, weight * self._per_item_interval),
        )

    @property
    def _persists_budget(self) -> bool:
        return (
            self._hourly_budget is not None
            and bool(self._account_alias)
            and bool(self._bucket)
        )

    def _prune_window(self, now: float) -> None:
        while self._window and self._window[0][0] + self._budget_window_s <= now:
            self._window.popleft()

    def _budget_delay(self, now: float, weight: int) -> float:
        if self._hourly_budget is None or weight <= 0:
            return 0.0
        self._prune_window(now)
        return _compute_budget_delay(
            self._window,
            now=now,
            weight=weight,
            hourly_budget=self._hourly_budget,
            window_s=self._budget_window_s,
        )

    async def _wait_shared_budget(self, now: float, start: float, weight: int) -> None:
        hourly_budget = self._hourly_budget
        account_alias = self._account_alias
        bucket = self._bucket
        assert hourly_budget is not None
        assert account_alias is not None
        assert bucket is not None
        delay = max(0.0, start - now)
        quota_wait = 0.0
        if delay:
            quota_wait = budget_delay(
                account_alias,
                bucket,
                weight,
                hourly_budget,
                now=self._wall_clock() + delay,
                window_s=self._budget_window_s,
            )
        delay += quota_wait
        self._last_weight = weight
        while True:
            if delay:
                left = remaining()
                if left is not None and delay >= left:
                    _cap_var.set(0.0)
                    raise CapReached("clone paused: next forward exceeds --max-runtime")
                before = self._clock()
                self._last = before + delay
                with trace.pace_span():
                    await self._sleep(delay)
                if quota_wait and self._clock() <= before:
                    raise ConfigError("forward quota wait did not advance the clock")
            if exhausted():
                raise CapReached("clone paused at --max-runtime")
            delay = quota_wait = try_reserve_budget(
                account_alias,
                bucket,
                weight,
                hourly_budget,
                wall_clock=self._wall_clock,
                window_s=self._budget_window_s,
            )
            if not delay:
                self._last = self._clock()
                return

    async def wait(self, *, weight: int = 1) -> None:
        self._sync_flood()
        self._calls += 1
        now = self._clock()
        start = now
        if self._calls > self._free and self._last is not None:
            gap = self._effective_interval(max(weight, self._last_weight))
            start = max(now, self._last + gap)
        if self._persists_budget and weight > 0:
            await self._wait_shared_budget(now, start, weight)
        else:
            budget_wait = self._budget_delay(start, weight)
            if budget_wait > 0:
                start += budget_wait
            self._last = start
            self._last_weight = max(int(weight), 1)
            if start > now:
                with trace.pace_span():
                    await self._sleep(start - now)
            if self._hourly_budget is not None and weight > 0:
                stamp = self._clock()
                self._window.append((stamp, weight))
        if not self._sync_flood():
            self._note_clean()

    async def call[T](self, send: Callable[[], Awaitable[T]], *, weight: int = 1) -> T:
        """Space ``send()`` and invoke it once, anchoring the next wait on finish.

        Short FloodWait retries live in one place: ``Client._call`` (for
        mutation-safe clients) or Telethon's ``flood_sleep_threshold`` (for
        read clients). Anchoring ``_last`` after ``send()`` completes ensures a
        slept FloodWait inside the client is never followed by a zero-delay burst.
        """
        from tgcli.tg_errors import FLOOD_ERRORS

        await self.wait(weight=weight)
        try:
            result = await send()
        except FLOOD_ERRORS as flood:
            self.backoff(flood.seconds)
            self._seen_flood_epoch = _flood_epoch
            if self._bucket is not None:
                self._seen_bucket_epoch = _bucket_epochs.get(self._bucket, 0)
            now = self._clock()
            self._last = max(self._last, now) if self._last is not None else now
            raise
        self._sync_flood()
        now = self._clock()
        self._last = max(self._last, now) if self._last is not None else now
        return result


async def paged[T](
    rows: AsyncIterable[T], page_size: int, pace: Pace | None = None
) -> AsyncIterator[T]:
    """Yield ``rows``, waiting before each further page.

    For the Telethon iterators that take no ``wait_time``: dialogs and
    participants. ``iter_messages`` takes ``wait_time`` instead.
    """
    pace = pace or Pace(PAGE_WAIT_S)
    seen = 0
    async for row in rows:
        yield row
        seen += 1
        if seen % page_size == 0:
            await pace.wait()


_cap_var: ContextVar[float | None] = ContextVar("tgcli_pace_cap", default=None)
_started_var: ContextVar[float] = ContextVar("tgcli_pace_started", default=0.0)


def reset(cap: float | None = None) -> None:
    """Start this invocation's `--max-runtime` clock; ``None`` is no cap."""
    _cap_var.set(cap)
    _started_var.set(time.monotonic())


def remaining() -> float | None:
    """Seconds left under `--max-runtime`, or ``None`` when no cap is set."""
    cap = _cap_var.get()
    if cap is None:
        return None
    return cap - (time.monotonic() - _started_var.get())


class CapReached(Exception):
    """`--max-runtime` ran out inside one step (a long download): the step
    kept what it had and the run stops as a normal wall-clock cap."""


def exhausted() -> bool:
    """Whether `--max-runtime` was set and has run out."""
    left = remaining()
    return left is not None and left <= 0
