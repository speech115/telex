"""CLI-seam tests for the offline multi-account `tg status` overview."""

from __future__ import annotations

import time

from tests.fakes.archive import seed_search_corpus
from tgcli import cooldown

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"

[accounts.spare]
api_id = 12345
api_hash = "abcdef0123456789"
session = "spare"
"""


def _setup_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    return state


def test_status_reports_all_accounts_cooldowns_and_archive(
    tmp_path, monkeypatch, capsys, run_json
):
    _setup_env(tmp_path, monkeypatch)
    seed_search_corpus(monkeypatch)
    capsys.readouterr()
    monkeypatch.setenv("TGCLI_READONLY", "1")
    cooldown.record(cooldown.cooldown_path("main"), 1234, 120, now=time.time())

    payload = run_json(["--json", "status"])

    by_alias = {row["alias"]: row for row in payload["accounts"]}
    assert set(by_alias) == {"main", "spare"}
    assert by_alias["main"]["default"] is True
    assert by_alias["main"]["session_exists"] is True
    assert by_alias["main"]["cooldowns"]["1234"] > 0
    assert by_alias["main"]["archive"]["messages"] >= 1
    assert by_alias["spare"]["default"] is False
    assert by_alias["spare"]["session_exists"] is False
    assert by_alias["spare"]["archive"] is None
    assert payload["clones"]["total"] == 0


def test_status_filters_single_account(tmp_path, monkeypatch, run_json):
    _setup_env(tmp_path, monkeypatch)

    payload = run_json(["--account", "spare", "--json", "status"])
    assert [row["alias"] for row in payload["accounts"]] == ["spare"]


def test_status_and_doctor_surface_stale_archive_archive_modes_and_daemon_health(
    tmp_path, monkeypatch, capsys, run_json
):
    import json
    from datetime import UTC, datetime, timedelta

    from tgcli import keep
    from tgcli.archive import store as store_mod
    from tgcli.commands import archive as archive_cmd

    state = _setup_env(tmp_path, monkeypatch)
    (state / "sessions" / "main.session").chmod(0o600)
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

    st = run_json(["--json", "status"])
    main_row = next(r for r in st["accounts"] if r["alias"] == "main")
    assert main_row["archive"]["fresh"] is False
    assert main_row["degraded"] == []

    from tgcli.cli import main as cli_main

    assert cli_main(["--json", "doctor", "--account", "main"]) == 0
    captured_auto = capsys.readouterr()
    assert json.loads(captured_auto.out)["degraded"] == []
    assert "fast-path degraded:" not in captured_auto.err

    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG + '\n[archive]\nmode = "local"\n')
    st_local_main = run_json(["--json", "status", "--account", "main"])
    assert "archive_stale" in st_local_main["degraded"]

    assert cli_main(["--json", "doctor", "--account", "main"]) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["ok"] is True
    assert "archive_stale" in doc["degraded"]
    assert "fast-path degraded: archive_stale" in captured.err

    st_local = run_json(["--json", "status", "--account", "spare"])
    assert "archive_missing" in st_local["degraded"]

    fresh_iso = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    with conn:
        conn.execute(
            "UPDATE account_sync SET last_sync_at = ?, pending_catchups_json = ? "
            "WHERE id = 1",
            (fresh_iso, '[{"peer_id": 1}]'),
        )
    conn.close()
    st_catchup = run_json(["--json", "status", "--account", "main"])
    assert st_catchup["accounts"][0]["archive"]["fresh"] is False

    future_iso = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    with conn:
        conn.execute(
            "UPDATE account_sync SET last_sync_at = ?, pending_catchups_json = '[]' "
            "WHERE id = 1",
            (future_iso,),
        )
    conn.close()
    st_future = run_json(["--json", "status", "--account", "main"])
    assert st_future["accounts"][0]["archive"]["fresh"] is False

    cfg.write_text(CONFIG + '\n[archive]\nmode = "off"\n')
    st_off = run_json(["--json", "status"])
    assert st_off["archive_mode"] == "off"
    assert st_off["degraded"] == []

    (state / "keep").mkdir(parents=True, exist_ok=True)
    keep.daemon_health_path().write_text(
        json.dumps({"pid": 999999, "workers": {"main": {"alive": False}}})
    )
    st_hb = run_json(["--json", "status", "--account", "main"])
    assert "daemon_stale_heartbeat" in st_hb["degraded"]


def test_daemon_crash_loop_exposes_restarts_sanitized_error_and_role_isolation(
    monkeypatch,
):
    import json
    import tempfile
    import threading
    import time
    from pathlib import Path

    from tgcli import keep, serve
    from tgcli.commands import status as status_cmd
    from tgcli.config import load_config

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tg-d-") as td:
        _setup_env(Path(td), monkeypatch)
        monkeypatch.setattr(serve, "DAEMON_SCAN_SECONDS", 0.05)

        def _crashing_listen(*_args, **_kwargs):
            time.sleep(0.01)
            raise RuntimeError("secret phone +79991234567")

        monkeypatch.setattr(serve, "listen", _crashing_listen)
        stop = threading.Event()
        t = threading.Thread(target=serve.daemon, kwargs={"shutdown_event": stop})
        t.start()
        observed = None
        try:
            health_path = keep.daemon_health_path()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if health_path.is_file():
                    try:
                        data = json.loads(health_path.read_text(encoding="utf-8"))
                    except ValueError:
                        data = None
                    worker = (data or {}).get("workers", {}).get("main")
                    if isinstance(worker, dict) and worker.get("restarts", 0) >= 2:
                        observed = data
                        break
                time.sleep(0.03)
        finally:
            stop.set()
            t.join(timeout=5.0)

        assert observed is not None
        worker = observed["workers"]["main"]
        assert worker["last_error"] == "RuntimeError"
        assert "79991234567" not in json.dumps(observed)
        assert worker["restarts"] >= 2
        assert worker["stopped_at"] is not None

        from datetime import datetime, timedelta

        observed_now = datetime.fromisoformat(observed["updated_at"])
        degraded = status_cmd.account_degraded(
            "main",
            None,
            load_config(),
            {"alive": True, "health": observed},
            now=observed_now,
        )
        assert any(
            tag in degraded
            for tag in ("daemon_worker_down", "daemon_worker_crash_loop")
        )
        stale_stop = (observed_now - timedelta(days=5)).isoformat(timespec="seconds")
        recovered = status_cmd.account_degraded(
            "main",
            None,
            load_config(),
            {
                "alive": True,
                "health": {
                    "workers": {
                        "main": {
                            "alive": True,
                            "restarts": 1,
                            "last_error": "ConnectionError",
                            "stopped_at": stale_stop,
                        }
                    }
                },
            },
            now=observed_now,
        )
        assert recovered == []
        no_err_restart = status_cmd.account_degraded(
            "main",
            None,
            load_config(),
            {
                "alive": True,
                "health": {"workers": {"main": {"alive": True, "restarts": 1}}},
            },
            now=observed_now,
        )
        assert no_err_restart == []
        assert keep.daemon_health_path("ops") != keep.daemon_health_path(None)
        assert keep.daemon_health_path("ops").name == "daemon@ops.health.json"
