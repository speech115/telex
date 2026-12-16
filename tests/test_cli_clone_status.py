import json
import subprocess

import pytest

from tests.conftest import CLONE_REMOTE_CONFIG, SAMPLE_CONFIG, write_config
from tests.fakes.clone import save_under
from tgcli.cli import main
from tgcli.clone import state


def _seed(
    account_user_id,
    source_peer_id,
    title,
    *,
    kind="broadcast",
    dest=None,
    dest_title=None,
    dest_username=None,
    cursor=0,
    mapped=(),
):
    s = state.CloneState.new(
        account_user_id=account_user_id,
        source_peer_id=source_peer_id,
        source_title=title,
        source_kind=kind,
    )
    s.destination_peer_id = dest
    s.destination_title = dest_title
    s.destination_username = dest_username
    s.cursor = cursor
    for src_id, dst_id in mapped:
        s.record_mapping(src_id, dst_id)
    state.save(s)
    return s


def _run(capsys, argv):
    from tgcli.cli import main

    code = main(argv)
    out = capsys.readouterr().out
    return code, out


def test_status_readable_shows_the_destination_title(capsys):
    _seed(100000001, 111, "Alpha", dest=222, dest_title="[Clone] Alpha")

    code, out = _run(capsys, ["clone", "status"])
    assert code == 0
    assert "[Clone] Alpha" in out


def test_status_empty_when_no_clones(capsys):
    code, out = _run(capsys, ["clone", "status", "--json"])
    assert code == 0
    assert json.loads(out) == {"clones": []}


@pytest.mark.parametrize(
    ("kind", "source"),
    [
        ("broadcast", "-1001234567890"),
        ("megagroup", "-1001234567890"),
        ("forum", "-1001234567890"),
        ("basic", "-1234567890"),
        ("dialog", "1234567890"),
    ],
)
def test_status_filters_by_kind_aware_source_token(capsys, kind, source):
    _seed(100000001, 1234567890, "Alpha", kind=kind)

    code, out = _run(capsys, ["clone", "status", source, "--json"])

    assert code == 0
    assert [c["source"]["title"] for c in json.loads(out)["clones"]] == ["Alpha"]


def test_status_filter_survives_digit_shaped_non_integers():
    """`--123` and superscript digits pass isdigit() but are not int()-able."""
    from tgcli.commands import clone as clone_cmd

    _seed(100000001, 111, "Alpha")

    assert clone_cmd.list_clones("--123")["clones"] == []
    assert clone_cmd.list_clones("²³")["clones"] == []


def _write_corrupt(clone_id):
    directory = state.clones_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{clone_id}.db").write_bytes(b"not a sqlite database")


def test_status_readable_output_flags_unreadable(capsys):
    legacy = "c" * 64
    _write_corrupt(legacy)

    code, out = _run(capsys, ["clone", "status"])
    assert code == 0
    assert "unreadable" in out
    assert legacy[:12] in out


def test_status_unreadable_entry_reports_null_created_at(capsys):
    """the CLI contract: an unreadable entry carries the clone_id and nulls — no
    field of it is an empty string. It still sorts beside readable entries."""
    _seed(100000001, 111, "Alpha", dest=222)
    _write_corrupt("e" * 64)

    code, out = _run(capsys, ["clone", "status", "--json"])
    assert code == 0
    payload = json.loads(out)
    unreadable = next(c for c in payload["clones"] if c.get("unreadable"))
    assert unreadable["created_at"] is None
    assert [key for key, value in unreadable.items() if value == ""] == []


def test_status_flags_a_clone_whose_discussion_never_linked(capsys):
    """#170: a commit that flooded on the link leaves the clone half-built."""
    half = _seed(100000001, 111, "Alpha", dest=222)
    half.comments = "enabled"
    half.discussion_source_peer_id = 777
    state.save(half)

    from tgcli.cli import main

    assert main(["clone", "status", "--json"]) == 0
    captured = capsys.readouterr()
    entry = json.loads(captured.out)["clones"][0]
    assert entry["discussion_linked"] is False
    assert "tg clone init 111" in captured.err


