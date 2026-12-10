"""CLI-seam and lifecycle tests for `tg accounts`."""

from __future__ import annotations

import fcntl
import json
import os
import threading
from pathlib import Path

import pytest

from tgcli.cli import main
from tgcli.commands import accounts as accounts_cmd
from tgcli.config import load_config
from tgcli.errors import PolicyError

MULTI_SAMPLE = """
default_account = "main"

# keep me
top_level = 1

[accounts.main]
api_id = 12345
api_hash = "hash-main"
session = "main"

[accounts.work]
api_id = 67890
api_hash = "hash-work"
session = "work"
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    config_path.write_text(MULTI_SAMPLE)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    monkeypatch.setenv("TGCLI_CONFIG", str(config_path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    return {"config": config_path, "state": state}


def _session(env, alias: str, *, content: bytes = b"session-bytes") -> Path:
    path = env["state"] / "sessions" / f"{alias}.session"
    path.write_bytes(content)
    return path


def test_accounts_list_never_leaks_api_hash(config_env, capsys):
    main(["--json", "accounts", "list"])
    assert "abcdef" not in capsys.readouterr().out


def test_accounts_list_verbose_keeps_data_on_stdout_and_writes_debug_to_stderr(
    config_env, capsys
):
    code = main(["accounts", "list", "--readonly", "-v"])

    assert code == 0
    captured = capsys.readouterr()
    assert (
        "DEBUG tgcli.cli: completed command=accounts exit_code=0 duration_ms="
        in captured.err
    )
    assert json.loads(captured.out)["accounts"][0]["alias"] == "main"
    assert captured.out.startswith("{\n  ")


def test_show_in_config_session_absent(env):
    data = accounts_cmd.show_account(load_config(), "work")

    assert data["alias"] == "work"
    assert data["in_config"] is True
    assert data["exists"] is False
    assert data["bytes"] is None
    assert data["modified"] is None
    assert data["locked"] is False
    assert data["backup"] is None
    assert data["authorized"] is None
    assert data["session"].endswith("work.session")
    assert not (env["state"] / "sessions" / "work.session.lock").exists()


def test_show_cli_json(env, capsys):
    _session(env, "main")
    assert main(["accounts", "show", "main", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["alias"] == "main"
    assert data["authorized"] is None


def test_show_imports_no_telethon(env):
    import tgcli.commands.accounts as mod

    assert "telethon" not in dir(mod)
    source = Path(mod.__file__).read_text()
    assert "telethon" not in source
    assert "TelegramClient" not in source


def test_remove_without_confirm_leaves_files_and_exits_2(env, capsys):
    path = _session(env, "work")
    bak = Path(str(path) + ".bak")
    bak.write_bytes(b"bak")

    code = main(["accounts", "remove", "work", "--json"])
    assert code == 2
    assert path.exists()
    assert bak.exists()
    assert "work" in load_config().accounts
    assert "--confirm" in capsys.readouterr().err


def test_remove_waits_for_a_late_role_lock_instead_of_failing_midway(
    env, monkeypatch, capsys
):
    _session(env, "work")
    late = env["state"] / "sessions" / "work@bot.session"
    replace_text = accounts_cmd.atomic.replace_text

    def promote_during_config_write(path, text):
        if Path(path) == env["config"]:
            late.write_bytes(b"live-key")
            handle = late.with_suffix(".lock").open("w")
            fcntl.flock(handle, fcntl.LOCK_EX)
            threading.Timer(0.05, handle.close).start()
        replace_text(path, text)

    monkeypatch.setattr(
        accounts_cmd.atomic, "replace_text", promote_during_config_write
    )

    assert main(["accounts", "remove", "work", "--confirm", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["roles"] == {"bot": "deleted"}
    assert not late.exists()


def test_remove_confirm_with_missing_state_tree(env):
    (env["state"] / "sessions").rmdir()
    env["state"].rmdir()

    data = accounts_cmd.remove_account(
        load_config(), "work", confirm=True, keep_session=False
    )

    assert data["session"] == "absent"
    assert data["backup"] == "absent"
    assert "work" not in load_config().accounts


def test_remove_refuses_when_lock_held(env):
    path = _session(env, "work")
    lock = path.with_suffix(".lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(PolicyError, match="busy"):
            accounts_cmd.remove_account(
                load_config(), "work", confirm=True, keep_session=False
            )
        assert path.exists()
        assert "work" in load_config().accounts
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def test_remove_readonly_blocks_confirm(env, monkeypatch, capsys):
    _session(env, "work")
    monkeypatch.setenv("TGCLI_READONLY", "1")
    code = main(["accounts", "remove", "work", "--confirm", "--json"])
    assert code == 2
    assert "work" in load_config().accounts
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "BLOCKED"


def test_remove_unknown_alias_exit_4(env, capsys):
    code = main(["accounts", "remove", "ghost", "--confirm", "--json"])
    assert code == 4


def test_a_new_config_directory_is_private(tmp_path):
    fresh = tmp_path / "home" / ".config" / "tgcli" / "config.toml"
    previous = os.umask(0o022)
    try:
        accounts_cmd._append_config_block(fresh, "fresh", 1, "h")
    finally:
        os.umask(previous)

    assert fresh.parent.stat().st_mode & 0o777 == 0o700
    assert fresh.stat().st_mode & 0o777 == 0o600
