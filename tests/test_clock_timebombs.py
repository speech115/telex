"""Guard against hardcoded calendar-date time-bombs in time-sensitive tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TIME_SENSITIVE_TESTS = [
    "tests/test_archive_prune_media.py",
    "tests/test_archive_fast_read.py",
    "tests/test_archive_fast_read_pins.py",
    "tests/test_cli_status.py",
    "tests/test_login_state.py",
]


def test_time_sensitive_suite_survives_one_year_clock_shift():
    if os.environ.get("TGCLI_TEST_FUTURE_DAYS"):
        return
    env = {
        **os.environ,
        "TGCLI_TEST_FUTURE_DAYS": "365",
        "TGCLI_READONLY": "1",
        "TGCLI_ACCOUNT": "gate-isolation",
    }
    env.pop("TGCLI_TEST_SHARD", None)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", *TIME_SENSITIVE_TESTS],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_clock_shift_catches_hardcoded_calendar_date_timebomb(tmp_path: Path):
    if os.environ.get("TGCLI_TEST_FUTURE_DAYS"):
        return
    bomb = tmp_path / "test_timebomb_probe.py"
    bomb.write_text(
        "from datetime import UTC, datetime, timedelta\n"
        "from tgcli.archive import fast_read\n"
        "def test_hardcoded_freshness_fails_in_future():\n"
        "    fixed = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)\n"
        "    assert fast_read._fresh(fixed.isoformat(), 120)\n"
    )
    env = {
        **os.environ,
        "TGCLI_TEST_FUTURE_DAYS": "365",
        "TGCLI_READONLY": "1",
    }
    env.pop("TGCLI_TEST_SHARD", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "addopts=",
            "-c",
            str(ROOT / "pyproject.toml"),
            f"--rootdir={ROOT}",
            str(bomb),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "test_hardcoded_freshness_fails_in_future" in proc.stdout