def test_status_says_nothing_about_a_fully_linked_clone(capsys):
    linked = _seed(100000001, 111, "Alpha", dest=222)
    linked.comments = "enabled"
    linked.discussion_source_peer_id = 777
    linked.discussion_destination_peer_id = 888
    linked.discussion_linked = True
    state.save(linked)

    from tgcli.cli import main

    assert main(["clone", "status", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["clones"][0]["discussion_linked"] is True
    assert "clone init" not in captured.err


def test_status_reports_an_empty_slot_without_writing_a_schema_into_it(capsys):
    """A slot file tgcli never wrote (0 bytes, e.g. left by another tool) is
    reported as empty; a read does not initialize it into a healthy-looking
    schema-3 database with no state in it."""
    directory = state.clones_dir()
    directory.mkdir(parents=True, exist_ok=True)
    empty = directory / f"{'f' * 64}.db"
    empty.write_bytes(b"")

    code, out = _run(capsys, ["clone", "status", "--json"])
    assert code == 0
    (entry,) = json.loads(out)["clones"]
    assert entry["unreadable"] is True
    assert entry["schema_version"] is None
    assert "empty" in entry["integrity"]
    assert empty.read_bytes() == b""


def test_status_probes_a_pre_adr_0103_slot_under_its_own_file_name(capsys):
    """A slot still under its kind-blind id (migrated only by the next
    init/sync) is reported under that file and probed there,
    not as `missing` under the kind-aware id it has not moved to yet."""
    saved = state.CloneState.new(
        account_user_id=100000001, source_peer_id=111, source_title="Alpha"
    )
    legacy_id = state._kind_blind_clone_id(100000001, 111)
    save_under(saved, legacy_id)

    code, out = _run(capsys, ["clone", "status", "--json"])
    assert code == 0
    (entry,) = json.loads(out)["clones"]
    assert entry["clone_id"] == legacy_id
    assert entry["integrity"] == "ok"
    assert entry["schema_version"] == state.statedb.SCHEMA_VERSION


def test_status_reads_meta_and_count_without_full_state_load(capsys, monkeypatch):
    _seed(
        100000001,
        111,
        "Alpha",
        dest=222,
        dest_title="[Clone] Alpha",
        cursor=5,
        mapped=[(1, 10), (2, 20), (5, 50)],
    )

    def forbid_full_load(*args, **kwargs):
        raise AssertionError("clone status should not call full state.load")

    monkeypatch.setattr(state, "load", forbid_full_load)

    code, out = _run(capsys, ["clone", "status", "--json"])
    assert code == 0
    (entry,) = json.loads(out)["clones"]
    assert entry["copied"] == 3
    assert entry["cursor"] == 5
    assert entry["destination"]["title"] == "[Clone] Alpha"


@pytest.mark.real_sqlite
def test_status_reports_unreadable_when_auxiliary_map_table_is_corrupted(capsys):
    import sqlite3

    saved = _seed(100000001, 111, "Alpha", dest=222, mapped=[(1, 10)])
    db_path = state.path_for(saved.clone_id)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        rootpage = int(
            conn.execute(
                "SELECT rootpage FROM sqlite_master "
                "WHERE type = 'table' AND name = 'discussion_id_map'"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    raw = bytearray(db_path.read_bytes())
    raw[(rootpage - 1) * page_size] = 0
    db_path.write_bytes(bytes(raw))

    code, out = _run(capsys, ["clone", "status", "--json"])
    assert code == 0
    (entry,) = json.loads(out)["clones"]
    assert entry["unreadable"] is True
    assert entry["integrity"] != "ok"


SSH = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "clone-host.invalid",
    "--",
]


@pytest.mark.parametrize(
    ("argv", "env", "remote_command"),
    [
        (["clone", "status", "--json"], {}, "tg clone status --json"),
        (
            ["--account", "main", "clone", "sync", "it's here", "--limit", "5"],
            {},
            "tg --account main clone sync 'it'\"'\"'s here' --limit 5",
        ),
        (
            ["clone", "verify", "@chan", "--readonly"],
            {"TGCLI_READONLY": "1"},
            "tg clone verify @chan --readonly",
        ),
    ],
    ids=["status", "sync quoted", "verify under readonly"],
)
def test_clone_commands_run_on_the_clone_remote_host(
    tmp_path, monkeypatch, capsys, fake_ssh, argv, env, remote_command
):
    write_config(tmp_path, monkeypatch, CLONE_REMOTE_CONFIG)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _seed(100000001, 111, "Stale local copy")
    remote_out = '{"error":{"code":"FLOOD_WAIT","message":"wait"}}\n'
    fake_ssh.result = subprocess.CompletedProcess([], 5, remote_out, "remote note\n")

    code = main(argv)

    assert (code, *capsys.readouterr()) == (5, remote_out, "remote note\n")
    assert len(fake_ssh.calls) == 1
    call = fake_ssh.calls[0]
    assert call[:5] == SSH[:5]
    assert call[-3:] == [*SSH[-2:], remote_command]
    assert [kwargs["stdin"] for kwargs in fake_ssh.kwargs] == [subprocess.DEVNULL]


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["clone", "init", "@chan"], {"TGCLI_READONLY": "1"}),
        (["clone", "sync", "--all"], {"TGCLI_NO_SEND": "1"}),
        (["--readonly", "clone", "sync", "@chan"], {}),
    ],
)
def test_clone_writes_are_refused_here_before_any_ssh(
    tmp_path, monkeypatch, capsys, fake_ssh, argv, env
):
    write_config(tmp_path, monkeypatch, CLONE_REMOTE_CONFIG)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    code = main([*argv, "--json"])

    assert (code, json.loads(capsys.readouterr().out)["error"]["code"]) == (
        2,
        "BLOCKED",
    )
    assert fake_ssh.calls == []


