"""Opt-in per-invocation span tracer with additive wall-clock closure.

Tracing stays completely dormant unless `TELEX_TRACE` is truthy or
`TELEX_TRACE_FILE` is set. When enabled, a `SpanRecorder` bound via
`ContextVar` records mutually exclusive top-level phases and merged
non-overlapping RPC/pace intervals so `sum(spans) / wall_ms >= 0.95`
without double-counting concurrent `asyncio.gather` calls.
"""

from __future__ import annotations

import contextlib
import functools
import json
import threading
import time
from collections.abc import Generator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from telex import env, output
from telex.state_paths import ensure_parent_dir, open_private_append, restrict_file

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ACTIVE_TRACE: ContextVar[SpanRecorder | None] = ContextVar(
    "telex_active_trace", default=None
)


def enabled() -> bool:
    """True when opt-in tracing is requested via env."""
    if env.get("TELEX_TRACE_FILE"):
        return True
    raw = (env.get("TELEX_TRACE") or "").strip().casefold()
    return raw in _TRUTHY


def current() -> SpanRecorder | None:
    """Return the active SpanRecorder in this context, or None."""
    return _ACTIVE_TRACE.get()


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def _intervals_ns(intervals: list[tuple[int, int]]) -> int:
    return sum(max(0, end - start) for start, end in intervals)


