from __future__ import annotations

import asyncio
import datetime as dt
import json
from datetime import UTC, datetime, timedelta

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types
from telethon.tl.types.updates import Difference, DifferenceTooLong, State

from tests.conftest import FakeClient, make_session_fake, ns
from tests.fakes.archive import (
    archive_client,
    archive_dialog,
    archive_user,
    block_telegram_session,
    seed_search_corpus,
)
from tgcli import events as events_mod, serve
from tgcli.archive import (
    changes as changes_mod,
    changes_cursor,
    dialogs_cache,
    fast_read,
    live_push,
    store as store_mod,
    sync as sync_mod,
)
from tgcli.archive.changes_cursor import ChangesCursor
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd

WHEN = dt.datetime(2026, 7, 6, 10, 0, tzinfo=dt.UTC)
READ_AT = dt.datetime(2026, 7, 6, 10, 5, 30, tzinfo=dt.UTC)

ARCHIVE_CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""


def _msg(mid: int, *, out: bool = False, text: str = "hi", topic: int | None = None):
    return ns(
        id=mid,
        date=WHEN + dt.timedelta(minutes=mid),
        sender_id=42 if out else 7,
        sender=ns(first_name="Me" if out else "Alice", last_name=None, username="u"),
        text=text,
        media=None,
        reply_to_msg_id=None,
        out=out,
        topic=topic,
    )


