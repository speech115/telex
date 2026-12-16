"""Tests for the local contact/dialog index, `tg contacts`, and TTL/--live fallback."""

from __future__ import annotations

import json
from types import SimpleNamespace

from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake
from tgcli import chatref, cli, peer_index


class _ContactsFake(FakeClient):
    def __init__(self, contacts, dialogs=(), entities=None, me=None):
        super().__init__(dialogs=dialogs, entities=entities, me=me)
        self._contacts = list(contacts)

    async def __call__(self, request):
        self.call_requests.append(request)
        if isinstance(request, functions.contacts.GetContactsRequest):
            return SimpleNamespace(
                users=self._contacts, saved_count=len(self._contacts)
            )
        return await super().__call__(request)


def test_contacts_populates_index_and_serves_cached_with_zero_rpcs(
    config_env, monkeypatch, capsys
) -> None:
    alice = types.User(
        id=101,
        access_hash=111,
        first_name="Алёна",
        last_name="Иванова",
        username="alena_dev",
        phone="79991112233",
        contact=True,
    )
    bob = types.User(
        id=202,
        access_hash=222,
        first_name="Bob",
        username="bobster",
        contact=True,
    )
    fake = _ContactsFake(contacts=[alice, bob])
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "contacts"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["source"] == "live"
    assert len(first["contacts"]) == 2
    assert len(fake.call_requests) == 1

    assert cli.main(["--json", "contacts", "алена"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["source"] == "index"
    assert [c["id"] for c in second["contacts"]] == [101]
    assert len(fake.call_requests) == 1

    assert cli.main(["--json", "contacts", "--live", "bob"]) == 0
    third = json.loads(capsys.readouterr().out)
    assert third["source"] == "live"
    assert [c["id"] for c in third["contacts"]] == [202]
    assert len(fake.call_requests) == 2

    monkeypatch.setenv("TGCLI_INDEX_TTL", "0")
    assert cli.main(["--json", "contacts"]) == 0
    fourth = json.loads(capsys.readouterr().out)
    assert fourth["source"] == "live"
    assert len(fake.call_requests) == 3


def test_resolve_and_info_hit_local_index_and_respect_live_and_deny(
    tmp_path, monkeypatch, capsys
) -> None:
    from tests.conftest import write_config

    write_config(
        tmp_path,
        monkeypatch,
        (
            'default_account = "main"\n'
            "[accounts.main]\napi_id = 12345\napi_hash = 'abcdef0123456789'\n"
            'session = "main"\n[archive]\nmode = "off"\n'
            "[safety]\ndeny_chats = [424242]\n"
        ),
        state_dir=True,
        session=True,
    )
    alice = types.User(
        id=101,
        access_hash=111,
        first_name="Alice",
        username="alice_u",
        contact=True,
    )
    denied = types.User(
        id=424242,
        access_hash=444,
        first_name="Secret",
        username="secret_u",
        contact=True,
    )
    me = types.User(
        id=777, access_hash=777, first_name="Self", username="self_u", is_self=True
    )
    fake = _ContactsFake(
        contacts=[alice, denied],
        entities={"@alice_u": alice, "me": me, "@secret_u": denied},
        me=me,
    )
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "contacts"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in out["contacts"]] == [101]

    def _boom(*args, **kwargs):
        raise AssertionError("network session should not open on fresh index hit")

    monkeypatch.setattr("tgcli.session.client", _boom)

    assert cli.main(["--json", "resolve", "@alice_u"]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["peer"]["id"] == 101
    assert resolved["peer"]["username"] == "alice_u"

    assert cli.main(["--json", "info", "@alice_u"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info == {"id": 101, "name": "Alice", "kind": "user", "username": "alice_u"}

    assert cli.main(["--json", "resolve", "@secret_u"]) == 2
    capsys.readouterr()

    make_session_fake(monkeypatch, fake)
    assert cli.main(["--json", "resolve", "--live", "me"]) == 0
    capsys.readouterr()

    monkeypatch.setattr("tgcli.session.client", _boom)
    assert cli.main(["--json", "resolve", "me"]) == 0
    me_res = json.loads(capsys.readouterr().out)
    assert me_res["peer"]["id"] == 777


def test_chatref_resolve_input_uses_peer_index_without_network(config_env) -> None:
    import asyncio

    alice = types.User(
        id=303,
        access_hash=999,
        first_name="Elena",
        last_name="Volkova",
        username="elena_v",
        phone="79995556677",
        contact=True,
    )
    peer_index.record_entity("main", alice)

    class _NoNetClient:
        _tgcli_session_name = "main"

        async def get_input_entity(self, ref):
            raise AssertionError(f"should not call network for {ref!r}")

    peer = asyncio.run(chatref.resolve_input(_NoNetClient(), "Elena Volkova"))
    assert isinstance(peer, types.InputPeerUser)
    assert peer.user_id == 303
    assert peer.access_hash == 999

    peer_phone = asyncio.run(chatref.resolve_input(_NoNetClient(), "+79995556677"))
    assert isinstance(peer_phone, types.InputPeerUser)
    assert peer_phone.user_id == 303
