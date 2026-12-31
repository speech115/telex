"""Tear model for `telex.events` (MCP Events webhook delivery, cursors, key rotation, restarts)."""

from __future__ import annotations

import base64
import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from conftest import Fake
from host import OpenCtx, TearModel, TestSpec, assert_that, choice
from mcp.server.auth.provider import AccessToken
from standard import verify

from telex import events, memory, server, tg

SECRET = "whsec_" + base64.b64encode(bytes([1]) * 32).decode()
OTHER = "whsec_" + base64.b64encode(bytes([2]) * 32).decode()
URL = "https://receiver.example/cb"


def _iso(offset_s: int = 0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + offset_s))


class _Owner:
    def __init__(self):
        self.db = {"access": {}, "refresh": {"x": {"client_id": "gpt", "expires_at": time.time() + 9999}}}


class Watched(events.Events):
    """Notes what was given up after the last try: only that may be missing later."""

    given_up: set[str]

    async def deliver(self, id: str, event: dict) -> bool:
        last = self.failed.get(id, (0, 0))[0] + 1 >= events.TRIES
        settled = await super().deliver(id, event)
        if settled and last:
            self.given_up.add(event["eventId"])
        return settled


class EventsWebhookModel(TearModel):
    def open(self, ctx: OpenCtx) -> None:
        self.bug = ctx.bug
        self.tmp = Path(tempfile.mkdtemp(prefix="tear-telex-events-"))
        self.orig_clock = memory.Memory.clock
        self.orig_get_token = events.get_access_token
        self.orig_post = events.post
        self.orig_marked = Fake.marked
        self.orig_tries = events.TRIES

        memory.Memory.clock = 0
        events.TRIES = 10
        events.get_access_token = lambda: AccessToken(token="t", client_id="gpt", scopes=[])

        async def marked(acc, peer):
            return 1 if isinstance(peer, tg.types.InputPeerSelf) else tg.utils.get_peer_id(peer)

        Fake.marked = marked

        self.accounts = [Fake(), Fake()]
        self.accounts[1].alias = "work"
        for a in self.accounts:
            a.kinds |= {101: "person", 102: "person", -1000000000500: "group"}
        self.owner = _Owner()
        self.webhook_status: int | str = 200
        self.fail_chat_101 = False
        self.delivered: list[dict[str, Any]] = []
        self.delivered_ids: list[str] = []
        self.last_cursor: str | None = None
        self.signature_ok = True
        self.next_msg_id = 1
        self.active_sub_id: str | None = None
        self.expected_new_ids: set[str] = set()
        self.expected_heard_ids: set[str] = set()
        self.added_voices: list[tuple[int, int, int]] = []
        self.added_texts: list[tuple[int, int, int]] = []
        self.last_saved_at: dict[str, int] = {}
        self.given_up: set[str] = set()
        self.own: set[int] = set()
        self.had_replay_window = False
        self.failed_delivery_seen = False

        def fake_post(url: str, body: bytes, headers: dict[str, str]):
            said = json.loads(body)
            if not (verify(SECRET, headers, body) or verify(OTHER, headers, body)):
                self.signature_ok = False
            if said.get("type") == "verification":
                return 200, json.dumps({"challenge": said["challenge"]}).encode()
            if self.webhook_status == "conn_err":
                raise ConnectionResetError("connection reset by peer")
            status = int(self.webhook_status)
            if status == 200 and self.fail_chat_101 and said["data"]["chat_id"] == 101:
                status = 500
            if status == 200:
                self.delivered.append(said)
                self.delivered_ids.append(said["eventId"])
                self.last_cursor = said.get("cursor")
            else:
                self.failed_delivery_seen = True
            if self.bug == "advance-on-500" and status == 500:
                return 200, b""
            return status, b""

        events.post = fake_post
        self._reload_events()

    def _reload_events(self) -> None:
        self.ev = Watched(self.accounts, self.owner, self.tmp, server.event)
        self.ev.given_up = self.given_up

    def choices(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.active_sub_id is None:
            out.append(choice({"op": "subscribe", "secret": "s1", "use_cursor": False}, weight=6))
            if self.last_cursor:
                out.append(choice({"op": "subscribe", "secret": "s1", "use_cursor": True}, weight=4))
        else:
            out.append(choice({"op": "subscribe", "secret": "s2", "use_cursor": False}, weight=2))
            out.append(choice({"op": "unsubscribe"}, weight=1))
            out.append(choice({"op": "step"}, weight=6))
            out.append(choice({"op": "restart"}, weight=2))
        out.append(choice({"op": "incoming", "acc": 0, "chat": 101, "from_me": False, "voice": False}, weight=4))
        out.append(choice({"op": "incoming", "acc": 1, "chat": 102, "from_me": False, "voice": False}, weight=3))
        out.append(choice({"op": "incoming", "acc": 0, "chat": 101, "from_me": False, "voice": True}, weight=2))
        out.append(choice({"op": "incoming", "acc": 0, "chat": 101, "from_me": True, "voice": False}, weight=2))
        out.append(choice({"op": "incoming", "acc": 0, "chat": 777000, "from_me": False, "voice": False}, weight=2))
        if self.added_voices:
            acc_idx, chat_id, mid = self.added_voices[0]
            out.append(choice({"op": "transcribe", "acc": acc_idx, "chat": chat_id, "mid": mid}, weight=3))
        if self.added_texts:
            acc_idx, chat_id, mid = self.added_texts[-1]
            out.append(choice({"op": "edit", "acc": acc_idx, "chat": chat_id, "mid": mid}, weight=2))
        out.append(choice({"op": "set_status", "status": 200, "fail_101": False}, weight=4))
        out.append(choice({"op": "set_status", "status": 200, "fail_101": True}, weight=3))
        out.append(choice({"op": "set_status", "status": 500, "fail_101": False}, weight=2))
        out.append(choice({"op": "set_status", "status": "conn_err", "fail_101": False}, weight=2))
        return out

    async def _op_subscribe(self, action: Any) -> dict[str, Any]:
        sec = SECRET if action["secret"] == "s1" else OTHER
        payload: dict[str, Any] = {"name": events.NAME, "delivery": {"mode": "webhook", "url": URL, "secret": sec}}
        if action.get("use_cursor") and self.last_cursor:
            payload["cursor"] = self.last_cursor
        res = await self.ev.subscribe(None, events.Subscribe.model_validate(payload))
        self.active_sub_id = res["id"]
        if action.get("use_cursor") and self.last_cursor:
            self.had_replay_window = True
        else:
            self.last_cursor = res["cursor"]
        return {"subscribed": res["id"], "secret": action["secret"], "cursor": action.get("use_cursor", False)}

    async def _op_unsubscribe(self, _action: Any) -> dict[str, Any]:
        await self.ev.unsubscribe(
            None,
            events.Subscribe.model_validate({"name": events.NAME, "delivery": {"mode": "webhook", "url": URL}}),
        )
        self.active_sub_id = None
        self.last_saved_at.clear()
        self.expected_new_ids.clear()
        self.expected_heard_ids.clear()
        return {"unsubscribed": True}

    def _op_incoming(self, action: Any) -> dict[str, Any]:
        acc_idx, chat = action["acc"], action["chat"]
        acc = self.accounts[acc_idx]
        mid = self.next_msg_id
        self.next_msg_id += 1
        if action["from_me"]:
            self.own.add(mid)
        row: dict[str, Any] = {
            "chat_id": chat,
            "id": mid,
            "date": _iso(),
            "from_id": 1 if action["from_me"] else chat,
            "from": "Me" if action["from_me"] else "Masha",
            "text": "" if action["voice"] else f"hello-{mid}",
        }
        if action["voice"]:
            row["media"] = "voice"
        acc.log.add([row], live=True)
        if self.active_sub_id is not None and not action["from_me"] and chat != 777000:
            self.expected_new_ids.add(f"tg_{acc.alias}_{chat}_{mid}_new")
        (self.added_voices if action["voice"] else self.added_texts).append((acc_idx, chat, mid))
        return {"acc": acc.alias, "chat": chat, "mid": mid}

    def _op_transcribe(self, action: Any) -> dict[str, Any]:
        key = (action["acc"], action["chat"], action["mid"])
        acc = self.accounts[key[0]]
        if key in self.added_voices:
            self.added_voices.remove(key)
            acc.log.heard((key[1], key[2]), f"spoken-{key[2]}", "whisper")
            if self.active_sub_id is not None and key[1] != 777000:
                self.expected_heard_ids.add(f"tg_{acc.alias}_{key[1]}_{key[2]}_heard")
        return {"transcribed": key[2]}

    def _op_edit(self, action: Any) -> dict[str, Any]:
        acc, chat, mid = self.accounts[action["acc"]], action["chat"], action["mid"]
        acc.log.add(
            [
                {
                    "chat_id": chat,
                    "id": mid,
                    "date": _iso(),
                    "from_id": 1 if mid in self.own else chat,
                    "from": "Me" if mid in self.own else "Masha",
                    "text": f"edit-{mid}",
                    "edited": _iso(5),
                }
            ],
            live=True,
        )
        return {"edited": mid}

    def _op_set_status(self, action: Any) -> dict[str, Any]:
        self.webhook_status = action["status"]
        self.fail_chat_101 = bool(action.get("fail_101", False))
        return {"status": self.webhook_status, "fail_101": self.fail_chat_101}

    async def _op_step(self, _action: Any) -> dict[str, Any]:
        before = len(self.delivered)
        for sid in list(self.ev.subs):
            await self.ev.step(sid)
        return {"sent": len(self.delivered) - before, "failed": bool(self.ev.failed)}

    def _op_restart(self, _action: Any) -> dict[str, Any]:
        if self.ev.failed or any(self.ev.told.values()):
            self.had_replay_window = True
        self._reload_events()
        return {"restarted": True, "subs": len(self.ev.subs)}

    async def act(self, action: Any) -> Any:
        res = getattr(self, f"_op_{action['op']}")(action)
        return await res if hasattr(res, "__await__") else res

    async def check(self) -> None:
        assert_that(self.signature_ok, "valid-webhook-signature", "webhook HMAC signature verification failed")

        for ev in self.delivered:
            data = ev["data"]
            assert_that(
                data["chat_id"] != 777000,
                "no-777000-leak",
                f"Telegram login-code chat 777000 leaked into webhook event: {ev}",
            )
            assert_that(
                data.get("from") != "Me",
                "no-own-message-leak",
                f"Owner's own message leaked into webhook event: {ev}",
            )

        if self.active_sub_id and (self.tmp / "events.json").exists():
            saved = json.loads((self.tmp / "events.json").read_text())
            sub = saved.get(self.active_sub_id)
            if sub:
                for alias, pos in sub["at"].items():
                    prev = self.last_saved_at.get(alias, 0)
                    assert_that(
                        pos >= prev,
                        "cursor-monotonic",
                        f"saved cursor for {alias} moved backwards: {pos} < {prev}",
                    )
                    self.last_saved_at[alias] = pos

        if (
            self.active_sub_id is not None
            and self.webhook_status == 200
            and not self.fail_chat_101
            and not self.ev.failed
            and not self.ev.behind(self.active_sub_id)
        ):
            delivered_set = set(self.delivered_ids)
            settled = delivered_set | self.given_up
            told_late = {eid.replace("_heard", "_new") for eid in delivered_set}  # the words came first: the same message
            missing_new = sorted(self.expected_new_ids - settled - told_late)
            assert_that(
                not missing_new,
                "no-lost-events-after-drain",
                f"events missing after healthy drain: {missing_new} (delivered={sorted(delivered_set)})",
            )
            missing_heard = sorted(
                eid
                for eid in self.expected_heard_ids
                if eid not in settled
                and eid.replace("_heard", "_new") not in self.given_up
                and not any(
                    ev["eventId"] == eid.replace("_heard", "_new") and ev["data"].get("transcript")
                    for ev in self.delivered
                )
            )
            assert_that(
                not missing_heard,
                "no-lost-transcript-events-after-drain",
                f"transcript events missing after healthy drain: {missing_heard}",
            )
            if self.delivered:
                self._collect("delivered-events")
            if self.given_up:
                self._collect("given-up-after-the-last-try")
            if self.failed_delivery_seen and self.expected_new_ids & delivered_set:
                self._collect("recovered-after-5xx")
            if not self.had_replay_window:
                dups = [eid for eid in delivered_set if self.delivered_ids.count(eid) > 1]
                assert_that(
                    not dups,
                    "no-duplicate-events-without-crash",
                    f"duplicate webhook eventIds delivered without crash: {dups}",
                )

    def state(self) -> dict[str, Any]:
        return {
            "sub": bool(self.active_sub_id),
            "status": self.webhook_status,
            "delivered": len(self.delivered),
            "expected_new": len(self.expected_new_ids),
            "failed": bool(self.ev.failed),
        }

    def close(self) -> None:
        memory.Memory.clock = self.orig_clock
        events.get_access_token = self.orig_get_token
        events.post = self.orig_post
        Fake.marked = self.orig_marked
        events.TRIES = self.orig_tries
        shutil.rmtree(self.tmp, ignore_errors=True)


SPECS = [
    TestSpec(
        id="events-webhook-delivery",
        description="MCP Events webhook delivery, cursor safety, 5xx recovery, key rotation, and 777000 isolation",
        factory=EventsWebhookModel,
        hosts=["telex_events"],
        max_steps=16,
        bug="advance-on-500",
    )
]