def _seed_archive_env(tmp_path, monkeypatch, *, age_seconds: int = 5):
    cfg = tmp_path / "config.toml"
    cfg.write_text(ARCHIVE_CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        synced_at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
        with conn:
            store_mod.upsert_message(
                conn,
                7,
                {
                    "id": 1,
                    "date": "2026-01-02T00:00:00+00:00",
                    "text": "incoming read",
                    "from": {"id": 7},
                    "outgoing": False,
                },
            )
            store_mod.upsert_message(
                conn,
                7,
                {
                    "id": 2,
                    "date": "2026-01-03T00:00:00+00:00",
                    "text": "incoming unread",
                    "from": {"id": 7},
                    "outgoing": False,
                },
            )
            store_mod.upsert_message(
                conn,
                7,
                {
                    "id": 3,
                    "date": "2026-01-04T00:00:00+00:00",
                    "text": "outgoing read",
                    "from": {"id": 42},
                    "outgoing": True,
                },
            )
            store_mod.upsert_message(
                conn,
                7,
                {
                    "id": 4,
                    "date": "2026-01-05T00:00:00+00:00",
                    "text": "outgoing unread",
                    "from": {"id": 42},
                    "outgoing": True,
                },
            )
            store_mod.upsert_message(
                conn,
                -1001234,
                {
                    "id": 10,
                    "date": "2026-01-04T00:00:00+00:00",
                    "text": "channel post",
                    "from": {"id": 1},
                    "outgoing": True,
                },
            )
            store_mod.upsert_sync_state(
                conn,
                7,
                oldest_id=1,
                newest_id=4,
                more=False,
                kind="user",
                title="Alice",
                username="alice",
                chat_ref="@alice",
            )
            store_mod.upsert_sync_state(
                conn,
                -1001234,
                oldest_id=10,
                newest_id=10,
                more=False,
                kind="channel",
                title="News",
                username="news",
                chat_ref="@news",
            )
            conn.execute(
                "INSERT OR REPLACE INTO account_sync (id, last_sync_at, gap_json) "
                "VALUES (1, ?, NULL)",
                (synced_at,),
            )
    finally:
        conn.close()


@pytest.mark.real_sqlite
def test_dialogs_exposes_persists_and_migrates_watermarks(
    tmp_path, monkeypatch, capsys
):
    _seed_archive_env(tmp_path, monkeypatch)
    capsys.readouterr()

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            conn.execute(
                "CREATE TABLE dialogs_cache ("
                "peer_id INTEGER PRIMARY KEY, rank INTEGER NOT NULL, "
                "name TEXT NOT NULL, kind TEXT NOT NULL, username TEXT, "
                "unread INTEGER NOT NULL DEFAULT 0, "
                "mentions INTEGER NOT NULL DEFAULT 0, "
                "last_message_at TEXT, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE dialogs_cache_meta ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "updated_at TEXT NOT NULL, fetched_limit INTEGER NOT NULL, "
                "has_more INTEGER NOT NULL)"
            )
            now = datetime.now(UTC).isoformat()
            conn.execute(
                "INSERT INTO dialogs_cache VALUES "
                "(7, 0, 'Alice', 'user', 'alice', 1, 0, ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO dialogs_cache_meta VALUES (1, ?, 10, 0)",
                (now,),
            )
    finally:
        conn.close()

    alice = archive_user(user_id=7, username="alice", first="Alice")
    dlg = archive_dialog(alice)
    dlg.unread_count = 1
    dlg.dialog = ns(
        unread_mentions_count=0,
        read_inbox_max_id=1,
        read_outbox_max_id=3,
    )
    make_session_fake(monkeypatch, archive_client(dialogs=[dlg]))

    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    live = json.loads(capsys.readouterr().out)
    assert "source" not in live
    assert live["dialogs"][0]["read_inbox_max_id"] == 1
    assert live["dialogs"][0]["read_outbox_max_id"] == 3

    block_telegram_session(monkeypatch)
    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    cached = json.loads(capsys.readouterr().out)
    assert cached["source"] == "archive"
    assert cached["dialogs"][0]["read_inbox_max_id"] == 1
    assert cached["dialogs"][0]["read_outbox_max_id"] == 3


def test_read_live_derives_read_state_for_dm_broadcast_and_topic(
    config_env, monkeypatch, capsys
):
    alice = types.User(id=7, access_hash=70, first_name="Alice", username="alice")
    messages = [
        _msg(4, out=True, text="out unread"),
        _msg(3, out=True, text="out read"),
        _msg(2, out=False, text="in unread"),
        _msg(1, out=False, text="in read"),
    ]
    peer_dialogs = ns(
        dialogs=[ns(read_inbox_max_id=1, read_outbox_max_id=3)],
        messages=[],
        chats=[],
        users=[],
    )
    client = FakeClient(
        entities={"@alice": alice},
        messages=messages,
        peer_dialogs=peer_dialogs,
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "read", "@alice", "--limit", "10"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dialog"]["read_inbox_max_id"] == 1
    assert payload["dialog"]["read_outbox_max_id"] == 3
    by_id = {m["id"]: m["read"] for m in payload["messages"]}
    assert by_id == {1: True, 2: False, 3: True, 4: False}
    assert any(
        isinstance(req, functions.messages.GetPeerDialogsRequest)
        for req in client.call_requests
    )

    channel = types.Channel(
        id=1234,
        title="News",
        photo=types.ChatPhotoEmpty(),
        date=WHEN,
        access_hash=99,
        broadcast=True,
        username="news",
    )
    chan_client = FakeClient(
        entities={"@news": channel},
        messages=[_msg(20, out=True, text="post"), _msg(10, out=False, text="old")],
        peer_dialogs=ns(
            dialogs=[ns(read_inbox_max_id=15, read_outbox_max_id=20)],
            messages=[],
            chats=[],
            users=[],
        ),
    )
    make_session_fake(monkeypatch, chan_client)
    assert main(["--json", "read", "@news", "--limit", "10"]) == 0
    chan_payload = json.loads(capsys.readouterr().out)
    chan_by_id = {m["id"]: m["read"] for m in chan_payload["messages"]}
    assert chan_by_id == {20: None, 10: True}

    forum = types.Channel(
        id=5678,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=WHEN,
        access_hash=88,
        megagroup=True,
        username="forum",
    )
    topic_client = FakeClient(
        entities={"@forum": forum},
        messages=[_msg(5, out=True, text="in topic", topic=100)],
        peer_dialogs=ns(
            dialogs=[ns(read_inbox_max_id=10, read_outbox_max_id=10)],
            messages=[],
            chats=[],
            users=[],
        ),
    )
    make_session_fake(monkeypatch, topic_client)
    assert main(["--json", "read", "@forum", "--topic", "100"]) == 0
    topic_payload = json.loads(capsys.readouterr().out)
    assert topic_payload["dialog"]["read_inbox_max_id"] is None
    assert topic_payload["dialog"]["read_outbox_max_id"] is None
    assert topic_payload["messages"][0]["read"] is None
    assert topic_client.call_requests == []


@pytest.mark.real_sqlite
def test_archive_fast_read_derives_read_without_polluting_stored_payload_or_revisions(
    tmp_path, monkeypatch, capsys
):
    _seed_archive_env(tmp_path, monkeypatch)
    capsys.readouterr()

    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": 7,
                "name": "Alice",
                "kind": "user",
                "username": "alice",
                "unread": 1,
                "mentions": 0,
                "last_message_at": "2026-01-05T00:00:00+00:00",
                "read_inbox_max_id": 1,
                "read_outbox_max_id": 3,
            },
            {
                "id": -1001234,
                "name": "News",
                "kind": "channel",
                "username": "news",
                "unread": 0,
                "mentions": 0,
                "last_message_at": "2026-01-04T00:00:00+00:00",
                "read_inbox_max_id": 10,
                "read_outbox_max_id": 10,
            },
        ],
        fetched_limit=10,
        has_more=False,
    )

    block_telegram_session(monkeypatch)
    assert main(["--json", "read", "@alice", "--limit", "10"]) == 0
    dm = json.loads(capsys.readouterr().out)
    assert dm["source"] == "archive"
    assert dm["dialog"]["read_inbox_max_id"] == 1
    assert dm["dialog"]["read_outbox_max_id"] == 3
    assert {m["id"]: m["read"] for m in dm["messages"]} == {
        1: True,
        2: False,
        3: True,
        4: False,
    }

    assert main(["--json", "read", "@news", "--limit", "10"]) == 0
    chan = json.loads(capsys.readouterr().out)
    assert chan["source"] == "archive"
    assert chan["messages"][0]["read"] is None

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        revs_before = conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        with conn:
            dialogs_cache.mark_read(conn, 7, still_unread_count=0, max_id=2)
            dialogs_cache.mark_outbox_read(conn, 7, max_id=4)
        revs_after = conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        assert revs_after == revs_before
        payloads = [
            json.loads(row[0])
            for row in conn.execute("SELECT payload FROM messages").fetchall()
        ]
        assert all("read" not in payload for payload in payloads)
    finally:
        conn.close()

    assert main(["--json", "read", "@alice", "--limit", "10"]) == 0
    dm_after = json.loads(capsys.readouterr().out)
    assert {m["id"]: m["read"] for m in dm_after["messages"]} == {
        1: True,
        2: True,
        3: True,
        4: True,
    }


