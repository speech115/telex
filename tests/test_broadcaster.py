"""Tests for zero-poll Broadcaster across news.since(), events.Events.run(), Log.keep(), and history.Lane.turn()."""

import asyncio
import time

from conftest import Fake

from telex import events, history, news


async def test_broadcaster_zero_idle_wakeups_and_instant_notify(monkeypatch):
    a = Fake()
    a.log.begun = 0
    sleeps = []
    real_sleep = asyncio.sleep

    async def spy_sleep(sec, *args, **kwargs):
        sleeps.append(sec)
        return await real_sleep(sec, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", spy_sleep)

    async def producer():
        await real_sleep(0.05)
        a.log.add([{"chat_id": 101, "id": 1, "from_id": 101, "text": "ping", "date": "2026-12-01T00:00:00+00:00"}], live=True)

    t0 = time.perf_counter()
    prod = asyncio.create_task(producer())
    _, told, _ = await news.since([a], {"main": 0}, wait=2.0, settle=0.01, limit=10)
    elapsed = time.perf_counter() - t0
    await prod
    assert len(told) == 1
    assert elapsed < 0.35
    assert not any(s == news.STEP for s in sleeps), f"Polled with STEP sleeps: {sleeps}"

    # Broadcaster cancellation safety under many waiters
    b = a.log.changed
    waiters = [asyncio.create_task(b.wait(b.gen, timeout=5.0)) for _ in range(50)]
    await real_sleep(0)
    for w in waiters[:25]:
        w.cancel()
    b.notify()
    await asyncio.gather(*waiters, return_exceptions=True)
    assert b._waiting == 0


async def test_events_run_and_history_turn_wake_immediately_without_polling(tmp_path, monkeypatch):
    a = Fake()
    a.log.begun = 0
    owner = type("O", (), {"db": {"access": {"k": {"client_id": "c", "expires_at": time.time() + 999}}, "refresh": {}}})()
    ev = events.Events([a], owner, tmp_path, lambda acc, r: {"chat_id": r["chat_id"], "message_id": r["id"], "date": r["date"]})
    ev.subs["s1"] = {
        "client": "c", "url": "https://example.com/hook", "keys": [], "wish": {},
        "chat": 0, "at": {"main": 0}, "until": time.time() + 999,
    }
    delivered = asyncio.Event()

    async def fake_deliver(_id, _e):
        delivered.set()
        return True

    monkeypatch.setattr(ev, "deliver", fake_deliver)
    runner = asyncio.create_task(ev.run())
    try:
        await asyncio.sleep(0.05)
        t0 = time.perf_counter()
        a.log.add([{"chat_id": 101, "id": 1, "from_id": 101, "text": "hi", "date": "2026-12-01T00:00:00+00:00"}], live=True)
        await asyncio.wait_for(delivered.wait(), timeout=0.5)
        assert time.perf_counter() - t0 < 0.4
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    # history.Lane.turn() wakes immediately when Account finishes busy work instead of waiting for a fixed poll
    class OnlineFake(Fake):
        online = True

    oa = OnlineFake()
    oa.busy = 1
    oa.quiet = time.monotonic() - 10.0
    lane = history.Lane(oa, {"keep": ["people"], "skip": [], "pace": 0.01})
    turn_task = asyncio.create_task(lane.turn())
    await asyncio.sleep(0.02)
    assert not turn_task.done()
    t1 = time.perf_counter()
    oa.busy = 0
    oa._activity.notify()
    await asyncio.wait_for(turn_task, timeout=0.4)
    assert time.perf_counter() - t1 < 0.2
