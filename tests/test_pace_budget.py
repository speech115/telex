"""Persistent shared sliding-window budget tests for `tgcli.pace` and clone forwards."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import subprocess
import sys
import time

import pytest
from telethon.tl import types

from tests.conftest import make_session_fake
from tests.fakes.clone import SAMPLE, CloneSyncClient, message, seed_clone
from tgcli import pace
from tgcli.cli import main
from tgcli.clone import send as clone_send
from tgcli.errors import ConfigError


class SharedClock:
    """Fake wall and monotonic clock shared across multiple Pace instances."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_forward_pace(
    clock: SharedClock,
    *,
    account_alias: str | None = "main",
    bucket: str | None = "forward",
    hourly_budget: int = 100,
    interval: float = 0.5,
    free: int = 5,
    per_item_interval: float = 0.0,
) -> pace.Pace:
    return pace.Pace(
        interval,
        free=free,
        min_interval=0.3,
        max_interval=15.0,
        per_item_interval=per_item_interval,
        hourly_budget=hourly_budget,
        bucket=bucket,
        account_alias=account_alias,
        sleep=clock.sleep,
        clock=clock.clock,
    )


def test_clone_sync_preserves_forward_hourly_budget_across_runs(
    tmp_path, monkeypatch, pace_clock
):
    cfg = tmp_path / "config.toml"
    cfg.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(pace, "FORWARD_HOURLY_BUDGET", 5)

    seed_clone()
    posts = [message(i, message=f"post {i}") for i in range(2, 6)]
    client = CloneSyncClient(posts)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert pace_clock.sleeps == []
    assert pace.load_budget_entries("main", "forward", now=pace_clock.now) == [(0.0, 4)]

    client.messages.extend(message(i, message=f"post {i}") for i in range(6, 9))
    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert any(wait >= 3590.0 for wait in pace_clock.sleeps)
    assert pace.load_budget_entries("main", "forward", now=pace_clock.now) == [
        (3600.0, 3)
    ]


async def test_shared_budget_slides_across_runs_and_isolates_accounts():
    clock = SharedClock(start=0.0)
    run1 = _make_forward_pace(clock, account_alias="main", hourly_budget=100)
    await run1.wait(weight=40)
    clock.now = 100.0
    await run1.wait(weight=60)

    other_account = _make_forward_pace(clock, account_alias="alt", hourly_budget=100)
    await other_account.wait(weight=100)
    assert clock.sleeps == []

    clock.now = 200.0
    run2 = _make_forward_pace(clock, account_alias="main", hourly_budget=100)
    await run2.wait(weight=30)
    assert clock.sleeps == [3400.0]
    assert clock.now == 3600.0

    run3 = _make_forward_pace(clock, account_alias="main", hourly_budget=100)
    await run3.wait(weight=20)
    assert clock.sleeps == [3400.0, 100.0]
    assert clock.now == 3700.0


async def test_no_lock_held_while_sleeping_for_budget():
    clock = SharedClock(start=0.0)
    run1 = _make_forward_pace(clock, account_alias="main", hourly_budget=100)
    await run1.wait(weight=60)

    lock_free_during_sleep = False
    peer_reserved_during_sleep = False
    lock_path = pace.pace_budget_path("main", "forward").with_suffix(".lock")

    async def inspecting_sleep(seconds: float) -> None:
        nonlocal lock_free_during_sleep, peer_reserved_during_sleep
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_free_during_sleep = True
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        delay = pace.try_reserve_budget(
            "main", "forward", 40, 100, now=clock.now + 10.0
        )
        peer_reserved_during_sleep = delay == 0.0
        await clock.sleep(seconds)

    run2 = pace.Pace(
        0.5,
        free=5,
        hourly_budget=100,
        bucket="forward",
        account_alias="main",
        sleep=inspecting_sleep,
        clock=clock.clock,
    )
    await run2.wait(weight=60)

    assert lock_free_during_sleep is True
    assert peer_reserved_during_sleep is True
    assert clock.sleeps == [3600.0]
    assert pace.load_budget_entries("main", "forward", now=clock.now) == [
        (10.0, 40),
        (3600.0, 60),
    ]


async def test_concurrent_waiters_recheck_after_wakeup_without_overcommit():
    now = [0.0]
    sleeps: list[tuple[str, float]] = []

    def make_sleeper(label: str):
        async def sleep(seconds: float) -> None:
            sleeps.append((label, seconds))
            await asyncio.sleep(0)
            now[0] = max(now[0], now[0] + seconds)

        return sleep

    seed = pace.Pace(
        0.5,
        free=5,
        hourly_budget=100,
        bucket="forward",
        account_alias="main",
        sleep=make_sleeper("seed"),
        clock=lambda: now[0],
    )
    await seed.wait(weight=100)

    waiter_a = pace.Pace(
        0.5,
        free=5,
        hourly_budget=100,
        bucket="forward",
        account_alias="main",
        sleep=make_sleeper("a"),
        clock=lambda: now[0],
    )
    waiter_b = pace.Pace(
        0.5,
        free=5,
        hourly_budget=100,
        bucket="forward",
        account_alias="main",
        sleep=make_sleeper("b"),
        clock=lambda: now[0],
    )

    await asyncio.gather(waiter_a.wait(weight=60), waiter_b.wait(weight=60))

    entries = pace.load_budget_entries("main", "forward", now=now[0])
    assert len(entries) == 1
    assert entries == [(now[0], 60)]
    assert sum(w for _, w in sleeps) >= 7200.0