@pytest.mark.real_sqlite
def test_live_push_and_listener_apply_inbox_and_outbox_monotonically(
    tmp_path, monkeypatch, capsys
):
    _seed_archive_env(tmp_path, monkeypatch)
    capsys.readouterr()

    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": 7,
                "name": "Alice",
                "kind": "user",
                "username": "alice",
                "unread": 2,
                "mentions": 0,
                "last_message_at": "2026-01-05T00:00:00+00:00",
                "read_inbox_max_id": 1,
                "read_outbox_max_id": 3,
            },
            {
                "id": -1000000000055,
                "name": "Team",
                "kind": "group",
                "username": None,
                "unread": 5,
                "mentions": 0,
                "last_message_at": "2026-01-05T00:00:00+00:00",
                "read_inbox_max_id": 10,
                "read_outbox_max_id": 20,
            },
        ],
        fetched_limit=10,
        has_more=False,
    )

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        cursor = ChangesCursor(pts=100, qts=1, date=1_735_689_600, seq=1)
        store_mod.write_account_sync(conn, changes_cursor=changes_cursor.encode(cursor))
        conn.commit()
    finally:
        conn.close()

    assert (
        live_push.apply_push(
            "main",
            types.UpdateReadHistoryInbox(
                peer=types.PeerUser(7),
                max_id=2,
                still_unread_count=0,
                pts=101,
                pts_count=1,
            ),
            frozenset(),
        )
        == "applied"
    )
    assert (
        live_push.apply_push(
            "main",
            types.UpdateReadHistoryOutbox(
                peer=types.PeerUser(7),
                max_id=4,
                pts=102,
                pts_count=1,
            ),
            frozenset(),
        )
        == "applied"
    )
    assert (
        live_push.apply_push(
            "main",
            types.UpdateReadHistoryOutbox(
                peer=types.PeerUser(7),
                max_id=2,
                pts=103,
                pts_count=1,
            ),
            frozenset(),
        )
        == "applied"
    )
    assert (
        live_push.apply_push(
            "main",
            types.UpdateReadChannelInbox(
                channel_id=55,
                max_id=15,
                still_unread_count=1,
                pts=1,
            ),
            frozenset(),
        )
        == "applied"
    )
    assert (
        live_push.apply_push(
            "main",
            types.UpdateReadChannelOutbox(channel_id=55, max_id=25),
            frozenset(),
        )
        == "applied"
    )
    assert (
        live_push.apply_push(
            "main",
            types.UpdateReadChannelOutbox(channel_id=55, max_id=18),
            frozenset(),
        )
        == "applied"
    )

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        dm_wm = dialogs_cache.get_watermarks(conn, 7)
        assert dm_wm is not None
        assert dm_wm.read_inbox_max_id == 2
        assert dm_wm.read_outbox_max_id == 4
        ch_wm = dialogs_cache.get_watermarks(conn, -1000000000055)
        assert ch_wm is not None
        assert ch_wm.read_inbox_max_id == 15
        assert ch_wm.read_outbox_max_id == 25
        acct = store_mod.read_account_sync(conn)
        assert changes_cursor.decode(acct["changes_cursor"]).pts == 103
    finally:
        conn.close()

    listener = serve.Listener("main", ["--account", "main"])
    asyncio.run(
        listener._push_archive(
            types.UpdateReadChannelOutbox(channel_id=55, max_id=30),
            now=10.0,
        )
    )
    assert listener.first is None
    assert listener.last is None
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        ch_wm = dialogs_cache.get_watermarks(conn, -1000000000055)
        assert ch_wm is not None and ch_wm.read_outbox_max_id == 30
    finally:
        conn.close()


