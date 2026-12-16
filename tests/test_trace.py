"""Opt-in span tracing closure and zero-side-effect default tests."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from telethon.tl import types

from tests.conftest import FakeClient, make_session_fake
from tgcli import cli, registry, remote, trace
from tgcli.parser import shared_tree


def _read_traces(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def test_trace_disabled_by_default(config_env, capsys) -> None:
    code = cli.main(["--json", "accounts", "list"])
    assert code == 0
    captured = capsys.readouterr()
    assert "tgcli.trace" not in captured.err
    assert json.loads(captured.out)["default_account"] == "main"


def test_trace_stderr_mode_preserves_stdout_json(
    config_env, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("TGCLI_TRACE", "1")
    code = cli.main(["--json", "accounts", "list"])
    assert code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["default_account"] == "main"
    lines = [
        line for line in captured.err.splitlines() if line.startswith("tgcli.trace ")
    ]
    assert len(lines) == 1
    record = json.loads(lines[0].removeprefix("tgcli.trace "))
    assert record["command"] == "accounts list"
    assert record["command_class"] == "local-read"
    assert 0.95 <= record["closure_ratio"] <= 1.02


def test_trace_span_closure_across_all_command_classes(
    config_env, monkeypatch, tmp_path, capsys
) -> None:
    trace_file = tmp_path / "traces.jsonl"
    monkeypatch.setenv("TGCLI_TRACE_FILE", str(trace_file))
    fake = FakeClient(me=types.User(id=1, first_name="Me"))

    async def _delete_messages(peer, ids, revoke=True):
        return None

    fake.delete_messages = _delete_messages  # type: ignore[attr-defined]
    make_session_fake(monkeypatch, fake)

    assert cli.main(["--json", "status"]) == 0
    assert cli.main(["--json", "dialogs", "--limit", "5"]) == 0
    assert cli.main(["--json", "delete", "me", "1"]) == 0
    assert cli.main(["--json", "archive", "init"]) == 0
    assert cli.main(["--json", "archive", "status"]) == 0

    monkeypatch.setattr(remote, "clone_host", lambda spec, cfg: "ubuntu-vps")
    monkeypatch.setattr(
        remote,
        "run",
        lambda host, argv, timeout: remote.Reply(0, '{"clones":[]}\n', ""),
    )
    assert cli.main(["--json", "clone", "status"]) == 0

    captured = capsys.readouterr()
    assert "tgcli.trace" not in captured.err

    records = _read_traces(trace_file)
    by_class = {rec["command_class"]: rec for rec in records}
    expected = {
        "local-read",
        "read",
        "write",
        "archive-write",
        "archive-read",
        "remote-clone",
    }
    assert set(by_class) == expected
    for cls_name, rec in by_class.items():
        assert 0.95 <= rec["closure_ratio"] <= 1.02, (cls_name, rec)
        assert sum(rec["spans"].values()) == pytest.approx(rec["span_sum_ms"], abs=0.05)


def test_trace_concurrent_rpc_spans_do_not_double_count() -> None:
    rec = trace.SpanRecorder()

    async def _run() -> None:
        with rec.handler_span():

            async def one(name: str) -> None:
                with rec.rpc_span(name):
                    await asyncio.sleep(0.015)

            await asyncio.gather(one("GetHistoryRequest"), one("GetPeerDialogsRequest"))

    with rec.span("event_loop"):
        asyncio.run(_run())
    snap = rec.snapshot(
        command="read",
        command_class="read",
        transport="keeper",
        source="live",
        exit_code=0,
    )
    assert snap["rpc_count"] == 2
    assert 0.95 <= snap["closure_ratio"] <= 1.02
    assert snap["spans"]["rpc"] <= snap["wall_ms"] + 0.5


def test_trace_run_parsed_json_closure(config_env, monkeypatch, tmp_path) -> None:
    trace_file = tmp_path / "served.jsonl"
    monkeypatch.setenv("TGCLI_TRACE_FILE", str(trace_file))
    parser = shared_tree()
    argv = ["--json", "accounts", "list"]
    t0 = time.perf_counter_ns()
    parsed = parser.parse_args(argv)
    spec = registry.lookup(parsed)
    reply = cli.run_parsed_json(parsed, spec, parser, argv=argv, raw=True)
    assert reply["exit_code"] == 0
    assert t0 > 0
    records = _read_traces(trace_file)
    assert len(records) == 1
    assert 0.95 <= records[0]["closure_ratio"] <= 1.02