async def test_cancelled_waiter_does_not_leak_budget():
    clock = SharedClock(start=0.0)
    run1 = _make_forward_pace(clock, account_alias="main", hourly_budget=100)
    await run1.wait(weight=80)

    started = asyncio.Event()

    async def blocking_sleep(_seconds: float) -> None:
        started.set()
        await asyncio.Future()

    run2 = pace.Pace(
        0.5,
        free=5,
        hourly_budget=100,
        bucket="forward",
        account_alias="main",
        sleep=blocking_sleep,
        clock=clock.clock,
    )
    task = asyncio.create_task(run2.wait(weight=50))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert pace.load_budget_entries("main", "forward", now=0.0) == [(0.0, 80)]
    assert pace.try_reserve_budget("main", "forward", 20, 100, now=0.0) == 0.0


def test_multiprocess_concurrent_reservations_preserve_all_updates(tmp_path):
    state_dir = tmp_path / "state"
    env = {**os.environ, "TGCLI_STATE_DIR": str(state_dir)}
    worker_code = (
        "import asyncio\n"
        "from tgcli import pace\n"
        "async def run():\n"
        "    p = pace.Pace(0.0, free=100, hourly_budget=200, "
        "bucket='forward', account_alias='main')\n"
        "    for _ in range(20):\n"
        "        await p.wait(weight=1)\n"
        "asyncio.run(run())\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code], env=env) for _ in range(4)
    ]
    codes = [proc.wait(timeout=30) for proc in procs]
    assert codes == [0, 0, 0, 0]

    budget_file = state_dir / "pace" / "main.forward.budget.json"
    raw = json.loads(budget_file.read_text(encoding="utf-8"))
    assert sum(count for _, count in raw["entries"]) == 80


def test_multiprocess_sliding_window_enforces_shared_cap(tmp_path):
    state_dir = tmp_path / "state"
    env = {**os.environ, "TGCLI_STATE_DIR": str(state_dir)}
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    go_file = out_dir / "go"
    worker_code = (
        "import asyncio, json, sys, time\n"
        "from pathlib import Path\n"
        "from tgcli import pace\n"
        "async def run():\n"
        "    ready_file = Path(sys.argv[1])\n"
        "    go_file = Path(sys.argv[2])\n"
        "    out_file = Path(sys.argv[3])\n"
        "    p = pace.Pace(0.0, free=100, hourly_budget=6, "
        "bucket='forward', account_alias='main', budget_window_s=0.35)\n"
        "    ready_file.write_text('ok')\n"
        "    while not go_file.exists():\n"
        "        await asyncio.sleep(0.005)\n"
        "    stamps = []\n"
        "    for _ in range(2):\n"
        "        await p.wait(weight=2)\n"
        "        stamps.append(time.time())\n"
        "    out_file.write_text(json.dumps(stamps))\n"
        "asyncio.run(run())\n"
    )
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                worker_code,
                str(out_dir / f"ready-{i}"),
                str(go_file),
                str(out_dir / f"w{i}.json"),
            ],
            env=env,
        )
        for i in range(4)
    ]
    try:
        deadline = time.monotonic() + 15.0
        while not all((out_dir / f"ready-{i}").exists() for i in range(4)):
            assert time.monotonic() < deadline, "workers failed to reach barrier"
            time.sleep(0.01)
        go_file.write_text("go")
        codes = [proc.wait(timeout=15) for proc in procs]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert codes == [0, 0, 0, 0]

    all_stamps = sorted(
        stamp
        for i in range(4)
        for stamp in json.loads((out_dir / f"w{i}.json").read_text())
    )
    assert len(all_stamps) == 8
    assert all_stamps[-1] - all_stamps[0] >= 0.60
    for idx, stamp in enumerate(all_stamps):
        in_window = sum(2 for other in all_stamps[idx:] if other - stamp < 0.28)
        assert in_window <= 6


@pytest.mark.parametrize(
    "payload",
    [
        "not-json{",
        "[]",
        json.dumps({"version": 1, "entries": "bad"}),
        json.dumps(
            {
                "version": 1,
                "entries": [
                    ["bad", 5],
                    [True, 5],
                    [10.0, True],
                    [10.0, 0],
                    [-1.0, 5],
                    [1e12, 999],
                ],
            }
        ),
    ],
)
async def test_corrupt_budget_refuses_to_discard_account_history(payload):
    path = pace.pace_budget_path("main", "forward")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")

    clock = SharedClock(start=100.0)
    spacing = _make_forward_pace(clock, account_alias="main", hourly_budget=10)
    with pytest.raises(ConfigError, match="forwarding budget"):
        await spacing.wait(weight=5)
    assert path.read_text() == payload


