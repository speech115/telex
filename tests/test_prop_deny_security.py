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
