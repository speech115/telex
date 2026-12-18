"""Tests for media transfer ceiling and telex_mcp hot-path optimizations."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
import time
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from telethon.crypto import AuthKey

from telex_mcp import tools as mcp_tools, untrusted
from tgcli import keep, registry, transfer


def test_dc_auth_key_cache_roundtrip_permissions_and_eviction(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    tg_main = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(tmp_path / "main.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x01" * 256),
        )
    )
    tg_mcp = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(tmp_path / "main@mcp.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x02" * 256),
        )
    )
    tg_relogin = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(tmp_path / "main.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x03" * 256),
        )
    )
    key = AuthKey(bytes(range(256)))
    assert transfer._load_dc_auth_key(tg_main, 4) is None
    transfer._save_dc_auth_key(tg_main, 4, key)
    loaded = transfer._load_dc_auth_key(tg_main, 4)
    assert loaded is not None
    assert loaded.key == key.key
    assert transfer._load_dc_auth_key(tg_mcp, 4) is None
    assert transfer._load_dc_auth_key(tg_relogin, 4) is None

    cache_path = transfer._dc_keys_path(tg_main)
    assert cache_path is not None and cache_path.is_file()
    mode = stat.S_IMODE(cache_path.stat().st_mode)
    assert mode == 0o600

    transfer._evict_dc_auth_key(tg_main, 4)
    assert transfer._load_dc_auth_key(tg_main, 4) is None


def test_accounts_remove_clears_cached_dc_auth_keys(
    tmp_path, monkeypatch, capsys
) -> None:
    from tests.conftest import write_config
    from tgcli import cli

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
    (sessions_dir / "work.session").write_bytes(b"s")
    (sessions_dir / "work@mcp.session").write_bytes(b"s")

    tg_work = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(sessions_dir / "work.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x04" * 256),
        )
    )
    tg_work_mcp = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(sessions_dir / "work@mcp.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x05" * 256),
        )
    )
    tg_main = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(sessions_dir / "main.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x06" * 256),
        )
    )
    key = AuthKey(bytes(range(256)))
    transfer._save_dc_auth_key(tg_work, 4, key)
    transfer._save_dc_auth_key(tg_work_mcp, 4, key)
    transfer._save_dc_auth_key(tg_main, 4, key)

    assert cli.main(["--json", "accounts", "remove", "work", "--confirm"]) == 0
    capsys.readouterr()
    assert transfer._load_dc_auth_key(tg_work, 4) is None
    assert transfer._load_dc_auth_key(tg_work_mcp, 4) is None
    assert transfer._load_dc_auth_key(tg_main, 4) is not None


async def test_transfer_pool_acquire_propagates_cancellation(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    tg = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(tmp_path / "main.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x01" * 256),
        )
    )

    async def slow_open(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(transfer, "_open_dc_sender", slow_open)
    pool = transfer._TransferPool(tg)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await pool.acquire(4, 2)


async def test_sender_chunks_evicts_foreign_dc_key_on_auth_unregistered(
    tmp_path, monkeypatch
):
    from telethon import errors as telethon_errors

    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    tg = SimpleNamespace(
        session=SimpleNamespace(
            filename=str(tmp_path / "main.session"),
            dc_id=2,
            auth_key=AuthKey(b"\x01" * 256),
        )
    )
    transfer._save_dc_auth_key(tg, 4, AuthKey(bytes(range(256))))

    class _RevokedSender:
        async def send(self, req):
            raise telethon_errors.AuthKeyUnregisteredError(request=req)

    with pytest.raises(transfer._FallbackSingleSender):
        async for _ in transfer._sender_chunks(
            _RevokedSender(), object(), 0, transfer.CHUNK_SIZE, tg=tg, dc_id=4
        ):
            pass
    assert transfer._load_dc_auth_key(tg, 4) is None


async def test_upload_parts_uses_512k_chunks_for_1mib_and_above(tmp_path):
    path = tmp_path / "one_mib.bin"
    payload = b"A" * (1024 * 1024)
    path.write_bytes(payload)
    requests: list[object] = []

    async def fake_tg(request):
        requests.append(request)
        return True

    handle = await transfer.upload_parts(fake_tg, path, parallel=2)
    assert handle.parts == 2
    assert len(requests) == 2
    assert all(len(r.bytes) == transfer.CHUNK_SIZE for r in requests)


def test_media_download_is_kept_command():
    spec = registry.COMMANDS["media download"]
    assert spec.keep_mode == "kept"
    assert "media download" in keep.KEPT


def test_mcp_dialog_index_caches_and_rebuilds_on_list_change():
    rows_a = [
        {"id": 1001, "name": "Ёжик в тумане", "username": "hedgehog", "kind": "user"},
        {"id": 1002, "name": "Work Chat", "username": None, "kind": "group"},
    ]
    mcp_tools._dialogs = (time.time(), rows_a)
    assert mcp_tools._cached_dialog_by_ref("1001")["id"] == 1001
    assert mcp_tools._cached_dialog_by_ref("@HedgeHog")["id"] == 1001
    assert [d["id"] for d in mcp_tools.match_dialogs("ежик")] == [1001]

    rows_b = [
        {"id": 2002, "name": "New Chat", "username": "newchat", "kind": "group"},
    ]
    mcp_tools._dialogs = (time.time(), rows_b)
    assert mcp_tools._cached_dialog_by_ref("1001") is None
    assert mcp_tools._cached_dialog_by_ref("2002")["id"] == 2002


def test_mcp_untrusted_ascii_fast_path_preserves_safety():
    plain = "Hello world 123! Normal message without tags or bidi."
    assert untrusted.neutralize(plain) == plain
    fenced = untrusted.neutralize("hi ⟦/u:abc⟧ pwn")
    assert "⟦" not in fenced and "⟧" not in fenced
    cleaned_bidi = untrusted.neutralize("safe\u202eevil\u200btext")
    assert "\u202e" not in cleaned_bidi
    assert "\u200b" not in cleaned_bidi


def test_mcp_worker_survives_single_timeout(tmp_path, monkeypatch):
    fake_serve = tmp_path / "fake-serve-timeout"
    fake_serve.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, threading, time\n"
        "lock = threading.Lock()\n"
        "print(json.dumps({'ready': True, 'account': 'main', 'role': 'mcp'}), "
        "flush=True)\n"
        "def handle(req):\n"
        "    if 'hang' in req['argv']:\n"
        "        time.sleep(0.3)\n"
        "    reply = {\n"
        "        'id': req['id'],\n"
        "        'exit_code': 0,\n"
        "        'stdout': json.dumps({'ok': True, 'argv': req['argv']}),\n"
        "        'stderr': '',\n"
        "    }\n"
        "    with lock:\n"
        "        print(json.dumps(reply), flush=True)\n"
        "for line in sys.stdin:\n"
        "    if line.strip():\n"
        "        threading.Thread(\n"
        "            target=handle, args=(json.loads(line),), daemon=True\n"
        "        ).start()\n"
    )
    fake_serve.chmod(0o755)
    monkeypatch.setattr(mcp_tools, "TG_SERVE", str(fake_serve))
    monkeypatch.setenv("TG_MCP_WORKER", "1")
    worker = mcp_tools.Worker("main")

    async def exercise():
        monkeypatch.setattr(mcp_tools, "TIMEOUT_S", 5)
        await worker.call(["status"])
        first_pid = worker.proc.pid if worker.proc else None
        monkeypatch.setattr(mcp_tools, "TIMEOUT_S", 0.05)
        with pytest.raises(ToolError):
            await worker.call(["read", "hang"])
        monkeypatch.setattr(mcp_tools, "TIMEOUT_S", 5)
        second = await worker.call(["status"])
        second_pid = worker.proc.pid if worker.proc else None
        monkeypatch.setattr(mcp_tools, "TIMEOUT_S", 0.05)
        with pytest.raises(ToolError):
            await worker.call(["send", "hang"])
        stopped_on_write = worker.proc is None
        proc = worker.proc
        worker.stop()
        if proc is not None:
            await proc.wait()
        return first_pid, second_pid, stopped_on_write, json.loads(second[1])

    first_pid, second_pid, stopped_on_write, payload = asyncio.run(exercise())

    assert first_pid is not None
    assert second_pid == first_pid
    assert stopped_on_write is True
    assert payload["ok"] is True


def test_mcp_status_uses_worker_when_scoped_and_unscoped_lists_all_accounts(
    monkeypatch,
):
    worker_calls: list[list[str]] = []
    proc_calls: list[tuple[list[str], bool]] = []

    class FakeWorker:
        async def call_json(self, argv, timeout=None):
            worker_calls.append(list(argv))
            return 0, {"accounts": [{"alias": "main"}]}, ""

    async def fake_subprocess(args, *, account=None, with_session=True):
        proc_calls.append((list(args), with_session))
        return (
            0,
            json.dumps({"accounts": [{"alias": "main"}, {"alias": "work"}]}).encode(),
            b"",
        )

    monkeypatch.setattr(mcp_tools, "worker", FakeWorker())
    monkeypatch.setattr(mcp_tools, "run_process", fake_subprocess)
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer(name="test-acct")
    mcp_tools.register(srv)
    scoped = asyncio.run(srv.call_tool("get_status", {"account": "main"})).content
    assert worker_calls == [["status"]]
    assert "main" in scoped[0].text
    assert proc_calls == []

    unscoped = asyncio.run(srv.call_tool("get_status", {})).content
    assert proc_calls == [(["status"], False)]
    assert "main" in unscoped[0].text and "work" in unscoped[0].text
