"""Cross-platform Python host implementation for Anomaly's Tear (host protocol v4).

Speaks JSON-lines over TEAR_CHANNEL_FDS (POSIX), TEAR_CHANNEL_ADDR (Windows/TCP),
or stdin/stdout. Zero third-party dependencies beyond Python's standard library.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
import socket
import sys
import traceback
from dataclasses import dataclass, field
from typing import Any

_UNSET = object()


class TearAssertionError(Exception):
    def __init__(
        self,
        name: str,
        message: str,
        *,
        expected: Any = _UNSET,
        observed: Any = _UNSET,
    ):
        super().__init__(f"{name}: {message}")
        self.name = name
        self.msg = message
        self.expected = expected
        self.observed = observed


def assert_that(cond: bool, name: str, message: str = "assertion failed") -> None:
    if not cond:
        raise TearAssertionError(name, message)


def expect_eq(observed: Any, expected: Any, name: str, message: str | None = None) -> None:
    if observed != expected:
        raise TearAssertionError(
            name,
            message or f"expected {expected!r}, observed {observed!r}",
            expected=expected,
            observed=observed,
        )


def choice(action: Any, weight: int = 1) -> dict[str, Any]:
    out: dict[str, Any] = {"action": action}
    if weight != 1:
        out["weight"] = weight
    return out


def _sanitize_json(value: Any) -> Any:
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError(f"non-finite float in JSON: {value!r}")
        return 0.0 if value == 0.0 else value
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    return value


def _dumps(obj: Any) -> bytes:
    return (json.dumps(_sanitize_json(obj), separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


@dataclass
class TestSpec:
    id: str
    factory: Any
    hosts: list[str] = field(default_factory=lambda: ["main"])
    description: str | None = None
    max_steps: int | None = None
    bug: str | None = None
    concurrency: int | None = None
    allow_pending: bool | None = None
    cover: list[dict[str, Any]] | None = None

    def to_info(self) -> dict[str, Any]:
        info: dict[str, Any] = {"id": self.id, "hosts": self.hosts}
        if self.description is not None:
            info["description"] = self.description
        if self.max_steps is not None:
            info["maxSteps"] = self.max_steps
        if self.bug is not None:
            info["bug"] = self.bug
        if self.concurrency is not None:
            info["concurrency"] = self.concurrency
        if self.allow_pending is not None:
            info["allowPending"] = self.allow_pending
        if self.cover is not None:
            info["cover"] = self.cover
        return info


@dataclass
class OpenCtx:
    seed: int
    now_ns: int
    node: str
    data_dir: str
    bug: str | None
    restart: bool


class TearModel:
    """Base class for Python Tear models."""

    def _collect(self, tag: str, category: str | None = None) -> None:
        pass

    def open(self, ctx: OpenCtx) -> Any:
        pass

    def choices(self) -> list[dict[str, Any]]:
        return []

    def act(self, action: Any) -> Any:
        return None

    def round(self, actions: list[Any]) -> list[Any]:
        return [self.act(a) for a in actions]

    def check(self) -> Any:
        pass

    def observe(self) -> Any:
        return None

    def state(self) -> Any:
        return _UNSET

    def close(self) -> Any:
        pass


class _Session:
    def __init__(self, spec: TestSpec, node: str, now_ns: int, trial: TearModel, loop: asyncio.AbstractEventLoop):
        self.spec = spec
        self.node = node
        self.now_ns = now_ns
        self.trial = trial
        self.loop = loop
        self.labels: list[dict[str, Any]] = []
        self.round_acts: list[tuple[int, Any, int]] = []
        self.round_expected = 0

    def run(self, fn, *args, **kwargs):
        res = fn(*args, **kwargs)
        if inspect.isawaitable(res):
            return self.loop.run_until_complete(res)
        return res

    def collect(self, tag: str, category: str | None = None) -> None:
        entry: dict[str, Any] = {"tag": tag}
        if category is not None:
            entry["category"] = category
        if entry not in self.labels:
            self.labels.append(entry)


def _base_reply(req_id: int, node: str | None = None) -> dict[str, Any]:
    return {
        "v": 4,
        "id": req_id,
        "ok": True,
        "idle": True,
        "out": [],
        "nextTimerNs": None,
        "timers": {node: None} if node else {},
        "events": [],
        "done": [],
        "decisions": {
            "platform": {"decisions": [], "forced": 0},
            "runtime": {"decisions": [], "forced": 0},
        },
        "nodes": [],
    }


def _fail_reply(
    req_id: int,
    kind: str,
    message: str,
    *,
    node: str | None = None,
    failure: dict[str, Any] | None = None,
    stack: str | None = None,
    state: Any = _UNSET,
) -> dict[str, Any]:
    err: dict[str, Any] = {"kind": kind, "message": message}
    if stack:
        err["stack"] = stack
    if failure is not None:
        err["failure"] = failure
    reply = _base_reply(req_id, node)
    reply["ok"] = False
    reply["error"] = err
    if state is not _UNSET:
        reply["state"] = state
    return reply


def _from_exception(req_id: int, exc: BaseException, session: _Session | None) -> dict[str, Any]:
    node = session.node if session else None
    state: Any = _UNSET
    if session is not None:
        try:
            state = session.trial.state()
        except Exception:  # noqa: BLE001
            state = _UNSET
    if isinstance(exc, TearAssertionError):
        failure: dict[str, Any] = {"name": exc.name, "message": exc.msg}
        if exc.expected is not _UNSET:
            failure["expected"] = exc.expected
        if exc.observed is not _UNSET:
            failure["observed"] = exc.observed
        return _fail_reply(req_id, "assert", str(exc), node=node, failure=failure, state=state)
    return _fail_reply(
        req_id,
        "defect",
        f"{type(exc).__name__}: {exc}",
        node=node,
        stack=traceback.format_exc(),
        state=state,
    )


def _open_channel():
    fds = os.environ.pop("TEAR_CHANNEL_FDS", None)
    if fds:
        r_str, w_str = fds.split(",", 1)
        r_fd, w_fd = int(r_str), int(w_str)
        os.set_inheritable(r_fd, False)
        os.set_inheritable(w_fd, False)
        return os.fdopen(r_fd, "rb", buffering=0), os.fdopen(w_fd, "wb", buffering=0)

    addr = os.environ.pop("TEAR_CHANNEL_ADDR", None)
    if addr:
        host, port_s = addr.rsplit(":", 1)
        sock = socket.create_connection((host, int(port_s)))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock.makefile("rb", buffering=0), sock.makefile("wb", buffering=0)

    return sys.stdin.buffer, sys.stdout.buffer


def _readline(stream) -> bytes:
    buf = bytearray()
    while True:
        ch = stream.read(1)
        if not ch:
            break
        buf.extend(ch)
        if ch == b"\n":
            break
    return bytes(buf)


class _Server:
    def __init__(self, specs: list[TestSpec]):
        self.specs = specs
        self.by_id = {s.id: s for s in specs}
        self.reader, self.writer = _open_channel()
        self.session: _Session | None = None

    def send(self, reply: dict[str, Any]) -> None:
        self.writer.write(_dumps(reply))
        self.writer.flush()

    def attach_state(self, reply: dict[str, Any], sess: _Session) -> None:
        st = sess.trial.state()
        if st is not _UNSET:
            reply["state"] = st

    def close_session(self) -> None:
        if self.session is None:
            return
        sess, self.session = self.session, None
        try:
            sess.run(sess.trial.close)
        finally:
            sess.loop.close()

    def flush_round(self, sess: _Session) -> None:
        acts, sess.round_acts, sess.round_expected = sess.round_acts, [], 0
        actions = [a for _, a, _ in acts]
        try:
            results = sess.run(sess.trial.round, actions)
            if len(results) != len(acts):
                raise RuntimeError(f"round returned {len(results)} replies for {len(acts)} actions")
            for (act_id, _, _), res in zip(acts, results, strict=True):
                reply = _base_reply(act_id, sess.node)
                reply["result"] = res
                self.attach_state(reply, sess)
                self.send(reply)
        except BaseException as exc:  # noqa: BLE001
            for act_id, _, _ in acts:
                self.send(_from_exception(act_id, exc, sess))

    def _op_describe(self, req_id: int, _req: dict[str, Any]) -> None:
        reply = _base_reply(req_id)
        reply["result"] = {"tests": [s.to_info() for s in self.specs]}
        self.send(reply)

    def _op_open(self, req_id: int, req: dict[str, Any]) -> None:
        self.close_session()
        test_id = req.get("test") or self.specs[0].id
        spec = self.by_id.get(test_id)
        if spec is None:
            self.send(_fail_reply(req_id, "protocol", f"unknown test: {test_id}"))
            return
        node = (req.get("nodes") or spec.hosts)[0]
        now_ns, seed = int(req.get("nowNs", "0")), int(req.get("seed", "0"))
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        trial = spec.factory()
        sess = _Session(spec, node, now_ns, trial, loop)
        trial._collect = sess.collect
        ctx = OpenCtx(
            seed=seed,
            now_ns=now_ns,
            node=node,
            data_dir=req.get("dataDir", ""),
            bug=req.get("bug"),
            restart=bool(req.get("restart", False)),
        )
        try:
            sess.run(trial.open, ctx)
            self.session = sess
            reply = _base_reply(req_id, node)
            self.attach_state(reply, sess)
            if sess.labels:
                reply["labels"], sess.labels = sess.labels, []
            self.send(reply)
        except BaseException as exc:  # noqa: BLE001
            self.send(_from_exception(req_id, exc, sess))
            loop.close()

    def _op_close(self, req_id: int, _req: dict[str, Any]) -> None:
        self.close_session()
        self.send(_base_reply(req_id))

    def _op_choices(self, req_id: int, _req: dict[str, Any], sess: _Session) -> None:
        items = sess.run(sess.trial.choices)
        reply = _base_reply(req_id, sess.node)
        reply["result"] = {"choices": items}
        self.send(reply)

    def _op_act(self, req_id: int, req: dict[str, Any], sess: _Session) -> None:
        sess.now_ns = max(sess.now_ns, int(req.get("nowNs", "0")))
        calls = int(((req.get("schedules") or {}).get("runtime") or {}).get("calls") or 0)
        if sess.round_expected > 0:
            sess.round_acts.append((req_id, req["action"], sess.now_ns))
            if len(sess.round_acts) >= sess.round_expected:
                self.flush_round(sess)
            return
        if calls >= 2:
            sess.round_expected = calls
            sess.round_acts = [(req_id, req["action"], sess.now_ns)]
            return
        res = sess.run(sess.trial.act, req["action"])
        reply = _base_reply(req_id, sess.node)
        reply["result"] = res
        self.attach_state(reply, sess)
        self.send(reply)

    def _op_reply(self, req_id: int, _req: dict[str, Any], sess: _Session) -> None:
        reply = _base_reply(req_id, sess.node)
        self.attach_state(reply, sess)
        self.send(reply)

    def _op_check(self, req_id: int, _req: dict[str, Any], sess: _Session) -> None:
        sess.labels = []
        sess.run(sess.trial.check)
        reply = _base_reply(req_id, sess.node)
        self.attach_state(reply, sess)
        if sess.labels:
            reply["labels"], sess.labels = sess.labels, []
        self.send(reply)

    def _op_settle(self, req_id: int, _req: dict[str, Any], sess: _Session) -> None:
        snap = sess.run(sess.trial.observe)
        reply = _base_reply(req_id, sess.node)
        reply["result"] = snap
        self.send(reply)

    def _op_turn(self, req_id: int, req: dict[str, Any], sess: _Session) -> None:
        sess.now_ns = max(sess.now_ns, int(req.get("nowNs", "0")))
        reply = _base_reply(req_id, sess.node)
        self.attach_state(reply, sess)
        self.send(reply)

    def dispatch(self, req: dict[str, Any]) -> None:
        req_id, op = req["id"], req["op"]
        if op in ("describe", "open", "close"):
            getattr(self, f"_op_{op}")(req_id, req)
            return
        if self.session is None:
            self.send(_fail_reply(req_id, "not-open", f"received {op} before open"))
            return
        handler = getattr(self, f"_op_{op}", None)
        if handler is None:
            self.send(_fail_reply(req_id, "protocol", f"unsupported op: {op}", node=self.session.node))
            return
        try:
            handler(req_id, req, self.session)
        except BaseException as exc:  # noqa: BLE001
            self.send(_from_exception(req_id, exc, self.session))

    def run(self) -> None:
        while True:
            raw = _readline(self.reader)
            if not raw:
                self.close_session()
                return
            line = raw.strip()
            if line:
                self.dispatch(json.loads(line))


def serve_tests(specs: list[TestSpec]) -> None:
    _Server(specs).run()
