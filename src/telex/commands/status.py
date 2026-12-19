"""Fast offline multi-account status overview without importing Telethon."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telex import cooldown, keep, session_paths, state_paths
from telex.archive.schema import ARCHIVE_FRESH_SECONDS, LISTENER_FRESH_SECONDS
from telex.config import Account, Config, resolve_account


def _archive_root(config: Config) -> Path:
    if config.archive_root is not None:
        return config.archive_root.expanduser()
    return state_paths.state_dir() / "archive"


def _archive_summary(
    alias: str, config: Config, now: datetime, *, listener_live: bool = False
) -> dict[str, Any] | None:
    db_path = _archive_root(config) / alias / "archive.db"
    if not db_path.is_file():
        return None
    try:
        with contextlib.closing(
            state_paths.connect_readonly_sqlite(db_path, timeout=2.0)
        ) as conn:
            sync_row = conn.execute(
                "SELECT last_sync_at, gap_json, pending_catchups_json "
                "FROM account_sync WHERE id = 1"
            ).fetchone()
            messages = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            pending = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transcripts WHERE status = 'pending'"
                ).fetchone()[0]
            )
    except sqlite3.Error as exc:
        return {"path": str(db_path), "error": str(exc), "fresh": False}
    last_sync_at = sync_row[0] if sync_row else None
    raw_gap = sync_row[1] if sync_row else None
    raw_pending = sync_row[2] if sync_row else None
    gap = None
    if isinstance(raw_gap, str):
        with contextlib.suppress(ValueError):
            gap = json.loads(raw_gap)
    has_pending_catchups = (raw_pending or "[]") not in ("[]", "null")
    age_seconds: int | None = None
    delta_seconds: float | None = None
    if isinstance(last_sync_at, str):
        try:
            synced = datetime.fromisoformat(last_sync_at)
            if synced.tzinfo is None:
                synced = synced.replace(tzinfo=UTC)
            delta_seconds = (now - synced).total_seconds()
            age_seconds = max(int(delta_seconds), 0)
        except ValueError:
            age_seconds = None
            delta_seconds = None
    max_age = LISTENER_FRESH_SECONDS if listener_live else ARCHIVE_FRESH_SECONDS
    fresh = (
        delta_seconds is not None
        and 0 <= delta_seconds <= max_age
        and gap is None
        and not has_pending_catchups
    )
    return {
        "last_sync_at": last_sync_at,
        "age_seconds": age_seconds,
        "fresh": fresh,
        "gap": gap,
        "messages": messages,
        "pending_transcripts": pending,
    }


def _clones_summary(now: datetime) -> dict[str, int]:
    directory = state_paths.state_dir() / "clones"
    if not directory.is_dir():
        return {
            "total": 0,
            "half_initialized": 0,
            "retry_pending": 0,
            "unreadable": 0,
        }
    total = 0
    half_initialized = 0
    retry_pending = 0
    unreadable = 0
    for db_path in sorted(directory.glob("*.db")):
        total += 1
        try:
            with contextlib.closing(
                state_paths.connect_readonly_sqlite(db_path, timeout=2.0)
            ) as conn:
                row = conn.execute(
                    "SELECT comments, discussion_linked, retry_not_before "
                    "FROM meta WHERE id = 1"
                ).fetchone()
        except sqlite3.Error:
            unreadable += 1
            continue
        if row is None:
            unreadable += 1
            continue
        if row["comments"] == "enabled" and not row["discussion_linked"]:
            half_initialized += 1
        retry = row["retry_not_before"]
        if isinstance(retry, str):
            try:
                retry_dt = datetime.fromisoformat(retry)
                if retry_dt.tzinfo is None:
                    retry_dt = retry_dt.replace(tzinfo=UTC)
                if retry_dt > now:
                    retry_pending += 1
            except ValueError:
                pass
    return {
        "total": total,
        "half_initialized": half_initialized,
        "retry_pending": retry_pending,
        "unreadable": unreadable,
    }


def _daemon_summary() -> dict[str, Any]:
    alive = keep.alive("daemon")
    health: dict[str, Any] | None = None
    health_path = keep.daemon_health_path()
    if health_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(health_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                health = loaded
    return {"alive": alive, "health": health}


CRASH_LOOP_WINDOW_SECONDS = 300


def _worker_recently_crashed(worker: dict[str, Any], now: datetime) -> bool:
    stopped_at = worker.get("stopped_at")
    if isinstance(stopped_at, str):
        try:
            stopped_dt = datetime.fromisoformat(stopped_at)
        except ValueError:
            stopped_dt = None
        if stopped_dt is not None:
            if stopped_dt.tzinfo is None:
                stopped_dt = stopped_dt.replace(tzinfo=UTC)
            return 0 <= (now - stopped_dt).total_seconds() <= CRASH_LOOP_WINDOW_SECONDS
    return bool(worker.get("last_error"))


def account_degraded(
    alias: str,
    archive: dict[str, Any] | None,
    config: Config,
    daemon_info: dict[str, Any] | None = None,
    *,
    listener_live: bool = False,
    now: datetime | None = None,
) -> list[str]:
    reasons: list[str] = []
    expect_fresh_archive = (
        config.archive_mode == "local"
        or listener_live
        or bool(daemon_info and daemon_info.get("alive"))
    )
    if config.archive_mode == "local" and archive is None:
        reasons.append("archive_missing")
    elif config.archive_mode != "off" and archive is not None:
        if "error" in archive:
            reasons.append("archive_unreadable")
        else:
            if archive.get("gap"):
                reasons.append("archive_gap")
            if expect_fresh_archive and archive.get("fresh") is False:
                reasons.append("archive_stale")
    if daemon_info is not None and daemon_info.get("alive"):
        health = daemon_info.get("health")
        workers = health.get("workers") if isinstance(health, dict) else None
        worker = workers.get(alias) if isinstance(workers, dict) else None
        if isinstance(worker, dict):
            if worker.get("alive") is False:
                reasons.append("daemon_worker_down")
            elif _worker_recently_crashed(worker, now or datetime.now(UTC)):
                reasons.append("daemon_worker_crash_loop")
    return reasons


def _account_row(
    account: Account, config: Config, now: datetime, daemon_info: dict[str, Any]
) -> dict[str, Any]:
    path = session_paths.session_path(account)
    keeper_name = keep.key(account.session, None)
    listener_live = keep.listener_alive(keeper_name)
    archive = _archive_summary(account.alias, config, now, listener_live=listener_live)
    return {
        "alias": account.alias,
        "default": account.alias == config.default_account,
        "session": account.session,
        "session_exists": path.is_file(),
        "keeper_alive": keep.alive(keeper_name),
        "listener_alive": listener_live,
        "locked": session_paths.lock_held(path) is True,
        "cooldowns": cooldown.active_cooldowns(
            cooldown.cooldown_path(account.session), now=now.timestamp()
        ),
        "archive": archive,
        "degraded": account_degraded(
            account.alias,
            archive,
            config,
            daemon_info,
            listener_live=listener_live,
            now=now,
        ),
    }


def overview(config: Config, alias: str | None = None) -> dict[str, Any]:
    now = datetime.now(UTC)
    daemon_info = _daemon_summary()
    accounts = (
        [resolve_account(config, alias)]
        if alias is not None
        else list(config.accounts.values())
    )
    rows = [_account_row(account, config, now, daemon_info) for account in accounts]
    top_degraded = sorted({reason for row in rows for reason in row["degraded"]})
    if not daemon_info["alive"] and daemon_info["health"] is not None:
        top_degraded.append("daemon_stale_heartbeat")
    return {
        "archive_mode": config.archive_mode,
        "daemon": daemon_info,
        "accounts": rows,
        "clones": _clones_summary(now),
        "degraded": top_degraded,
    }