async def test_oversized_batch_and_noop_sleep_do_not_deadlock():
    clock = SharedClock(start=0.0)
    spacing = _make_forward_pace(clock, account_alias="main", hourly_budget=50)
    await spacing.wait(weight=80)
    assert clock.sleeps == []
    await spacing.wait(weight=80)
    assert clock.sleeps == [3600.0]

    recorded: list[float] = []

    async def no_wait(seconds: float) -> None:
        recorded.append(seconds)

    noop_pace = pace.Pace(
        0.0,
        free=100,
        hourly_budget=10,
        bucket="forward",
        account_alias="bench",
        sleep=no_wait,
    )
    await noop_pace.wait(weight=10)
    with pytest.raises(ConfigError, match="clock"):
        await noop_pace.wait(weight=10)
    assert len(recorded) == 1
    assert recorded[0] >= 3590.0


async def test_budget_file_permissions_safety_limits_and_isolation(
    wide_umask, pace_clock
):
    assert pace.FORWARD_HOURLY_BUDGET == 2400
    runs = clone_send.RunPace(account_alias="main")
    assert runs.forward.interval == pace.SEND_INTERVAL_S
    runs.forward.backoff(999.0)
    assert runs.forward.interval == pace.SEND_MAX_INTERVAL_S

    fresh = clone_send.RunPace(account_alias="quota")
    await fresh.forward.wait(weight=pace.FORWARD_HOURLY_BUDGET)
    assert pace_clock.sleeps == []
    await fresh.forward.wait(weight=1)
    assert pace_clock.sleeps[-1] >= 3590.0

    budget_file = pace.pace_budget_path("quota", "forward")
    lock_file = budget_file.with_suffix(".lock")
    assert (budget_file.parent.stat().st_mode & 0o777) == 0o700
    assert (budget_file.stat().st_mode & 0o777) == 0o600
    assert (lock_file.stat().st_mode & 0o777) == 0o600

    anon = clone_send.RunPace(account_alias=None)
    await anon.forward.wait(weight=10)
    assert sorted(p.name for p in budget_file.parent.iterdir()) == [
        "main.json",
        "quota.forward.budget.json",
        "quota.forward.budget.lock",
    ]


async def test_persistent_budget_coalesces_interval_and_budget_sleep():
    clock = SharedClock(start=0.0)
    spacing = _make_forward_pace(
        clock,
        account_alias="main",
        hourly_budget=100,
        free=0,
        per_item_interval=0.1,
    )
    await spacing.wait(weight=60)
    await spacing.wait(weight=40)
    assert clock.sleeps == [6.0]

    await spacing.wait(weight=50)
    assert clock.sleeps == [6.0, 3594.0]
    assert clock.now == 3600.0


async def test_cross_test_isolation_starts_with_empty_budget():
    assert pace.load_budget_entries("main", "forward", now=0.0) == []


def test_clone_budget_stops_at_runtime_without_skipping_the_pending_post(
    config_env, monkeypatch, pace_clock, run_json
):
    monkeypatch.setattr(pace, "FORWARD_HOURLY_BUDGET", 1)
    from tgcli import safety
    from tgcli.clone import state

    clone = seed_clone()
    client = CloneSyncClient([message(2)])
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--max-runtime", "10", "--json"]
    assert run_json(args)["sync"]["cursor"] == 2
    client.messages.extend(
        [
            message(3),
            message(
                4,
                media=types.MessageMediaPhoto(
                    photo=types.PhotoEmpty(id=4), ttl_seconds=10
                ),
            ),
        ]
    )
    stopped = run_json(args)
    assert stopped["remaining"]
    assert stopped["sync"]["cursor"] == 2
    assert not state.load(clone.clone_id).send_intents
    assert [
        json.loads(line)["source_message_ids"]
        for line in safety.audit_path().read_text().splitlines()
        if json.loads(line)["action"] == "clone-sync-forward"
    ] == [[2]]
    assert not pace_clock.sleeps
    pace_clock.now += 3601
    assert run_json(args)["sync"]["cursor"] == 4


async def test_short_budget_wait_rejects_stopped_clock():
    waits = []

    async def no_wait(seconds):
        waits.append(seconds)
        assert len(waits) == 1

    spacing = pace.Pace(
        0,
        hourly_budget=1,
        bucket="forward",
        account_alias="frozen",
        sleep=no_wait,
        clock=lambda: 0.0,
        budget_window_s=0.25,
    )
    await spacing.wait()
    with pytest.raises(ConfigError, match="clock"):
        await spacing.wait()
