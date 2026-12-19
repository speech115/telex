"""Plain single-line `clone sync` progress on stderr.

The lines are informative, not contract data: stdout stays exactly one JSON
document and these are free text on stderr, safe to silence with `2>/dev/null`.
No carriage returns, cursor control, or colors — the same stream has to read
correctly in a terminal, a log file, `tail -f`, and an agent transcript.
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

from telethon import errors as telethon_errors

from telex.clone.state import Comments
from telex.output import note, sanitize
from telex.tg_errors import FLOOD_ERRORS

confirmed_changes: ContextVar[set[tuple[str, int]] | None] = ContextVar(
    "confirmed_changes", default=None
)


def confirmed(kind: str, key: int) -> None:
    changes = confirmed_changes.get()
    if changes is not None:
        changes.add((kind, key))


MEGABYTE = 1024 * 1024
PROGRESS_EVERY_BYTES = 5 * MEGABYTE
PROGRESS_INTERVAL_S = 10.0
stage_listener: ContextVar[Callable[[str], None] | None] = ContextVar(
    "stage_listener", default=None
)


def _format_percent(done: int, total: int, *, finished: bool) -> str:
    if finished and done == total:
        return "100.0%"
    return f"{min(99.9, 100.0 * done / total):.1f}%"


def _format_duration(seconds: float) -> str:
    whole = max(0, round(seconds))
    if whole < 60:
        return f"~{whole}s"
    if whole < 3600:
        minutes, rem = divmod(whole, 60)
        return f"~{minutes}m{rem:02d}s"
    hours, rem = divmod(whole, 3600)
    minutes, _ = divmod(rem, 60)
    return f"~{hours}h{minutes:02d}m"


@dataclass
class _StageState:
    name: str
    unit: str
    done_label: str
    exact_total: bool
    allow_percent: bool
    allow_eta: bool
    scope: str | None = None
    total: int | None = None
    total_resolved: bool = False
    copied: int = 0
    skipped: int = 0
    elapsed: float = 0.0
    active_since: float | None = None
    last_emitted: float | None = None
    finished: bool = False
    legacy_emitted: bool = False

    @property
    def processed(self) -> int:
        return self.copied + self.skipped

    @property
    def label(self) -> str:
        return f"{self.name} ({self.scope})" if self.scope else self.name

    @property
    def has_honest_total(self) -> bool:
        return (
            self.allow_percent
            and isinstance(self.total, int)
            and self.total > 0
            and self.processed <= self.total
        )

    def active_elapsed(self, now: float) -> float:
        if self.active_since is None:
            return self.elapsed
        return self.elapsed + max(0.0, now - self.active_since)

    def enter(self, now: float) -> None:
        self.finished = False
        if self.active_since is None:
            self.active_since = now
        if self.last_emitted is None:
            self.last_emitted = now

    def pause(self, now: float) -> None:
        if self.active_since is not None:
            self.elapsed += max(0.0, now - self.active_since)
            self.active_since = None


async def approximate_total(tg, entity) -> int | None:
    """Best-effort source size for the `~total`; never fails a sync.

    FloodWait still propagates, so a hot account keeps the exit-5 posture
    instead of syncing on a rate-limited session.
    """
    try:
        return (await tg.get_messages(entity, limit=0)).total
    except FLOOD_ERRORS:
        raise
    except (telethon_errors.RPCError, AttributeError, ValueError):
        return None


def transfer_of(progress, message, direction: str):
    """None-safe transfer callback, so the reupload legs stay unconditional."""
    if progress is None:
        return None
    return progress.transfer(media_label(message), direction)


def media_label(message) -> str:
    """Best-effort human name for the file a reupload is moving."""
    name = getattr(getattr(message, "file", None), "name", None)
    if isinstance(name, str) and name:
        return name
    return f"message-{getattr(message, 'id', '?')}"


def comments_unstarted(clone_state) -> bool:
    """Warn while the clone's discussion group holds only anchors.

    Telegram auto-forwards every channel post into the linked group, and those
    anchors are what comments hang from. Until the comments leg copies
    anything, the destination group is a bare anchor list that reads as a
    pointless duplicate of the channel — a live clone was reported as
    "duplicated posts" in exactly this state. Nothing is wrong with the copy;
    the missing half is what makes the present half look wrong, so say it out
    loud instead of leaving the operator to infer it from `discussion_cursor`.

    Returns whether the warning was written, so a single run does not repeat
    it. Informative stderr only, never contract data.
    """
    if clone_state.comments != Comments.ENABLED:
        return False
    if clone_state.cursor == 0 or clone_state.discussion_cursor != 0:
        return False
    note(
        "warning: clone comments not started; the destination discussion group "
        "holds only Telegram's post anchors and reads as a duplicate of the "
        "channel until a further sync copies the comments"
    )
    return True


class SyncProgress:
    """Counts copied messages and renders the sync's current activity."""

    def __init__(
        self,
        source_id: int,
        *,
        total: int | None = None,
        copied: int = 0,
        write: Callable[[str], None] = note,
        interval_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._source_id = source_id
        self._total = total
        self._copied = copied
        self._write = write
        self._interval_s = interval_s
        self._clock = clock
        self._total_resolved = total is not None
        self._known: dict[int, int | None] = {}
        self._stages: dict[tuple[str, str | None], _StageState] = {}
        self._active_stage: _StageState | None = None

    def _now(self) -> float:
        return self._clock() if self._clock is not None else monotonic()

    def _interval(self) -> float:
        return (
            PROGRESS_INTERVAL_S
            if self._interval_s is None
            else max(0.0, self._interval_s)
        )

    async def resolve_total(self, tg, entity) -> None:
        """Fetch `~total` once per entity, lazily, on the first batch reported.

        A sync with nothing to copy spends no RPC on a cosmetic number — the
        idle keep-up-to-date call stays as cheap as it was. Per
        *entity*, not per phase: the interleave re-enters each leg once per window,
        and re-asking would put one extra GetHistory-family request per
        window on the wire for a number already known — the request family
        an earlier incident was made of.
        """
        if self._total_resolved:
            return
        self._total_resolved = True
        marker = getattr(entity, "id", None)
        key = marker if type(marker) is int else id(entity)
        if key not in self._known:
            self._known[key] = await approximate_total(tg, entity)
        self._total = self._known[key]
        stage = self._active_stage
        if stage is not None and not stage.exact_total:
            stage.total = self._total
            stage.total_resolved = True

    def _prefix(self) -> str:
        total = "?" if self._total is None else self._total
        return f"[sync {self._source_id}] {self._copied}/~{total}"

    def _format_stage(
        self, stage: _StageState, *, status: str | None, now: float
    ) -> str:
        parts = [f"[sync {self._source_id}] {stage.label}"]
        if status is not None:
            parts.append(status)
        if stage.exact_total and stage.total is not None:
            if stage.total == 0:
                parts.append("0/0")
            elif stage.processed <= stage.total:
                pct = _format_percent(
                    stage.processed, stage.total, finished=stage.finished
                )
                parts.append(f"{stage.processed}/{stage.total} ({pct})")
            else:
                parts.append(f"{stage.processed}/{stage.total}")
        elif stage.has_honest_total and stage.total is not None:
            pct = _format_percent(stage.processed, stage.total, finished=stage.finished)
            parts.append(f"{stage.processed}/~{stage.total} ({pct})")
        else:
            parts.append(f"{stage.processed} {stage.unit}")
        parts.append(f"{stage.done_label}={stage.copied} skipped={stage.skipped}")
        elapsed = stage.active_elapsed(now)
        if stage.processed > 0 and elapsed > 0:
            parts.append(f"{stage.processed / elapsed:.2f} {stage.unit}/s")
            if (
                stage.allow_eta
                and stage.has_honest_total
                and stage.total is not None
                and not stage.finished
                and stage.processed < stage.total
            ):
                eta_s = elapsed * (stage.total - stage.processed) / stage.processed
                parts.append(f"ETA {_format_duration(eta_s)}")
        line = " · ".join(parts)
        if listener := stage_listener.get():
            listener(line)
        return line

    def _maybe_emit(self, stage: _StageState) -> None:
        if stage.finished:
            return
        if stage.has_honest_total and stage.processed == stage.total:
            return
        now = self._now()
        if (
            stage.last_emitted is not None
            and now - stage.last_emitted < self._interval()
        ):
            return
        stage.last_emitted = now
        self._write(self._format_stage(stage, status=None, now=now))

    def begin_stage(
        self,
        name: str,
        *,
        scope: str | None = None,
        copied: int = 0,
        start_cursor: int = 0,
        total: int | None = None,
        exact_total: bool = False,
        allow_eta: bool = True,
    ) -> _StageState:
        """Start or resume a stage timer and sync the leg's counters."""
        now = self._now()
        key = (name, scope)
        if (
            self._active_stage is not None
            and (self._active_stage.name, self._active_stage.scope) != key
        ):
            self._active_stage.pause(now)
        existing = self._stages.get(key)
        if exact_total or existing is None or existing.finished:
            unit = "pin" if name == "pins" else "msg"
            done_label = "pinned" if name == "pins" else "copied"
            can_percent = exact_total or start_cursor == 0
            stage = _StageState(
                name=name,
                unit=unit,
                done_label=done_label,
                exact_total=exact_total,
                allow_percent=can_percent,
                allow_eta=can_percent and allow_eta,
                scope=scope,
                total=total,
                total_resolved=total is not None,
            )
            self._stages[key] = stage
        else:
            stage = existing
        stage.enter(now)
        self._active_stage = stage
        if not exact_total:
            self._copied = copied
            self._total = stage.total
            self._total_resolved = stage.total_resolved
        return stage

    def pause_stage(self, name: str, *, scope: str | None = None) -> None:
        """Pause a stage timer without emitting a terminal line."""
        stage = self._stages.get((name, scope))
        if stage is not None:
            stage.pause(self._now())
            if self._active_stage is stage:
                self._active_stage = None

    def skip(
        self,
        count: int = 1,
        *,
        stage_name: str | None = None,
        scope: str | None = None,
    ) -> None:
        """Record skipped source items (service, anchors, unsupported) on a stage."""
        if count <= 0:
            return
        stage = (
            self._active_stage
            if stage_name is None
            else self._stages.get((stage_name, scope))
        )
        if stage is None:
            return
        stage.skipped += count
        self._maybe_emit(stage)

    def step(
        self,
        *,
        copied: int = 0,
        skipped: int = 0,
        stage_name: str | None = None,
        scope: str | None = None,
    ) -> None:
        """Advance a non-batch stage such as pins and emit if the interval elapsed."""
        stage = (
            self._active_stage
            if stage_name is None
            else self._stages.get((stage_name, scope))
        )
        if stage is None:
            return
        stage.copied += copied
        stage.skipped += skipped
        self._maybe_emit(stage)

    def finish_stage(
        self,
        name: str,
        status: str = "done",
        *,
        scope: str | None = None,
    ) -> None:
        """Close a stage and emit its single terminal progress line."""
        stage = self._stages.get((name, scope))
        if stage is None or stage.finished:
            return
        now = self._now()
        stage.pause(now)
        stage.finished = True
        stage.last_emitted = now
        self._write(self._format_stage(stage, status=status, now=now))
        if self._active_stage is stage:
            self._active_stage = None

    def finish_active(self, status: str = "paused") -> None:
        """Close whichever stage is currently active, if any."""
        stage = self._active_stage
        if stage is not None and not stage.finished:
            self.finish_stage(stage.name, status, scope=stage.scope)

    def report_stage_outcome(
        self,
        name: str,
        status: str,
        *,
        scope: str | None = None,
        exact_total: bool = False,
        total: int | None = None,
    ) -> None:
        """Emit a single terminal line for a stage that had no writes to loop over."""
        self.begin_stage(
            name,
            scope=scope,
            total=total,
            exact_total=exact_total,
            allow_eta=False,
        )
        self.finish_stage(name, status, scope=scope)

    def batch(self, count: int, transport: str) -> None:
        """Report a finished batch and the transport it went out through."""
        self._copied += count
        stage = self._active_stage
        if stage is None or stage.exact_total:
            self._write(f"{self._prefix()} · {transport}")
            return
        stage.copied += count
        if not stage.legacy_emitted:
            stage.legacy_emitted = True
            self._write(f"{self._prefix()} · {transport}")
        self._maybe_emit(stage)

    def phase(self, name: str, *, copied: int = 0) -> None:
        """Start a new leg: announce it, and restart both counters for it.

        The counters are per leg, not per run (#174). Carrying the posts
        count into the comments phase printed `998/~997` — more copied than
        there is work — because the copied side counted every mapped message
        while the total came from the channel the posts leg reads. Each leg
        now counts what *it* has copied against what *its* source holds, and
        the total re-resolves against that leg's own entity.
        """
        if self._active_stage is not None:
            self._active_stage.pause(self._now())
            self._active_stage = None
        self._copied = copied
        self._total = None
        self._total_resolved = False
        self._write(f"{self._prefix()} · {name}")

    def transfer(self, filename: str, direction: str) -> Callable[..., None]:
        """Return a byte-progress callback throttled to one line per ~5 MB."""
        filename = sanitize(filename)
        reported = 0

        def report(current: int, total: int | None) -> None:
            nonlocal reported
            complete = isinstance(total, int) and total > 0 and current >= total
            if not complete and current - reported < PROGRESS_EVERY_BYTES:
                return
            reported = current
            done = f"{current / MEGABYTE:.1f}"
            if isinstance(total, int) and total > 0:
                percent = int(current * 100 / total)
                measure = f"{done}/{total / MEGABYTE:.1f} MB ({percent}%)"
            else:
                measure = f"{done} MB"
            self._write(
                f"{self._prefix()} · reupload · {filename} · {direction} {measure}"
            )

        return report
