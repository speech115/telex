"""CLI-seam tests for `tg members` commands."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake
from tgcli.cli import main


class _MembersFake(FakeClient):
    def __init__(self, *, handler, participants_result=(), **kwargs):
        super().__init__(**kwargs)
        self._handler = handler
        self._participants_result = list(participants_result)
        self.get_participants_calls = []

    async def __call__(self, request):
        self.call_requests.append(request)
        return self._handler(request)

    async def get_participants(self, entity, *, limit=None, search="", filter=None):
        self.get_participants_calls.append(
            {"entity": entity, "limit": limit, "search": search, "filter": filter}
        )
        return self._participants_result[:limit]

    async def get_input_entity(self, ref):
        entity = await self.get_entity(ref)
        if isinstance(entity, types.Channel):
            return types.InputPeerChannel(entity.id, entity.access_hash or 0)
        if isinstance(entity, types.Chat):
            return types.InputPeerChat(entity.id)
        return types.InputPeerUser(entity.id, entity.access_hash or 0)


def _channel(cid: int = 1001, title: str = "Evil Chat") -> types.Channel:
    return types.Channel(
        id=cid,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        access_hash=555,
        megagroup=True,
    )


def _group(gid: int = 2002, title: str = "Old Group") -> types.Chat:
    return types.Chat(
        id=gid,
        title=title,
        photo=types.ChatPhotoEmpty(),
        participants_count=5,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        version=1,
    )


def test_members_list_filters_denied_and_reports_roles(config_env, monkeypatch, capsys):
    ch = _channel()
    alice = types.User(id=10, access_hash=1, first_name="Alice", username="alice")
    alice.participant = types.ChannelParticipantAdmin(
        user_id=10,
        promoted_by=1,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        admin_rights=types.ChatAdminRights(ban_users=True),
        rank="Mod",
    )
    tg_service = types.User(id=777000, access_hash=2, first_name="Telegram")
    fake = _MembersFake(
        handler=lambda _r: None,
        participants_result=[alice, tg_service],
        entities={"@evil": ch},
    )
    make_session_fake(monkeypatch, fake)

    assert main(["--json", "members", "list", "@evil", "--admins"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 1
    assert data["members"][0]["username"] == "alice"
    assert data["members"][0]["role"] == "admin"
    assert data["members"][0]["rank"] == "Mod"
    assert isinstance(
        fake.get_participants_calls[0]["filter"], types.ChannelParticipantsAdmins
    )


def test_members_admin_set_and_revoke(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TGCLI_READONLY", "0")
    ch = _channel()
    grp = _group()
    bob = types.User(id=20, access_hash=9, first_name="Bob", username="bob")

    fake = _MembersFake(
        handler=lambda _r: SimpleNamespace(),
        entities={"@evil": ch, "-2002": grp, -2002: grp, "@bob": bob},
    )
    make_session_fake(monkeypatch, fake)

    assert (
        main(
            [
                "--json",
                "members",
                "admin-set",
                "@evil",
                "@bob",
                "--preset",
                "mod",
                "--title",
                "Sheriff",
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "admin"
    assert "ban_users" in data["rights"]
    req = fake.call_requests[-1]
    assert isinstance(req, functions.channels.EditAdminRequest)
    assert req.rank == "Sheriff"
    assert req.admin_rights.ban_users is True

    assert main(["--json", "members", "admin-revoke", "@evil", "@bob"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "revoked"
    assert isinstance(fake.call_requests[-1], functions.channels.EditAdminRequest)

    assert (
        main(["--json", "members", "admin-set", "@evil", "@bob", "--preset", "full"])
        == 0
    )
    full_res = json.loads(capsys.readouterr().out)
    assert "post_messages" not in full_res["rights"]
    assert "edit_messages" not in full_res["rights"]

    assert (
        main(["--json", "members", "admin-set", "-2002", "@bob", "--preset", "mod"])
        == 0
    )
    basic_admin = json.loads(capsys.readouterr().out)
    assert "rights" not in basic_admin
    assert isinstance(fake.call_requests[-1], functions.messages.EditChatAdminRequest)
    assert fake.call_requests[-1].is_admin is True

    assert (
        main(
            [
                "--json",
                "members",
                "ban",
                "-2002",
                "@bob",
                "--until",
                "2027-01-01T00:00:00Z",
            ]
        )
        == 2
    )
    capsys.readouterr()

    assert main(["--json", "members", "ban", "-2002", "@bob"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "kicked"

    assert main(["--json", "members", "admin-set", "@evil", "@bob"]) == 1
    capsys.readouterr()


def test_members_ban_unban_and_requests(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TGCLI_READONLY", "0")
    ch = _channel()
    bob = types.User(id=20, access_hash=9, first_name="Bob", username="bob")
    req_user = types.User(id=30, access_hash=5, first_name="Carl", username="carl")

    def on_call(req):
        if isinstance(req, functions.messages.GetChatInviteImportersRequest):
            return SimpleNamespace(
                count=1,
                importers=[
                    types.ChatInviteImporter(
                        user_id=30,
                        date=datetime(2026, 12, 14, tzinfo=UTC),
                        requested=True,
                        about="let me in",
                    )
                ],
                users=[req_user],
            )
        if isinstance(req, functions.channels.EditAdminRequest):
            raise telethon_errors.ChatAdminRequiredError(request=req)
        return SimpleNamespace()

    fake = _MembersFake(
        handler=on_call,
        entities={"@evil": ch, "@bob": bob, "@carl": req_user},
    )
    make_session_fake(monkeypatch, fake)

    assert (
        main(
            [
                "--json",
                "members",
                "ban",
                "@evil",
                "@bob",
                "--until",
                "2027-01-01T00:00:00Z",
                "--delete-messages",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "banned"
    assert isinstance(fake.call_requests[0], functions.channels.EditBannedRequest)
    assert isinstance(
        fake.call_requests[1], functions.channels.DeleteParticipantHistoryRequest
    )

    assert main(["--json", "members", "unban", "@evil", "@bob"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unbanned"

    assert main(["--json", "members", "requests", "@evil"]) == 0
    reqs = json.loads(capsys.readouterr().out)
    assert reqs["requests"][0]["username"] == "carl"
    assert reqs["requests"][0]["about"] == "let me in"

    assert main(["--json", "members", "approve", "@evil", "@carl"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "approved"
    assert fake.call_requests[-1].approved is True

    assert main(["--json", "members", "reject", "@evil", "@carl"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "rejected"
    assert fake.call_requests[-1].approved is False