@pytest.mark.real_sqlite
def test_archive_sync_maps_and_applies_read_inbox_and_outbox(
    tmp_path, monkeypatch, capsys
):
    _seed_archive_env(tmp_path, monkeypatch)
    capsys.readouterr()

    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": 7,
                "name": "Alice",
                "kind": "user",
                "username": "alice",
                "unread": 3,
                "mentions": 0,
                "last_message_at": "2026-01-05T00:00:00+00:00",
                "read_inbox_max_id": 1,
                "read_outbox_max_id": 2,
            },
            {
                "id": -1000000000077,
                "name": "Group",
                "kind": "group",
                "username": None,
                "unread": 4,
                "mentions": 0,
                "last_message_at": "2026-01-05T00:00:00+00:00",
                "read_inbox_max_id": 5,
                "read_outbox_max_id": 6,
            },
        ],
        fetched_limit=10,
        has_more=False,
    )

    class DiffClient:
        async def __call__(self, request):
            return Difference(
                new_messages=[],
                new_encrypted_messages=[],
                other_updates=[
                    types.UpdateReadHistoryInbox(
                        peer=types.PeerUser(7),
                        max_id=10,
                        still_unread_count=0,
                        pts=2,
                        pts_count=1,
                    ),
                    types.UpdateReadHistoryOutbox(
                        peer=types.PeerUser(7),
                        max_id=12,
                        pts=3,
                        pts_count=1,
                    ),
                    types.UpdateReadChannelInbox(
                        channel_id=77,
                        max_id=20,
                        still_unread_count=1,
                        pts=4,
                    ),
                    types.UpdateReadChannelOutbox(channel_id=77, max_id=22),
                ],
                chats=[],
                users=[],
                state=State(pts=4, qts=0, date=WHEN, seq=1, unread_count=0),
            )

    doc, _cursor, _reqs = asyncio.run(
        changes_mod.once(
            DiffClient(),
            ChangesCursor(pts=1, qts=0, date=0, seq=0),
            private_deletes=True,
        )
    )
    assert [(e["type"], e["peer"], e["max_id"]) for e in doc["events"]] == [
        ("read_inbox", 7, 10),
        ("read_outbox", 7, 12),
        ("read_inbox", -1000000000077, 20),
        ("read_outbox", -1000000000077, 22),
    ]

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        sync_mod.apply_events(conn, doc["events"])
        dm_wm = dialogs_cache.get_watermarks(conn, 7)
        ch_wm = dialogs_cache.get_watermarks(conn, -1000000000077)
        assert dm_wm is not None
        assert (dm_wm.read_inbox_max_id, dm_wm.read_outbox_max_id) == (10, 12)
        assert ch_wm is not None
        assert (ch_wm.read_inbox_max_id, ch_wm.read_outbox_max_id) == (20, 22)
    finally:
        conn.close()


