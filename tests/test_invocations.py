import os

import pytest

from tgcli import invocations
from tgcli.state_paths import state_dir

pytestmark = pytest.mark.macos_os


def test_invocation_journal_file_is_0600_in_0700_root(wide_umask):
    invocations.log_invocation(command="send", exit_code=0, duration_ms=1)

    path = state_dir() / "invocations.jsonl"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_invocation_journal_repairs_a_loose_existing_file(wide_umask):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "invocations.jsonl"
    path.touch()
    os.chmod(path, 0o666)

    invocations.log_invocation(command="send", exit_code=0, duration_ms=1)

    assert path.stat().st_mode & 0o777 == 0o600


def test_invocation_journal_write_failure_warns_without_raising(
    tmp_path, monkeypatch, capsys
):
    blocker = tmp_path / "state"
    blocker.write_text("not a directory")
    monkeypatch.setattr(invocations, "state_dir", lambda: blocker)

    invocations.log_invocation(command="dialogs", exit_code=0, duration_ms=1)

    assert "warning: invocation journal not written:" in capsys.readouterr().err


def test_stale_archive_journals_source_transport_and_fallback_reason(
    tmp_path, monkeypatch, capsys
):
    import json
    from datetime import UTC, datetime, timedelta

    from tests.conftest import FakeClient, make_session_fake, write_config
    from tests.fakes.archive import seed_search_corpus
    from tgcli.archive import store as store_mod
    from tgcli.cli import main
    from tgcli.commands import archive as archive_cmd

    write_config(tmp_path, monkeypatch, state_dir=True, session=True)
    seed_search_corpus(monkeypatch)
    capsys.readouterr()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    stale_iso = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO account_sync(id, last_sync_at) VALUES (1, ?)",
            (stale_iso,),
        )
    conn.close()

    make_session_fake(monkeypatch, FakeClient(dialogs=[]))
    monkeypatch.setenv("TGCLI_SHIM_FALLBACK", "connect_failed")
    assert main(["--json", "dialogs", "--limit", "5"]) == 0

    rows = [
        json.loads(line)
        for line in (state_dir() / "invocations.jsonl").read_text().splitlines()
    ]
    last = rows[-1]
    assert last["source"] == "live"
    assert last["transport"] == "cold"
    assert last["fallback_reason"] == "shim:connect_failed;fast_read:archive_stale"

    monkeypatch.setenv("TGCLI_SHIM_FALLBACK", "bad;value\n")
    assert main(["--json", "dialogs", "--limit", "5"]) == 0
    rows2 = [
        json.loads(line)
        for line in (state_dir() / "invocations.jsonl").read_text().splitlines()
    ]
    assert rows2[-1]["fallback_reason"] == "fast_read:archive_stale"


def test_fast_read_overflow_before_id_returns_typed_miss(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from tests.conftest import write_config
    from tests.fakes.archive import open_archive, seed_search_corpus
    from tgcli.archive import fast_read, store as store_mod
    from tgcli.config import load_config

    write_config(tmp_path, monkeypatch, state_dir=True, session=True)
    seed_search_corpus(monkeypatch)
    with open_archive() as conn, conn:
        store_mod.upsert_sync_state(
            conn,
            7,
            oldest_id=1,
            newest_id=2,
            more=False,
            kind="user",
            title="Alice",
            username="alice",
            chat_ref="@alice",
        )
        conn.execute(
            "INSERT OR REPLACE INTO account_sync(id, last_sync_at, gap_json) "
            "VALUES (1, ?, NULL)",
            (datetime.now(UTC).isoformat(),),
        )
    args = SimpleNamespace(
        command="read",
        chat="@alice",
        limit=5,
        before_id=10**30,
        after_id=None,
        since=None,
        until=None,
        topic=None,
    )
    cfg = load_config()
    outcome = fast_read.try_command_outcome(args, cfg.accounts["main"], config=cfg)
    assert isinstance(outcome, fast_read.FastReadMiss)
    assert outcome.reason == "query_error:OverflowError"
