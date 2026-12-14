"""Tests for extended telex_mcp tools and CLI parity."""

from __future__ import annotations

import asyncio
import json

from mcp.server.mcpserver import MCPServer

from telex_mcp import tools


def test_extended_mcp_tools_registered_and_hide_approval():
    server = MCPServer("telex-test")
    tools.register(server)
    registered = {t.name: t for t in asyncio.run(server.list_tools())}
    expected_reads = {
        "tg_status",
        "tg_archive_search",
        "tg_archive_read",
        "tg_clone_status",
        "tg_members",
        "tg_invites",
    }
    expected_writes = {
        "tg_chat",
        "tg_invite",
        "tg_member_action",
        "tg_dialog",
        "tg_message_action",
        "tg_profile_set",
        "tg_clone",
    }
    assert expected_reads <= set(registered)
    assert expected_writes <= set(registered)
    for name in expected_writes:
        props = registered[name].input_schema.get("properties", {})
        assert "approval" not in props, f"{name} leaked approval into schema"


def test_extended_mcp_tools_route_to_tg_cli(monkeypatch):
    calls: list[tuple[tuple, str | None]] = []

    async def fake_tg(*args, account=None, **_kw):
        calls.append((args, account))
        return {"ok": True, "args": list(args)}

    async def fake_chat_ref(chat, *, strict=False, account=None):
        return (chat, None)

    monkeypatch.setattr(tools, "tg", fake_tg)
    monkeypatch.setattr(tools, "chat_ref", fake_chat_ref)
    monkeypatch.setenv("TG_MCP_ELICITATION", "0")

    server = MCPServer("telex-test")
    tools.register(server)

    async def call(name: str, **kwargs):
        result = await server.call_tool(name, kwargs)
        block = result.content[0]
        return json.loads(block.text)

    async def exercise():
        res = await call("tg_status")
        assert res["args"] == ["status"]

        res = await call("tg_members", chat="@group", admins=True, limit=10)
        assert res["args"] == [
            "members",
            "list",
            "--admins",
            "--limit",
            "10",
            "--",
            "@group",
        ]

        res = await call("tg_members", chat="@group", requests=True)
        assert res["args"] == ["members", "requests", "--limit", "50", "--", "@group"]

        res = await call("tg_chat", action="join", target="https://t.me/+abc123456")
        assert res["args"] == ["chat", "join", "--", "https://t.me/+abc123456"]

        res = await call(
            "tg_member_action",
            action="admin-set",
            chat="@group",
            user="@bob",
            preset="mod",
            rights=["pin_messages"],
        )
        assert res["args"] == [
            "members",
            "admin-set",
            "--preset",
            "mod",
            "--pin-messages",
            "--",
            "@group",
            "@bob",
        ]

        res = await call(
            "tg_message_action",
            action="bot-click",
            chat="@bot",
            message_id=7,
            button="Pay",
        )
        assert res["args"] == ["bot", "click", "--button", "Pay", "--", "@bot", 7]

        res = await call("tg_dialog", action="mute", chat="@chan", unmute=True)
        assert res["args"] == ["dialog", "mute", "--unmute", "--", "@chan"]

        res = await call("tg_send", chat="@chan", poll="Q?", poll_options=["A", "B"])
        assert "--poll" in res["args"]
        assert "--option" in res["args"]

    asyncio.run(exercise())