def test_events_normalize_read_outbox_and_respects_deny_chats():
    dm_outbox = types.UpdateReadHistoryOutbox(
        peer=types.PeerUser(7), max_id=42, pts=10, pts_count=1
    )
    evt = events_mod.normalize_update("main", dm_outbox, deny_chats=frozenset({999}))
    assert evt is not None
    assert evt["name"] == "telegram.read_outbox"
    assert evt["peer_id"] == 7
    assert evt["chat_kind"] == "user"
    assert evt["pts"] == 10
    assert evt["data"] == {"max_id": 42}

    ch_outbox = types.UpdateReadChannelOutbox(channel_id=5, max_id=88)
    ch_evt = events_mod.normalize_update("main", ch_outbox, deny_chats=frozenset())
    assert ch_evt is not None
    assert ch_evt["name"] == "telegram.read_outbox"
    assert ch_evt["peer_id"] == -1000000000005
    assert ch_evt["chat_kind"] == "channel"
    assert ch_evt["pts"] is None
    assert ch_evt["data"] == {"max_id": 88}

    denied = types.UpdateReadHistoryOutbox(
        peer=types.PeerUser(999), max_id=1, pts=11, pts_count=1
    )
    assert (
        events_mod.normalize_update("main", denied, deny_chats=frozenset({999})) is None
    )
    service = types.UpdateReadHistoryOutbox(
        peer=types.PeerUser(777000), max_id=1, pts=12, pts_count=1
    )
    assert events_mod.normalize_update("main", service, deny_chats=frozenset()) is None


