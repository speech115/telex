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
    spec = importlib.util.spec_from_file_location("telex_check_bans_script", SCRIPT)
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
    (root / "src/telex").mkdir(parents=True, exist_ok=True)


def test_ban_check_rejects_a_flood_caught_by_one_class(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/archive/media.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "from telethon import errors\n"
        "try:\n    pass\nexcept errors.FloodWaitError:\n    pass\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "media.py:4 names FloodWaitError" in result.stdout
    assert "telex.tg_errors.FLOOD_ERRORS" in result.stdout

    taxonomy = tmp_path / "src/telex/tg_errors.py"
    taxonomy.write_text(
        "from telethon import errors\n"
        "FLOOD_ERRORS = (errors.FloodWaitError, errors.FloodPremiumWaitError)\n"
    )
    module.write_text("")
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_a_history_read_with_no_page_wait(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/commands/read.py"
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
    module = tmp_path / "src/telex/login_state.py"
    module.write_text("def save(path, text):\n    path.write_text(text)\n")

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "login_state.py:2 calls write_text" in result.stdout
    assert "telex.atomic.replace_text" in result.stdout


def test_ban_check_accepts_atomic_writer_in_state_module(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/login_state.py"
    module.write_text(
        "from telex import atomic\n\n"
        "def save(path, text):\n    atomic.replace_text(path, text)\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 0, result.stdout


def test_ban_check_rejects_raw_chatref_parse_outside_chatref(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/commands/send.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        "from telex import chatref\n"
        "async def go(tg, chat):\n"
        "    return await tg.get_entity(chatref.parse(chat))\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "send.py:3 calls chatref.parse directly" in result.stdout
    assert "telex.chatref.resolve" in result.stdout

    module.write_text(
        "from telex import chatref\n"
        "async def go(tg, chat):\n"
        "    return await chatref.resolve(tg, chat)\n"
    )
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_async_except_exception_without_abort_guard(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/clone/ergonomics.py"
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
        "from telex.tg_errors import NOT_REFUSALS\n"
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
    module = tmp_path / "src/telex/cooldown.py"
    module.write_text("def save(path, raw):\n    path.write_bytes(raw)\n")

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "cooldown.py:2 calls write_bytes" in result.stdout


def test_ban_check_rejects_direct_stdout_and_stderr_writes(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/commands/read.py"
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

    allowed = tmp_path / "src/telex/output.py"
    allowed.write_text(module.read_text())
    module.unlink()
    assert _run(tmp_path).returncode == 0


def test_ban_check_rejects_exit_codes_outside_errors_and_entrypoints(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/commands/info.py"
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
    assert "info.py:3 defines exit_code outside telex.errors" in result.stdout
    assert "info.py:5 calls sys.exit" in result.stdout
    assert "info.py:7 raises SystemExit" in result.stdout


def test_ban_check_rejects_direct_telegram_client_construction(tmp_path):
    _write_minimal_tree(tmp_path)
    module = tmp_path / "src/telex/commands/info.py"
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
    from telex.archive import schema
    from telex.state_paths import connect_readonly_sqlite

    weird = tmp_path / "dir#1?a%20b" / "archive.db"
    rw = schema.connect(weird)
    rw.close()

    with contextlib.closing(connect_readonly_sqlite(weird)) as ro:
        assert ro.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION


def test_ban_check_closes_sqlite_suppress_and_dynamic_import_evasions(tmp_path):
    _write_minimal_tree(tmp_path)
    mod = tmp_path / "src/telex_mcp/evade.py"
    mod.parent.mkdir(parents=True, exist_ok=True)
    mod.write_text(
        "import contextlib\n"
        "import importlib\n"
        "import sqlite3 as sq\n"
        "from sqlite3 import connect\n"
        "def bad(p, obj):\n"
        "    sq.connect(p)\n"
        "    sq.dbapi2.connect(p)\n"
        "    sq.Connection(p)\n"
        "    connect(p)\n"
        "    importlib.import_module('telethon.tl')\n"
        "    with contextlib.suppress(Exception):\n"
        "        pass\n"
        "    try:\n"
        "        return 1\n"
        "    except BaseException:\n"
        "        return None\n"
        "    try:\n"
        "        return 2\n"
        "    except Exception as exc:\n"
        "        del exc\n"
        "        obj.info('not a logger')\n"
        "        return None\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "evade.py:6 calls sqlite3.connect directly" in result.stdout
    assert "evade.py:7 calls sqlite3.connect directly" in result.stdout
    assert "evade.py:8 calls sqlite3.connect directly" in result.stdout
    assert "evade.py:9 calls sqlite3.connect directly" in result.stdout
    assert "evade.py:10 imports telethon inside telex_mcp" in result.stdout
    assert "evade.py:11 silently suppresses Exception/BaseException" in result.stdout
    assert "evade.py:15 silently swallows Exception" in result.stdout
    assert "evade.py:19 silently swallows Exception" in result.stdout


def test_telex_mcp_imports_never_pull_telethon():
    repo_root = Path(__file__).parents[1]
    mcp_files = sorted((repo_root / "src" / "telex_mcp").glob("*.py"))
    modules = [
        "telex_mcp" if p.stem == "__init__" else f"telex_mcp.{p.stem}"
        for p in mcp_files
        if p.stem != "__main__"
    ]
    code = (
        "import importlib, sys\n"
        f"for name in {modules!r}:\n"
        "    importlib.import_module(name)\n"
        "bad = [\n"
        "    m for m in sys.modules if m == 'telethon' or m.startswith('telethon.')\n"
        "]\n"
        "assert not bad, bad\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_atomic_replace_text_and_outbox_utf8_under_non_utf8_locale(tmp_path):
    repo_root = Path(__file__).parents[1]
    out_file = tmp_path / "cyrillic.txt"
    outbox_dir = tmp_path / "outbox"
    code = (
        "from pathlib import Path\n"
        "from telex import atomic\n"
        "from telex_mcp import outbox\n"
        f"outbox.OUTBOX = Path({str(outbox_dir)!r})\n"
        f"p = Path({str(out_file)!r})\n"
        "text = '\\u043f\\u0440\\u0438\\u0432\\u0435\\u0442'\n"
        "atomic.replace_text(p, text + '\\n')\n"
        "assert p.read_text(encoding='utf-8') == text + '\\n'\n"
        "staged = outbox.from_text(text + '!', 'note.txt')\n"
        "assert staged.read_text(encoding='utf-8') == text + '!'\n"
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "TELEX_STATE_DIR": str(tmp_path / "state"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_fast_read_overflow_before_id_falls_back_cleanly(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from telex.archive import fast_read, store as store_mod
    from telex.config import load_config
    from tests.fakes.archive import open_archive, seed_search_corpus

    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        'default_account = "main"\n'
        "[accounts.main]\napi_id = 1\napi_hash = 'a'\nsession = 'main'\n"
    )
    monkeypatch.setenv("TELEX_STATE_DIR", str(state))
    monkeypatch.setenv("TELEX_CONFIG", str(cfg_path))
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
    assert fast_read.try_command(args, cfg.accounts["main"], config=cfg) is None
