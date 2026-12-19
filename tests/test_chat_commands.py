"""CLI-seam tests for `tg chat` and `tg invite` commands."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex.cli import main
from telex.commands.chat import extract_invite_hash
from tests.conftest import FakeClient, make_session_fake


class _ChatFake(FakeClient):
    def __init__(self, *, handler, **kwargs):
        super().__init__(**kwargs)
        self._handler = handler

    async def __call__(self, request):
        self.call_requests.append(request)
        return self._handler(request)

    async def get_input_entity(self, ref):
        entity = await self.get_entity(ref)
        if isinstance(entity, types.Channel):
            return types.InputPeerChannel(entity.id, entity.access_hash or 0)
        if isinstance(entity, types.Chat):
            return types.InputPeerChat(entity.id)
        return types.InputPeerUser(entity.id, entity.access_hash or 0)


def _channel(cid: int = 1001, title: str = "Rockstar") -> types.Channel:
    return types.Channel(
        id=cid,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        access_hash=555,
        broadcast=True,
    )


def _group(gid: int = 2002, title: str = "Team") -> types.Chat:
    return types.Chat(
        id=gid,
        title=title,
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        version=1,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://t.me/+lHu0wi0fdkE4NDFi", "lHu0wi0fdkE4NDFi"),
        ("https://t.me/+lHu0wi0fdkE4NDFi?isOverlayRedirect=1", "lHu0wi0fdkE4NDFi"),
        ("t.me/joinchat/AbCdEf1234", "AbCdEf1234"),
        ("tg://join?invite=XyZ987654", "XyZ987654"),
        ("+lHu0wi0fdkE4NDFi", "lHu0wi0fdkE4NDFi"),
        ("@publicchannel", None),
        ("https://t.me/publicchannel", None),
    ],
)
def test_extract_invite_hash(raw, expected):
    assert extract_invite_hash(raw) == expected


def test_chat_join_invite_and_request_sent(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel(1001, "Block 2")

    def on_call(req):
        if isinstance(req, functions.messages.ImportChatInviteRequest):
            if req.hash == "reqhash123":
                raise telethon_errors.InviteRequestSentError(request=req)
            if req.hash == "already123":
                raise telethon_errors.UserAlreadyParticipantError(request=req)
            if req.hash == "webview123":
                return types.messages.ChatInviteJoinResultWebView(
                    bot_id=77, query_id=88, users=[]
                )
            return types.messages.ChatInviteJoinResultOk(
                updates=SimpleNamespace(chats=[ch])
            )
        raise AssertionError(f"unexpected {req!r}")

    fake = _ChatFake(handler=on_call)
    make_session_fake(monkeypatch, fake)

    assert main(["--json", "chat", "join", "https://t.me/+okhash123"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "joined"
    assert data["chat"]["id"] == 1001

    assert main(["--json", "chat", "join", "https://t.me/+reqhash123"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "request_sent"

    assert main(["--json", "chat", "join", "https://t.me/+already123"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_member"

    assert main(["--json", "chat", "join", "https://t.me/+webview123"]) == 0
    wv = json.loads(capsys.readouterr().out)
    assert wv["status"] == "webview_required"
    assert wv["bot_id"] == 77


def test_chat_join_by_handle_and_leave(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel(1001, "Public")
    grp = _group(2002, "Basic")

    def on_call(req):
        return SimpleNamespace(chats=[])

    fake = _ChatFake(
        handler=on_call,
        entities={"@pub": ch, -1000000001001: ch, -2002: grp},
    )
    make_session_fake(monkeypatch, fake)

    assert main(["--json", "chat", "join", "@pub"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "joined"
    assert isinstance(fake.call_requests[-1], functions.channels.JoinChannelRequest)

    assert main(["--json", "chat", "leave", "@pub"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "left"
    assert isinstance(fake.call_requests[-1], functions.channels.LeaveChannelRequest)

    assert main(["--json", "chat", "leave", "-2002"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "left"
    assert isinstance(fake.call_requests[-1], functions.messages.DeleteChatUserRequest)


def test_chat_create_and_edit(config_env, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel(1009, "NewChan")
    alice = types.User(id=42, access_hash=7, first_name="Alice")

    def on_call(req):
        if isinstance(
            req,
            (
                functions.channels.CreateChannelRequest,
                functions.messages.CreateChatRequest,
            ),
        ):
            return SimpleNamespace(chats=[ch])
        if isinstance(req, functions.channels.EditTitleRequest):
            raise telethon_errors.ChatNotModifiedError(request=req)
        return SimpleNamespace(chats=[ch])

    fake = _ChatFake(
        handler=on_call,
        entities={"@alice": alice, "@chan": ch},
    )
    make_session_fake(monkeypatch, fake)

    assert (
        main(
            [
                "--json",
                "chat",
                "create",
                "NewChan",
                "--kind",
                "supergroup",
                "--about",
                "desc",
                "--user",
                "@alice",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["kind"] == "supergroup"
    assert created["chat"]["id"] == 1009
    assert isinstance(fake.call_requests[0], functions.channels.CreateChannelRequest)
    assert isinstance(fake.call_requests[1], functions.channels.InviteToChannelRequest)

    assert (
        main(["--json", "chat", "edit", "@chan", "--title", "Same", "--about", "Hi"])
        == 0
    )
    edited = json.loads(capsys.readouterr().out)
    assert edited["updated"] == ["about"]

    assert main(["--json", "chat", "edit", "@chan"]) == 1
    capsys.readouterr()


def test_invite_list_create_revoke(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel(1001, "Club")
    inv = types.ChatInviteExported(
        link="https://t.me/+secret123",
        admin_id=1,
        date=datetime(2026, 12, 14, tzinfo=UTC),
        permanent=True,
        title="Main",
    )

    def on_call(req):
        if isinstance(req, functions.messages.GetExportedChatInvitesRequest):
            return SimpleNamespace(count=1, invites=[inv])
        if isinstance(req, functions.messages.ExportChatInviteRequest):
            return inv
        if isinstance(req, functions.messages.EditExportedChatInviteRequest):
            return SimpleNamespace(
                invite=types.ChatInviteExported(
                    link=req.link,
                    admin_id=1,
                    date=datetime(2026, 12, 14, tzinfo=UTC),
                    revoked=True,
                )
            )
        raise AssertionError(f"unexpected {req!r}")

    fake = _ChatFake(handler=on_call, entities={"@club": ch})
    make_session_fake(monkeypatch, fake)

    assert main(["--json", "invite", "list", "@club"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["invites"][0]["link"] == "https://t.me/+secret123"

    assert (
        main(
            [
                "--json",
                "invite",
                "create",
                "@club",
                "--title",
                "Main",
                "--usage-limit",
                "5",
                "--expire",
                "2027-01-01T00:00:00Z",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["invite"]["link"] == "https://t.me/+secret123"

    assert (
        main(
            [
                "--json",
                "invite",
                "create",
                "@club",
                "--usage-limit",
                "5",
                "--request-needed",
            ]
        )
        == 2
    )
    capsys.readouterr()

    assert main(["--json", "invite", "revoke", "@club", "https://t.me/+secret123"]) == 0
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["invite"]["revoked"] is True
