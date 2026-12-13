"""Property tests and exhaustive models for EventBus, EventStore, and MCP events."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, rule
from telethon.tl import types

from telex_mcp import events_ext, untrusted
from tests.models.events_model import verify_webhook_lifecycle
from tgcli import events as events_mod

_FENCE_RE = re.compile(r"^⟦u:([0-9a-f]{8})⟧(.*)⟦/u:\1⟧$", re.DOTALL)


def test_webhook_lifecycle_bfs_model_proves_invariants_and_catches_past_bugs():
    clean = verify_webhook_lifecycle()
    assert clean.states_explored > 20
    assert clean.violations == {}

    stale = verify_webhook_lifecycle(bug_stale_subscribe_commit=True)
    assert "CursorNeverRegresses" in stale.violations
    assert "DeadLettersNeverLost" in stale.violations

    unsub = verify_webhook_lifecycle(bug_no_active_check_in_sweep=True)
    assert "NoDeliveryAfterUnsubscribe" in unsub.violations


@given(
    out=st.booleans(),
    msg_id=st.integers(min_value=1, max_value=10_000),
    peer_id=st.integers(min_value=1, max_value=5000).filter(lambda x: x != 777000),
    text=st.text(max_size=80),
)
@settings(max_examples=40, deadline=None)
def test_incoming_only_filter_agrees_with_normalize_update(
    out: bool, msg_id: int, peer_id: int, text: str
):
    msg = types.Message(
        id=msg_id,
        peer_id=types.PeerUser(peer_id),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        message=text,
        out=out,
    )
    ev = events_mod.normalize_update(
        "main", types.UpdateNewMessage(message=msg, pts=1, pts_count=1)
    )
    assert ev is not None
    assert events_mod.EventFilter(incoming_only=True).matches(ev) is (not out)


@given(
    sender_name=st.text(min_size=1, max_size=60),
    sender_username=st.text(min_size=1, max_size=40),
    body_text=st.text(max_size=120),
    oversized=st.booleans(),
)
@settings(max_examples=40, deadline=None)
def test_mcp_event_payload_fences_all_untrusted_fields_even_when_truncated(
    sender_name: str, sender_username: str, body_text: str, oversized: bool
):
    raw_text = (body_text + "X" * 270_000) if oversized else body_text
    event = {
        "seq": 1,
        "event_id": "evt_main_1",
        "name": "telegram.message_new",
        "ts": "2026-01-01T00:00:00+00:00",
        "account": "main",
        "peer_id": 42,
        "chat_kind": "user",
        "data": {
            "message": {
                "id": 10,
                "text": raw_text,
                "outgoing": False,
                "from": {
                    "id": 42,
                    "name": sender_name,
                    "username": sender_username,
                },
            }
        },
    }
    payload, body = events_ext._encode_event_body(event)
    assert len(body) <= events_ext.MAX_EVENT_BYTES
    data = payload["data"]
    for key in ("from_name", "from_username", "text"):
        val = data[key]
        m = _FENCE_RE.match(val)
        assert m is not None, f"{key} missing balanced untrusted fence: {val!r}"
        inner = m.group(2)
        assert untrusted._INVISIBLE.search(inner) is None


async def test_subscribe_refresh_preserves_concurrent_cursor_and_dead_letters(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(events_ext.auth, "STATE", tmp_path)
    events_ext.store.reset_for_tests()
    url = "https://example.com/hook"
    secret = "whsec_" + "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE="
    ext = events_ext.Events()
    ctx = SimpleNamespace(request_context=None)
    params = events_ext.SubscribeParams.model_validate(
        {
            "name": "telegram.message_new",
            "delivery": {"mode": "webhook", "url": url, "secret": secret},
        }
    )

    async def fast_verify(*_a, **_k):
        return None

    monkeypatch.setattr(events_ext, "_verify_webhook", fast_verify)
    monkeypatch.setattr(events_ext, "validate_webhook_url", lambda _u: None)
    await ext.subscribe(ctx, params)  # type: ignore[arg-type]
    sub = events_ext.store.list_all()[0]
    assert sub.cursor_seq == 0

    async def slow_verify(*_a, **_k):
        sub.cursor_seq = 77
        sub.dead_letters.append({"seq": 50, "eventId": "evt_1", "error": "500"})
        events_ext.store.save()

    monkeypatch.setattr(events_ext, "_verify_webhook", slow_verify)
    await ext.subscribe(ctx, params)  # type: ignore[arg-type]
    refreshed = events_ext.store.list_all()[0]
    assert refreshed.cursor_seq == 77
    assert len(refreshed.dead_letters) == 1


async def test_sweep_once_stops_immediately_after_unsubscribe(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(events_ext.auth, "STATE", tmp_path)
    events_ext.store.reset_for_tests()
    ev_store = events_mod.EventStore(tmp_path / "events.db")
    for idx in range(1, 5):
        ev_store.append(
            {
                "name": "telegram.message_new",
                "ts": "2026-01-01T00:00:00+00:00",
                "account": "main",
                "peer_id": 42,
                "chat_kind": "user",
                "pts": idx,
                "data": {"message": {"id": idx, "text": f"m{idx}", "outgoing": False}},
            }
        )
    ev_store.close()
    sub = events_ext.Subscription(
        id="sub_test",
        principal=None,
        name="telegram.message_new",
        delivery_mode="webhook",
        webhook_url="https://example.com/hook",
        secret="whsec_" + "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE=",
        arguments={},
        cursor_seq=0,
        created_at=1.0,
        expires_at=9_999_999_999.0,
    )
    events_ext.store.put(sub)

    sent: list[int] = []

    async def fake_post(_url, body, _headers, **_kw):
        sent.append(int(json.loads(body)["cursor"]))
        events_ext.store.remove_if_exists(sub.id, None)
        return 200, ""

    monkeypatch.setattr(events_ext, "post_webhook", fake_post)
    await events_ext.sweep_once()
    assert sent == [1]


class EventStoreFilterMachine(RuleBasedStateMachine):
    """Differential oracle: SQL EventStore.read_since vs in-memory reference."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="ev-prop-")
        self.store = events_mod.EventStore(
            Path(self._tmp.name) / "events.db", max_events=25
        )
        self.oracle: list[dict] = []

    def teardown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    @initialize()
    def _init_empty(self) -> None:
        assert self.store.latest_seq() == 0

    @rule(
        account=st.sampled_from(["main", "work"]),
        name=st.sampled_from(
            ["telegram.message_new", "telegram.message_edit", "telegram.pinned"]
        ),
        peer_id=st.sampled_from([10, 20, -1000000000042]),
        outgoing=st.booleans(),
    )
    def append_event(
        self, account: str, name: str, peer_id: int, outgoing: bool
    ) -> None:
        ev = self.store.append(
            {
                "name": name,
                "ts": "2026-01-01T00:00:00+00:00",
                "account": account,
                "peer_id": peer_id,
                "chat_kind": events_mod.chat_kind_for_peer(peer_id),
                "pts": None,
                "data": {"message": {"id": 1, "text": "hi", "outgoing": outgoing}},
            }
        )
        self.oracle.append(ev)
        self.oracle = [e for e in self.oracle if e["seq"] > ev["seq"] - 25]

    @rule(
        since_seq=st.integers(min_value=0, max_value=40),
        limit=st.integers(min_value=1, max_value=15),
        accounts=st.frozensets(st.sampled_from(["main", "work"])),
        names=st.frozensets(
            st.sampled_from(
                ["telegram.message_new", "telegram.message_edit", "telegram.pinned"]
            )
        ),
        peers=st.frozensets(st.sampled_from([10, 20, -1000000000042, 999])),
        incoming_only=st.booleans(),
    )
    def check_read_since(
        self,
        since_seq: int,
        limit: int,
        accounts: frozenset[str],
        names: frozenset[str],
        peers: frozenset[int],
        incoming_only: bool,
    ) -> None:
        filt = events_mod.EventFilter(
            accounts=accounts,
            names=names,
            peers=peers,
            incoming_only=incoming_only,
        )
        got, gap_oldest = self.store.read_since(since_seq, limit=limit, filt=filt)
        expected = [e for e in self.oracle if e["seq"] > since_seq and filt.matches(e)][
            :limit
        ]
        assert got == expected
        oldest = self.oracle[0]["seq"] if self.oracle else None
        expected_gap = (
            oldest
            if (since_seq > 0 and oldest is not None and since_seq < oldest - 1)
            else None
        )
        assert gap_oldest == expected_gap


