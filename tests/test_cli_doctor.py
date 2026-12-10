import json
from contextlib import asynccontextmanager

import pytest

from tgcli import state_paths
from tgcli.cli import main
from tgcli.errors import ConfigError

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.spare]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


def _touch_session(name):
    path = state_paths.state_dir() / "sessions" / f"{name}.session"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    path.chmod(0o600)


def test_doctor_reports_config_error_in_payload(config_env, monkeypatch, capsys):
    from tgcli import session

    _touch_session("main")

    @asynccontextmanager
    async def unavailable_session(account, *, mutation_safe=False, role=None):
        raise ConfigError("session 'main' is not authorized")
        yield

    monkeypatch.setattr(session, "client", unavailable_session)

    assert main(["doctor", "--connect", "--account", "main", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    report = data["accounts"][0]
    assert report["checks"]["authorized"] is False
    assert report["checks"]["error"] == "session 'main' is not authorized"
    assert report["ok"] is False
    assert data["ok"] is False


def test_doctor_flags_a_config_it_cannot_tighten(
    config_env, tmp_path, monkeypatch, capsys
):
    import os

    config = tmp_path / "config.toml"
    config.chmod(0o644)
    real_chmod = os.chmod

    def refuse(path, mode, *args, **kwargs):
        if str(path) == str(config):
            raise PermissionError("not the owner")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", refuse)

    assert main(["doctor", "--json"]) == 0

    data = json.loads(capsys.readouterr().out)
    report = data["accounts"][0]
    assert report["checks"]["config_perms_ok"] is False
    assert report["ok"] is False
    assert data["ok"] is False


def test_doctor_names_the_failed_checks(config_env, capsys):
    """An account with no session file: the checks say which ones failed."""
    code = main(["doctor", "--account", "main", "--json"])

    [report] = json.loads(capsys.readouterr().out)["accounts"]
    failed = [key for key, value in report["checks"].items() if value is False]
    assert (code, report["alias"], report["ok"]) == (0, "main", False)
    assert failed == ["session_file", "lock_free"]


def test_doctor_offline_does_not_open_client(config_env, monkeypatch, capsys):
    from tgcli import session

    _touch_session("main")

    @asynccontextmanager
    async def boom(account):
        raise AssertionError("offline doctor must not open session.client")
        yield

    monkeypatch.setattr(session, "client", boom)

    assert main(["doctor", "--account", "main", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    report = data["accounts"][0]
    assert report["checks"]["authorized"] is None
    assert report["checks"]["session_file"] is True
    assert report["checks"]["state_writable"] is True
    assert "state_size" in report["checks"]
    assert "audit_perms_ok" in report["checks"]
    assert report["checks"]["session_perms_ok"] is True
    assert report["ok"] is True
    assert data["ok"] is True


@pytest.mark.parametrize(
    ("cryptg", "libssl", "expected"),
    [(object(), None, "cryptg"), (None, len, "libssl"), (None, None, "pyaes")],
)
def test_doctor_reports_the_aes_backend(
    config_env, capsys, monkeypatch, cryptg, libssl, expected
):
    from telethon.crypto import aes

    monkeypatch.setattr(aes, "cryptg", cryptg)
    monkeypatch.setattr(aes.libssl, "decrypt_ige", libssl)
    _touch_session("main")

    assert main(["doctor", "--account", "main", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runtime"]["aes"] == expected


def test_doctor_flags_loose_session_file_modes(config_env, capsys):
    _touch_session("main")
    (state_paths.state_dir() / "sessions" / "main.session").chmod(0o644)

    assert main(["doctor", "--account", "main", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["accounts"][0]
    assert report["checks"]["session_perms_ok"] is False
    assert report["ok"] is False
