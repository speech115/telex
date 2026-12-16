"""Property tests for deny_chats, SSRF guards, chatref totality, and MCP confirm."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st
from telethon.tl import types

from mcp import MCPError
from telex_mcp import confirm as mcp_confirm, events_ext, outbox
from tgcli import chatref, events as events_mod, safety
from tgcli.commands import identity, search as search_cmd
from tgcli.errors import ConfigError, PolicyError


@given(raw=st.text(max_size=64))
@settings(max_examples=120, deadline=None)
def test_chatref_parse_is_total_and_exact(raw: str):
    parsed = chatref.parse(raw)
    if isinstance(parsed, int):
        assert str(parsed) == raw or (raw.startswith("-0") or raw.startswith("0"))
    else:
        assert parsed == raw


@given(
    denied_peer=st.sampled_from([777000, 12345, 99999]),
    phone=st.from_regex(r"\+[1-9][0-9]{6,12}", fullmatch=True),
)
@settings(max_examples=25, deadline=None)
def test_resolve_phone_enforces_deny_chats_and_service_peer(
    denied_peer: int, phone: str
):
    class PhoneTg:
        async def __call__(self, _req):
            user = types.User(id=denied_peer, first_name="Denied")
            return SimpleNamespace(
                peer=types.PeerUser(denied_peer), users=[user], chats=[]
            )

    prev = safety.denied_peers

    def _denied(*_a, **_k):
        return frozenset({777000, denied_peer})

    safety.denied_peers = _denied
    try:
        with pytest.raises(PolicyError):
            asyncio.run(identity.resolve(PhoneTg(), phone))
    finally:
        safety.denied_peers = prev


@given(
    denied_before=st.integers(min_value=1, max_value=12),
    allowed_count=st.integers(min_value=1, max_value=8),
    limit=st.integers(min_value=1, max_value=5),
)
@settings(max_examples=30, deadline=None)
def test_search_all_never_starves_when_denied_peers_precede_allowed(
    denied_before: int, allowed_count: int, limit: int
):
    all_msgs = [
        SimpleNamespace(
            id=idx,
            chat_id=777000,
            chat=types.User(id=777000, first_name="Telegram"),
            date=datetime(2026, 1, 1, tzinfo=UTC),
            message="code",
            raw_text="code",
            out=False,
            media=None,
            entities=None,
            sender=None,
            sender_id=idx,
            reply_to=None,
            reply_to_msg_id=None,
            fwd_from=None,
            forward=None,
            grouped_id=None,
            edit_date=None,
            views=None,
            forwards=None,
            post=False,
            pinned=False,
            noforwards=False,
            reactions=None,
            via_bot_id=None,
            action=None,
        )
        for idx in range(1, denied_before + 1)
    ] + [
        SimpleNamespace(
            id=100 + idx,
            chat_id=500 + idx,
            chat=types.User(id=500 + idx, first_name=f"User {idx}"),
            date=datetime(2026, 1, 1, tzinfo=UTC),
            message="code",
            raw_text="code",
            out=False,
            media=None,
            entities=None,
            sender=None,
            sender_id=idx,
            reply_to=None,
            reply_to_msg_id=None,
            fwd_from=None,
            forward=None,
            grouped_id=None,
            edit_date=None,
            views=None,
            forwards=None,
            post=False,
            pinned=False,
            noforwards=False,
            reactions=None,
            via_bot_id=None,
            action=None,
        )
        for idx in range(1, allowed_count + 1)
    ]

    class SearchTg:
        async def iter_messages(self, _peer, *, limit=None, **_kw):
            count = 0
            for m in all_msgs:
                if limit is not None and count >= limit:
                    break
                count += 1
                yield m

    res = asyncio.run(search_cmd.fetch_search_all(SearchTg(), "code", limit=limit))
    assert len(res["messages"]) == min(limit, allowed_count)
    assert all(m["dialog"]["id"] != 777000 for m in res["messages"])
    assert res["more"] is (allowed_count > limit)


@given(
    ip=st.sampled_from(
        [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.5",
            "192.168.1.1",
            "169.254.169.254",
            "0.0.0.0",
            "::1",
            "fc00::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "64:ff9b::10.0.0.1",
            "2002:0a00:0001::1",
        ]
    )
)
@settings(max_examples=20, deadline=None)
def test_ssrf_guards_reject_all_non_public_ips(ip: str):
    with pytest.raises(outbox.OutboxError):
        outbox.public_address(ip, 443)
    host = f"[{ip}]" if ":" in ip else ip
    with pytest.raises(MCPError):
        events_ext.validate_webhook_url(f"https://{host}/hook")


@given(
    scheme=st.sampled_from(["http", "ftp", "file", "gopher", "javascript", "data"]),
    host=st.sampled_from(["example.com", "hooks.slack.com", "8.8.8.8"]),
)
@settings(max_examples=20, deadline=None)
def test_webhook_validator_rejects_non_https_remote_urls(scheme: str, host: str):
    with pytest.raises((ConfigError, PolicyError)):
        events_mod.validate_webhook_url(f"{scheme}://{host}/hook")


def test_mcp_confirm_binds_previewed_peer_ref_for_commit():
    mcp_confirm._summary_cache.clear()
    key = mcp_confirm.send_key(
        "main", "Alice", "hi", None, None, False, None, None, None
    )
    mcp_confirm._cache_put(key, "summary", ("123456",))
    assert mcp_confirm.consume_bound_refs(key) == ("123456",)
    assert mcp_confirm.consume_bound_refs(key) is None


def test_client_chokepoint_blocks_denied_peer_bypass():
    from tgcli.client import _enforce_entity_allowed

    prev = safety.denied_peers
    safety.denied_peers = lambda *_a, **_k: frozenset({777000, 424242})
    try:
        for obj in (
            777000,
            424242,
            types.User(id=777000, first_name="Telegram"),
            types.InputPeerUser(user_id=424242, access_hash=1),
            [types.User(id=1, first_name="Ok"), types.User(id=424242, first_name="No")],
        ):
            with pytest.raises(PolicyError):
                _enforce_entity_allowed(obj)
        _enforce_entity_allowed(types.InputPeerSelf())
        _enforce_entity_allowed(types.User(id=1, first_name="Ok"))
    finally:
        safety.denied_peers = prev


_PEER_TARGETED_READS: dict[str, list[str]] = {
    "read": ["read", "{peer}", "--live"],
    "search": ["search", "{peer}", "hello", "--live"],
    "message": ["message", "{peer}", "1"],
    "info": ["info", "{peer}"],
    "invite list": ["invite", "list", "{peer}"],
    "resolve": ["resolve", "{peer}"],
    "media manifest": ["media", "manifest", "{peer}"],
    "media download": ["media", "download", "{peer}", "1"],
    "members list": ["members", "list", "{peer}"],
    "members requests": ["members", "requests", "{peer}"],
    "clone verify": ["clone", "verify", "{peer}"],
    "archive read": ["archive", "read", "{peer}"],
    "archive search": ["archive", "search", "hello", "--chat", "{peer}"],
}

_PEER_TARGETED_WRITES = frozenset(
    {
        "send",
        "edit",
        "delete",
        "forward",
        "react",
        "pin",
        "vote",
        "bot click",
        "dialog mark-read",
        "dialog mark-unread",
        "dialog mute",
        "dialog pin",
        "dialog archive",
        "chat join",
        "chat leave",
        "chat edit",
        "invite create",
        "invite revoke",
        "members add",
        "members ban",
        "members unban",
        "members admin-set",
        "members admin-revoke",
        "members approve",
        "members reject",
        "clone init",
        "clone sync",
        "archive add",
        "archive remove",
        "archive backfill",
    }
)

_LISTING_COMMANDS = frozenset(
    {"contacts", "dialogs", "inbox", "archive list", "archive status"}
)

_PEER_AGNOSTIC_COMMANDS = frozenset(
    {
        "accounts list",
        "accounts show",
        "accounts login",
        "accounts remove",
        "archive init",
        "archive sync",
        "archive transcribe",
        "archive prune-media",
        "chat create",
        "clone status",
        "doctor",
        "status",
        "events tail",
        "events webhook",
        "events dlq",
        "events channel",
        "profile set",
        "setup",
    }
)


def test_every_registry_command_is_classified_for_deny_policy_and_blocks_denied_reads(
    tmp_path, monkeypatch, capsys
):
    from tests.conftest import FakeClient, make_session_fake, write_config
    from tests.fakes.archive import seed_search_corpus
    from tgcli.cli import main
    from tgcli.registry import COMMANDS

    covered = (
        set(_PEER_TARGETED_READS)
        | _PEER_TARGETED_WRITES
        | _LISTING_COMMANDS
        | _PEER_AGNOSTIC_COMMANDS
    )
    assert covered == set(COMMANDS)
    assert len(_PEER_TARGETED_READS) + len(_PEER_TARGETED_WRITES) + len(
        _LISTING_COMMANDS
    ) + len(_PEER_AGNOSTIC_COMMANDS) == len(COMMANDS)

    write_config(
        tmp_path,
        monkeypatch,
        (
            'default_account = "main"\n'
            "[accounts.main]\napi_id = 12345\napi_hash = 'abcdef0123456789'\n"
            'session = "main"\n[safety]\ndeny_chats = [424242]\n'
        ),
        state_dir=True,
        session=True,
    )
    seed_search_corpus(monkeypatch)
    capsys.readouterr()

    denied_users = {
        777000: types.User(id=777000, first_name="Telegram"),
        424242: types.User(id=424242, first_name="Secret"),
    }
    make_session_fake(
        monkeypatch,
        FakeClient(me=types.User(id=1, first_name="Me"), entities=denied_users),
    )

    for cmd, template in _PEER_TARGETED_READS.items():
        for peer in ("777000", "424242"):
            argv = ["--json", *(tok.format(peer=peer) for tok in template)]
            code = main(argv)
            capsys.readouterr()
            assert code == 2, f"{cmd} did not block denied peer {peer} (exit={code})"


def test_real_client_chokepoint_pagination_and_channel_diff(monkeypatch):
    from datetime import timedelta

    from telethon import errors as telethon_errors, utils
    from telethon.sessions import MemorySession
    from telethon.tl import functions

    from tgcli.client import Client

    denied_channel_marked = utils.get_peer_id(types.PeerChannel(999888))
    monkeypatch.setattr(
        safety,
        "denied_peers",
        lambda *_a, **_k: frozenset({777000, 424242, denied_channel_marked}),
    )
    base = datetime(2026, 1, 1, tzinfo=UTC)

    def _dialog_slice(user_ids: list[int]):
        dialogs, messages, users = [], [], []
        for n, uid in enumerate(user_ids):
            dialogs.append(
                types.Dialog(
                    peer=types.PeerUser(uid),
                    top_message=uid,
                    read_inbox_max_id=0,
                    read_outbox_max_id=0,
                    unread_count=0,
                    unread_mentions_count=0,
                    unread_reactions_count=0,
                    unread_poll_votes_count=0,
                    notify_settings=types.PeerNotifySettings(),
                )
            )
            messages.append(
                types.Message(
                    id=uid,
                    peer_id=types.PeerUser(uid),
                    date=base - timedelta(minutes=n),
                    message="x",
                )
            )
            users.append(types.User(id=uid, access_hash=1, first_name=f"u{uid}"))
        return types.messages.DialogsSlice(
            count=150, dialogs=dialogs, messages=messages, chats=[], users=users
        )

    class _FakeSender:
        def __init__(self):
            self.dialog_calls = 0
            self.search_calls = 0

        def send(self, request, ordered=False):
            fut = asyncio.get_running_loop().create_future()
            if isinstance(request, functions.messages.GetDialogsRequest):
                self.dialog_calls += 1
                ids = (
                    [*range(1000, 1099), 777000]
                    if self.dialog_calls == 1
                    else list(range(2000, 2050))
                )
                fut.set_result(_dialog_slice(ids))
            elif isinstance(request, functions.messages.SearchGlobalRequest):
                self.search_calls += 1
                fut.set_result(
                    types.messages.Messages(messages=[], topics=[], chats=[], users=[])
                )
            else:
                fut.set_exception(AssertionError(f"unexpected request {request!r}"))
            return fut

    async def _run():
        client = Client(MemorySession(), 1, "0" * 32)
        sender = _FakeSender()
        client._sender = sender

        with pytest.raises(PolicyError):
            await client.get_entity(777000)
        with pytest.raises(PolicyError):
            await client.get_input_entity(types.PeerUser(424242))
        with pytest.raises(PolicyError):
            await client.get_input_entity(types.PeerChannel(999888))

        seen = [d.id async for d in client.iter_dialogs()]
        assert len(seen) == 150
        assert sender.dialog_calls == 2

        await client(
            functions.messages.SearchGlobalRequest(
                q="x",
                filter=types.InputMessagesFilterEmpty(),
                min_date=None,
                max_date=None,
                offset_rate=0,
                offset_peer=types.InputPeerUser(777000, 1),
                offset_id=0,
                limit=10,
            )
        )
        assert sender.search_calls == 1

        denied_chan = types.InputPeerChannel(999888, 1)
        with pytest.raises(PolicyError):
            await client(
                functions.messages.SearchGlobalRequest(
                    q="x",
                    filter=types.InputMessagesFilterEmpty(),
                    min_date=None,
                    max_date=None,
                    offset_rate=0,
                    offset_peer=denied_chan,
                    offset_id=0,
                    limit=10,
                    community=denied_chan,
                )
            )

        for batch in (
            [
                functions.messages.SearchGlobalRequest(
                    q="x",
                    filter=types.InputMessagesFilterEmpty(),
                    min_date=None,
                    max_date=None,
                    offset_rate=0,
                    offset_peer=denied_chan,
                    offset_id=0,
                    limit=10,
                ),
                functions.messages.GetHistoryRequest(
                    peer=denied_chan,
                    offset_id=0,
                    offset_date=None,
                    add_offset=0,
                    limit=10,
                    max_id=0,
                    min_id=0,
                    hash=0,
                ),
            ],
            [
                functions.messages.GetHistoryRequest(
                    peer=denied_chan,
                    offset_id=0,
                    offset_date=None,
                    add_offset=0,
                    limit=10,
                    max_id=0,
                    min_id=0,
                    hash=0,
                ),
                functions.messages.SearchGlobalRequest(
                    q="x",
                    filter=types.InputMessagesFilterEmpty(),
                    min_date=None,
                    max_date=None,
                    offset_rate=0,
                    offset_peer=denied_chan,
                    offset_id=0,
                    limit=10,
                ),
            ],
        ):
            with pytest.raises(PolicyError):
                await client(batch)

        diff_req = functions.updates.GetChannelDifferenceRequest(
            channel=types.InputChannel(999888, 1),
            filter=types.ChannelMessagesFilterEmpty(),
            pts=1,
            limit=10,
        )
        with pytest.raises(telethon_errors.ChannelPrivateError):
            await client(diff_req)
        with pytest.raises(telethon_errors.ChannelPrivateError):
            await client([diff_req])

    asyncio.run(_run())


def test_clone_metadata_degrades_on_denied_peer_policy_error(monkeypatch):
    from telethon.sessions import MemorySession

    from tgcli.client import Client
    from tgcli.clone import attribution, quotes, snapshot

    monkeypatch.setattr(safety, "denied_peers", lambda *_a, **_k: frozenset({777000}))

    async def _run():
        client = Client(MemorySession(), 1, "0" * 32)
        assert await attribution._resolve(client, types.PeerUser(777000), {}) is None
        story_msg = SimpleNamespace(
            id=1,
            media=types.MessageMediaStory(peer=types.PeerUser(777000), id=1),
            message="",
        )
        text, entities, marker = await snapshot.render(client, story_msg)
        assert "неизвестен" in text
        assert entities == []
        assert marker is None
        ctx = quotes.ResolveContext(tg=client, mutate=None)
        reachable, entity = await quotes._probe_reachable(ctx, types.PeerUser(777000))
        assert reachable is False
        assert entity is None

    asyncio.run(_run())
