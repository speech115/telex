from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

SCRIPT = Path(__file__).parents[1] / "scripts" / "check-bans.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tgcli_check_bans_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CHECK_BANS = _load_script()


def _run(root: Path, *extra: str) -> SimpleNamespace:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = _CHECK_BANS.main(["--root", str(root), *extra])
    return SimpleNamespace(returncode=code, stdout=buf.getvalue())


def _write_minimal_tree(
    root: Path,
) -> None:
    (root / "src/tgcli").mkdir(parents=True, exist_ok=True)


def test_ban_check_rejects_a_flood_caught_by_one_class(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/archive/media.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "from telethon import errors\n"
        "try:\n    pass\nexcept errors.FloodWaitError:\n    pass\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "media.py:4 names FloodWaitError" in result.stdout
    assert "tgcli.tg_errors.FLOOD_ERRORS" in result.stdout

    taxonomy = tmp_path / "src/tgcli/tg_errors.py"
    taxonomy.write_text(
        "from telethon import errors\n"
        "FLOOD_ERRORS = (errors.FloodWaitError, errors.FloodPremiumWaitError)\n"
    )
    module.write_text("")
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_a_history_read_with_no_page_wait(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/commands/read.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "async def fetch(tg, entity):\n"
        "    async for message in tg.iter_messages(entity, limit=500):\n"
        "        yield message\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "read.py:2 calls iter_messages without wait_time" in result.stdout
    assert "wait_time=pace.PAGE_WAIT_S" in result.stdout
    assert "wait_time=pace.INTERACTIVE_PAGE_WAIT" in result.stdout

    module.write_text(
        "async def fetch(tg, entity):\n"
        "    async for message in tg.iter_messages(\n"
        "        entity, limit=500, wait_time=pace.PAGE_WAIT_S\n"
        "    ):\n"
        "        yield message\n"
    )
    assert _run(tmp_path).returncode == 0


def test_repository_passes_ban_checks():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(Path(__file__).parents[1])],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout


def test_ban_check_rejects_write_text_in_state_module(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/login_state.py"
    module.write_text("def save(path, text):\n    path.write_text(text)\n")

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "login_state.py:2 calls write_text" in result.stdout
    assert "tgcli.atomic.replace_text" in result.stdout


def test_ban_check_accepts_atomic_writer_in_state_module(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/login_state.py"
    module.write_text(
        "from tgcli import atomic\n\n"
        "def save(path, text):\n    atomic.replace_text(path, text)\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 0, result.stdout


def test_ban_check_rejects_raw_chatref_parse_outside_chatref(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/commands/send.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "from tgcli import chatref\n"
        "async def go(tg, chat):\n"
        "    return await tg.get_entity(chatref.parse(chat))\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "send.py:3 calls chatref.parse directly" in result.stdout
    assert "tgcli.chatref.resolve" in result.stdout

    module.write_text(
        "from tgcli import chatref\n"
        "async def go(tg, chat):\n"
        "    return await chatref.resolve(tg, chat)\n"
    )
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_async_except_exception_without_abort_guard(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/clone/ergonomics.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "async def mute(tg):\n"
        "    try:\n"
        "        await tg()\n"
        "    except Exception:\n"
        "        return False\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "ergonomics.py:4 swallows Exception in an async block" in result.stdout
    assert "RUN_ABORTING_ERRORS" in result.stdout

    module.write_text(
        "from tgcli.tg_errors import NOT_REFUSALS\n"
        "async def mute(tg):\n"
        "    try:\n"
        "        await tg()\n"
        "    except NOT_REFUSALS:\n"
        "        raise\n"
        "    except Exception:\n"
        "        return False\n"
    )
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_write_bytes_in_state_module(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/cooldown.py"
    module.write_text("def save(path, raw):\n    path.write_bytes(raw)\n")

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "cooldown.py:2 calls write_bytes" in result.stdout


def test_ban_check_rejects_direct_stdout_and_stderr_writes(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/commands/read.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "import sys\n"
        "def emit():\n"
        "    sys.stdout.write('hi\\n')\n"
        "    sys.stderr.write('warn\\n')\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "read.py:3 writes directly to sys.stdout" in result.stdout
    assert "read.py:4 writes directly to sys.stderr" in result.stdout

    allowed = tmp_path / "src/tgcli/output.py"
    allowed.write_text(module.read_text())
    module.unlink()
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_exit_codes_outside_errors_and_entrypoints(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/commands/info.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "import sys\n"
        "class RogueError(Exception):\n"
        "    exit_code = 9\n"
        "def fail():\n"
        "    sys.exit(2)\n"
        "def boom():\n"
        "    raise SystemExit(3)\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "info.py:3 defines exit_code outside tgcli.errors" in result.stdout
    assert "info.py:5 calls sys.exit" in result.stdout
    assert "info.py:7 raises SystemExit" in result.stdout


def test_ban_check_rejects_direct_telegram_client_construction(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/tgcli/commands/info.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "from telethon import TelegramClient\n"
        "from telethon.sessions import SQLiteSession\n"
        "def make():\n"
        "    return TelegramClient(SQLiteSession('s'), 1, 'h')\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "info.py:4 constructs TelegramClient directly" in result.stdout
    assert "info.py:4 constructs SQLiteSession directly" in result.stdout


def test_ban_check_covers_telex_mcp_raw_sqlite_and_silent_except(tmp_path):
    _write_minimal_tree(tmp_path)
    mcp_mod = tmp_path / "src/telex_mcp/outbox.py"
    mcp_mod.parent.mkdir(parents=True, exist_ok=True)
    mcp_mod.write_text(
        "import sqlite3\n"
        "from telethon import TelegramClient\n"
        "def bad(p):\n"
        "    p.write_bytes(b'x')\n"
        "    sqlite3.connect(f'file:{p}?mode=ro', uri=True)\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        return None\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "outbox.py:2 imports telethon inside telex_mcp" in result.stdout
    assert "outbox.py:4 calls write_bytes" in result.stdout
    assert "outbox.py:5 calls sqlite3.connect directly" in result.stdout
    assert "outbox.py:8 silently swallows Exception" in result.stdout


def test_connect_readonly_sqlite_opens_paths_with_uri_special_chars(tmp_path):
    from tgcli.archive import schema
    from tgcli.state_paths import connect_readonly_sqlite

    weird = tmp_path / "dir#1?a%20b" / "archive.db"
    rw = schema.connect(weird)
    rw.close()

    with contextlib.closing(connect_readonly_sqlite(weird)) as ro:
        assert ro.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
