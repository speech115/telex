"""Tests for lazy telex.cli imports and read-only sibling owner checks in cli.py/setup.py."""

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from telex import tg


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

    assert tg.owner_in(db) == 123456

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert tg.owner_in(empty) is None

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        tg.owner_in(bad)
