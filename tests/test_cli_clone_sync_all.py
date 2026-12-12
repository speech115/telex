"""`clone sync --all`: every clone of the account in one run."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from tests.conftest import make_session_fake
from tests.fakes.clone import CloneSyncClient, message, seed_clone
from tgcli.cli import main
from tgcli.clone import state, statedb


def _seed_unreachable_clone() -> state.CloneState:
    """A second clone whose source this account can no longer resolve."""
    other = state.CloneState.new(
        account_user_id=42, source_peer_id=456, source_title="Gone channel"
    )
    other.destination_peer_id = 998
    state.save(other)
    return other


def test_sync_all_copies_every_clone_and_reruns_idle_from_one_batched_read(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    client = CloneSyncClient([message(3), message(2)])
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "--all", "--json"]) == 0

    result = json.loads(capsys.readouterr().out)
    [entry] = result["clones"]
    assert entry["source"] == "-1000000000123"
    assert entry["title"] == "Source channel"
    assert entry["sync"]["copied"] == 2
    assert result["deferred"] == []
    assert state.load(clone_state.clone_id).cursor == 3

    assert main(["clone", "sync", "--all", "--json"]) == 0

    rerun = json.loads(capsys.readouterr().out)
    assert rerun["clones"][0]["sync"]["up_to_date"] is True
    assert len(client.peer_dialog_requests) == 2
    assert client.newest_requests == []


def test_sync_all_refuses_every_clone_while_one_remembers_a_flood(
    config_env, monkeypatch, capsys
):
    """A FloodWait belongs to the account: no clone of it asks Telegram
    anything until the remembered wait is over."""
    clone_state = seed_clone()
    clone_state.retry_not_before = (
        datetime.now(UTC) + timedelta(seconds=120)
    ).isoformat()
    state.save(clone_state)
    client = CloneSyncClient([message(2)])
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "--all", "--json"]) == 5

    error = json.loads(capsys.readouterr().err)["error"]
    assert 0 < error["retry_after"] <= 120
    assert client.requests == [] and client.peer_dialog_requests == []


def test_a_clone_that_refuses_does_not_stop_the_others(config_env, monkeypatch, capsys):
    good = seed_clone()
    gone = _seed_unreachable_clone()
    client = CloneSyncClient([message(2)])
    make_session_fake(monkeypatch, client)

    code = main(["clone", "sync", "--all", "--json"])

    result = json.loads(capsys.readouterr().out)
    by_id = {entry["id"]: entry for entry in result["clones"]}
    assert set(by_id) == {good.clone_id, gone.clone_id}
    assert by_id[good.clone_id]["sync"]["copied"] == 1
    assert by_id[gone.clone_id]["error"]["code"] in {"NOT_FOUND", "BLOCKED"}
    assert code in {2, 4}
    assert state.load(good.clone_id).cursor == 2


def test_sync_takes_a_source_or_all_but_not_both(config_env, capsys):
    assert main(["clone", "sync", "@source", "--all", "--json"]) != 0
    assert "not allowed with" in capsys.readouterr().err
    assert main(["clone", "sync", "--json"]) != 0
    assert "required" in capsys.readouterr().err


def test_sync_all_active_loads_once_and_idle_skips_full_load_and_updates_meta(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    client = CloneSyncClient([message(3), message(2)])
    make_session_fake(monkeypatch, client)

    real_load = statedb.load
    real_integrity = statedb.integrity_report
    load_calls = 0

    def _counting_load(db_path):
        nonlocal load_calls
        load_calls += 1
        return real_load(db_path)

    monkeypatch.setattr(statedb, "load", _counting_load)
    assert main(["clone", "sync", "--all", "--json"]) == 0
    capsys.readouterr()
    assert load_calls == 1

    before = state.load(clone_state.clone_id)
    assert before is not None
    before.retry_not_before = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    state.save(before)

    def _forbid(*_args, **_kwargs):
        raise AssertionError("idle sync_all must not run full load or integrity check")

    monkeypatch.setattr(statedb, "load", _forbid)
    monkeypatch.setattr(statedb, "integrity_report", _forbid)

    assert main(["clone", "sync", "--all", "--json"]) == 0
    rerun = json.loads(capsys.readouterr().out)
    assert rerun["clones"][0]["sync"]["up_to_date"] is True

    monkeypatch.setattr(statedb, "load", real_load)
    monkeypatch.setattr(statedb, "integrity_report", real_integrity)
    after = state.load(clone_state.clone_id)
    assert after is not None
    assert after.last_synced_at is not None
    assert after.retry_not_before is None
    assert after.cursor == before.cursor
    assert after.id_map == before.id_map
    assert after.source_title == before.source_title
    assert after.destination_peer_id == before.destination_peer_id


def test_single_sync_refuses_corrupt_idle_state(config_env, monkeypatch, capsys):
    clone_state = seed_clone()
    client = CloneSyncClient([message(2)])
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "-1000000000123", "--json"]) == 0
    capsys.readouterr()
    before = state.load_meta(clone_state.clone_id)
    assert before is not None

    conn = statedb.connect(state.path_for(clone_state.clone_id), verify_integrity=False)
    try:
        with conn:
            conn.execute("INSERT INTO edit_map (source, dest) VALUES (-7, -7)")
    finally:
        conn.close()

    assert main(["clone", "sync", "-1000000000123", "--json"]) == 2
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "BLOCKED"
    after = state.load_meta(clone_state.clone_id)
    assert after is not None
    assert after.last_synced_at == before.last_synced_at
