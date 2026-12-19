"""Formal model-checking tests + real-filesystem replays of past concurrency bugs.

Each model explores 100% of reachable interleavings up to its actor bound via
BFS (`tests/models/concurrency_models.py`), asserts zero invariant violations
on the real design, and proves every past-bug variant FAILS with a concrete
counterexample trace.
"""

from __future__ import annotations

import pytest

from telex import login_state
from telex.errors import ConfigError
from tests.models.concurrency_models import (
    verify_daemon_worker_lifecycle,
    verify_login_promote,
    verify_socket_publish,
)

pytestmark = pytest.mark.macos_os


def test_login_promote_model_passes_all_interleavings():
    result = verify_login_promote()

    assert result.violations == {}
    assert result.states_explored > 20


@pytest.mark.parametrize(
    ("bug", "expected_invariant"),
    [
        ("no_backup_on_new", "CommittedSessionIntact"),
        ("unlock_before_config", "CommittedSessionIntact"),
        ("cancel_without_recheck", "CancelledNeverCommits"),
    ],
)
def test_login_promote_model_catches_past_bugs(bug, expected_invariant):
    result = verify_login_promote(bug=bug)

    assert expected_invariant in result.violations
    assert result.violations[expected_invariant]


def test_replay_pr516_promote_rollback_keeps_existing_session_on_disk(
    tmp_path, monkeypatch
):
    """Replay the PR #516 counterexample on real files and fcntl locks."""
    monkeypatch.setenv("TELEX_STATE_DIR", str(tmp_path))
    attempt = login_state.create_attempt(
        "work", "phone", api_id=1, api_hash="h", is_new=True
    )
    staged = login_state.staged_session_path(attempt["login_id"])
    staged.write_bytes(b"p1-session")

    destination = tmp_path / "sessions" / "work.session"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"p2-committed-session")

    def conflict_on_config():
        raise ConfigError("alias 'work' already exists")

    with pytest.raises(ConfigError):
        login_state.promote(
            attempt["login_id"],
            destination,
            keep_backup=True,
            then=conflict_on_config,
        )

    assert destination.read_bytes() == b"p2-committed-session"


def test_socket_publish_and_daemon_models_pass_all_interleavings():
    sock_res = verify_socket_publish()
    assert sock_res.violations == {}
    assert sock_res.states_explored >= 5

    daemon_res = verify_daemon_worker_lifecycle()
    assert daemon_res.violations == {}
    assert daemon_res.states_explored > 10


@pytest.mark.parametrize(
    ("model", "bug", "expected_invariant"),
    [
        (
            verify_socket_publish,
            "bind_directly_on_sock",
            "NoEconnrefusedOnPublishedSock",
        ),
        (verify_socket_publish, "bind_directly_on_sock", "NoLooseModeOnPublishedSock"),
        (verify_socket_publish, "shorter_staging_suffix", "PublishedSockReachable"),
        (
            verify_daemon_worker_lifecycle,
            "spawn_without_stop_recheck",
            "NoWorkerSpawnedAfterStop",
        ),
        (
            verify_daemon_worker_lifecycle,
            "silent_worker_exit",
            "CrashedWorkerObservable",
        ),
        (
            verify_daemon_worker_lifecycle,
            "crash_loop_clears_error",
            "CrashedWorkerObservable",
        ),
    ],
)
def test_socket_and_daemon_models_catch_past_bugs(model, bug, expected_invariant):
    result = model(bug=bug)
    assert expected_invariant in result.violations
    assert result.violations[expected_invariant]
