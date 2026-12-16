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

    peer_id = asyncio.run(chatref.resolve_input(_NoNetClient(), "303"))
    assert isinstance(peer_id, types.InputPeerUser)
    assert peer_id.user_id == 303
    assert peer_id.access_hash == 999

    class _MustHitNet:
        _tgcli_session_name = "main"

        def __init__(self):
            self.seen: list[object] = []

        async def get_input_entity(self, ref):
            self.seen.append(ref)
            return types.InputPeerUser(user_id=303, access_hash=999)

    net = _MustHitNet()
    asyncio.run(chatref.resolve_input(net, "@elena_v"))
    asyncio.run(chatref.resolve_input(net, "+79995556677"))
    assert net.seen == ["@elena_v", "+79995556677"]


def test_bare_username_not_shadowed_and_stale_duplicate_name_rejected(
    config_env, monkeypatch, capsys
) -> None:
    import asyncio
    import time

    contact_alex = types.User(id=1, access_hash=10, first_name="Alex", contact=True)
    at_alex = types.User(
        id=2, access_hash=20, first_name="Somebody", username="alex", contact=False
    )
    fake = _ContactsFake([contact_alex], entities={"alex": at_alex, "@alex": at_alex})
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "contacts"]) == 0
    capsys.readouterr()

    assert cli.main(["--json", "resolve", "alex"]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["peer"]["id"] == 2

    class _SpyClient:
        _tgcli_session_name = "main"

        async def get_input_entity(self, ref):
            return types.InputPeerUser(user_id=2, access_hash=20)

    peer = asyncio.run(chatref.resolve_input(_SpyClient(), "alex"))
    assert peer.user_id == 2

    old_ivan = peer_index.entity_to_row(
        types.User(id=11, access_hash=11, first_name="Ivan Petrov"),
        now=time.time() - 3600,
    )
    assert old_ivan is not None
    peer_index.upsert_peers("main", [old_ivan])
    peer_index.record_entity(
        "main", types.User(id=12, access_hash=12, first_name="Ivan Petrov")
    )
    assert peer_index.lookup_row("main", "ivan petrov") is None


def test_corrupt_or_unwritable_index_fails_open(
    config_env, monkeypatch, capsys
) -> None:
    from datetime import UTC, datetime

    from tgcli import state_paths

    anna = types.User(id=1, access_hash=10, first_name="Anna", username="anna")
    dialog = SimpleNamespace(
        id=1,
        name="Anna",
        entity=anna,
        unread_count=0,
        is_group=False,
        is_channel=False,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        message=None,
        dialog=None,
    )
    fake = _ContactsFake([anna], dialogs=[dialog], entities={"@anna": anna})
    make_session_fake(monkeypatch, fake)

    db_path = peer_index.index_path("main")
    state_paths.ensure_parent_dir(db_path)
    db_path.write_bytes(b"corrupt sqlite bytes" * 100)

    for argv in (
        ["--json", "dialogs"],
        ["--json", "info", "@anna"],
        ["--json", "resolve", "@anna"],
        ["--json", "contacts"],
    ):
        assert cli.main(argv) == 0, argv
        out = json.loads(capsys.readouterr().out)
        assert out

    db_path.unlink(missing_ok=True)
    monkeypatch.setattr(peer_index, "upsert_peers", lambda *a, **k: None)
    assert cli.main(["--json", "contacts"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in out["contacts"]] == [1]
    assert out["source"] == "live"


def test_partial_dialog_sync_and_stranger_exclusion_and_phone_matching(
    config_env, monkeypatch, capsys
) -> None:
    from datetime import UTC, datetime

    def _dlg(ent, title):
        return SimpleNamespace(
            id=ent.id,
            name=title,
            entity=ent,
            unread_count=0,
            is_group=False,
            is_channel=False,
            date=datetime(2026, 1, 1, tzinfo=UTC),
            message=None,
            dialog=None,
        )

    anna = types.User(id=1, access_hash=1, first_name="Anna", phone="79990001211")
    clara = types.User(id=3, access_hash=3, first_name="Clara", contact=False)
    bob2 = types.User(id=99, access_hash=9, first_name="Bob2", username="bob2")
    nameless = types.User(
        id=7, access_hash=7, first_name=None, username="only_user", contact=False
    )
    fake = _ContactsFake(
        [anna, bob2],
        dialogs=[_dlg(anna, "Anna"), _dlg(clara, "Clara")],
        entities={"@only_user": nameless},
    )
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "contacts"]) == 0
    capsys.readouterr()
    assert cli.main(["--json", "dialogs", "--limit", "1"]) == 0
    capsys.readouterr()
    assert cli.main(["--json", "contacts", "--dialogs", "Clara"]) == 0
    clara_out = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in clara_out["contacts"]] == [3]

    assert cli.main(["--json", "contacts", "bob2"]) == 0
    bob_out = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in bob_out["contacts"]] == [99]

    assert cli.main(["--json", "contacts", "7999"]) == 0
    prefix_out = json.loads(capsys.readouterr().out)
    assert prefix_out["contacts"] == []

    assert cli.main(["--json", "contacts", "+79990001211"]) == 0
    exact_out = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in exact_out["contacts"]] == [1]

    assert cli.main(["--json", "resolve", "--live", "@only_user"]) == 0
    live_res = json.loads(capsys.readouterr().out)
    assert cli.main(["--json", "resolve", "@only_user"]) == 0
    cached_res = json.loads(capsys.readouterr().out)
    assert live_res == cached_res
    assert cached_res["peer"]["display_name"] is None

    assert cli.main(["--json", "contacts", "--dialogs"]) == 0
    all_out = json.loads(capsys.readouterr().out)
    assert 7 not in [c["id"] for c in all_out["contacts"]]