def _subtract_intervals(
    base: list[tuple[int, int]], subtract: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    if not base or not subtract:
        return base
    out: list[tuple[int, int]] = []
    idx = 0
    sub_len = len(subtract)
    for b_start, b_end in base:
        cur = b_start
        while idx < sub_len and subtract[idx][1] <= cur:
            idx += 1
        scan = idx
        while scan < sub_len and subtract[scan][0] < b_end:
            s_start, s_end = subtract[scan]
            if s_start > cur:
                out.append((cur, s_start))
            cur = max(cur, s_end)
            if cur >= b_end:
                break
            scan += 1
        if cur < b_end:
            out.append((cur, b_end))
    return out


class SpanRecorder:
    """Collects non-overlapping phase spans and per-RPC timings for one run."""

    __slots__ = (
        "started_ns",
        "parse_ns",
        "_lock",
        "_spans_ns",
        "_clone_ns",
        "_stack",
        "_handler_start_ns",
        "_rpc_intervals",
        "_pace_intervals",
        "_rpcs",
        "_last_end_ns",
    )

    def __init__(self, *, started_ns: int | None = None, parse_ns: int = 0) -> None:
        self.started_ns = time.perf_counter_ns() if started_ns is None else started_ns
        self.parse_ns = max(0, parse_ns)
        self._lock = threading.Lock()
        self._spans_ns: dict[str, int] = {}
        self._clone_ns: dict[str, int] = {}
        self._stack: list[list[Any]] = []
        self._handler_start_ns: int | None = None
        self._rpc_intervals: list[tuple[int, int]] = []
        self._pace_intervals: list[tuple[int, int]] = []
        self._rpcs: list[dict[str, Any]] = []
        self._last_end_ns: int | None = None
        if self.parse_ns > 0:
            self._spans_ns["parse"] = self.parse_ns

    def add_clone_time(self, stage: str, duration_ns: int) -> None:
        with self._lock:
            self._clone_ns[stage] = self._clone_ns.get(stage, 0) + duration_ns

    def add_span_ns(self, name: str, duration_ns: int) -> None:
        if duration_ns <= 0:
            return
        with self._lock:
            self._spans_ns[name] = self._spans_ns.get(name, 0) + duration_ns

    @contextlib.contextmanager
    def span(self, name: str, *, start_ns: int | None = None) -> Generator[None]:
        """Record an exclusive phase span (nested child spans are subtracted)."""
        frame: list[Any] = [
            name,
            time.perf_counter_ns() if start_ns is None else start_ns,
            0,
        ]
        with self._lock:
            self._stack.append(frame)
        try:
            yield
        finally:
            end_ns = time.perf_counter_ns()
            total_ns = max(0, end_ns - frame[1])
            with self._lock:
                if self._stack and self._stack[-1] is frame:
                    self._stack.pop()
                else:
                    with contextlib.suppress(ValueError):
                        self._stack.remove(frame)
                self_ns = max(0, total_ns - frame[2])
                self._spans_ns[name] = self._spans_ns.get(name, 0) + self_ns
                self._last_end_ns = end_ns
                if self._stack:
                    self._stack[-1][2] += total_ns

    @contextlib.contextmanager
    def handler_span(self) -> Generator[None]:
        """Record a handler span split into `rpc`, `pace_sleep`, and `handler_local`."""
        start_ns = time.perf_counter_ns()
        frame: list[Any] = ["__handler__", start_ns, 0]
        with self._lock:
            self._stack.append(frame)
            self._handler_start_ns = start_ns
            rpc_mark = len(self._rpc_intervals)
            pace_mark = len(self._pace_intervals)
        try:
            yield
        finally:
            end_ns = time.perf_counter_ns()
            total_ns = max(0, end_ns - start_ns)
            with self._lock:
                if self._stack and self._stack[-1] is frame:
                    self._stack.pop()
                else:
                    with contextlib.suppress(ValueError):
                        self._stack.remove(frame)
                self._handler_start_ns = None
                rpc_slice = [
                    (max(s, start_ns), min(e, end_ns))
                    for s, e in self._rpc_intervals[rpc_mark:]
                    if e > start_ns and s < end_ns
                ]
                pace_slice = [
                    (max(s, start_ns), min(e, end_ns))
                    for s, e in self._pace_intervals[pace_mark:]
                    if e > start_ns and s < end_ns
                ]
                merged_rpc = _merge_intervals(rpc_slice)
                merged_pace = _subtract_intervals(
                    _merge_intervals(pace_slice), merged_rpc
                )
                rpc_ns = _intervals_ns(merged_rpc)
                pace_ns = _intervals_ns(merged_pace)
                child_ns = frame[2]
                local_ns = max(0, total_ns - rpc_ns - pace_ns - child_ns)
                if rpc_ns > 0:
                    self._spans_ns["rpc"] = self._spans_ns.get("rpc", 0) + rpc_ns
                if pace_ns > 0:
                    self._spans_ns["pace_sleep"] = (
                        self._spans_ns.get("pace_sleep", 0) + pace_ns
                    )
                self._spans_ns["handler_local"] = (
                    self._spans_ns.get("handler_local", 0) + local_ns
                )
                if self._stack:
                    self._stack[-1][2] += total_ns

    @contextlib.contextmanager
    def rpc_span(self, request_name: str) -> Generator[None]:
        """Record one MTProto RPC call (safe under concurrent `asyncio.gather`)."""
        start_ns = time.perf_counter_ns()
        try:
            yield
        finally:
            end_ns = time.perf_counter_ns()
            ms = round(max(0, end_ns - start_ns) / 1_000_000, 3)
            with self._lock:
                self._rpcs.append({"req": request_name, "ms": ms})
                if self._handler_start_ns is not None:
                    self._rpc_intervals.append((start_ns, end_ns))

    @contextlib.contextmanager
    def pace_span(self) -> Generator[None]:
        """Record a pace or flood wait interval inside a handler."""
        start_ns = time.perf_counter_ns()
        try:
            yield
        finally:
            end_ns = time.perf_counter_ns()
            with self._lock:
                if self._handler_start_ns is not None:
                    self._pace_intervals.append((start_ns, end_ns))

    def snapshot(
        self,
        *,
        command: str,
        command_class: str,
        transport: str,
        source: str,
        exit_code: int,
        account: str | None = None,
    ) -> dict[str, Any]:
        """Finalize spans and compute wall_ms and closure_ratio."""
        end_ns = (
            self._last_end_ns
            if self._last_end_ns is not None
            else time.perf_counter_ns()
        )
        wall_ns = max(1, end_ns - self.started_ns)
        with self._lock:
            span_sum_ns = sum(self._spans_ns.values())
            spans_ms = {
                name: round(ns / 1_000_000, 3) for name, ns in self._spans_ns.items()
            }
            rpcs = list(self._rpcs)
            clone_ns = self._clone_ns.copy()
        wall_ms = round(wall_ns / 1_000_000, 3)
        span_sum_ms = round(span_sum_ns / 1_000_000, 3)
        closure_ratio = round(span_sum_ns / wall_ns, 4)
        record: dict[str, Any] = {
            "command": command,
            "command_class": command_class,
            "transport": transport,
            "source": source,
            "exit_code": exit_code,
            "wall_ms": wall_ms,
            "span_sum_ms": span_sum_ms,
            "closure_ratio": closure_ratio,
            "rpc_count": len(rpcs),
            "spans": spans_ms,
            "rpcs": rpcs,
        }
        if clone_ns:
            record["clone_ms"] = {
                key: round(ns / 1_000_000, 3) for key, ns in clone_ns.items()
            }
        if account is not None:
            record["account"] = account
        return record


@contextlib.contextmanager
def span(name: str) -> Generator[None]:
    """Record a top-level span when tracing is active; no-op otherwise."""
    rec = _ACTIVE_TRACE.get()
    if rec is None:
        yield
        return
    with rec.span(name):
        yield


@contextlib.contextmanager
def handler_span() -> Generator[None]:
    """Record a handler span when tracing is active; no-op otherwise."""
    rec = _ACTIVE_TRACE.get()
    if rec is None:
        yield
        return
    with rec.handler_span():
        yield


@contextlib.contextmanager
def rpc_span(request_name: str) -> Generator[None]:
    """Record an RPC span when tracing is active; no-op otherwise."""
    rec = _ACTIVE_TRACE.get()
    if rec is None:
        yield
        return
    with rec.rpc_span(request_name):
        yield


@contextlib.contextmanager
def pace_span() -> Generator[None]:
    """Record a pace/flood sleep span when tracing is active; no-op otherwise."""
    rec = _ACTIVE_TRACE.get()
    if rec is None:
        yield
        return
    with rec.pace_span():
        yield


@contextlib.contextmanager
def activate(
    *, started_ns: int | None = None, parse_ns: int = 0
) -> Generator[SpanRecorder | None]:
    """Activate a SpanRecorder for the current invocation if tracing is enabled."""
    if not enabled():
        yield None
        return
    rec = SpanRecorder(started_ns=started_ns, parse_ns=parse_ns)
    token = _ACTIVE_TRACE.set(rec)
    try:
        yield rec
    finally:
        _ACTIVE_TRACE.reset(token)


def command_class_for(
    command: str, spec_kind: str, *, remote_clone: bool = False
) -> str:
    """Map a registry command to its tracing command class."""
    if remote_clone:
        return "remote-clone"
    if command.startswith("archive "):
        return "archive-read" if spec_kind == "local-read" else "archive-write"
    return spec_kind


def emit(record: dict[str, Any]) -> None:
    """Write a trace record to `TELEX_TRACE_FILE` or stderr via `output.note`."""
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    trace_file = env.get("TELEX_TRACE_FILE")
    if trace_file:
        path = Path(trace_file).expanduser()
        try:
            ensure_parent_dir(path)
            with open_private_append(path) as handle:
                restrict_file(path)
                handle.write(line + "\n")
        except OSError as exc:
            output.note(f"warning: trace file not written: {exc}")
        return
    output.note(f"telex.trace {line}")


@contextlib.contextmanager
def clone_stage(stage: str) -> Generator[None]:
    """Inclusive work durations. Parallel transfers and nested stages overlap."""
    rec = current()
    if rec is None:
        yield
        return
    start = time.perf_counter_ns()
    try:
        yield
    finally:
        rec.add_clone_time(stage, time.perf_counter_ns() - start)


def timed_clone_stage(stage: str):
    def decorate(function):
        @functools.wraps(function)
        async def measured(*args, **kwargs):
            with clone_stage(stage):
                return await function(*args, **kwargs)

        return measured

    return decorate
