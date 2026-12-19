import json

import pytest

from telex.cli import main
from telex.config import load_config, validate_session_stem
from telex.errors import ConfigError

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.pl]
api_id = 67890
api_hash = "fedcba9876543210"
session = "poland"
"""


def test_upgrade_reuses_existing_installation(tmp_path, monkeypatch):
    from telex.config import default_config_path
    from telex.state_paths import state_dir

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TELEX_CONFIG")
    monkeypatch.delenv("TELEX_STATE_DIR")
    assert default_config_path() == tmp_path / ".config/telex/config.toml"
    assert state_dir() == tmp_path / ".local/state/telex"
    config = tmp_path / ".config/tgcli/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(SAMPLE)
    state = tmp_path / ".local/state/tgcli"
    state.mkdir(parents=True)
    assert default_config_path() == config
    assert state_dir() == state
    monkeypatch.setenv("TGCLI_STATE_DIR", "/custom")
    assert str(state_dir()) == "/custom"
    monkeypatch.setenv("TELEX_STATE_DIR", "/preferred")
    assert str(state_dir()) == "/preferred"


@pytest.mark.parametrize("flag", ["READONLY", "NO_SEND"])
def test_upgrade_preserves_write_blocks(flag, monkeypatch, capsys):
    monkeypatch.setenv(f"TGCLI_{flag}", "1")
    monkeypatch.setenv(f"TELEX_{flag}", "0")
    assert main(["--json", "send", "me", "test"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"


def test_account_missing_api_id_raises(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[accounts.bad]\napi_hash = "x"\n')
    with pytest.raises(ConfigError):
        load_config(path)


def test_non_table_accounts_raises(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('accounts = "main"\n')
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize("entry", ['"x"', "[1, 2]", "5"])
def test_non_table_account_entry_raises(tmp_path, entry):
    path = tmp_path / "config.toml"
    path.write_text(f"[accounts]\nmain = {entry}\n")
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize("api_id", ['"abc"', "[1]"])
def test_non_numeric_api_id_raises(tmp_path, api_id):
    path = tmp_path / "config.toml"
    path.write_text(f'[accounts.main]\napi_id = {api_id}\napi_hash = "x"\n')
    with pytest.raises(ConfigError):
        load_config(path)


def test_explicit_sessions_colliding_case_insensitively_raise(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[accounts.one]\napi_id = 111\napi_hash = "aaa"\nsession = "Shared"\n'
        '[accounts.two]\napi_id = 222\napi_hash = "bbb"\nsession = "shared"\n'
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    message = str(excinfo.value)
    assert "'one'" in message
    assert "'two'" in message


@pytest.mark.parametrize(
    "session",
    [
        "../evil",
        "a/../../etc/passwd",
        "/etc/passwd",
        "sub/dir",
        "back\\slash",
        "..",
        "-flag",
        "role@name",
    ],
)
def test_path_escaping_session_stem_rejected_at_load(tmp_path, session):
    """T07: a stem with a separator, '..', leading '-', or '@' could resolve
    a session/lock file outside sessions/, weakening the 0700/0600 state
    model — reject it before the account is ever built."""
    path = tmp_path / "config.toml"
    path.write_text(
        f"[accounts.main]\napi_id = 1\napi_hash = \"x\"\nsession = '{session}'\n"
    )
    with pytest.raises(ConfigError, match="main"):
        load_config(path)


def test_empty_session_stem_rejected_at_load(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[accounts.main]\napi_id = 1\napi_hash = "x"\nsession = ""\n')
    with pytest.raises(ConfigError, match="main"):
        load_config(path)


def test_null_byte_session_stem_rejected():
    with pytest.raises(ConfigError, match="null byte"):
        validate_session_stem("evil\x00null", "main")


@pytest.mark.parametrize("alias", ["a b", "a.b", "x@y", "a/b", "héllo"])
def test_load_config_rejects_invalid_alias_charset(tmp_path, alias):
    """T25: the same alias regex `accounts login` enforces for a brand-new
    alias (commands/login.py) must also apply to a stray key typed straight
    into config.toml, not just to arguments passed on the command line."""
    path = tmp_path / "config.toml"
    path.write_text(f'[accounts."{alias}"]\napi_id = 1\napi_hash = "h"\n')
    with pytest.raises(ConfigError, match="invalid account alias"):
        load_config(path)


@pytest.mark.parametrize(
    "body",
    [
        b'default_account = "main\n',
        b'[accounts.main]\napi_id = 1\napi_hash = "\xff"\n',
    ],
    ids=["not TOML", "not UTF-8"],
)
def test_a_config_that_cannot_be_read_exits_as_a_config_error(
    body, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "config.toml"
    path.write_bytes(body)
    monkeypatch.setenv("TELEX_CONFIG", str(path))

    code = main(["accounts", "list", "--json"])

    error = json.loads(capsys.readouterr().out)["error"]
    assert (code, error["code"]) == (3, "CONFIG")
    assert str(path) in error["message"]


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ("", None),
        ("[clone]\n", None),
        ('[clone]\nremote = "ubuntu-vps"\n', "ubuntu-vps"),
        ('[clone]\nremote = "me@vps.example"\n', "me@vps.example"),
    ],
)
def test_clone_remote_is_read_from_the_clone_table(tmp_path, table, expected):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE + table)
    assert load_config(path).clone_remote == expected


@pytest.mark.parametrize(
    "table",
    [
        'clone = "ubuntu-vps"\n',
        '[clone]\nremote = ""\n',
        '[clone]\nremote = "-oProxyCommand=evil"\n',
        '[clone]\nremote = "two hosts"\n',
        '[clone]\nremote = "vps\\n"\n',
        '[clone]\nremote = "vps\\u0000"\n',
        "[clone]\nremote = 7\n",
        '[clone]\nremote = "vps"\nremot = "vps"\n',
    ],
    ids=[
        "not a table",
        "empty",
        "option",
        "space",
        "newline",
        "null",
        "not a string",
        "unknown key",
    ],
)
def test_bad_clone_remote_is_a_config_error(tmp_path, table):
    path = tmp_path / "config.toml"
    path.write_text(table + SAMPLE if table.startswith("clone =") else SAMPLE + table)
    with pytest.raises(ConfigError, match=r"^clone"):
        load_config(path)