def test_reassigned_phone_and_tme_username_verification_and_truncation_flag(
    config_env, monkeypatch, capsys
) -> None:
    from datetime import UTC, datetime

    from tgcli.commands import contacts as contacts_cmd

    old_owner = types.User(
        id=1, access_hash=10, first_name="OldOwner", phone="79991234567", contact=True
    )
    old_owner_no_phone = types.User(
        id=1, access_hash=10, first_name="OldOwner", phone=None, contact=False
    )
    new_owner = types.User(
        id=2, access_hash=20, first_name="NewOwner", phone="79991234567", contact=True
    )
    peer_index.record_entity("main", old_owner)
    peer_index.record_entity("main", new_owner)
    assert peer_index.lookup_row("main", "+79991234567") is None

    peer_index.record_entity("main", old_owner_no_phone)
    found = peer_index.lookup_row("main", "+79991234567")
    assert found is not None and int(found["peer_id"]) == 2

    assert peer_index.lookup_username("t.me/alice_u/123") == "alice_u"
    assert peer_index.lookup_username("t.me/@alice_u") == "alice_u"

    monkeypatch.setattr(contacts_cmd, "_DIALOGS_SYNC_LIMIT", 2)
    dlgs = [
        SimpleNamespace(
            id=10 + i,
            name=f"U{i}",
            entity=types.User(id=10 + i, access_hash=i, first_name=f"U{i}"),
            unread_count=0,
            is_group=False,
            is_channel=False,
            date=datetime(2026, 1, 1, tzinfo=UTC),
            message=None,
            dialog=None,
        )
        for i in range(3)
    ]
    make_session_fake(monkeypatch, _ContactsFake([], dialogs=dlgs))
    assert cli.main(["--json", "contacts", "--dialogs", "--limit", "50"]) == 0
    trunc = json.loads(capsys.readouterr().out)
    assert trunc["more"] is True


