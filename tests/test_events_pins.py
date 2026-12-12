"""Pins for the event bus: every update kind, filters, socket frames, delivery."""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import json
import shutil
import tempfile
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from tgcli import events as events_mod
from tgcli.errors import ConfigError, PolicyError
from tgcli.messages import message_to_dict

CONFIG = """
default_account = "main"

[safety]
deny_chats = [999111]

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""

NOW = dt.datetime(2026, 12, 6, 10, 0, tzinfo=dt.UTC)


@pytest.fixture
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="tgp"))
    cfg = root / "config.toml"
    cfg.write_text(CONFIG)
    state = root / "state"
    state.mkdir()
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _normalized(update):
    evt = events_mod.normalize_update("main", update)
    assert evt is not None
    assert list(evt)[:2] == ["name", "ts"]
    assert dt.datetime.fromisoformat(evt.pop("ts")).tzinfo is not None
    return evt


def _same(actual, expected):
    assert actual == expected
    assert json.dumps(actual) == json.dumps(expected)


def _msg(mid, peer, **kw):
    return types.Message(id=mid, peer_id=peer, date=NOW, message=f"m{mid}", **kw)


def _event(name, peer_id, kind, pts, data):
    return {
        "name": name,
        "account": "main",
        "peer_id": peer_id,
        "chat_kind": kind,
        "pts": pts,
        "data": data,
    }


def test_new_and_edit_messages_normalize_for_every_update_class(env):
    user = _msg(1, types.PeerUser(7))
    channel = _msg(2, types.PeerChannel(5))
    group = _msg(3, types.PeerChat(9))
    cases = [
        (types.UpdateNewMessage(user, pts=11, pts_count=1), "message_new", user),
        (
            types.UpdateNewChannelMessage(channel, pts=12, pts_count=1),
            "message_new",
            channel,
        ),
        (types.UpdateEditMessage(group, pts=13, pts_count=1), "message_edit", group),
        (
            types.UpdateEditChannelMessage(channel, pts=14, pts_count=1),
            "message_edit",
            channel,
        ),
    ]
    peers = {id(user): (7, "user"), id(channel): (-1000000000005, "channel")}
    peers[id(group)] = (-9, "group")
    for update, name, msg in cases:
        peer_id, kind = peers[id(msg)]
        _same(
            _normalized(update),
            _event(
                f"telegram.{name}",
                peer_id,
                kind,
                update.pts,
                {"message": message_to_dict(msg, None)},
            ),
        )


def test_empty_and_dateless_messages_are_dropped(env):
    empty = types.MessageEmpty(1, types.PeerUser(7))
    service = SimpleNamespace(id=2, peer_id=types.PeerUser(7))
    for update in (
        types.UpdateNewMessage(empty, pts=1, pts_count=1),
        types.UpdateEditChannelMessage(empty, pts=1, pts_count=1),
        types.UpdateNewChannelMessage(service, pts=1, pts_count=1),
        types.UpdateEditMessage(service, pts=1, pts_count=1),
    ):
        assert events_mod.normalize_update("main", update) is None
    assert events_mod.normalize_update("main", types.UpdateConfig()) is None
    assert events_mod.normalize_update("main", object()) is None


def test_message_without_peer_has_unknown_chat_kind(env):
    msg = _msg(4, types.PeerUser(7))
    msg.peer_id = None
    evt = _normalized(types.UpdateNewMessage(msg, pts=2, pts_count=1))
    assert (evt["peer_id"], evt["chat_kind"]) == (None, "unknown")


def test_short_messages_rebuild_the_full_message(env):
    out = types.UpdateShortMessage(
        id=5,
        user_id=7,
        message="sent",
        pts=21,
        pts_count=1,
        date=NOW,
        out=True,
        mentioned=True,
        silent=True,
    )
    evt = _normalized(out)
    assert evt["peer_id"] == 7 and evt["pts"] == 21
    message = evt["data"]["message"]
    assert message["text"] == "sent"
    expected = message_to_dict(events_mod._short_to_message(out), None)
    assert message == expected

    chat = types.UpdateShortChatMessage(
        id=6, from_id=8, chat_id=9, message="hi", pts=22, pts_count=1, date=NOW
    )
    evt = _normalized(chat)
    assert (evt["peer_id"], evt["chat_kind"], evt["pts"]) == (-9, "group", 22)
    rebuilt = events_mod._short_to_message(chat)
    assert rebuilt.from_id == types.PeerUser(8)
    assert rebuilt.peer_id == types.PeerChat(9)
    assert events_mod._short_to_message(out).from_id is None
    incoming = types.UpdateShortMessage(
        id=7, user_id=7, message="in", pts=23, pts_count=1, date=NOW
    )
    assert events_mod._short_to_message(incoming).from_id == types.PeerUser(7)


def test_deletes_reads_pins_and_reactions_normalize(env):
    cases = [
        (
            types.UpdateDeleteChannelMessages(5, [1, 2], pts=31, pts_count=2),
            _event(
                "telegram.message_delete",
                -1000000000005,
                "channel",
                31,
                {"ids": [1, 2]},
            ),
        ),
        (
            types.UpdateDeleteMessages([3], pts=32, pts_count=1),
            _event("telegram.message_delete", None, "unknown", 32, {"ids": [3]}),
        ),
        (
            types.UpdateReadHistoryInbox(types.PeerChat(9), 40, 2, pts=33, pts_count=1),
            _event(
                "telegram.read_inbox",
                -9,
                "group",
                33,
                {"max_id": 40, "still_unread_count": 2},
            ),
        ),
        (
            types.UpdateReadChannelInbox(5, 41, 0, pts=34),
            _event(
                "telegram.read_inbox",
                -1000000000005,
                "channel",
                34,
                {"max_id": 41, "still_unread_count": 0},
            ),
        ),
        (
            types.UpdatePinnedMessages(
                types.PeerUser(7), [8], pts=35, pts_count=1, pinned=True
            ),
            _event("telegram.pinned", 7, "user", 35, {"pinned": True, "ids": [8]}),
        ),
        (
            types.UpdatePinnedChannelMessages(5, [9], pts=36, pts_count=1),
            _event(
                "telegram.pinned",
                -1000000000005,
                "channel",
                36,
                {"pinned": False, "ids": [9]},
            ),
        ),
    ]
    for update, expected in cases:
        _same(_normalized(update), expected)


def test_reactions_count_emoji_and_custom_emoji(env):
    update = types.UpdateMessageReactions(
        types.PeerUser(7),
        10,
        types.MessageReactions(
            results=[
                types.ReactionCount(types.ReactionEmoji("👍"), 3),
                types.ReactionCount(types.ReactionCustomEmoji(555), 1),
                types.ReactionCount(types.ReactionPaid(), 2),
            ]
        ),
    )
    _same(
        _normalized(update),
        _event(
            "telegram.reactions",
            7,
            "user",
            None,
            {
                "message_id": 10,
                "counts": [
                    {"reaction": "👍", "count": 3},
                    {"reaction": 555, "count": 1},
                    {"reaction": None, "count": 2},
                ],
            },
        ),
    )
    update.reactions = None
    assert _normalized(update)["data"]["counts"] == []


def test_non_int_pts_becomes_none_and_denied_peers_drop(env):
    update = types.UpdateDeleteMessages([1], pts=True, pts_count=1)
    assert _normalized(update)["pts"] is None
    update.pts = "7"
    assert _normalized(update)["pts"] is None
    denied = types.UpdatePinnedMessages(types.PeerUser(999111), [1], pts=1, pts_count=1)
    assert events_mod.normalize_update("main", denied) is None
    assert (
        events_mod.normalize_update("main", denied, deny_chats=frozenset({1}))
        is not None
    )
    other = types.UpdatePinnedMessages(types.PeerUser(42), [1], pts=1, pts_count=1)
    assert (
        events_mod.normalize_update("main", other, deny_chats=frozenset({42})) is None
    )
    assert events_mod.normalize_update("main", other) is not None


def test_chat_kind_boundaries():
    kind = events_mod.chat_kind_for_peer
    assert [kind(None), kind(1), kind(0), kind(-1)] == [
        "unknown",
        "user",
        "group",
        "group",
    ]
    assert kind(-999_999_999_999) == "group"
    assert kind(-1_000_000_000_000) == "channel"


def _evt(**kw):
    base = {
        "account": "main",
        "name": "telegram.message_new",
        "chat_kind": "user",
        "peer_id": 7,
        "data": {"message": {"out": False}},
    }
    return base | kw


def test_event_filter_matches_each_dimension():
    filt = events_mod.EventFilter
    assert filt().matches({})
    assert filt(accounts=frozenset({"main"})).matches(_evt())
    assert not filt(accounts=frozenset({"alt"})).matches(_evt())
    assert filt(names=frozenset({"telegram.message_new"})).matches(_evt())
    assert not filt(names=frozenset({"telegram.pinned"})).matches(_evt())
    assert filt(kinds=frozenset({"user"})).matches(_evt())
    assert not filt(kinds=frozenset({"group"})).matches(_evt())
    assert filt(peers=frozenset({7})).matches(_evt())
    assert not filt(peers=frozenset({8})).matches(_evt())
    incoming = filt(incoming_only=True)
    assert incoming.matches(_evt())
    assert not incoming.matches(_evt(data={"message": {"out": True}}))
    assert incoming.matches(_evt(data={"ids": [1]}))
    assert incoming.matches(_evt(data=None))
    assert incoming.matches(_evt(data={"message": "out"}))


def test_event_filter_from_dict_keeps_only_well_typed_values():
    filt = events_mod.EventFilter.from_dict(
        {
            "accounts": ["main", 1],
            "names": ["telegram.pinned", None],
            "kinds": ["user", 2.0],
            "peers": [7, True, "8", -100],
            "incoming_only": 1,
        }
    )
    assert filt == events_mod.EventFilter(
        accounts=frozenset({"main"}),
        names=frozenset({"telegram.pinned"}),
        kinds=frozenset({"user"}),
        peers=frozenset({7, -100}),
        incoming_only=True,
    )
    assert events_mod.EventFilter.from_dict([1]) == events_mod.EventFilter()
    assert (
        events_mod.EventFilter.from_dict({"accounts": None}) == events_mod.EventFilter()
    )


def _append(store, seq_hint, **kw):
    return store.append(
        {
            "name": "telegram.message_new",
            "ts": "2026-12-06T10:00:00+00:00",
            "account": "main",
            "peer_id": 7,
            "chat_kind": "user",
            "pts": seq_hint,
            "data": {"message": {"id": seq_hint, "out": False}},
        }
        | kw
    )


def test_store_round_trip_without_a_database(env):
    store = events_mod.EventStore()
    assert store.latest_seq() == 0
    assert store.read_since(0) == ([], None)
    assert store.get_cursor("c") == 0
    assert store.list_dead_letters() == []
    store.delete_dead_letter(1)
    assert not store.path.exists()

    first = _append(store, 1)
    assert first["seq"] == 1 and first["event_id"] == "evt_main_1"
    assert list(first) == [
        "seq",
        "event_id",
        "name",
        "ts",
        "account",
        "peer_id",
        "chat_kind",
        "pts",
        "data",
    ]
    _append(store, 2, chat_kind="group")
    _append(store, 3)
    assert store.latest_seq() == 3
    items, gap = store.read_since(0, limit=1)
    assert [i["seq"] for i in items] == [1] and gap is None
    items, _ = store.read_since(
        0, filt=events_mod.EventFilter(kinds=frozenset({"group"}))
    )
    assert [i["seq"] for i in items] == [2]
    store.advance_cursor("c", 2)
    store.advance_cursor("c", 1)
    assert store.get_cursor("c") == 2
    assert store.get_cursor("other") == 0
    store.close()
    store.close()


def test_store_rolls_back_a_failed_append(env):
    store = events_mod.EventStore()
    _append(store, 1)
    with pytest.raises(KeyError):
        store.append({"name": "x", "ts": "t", "account": "main"})
    assert store.latest_seq() == 1
    assert _append(store, 2)["seq"] in {2, 3}
    store.close()


def test_store_gap_starts_only_past_the_ring(env):
    store = events_mod.EventStore(max_events=2)
    for idx in range(4):
        _append(store, idx + 1)
    assert store.read_since(0)[1] is None
    assert store.read_since(2)[1] is None
    assert store.read_since(1)[1] == 3
    assert [i["seq"] for i in store.read_since(1)[0]] == [3, 4]
    store.close()


def test_dead_letters_list_by_consumer_and_delete(env):
    store = events_mod.EventStore()
    evt = _append(store, 1)
    first = store.record_dead_letter("a", evt, "https://x/hook", "boom", 3)
    second = store.record_dead_letter("b", evt, "https://y/hook", "bang", 1)
    assert (first, second) == (1, 2)
    rows = store.list_dead_letters()
    assert [r["consumer"] for r in rows] == ["a", "b"]
    row = store.list_dead_letters("a")[0]
    assert list(row) == [
        "id",
        "consumer",
        "seq",
        "event_id",
        "target",
        "event",
        "error",
        "attempts",
        "created_at",
        "last_attempt_at",
    ]
    assert row["event"] == evt
    assert (row["id"], row["seq"], row["event_id"], row["target"]) == (
        1,
        1,
        "evt_main_1",
        "https://x/hook",
    )
    assert (row["error"], row["attempts"]) == ("boom", 3)
    assert row["created_at"] == row["last_attempt_at"]
    assert len(store.list_dead_letters(limit=1)) == 1
    store.delete_dead_letter(first)
    assert [r["id"] for r in store.list_dead_letters()] == [2]
    store.close()


def test_subscriber_drops_oldest_and_counts_lag():
    async def scenario():
        sub = events_mod._Subscriber(events_mod.EventFilter(), maxsize=2)
        for seq in range(1, 5):
            sub.offer({"seq": seq})
        assert sub.dropped == 2
        sub.drop_through(1)
        assert sub.dropped == 1
        sub.drop_through(2)
        assert sub.dropped == 0
        assert [sub.queue.get_nowait()["seq"] for _ in range(2)] == [3, 4]
        for seq in range(5, 5 + events_mod.SUBSCRIBER_QUEUE_MAX + 50):
            sub.offer({"seq": seq})
        assert (
            sub._dropped_seqs is None and sub.dropped > events_mod.SUBSCRIBER_QUEUE_MAX
        )
        sub.drop_through(sub.dropped_max_seq)
        assert sub.dropped == 0
        picky = events_mod._Subscriber(events_mod.EventFilter(kinds=frozenset({"x"})))
        picky.offer({"seq": 1, "chat_kind": "user"})
        assert picky.queue.empty()

    asyncio.run(scenario())


async def _until(check):
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def _session(sock, handshake: bytes):
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write(handshake)
    await writer.drain()
    return reader, writer


def test_socket_handshakes_backlog_lag_and_dedupe(env):
    store = events_mod.EventStore(max_events=2)
    for idx in range(4):
        _append(store, idx + 1)

    async def frame(reader):
        return json.loads(await reader.readline())

    async def scenario():
        bus = events_mod.EventBus(store)
        sock = await bus.start_unix(env / "ev.sock")
        assert oct(sock.stat().st_mode & 0o777) == "0o600"
        try:
            for bad in (b"\n", b"\xff\n", b"not json\n"):
                reader, writer = await _session(sock, bad)
                assert await reader.read() == b""
                writer.close()

            reader, writer = await _session(sock, b'{"since_seq": 1}\n')
            assert await frame(reader) == {"type": "gap", "oldest_seq": 3}
            assert [(await frame(reader))["seq"] for _ in range(2)] == [3, 4]
            bus.publish(store.read_since(2)[0][0])
            live = _append(store, 5)
            bus.publish(live)
            assert (await frame(reader))["seq"] == 5
            writer.close()
            await writer.wait_closed()

            await _until(lambda: not bus._subscribers)
            reader, writer = await _session(sock, b'{"since_seq": -1}\n')
            await _until(lambda: bus._subscribers)
            sub = next(iter(bus._subscribers))
            for _ in range(events_mod.SUBSCRIBER_QUEUE_MAX + 2):
                sub.offer(live)
            assert await frame(reader) == {"type": "lag", "dropped": 2}
            assert (await frame(reader))["seq"] == 5
            bus.publish(_append(store, 6))
            assert (await frame(reader))["seq"] == 6
            writer.close()
            await writer.wait_closed()

            for handshake in (b'{"since_seq": "3"}\n', b"[1, 2]\n"):
                reader, writer = await _session(sock, handshake)
                assert [(await frame(reader))["seq"] for _ in range(2)] == [5, 6]
                writer.close()
                await writer.wait_closed()
            await _until(lambda: not bus._subscribers)
        finally:
            await bus.close()
        assert not sock.exists()
        assert not bus._client_tasks

    asyncio.run(scenario())


def test_bus_close_cancels_connected_clients(env):
    store = events_mod.EventStore()

    async def scenario():
        bus = events_mod.EventBus(store)
        sock = await bus.start_unix(env / "ev.sock")
        reader, writer = await _session(sock, b"{}\n")
        await _until(lambda: bus._subscribers)
        assert len(bus._client_tasks) == 1
        await bus.close()
        assert not bus._client_tasks and not bus._subscribers
        assert await reader.read() == b""
        writer.close()
        await bus.close()

        for idx in range(1, 2001):
            _append(store, idx, data={"message": {"id": idx, "text": "x" * 1024}})
        bus = events_mod.EventBus(store)
        sock = await bus.start_unix(env / "ev2.sock")
        slow_r, slow_w = await asyncio.open_unix_connection(str(sock), limit=1024)
        slow_w.write(b'{"since_seq": 1780}\n')
        await slow_w.drain()
        slow_w.write_eof()
        await asyncio.sleep(0.25)
        slow_buf = await asyncio.wait_for(slow_r.read(), timeout=2.0)
        assert [json.loads(line)["seq"] for line in slow_buf.splitlines()] == list(
            range(1781, 2001)
        )
        slow_w.close()
        _, stalled = await _session(sock, b'{"since_seq": 0}\n')
        _, half_closed = await _session(sock, b'{"since_seq": 0}\n')
        half_closed.write_eof()
        active_r, active_w = await _session(sock, b'{"since_seq": 0}\n')
        await _until(lambda: len(bus._subscribers) >= 2)
        received = bytearray()

        async def drain_active():
            while chunk := await active_r.read(4096):
                received.extend(chunk)

        reader_task = asyncio.create_task(drain_active())
        await _until(lambda: len(received) > 0)
        await asyncio.wait_for(bus.close(), timeout=1.0)
        await asyncio.wait_for(reader_task, timeout=1.0)
        assert not bus._client_tasks and not bus._subscribers
        assert received and received.endswith(b"\n")
        for line in received.splitlines():
            assert "seq" in json.loads(line)
        for w in (stalled, half_closed, active_w):
            w.close()

    asyncio.run(scenario())


def test_socket_replay_paginates_past_1000_events(env):
    total = 1005
    store = events_mod.EventStore()
    for idx in range(1, total + 1):
        _append(store, idx)

    async def scenario():
        bus = events_mod.EventBus(store)
        sock = await bus.start_unix(env / "ev.sock")
        try:
            reader, writer = await _session(sock, b'{"since_seq": 0}\n')
            seqs = [
                json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))[
                    "seq"
                ]
                for _ in range(total)
            ]
            assert seqs == list(range(1, total + 1))
            writer.close()
            await writer.wait_closed()
        finally:
            await bus.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("backlog", [1005, 500])
def test_socket_replay_clears_replayed_queue_lag(env, monkeypatch, backlog):
    burst = events_mod.SUBSCRIBER_QUEUE_MAX + 44
    store = events_mod.EventStore()
    for idx in range(1, backlog + 1):
        _append(store, idx)

    async def scenario():
        bus = events_mod.EventBus(store)
        orig_write = events_mod._write_ndjson
        fired = False

        async def write_with_burst(writer, payload):
            nonlocal fired
            if not fired:
                fired = True
                for idx in range(backlog + 1, backlog + burst + 1):
                    bus.publish(_append(store, idx))
            await orig_write(writer, payload)

        monkeypatch.setattr(events_mod, "_write_ndjson", write_with_burst)
        sock = await bus.start_unix(env / "ev.sock")
        try:
            reader, writer = await _session(sock, b'{"since_seq": 0}\n')
            frames = [
                json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))
                for _ in range(backlog + burst)
            ]
            bus.publish(_append(store, backlog + burst + 1))
            frames.append(
                json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))
            )
            assert [f.get("seq") for f in frames] == list(range(1, backlog + burst + 2))
            writer.close()
            await writer.wait_closed()
        finally:
            await bus.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("max_events", "since_seq", "expected_ctrl", "first_seq"),
    [
        (200, 0, {"type": "lag", "dropped": 44}, 45),
        (200, 10, {"type": "lag", "dropped": 44}, 55),
        (270, 0, {"type": "gap", "oldest_seq": 31}, 31),
    ],
)
def test_socket_replay_pruned_store_preserves_queue_and_reports_loss(
    env, monkeypatch, max_events, since_seq, expected_ctrl, first_seq
):
    store = events_mod.EventStore(max_events=max_events)
    for idx in range(1, since_seq + 1):
        _append(store, idx)

    async def scenario():
        bus = events_mod.EventBus(store)
        orig_read = store.read_since
        fired = False

        def read_with_prune(seq=0, *, limit=100, filt=None):
            nonlocal fired
            result = orig_read(seq, limit=limit, filt=filt)
            if not fired:
                fired = True
                for idx in range(since_seq + 1, since_seq + 301):
                    bus.publish(_append(store, idx))
            return result

        monkeypatch.setattr(store, "read_since", read_with_prune)
        sock = await bus.start_unix(env / "ev.sock")
        try:
            reader, writer = await _session(
                sock, json.dumps({"since_seq": since_seq}).encode() + b"\n"
            )
            ctrl = json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))
            assert ctrl == expected_ctrl
            expected_seqs = list(range(first_seq, since_seq + 301))
            got = [
                json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))[
                    "seq"
                ]
                for _ in expected_seqs
            ]
            assert got == expected_seqs
            writer.close()
            await writer.wait_closed()
        finally:
            await bus.close()

    asyncio.run(scenario())


def test_socket_replay_filtered_catchup_sends_single_gap(env, monkeypatch):
    store = events_mod.EventStore(max_events=100)
    for idx in range(1, 151):
        _append(store, idx)

    async def scenario():
        bus = events_mod.EventBus(store)
        orig_read = store.read_since
        fired = False

        def read_with_burst(seq=0, *, limit=100, filt=None):
            nonlocal fired
            result = orig_read(seq, limit=limit, filt=filt)
            if not fired:
                fired = True
                for idx in range(151, 451):
                    bus.publish(_append(store, idx, chat_kind="group"))
                for idx in range(451, 551):
                    _append(store, idx)
            return result

        monkeypatch.setattr(store, "read_since", read_with_burst)
        sock = await bus.start_unix(env / "ev.sock")
        try:
            reader, writer = await _session(
                sock, b'{"since_seq": 1, "kinds": ["group"]}\n'
            )
            assert json.loads(
                await asyncio.wait_for(reader.readline(), timeout=2.0)
            ) == {"type": "gap", "oldest_seq": 51}
            assert json.loads(
                await asyncio.wait_for(reader.readline(), timeout=2.0)
            ) == {"type": "lag", "dropped": 44}
            got = [
                json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))[
                    "seq"
                ]
                for _ in range(256)
            ]
            assert got == list(range(195, 451))
            writer.close()
            await writer.wait_closed()
        finally:
            await bus.close()

    asyncio.run(scenario())


def test_webhook_url_validation():
    ok = events_mod.validate_webhook_url
    for url in (
        "https://example.com/hook",
        "http://127.0.0.1:9/h",
        "http://LOCALHOST/h",
        "http://[::1]/h",
    ):
        assert ok(url) == url
    for url in ("ftp://example.com/x", "https://", "example.com/hook"):
        with pytest.raises(ConfigError, match="invalid webhook url"):
            ok(url)
    with pytest.raises(ConfigError, match="cleartext"):
        ok("http://example.com/hook")


def test_sign_standard_webhook_accepts_raw_secrets():
    headers = events_mod.sign_standard_webhook("not base64!", "evt_1", 5, b"{}")
    assert headers["webhook-id"] == "evt_1"
    assert headers["webhook-timestamp"] == "5"
    assert headers["webhook-signature"].startswith("v1,")
    assert headers != events_mod.sign_standard_webhook("whsec_AAAA", "evt_1", 5, b"{}")


@pytest.fixture
def hook_server():
    statuses: list[int] = []
    seen: list[dict[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            seen.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(statuses.pop(0) if statuses else 204)
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/hook", statuses, seen
    finally:
        server.shutdown()
        server.server_close()


def test_deliver_webhook_statuses_and_headers(hook_server):
    url, statuses, seen = hook_server
    event = {"event_id": "evt_main_1", "seq": 1}
    assert events_mod.deliver_webhook(url, event) == 204
    assert "authorization" not in seen[0] and "webhook-id" not in seen[0]
    assert seen[0]["user-agent"] == "tgcli-events/1"
    assert seen[0]["content-type"] == "application/json"
    statuses.append(500)
    with pytest.raises(PolicyError, match=r"webhook returned HTTP 500"):
        events_mod.deliver_webhook(url, event, bearer_token="t", signing_secret="s")
    assert seen[1]["authorization"] == "Bearer t"
    assert seen[1]["webhook-id"] == "evt_main_1"
    with pytest.raises(ConfigError):
        events_mod.deliver_webhook("http://example.com/h", event)


def test_deliver_webhook_network_error(monkeypatch):
    def refuse(req, timeout):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(events_mod._NO_REDIRECT_OPENER, "open", refuse)
    with pytest.raises(PolicyError, match="webhook network error: refused"):
        events_mod.deliver_webhook("https://example.com/h", {"event_id": "e"})


def test_dispatch_retries_dead_letters_and_skips_filtered_tail(env, monkeypatch):
    store = events_mod.EventStore()
    for idx in range(3):
        _append(store, idx + 1, chat_kind="group" if idx == 2 else "user")
    calls: list[tuple[int, dict]] = []
    sleeps: list[float] = []
    monkeypatch.setattr(events_mod.time, "sleep", sleeps.append)

    def deliver(url, event, **kw):
        calls.append((event["seq"], kw))
        if event["seq"] == 2:
            raise PolicyError(f"down {len(calls)}")
        return 200

    summary = events_mod.dispatch_pending(
        store,
        consumer="c",
        url="https://example.com/h",
        filt=events_mod.EventFilter(kinds=frozenset({"user"})),
        bearer_token="b",
        signing_secret="s",
        max_retries=3,
        retry_delay=0.5,
        timeout=2.0,
        deliver=deliver,
    )
    assert summary == {
        "consumer": "c",
        "cursor_before": 0,
        "cursor_after": 2,
        "delivered": 1,
        "dead_lettered": 1,
        "gap_oldest_seq": None,
    }
    assert [seq for seq, _ in calls] == [1, 2, 2, 2]
    assert calls[0][1] == {"bearer_token": "b", "signing_secret": "s", "timeout": 2.0}
    assert sleeps == [0.5, 1.0]
    dead = store.list_dead_letters("c")[0]
    assert (dead["error"], dead["attempts"], dead["seq"]) == ("down 4", 3, 2)

    again = events_mod.dispatch_pending(
        store,
        consumer="c",
        url="https://example.com/h",
        filt=events_mod.EventFilter(kinds=frozenset({"user"})),
        deliver=deliver,
    )
    assert again["cursor_after"] == 3 and again["delivered"] == 0
    store.close()


def test_dispatch_single_attempt_without_sleep(env, monkeypatch):
    store = events_mod.EventStore()
    _append(store, 1)
    sleeps: list[float] = []
    monkeypatch.setattr(events_mod.time, "sleep", sleeps.append)

    def deliver(url, event, **kw):
        raise ValueError("nope")

    for retries, delay in ((0, 0.5), (2, 0.0)):
        store.advance_cursor("c", 0)
        events_mod.dispatch_pending(
            store,
            consumer=f"c{retries}",
            url="https://example.com/h",
            max_retries=retries,
            retry_delay=delay,
            deliver=deliver,
        )
    attempts = [d["attempts"] for d in store.list_dead_letters()]
    assert attempts == [1, 2]
    assert sleeps == []
    with pytest.raises(ConfigError):
        events_mod.dispatch_pending(store, consumer="c", url="ftp://x/y")
    store.close()
