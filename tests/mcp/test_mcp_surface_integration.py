"""Integration tests for MCP tool surface, scoping, schemas, and payload caps."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

import pytest
from mcp.server.auth.provider import TokenError
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS

from telex_mcp import auth, scoping, tools

from .harness import RAW, live, request, reset_tg_calls, stop_live, tg_calls

VERB_NOUN_RE = re.compile(
    r"^(list|read|get|search|send|edit|delete|forward|update|react|pin|"
    r"vote|click|create|join|leave|revoke|add|ban|unban|set|handle|sync)_[a-z_]+$"
)
DESTRUCTIVE_TOOLS = frozenset(
    {"delete_message", "leave_chat", "revoke_invite", "ban_member"}
)
OFFLINE_TOOLS = frozenset({"get_status", "search_archive", "read_archive"})
FORBIDDEN_SECRET_KEYS = frozenset(
    {"password", "token", "secret", "api_key", "api_hash", "totp", "session_string"}
)

TOOL_CALL_MATRIX: dict[str, dict[str, Any]] = {
    "list_dialogs": {"limit": 5},
    "read_inbox": {"max_dialogs": 2, "per_dialog_limit": 2},
    "read_messages": {"chat": "Anna", "limit": 5},
    "get_message": {"chat": "Anna", "message_id": 9},
    "search_messages": {"query": "hello", "chat": "Anna"},
    "get_chat": {"chat": "Anna"},
    "get_media": {"chat": "Anna", "message_id": 5},
    "get_status": {},
    "send_message": {"chat": "Anna", "text": "hello"},
    "send_poll": {"chat": "Anna", "question": "Pick?", "options": ["A", "B"]},
    "edit_message": {"chat": "Anna", "message_id": 9, "text": "edited"},
    "delete_message": {"chat": "Anna", "message_id": 9},
    "forward_message": {"from_chat": "Anna", "message_id": 9, "to_chat": "Anna"},
    "update_dialog": {"action": "mute", "chat": "Anna"},
    "react_message": {"chat": "Anna", "message_id": 9, "emoji": "👍"},
    "pin_message": {"chat": "Anna", "message_id": 9},
    "vote_poll": {"chat": "Anna", "message_id": 9, "options": ["A"]},
    "click_bot_button": {"chat": "Anna", "message_id": 9, "button": "Go"},
    "search_archive": {"query": "hello"},
    "read_archive": {"chat": "Anna"},
    "list_members": {"chat": "Anna"},
    "list_invites": {"chat": "Anna"},
    "create_chat": {"title": "Test Group"},
    "update_chat": {"chat": "Anna", "title": "Renamed"},
    "join_chat": {"target": "@publicchan"},
    "leave_chat": {"chat": "Anna"},
    "create_invite": {"chat": "Anna"},
    "revoke_invite": {"chat": "Anna", "link": "https://t.me/+abc"},
    "add_members": {"chat": "Anna", "users": ["@bob"]},
    "ban_member": {"chat": "Anna", "user": "@bob"},
    "unban_member": {"chat": "Anna", "user": "@bob"},
    "set_admin": {"chat": "Anna", "user": "@bob", "preset": "mod"},
    "revoke_admin": {"chat": "Anna", "user": "@bob"},
    "handle_join_request": {"chat": "Anna", "user": "@bob", "approve": True},
    "update_profile": {"first_name": "Sergey"},
    "sync_clone": {"source": "Anna"},
}


def teardown_module():
    stop_live()


def _leaf_exceptions(exc: BaseException) -> list[BaseException]:
    subs = getattr(exc, "exceptions", None)
    if subs:
        out: list[BaseException] = []
        for sub in subs:
            out.extend(_leaf_exceptions(sub))
        return out
    return [exc]


def _assert_schema_strict(tool_name: str, schema: dict[str, Any]) -> None:
    assert schema.get("type") == "object", f"{tool_name} root must be object"
    assert schema.get("additionalProperties") is False, (
        f"{tool_name} missing additionalProperties=false"
    )
    assert "anyOf" not in schema and "oneOf" not in schema, (
        f"{tool_name} has root anyOf/oneOf"
    )
    assert "title" not in schema, f"{tool_name} leaked root title"
    props = schema.get("properties") or {}
    assert "approval" not in props, f"{tool_name} leaked approval"
    assert not (set(props) & FORBIDDEN_SECRET_KEYS), (
        f"{tool_name} takes secret argument: {set(props) & FORBIDDEN_SECRET_KEYS}"
    )
    for prop_name, prop_schema in props.items():
        assert isinstance(prop_schema, dict)
        assert "anyOf" not in prop_schema and "oneOf" not in prop_schema, (
            f"{tool_name}.{prop_name} has nullable anyOf/oneOf bloat"
        )
        assert "title" not in prop_schema, f"{tool_name}.{prop_name} leaked title"


def test_dynamic_tools_list_contracts_coverage_and_end_to_end_calls(monkeypatch):
    monkeypatch.setenv("TG_MCP_ELICITATION", "0")
    monkeypatch.setenv("TG_MCP_ARCHIVE", "1")
    monkeypatch.setenv("TG_MCP_CLONE", "1")
    monkeypatch.setenv("TG_MCP_MULTI_ACCOUNT", "1")

    async def exercise():
        async with live().client("auto", query="toolsets=all") as client:
            listed = (await client.list_tools()).tools
            advertised = {t.name: t for t in listed}
            missing = set(advertised) - set(TOOL_CALL_MATRIX)
            assert not missing, f"Advertised tools missing from test matrix: {missing}"
            extra_matrix = set(TOOL_CALL_MATRIX) - set(advertised)
            assert not extra_matrix, f"Stale entries in test matrix: {extra_matrix}"
            assert set(advertised) == set(scoping.TOOL_REGISTRY)

            for name, tool in advertised.items():
                assert VERB_NOUN_RE.fullmatch(name), f"Not verb_noun: {name}"
                assert not name.startswith("tg_"), f"Legacy prefix: {name}"
                desc = tool.description or ""
                assert 1 <= len(desc) <= 250, (
                    f"{name} description length {len(desc)} > 250"
                )
                ann = tool.annotations
                assert ann is not None, f"{name} missing annotations"
                assert isinstance(ann.read_only_hint, bool)
                assert isinstance(ann.destructive_hint, bool)
                assert isinstance(ann.open_world_hint, bool)
                if ann.read_only_hint:
                    assert ann.destructive_hint is False, (
                        f"{name} read-only tool marked destructive"
                    )
                assert ann.destructive_hint is (name in DESTRUCTIVE_TOOLS), (
                    f"{name} destructiveHint mismatch"
                )
                assert ann.open_world_hint is (name not in OFFLINE_TOOLS), (
                    f"{name} openWorldHint mismatch"
                )
                _assert_schema_strict(name, tool.input_schema)

                reset_tg_calls()
                res = await client.call_tool(name, TOOL_CALL_MATRIX[name])
                assert not res.is_error, f"{name} failed: {res.content}"
                assert tg_calls(), f"{name} did not reach fake-tg"

                reset_tg_calls()
                with pytest.raises(MCPError) as exc_info:
                    await client.call_tool(
                        name, {**TOOL_CALL_MATRIX[name], "bogus_unknown_arg": 123}
                    )
                assert exc_info.value.code == INVALID_PARAMS
                assert "Unknown argument" in exc_info.value.message
                assert tg_calls() == [], (
                    f"{name} hit backend on unknown argument: {tg_calls()}"
                )

    asyncio.run(exercise())


def test_default_surface_budget_and_feature_gating(monkeypatch):
    monkeypatch.setenv("TG_MCP_ELICITATION", "0")
    monkeypatch.setenv("TG_MCP_ARCHIVE", "0")
    monkeypatch.setenv("TG_MCP_CLONE", "0")
    monkeypatch.setenv("TG_MCP_MULTI_ACCOUNT", "0")

    async def exercise():
        async with live().client("auto") as client:
            listed = (await client.list_tools()).tools
            payload = [t.model_dump(by_alias=True, exclude_none=True) for t in listed]
            raw = json.dumps(
                {"tools": payload}, ensure_ascii=False, separators=(",", ":")
            )
            names = {t.name for t in listed}
            hidden_by_features = {
                name
                for name, meta in scoping.TOOL_REGISTRY.items()
                if meta.toolset in {"archive", "clone"}
            }
            assert names == set(scoping.TOOL_REGISTRY) - hidden_by_features
            assert len(raw) // 4 < 6000
            assert "search_archive" not in names
            assert "read_archive" not in names
            assert "sync_clone" not in names
            for tool in listed:
                props = tool.input_schema.get("properties") or {}
                assert "account" not in props, (
                    f"{tool.name} exposed account in single-account mode"
                )

            reset_tg_calls()
            with pytest.raises(MCPError) as hidden_err:
                await client.call_tool("search_archive", {"query": "hi"})
            assert hidden_err.value.code == INVALID_PARAMS
            assert tg_calls() == []

            reset_tg_calls()
            with pytest.raises(MCPError) as acct_err:
                await client.call_tool("list_dialogs", {"account": "other"})
            assert acct_err.value.code == INVALID_PARAMS
            assert tg_calls() == []

            instr = client.instructions or ""
            for hidden in (
                "search_archive",
                "read_archive",
                "sync_clone",
                "get_status to list configured account",
            ):
                assert hidden not in instr

    asyncio.run(exercise())


def test_filter_modes_tokens_and_dynamic_instructions(monkeypatch):
    monkeypatch.setenv("TG_MCP_ELICITATION", "0")
    monkeypatch.setenv("TG_MCP_ARCHIVE", "1")
    monkeypatch.setenv("TG_MCP_CLONE", "1")
    monkeypatch.setenv("TG_MCP_MULTI_ACCOUNT", "0")

    srv = live()
    tokens_file = auth.CONFIG / "tokens.json"
    static_ro_secret = "static-readonly-core-token-0123456789"
    static_rw_secret = "static-write-messaging-token-0123456789"
    static_archive_secret = "static-archive-only-token-0123456789"
    static_expired_secret = "static-expired-token-0123456789"
    static_bad_exp_secret = "static-bad-expiry-token-0123456789"
    static_typo_secret = "static-typo-toolset-token-0123456789"
    auth.write_private(
        tokens_file,
        {
            "tokens": {
                auth.digest(static_ro_secret): {
                    "name": "ro-bot",
                    "read_only": True,
                    "toolsets": ["core"],
                    "expires_at": int(time.time()) + 3600,
                },
                auth.digest(static_rw_secret): {
                    "name": "rw-bot",
                    "toolsets": ["core", "messaging"],
                    "expires_at": int(time.time()) + 3600,
                },
                auth.digest(static_archive_secret): {
                    "name": "arch-bot",
                    "read_only": True,
                    "toolsets": ["archive"],
                    "expires_at": int(time.time()) + 3600,
                },
                auth.digest(static_expired_secret): {
                    "name": "old-bot",
                    "read_only": True,
                    "toolsets": ["core"],
                    "expires_at": int(time.time()) - 10,
                },
                auth.digest(static_bad_exp_secret): {
                    "name": "bad-exp",
                    "read_only": True,
                    "toolsets": ["core"],
                    "expires_at": "not-a-timestamp",
                },
                auth.digest(static_typo_secret): {
                    "name": "typo-bot",
                    "toolsets": ["mesaging"],
                },
            }
        },
    )

    async def exercise():
        for mode in ("auto", "legacy"):
            async with srv.client(mode, query="read_only=true") as ro_client:
                ro_tools = (await ro_client.list_tools()).tools
                ro_names = {t.name for t in ro_tools}
                assert ro_tools
                assert all(
                    t.annotations is not None and t.annotations.read_only_hint is True
                    for t in ro_tools
                )
                assert "send_message" not in ro_names
                assert "delete_message" not in ro_names
                instr = ro_client.instructions or ""
                assert "read-only" in instr.lower()
                assert "send_message" not in instr
                assert "Call write tools" not in instr

                reset_tg_calls()
                with pytest.raises(MCPError) as err:
                    await ro_client.call_tool(
                        "send_message", {"chat": "Anna", "text": "blocked"}
                    )
                assert err.value.code == INVALID_PARAMS
                assert tg_calls() == []

        async with srv.client("auto", query="toolsets=core,admin") as admin_client:
            names = {t.name for t in (await admin_client.list_tools()).tools}
            assert "list_dialogs" in names
            assert "ban_member" in names
            assert "list_members" in names
            assert "send_message" not in names
            assert "sync_clone" not in names

        async with srv.client("auto", scopes=["read"]) as scoped_oauth:
            names = {t.name for t in (await scoped_oauth.list_tools()).tools}
            assert "read_messages" in names
            assert "send_message" not in names
            reset_tg_calls()
            with pytest.raises(MCPError) as err:
                await scoped_oauth.call_tool(
                    "send_message", {"chat": "Anna", "text": "blocked"}
                )
            assert err.value.code == INVALID_PARAMS
            assert tg_calls() == []

        async with srv.client(
            "auto", scopes=["openid", "offline_access", "claudeai"]
        ) as ext_oauth:
            names = {t.name for t in (await ext_oauth.list_tools()).tools}
            assert "send_message" in names

        async with srv.client("auto", scopes=["toolset:cor", "write"]) as typo_oauth:
            names = {t.name for t in (await typo_oauth.list_tools()).tools}
            assert names == set()

        async with srv.client(
            "auto", query="toolsets=all", bearer_token=static_ro_secret
        ) as static_client:
            names = {t.name for t in (await static_client.list_tools()).tools}
            expected_core_reads = {
                name
                for name, meta in scoping.TOOL_REGISTRY.items()
                if meta.toolset == "core" and meta.read_only
            }
            assert names == expected_core_reads
            reset_tg_calls()
            res = await static_client.call_tool("get_status", {})
            assert not res.is_error
            reset_tg_calls()
            with pytest.raises(MCPError) as err:
                await static_client.call_tool("search_archive", {"query": "hi"})
            assert err.value.code == INVALID_PARAMS
            assert tg_calls() == []
            with pytest.raises(MCPError) as ev_err:
                await static_client.session.send_request(
                    request("events/subscribe", name="telegram.message_new"), RAW
                )
            assert ev_err.value.code == INVALID_PARAMS
            with pytest.raises(MCPError) as poll_err:
                await static_client.session.send_request(
                    request("events/poll", subscriptionId="sub_missing"), RAW
                )
            assert poll_err.value.code == INVALID_PARAMS
            assert "ack=false" in poll_err.value.message
            with pytest.raises(MCPError) as poll_noack_err:
                await static_client.session.send_request(
                    request("events/poll", subscriptionId="sub_missing", ack=False), RAW
                )
            assert "ack=false" not in poll_noack_err.value.message

        async with srv.client(
            "auto", query="toolsets=all", bearer_token=static_rw_secret
        ) as rw_client:
            names = {t.name for t in (await rw_client.list_tools()).tools}
            assert "send_message" in names
            assert "ban_member" not in names
            reset_tg_calls()
            res = await rw_client.call_tool(
                "send_message", {"chat": "Anna", "text": "from static rw"}
            )
            assert not res.is_error

        async with srv.client(
            "auto", query="toolsets=all", bearer_token=static_archive_secret
        ) as arch_client:
            names = {t.name for t in (await arch_client.list_tools()).tools}
            assert names == {"search_archive", "read_archive"}
            with pytest.raises(MCPError) as ev_err:
                await arch_client.session.send_request(request("events/list"), RAW)
            assert ev_err.value.code == INVALID_PARAMS
            reset_tg_calls()
            tools._dialogs = (0.0, [])
            res = await arch_client.call_tool("read_archive", {"chat": "Secret Group"})
            assert not res.is_error
            calls = tg_calls()
            assert calls and all(" dialogs " not in f" {c} " for c in calls)
            assert any("archive read" in c for c in calls)

        provider = srv.server._auth_server_provider
        for bad_tok in (
            static_expired_secret,
            static_bad_exp_secret,
            static_typo_secret,
        ):
            assert await provider.load_access_token(bad_tok) is None

        loaded_rw = await provider.load_access_token(static_rw_secret)
        assert loaded_rw is not None
        await provider.revoke_token(loaded_rw)
        assert await provider.load_access_token(static_rw_secret) is None

        static_nan_secret = "static-nan-expiry-token-0123456789"
        static_inf_secret = "static-inf-expiry-token-0123456789"
        static_dup_a = "static-dup-name-a-token-0123456789"
        static_dup_b = "static-dup-name-b-token-0123456789"
        auth.write_private(
            tokens_file,
            {
                "tokens": {
                    auth.digest(static_nan_secret): {
                        "name": "nan-bot",
                        "read_only": True,
                        "expires_at": "NaN",
                    },
                    auth.digest(static_inf_secret): {
                        "name": "inf-bot",
                        "read_only": True,
                        "expires_at": "Infinity",
                    },
                    auth.digest(static_dup_a): {
                        "name": "shared-name",
                        "read_only": True,
                        "toolsets": ["core"],
                    },
                    auth.digest(static_dup_b): {
                        "name": "shared-name",
                        "read_only": True,
                        "toolsets": ["core"],
                    },
                }
            },
        )
        assert await provider.load_access_token(static_nan_secret) is None
        assert await provider.load_access_token(static_inf_secret) is None
        tok_a = await provider.load_access_token(static_dup_a)
        tok_b = await provider.load_access_token(static_dup_b)
        assert tok_a is not None and tok_b is not None
        assert tok_a.client_id != tok_b.client_id

        ro_oauth = provider.issue("refresh-client", ["openid", "read_only"], None)
        assert ro_oauth.refresh_token is not None
        loaded_ref = await provider.load_refresh_token(
            type("C", (), {"client_id": "refresh-client"})(), ro_oauth.refresh_token
        )
        assert loaded_ref is not None
        with pytest.raises(TokenError) as ref_err:
            await provider.exchange_refresh_token(
                type("C", (), {"client_id": "refresh-client"})(),
                loaded_ref,
                ["openid"],
            )
        assert ref_err.value.error == "invalid_scope"

        with pytest.raises(BaseException) as bad_exc:
            async with srv.client("auto", query="toolsets=nonexistent") as bad_client:
                await bad_client.list_tools()
        leaves = _leaf_exceptions(bad_exc.value)
        assert any(
            isinstance(leaf, MCPError)
            and leaf.code == INVALID_PARAMS
            and "Unknown toolset" in leaf.message
            for leaf in leaves
        ), leaves

    try:
        asyncio.run(exercise())
    finally:
        tokens_file.unlink(missing_ok=True)
        srv.server._auth_server_provider._static_cache = None


def test_server_wide_readonly_env_is_fail_closed(monkeypatch):
    monkeypatch.setenv("TG_MCP_READONLY", "enabled")
    monkeypatch.setenv("TG_MCP_ARCHIVE", "0")
    monkeypatch.setenv("TG_MCP_CLONE", "0")
    scoping.clear_feature_cache()

    async def exercise():
        async with live().client("auto", query="toolsets=all") as client:
            listed = (await client.list_tools()).tools
            assert listed
            assert all(
                t.annotations is not None and t.annotations.read_only_hint is True
                for t in listed
            )
            reset_tg_calls()
            with pytest.raises(MCPError) as err:
                await client.call_tool(
                    "delete_message", {"chat": "Anna", "message_id": 9}
                )
            assert err.value.code == INVALID_PARAMS
            assert tg_calls() == []

    asyncio.run(exercise())


def test_response_payload_size_cap_updates_pagination_and_bounds_context(monkeypatch):
    monkeypatch.setenv("TG_MCP_MAX_RESPONSE_CHARS", "1500")
    big_messages = {
        "dialog": {"id": -1001, "name": "Busy Chat"},
        "page": {"oldest_id": 1, "newest_id": 39, "count": 39},
        "more": False,
        "messages": [
            {
                "id": 40 - i,
                "from": {"id": 100 + i, "name": f"User {i}"},
                "text": f"message number {40 - i} " + ("x" * 180),
            }
            for i in range(1, 40)
        ],
    }
    encoded = tools.out(big_messages)
    assert len(encoded) <= 1500
    parsed = json.loads(encoded)
    assert parsed["truncated"] is True
    assert parsed["omitted_items"] > 0
    assert parsed["more"] is True
    kept_ids = [m["id"] for m in parsed["messages"]]
    assert kept_ids
    assert parsed["page"]["oldest_id"] == min(kept_ids)
    assert parsed["page"]["newest_id"] == max(kept_ids)
    assert parsed["page"]["count"] == len(kept_ids)
    assert parsed["page"]["oldest_id"] > 1
    kept_sender_ids = {str(m["from_id"]) for m in parsed["messages"]}
    assert set(parsed.get("senders", {})) <= kept_sender_ids
    assert "untrusted_content" in parsed

    huge_context = {
        "dialog": {"id": -1001, "name": "Busy Chat"},
        "message": {"id": 50, "from": {"id": 1, "name": "Alice"}, "text": "target"},
        "context": [
            {
                "id": 50 - i,
                "from": {"id": 2, "name": "Bob"},
                "text": "ctx " + ("y" * 1000),
            }
            for i in range(1, 31)
        ],
    }
    ctx_encoded = tools.out(huge_context)
    assert len(ctx_encoded) <= 1500
    ctx_parsed = json.loads(ctx_encoded)
    assert ctx_parsed["truncated"] is True
    assert ctx_parsed["message"]["id"] == 50

    huge_first_msg = {
        "dialog": {"id": 1, "name": "Eve"},
        "messages": [{"id": 7, "text": "Z" * 10_000}],
    }
    first_encoded = tools.out(huge_first_msg)
    assert len(first_encoded) <= 1500
    first_parsed = json.loads(first_encoded)
    assert first_parsed["truncated"] is True
    assert len(first_parsed["messages"]) == 1
    assert "untrusted_content" in first_parsed

    huge_single = {
        "dialog": {"id": 1, "name": "Eve"},
        "message": {"id": 1, "text": "A" * 10_000},
    }
    single_encoded = tools.out(huge_single)
    assert len(single_encoded) <= 1500
    single_parsed = json.loads(single_encoded)
    assert single_parsed["truncated"] is True
    assert "untrusted_content" in single_parsed

    monkeypatch.setenv("TG_MCP_MAX_RESPONSE_CHARS", "512")
    tight_single = {
        "dialog": {"id": -1001, "name": "Long Dialog Name " + ("d" * 200)},
        "page": {"oldest_id": 7, "newest_id": 7, "count": 1},
        "more": False,
        "messages": [
            {
                "id": 7,
                "date": "2026-12-18T10:00:00Z",
                "from": {"id": 42, "name": "Alice " + ("a" * 200)},
                "text": "Z" * 1000,
            }
        ],
    }
    tight_encoded = tools.out(tight_single)
    assert len(tight_encoded) <= 512
    tight_parsed = json.loads(tight_encoded)
    assert tight_parsed["truncated"] is True
    assert tight_parsed["messages"][0]["id"] == 7
    assert tight_parsed["page"] == {"oldest_id": 7, "newest_id": 7, "count": 1}
    assert "omitted_items" not in tight_parsed
    assert not tight_parsed.get("more")
