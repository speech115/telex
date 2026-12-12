"""Where a synchronous command step runs its coroutine.

A `tg` process runs each one with `asyncio.run`: a fresh loop per step. `tg-serve`
keeps one Telegram client connected across many commands, and a Telethon client
belongs to the loop it connected on, so the server points `run` at its own
long-lived loop instead.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import threading
from collections.abc import Coroutine, Generator
from typing import Any

from tgcli import output

DRAIN_TIMEOUT = 5.0

_loop: asyncio.AbstractEventLoop | None = None


class CancelToken:
    """Thread-safe cancellation handle for one invocation on the shared loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._future: concurrent.futures.Future[Any] | None = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def bind(self, future: concurrent.futures.Future[Any]) -> bool:
        with self._lock:
            if self._cancelled:
                future.cancel()
                return False
            self._future = future
            return True

    def clear(self, future: concurrent.futures.Future[Any]) -> None:
        with self._lock:
            if self._future is future:
                self._future = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            future = self._future
        if future is not None:
            future.cancel()


_cancel_var: contextvars.ContextVar[CancelToken | None] = contextvars.ContextVar(
    "tgcli_loop_cancel", default=None
)


@contextlib.contextmanager
def cancellable() -> Generator[CancelToken]:
    """Bind a per-request CancelToken to the current context."""
    token = CancelToken()
    reset = _cancel_var.set(token)
    try:
        yield token
    finally:
        _cancel_var.reset(reset)


def _settle[T](future: concurrent.futures.Future[T], task: asyncio.Task[T]) -> None:
    if future.done():
        return
    if task.cancelled():
        future.cancel()
    elif (exc := task.exception()) is not None:
        future.set_exception(exc)
    else:
        future.set_result(task.result())


def _propagate_cancel(
    loop: asyncio.AbstractEventLoop,
    task: asyncio.Task[Any],
    future: concurrent.futures.Future[Any],
) -> None:
    if future.cancelled() and not task.done() and not loop.is_closed():
        loop.call_soon_threadsafe(task.cancel)


def _start[T](
    loop: asyncio.AbstractEventLoop,
    coro: Coroutine[Any, Any, T],
    ctx: contextvars.Context,
    future: concurrent.futures.Future[T],
    started: list[asyncio.Task[T]],
) -> None:
    if future.cancelled():
        coro.close()
        return
    task = loop.create_task(coro, context=ctx)
    started.append(task)
    task.add_done_callback(functools.partial(_settle, future))
    future.add_done_callback(functools.partial(_propagate_cancel, loop, task))


async def _drain(started: list[asyncio.Task[Any]]) -> bool:
    if not started:
        return True
    _, pending = await asyncio.wait(started, timeout=DRAIN_TIMEOUT)
    return not pending


def abandon(task: Any) -> None:
    """Suppress pending-task destroy warnings for a task that ignored cancel."""
    task._log_destroy_pending = False


def _cancel_remaining(ev_loop: asyncio.AbstractEventLoop) -> None:
    pending = [
        t
        for t in asyncio.all_tasks(ev_loop)
        if not t.done() and getattr(t, "_log_destroy_pending", True)
    ]
    if not pending:
        return
    for t in pending:
        t.cancel()
    _, still = ev_loop.run_until_complete(asyncio.wait(pending, timeout=DRAIN_TIMEOUT))
    for t in still:
        abandon(t)


def _run_oneshot[T](coro: Coroutine[Any, Any, T], timeout: float | None) -> T:
    ev_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(ev_loop)
    try:
        task = ev_loop.create_task(coro)
        if timeout is None:
            return ev_loop.run_until_complete(task)
        done, _ = ev_loop.run_until_complete(asyncio.wait({task}, timeout=timeout))
        if done:
            return task.result()
        task.cancel()
        _, still = ev_loop.run_until_complete(
            asyncio.wait({task}, timeout=DRAIN_TIMEOUT)
        )
        if still:
            abandon(task)
            output.note(f"loop: cancelled task did not exit within {DRAIN_TIMEOUT:g}s")
        raise TimeoutError
    finally:
        try:
            _cancel_remaining(ev_loop)
            with contextlib.suppress(TimeoutError):
                ev_loop.run_until_complete(
                    asyncio.wait_for(
                        ev_loop.shutdown_asyncgens(), timeout=DRAIN_TIMEOUT
                    )
                )
            with contextlib.suppress(TimeoutError):
                ev_loop.run_until_complete(
                    asyncio.wait_for(
                        ev_loop.shutdown_default_executor(), timeout=DRAIN_TIMEOUT
                    )
                )
        finally:
            asyncio.set_event_loop(None)
            ev_loop.close()


def run[T](coro: Coroutine[Any, Any, T], *, timeout: float | None = None) -> T:
    """Run `coro` to completion and return its result."""
    if _loop is None:
        return _run_oneshot(coro, timeout)
    target_loop = _loop
    token = _cancel_var.get()
    future: concurrent.futures.Future[T] = concurrent.futures.Future()
    started: list[asyncio.Task[T]] = []
    if token is not None and not token.bind(future):
        coro.close()
        raise KeyboardInterrupt
    target_loop.call_soon_threadsafe(
        _start, target_loop, coro, contextvars.copy_context(), future, started
    )
    try:
        return future.result(timeout=timeout)
    except BaseException as exc:
        future.cancel()
        drained = False
        if not target_loop.is_closed():
            drain_fut = asyncio.run_coroutine_threadsafe(_drain(started), target_loop)
            try:
                drained = drain_fut.result(timeout=DRAIN_TIMEOUT + 1.0)
            except (TimeoutError, RuntimeError):
                drain_fut.cancel()
        if not drained and started:
            output.note(f"loop: cancelled task did not exit within {DRAIN_TIMEOUT:g}s")
        interrupted = token is not None and token.cancelled
        if interrupted and isinstance(exc, concurrent.futures.CancelledError):
            raise KeyboardInterrupt from None
        raise
    finally:
        if token is not None:
            token.clear(future)


@contextlib.contextmanager
def running_on(loop: asyncio.AbstractEventLoop) -> Generator[None]:
    """Route every `run` to `loop`, which another thread keeps running."""
    global _loop
    previous, _loop = _loop, loop
    try:
        yield
    finally:
        _loop = previous
