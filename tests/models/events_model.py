"""Exhaustive BFS explicit-state model for MCP webhook subscription lifecycle.

Models concurrent ``subscribe`` (with async webhook verification), ``sweep_once``
deliveries, and ``unsubscribe`` interleavings over one subscription slot,
checking three invariants across every reachable interleaving:

- ``CursorNeverRegresses``: persisted ``cursor_seq`` is monotonically non-decreasing.
- ``NoDeliveryAfterUnsubscribe``: once ``unsubscribe`` completes, no further
  deliveries occur until a new ``subscribe`` succeeds.
- ``DeadLettersNeverLost``: a dead letter recorded by ``sweep_once`` during an
  in-flight ``subscribe`` refresh is not wiped when ``subscribe`` commits.

Each bug toggle reproduces a real historical defect before trusting a pass.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from tests.models.concurrency_models import ModelResult, check_bfs


@dataclass(frozen=True)
class WebhookState:
    sub_exists: bool = True
    sub_gen: int = 1
    cursor: int = 0
    dead_letters: int = 0
    sub_pc: str = "idle"
    sub_snap_cursor: int = 0
    sub_snap_dl: int = 0
    sweep_pc: str = "idle"
    sweep_gen: int = 0
    sweep_delivered_unsub: bool = False
    cursor_regressed: bool = False
    dl_lost: bool = False
    unsub_done: bool = False


def verify_webhook_lifecycle(
    *,
    bug_stale_subscribe_commit: bool = False,
    bug_no_active_check_in_sweep: bool = False,
) -> ModelResult:
    """Exhaustively check subscribe refresh, sweep, and unsubscribe interleavings."""

    def step(s: WebhookState) -> Iterable[tuple[str, WebhookState]]:
        if s.sub_pc == "idle":
            yield (
                "subscribe:snapshot",
                replace(
                    s,
                    sub_pc="verifying",
                    sub_snap_cursor=s.cursor,
                    sub_snap_dl=s.dead_letters,
                ),
            )
        elif s.sub_pc == "verifying":
            if bug_stale_subscribe_commit:
                new_cursor = s.sub_snap_cursor
                new_dl = s.sub_snap_dl
            elif s.sub_exists:
                new_cursor = max(s.sub_snap_cursor, s.cursor)
                new_dl = max(s.sub_snap_dl, s.dead_letters)
            else:
                new_cursor = max(s.sub_snap_cursor, s.cursor)
                new_dl = 0
            yield (
                "subscribe:commit",
                replace(
                    s,
                    sub_exists=True,
                    sub_gen=s.sub_gen + 1,
                    cursor=new_cursor,
                    dead_letters=new_dl,
                    sub_pc="done",
                    unsub_done=False,
                    cursor_regressed=s.cursor_regressed or (new_cursor < s.cursor),
                    dl_lost=s.dl_lost or (s.sub_exists and new_dl < s.dead_letters),
                ),
            )

        if s.sub_exists and not s.unsub_done:
            yield (
                "unsubscribe",
                replace(s, sub_exists=False, unsub_done=True),
            )

        if s.sweep_pc == "idle" and s.sub_exists:
            yield ("sweep:list", replace(s, sweep_pc="deliver1", sweep_gen=s.sub_gen))
        elif s.sweep_pc in ("deliver1", "deliver2"):
            next_pc = "deliver2" if s.sweep_pc == "deliver1" else "done"
            still_active = s.sub_exists and s.sweep_gen == s.sub_gen
            if not bug_no_active_check_in_sweep and not still_active:
                yield (
                    f"sweep:{s.sweep_pc}:abort_inactive",
                    replace(s, sweep_pc="done"),
                )
            else:
                delivered_after_unsub = s.sweep_delivered_unsub or (
                    s.unsub_done and not s.sub_exists
                )
                yield (
                    f"sweep:{s.sweep_pc}:ok",
                    replace(
                        s,
                        cursor=s.cursor + 1,
                        sweep_pc=next_pc,
                        sweep_delivered_unsub=delivered_after_unsub,
                    ),
                )
                yield (
                    f"sweep:{s.sweep_pc}:dlq",
                    replace(
                        s,
                        cursor=s.cursor + 1,
                        dead_letters=s.dead_letters + 1,
                        sweep_pc=next_pc,
                        sweep_delivered_unsub=delivered_after_unsub,
                    ),
                )

    invariants = [
        ("CursorNeverRegresses", lambda s: not s.cursor_regressed),
        ("NoDeliveryAfterUnsubscribe", lambda s: not s.sweep_delivered_unsub),
        ("DeadLettersNeverLost", lambda s: not s.dl_lost),
    ]
    return check_bfs(WebhookState(), step, invariants)
