"""Exhaustive BFS explicit-state models for tgcli concurrency & retry machines.

A finite-state model checks every reachable interleaving (not random samples)
and returns shortest-path counterexamples in plain code terms when an invariant
breaks. Each model carries named past-bug toggles so tests prove the model
reproduces and rejects every real historical bug before trusting a pass.

Model 1 (login_promote):
  Covers src/tgcli/login_state.py (promote), src/tgcli/commands/login.py
  (continue_login), and src/tgcli/commands/setup.py (SetupFlow._finish_authorized,
  _cancel, _watch_qr).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class ModelResult:
    states_explored: int
    violations: dict[str, tuple[str, ...]]


def check_bfs[S](
    initial: S,
    step: Callable[[S], Iterable[tuple[str, S]]],
    invariants: list[tuple[str, Callable[[S], bool]]],
    *,
    max_states: int = 100_000,
) -> ModelResult:
    """Explore every reachable state breadth-first; record shortest trace per
    broken invariant."""
    visited: set[S] = {initial}
    queue: deque[tuple[S, tuple[str, ...]]] = deque([(initial, ())])
    violations: dict[str, tuple[str, ...]] = {}
    while queue:
        state, path = queue.popleft()
        for name, predicate in invariants:
            if name not in violations and not predicate(state):
                violations[name] = path
        if len(violations) == len(invariants):
            return ModelResult(len(visited), violations)
        for label, nxt in step(state):
            if nxt in visited:
                continue
            visited.add(nxt)
            if len(visited) > max_states:
                violations["STATE_LIMIT_EXCEEDED"] = path + (label,)
                return ModelResult(len(visited), violations)
            queue.append((nxt, path + (label,)))
    return ModelResult(len(visited), violations)


@dataclass(frozen=True)
class LoginState:
    p1_pc: str = "qr"
    p2_pc: str = "ready"
    p1_backup: str | None = None
    p2_backup: str | None = None
    session_owner: str | None = None
    backup_owner: str | None = None
    lock_holder: str | None = None
    config_owner: str | None = None
    p1_cancelled: bool = False


def verify_login_promote(*, bug: str | None = None) -> ModelResult:
    """Model two concurrent logins (P1=tg setup with QR/cancel, P2=accounts login)
    racing on the same new alias.

    Past-bug toggles:
      - "no_backup_on_new" (PR #516): promote omits backup for a new alias.
      - "unlock_before_config" (PR #516 Codex P2): promote releases session lock
        before config write and re-acquires it to rollback.
      - "cancel_without_recheck" (PR #515 Cursor High): QR scan completes after
        cancel without re-checking step == "qr".
    """
    keep_backup = bug != "no_backup_on_new"
    hold_lock_over_config = bug != "unlock_before_config"
    recheck_cancel = bug != "cancel_without_recheck"

    def step(s: LoginState) -> list[tuple[str, LoginState]]:
        out: list[tuple[str, LoginState]] = []

        if s.p1_pc == "qr":
            out.append(
                (
                    "P1:user_clicks_cancel",
                    replace(s, p1_pc="cancelled", p1_cancelled=True),
                )
            )
            out.append(("P1:qr_scanned", replace(s, p1_pc="qr_scanned")))

        if s.p1_pc == "qr_scanned":
            out.append(
                (
                    "P1:user_clicks_cancel_mid_handoff",
                    replace(s, p1_pc="cancelled_mid", p1_cancelled=True),
                )
            )
            out.append(("P1:enter_promote", replace(s, p1_pc="ready")))

        if s.p1_pc == "cancelled_mid":
            if recheck_cancel:
                out.append(
                    (
                        "P1:watcher_sees_cancelled_and_aborts",
                        replace(s, p1_pc="cancelled"),
                    )
                )
            else:
                out.append(
                    (
                        "P1:watcher_ignores_cancel_and_promotes",
                        replace(s, p1_pc="ready"),
                    )
                )

        for actor in ("P1", "P2"):
            pc = s.p1_pc if actor == "P1" else s.p2_pc
            my_bak = s.p1_backup if actor == "P1" else s.p2_backup

            def set_actor(
                st: LoginState,
                new_pc: str,
                new_bak: str | None = my_bak,
                who: str = actor,
            ) -> LoginState:
                if who == "P1":
                    return replace(st, p1_pc=new_pc, p1_backup=new_bak)
                return replace(st, p2_pc=new_pc, p2_backup=new_bak)

            if pc == "ready" and s.lock_holder is None:
                out.append(
                    (
                        f"{actor}:acquire_session_lock",
                        set_actor(replace(s, lock_holder=actor), "locked"),
                    )
                )

            if pc == "locked" and s.lock_holder == actor:
                had = s.session_owner
                bak = had if (had is not None and keep_backup) else None
                nxt = replace(
                    s,
                    session_owner=actor,
                    backup_owner=bak if bak is not None else s.backup_owner,
                    lock_holder=actor if hold_lock_over_config else None,
                )
                out.append(
                    (f"{actor}:promote_session", set_actor(nxt, "promoted", bak))
                )

            if pc == "promoted":
                if s.config_owner is None:
                    nxt = replace(s, config_owner=actor, lock_holder=None)
                    out.append((f"{actor}:append_config_ok", set_actor(nxt, "done")))
                else:
                    if hold_lock_over_config:
                        restored = my_bak if my_bak is not None else None
                        nxt = replace(
                            s,
                            session_owner=restored,
                            backup_owner=None if my_bak is not None else s.backup_owner,
                            lock_holder=None,
                        )
                        out.append(
                            (
                                f"{actor}:config_conflict_rollback_under_lock",
                                set_actor(nxt, "failed", None),
                            )
                        )
                    else:
                        out.append(
                            (
                                f"{actor}:config_conflict_need_rollback",
                                set_actor(s, "need_rollback"),
                            )
                        )

            if pc == "need_rollback" and s.lock_holder is None:
                restored = my_bak if my_bak is not None else None
                nxt = replace(
                    s,
                    session_owner=restored,
                    backup_owner=None if my_bak is not None else s.backup_owner,
                    lock_holder=None,
                )
                out.append(
                    (
                        f"{actor}:rollback_reacquired_lock",
                        set_actor(nxt, "failed", None),
                    )
                )

        return out

    def committed_session_intact(s: LoginState) -> bool:
        if s.config_owner is None or s.lock_holder is not None:
            return True
        return s.session_owner == s.config_owner

    def cancelled_never_commits(s: LoginState) -> bool:
        if not s.p1_cancelled:
            return True
        return s.session_owner != "P1" and s.config_owner != "P1"

    def lock_released_at_quiescence(s: LoginState) -> bool:
        terminal = {"done", "failed", "cancelled"}
        if s.p1_pc in terminal and s.p2_pc in terminal:
            return s.lock_holder is None
        return True

    return check_bfs(
        LoginState(),
        step,
        [
            ("CommittedSessionIntact", committed_session_intact),
            ("CancelledNeverCommits", cancelled_never_commits),
            ("LockReleasedAtQuiescence", lock_released_at_quiescence),
        ],
    )


@dataclass(frozen=True)
class SharedClientState:
    lock_holder: str | None = None
    retries: int = 5
    call_owner: str = "base"
    m1_pc: str = "idle"
    m1_saved_call: str = "base"
    m2_pc: str = "idle"
    m2_saved_call: str = "base"
    r1_pc: str = "idle"
    r1_saved_call: str = "base"
    corrupted: bool = False


def verify_mutation_safe_scope(
    *, bug_restore_call_outside_lock: bool = False
) -> ModelResult:
    """Exhaustive BFS of 2 mutation-safe actors + 1 reader sharing a held client."""

    def step(s: SharedClientState) -> list[tuple[str, SharedClientState]]:
        out: list[tuple[str, SharedClientState]] = []

        if s.r1_pc == "idle":
            out.append(("R1:enter", replace(s, r1_pc="in", r1_saved_call=s.call_owner)))
        elif s.r1_pc == "in":
            if bug_restore_call_outside_lock:
                corrupted = s.corrupted or (
                    s.lock_holder is not None and s.call_owner != s.r1_saved_call
                )
                out.append(
                    (
                        "R1:exit_restore",
                        replace(
                            s,
                            r1_pc="done",
                            call_owner=s.r1_saved_call,
                            corrupted=corrupted,
                        ),
                    )
                )
            else:
                out.append(("R1:exit", replace(s, r1_pc="done")))

        for actor, pc, saved, set_actor in (
            (
                "M1",
                s.m1_pc,
                s.m1_saved_call,
                lambda st, npc, nsc: replace(st, m1_pc=npc, m1_saved_call=nsc),
            ),
            (
                "M2",
                s.m2_pc,
                s.m2_saved_call,
                lambda st, npc, nsc: replace(st, m2_pc=npc, m2_saved_call=nsc),
            ),
        ):
            if pc == "idle" and s.lock_holder is None:
                out.append(
                    (
                        f"{actor}:acquire",
                        set_actor(
                            replace(
                                s,
                                lock_holder=actor,
                                retries=0,
                                call_owner=actor,
                            ),
                            "work",
                            s.call_owner,
                        ),
                    )
                )
            elif pc == "work":
                corrupted = s.corrupted or s.call_owner != actor or s.retries != 0
                out.append(
                    (
                        f"{actor}:release",
                        set_actor(
                            replace(
                                s,
                                lock_holder=None,
                                retries=5,
                                call_owner=saved,
                                corrupted=corrupted,
                            ),
                            "done",
                            saved,
                        ),
                    )
                )
        return out

    def retries_restored(s: SharedClientState) -> bool:
        if s.lock_holder is None:
            return s.retries == 5 and s.call_owner == "base"
        return True

    def no_corruption(s: SharedClientState) -> bool:
        return not s.corrupted

    return check_bfs(
        SharedClientState(),
        step,
        [
            ("RetriesAndCallRestored", retries_restored),
            ("NoCallCorruptionUnderLock", no_corruption),
        ],
    )


@dataclass(frozen=True)
class SocketPublishState:
    keeper_pc: str = "init"
    sock_len: int = 80
    sock_exists: bool = False
    sock_mode: int = 0
    sock_listening: bool = False
    client_saw_refused: bool = False
    client_saw_loose_mode: bool = False
    client_saw_unreachable: bool = False


def verify_socket_publish(*, bug: str | None = None) -> ModelResult:
    """Model keeper socket publication racing with a connecting client.

    Past-bug toggles:
      - "bind_directly_on_sock" (pre-#685): bind directly to `.sock` before
        chmod+listen.
      - "shorter_staging_suffix" (#685 Fable P2): `.s` staging path fits sun_path while
        the published `.sock` path exceeds sun_path.
    """
    direct_bind = bug == "bind_directly_on_sock"
    sun_path_max = 104
    staging_suffix = ".s" if bug == "shorter_staging_suffix" else ".bind"
    suffix_delta = len(staging_suffix) - len(".sock")

    def step(s: SocketPublishState) -> list[tuple[str, SocketPublishState]]:
        out: list[tuple[str, SocketPublishState]] = []
        if s.keeper_pc == "init":
            for sock_len in (80, 105):
                if direct_bind:
                    if sock_len <= sun_path_max:
                        out.append(
                            (
                                f"K:bind_direct_{sock_len}",
                                replace(
                                    s,
                                    keeper_pc="bound",
                                    sock_len=sock_len,
                                    sock_exists=True,
                                    sock_mode=0o644,
                                    sock_listening=False,
                                ),
                            )
                        )
                    else:
                        out.append(
                            (
                                f"K:bind_direct_too_long_{sock_len}",
                                replace(s, keeper_pc="failed", sock_len=sock_len),
                            )
                        )
                else:
                    staging_len = sock_len + suffix_delta
                    if staging_len <= sun_path_max:
                        out.append(
                            (
                                f"K:bind_staging_{sock_len}",
                                replace(s, keeper_pc="bound", sock_len=sock_len),
                            )
                        )
                    else:
                        out.append(
                            (
                                f"K:bind_staging_too_long_{sock_len}",
                                replace(s, keeper_pc="failed", sock_len=sock_len),
                            )
                        )
        elif s.keeper_pc == "bound":
            if direct_bind:
                out.append(
                    ("K:chmod_sock", replace(s, keeper_pc="chmodded", sock_mode=0o600))
                )
            else:
                out.append(("K:chmod_staging", replace(s, keeper_pc="chmodded")))
        elif s.keeper_pc == "chmodded":
            if direct_bind:
                out.append(
                    ("K:listen_sock", replace(s, keeper_pc="done", sock_listening=True))
                )
            else:
                out.append(("K:listen_staging", replace(s, keeper_pc="listened")))
        elif s.keeper_pc == "listened":
            out.append(
                (
                    "K:replace_staging_to_sock",
                    replace(
                        s,
                        keeper_pc="done",
                        sock_exists=True,
                        sock_mode=0o600,
                        sock_listening=True,
                    ),
                )
            )

        if s.sock_exists:
            out.append(
                (
                    "C:connect",
                    replace(
                        s,
                        client_saw_refused=s.client_saw_refused or not s.sock_listening,
                        client_saw_loose_mode=s.client_saw_loose_mode
                        or s.sock_mode != 0o600,
                        client_saw_unreachable=s.client_saw_unreachable
                        or s.sock_len > sun_path_max,
                    ),
                )
            )
        return out

    return check_bfs(
        SocketPublishState(),
        step,
        [
            ("NoEconnrefusedOnPublishedSock", lambda s: not s.client_saw_refused),
            ("NoLooseModeOnPublishedSock", lambda s: not s.client_saw_loose_mode),
            ("PublishedSockReachable", lambda s: not s.client_saw_unreachable),
        ],
    )


@dataclass(frozen=True)
class DaemonLifecycleState:
    stop_set: bool = False
    scan_pc: str = "idle"
    worker_state: str = "none"
    spawned_count: int = 0
    worker_crashes: int = 0
    health_last_error: bool = False
    health_restarts: int = 0
    spawned_after_stop: bool = False


def verify_daemon_worker_lifecycle(*, bug: str | None = None) -> ModelResult:
    """Model daemon scan loop racing with shutdown and worker crash reporting.

    Past-bug toggles:
      - "spawn_without_stop_recheck" (#685): scan loop spawns worker after stop.set().
      - "silent_worker_exit" (Dec 6): crashed worker exits without updating health.
      - "crash_loop_clears_error" (#694): respawn clears last_error before health write.
    """
    recheck_stop = bug != "spawn_without_stop_recheck"
    record_crash = bug != "silent_worker_exit"
    clear_on_respawn = bug == "crash_loop_clears_error"

    def step(s: DaemonLifecycleState) -> list[tuple[str, DaemonLifecycleState]]:
        out: list[tuple[str, DaemonLifecycleState]] = []
        if not s.stop_set:
            out.append(("SIG:stop_set", replace(s, stop_set=True)))
        if s.scan_pc == "idle" and not s.stop_set:
            out.append(("D:begin_scan", replace(s, scan_pc="scanning")))
        elif s.scan_pc == "scanning":
            if s.stop_set and recheck_stop:
                out.append(("D:stop_seen_break", replace(s, scan_pc="stopped")))
            elif s.worker_state != "alive" and s.spawned_count < 2:
                is_respawn = s.worker_crashes > 0
                out.append(
                    (
                        "D:spawn_worker",
                        replace(
                            s,
                            scan_pc="idle",
                            worker_state="alive",
                            spawned_count=s.spawned_count + 1,
                            health_last_error=False
                            if (is_respawn and clear_on_respawn)
                            else s.health_last_error,
                            health_restarts=s.health_restarts
                            + (1 if (is_respawn and not clear_on_respawn) else 0),
                            spawned_after_stop=s.spawned_after_stop or s.stop_set,
                        ),
                    )
                )
            else:
                out.append(("D:scan_noop", replace(s, scan_pc="idle")))
        if s.worker_state == "alive":
            out.append(
                (
                    "W:crash",
                    replace(
                        s,
                        worker_state="crashed",
                        worker_crashes=s.worker_crashes + 1,
                        health_last_error=True if record_crash else s.health_last_error,
                    ),
                )
            )
            if s.stop_set:
                out.append(("W:clean_exit", replace(s, worker_state="stopped")))
        return out

    return check_bfs(
        DaemonLifecycleState(),
        step,
        [
            ("NoWorkerSpawnedAfterStop", lambda s: not s.spawned_after_stop),
            (
                "CrashedWorkerObservable",
                lambda s: (
                    s.worker_crashes == 0
                    or s.health_last_error
                    or s.health_restarts > 0
                ),
            ),
        ],
    )
