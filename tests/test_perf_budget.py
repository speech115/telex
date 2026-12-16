"""Deterministic CI performance budgets covering every registered tgcli command.

Enforces four structural roofline contracts in `./scripts/gate.sh`:
1. Exhaustive budget table: every command in `registry.COMMANDS` has a declared
   transport class, warm `N_min` RPC ceiling, and offline import policy.
2. Transport consistency: every command's declared transport matches `keep.py`
   and `registry.COMMANDS[cmd].keep_mode`.
3. Import isolation: offline/local commands and warm peer-index hits execute
   with zero `telethon` modules imported.
4. Span closure & RPC ceilings: representative commands across all command
   classes achieve `closure_ratio >= 0.95` and `rpc_count <= n_min_rpcs`.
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
    "read": CommandBudget("kept", 1, True),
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


def test_perf_budget_covers_every_registered_command() -> None:
    assert set(PERF_BUDGETS) == set(registry.COMMANDS)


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


def test_offline_and_cached_commands_import_zero_telethon(config_env) -> None:
    alice = types.User(
        id=101, access_hash=111, first_name="Alice", username="alice_u", contact=True
    )
    row = peer_index.entity_to_row(alice, is_contact=True)
    assert row is not None
    peer_index.upsert_peers("main", [row], mark_synced="contacts")

    script = "\n".join(
        [
            "import sys",
            "from tgcli import cli",
            "for argv in (",
            "    ['--json', 'status'],",
            "    ['--json', 'accounts', 'list'],",
            "    ['--json', 'accounts', 'show', 'main'],",
            "    ['--json', 'doctor'],",
            "    ['--json', 'clone', 'status'],",
            "    ['--json', 'contacts', 'alice'],",
            "    ['--json', 'resolve', '@alice_u'],",
            "    ['--json', 'info', '@alice_u'],",
            "):",
            "    rc = cli.main(argv)",
            "    assert rc == 0, f'{argv} failed with {rc}'",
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
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


class _BudgetClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tgcli_session_name = "main"

    async def __call__(self, request):
        self.call_requests.append(request)
        if isinstance(request, functions.messages.SendMessageRequest):
            return types.UpdateShortSentMessage(
                id=42,
                pts=1,
                pts_count=1,
                date=datetime(2026, 12, 16, tzinfo=UTC),
                out=True,
            )
        if isinstance(request, functions.messages.ReadHistoryRequest):
            return types.messages.AffectedMessages(pts=1, pts_count=0)
        if isinstance(request, functions.messages.ToggleDialogPinRequest):
            return True
        if isinstance(request, functions.messages.SendReactionRequest):
            return types.Updates(updates=[], users=[], chats=[], date=0, seq=0)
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

    msg = SimpleNamespace(
        id=1,
        date=datetime(2026, 12, 16, tzinfo=UTC),
        text="hello",
        raw_text="hello",
        message="hello",
        chat=me,
        sender=me,
        sender_id=777,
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
    fake = _BudgetClient(
        messages=[msg],
        entities={"me": me, 101: alice, "101": alice},
        me=me,
    )
    make_session_fake(monkeypatch, fake)

    cases: list[tuple[str, list[str]]] = [
        ("status", ["--json", "status"]),
        ("accounts list", ["--json", "accounts", "list"]),
        ("contacts", ["--json", "contacts", "alice"]),
        ("resolve", ["--json", "resolve", "@alice_u"]),
        ("info", ["--json", "info", "@alice_u"]),
        ("read", ["--json", "read", "me", "--limit", "5", "--live"]),
        ("send", ["--json", "send", "101", "hi"]),
        ("dialog mark-read", ["--json", "dialog", "mark-read", "101"]),
        ("dialog pin", ["--json", "dialog", "pin", "101"]),
        ("react", ["--json", "react", "101", "1", "👍"]),
    ]

    for cmd_name, argv in cases:
        fake.call_requests.clear()
        assert cli.main(argv) == 0, argv
        capsys.readouterr()
        ceiling = PERF_BUDGETS[cmd_name].n_min_rpcs
        assert ceiling is not None
        assert len(fake.call_requests) <= ceiling, (
            f"{cmd_name} used {len(fake.call_requests)} RPCs, budget {ceiling}"
        )

    records = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == len(cases)
    for rec in records:
        ratio = rec["closure_ratio"]
        assert 0.95 <= ratio <= 1.05, (
            f"closure_ratio={ratio} out of bounds for {rec['command']}"
        )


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
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
