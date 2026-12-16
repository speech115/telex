"""Tests verifying N_min RPC ceilings across reads, writes, inbox, and reuse."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake
from tgcli import cli, peer_index


class _CountingClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tgcli_session_name = "main"
        self.get_entity_calls: list[object] = []

    async def get_entity(self, ref):
        self.get_entity_calls.append(ref)
        return await super().get_entity(ref)

    async def __call__(self, request):
        self.call_requests.append(request)
        if isinstance(request, functions.messages.SendMessageRequest):
            return types.UpdateShortSentMessage(
                id=99,
                pts=1,
                pts_count=1,
                date=datetime(2026, 12, 16, tzinfo=UTC),
                out=True,
            )
        if isinstance(request, functions.messages.ReadHistoryRequest):
            return types.messages.AffectedMessages(pts=1, pts_count=0)
        if isinstance(request, functions.messages.ToggleDialogPinRequest):
            return True
        if isinstance(request, functions.account.UpdateProfileRequest):
            return self._me
        if isinstance(request, functions.messages.GetDiscussionMessageRequest):
            disc = types.Channel(
                id=500,
                title="Disc",
                photo=types.ChatPhotoEmpty(),
                date=datetime(2026, 12, 16, tzinfo=UTC),
                access_hash=555,
                megagroup=True,
            )
            root = types.Message(
                id=10,
                peer_id=types.PeerChannel(500),
                date=datetime(2026, 12, 16, tzinfo=UTC),
                message="root",
            )
            return SimpleNamespace(messages=[root], chats=[disc])
        return await super().__call__(request)


def test_cached_peer_writes_hit_single_rpc(config_env, monkeypatch, capsys) -> None:
    import json

    alice = types.User(
        id=101,
        access_hash=111,
        first_name="Alice",
        last_name="Smith",
        username="alice_u",
        contact=True,
    )
    bob = types.User(
        id=202,
        access_hash=222,
        first_name="New",
        username="alice_u",
        contact=False,
    )
    me = types.User(
        id=777, access_hash=777, first_name="Self", username="self_u", is_self=True
    )
    peer_index.record_entity("main", alice)
    peer_index.record_entity("main", me, is_self=True)
    fake = _CountingClient(entities={"@alice_u": bob, "alice_u": bob, "101": alice})
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "send", "101", "hi"]) == 0
    sent_id = json.loads(capsys.readouterr().out)
    assert sent_id["to"] == {"id": 101, "name": "Alice"}
    assert fake.get_entity_calls == []
    assert [type(r).__name__ for r in fake.call_requests] == ["SendMessageRequest"]

    fake.call_requests.clear()
    assert cli.main(["--json", "send", "777", "note"]) == 0
    sent_self = json.loads(capsys.readouterr().out)
    assert sent_self["to"] == {"id": 777, "name": "Saved Messages"}
    assert fake.get_entity_calls == []

    fake.call_requests.clear()
    assert cli.main(["--json", "dialog", "mark-read", "101"]) == 0
    capsys.readouterr()
    assert fake.get_entity_calls == []
    assert [type(r).__name__ for r in fake.call_requests] == ["ReadHistoryRequest"]

    fake.call_requests.clear()
    assert cli.main(["--json", "dialog", "pin", "101"]) == 0
    capsys.readouterr()
    assert fake.get_entity_calls == []
    assert [type(r).__name__ for r in fake.call_requests] == ["ToggleDialogPinRequest"]

    fake.call_requests.clear()
    assert cli.main(["--json", "send", "@alice_u", "hi"]) == 0
    sent_handle = json.loads(capsys.readouterr().out)
    assert sent_handle["to"]["id"] == 202
    assert fake.get_entity_calls == ["@alice_u"]

    fake.get_entity_calls.clear()
    assert cli.main(["--json", "send", "alice_u", "hi"]) == 0
    sent_bare = json.loads(capsys.readouterr().out)
    assert sent_bare["to"]["id"] == 202
    assert fake.get_entity_calls == ["alice_u"]


def test_read_me_skips_get_peer_dialogs_and_comments_of_skips_extra_resolve(
    config_env, monkeypatch, capsys
) -> None:
    me = types.User(
        id=777, access_hash=777, first_name="Self", username="self_u", is_self=True
    )
    chan = types.Channel(
        id=1234567890,
        title="News",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 12, 16, tzinfo=UTC),
        access_hash=333,
        username="news_c",
        broadcast=True,
    )
    peer_index.record_entity("main", me, is_self=True)
    peer_index.record_entity("main", chan)
    msg = SimpleNamespace(
        id=1,
        date=datetime(2026, 12, 16, tzinfo=UTC),
        text="note",
        raw_text="note",
        message="note",
        chat=me,
        sender=me,
        sender_id=777,
        out=True,
        media=None,
        entities=[],
        reply_to=None,
        reply_to_msg_id=None,
        fwd_from=None,
        reactions=None,
        grouped_id=None,
        edit_date=None,
        action=None,
        rich_message=None,
    )
    fake = _CountingClient(messages=[msg], entities={"me": me, "@news_c": chan}, me=me)
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "read", "me", "--limit", "5", "--live"]) == 0
    capsys.readouterr()
    assert not any(
        isinstance(r, functions.messages.GetPeerDialogsRequest)
        for r in fake.call_requests
    )

    fake.call_requests.clear()
    fake.get_entity_calls.clear()
    assert (
        cli.main(["--json", "read", "-1001234567890", "--comments-of", "5", "--live"])
        == 0
    )
    capsys.readouterr()
    assert fake.get_entity_calls == []
    assert [type(r).__name__ for r in fake.call_requests] == [
        "GetDiscussionMessageRequest"
    ]


def test_inbox_reuses_top_message_when_per_dialog_limit_is_one(
    config_env, monkeypatch, capsys
) -> None:
    alice = types.User(id=101, access_hash=111, first_name="Alice", username="alice_u")
    top = SimpleNamespace(
        id=42,
        date=datetime(2026, 12, 16, tzinfo=UTC),
        text="ping",
        raw_text="ping",
        message="ping",
        chat=alice,
        sender=alice,
        sender_id=101,
        out=False,
        media=None,
        entities=[],
        reply_to=None,
        reply_to_msg_id=None,
        fwd_from=None,
        reactions=None,
        grouped_id=None,
        edit_date=None,
        action=None,
        rich_message=None,
    )
    dlg = SimpleNamespace(
        id=101,
        name="Alice",
        entity=alice,
        input_entity=types.InputPeerUser(101, 111),
        unread_count=1,
        is_group=False,
        is_channel=False,
        date=top.date,
        message=top,
        dialog=SimpleNamespace(
            unread_mentions_count=0, read_inbox_max_id=40, read_outbox_max_id=40
        ),
    )
    fake = _CountingClient(dialogs=[dlg])
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "inbox", "--per-dialog-limit", "1"]) == 0
    capsys.readouterr()
    assert fake.iter_messages_calls == []


def test_session_reuse_keeps_cached_me() -> None:
    from tgcli import session as session_mod

    fake_tg = SimpleNamespace(
        _cached_me=types.User(id=1, first_name="Me"),
        is_connected=lambda: True,
    )

    async def _check() -> object:
        async with session_mod._reuse(fake_tg, "main", mutation_safe=False) as reused:  # type: ignore[arg-type]
            return reused._cached_me

    assert asyncio.run(_check()) is fake_tg._cached_me


def test_read_empty_username_chat_revalidates_moved_handle(
    config_env, monkeypatch, capsys
) -> None:
    import json

    alice = types.User(
        id=101, access_hash=111, first_name="Alice", username="alice_u", contact=True
    )
    bob = types.User(
        id=202, access_hash=222, first_name="Bob", username="alice_u", contact=False
    )
    peer_index.record_entity("main", alice)
    fake = _CountingClient(messages=[], entities={"@alice_u": bob})
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "read", "@alice_u", "--limit", "5", "--live"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dialog"]["id"] == 202
    assert fake.get_entity_calls == ["@alice_u"]


def test_profile_set_invalidates_cached_me(config_env, monkeypatch, capsys) -> None:
    monkeypatch.setenv("TGCLI_READONLY", "0")
    me = types.User(id=777, access_hash=777, first_name="Old", is_self=True)
    fake = _CountingClient(me=me)
    fake._cached_me = me
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "profile", "set", "--first-name", "New"]) == 0
    capsys.readouterr()
    assert fake._cached_me is None
