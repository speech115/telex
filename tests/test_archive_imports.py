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


def test_importing_tgcli_cli_does_not_load_asyncio_or_telethon():
    probe = (
        "import sys, tgcli.cli; "
        "print('asyncio' in sys.modules, 'telethon' in sys.modules, "
        "'dataclasses' in sys.modules, 'inspect' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False False False False"


def test_importing_tgcli_keep_defers_config_socket_and_pathlib():
    probe = (
        "import sys, tgcli.keep; "
        "print('tomllib' in sys.modules, 'socket' in sys.modules, "
        "'json' in sys.modules, 'pathlib' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False False False False"
