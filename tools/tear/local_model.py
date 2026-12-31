"""Tear models for `telex.local` (`Joint` deduplication, `--once=`, receipts, timeouts, concurrency)."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import Any

from conftest import Fake
from host import OpenCtx, TearModel, TestSpec, assert_that, choice, expect_eq
from telethon import errors

from telex import local, tg
from telex import server as srv


async def _door_call(port: int, password: str, words: list[str], cwd: str = "/tmp") -> tuple[int, str, str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write("\0".join([password, cwd, *words]).encode("utf-8"))
        writer.write_eof()
        await writer.drain()
        raw = await reader.read(-1)
    finally:
        writer.close()
        await writer.wait_closed()
    if not raw:
        return 0, "", ""
    head, _, body = raw.partition(b"\n")
    parts = head.decode("utf-8", "replace").split(" ", 1)
    return int(parts[0]), parts[1] if len(parts) > 1 else "", body.decode("utf-8", "replace")


class LocalJointModel(TearModel):
    """Drives real `telex.local.listen` over loopback TCP (works identically on macOS, Linux, Windows)."""

    def __init__(self, *, vary_flags: bool = False):
        self.vary_flags = vary_flags

    async def open(self, ctx: OpenCtx) -> None:
        self.bug = ctx.bug
        self.tmp = Path(tempfile.mkdtemp(prefix="tear-telex-local-"))
        self.orig_state = srv.STATE
        self.orig_files = tg.FILES
        self.orig_patience = local.PATIENCE
        self.orig_memory = local.MEMORY
        self.orig_named_memory = local.NAMED_MEMORY
        self.orig_windows = local.WINDOWS

        srv.STATE = self.tmp
        tg.FILES = self.tmp / "files"
        local.WINDOWS = True
        local.PATIENCE = 0.025
        local.MEMORY = 0.2
        local.NAMED_MEMORY = 1.0

        self.account = Fake()
        self.plain_send = self.account.send_message
        self.in_flight: dict[str, asyncio.Future[str]] = {}
        self.exec_counts: dict[str, int] = {}
        self.send_seq = 0
        self.receipts: list[str] = []
        self.confirmed_once: set[str] = set()
        self.all_keys = ["k1", "k2"]

        async def controlled_send(peer, text="", *args, **kwargs):
            self.send_seq += 1
            self.exec_counts[text] = self.exec_counts.get(text, 0) + 1
            fut = self.in_flight.get(text)
            if fut is not None:
                outcome = await fut
                if outcome == "flood":
                    raise errors.FloodWaitError(request=None, capture=3)
                if outcome == "err":
                    raise RuntimeError("transient telegram error")
            return await self.plain_send(peer, text, *args, **kwargs)

        self.account.send_message = controlled_send

        self.mcp = local.Server("Telex")
        self.mcp.state = self.tmp
        self.app = srv.Telex([self.account], "http://x")
        srv.register(self.mcp, self.app)

        if self.bug == "drop-once-dedup":
            self._orig_join = local.Joint.join

            def buggy_join(joint_self, key, work, memory=local.MEMORY):
                return asyncio.create_task(work(), name=f"bug{self.send_seq}")

            local.Joint.join = buggy_join
        else:
            self._orig_join = None

        self.server = await local.listen(self.mcp, self.app)
        port_s, self.password = (self.tmp / "telex.door").read_text().split(" ", 1)
        self.port = int(port_s)

    def choices(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k in self.all_keys:
            out.append(choice({"op": "send_once", "key": k, "mode": "fast"}, weight=3))
            out.append(choice({"op": "send_once", "key": k, "mode": "slow"}, weight=2))
            if self.vary_flags:
                out.append(choice({"op": "send_once_plain", "key": k}, weight=2))
                out.append(choice({"op": "send_once_other_cwd", "key": k}, weight=2))
        for k, fut in sorted(self.in_flight.items()):
            if not fut.done():
                out.append(choice({"op": "finish", "key": k, "outcome": "ok"}, weight=4))
                out.append(choice({"op": "finish", "key": k, "outcome": "flood"}, weight=2))
                out.append(choice({"op": "finish", "key": k, "outcome": "err"}, weight=2))
        for r in self.receipts[:4]:
            out.append(choice({"op": "ack", "receipt": r}, weight=3))
        out.append(choice({"op": "send_no_once", "text": "msg"}, weight=1))
        return out

    async def act(self, action: Any) -> Any:
        op = action["op"]

        if op == "send_once":
            k = action["key"]
            mode = action["mode"]
            if mode == "slow" and (k not in self.in_flight or self.in_flight[k].done()):
                self.in_flight[k] = asyncio.get_running_loop().create_future()
            elif mode == "fast" and k in self.in_flight and self.in_flight[k].done():
                del self.in_flight[k]
            code, receipt, body = await _door_call(
                self.port,
                self.password,
                [f"--once={k}", "send", "chat=@masha", f"text={k}"],
            )
            if receipt:
                self.receipts.append(receipt)
            if code == 0:
                self.confirmed_once.add(k)
            return {"code": code, "has_receipt": bool(receipt), "still": "not be done twice" in body}

        if op == "send_once_plain":
            k = action["key"]
            code, receipt, body = await _door_call(
                self.port,
                self.password,
                ["--plain", f"--once={k}", "send", "chat=@masha", f"text={k}"],
            )
            if receipt:
                self.receipts.append(receipt)
            if code == 0:
                self.confirmed_once.add(k)
            return {"code": code, "has_receipt": bool(receipt), "still": "not be done twice" in body}

        if op == "send_once_other_cwd":
            k = action["key"]
            code, receipt, body = await _door_call(
                self.port,
                self.password,
                ["send", "chat=@masha", f"text={k}", f"--once={k}"],
                cwd=str(self.tmp),
            )
            if receipt:
                self.receipts.append(receipt)
            if code == 0:
                self.confirmed_once.add(k)
            return {"code": code, "has_receipt": bool(receipt), "still": "not be done twice" in body}

        if op == "finish":
            k = action["key"]
            fut = self.in_flight.get(k)
            if fut is not None and not fut.done():
                fut.set_result(action["outcome"])
                await asyncio.sleep(0.01)
            return {"finished": k, "outcome": action["outcome"]}

        if op == "ack":
            r = action["receipt"]
            if r in self.receipts:
                self.receipts.remove(r)
            await _door_call(self.port, self.password, ["--taken", r])
            await asyncio.sleep(0.005)
            return {"acked": True}

        if op == "send_no_once":
            code, receipt, _ = await _door_call(
                self.port,
                self.password,
                ["send", "chat=@masha", f"text={action['text']}"],
            )
            if receipt:
                self.receipts.append(receipt)
            return {"code": code, "has_receipt": bool(receipt)}

        raise ValueError(f"unknown op: {op}")

    async def round(self, actions: list[Any]) -> list[Any]:
        return list(await asyncio.gather(*(self.act(a) for a in actions)))

    async def check(self) -> None:
        await asyncio.sleep(0)
        for k in self.all_keys:
            delivered = sum(1 for m in self.account.done if getattr(m, "message", None) == k)
            if delivered == 1:
                self._collect("once-delivered")
            assert_that(
                delivered <= 1,
                "once-no-duplicate-send",
                f"--once={k} delivered {delivered} real messages to Telegram!",
            )
            if k in self.confirmed_once:
                expect_eq(delivered, 1, "confirmed-once-exists", f"--once={k} returned 0 but delivered={delivered}")

    def state(self) -> dict[str, Any]:
        return {
            "delivered": {k: sum(1 for m in self.account.done if getattr(m, "message", None) == k) for k in self.all_keys},
            "exec_counts": dict(self.exec_counts),
            "pending_receipts": len(self.receipts),
        }

    async def close(self) -> None:
        for fut in self.in_flight.values():
            if not fut.done():
                fut.set_result("ok")
        self.server.close()
        await self.server.wait_closed()
        if self._orig_join is not None:
            local.Joint.join = self._orig_join
        srv.STATE = self.orig_state
        tg.FILES = self.orig_files
        local.PATIENCE = self.orig_patience
        local.MEMORY = self.orig_memory
        local.NAMED_MEMORY = self.orig_named_memory
        local.WINDOWS = self.orig_windows
        shutil.rmtree(self.tmp, ignore_errors=True)


SPECS = [
    TestSpec(
        id="local-joint-concurrent",
        description="Concurrent retries, timeouts, FloodWait, and receipts with --once=",
        factory=lambda: LocalJointModel(vary_flags=False),
        hosts=["telex_local"],
        max_steps=14,
        bug="drop-once-dedup",
        concurrency=2,
    ),
    TestSpec(
        id="local-joint-once-flags",
        description="Idempotency of --once= across --plain, flag order, and cwd changes",
        factory=lambda: LocalJointModel(vary_flags=True),
        hosts=["telex_local"],
        max_steps=10,
        bug="drop-once-dedup",
    ),
]