def test_contacts_sort_order_parity_between_live_and_index(
    config_env, monkeypatch, capsys
) -> None:
    from datetime import UTC, datetime

    aaa = types.User(id=10, access_hash=10, first_name="aaa", contact=True)
    bbb = types.User(id=20, access_hash=20, first_name="bbb", contact=True)
    ccc = types.User(id=30, access_hash=30, first_name="ccc", contact=False)
    dlg_b = SimpleNamespace(
        id=20,
        name="bbb",
        entity=bbb,
        unread_count=0,
        is_group=False,
        is_channel=False,
        date=datetime(2026, 2, 1, tzinfo=UTC),
        message=None,
        dialog=None,
    )
    dlg_c = SimpleNamespace(
        id=30,
        name="ccc",
        entity=ccc,
        unread_count=0,
        is_group=False,
        is_channel=False,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        message=None,
        dialog=None,
    )
    fake = _ContactsFake([aaa, bbb], dialogs=[dlg_b, dlg_c])
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "dialogs"]) == 0
    capsys.readouterr()

    assert cli.main(["--json", "contacts", "--live", "--limit", "1"]) == 0
    live_one = json.loads(capsys.readouterr().out)
    assert cli.main(["--json", "contacts", "--limit", "1"]) == 0
    idx_one = json.loads(capsys.readouterr().out)
    assert live_one["source"] == "live" and idx_one["source"] == "index"
    assert live_one["contacts"] == idx_one["contacts"]
    assert [c["name"] for c in idx_one["contacts"]] == ["aaa"]

    fake._dialogs = [dlg_c]
    assert cli.main(["--json", "contacts", "--dialogs", "--live"]) == 0
    live_dlgs = json.loads(capsys.readouterr().out)
    assert cli.main(["--json", "contacts", "--dialogs"]) == 0
    idx_dlgs = json.loads(capsys.readouterr().out)
    assert live_dlgs["source"] == "live" and idx_dlgs["source"] == "index"
    assert [c["name"] for c in live_dlgs["contacts"]] == [
        c["name"] for c in idx_dlgs["contacts"]
    ]
    assert [c["name"] for c in idx_dlgs["contacts"]] == ["aaa", "bbb", "ccc"]


def test_account_remove_and_relogin_clear_peer_index(
    tmp_path, monkeypatch, capsys
) -> None:
    from tests.conftest import write_config
    from tests.test_commands_login import FakeAuthClient
    from tgcli import session as session_mod

    cfg = (
        'default_account = "main"\n'
        "[accounts.main]\napi_id = 12345\napi_hash = 'abcdef0123456789'\n"
        'session = "main"\n'
        "[accounts.work]\napi_id = 12345\napi_hash = 'abcdef0123456789'\n"
        'session = "work"\n'
    )
    write_config(tmp_path, monkeypatch, cfg, state_dir=True, session=True)
    monkeypatch.setenv("TGCLI_READONLY", "0")
    sessions_dir = tmp_path / "state" / "sessions"
    (sessions_dir / "work.session").write_bytes(b"work-session")

    def _seed(name: str) -> None:
        u = types.User(id=777, access_hash=999, first_name="Old", contact=True)
        row = peer_index.entity_to_row(u, is_contact=True)
        assert row is not None
        peer_index.upsert_peers(name, [row], mark_synced="contacts")
        assert peer_index.index_path(name).is_file()

    def _stub_auth_client() -> None:
        auth_fake = FakeAuthClient()

        def _make_client(session_file, api_id, api_hash, **kwargs):
            from pathlib import Path

            p = Path(f"{session_file}.session")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"new-session")
            return auth_fake

        monkeypatch.setattr(session_mod, "Client", _make_client)

    _stub_auth_client()
    _seed("main")
    _seed("work")
    assert (
        cli.main(
            [
                "--json",
                "accounts",
                "login",
                "work",
                "--phone",
                "+79990001122",
                "--force",
            ]
        )
        == 0
    )
    login_id = json.loads(capsys.readouterr().out)["login_id"]
    assert (
        cli.main(["--json", "accounts", "login", "--continue", login_id, "--code", "1"])
        == 0
    )
    capsys.readouterr()
    assert not peer_index.index_path("work").exists()
    assert peer_index.index_path("main").is_file()

    _seed("work")
    assert (
        cli.main(
            ["--json", "accounts", "remove", "work", "--confirm", "--keep-session"]
        )
        == 0
    )
    capsys.readouterr()
    assert peer_index.index_path("work").is_file()
    assert (
        cli.main(
            [
                "--json",
                "accounts",
                "login",
                "work",
                "--phone",
                "+79990001122",
                "--api-id",
                "12345",
                "--api-hash",
                "abcdef0123456789",
                "--force",
            ]
        )
        == 0
    )
    login_id2 = json.loads(capsys.readouterr().out)["login_id"]
    assert (
        cli.main(
            ["--json", "accounts", "login", "--continue", login_id2, "--code", "1"]
        )
        == 0
    )
    capsys.readouterr()
    assert not peer_index.index_path("work").exists()

    _seed("work")
    assert cli.main(["--json", "accounts", "remove", "work", "--confirm"]) == 0
    capsys.readouterr()
    assert not peer_index.index_path("work").exists()
    assert peer_index.index_path("main").is_file()
