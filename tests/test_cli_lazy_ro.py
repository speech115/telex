"""Tests for lazy telex.cli imports and read-only sibling owner checks in cli.py/setup.py."""

import sqlite3
import subprocess
import sys
from pathlib import Path

from telex import cli, tg


def test_cli_module_import_defers_heavy_dependencies():
    loaded = subprocess.check_output(
        [sys.executable, "-c", "import sys, telex.cli; print([m for m in ('mcp', 'telethon', 'segno') if m in sys.modules])"],
        text=True,
        cwd=str(Path(tg.__file__).parents[1]),
    ).strip()
    assert loaded == "[]", f"telex.cli eagerly imported heavy modules: {loaded}"


def test_ro_owner_reads_existing_db_without_opening_rw_or_creating_files(tmp_path):
    db = tmp_path / "other.db"
    log = tg.Log(db)
    log.own(123456)
    log.db.close()

    assert cli._ro_owner(db) == 123456
    assert cli._ro_owner(tmp_path / "missing.db") is None

    # Corrupt/empty file returns None instead of crashing
    bad = tmp_path / "empty.db"
    bad.write_bytes(b"")
    conn = sqlite3.connect(bad)
    conn.close()
    assert cli._ro_owner(bad) is None