@pytest.mark.parametrize(
    ("failure", "error_code"),
    [
        (
            subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve host\n"),
            "RUNTIME",
        ),
        (
            subprocess.CompletedProcess([], 127, "", "bash: tg: command not found\n"),
            "RUNTIME",
        ),
        (subprocess.CompletedProcess([], -9, "", ""), "RUNTIME"),
        (FileNotFoundError(2, "No such file or directory", "ssh"), "RUNTIME"),
        (subprocess.TimeoutExpired(["ssh"], 60.0), "TIMEOUT"),
    ],
    ids=["ssh exit 255", "no remote tg", "ssh killed", "no ssh binary", "stalled"],
)
def test_an_unreachable_clone_host_is_one_error_naming_it(
    tmp_path, monkeypatch, capsys, fake_ssh, failure, error_code
):
    write_config(tmp_path, monkeypatch, CLONE_REMOTE_CONFIG)
    fake_ssh.result = failure

    code = main(["clone", "status", "--json"])

    out, err = capsys.readouterr()
    error = json.loads(out)["error"]
    assert (code, error["code"]) == (1, error_code)
    assert "'clone-host.invalid'" in error["message"]
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("table", "code"),
    [("", 0), ("\n[clone]\n", 0), ('\n[clone]\nremot = "clone-host.invalid"\n', 3)],
    ids=["no table", "no remote", "misspelt remote"],
)
def test_without_a_clone_remote_status_reads_only_local_state(
    tmp_path, monkeypatch, capsys, fake_ssh, table, code
):
    write_config(tmp_path, monkeypatch, SAMPLE_CONFIG + table)
    _seed(100000001, 111, "Local")

    assert main(["clone", "status", "--json"]) == code
    out = capsys.readouterr().out
    assert ("Local" in out) is (code == 0)
    assert fake_ssh.calls == []
