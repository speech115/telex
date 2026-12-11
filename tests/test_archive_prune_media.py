"""Tests for `tg archive prune-media` and its `_media_candidates` invariant."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tgcli.archive import (
    media as media_mod,
    preflight,
    store as store_mod,
    sync as sync_mod,
)
from tgcli.commands import archive as archive_cmd
from tgcli.config import Config
from tgcli.errors import ConfigError, PolicyError
from tgcli.parser import build_parser


def _seed_msg(conn, peer_id: int, msg_id: int, date_iso: str) -> None:
    store_mod.upsert_message(
        conn,
        peer_id,
        {
            "id": msg_id,
            "date": date_iso,
            "text": "",
            "media_kind": "voice",
            "from": {"id": peer_id},
        },
    )


def _setup_account(tmp_path: Path, alias: str = "main"):
    cfg = Config(default_account=alias, accounts={}, archive_root=tmp_path / "archive")
    directory = archive_cmd.account_dir(alias, cfg)
    db = store_mod.db_path_for(directory)
    conn = store_mod.connect(db)
    store_mod.ensure_meta(conn, account_user_id=12345, account_alias=alias)
    return cfg, directory, conn


def test_prune_media_never_triggers_redownload_in_media_candidates(tmp_path: Path):
    cfg, directory, conn = _setup_account(tmp_path)
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    old_iso = (now - timedelta(days=10)).isoformat()
    recent_iso = (now - timedelta(days=1)).isoformat()

    (directory / "media" / "100").mkdir(parents=True, exist_ok=True)
    f_old_done = directory / "media" / "100" / "1.ogg"
    f_old_done.write_bytes(b"a" * 4096)
    f_recent_done = directory / "media" / "100" / "2.ogg"
    f_recent_done.write_bytes(b"b" * 4096)
    f_pending = directory / "media" / "100" / "3.ogg"
    f_pending.write_bytes(b"c" * 4096)
    f_empty = directory / "media" / "100" / "4.ogg"
    f_empty.write_bytes(b"d" * 4096)
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"keep-me")

    for mid, ts in [
        (1, old_iso),
        (2, recent_iso),
        (3, old_iso),
        (4, old_iso),
        (5, old_iso),
        (6, old_iso),
    ]:
        _seed_msg(conn, 100, mid, ts)

    # Row 1: old, done, non-empty text -> MUST be pruned
    media_mod.set_media_path(conn, 100, 1, path="media/100/1.ogg", media_kind="voice")
    store_mod.record_transcript_success(
        conn, 100, 1, text="Расшифровка", model="parakeet", model_version="v1"
    )
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 1",
        (old_iso,),
    )

    # Row 2: recent (< keep_days), done -> MUST stay
    media_mod.set_media_path(conn, 100, 2, path="media/100/2.ogg", media_kind="voice")
    store_mod.record_transcript_success(
        conn, 100, 2, text="Свежая", model="parakeet", model_version="v1"
    )
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 2",
        (recent_iso,),
    )

    # Row 3: pending transcription -> MUST stay
    media_mod.set_media_path(conn, 100, 3, path="media/100/3.ogg", media_kind="voice")
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 3",
        (old_iso,),
    )

    # Row 4: whitespace-only text -> MUST stay
    media_mod.set_media_path(conn, 100, 4, path="media/100/4.ogg", media_kind="voice")
    store_mod.record_transcript_success(
        conn, 100, 4, text="   ", model="parakeet", model_version="v1"
    )
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 4",
        (old_iso,),
    )

    # Row 5: traversal attempt -> MUST be skipped_unsafe and file untouched
    media_mod.set_media_path(conn, 100, 5, path="../secret.txt", media_kind="voice")
    store_mod.record_transcript_success(
        conn, 100, 5, text="Traversal", model="parakeet", model_version="v1"
    )
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 5",
        (old_iso,),
    )

    # Row 6: pending media download -> MUST still appear in _media_candidates
    store_mod.ensure_transcript_queue(conn, 100, 6, media_kind="voice")
    conn.commit()

    # Dry run modifies nothing
    dry = media_mod.prune_transcribed_media(
        conn, directory, keep_days=3, dry_run=True, now=now
    )
    assert dry["db_cleared"] == 1
    assert dry["files_removed"] == 1
    assert dry["skipped_unsafe"] == 1
    assert f_old_done.is_file()

    # Real prune clears row 1 and unlinks only 1.ogg
    res = media_mod.prune_transcribed_media(
        conn, directory, keep_days=3, dry_run=False, now=now
    )
    assert res["db_cleared"] == 1
    assert res["files_removed"] == 1
    assert res["skipped_unsafe"] == 1
    assert not f_old_done.exists()
    assert f_recent_done.is_file()
    assert f_pending.is_file()
    assert f_empty.is_file()
    assert outside.is_file()

    # Verify DB state of row 1
    row1 = store_mod.transcript_row(conn, 100, 1)
    assert row1 is not None
    assert row1["status"] == "done"
    assert row1["media_status"] == "done"
    assert row1["media_path"] is None
    assert row1["text"] == "Расшифровка"

    # CRITICAL INVARIANT: sync._media_candidates must NOT re-queue pruned row 1.
    candidates = sync_mod._media_candidates(conn, directory, limit=50)
    cand_mids = {int(r["message_id"]) for r in candidates}
    assert 1 not in cand_mids
    assert 6 in cand_mids
    conn.close()


def test_prune_media_respects_still_referenced_and_locks(tmp_path: Path):
    cfg, directory, conn = _setup_account(tmp_path)
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    old_iso = (now - timedelta(days=10)).isoformat()
    recent_iso = (now - timedelta(days=1)).isoformat()

    (directory / "media" / "100").mkdir(parents=True, exist_ok=True)
    shared = directory / "media" / "100" / "shared.ogg"
    shared.write_bytes(b"x" * 4096)
    _seed_msg(conn, 100, 10, old_iso)
    _seed_msg(conn, 100, 11, recent_iso)
    media_mod.set_media_path(
        conn, 100, 10, path="media/100/shared.ogg", media_kind="voice"
    )
    store_mod.record_transcript_success(
        conn, 100, 10, text="old", model="parakeet", model_version="v1"
    )
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 10",
        (old_iso,),
    )
    media_mod.set_media_path(
        conn, 100, 11, path="media/100/shared.ogg", media_kind="voice"
    )
    store_mod.record_transcript_success(
        conn, 100, 11, text="recent", model="parakeet", model_version="v1"
    )
    conn.execute(
        "UPDATE transcripts SET updated_at = ? WHERE peer_id = 100 AND message_id = 11",
        (recent_iso,),
    )
    conn.commit()
    conn.close()

    # Refuses when sync lock is held
    with archive_cmd._one_run_per_account(directory, "sync", "archive sync"):
        with pytest.raises(ConfigError, match="archive sync is already running"):
            archive_cmd.prune_media("main", keep_days=3, dry_run=False, config=cfg)

    # Shared file must NOT be unlinked while row 11 still references it
    res = archive_cmd.prune_media("main", keep_days=3, dry_run=False, config=cfg)
    assert res["db_cleared"] == 1
    assert res["files_removed"] == 0
    assert shared.is_file()


def test_prune_media_preflight_bounds():
    parser = build_parser()
    args = parser.parse_args(["archive", "prune-media"])
    preflight.prepare_prune_media(args)
    assert args.keep_days == 3
    assert args.dry_run is False

    args_zero = parser.parse_args(
        ["archive", "prune-media", "--keep-days", "0", "--dry-run"]
    )
    preflight.prepare_prune_media(args_zero)
    assert args_zero.keep_days == 0
    assert args_zero.dry_run is True

    args_neg = parser.parse_args(["archive", "prune-media", "--keep-days", "-1"])
    with pytest.raises(PolicyError, match="non-negative"):
        preflight.prepare_prune_media(args_neg)

    from tgcli.registry import COMMANDS

    spec = COMMANDS["archive prune-media"]
    assert spec.gated(args) is True
    assert spec.gated(args_zero) is False