TestEventStoreFilter = EventStoreFilterMachine.TestCase
TestEventStoreFilter.settings = settings(
    max_examples=25, stateful_step_count=15, deadline=None
)


@given(
    backlog_count=st.integers(min_value=0, max_value=30),
    live_count=st.integers(min_value=0, max_value=15),
    since_seq=st.integers(min_value=0, max_value=35),
)
@settings(max_examples=20, deadline=None)
def test_eventbus_replay_and_live_never_duplicates_or_reorders(
    backlog_count: int, live_count: int, since_seq: int
):
    async def _run() -> None:
        with tempfile.TemporaryDirectory(prefix="ev-bus-") as d:
            tmp = Path(d)
            store = events_mod.EventStore(tmp / "events.db", max_events=50)
            for i in range(1, backlog_count + 1):
                store.append(
                    {
                        "name": "telegram.message_new",
                        "ts": "2026-01-01T00:00:00+00:00",
                        "account": "main",
                        "peer_id": 10,
                        "chat_kind": "user",
                        "pts": i,
                        "data": {
                            "message": {"id": i, "text": f"b{i}", "outgoing": False}
                        },
                    }
                )
            bus = events_mod.EventBus(store)
            sock = tmp / "events.sock"
            await bus.start_unix(sock)
            try:
                reader, writer = await asyncio.open_unix_connection(str(sock))
                writer.write((json.dumps({"since_seq": since_seq}) + "\n").encode())
                await writer.drain()
                for j in range(1, live_count + 1):
                    ev = store.append(
                        {
                            "name": "telegram.message_new",
                            "ts": "2026-01-01T00:00:00+00:00",
                            "account": "main",
                            "peer_id": 10,
                            "chat_kind": "user",
                            "pts": backlog_count + j,
                            "data": {
                                "message": {
                                    "id": backlog_count + j,
                                    "text": f"l{j}",
                                    "outgoing": False,
                                }
                            },
                        }
                    )
                    bus.publish(ev)
                total = backlog_count + live_count
                expected_seqs = list(range(since_seq + 1, total + 1))
                seen: list[int] = []
                while len(seen) < len(expected_seqs):
                    line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                    if not line:
                        break
                    frame = json.loads(line)
                    if "seq" in frame:
                        seen.append(int(frame["seq"]))
                assert seen == expected_seqs
                writer.close()
                await writer.wait_closed()
            finally:
                await bus.close()

    asyncio.run(_run())
