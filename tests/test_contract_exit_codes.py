"""The CONTRACT §4 exit-code table as one executable source of truth.

Every command tests its own exits locally; this file pins the shared law so a
new command cannot silently redefine a code (the exit-3-vs-4 unknown-alias
drift caught in a login review is the motivating case).
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from tgcli import __version__
from tgcli.cli import main
from tgcli.errors import (
    ConfigError,
    NotFoundError,
    PolicyError,
    RateLimitError,
    TgcliError,
)

CONTRACT_TABLE = [
    (TgcliError, 1, "RUNTIME"),
    (PolicyError, 2, "BLOCKED"),
    (ConfigError, 3, "CONFIG"),
    (NotFoundError, 4, "NOT_FOUND"),
    (RateLimitError, 5, "FLOOD_WAIT"),
]


@pytest.mark.parametrize("exc_class, exit_code, code", CONTRACT_TABLE)
def test_error_classes_match_contract_table(exc_class, exit_code, code):
    assert exc_class.exit_code == exit_code
    assert exc_class.code == code


def test_rate_limit_error_carries_details():
    err = RateLimitError("flood", retry_after=42)
    assert err.details == {"retry_after": 42}
    assert str(err) == "flood"


SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "hash-main"
session = "main"
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    config_path.write_text(SAMPLE)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    monkeypatch.setenv("TGCLI_CONFIG", str(config_path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    return {"config": config_path, "state": state}


@pytest.mark.parametrize(
    ("argv", "exit_code", "error_code"),
    [
        (["accounts", "show", "ghost", "--json"], 4, "NOT_FOUND"),
        (["doctor", "--account", "ghost", "--json"], 3, "CONFIG"),
        (
            ["accounts", "remove", "main", "--confirm", "--readonly", "--json"],
            2,
            "BLOCKED",
        ),
    ],
    ids=["unknown-alias", "unknown-account", "readonly-mutation"],
)
def test_error_exit_codes_and_streams(env, capsys, argv, exit_code, error_code):
    assert main(argv) == exit_code
    captured = capsys.readouterr()
    assert captured.out == captured.err
    assert json.loads(captured.out)["error"]["code"] == error_code


def test_package_version_matches_pyproject():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text())["project"]["version"]
    assert __version__ == declared
