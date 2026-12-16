"""Deterministic CI performance budgets covering every registered tgcli command.

Enforces four structural roofline contracts in `./scripts/gate.sh`:
1. Exhaustive budget table: every command in `registry.COMMANDS` has a declared
   transport class, warm `N_min` RPC ceiling, and offline import policy.
2. Transport consistency: every command's declared transport matches `keep.py`
   and `registry.COMMANDS[cmd].keep_mode`.
3. Import isolation: every command with `imports_telethon=False` in
   `PERF_BUDGETS` (plus `telex_mcp`) executes in a fresh interpreter with zero
   `telethon` modules imported.
4. Wire-RPC ceilings, cold `doctor` AES probe, and span closure (`>= 0.95`).
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace

from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake
from tgcli import cli, keep, peer_index, registry
from tgcli.commands import doctor as doctor_cmd


@dataclass(frozen=True)
class CommandBudget:
    transport: str
    n_min_rpcs: int | None
    imports_telethon: bool


PERF_BUDGETS: dict[str, CommandBudget] = {
    "accounts list": CommandBudget("warm_offline", 0, False),
    "accounts show": CommandBudget("warm_offline", 0, False),
    "accounts remove": CommandBudget("cold", 0, False),
    "accounts login": CommandBudget("cold", None, True),
    "archive list": CommandBudget("warm_offline", 0, False),
    "archive read": CommandBudget("warm_offline", 0, False),
    "archive search": CommandBudget("warm_offline", 0, False),
    "archive status": CommandBudget("warm_offline", 0, False),
    "archive transcribe": CommandBudget("cold", 0, False),
    "archive prune-media": CommandBudget("cold", 0, False),
    "archive init": CommandBudget("cold", None, True),
    "archive add": CommandBudget("cold", None, True),
    "archive remove": CommandBudget("cold", None, True),
    "archive backfill": CommandBudget("cold", None, True),
    "archive sync": CommandBudget("cold", None, True),
    "clone status": CommandBudget("warm_offline", 0, False),
    "clone init": CommandBudget("cold", None, True),
    "clone sync": CommandBudget("cold", None, True),
    "clone verify": CommandBudget("cold", None, True),
    "doctor": CommandBudget("cold", 0, False),
    "status": CommandBudget("warm_offline", 0, False),
    "events tail": CommandBudget("cold", 0, False),
    "events webhook": CommandBudget("cold", 0, False),
    "events dlq": CommandBudget("cold", 0, False),
    "events channel": CommandBudget("cold", 0, False),
    "setup": CommandBudget("cold", None, True),
    "dialogs": CommandBudget("kept", 1, True),
    "contacts": CommandBudget("kept", 0, False),
    "inbox": CommandBudget("kept", None, True),
    "info": CommandBudget("kept", 0, False),
    "message": CommandBudget("kept", 2, True),
    "read": CommandBudget("kept", 2, True),
    "resolve": CommandBudget("kept", 0, False),
    "search": CommandBudget("kept", 2, True),
    "media manifest": CommandBudget("kept", None, True),
    "media download": CommandBudget("kept", 2, True),
    "send": CommandBudget("warm_write", 1, True),
    "edit": CommandBudget("warm_write", 1, True),
    "delete": CommandBudget("warm_write", 1, True),
    "forward": CommandBudget("warm_write", 2, True),
    "chat join": CommandBudget("warm_write", 1, True),
    "chat leave": CommandBudget("warm_write", 1, True),
    "chat create": CommandBudget("warm_write", 1, True),
    "chat edit": CommandBudget("warm_write", 1, True),
    "invite list": CommandBudget("kept", 1, True),
    "invite create": CommandBudget("warm_write", 1, True),
    "invite revoke": CommandBudget("warm_write", 1, True),
    "members list": CommandBudget("kept", 1, True),
    "members add": CommandBudget("warm_write", 1, True),
    "members ban": CommandBudget("warm_write", 1, True),
    "members unban": CommandBudget("warm_write", 1, True),
    "members admin-set": CommandBudget("warm_write", 1, True),
    "members admin-revoke": CommandBudget("warm_write", 1, True),
    "members requests": CommandBudget("kept", 1, True),
    "members approve": CommandBudget("warm_write", 1, True),
    "members reject": CommandBudget("warm_write", 1, True),
    "dialog mark-read": CommandBudget("warm_write", 1, True),
    "dialog mark-unread": CommandBudget("warm_write", 1, True),
    "dialog mute": CommandBudget("warm_write", 1, True),
    "dialog pin": CommandBudget("warm_write", 1, True),
    "dialog archive": CommandBudget("warm_write", 1, True),
    "react": CommandBudget("warm_write", 1, True),
    "pin": CommandBudget("warm_write", 1, True),
    "vote": CommandBudget("warm_write", 1, True),
    "bot click": CommandBudget("warm_write", 2, True),
    "profile set": CommandBudget("warm_write", 1, True),
}

_OFFLINE_ARGV: dict[str, tuple[list[str], tuple[int, ...]]] = {
    "accounts list": (["--json", "accounts", "list"], (0,)),
    "accounts show": (["--json", "accounts", "show", "main"], (0,)),
    "accounts remove": (["--json", "accounts", "remove", "main"], (0, 2)),
    "archive list": (["--json", "archive", "list"], (0,)),
    "archive read": (["--json", "archive", "read", "101"], (0,)),
    "archive search": (["--json", "archive", "search", "hello"], (0,)),
    "archive status": (["--json", "archive", "status"], (0,)),
    "archive transcribe": (["--json", "archive", "transcribe"], (0, 2, 4)),
    "archive prune-media": (
        ["--json", "archive", "prune-media", "--dry-run"],
        (0,),
    ),
    "clone status": (["--json", "clone", "status"], (0,)),
    "doctor": (["--json", "doctor"], (0,)),
    "status": (["--json", "status"], (0,)),
    "events tail": (["--json", "events", "tail", "--limit", "1"], (0,)),
    "events webhook": (
        ["--json", "events", "webhook", "--url", "https://example.com"],
        (0, 2),
    ),
    "events dlq": (["--json", "events", "dlq"], (0,)),
    "events channel": (["--json", "events", "channel"], (0,)),
    "contacts": (["--json", "contacts", "alice"], (0,)),
    "resolve": (["--json", "resolve", "@alice_u"], (0,)),
    "info": (["--json", "info", "@alice_u"], (0,)),
}


def test_perf_budget_covers_every_registered_command() -> None:
    assert set(PERF_BUDGETS) == set(registry.COMMANDS)
    expected_offline = {
        cmd for cmd, budget in PERF_BUDGETS.items() if not budget.imports_telethon
    }
    assert set(_OFFLINE_ARGV) == expected_offline


def test_perf_budget_transport_matches_keep_and_registry() -> None:
    for cmd, budget in PERF_BUDGETS.items():
        spec = registry.COMMANDS[cmd]
        if budget.transport == "kept":
            assert cmd in keep.KEPT, cmd
            assert spec.keep_mode == "kept", cmd
        elif budget.transport == "warm_write":
            assert cmd in keep.WARM_WRITES, cmd
        elif budget.transport == "warm_offline":
            assert cmd in keep.WARM_OFFLINE, cmd
        elif budget.transport == "cold":
            assert cmd not in keep.SERVED_COMMANDS, cmd
        else:
            raise AssertionError(f"unknown transport {budget.transport!r} for {cmd}")


def test_offline_and_cached_commands_import_zero_telethon(
    config_env, monkeypatch
) -> None:
    import ast
    from pathlib import Path

    from tgcli.archive import store as archive_store

    monkeypatch.setenv("TGCLI_READONLY", "1")
    monkeypatch.setenv("TGCLI_KEEP", "0")
    alice = types.User(
        id=101, access_hash=111, first_name="Alice", username="alice_u", contact=True
    )
    row = peer_index.entity_to_row(alice, is_contact=True)
    assert row is not None
    peer_index.upsert_peers("main", [row], mark_synced="contacts")

    account_dir = archive_store.ensure_account_dir(
        archive_store.default_archive_root(), "main"
    )
    conn = archive_store.connect(archive_store.db_path_for(account_dir))
    try:
        archive_store.ensure_meta(conn, account_user_id=777, account_alias="main")
        archive_store.add_scope(
            conn,
            peer_id=101,
            kind="user",
            title="Alice",
            username="alice_u",
            chat_ref="101",
        )
        archive_store.upsert_message(
            conn,
            101,
            {
                "id": 1,
                "date": "2026-12-16T00:00:00+00:00",
                "text": "hello from archive",
                "from": {"id": 101, "name": "Alice"},
            },
        )
        conn.commit()
    finally:
        conn.close()

    events_src = Path(registry.__file__).parent / "commands" / "events.py"
    events_tree = ast.parse(events_src.read_text(encoding="utf-8"))
    for node in ast.walk(events_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not (
                    alias.name == "telethon" or alias.name.startswith("telethon.")
                ), f"events.py imports {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not (
                node.module == "telethon" or node.module.startswith("telethon.")
            ), f"events.py imports from {node.module}"

    items = [
        (name, argv, list(allowed))
        for name, (argv, allowed) in sorted(_OFFLINE_ARGV.items())
    ]
    script = "\n".join(
        [
            "import json, sys",
            "from tgcli import cli",
            f"cases = {json.dumps(items)!r}",
            "for name, argv, allowed in json.loads(cases):",
            "    rc = cli.main(argv)",
            "    assert rc in allowed, f'{name} ({argv}) returned {rc}'",
            "loaded = [",
            "    m for m in sys.modules",
            "    if m == 'telethon' or m.startswith('telethon.')",
            "]",
            "assert not loaded, f'telethon imported: {loaded[:5]}'",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


class _BudgetClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tgcli_session_name = "main"
        me_obj = kwargs.get("me")
        self._mb_entity_cache = SimpleNamespace(
            self_id=me_obj.id if me_obj is not None else 777
        )
        self.wire_ops: list[str] = []

    async def get_me(self, *args, **kwargs):
        self.wire_ops.append("get_me")
        return await super().get_me(*args, **kwargs)

    async def get_input_entity(self, key):
        if isinstance(
            key,
            (
                types.InputPeerSelf,
                types.InputPeerUser,
                types.InputPeerChat,
                types.InputPeerChannel,
            ),
        ):
            return key
        if isinstance(key, str) and key.lower() in ("me", "self"):
            return types.InputPeerSelf()
        if isinstance(key, int) and key in self._entities:
            ent = self._entities[key]
            if isinstance(ent, types.User):
                return types.InputPeerUser(
                    user_id=ent.id, access_hash=ent.access_hash or 0
                )
        self.wire_ops.append("get_input_entity")
        return await super().get_input_entity(key)

    async def get_entity(self, ref):
        self.wire_ops.append("get_entity")
        return await super().get_entity(ref)

    async def get_messages(self, entity, *args, **kwargs):
        self.wire_ops.append("get_messages")
        return await super().get_messages(entity, *args, **kwargs)

    def iter_messages(self, entity, *args, **kwargs):
        self.wire_ops.append("iter_messages")
        return super().iter_messages(entity, *args, **kwargs)

    def iter_dialogs(self, *args, **kwargs):
        self.wire_ops.append("iter_dialogs")
        return super().iter_dialogs(*args, **kwargs)

    def iter_participants(self, *args, **kwargs):
        self.wire_ops.append("iter_participants")
        return super().iter_participants(*args, **kwargs)

    async def edit_message(self, entity, message_id, text, *args, **kwargs):
        self.wire_ops.append("edit_message")
        return SimpleNamespace(
            id=message_id,
            text=text,
            edit_date=datetime(2026, 12, 16, tzinfo=UTC),
        )

    async def delete_messages(self, entity, message_ids, *args, **kwargs):
        self.wire_ops.append("delete_messages")
        return [types.messages.AffectedMessages(pts=1, pts_count=1)]

    async def __call__(self, request):
        self.wire_ops.append(type(request).__name__)
        if isinstance(request, functions.messages.SendMessageRequest):
            self.call_requests.append(request)
            return types.UpdateShortSentMessage(
                id=42,
                pts=1,
                pts_count=1,
                date=datetime(2026, 12, 16, tzinfo=UTC),
                out=True,
            )
        if isinstance(request, functions.messages.ReadHistoryRequest):
            self.call_requests.append(request)
            return types.messages.AffectedMessages(pts=1, pts_count=0)
        if isinstance(request, functions.messages.ToggleDialogPinRequest):
            self.call_requests.append(request)
            return True
        if isinstance(request, functions.messages.SendReactionRequest):
            self.call_requests.append(request)
            return types.Updates(updates=[], users=[], chats=[], date=0, seq=0)
        if isinstance(request, functions.messages.EditMessageRequest):
            self.call_requests.append(request)
            return types.Updates(updates=[], users=[], chats=[], date=0, seq=0)
        if isinstance(request, functions.messages.DeleteMessagesRequest):
            self.call_requests.append(request)
            return types.messages.AffectedMessages(pts=1, pts_count=1)
        return await super().__call__(request)


def test_warm_rpc_ceilings_and_span_closure_across_command_classes(
    config_env, tmp_path, monkeypatch, capsys
) -> None:
    trace_file = tmp_path / "budget-trace.jsonl"
    monkeypatch.setenv("TGCLI_TRACE_FILE", str(trace_file))
    monkeypatch.setenv("TGCLI_READONLY", "0")

    alice = types.User(
        id=101, access_hash=111, first_name="Alice", username="alice_u", contact=True
    )
    me = types.User(
        id=777, access_hash=777, first_name="Self", username="self_u", is_self=True
    )
    row = peer_index.entity_to_row(alice, is_contact=True)
    assert row is not None
    peer_index.upsert_peers("main", [row], mark_synced="contacts", self_peer_id=777)
    peer_index.record_entity("main", me, is_self=True)

    def _msg(chat_entity, msg_id: int):
        return SimpleNamespace(
            id=msg_id,
            date=datetime(2026, 12, 16, tzinfo=UTC),
            text="hello",
            raw_text="hello",
            message="hello",
            chat=chat_entity,
            sender=chat_entity,
            sender_id=chat_entity.id,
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

    dlg = SimpleNamespace(
        id=101,
        name="Alice",
        entity=alice,
        unread_count=0,
        is_group=False,
        is_channel=False,
        date=datetime(2026, 12, 16, tzinfo=UTC),
        message=_msg(alice, 2),
        dialog=SimpleNamespace(
            unread_mentions_count=0, read_inbox_max_id=2, read_outbox_max_id=2
        ),
    )
    fake = _BudgetClient(
        dialogs=[dlg],
        messages=[_msg(me, 1)],
        entities={"me": me, 101: alice, "101": alice},
        me=me,
    )
    make_session_fake(monkeypatch, fake)

    cases: list[tuple[str, list[str], int]] = [
        ("status", ["--json", "status"], 0),
        ("accounts list", ["--json", "accounts", "list"], 0),
        ("contacts", ["--json", "contacts", "alice"], 0),
        ("resolve", ["--json", "resolve", "@alice_u"], 0),
        ("info", ["--json", "info", "@alice_u"], 0),
        ("dialogs", ["--json", "dialogs", "--limit", "10"], 1),
        ("read", ["--json", "read", "me", "--limit", "5", "--live"], 1),
        ("send", ["--json", "send", "101", "hi"], 1),
        ("dialog mark-read", ["--json", "dialog", "mark-read", "101"], 1),
        ("dialog pin", ["--json", "dialog", "pin", "101"], 1),
        ("react", ["--json", "react", "101", "1", "👍"], 1),
        ("edit", ["--json", "edit", "101", "1", "fixed"], 1),
        ("delete", ["--json", "delete", "101", "1"], 1),
    ]

    for cmd_name, argv, max_wire_ops in cases:
        fake.call_requests.clear()
        fake.wire_ops.clear()
        assert cli.main(argv) == 0, argv
        capsys.readouterr()
        ceiling = PERF_BUDGETS[cmd_name].n_min_rpcs
        assert ceiling is not None
        assert max_wire_ops <= ceiling
        assert len(fake.wire_ops) <= max_wire_ops, (
            f"{cmd_name} used {fake.wire_ops}, budget {max_wire_ops}"
        )

    fake._messages = [_msg(alice, 2)]
    fake.wire_ops.clear()
    assert cli.main(["--json", "read", "101", "--limit", "5", "--live"]) == 0
    capsys.readouterr()
    assert len(fake.wire_ops) <= PERF_BUDGETS["read"].n_min_rpcs

    records = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == len(cases) + 1
    for rec in records:
        ratio = rec["closure_ratio"]
        assert 0.95 <= ratio <= 1.05, (
            f"closure_ratio={ratio} out of bounds for {rec['command']}"
        )


def test_doctor_cold_aes_backend_probe_and_macos_safety(monkeypatch) -> None:
    import ctypes
    import ctypes.util
    import importlib.util
    import platform

    monkeypatch.delitem(sys.modules, "telethon.crypto.aes", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(
        ctypes.cdll,
        "LoadLibrary",
        lambda path: SimpleNamespace(AES_ige_encrypt=object()),
    )

    looked_up: list[str] = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "mac_ver", lambda: ("", ("", "", ""), ""))

    def _forbid_unversioned(name: str):
        looked_up.append(name)
        return "/usr/lib/libssl.dylib"

    monkeypatch.setattr(ctypes.util, "find_library", _forbid_unversioned)
    assert doctor_cmd._has_libssl_ige() is False
    assert looked_up == []
    assert doctor_cmd._aes_backend() == "pyaes"

    monkeypatch.setattr(platform, "mac_ver", lambda: ("14.5", ("", "", ""), "arm64"))
    monkeypatch.setattr(
        ctypes.util,
        "find_library",
        lambda name: "/usr/lib/libssl.46.dylib" if name == "libssl.46" else None,
    )
    assert doctor_cmd._has_libssl_ige() is True
    assert doctor_cmd._aes_backend() == "libssl"

    monkeypatch.setattr(
        platform, "mac_ver", lambda: ("10.14.6", ("", "", ""), "x86_64")
    )
    monkeypatch.setattr(
        ctypes.util,
        "find_library",
        lambda name: "/usr/lib/libssl.dylib" if name == "ssl" else None,
    )
    assert doctor_cmd._has_libssl_ige() is True

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        ctypes.util,
        "find_library",
        lambda name: "/usr/lib/libssl.so.3" if name == "ssl" else None,
    )
    assert doctor_cmd._has_libssl_ige() is True

    monkeypatch.setattr(
        ctypes.cdll,
        "LoadLibrary",
        lambda path: SimpleNamespace(),
    )
    assert doctor_cmd._has_libssl_ige() is False

    def _raise_oserror(path: str):
        raise OSError("missing")

    monkeypatch.setattr(ctypes.cdll, "LoadLibrary", _raise_oserror)
    assert doctor_cmd._has_libssl_ige() is False

    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if name == "cryptg" else None
    )
    assert doctor_cmd._aes_backend() == "cryptg"


def test_telex_mcp_imports_zero_telethon() -> None:
    script = (
        "import sys; import telex_mcp, telex_mcp.tools, telex_mcp.untrusted; "
        "loaded = [m for m in sys.modules "
        "if m == 'telethon' or m.startswith('telethon.')]; "
        "assert not loaded, f'telethon imported by telex_mcp: {loaded[:5]}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