@pytest.mark.parametrize(
    ("outbox_result", "expected_read_by"),
    [
        (
            types.OutboxReadDate(date=READ_AT),
            {"status": "ok", "read_at": READ_AT.isoformat()},
        ),
        (
            types.OutboxReadDate(date=None),
            {"status": "unread"},
        ),
        (
            telethon_errors.BadRequestError(
                request=None, message="MESSAGE_NOT_READ", code=400
            ),
            {"status": "unread"},
        ),
        (
            telethon_errors.UserPrivacyRestrictedError(request=None),
            {"status": "unavailable", "reason": "privacy_restricted"},
        ),
        (
            telethon_errors.BadRequestError(
                request=None, message="YOUR_PRIVACY_RESTRICTED", code=400
            ),
            {"status": "unavailable", "reason": "own_privacy_restricted"},
        ),
        (
            telethon_errors.MsgTooOldError(request=None),
            {"status": "unavailable", "reason": "expired"},
        ),
    ],
)
def test_message_read_by_outgoing_dm_outcomes(
    config_env, monkeypatch, capsys, outbox_result, expected_read_by
):
    alice = types.User(id=7, access_hash=70, first_name="Alice", username="alice")
    client = FakeClient(
        entities={"@alice": alice},
        messages=[_msg(42, out=True, text="ping")],
        peer_dialogs=ns(
            dialogs=[ns(read_inbox_max_id=10, read_outbox_max_id=42)],
            messages=[],
            chats=[],
            users=[],
        ),
        outbox_read_date=outbox_result,
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "message", "@alice", "42", "--read-by"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["message"]["read"] is True
    assert payload["read_by"] == expected_read_by
    assert any(
        isinstance(req, functions.messages.GetOutboxReadDateRequest)
        for req in client.call_requests
    )


def test_message_read_by_skips_rpc_for_incoming_dm_broadcast_and_saved(
    config_env, monkeypatch, capsys
):
    alice = types.User(id=7, access_hash=70, first_name="Alice", username="alice")
    incoming_client = FakeClient(
        entities={"@alice": alice},
        messages=[_msg(42, out=False, text="hello")],
    )
    make_session_fake(monkeypatch, incoming_client)
    assert main(["--json", "message", "@alice", "42", "--read-by"]) == 0
    inc = json.loads(capsys.readouterr().out)
    assert inc["read_by"] == {"status": "not_applicable", "reason": "incoming_message"}
    assert not any(
        isinstance(
            req,
            (
                functions.messages.GetOutboxReadDateRequest,
                functions.messages.GetMessageReadParticipantsRequest,
            ),
        )
        for req in incoming_client.call_requests
    )

    me = types.User(id=42, access_hash=420, is_self=True, first_name="Me")
    saved_client = FakeClient(
        entities={"me": me},
        messages=[_msg(10, out=True, text="note")],
    )
    make_session_fake(monkeypatch, saved_client)
    assert main(["--json", "message", "me", "10", "--read-by"]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["read_by"] == {"status": "not_applicable", "reason": "saved_messages"}

    channel = types.Channel(
        id=1234,
        title="News",
        photo=types.ChatPhotoEmpty(),
        date=WHEN,
        access_hash=99,
        broadcast=True,
        username="news",
    )
    chan_client = FakeClient(
        entities={"@news": channel},
        messages=[_msg(20, out=True, text="post")],
    )
    make_session_fake(monkeypatch, chan_client)
    assert main(["--json", "message", "@news", "20", "--read-by"]) == 0
    chan = json.loads(capsys.readouterr().out)
    assert chan["read_by"] == {
        "status": "not_applicable",
        "reason": "broadcast_channel",
    }


@pytest.mark.parametrize(
    ("participants_result", "expected_read_by"),
    [
        (
            [types.ReadParticipantDate(user_id=101, date=READ_AT), 202],
            {
                "status": "ok",
                "participants": [
                    {"user_id": 101, "read_at": READ_AT.isoformat()},
                    {"user_id": 202, "read_at": None},
                ],
            },
        ),
        (
            telethon_errors.ChatTooBigError(request=None),
            {"status": "unavailable", "reason": "chat_too_big"},
        ),
        (
            telethon_errors.MsgTooOldError(request=None),
            {"status": "unavailable", "reason": "expired"},
        ),
    ],
)
def test_message_read_by_group_outcomes(
    config_env, monkeypatch, capsys, participants_result, expected_read_by
):
    group = types.Channel(
        id=5555,
        title="Team",
        photo=types.ChatPhotoEmpty(),
        date=WHEN,
        access_hash=55,
        megagroup=True,
        username="team",
    )
    client = FakeClient(
        entities={"@team": group},
        messages=[_msg(7, out=True, text="standup"), _msg(6, out=False, text="prev")],
        peer_dialogs=ns(
            dialogs=[ns(read_inbox_max_id=6, read_outbox_max_id=7)],
            messages=[],
            chats=[],
            users=[],
        ),
        read_participants=participants_result,
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "message", "@team", "7", "--context", "1", "--read-by"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["message"]["read"] is True
    assert payload["context"][0]["read"] is True
    assert payload["read_by"] == expected_read_by
    assert any(
        isinstance(req, functions.messages.GetMessageReadParticipantsRequest)
        for req in client.call_requests
    )


def test_run_aborting_errors_are_reraised_not_swallowed(
    config_env, monkeypatch, capsys
):
    alice = types.User(id=7, access_hash=70, first_name="Alice", username="alice")
    flood_wm = FakeClient(
        entities={"@alice": alice},
        messages=[_msg(42, out=True, text="ping")],
        peer_dialogs=telethon_errors.FloodWaitError(request=None, capture=15),
    )
    make_session_fake(monkeypatch, flood_wm)
    assert main(["--json", "read", "@alice", "--limit", "5"]) == 5
    err = json.loads(capsys.readouterr().out)["error"]
    assert err["code"] == "FLOOD_WAIT"
    assert err["retry_after"] == 15

    flood_read_by = FakeClient(
        entities={"@alice": alice},
        messages=[_msg(42, out=True, text="ping")],
        outbox_read_date=telethon_errors.FloodWaitError(request=None, capture=25),
    )
    make_session_fake(monkeypatch, flood_read_by)
    assert main(["--json", "message", "@alice", "42", "--read-by"]) == 5
    err2 = json.loads(capsys.readouterr().out)["error"]
    assert err2["code"] == "FLOOD_WAIT"
    assert err2["retry_after"] == 25


def test_difference_too_long_refreshes_and_invalidates_cached_watermarks(
    tmp_path, monkeypatch, capsys
):
    _seed_archive_env(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.upsert_message(
                conn,
                7,
                {
                    "id": 10,
                    "date": "2026-01-02T00:05:00+00:00",
                    "text": "outgoing to alice",
                    "outgoing": True,
                    "from": {"id": 999, "name": "Me", "username": "me"},
                },
            )
            store_mod.upsert_sync_state(
                conn,
                7,
                oldest_id=1,
                newest_id=10,
                more=False,
                kind="user",
                title="Alice",
                username="alice",
                chat_ref="@alice",
                touch_sync=True,
            )
            store_mod.upsert_message(
                conn,
                8,
                {
                    "id": 20,
                    "date": "2026-01-02T00:06:00+00:00",
                    "text": "outgoing to bob",
                    "outgoing": True,
                    "from": {"id": 999, "name": "Me", "username": "me"},
                },
            )
            store_mod.upsert_sync_state(
                conn,
                8,
                oldest_id=20,
                newest_id=20,
                more=False,
                kind="user",
                title="Bob",
                username="bob",
                chat_ref="@bob",
                touch_sync=True,
            )
            cursor = ChangesCursor(pts=10, qts=1, date=1_735_689_600, seq=1)
            store_mod.write_account_sync(
                conn, changes_cursor=changes_cursor.encode(cursor), touch_sync=True
            )
    finally:
        conn.close()

    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": 7,
                "name": "Alice",
                "kind": "user",
                "username": "alice",
                "unread": 1,
                "mentions": 0,
                "last_message_at": "2026-01-02T00:05:00+00:00",
                "read_inbox_max_id": 1,
                "read_outbox_max_id": 5,
            },
            {
                "id": 8,
                "name": "Bob",
                "kind": "user",
                "username": "bob",
                "unread": 0,
                "mentions": 0,
                "last_message_at": "2026-01-02T00:06:00+00:00",
                "read_inbox_max_id": 19,
                "read_outbox_max_id": 15,
            },
        ],
        fetched_limit=50,
        has_more=False,
    )

    alice = archive_user(user_id=7, username="alice", first="Alice")
    refreshed_alice = ns(
        id=7,
        name="Alice",
        is_channel=False,
        is_group=False,
        entity=alice,
        unread_count=0,
        message=ns(id=10, date=WHEN),
        dialog=ns(
            unread_mentions_count=0,
            read_inbox_max_id=1,
            read_outbox_max_id=10,
        ),
        date=WHEN,
    )

    class _TooLongClient(FakeClient):
        async def __call__(self, request):
            self.call_requests.append(request)
            if isinstance(request, functions.updates.GetDifferenceRequest):
                return DifferenceTooLong(pts=99)
            if isinstance(request, functions.updates.GetStateRequest):
                return State(pts=99, qts=1, date=WHEN, seq=2, unread_count=0)
            return await super().__call__(request)

    tg = _TooLongClient(dialogs=[refreshed_alice], entities={7: alice})
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        asyncio.run(
            sync_mod.sync_archive(
                tg,
                conn,
                account_user_id=999,
                max_events=100,
                max_dialogs=10,
                max_media=0,
                account_alias="main",
                account_dir=archive_cmd.db_path("main").parent,
            )
        )
    finally:
        conn.close()

    block_telegram_session(monkeypatch)
    assert main(["--json", "read", "@alice", "--limit", "5"]) == 0
    alice_payload = json.loads(capsys.readouterr().out)
    assert alice_payload["source"] == "archive"
    assert alice_payload["dialog"]["read_outbox_max_id"] == 10
    by_id = {item["id"]: item for item in alice_payload["messages"]}
    assert by_id[10]["read"] is True

    assert main(["--json", "read", "@bob", "--limit", "5"]) == 0
    bob_payload = json.loads(capsys.readouterr().out)
    assert bob_payload["source"] == "archive"
    assert bob_payload["dialog"]["read_inbox_max_id"] is None
    assert bob_payload["dialog"]["read_outbox_max_id"] is None
    assert bob_payload["messages"][0]["read"] is None


def test_fast_read_group_with_stale_dialogs_cache_and_no_listener_returns_read_null(
    tmp_path, monkeypatch, capsys
):
    _seed_archive_env(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    group_id = -1005555
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.add_scope(
                conn,
                peer_id=group_id,
                kind="group",
                title="Team",
                username="team",
                chat_ref="@team",
            )
            store_mod.upsert_message(
                conn,
                group_id,
                {
                    "id": 10,
                    "date": "2026-01-02T00:05:00+00:00",
                    "text": "outgoing group msg",
                    "outgoing": True,
                    "from": {"id": 999, "name": "Me", "username": "me"},
                },
            )
            store_mod.upsert_sync_state(
                conn,
                group_id,
                oldest_id=10,
                newest_id=10,
                more=False,
                kind="group",
                title="Team",
                username="team",
                chat_ref="@team",
                touch_sync=True,
            )
    finally:
        conn.close()

    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": group_id,
                "name": "Team",
                "kind": "group",
                "username": "team",
                "unread": 0,
                "mentions": 0,
                "last_message_at": "2026-01-02T00:05:00+00:00",
                "read_inbox_max_id": 9,
                "read_outbox_max_id": 5,
            }
        ],
        fetched_limit=50,
        has_more=False,
    )
    stale_ts = (
        datetime.now(UTC)
        - timedelta(seconds=dialogs_cache.DIALOGS_CACHE_FRESH_SECONDS + 60)
    ).isoformat()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            conn.execute(
                "UPDATE dialogs_cache_meta SET updated_at = ? WHERE id = 1", (stale_ts,)
            )
            conn.execute(
                "UPDATE dialogs_cache SET updated_at = ? WHERE peer_id = ?",
                (stale_ts, group_id),
            )
    finally:
        conn.close()

    result = fast_read.try_read("main", "@team", limit=5, listener_live=False)
    assert result is not None
    assert result["source"] == "archive"
    assert result["dialog"]["read_outbox_max_id"] is None
    assert result["messages"][0]["read"] is None
