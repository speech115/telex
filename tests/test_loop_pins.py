"""Pins for `loop.run`: results, errors, context, and cancellation on a shared loop."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import threading
import warnings

import pytest

from tgcli import loop

VAR: contextvars.ContextVar[str] = contextvars.ContextVar("pin_var", default="unset")


@pytest.fixture
def shared():
    event_loop = asyncio.new_event_loop()
    thread = threading.Thread(target=event_loop.run_forever, daemon=True)
    thread.start()
    try:
        with loop.running_on(event_loop):
            yield event_loop
    finally:
        event_loop.call_soon_threadsafe(event_loop.stop)
        thread.join(5)
        event_loop.close()


async def _value(value):
    return value


async def _fail():
    raise ValueError("boom")


def test_without_a_shared_loop_each_run_gets_a_fresh_loop():
    async def which():
        return asyncio.get_running_loop()

    assert loop._loop is None
    assert loop.run(which()) is not loop.run(which())


def test_running_on_restores_the_previous_loop():
    first, second = asyncio.new_event_loop(), asyncio.new_event_loop()
    try:
        with loop.running_on(first):
            with loop.running_on(second):
                assert loop._loop is second
            assert loop._loop is first
        assert loop._loop is None
    finally:
        first.close()
        second.close()


def test_shared_loop_returns_results_and_raises_errors(shared):
    async def where():
        return asyncio.get_running_loop()

    assert loop.run(where()) is shared
    assert loop.run(_value(5)) == 5
    with pytest.raises(ValueError, match="boom"):
        loop.run(_fail())
    with loop.cancellable():
        assert loop.run(_value(6)) == 6
        with pytest.raises(ValueError, match="boom"):
            loop.run(_fail())


def test_shared_loop_sees_the_callers_context(shared):
    async def read():
        return VAR.get()

    token = VAR.set("caller")
    try:
        assert loop.run(read()) == "caller"
    finally:
        VAR.reset(token)


def test_a_task_that_cancels_itself_raises_cancelled_error(shared):
    async def self_cancel():
        raise asyncio.CancelledError

    with pytest.raises(concurrent.futures.CancelledError):
        loop.run(self_cancel())
    with loop.cancellable(), pytest.raises(concurrent.futures.CancelledError):
        loop.run(self_cancel())


def test_a_cancelled_token_refuses_new_steps_without_warnings(shared):
    with loop.cancellable() as token:
        token.cancel()
        assert token.cancelled
        coro = _value(1)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with pytest.raises(KeyboardInterrupt):
                loop.run(coro)
        assert coro.cr_frame is None


def test_token_bind_refuses_after_cancel():
    token = loop.CancelToken()
    fut: concurrent.futures.Future[int] = concurrent.futures.Future()
    assert token.bind(fut)
    token.clear(concurrent.futures.Future())
    token.cancel()
    assert fut.cancelled()
    late: concurrent.futures.Future[int] = concurrent.futures.Future()
    assert not token.bind(late)
    assert late.cancelled()


def test_cancelling_a_running_step_returns_once_its_task_is_done(shared):
    tasks: list[asyncio.Task] = []
    started = threading.Event()

    async def slow():
        tasks.append(asyncio.current_task())
        started.set()
        await asyncio.sleep(30)

    with loop.cancellable() as token:
        threading.Timer(0.0, lambda: started.wait(5) and token.cancel()).start()
        with pytest.raises(KeyboardInterrupt):
            loop.run(slow())
        assert tasks[0].done() and tasks[0].cancelled()
        assert token._future is None


def test_an_interrupt_in_the_caller_cancels_its_task_before_returning(
    shared, monkeypatch
):
    tasks: list[asyncio.Task] = []
    started = threading.Event()

    async def slow():
        tasks.append(asyncio.current_task())
        started.set()
        await asyncio.sleep(30)

    original = concurrent.futures.Future
    interrupts = [KeyboardInterrupt()]

    class Interrupting(original):
        def result(self, timeout=None):
            if interrupts:
                started.wait(5)
                raise interrupts.pop()
            return super().result(timeout)

    monkeypatch.setattr(concurrent.futures, "Future", Interrupting)
    with pytest.raises(KeyboardInterrupt):
        loop.run(slow())
    assert tasks[0].done() and tasks[0].cancelled()


def test_a_step_cancelled_before_it_starts_never_runs(shared):
    ran: list[bool] = []
    gate = threading.Event()
    shared.call_soon_threadsafe(gate.wait, 5)

    async def body():
        ran.append(True)

    with loop.cancellable() as token:
        threading.Timer(0.05, lambda: (token.cancel(), gate.set())).start()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with pytest.raises(KeyboardInterrupt):
                loop.run(body())
    assert ran == []


async def _slow_with_cleanup(started: threading.Event, cleaned: list[str]):
    try:
        started.set()
        await asyncio.sleep(30)
    finally:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cleaned.append("done")


def test_a_token_cancel_lets_the_tasks_finally_finish_its_awaits(shared):
    started = threading.Event()
    cleaned: list[str] = []
    with loop.cancellable() as token:
        threading.Timer(0.0, lambda: started.wait(5) and token.cancel()).start()
        with pytest.raises(KeyboardInterrupt):
            loop.run(_slow_with_cleanup(started, cleaned))
    assert cleaned == ["done"]


def test_a_caller_interrupt_lets_the_tasks_finally_finish_its_awaits(
    shared, monkeypatch
):
    started = threading.Event()
    cleaned: list[str] = []
    original = concurrent.futures.Future
    interrupts = [KeyboardInterrupt()]

    class Interrupting(original):
        def result(self, timeout=None):
            if interrupts:
                started.wait(5)
                raise interrupts.pop()
            return super().result(timeout)

    monkeypatch.setattr(concurrent.futures, "Future", Interrupting)
    with pytest.raises(KeyboardInterrupt):
        loop.run(_slow_with_cleanup(started, cleaned))
    assert cleaned == ["done"]


@pytest.mark.parametrize("mode", ["shared", "oneshot"])
def test_cancelled_task_ignoring_cancel_returns_within_drain_timeout(
    request, monkeypatch, capsys, mode
):
    import time

    from tgcli import deadline
    from tgcli.errors import CommandTimeoutError

    if mode == "shared":
        request.getfixturevalue("shared")
    monkeypatch.setattr(loop, "DRAIN_TIMEOUT", 0.05)
    monkeypatch.setattr(deadline, "DRAIN_TIMEOUT", 0.05)
    monkeypatch.setattr(deadline, "GRACE", 0.01)
    release = threading.Event()

    async def stubborn():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            while not release.is_set():
                await asyncio.sleep(0.01)

    try:
        t0 = time.monotonic()
        with pytest.raises(CommandTimeoutError):
            deadline.run(stubborn(), 0.02)
        assert time.monotonic() - t0 < 1.0
        assert "deadline: cancelled task did not exit" in capsys.readouterr().err

        t1 = time.monotonic()
        with pytest.raises(TimeoutError):
            loop.run(stubborn(), timeout=0.02)
        assert time.monotonic() - t1 < 1.0
        assert "loop: cancelled task did not exit" in capsys.readouterr().err
    finally:
        release.set()
        time.sleep(0.03)
