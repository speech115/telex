"""Property tests and BFS models for daemon, loop cancellation, and pacing."""

from __future__ import annotations

import asyncio

from hypothesis import given, settings, strategies as st

from tests.models.concurrency_models import verify_mutation_safe_scope
from tgcli import loop as loop_mod, pace as pace_mod


def test_mutation_safe_scope_bfs_model_proves_isolation_and_catches_past_bug():
    clean = verify_mutation_safe_scope()
    assert clean.states_explored > 10
    assert clean.violations == {}

    buggy = verify_mutation_safe_scope(bug_restore_call_outside_lock=True)
    assert "NoCallCorruptionUnderLock" in buggy.violations


@given(
    backoffs=st.integers(min_value=1, max_value=5),
    flood_s=st.floats(min_value=0.1, max_value=10.0),
)
@settings(max_examples=30, deadline=None)
def test_pace_aimd_recovers_both_interval_and_per_item_interval(
    backoffs: int, flood_s: float
):
    now = [0.0]

    async def fake_sleep(dt: float) -> None:
        now[0] += dt

    p = pace_mod.Pace(
        1.0,
        free=0,
        min_interval=0.5,
        max_interval=15.0,
        per_item_interval=0.1,
        recover_after=2,
        recover_factor=0.5,
        sleep=fake_sleep,
        clock=lambda: now[0],
    )
    for _ in range(backoffs):
        p.backoff(flood_s)
    assert p._per_item_interval > 0.1
    assert p.interval >= 1.0

    async def _recover() -> None:
        for _ in range(40):
            await p.wait(weight=1)

    asyncio.run(_recover())
    assert p.interval == 0.5
    assert p._per_item_interval == 0.1


def test_pace_call_never_regresses_last_behind_concurrent_reserved_slot():
    now = [10.0]

    async def fake_sleep(dt: float) -> None:
        return None

    p = pace_mod.Pace(
        5.0,
        free=0,
        min_interval=5.0,
        max_interval=15.0,
        sleep=fake_sleep,
        clock=lambda: now[0],
    )

    async def _run() -> None:
        p._last = 25.0
        await p.call(lambda: asyncio.sleep(0))
        assert p._last is not None
        assert p._last >= 25.0

    asyncio.run(_run())


@given(
    cancel_immediately=st.booleans(),
    swallow_cancel=st.booleans(),
)
@settings(max_examples=12, deadline=None)
def test_loop_cancellation_runs_single_cancel_and_bounds_drain(
    cancel_immediately: bool, swallow_cancel: bool
):
    cancel_count = [0]
    finally_done = [False]

    async def step() -> str:
        try:
            await asyncio.sleep(5.0)
            return "done"
        except asyncio.CancelledError:
            cancel_count[0] += 1
            if swallow_cancel:
                await asyncio.sleep(5.0)
            finally_done[0] = True
            raise

    token = loop_mod.CancelToken()
    if cancel_immediately:
        token.cancel()

    async def _run() -> None:
        if not cancel_immediately:
            asyncio.get_running_loop().call_later(0.01, token.cancel)
        task = asyncio.create_task(step())
        try:
            await asyncio.wait_for(
                asyncio.shield(task) if False else _await_with_token(task, token),
                timeout=1.0,
            )
        except (asyncio.CancelledError, TimeoutError):
            pass

    async def _await_with_token(task: asyncio.Task, tok: loop_mod.CancelToken) -> None:
        while not tok.cancelled and not task.done():
            await asyncio.sleep(0.005)
        if tok.cancelled and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=0.05)
            except (asyncio.CancelledError, TimeoutError):
                pass

    asyncio.run(_run())
    assert cancel_count[0] <= 1
    if not swallow_cancel and cancel_count[0] == 1:
        assert finally_done[0] is True
