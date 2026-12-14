import subprocess
import sys


def test_importing_the_archive_store_does_not_load_telethon():
    """Offline archive reads (`archive search`, `archive read`) need SQLite,
    not Telegram: `import tgcli.archive.<module>` must not drag in Telethon
    through the package's `__init__`."""
    probe = (
        "import sys, tgcli.archive.schema, tgcli.archive.store; "
        "print('telethon' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


def _newly_loaded(module_name: str, forbidden: tuple[str, ...]) -> list[str]:
    probe = (
        f"import sys; before = set(sys.modules); import {module_name}; "
        f"added = set(sys.modules) - before; "
        f"print(' '.join(m for m in {forbidden!r} if m in added))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    return result.stdout.strip().split()


def test_importing_tgcli_cli_does_not_load_asyncio_or_telethon():
    assert (
        _newly_loaded("tgcli.cli", ("asyncio", "telethon", "dataclasses", "inspect"))
        == []
    )


def test_importing_tgcli_keep_defers_config_socket_and_pathlib():
    assert _newly_loaded("tgcli.keep", ("tomllib", "socket", "json", "pathlib")) == []
