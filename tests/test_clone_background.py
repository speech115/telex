import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import make_session_fake
from tests.fakes.clone_init import CloneInitClient


def test_start_runs_once_and_releases_lock(config_env, monkeypatch, run_json):
    make_session_fake(monkeypatch, CloneInitClient())
    children = []

    def spawn(cmd, **kwargs):
        assert kwargs["start_new_session"]
        assert "-1000000000123" in cmd
        children.append(os.dup(kwargs["pass_fds"][0]))
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(subprocess, "Popen", spawn)
    argv = ["clone", "init", "@source", "--start", "--json"]
    try:
        result = run_json(argv)
        assert result["background"]["status"] == "started"
        assert result["background"]["url"] == "https://t.me/c/999/1"
        from tgcli.clone import state

        with state.slot_lock(result["clone"]["id"]):
            assert run_json(argv)["background"]["status"] == "running"
        assert len(children) == 1
        run_json(["clone", "init", "@source", "--replace", "--json"], code=2)
        log = Path(result["background"]["log"])
        log.write_text("private data")
        (log.parent / "progress.txt").write_text("posts · 37/~100 (37.0%)")
        job = run_json(["clone", "status", "--json"])["clones"][0]["background"]
        assert job["status"] == "running"
        assert job["progress"] == "posts · 37/~100 (37.0%)"
        assert "private data" not in str(job)
    finally:
        for fd in children:
            os.close(fd)
    assert (
        run_json(["clone", "status", "--json"])["clones"][0]["background"]["status"]
        == "interrupted"
    )


def test_background_verifies_only_after_copy(config_env, monkeypatch, tmp_path):
    import json

    from tests.fakes.clone import seed_clone
    from tests.test_cli_clone_verify import VerifyClient
    from tgcli.clone.background import run

    seed_clone()
    make_session_fake(monkeypatch, VerifyClient([], []))
    assert run(tmp_path, "-1000000000123", ["--json"]) == 0
    report = json.loads((tmp_path / "verify.json").read_text())
    assert report["ok"]
    assert "incremental" not in report["metadata"]
    assert json.loads((tmp_path / "status.json").read_text())["status"] == "complete"


def test_background_skips_verify_after_failure(config_env, monkeypatch, tmp_path):
    import json

    from tests.test_cli_clone_verify import VerifyClient
    from tgcli.clone.background import run

    make_session_fake(monkeypatch, VerifyClient([], []))
    assert run(tmp_path, "-1000000000123", ["--json"]) != 0
    assert not (tmp_path / "verify.json").exists()
    assert json.loads((tmp_path / "status.json").read_text())["status"] == "incomplete"


def test_detached_process_obeys_readonly(tmp_path):
    import json
    import sys

    worker = subprocess.run(
        [
            sys.executable,
            "-m",
            "tgcli.clone.background",
            str(tmp_path),
            "-1000000000123",
            "--json",
        ],
        env={**os.environ, "TGCLI_READONLY": "1", "TGCLI_STATE_DIR": str(tmp_path)},
        capture_output=True,
        timeout=10,
    )
    assert not worker.stdout
    assert "readonly" in (tmp_path / "sync.json").read_text().lower()
    assert not (tmp_path / "verify.json").exists()
    assert json.loads((tmp_path / "status.json").read_text())["status"] == "incomplete"


def test_replace_archives_previous_job(config_env, monkeypatch, run_json):
    from tgcli import state_paths

    make_session_fake(monkeypatch, CloneInitClient())
    argv = ["clone", "init", "@source", "--json"]
    slot = run_json(argv)["clone"]["id"]
    job = state_paths.ensure_state_dir("clone-jobs", slot)
    (job / "lock").touch()
    (job / "status.json").write_text('{"status":"complete"}')
    run_json([*argv, "--replace"])
    assert "background" not in run_json(["clone", "status", "--json"])["clones"][0]
