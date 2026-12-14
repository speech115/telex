"""Archive media paths and bounded acquisition retry state."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tgcli.archive import store as store_mod, transcripts as transcripts_mod

MAX_MEDIA_ATTEMPTS = 3
MEDIA_DIR_NAME = "media"


def media_relative_path(
    peer_id: int, message_id: int, *, media_kind: str, mime: str | None = None
) -> str:
    suffix = ".bin"
    if media_kind == "voice":
        suffix = ".ogg"
    elif media_kind == "video_note":
        suffix = ".mp4"
    elif mime:
        suffix = {
            "audio/mpeg": ".mp3",
            "audio/mp4": ".m4a",
            "video/mp4": ".mp4",
        }.get(mime, suffix)
    return f"{MEDIA_DIR_NAME}/{peer_id}/{message_id}{suffix}"


def set_media_path(
    conn,
    peer_id: int,
    message_id: int,
    *,
    path: str,
    media_kind: str,
) -> None:
    """Publish a media path and close its acquisition failure episode."""
    store_mod.ensure_transcript_queue(conn, peer_id, message_id, media_kind=media_kind)
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "UPDATE transcripts SET media_path = ?, media_kind = ?, "
        "media_attempts = 0, media_status = 'done', last_error = CASE "
        "WHEN status = 'no_transcript' THEN last_error END, updated_at = ? "
        "WHERE peer_id = ? AND message_id = ?",
        (path, media_kind, now, peer_id, message_id),
    )
    transcripts_mod.refresh_fts_row(conn, peer_id, message_id)


def record_media_failure(conn, peer_id: int, message_id: int, *, error: str) -> None:
    """Count one acquisition failure and stop retrying after the hard cap.

    At the cap an untranscribed row becomes ``no_transcript`` too: without
    media the transcribe queue can never take it.
    """
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "UPDATE transcripts SET media_path = NULL, "
        "media_attempts = media_attempts + 1, "
        "media_status = CASE WHEN media_attempts + 1 >= ? "
        "THEN 'no_media' ELSE 'retryable' END, "
        "status = CASE WHEN media_attempts + 1 >= ? "
        "AND status IN ('pending', 'retryable') "
        "THEN 'no_transcript' ELSE status END, "
        "last_error = ?, updated_at = ? "
        "WHERE peer_id = ? AND message_id = ?",
        (MAX_MEDIA_ATTEMPTS, MAX_MEDIA_ATTEMPTS, error, now, peer_id, message_id),
    )
    transcripts_mod.refresh_fts_row(conn, peer_id, message_id)


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def _safe_media_target(account_dir: Path, raw_media_path: str) -> Path | None:
    if not raw_media_path or "\x00" in raw_media_path:
        return None
    rel = Path(raw_media_path)
    if rel.is_absolute():
        return None
    media_root = (account_dir / MEDIA_DIR_NAME).resolve()
    candidate = account_dir / rel
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        return None
    if not resolved.is_relative_to(media_root) or resolved == media_root:
        return None
    return resolved


def _prune_empty_dirs(media_root: Path) -> int:
    removed = 0
    if not media_root.is_dir():
        return 0
    for dp, _dns, _fns in os.walk(media_root, topdown=False):
        p = Path(dp)
        if p == media_root:
            continue
        try:
            if not any(p.iterdir()):
                p.rmdir()
                removed += 1
        except OSError:
            pass
    return removed


def prune_transcribed_media(
    conn,
    account_dir: Path,
    *,
    keep_days: int = 3,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """Clear `media_path` and unlink disk files for already-transcribed items.

    Sets `media_path = NULL` while preserving `media_status = 'done'` inside
    the DB transaction *before* unlinking files so `archive sync`'s
    `_media_candidates` never treats pruned files as vanished and never
    re-downloads them from Telegram.
    """
    ref_now = now if now is not None else datetime.now(UTC)
    cutoff = ref_now - timedelta(days=max(0, keep_days))
    stats: dict = {
        "dry_run": dry_run,
        "keep_days": keep_days,
        "candidates": 0,
        "db_cleared": 0,
        "files_removed": 0,
        "files_missing": 0,
        "bytes_freed": 0,
        "dirs_removed": 0,
        "skipped_unsafe": 0,
        "warnings": [],
    }

    if not dry_run:
        with conn:
            rows = conn.execute(
                "SELECT peer_id, message_id, updated_at, media_path "
                "FROM transcripts "
                "WHERE status = 'done' "
                "AND media_status = 'done' "
                "AND media_path IS NOT NULL AND media_path <> '' "
                "AND length(trim(coalesce(text, ''))) > 0"
            ).fetchall()
            to_clear: list[tuple[int, int]] = []
            to_unlink: list[Path] = []
            for row in rows:
                ts = _parse_iso(row["updated_at"])
                if ts is None or ts > cutoff:
                    continue
                target = _safe_media_target(account_dir, str(row["media_path"]))
                if target is None:
                    stats["skipped_unsafe"] += 1
                    continue
                stats["candidates"] += 1
                to_clear.append((int(row["peer_id"]), int(row["message_id"])))
                to_unlink.append(target)

            cleared_count = 0
            if to_clear:
                cur = conn.executemany(
                    "UPDATE transcripts SET media_path = NULL "
                    "WHERE peer_id = ? AND message_id = ? "
                    "AND status = 'done' AND media_status = 'done' "
                    "AND media_path IS NOT NULL AND media_path <> ''",
                    to_clear,
                )
                cleared_count = cur.rowcount if cur.rowcount >= 0 else len(to_clear)
            raw_still_ref = [
                str(r["media_path"])
                for r in conn.execute(
                    "SELECT media_path FROM transcripts "
                    "WHERE media_path IS NOT NULL AND media_path <> ''"
                ).fetchall()
            ]
        stats["db_cleared"] = cleared_count
        still_referenced = {
            _safe_media_target(account_dir, raw_p) for raw_p in raw_still_ref
        }
        still_referenced.discard(None)
    else:
        rows = conn.execute(
            "SELECT peer_id, message_id, updated_at, media_path "
            "FROM transcripts "
            "WHERE status = 'done' "
            "AND media_status = 'done' "
            "AND media_path IS NOT NULL AND media_path <> '' "
            "AND length(trim(coalesce(text, ''))) > 0"
        ).fetchall()
        to_clear = []
        to_unlink = []
        for row in rows:
            ts = _parse_iso(row["updated_at"])
            if ts is None or ts > cutoff:
                continue
            target = _safe_media_target(account_dir, str(row["media_path"]))
            if target is None:
                stats["skipped_unsafe"] += 1
                continue
            stats["candidates"] += 1
            to_clear.append((int(row["peer_id"]), int(row["message_id"])))
            to_unlink.append(target)
        seen_inodes: set[tuple[int, int]] = set()
        for target in to_unlink:
            try:
                st = target.stat()
                key = (st.st_dev, st.st_ino)
                if key not in seen_inodes:
                    seen_inodes.add(key)
                    stats["bytes_freed"] += (
                        st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
                    )
                stats["files_removed"] += 1
            except FileNotFoundError:
                stats["files_missing"] += 1
            except OSError as exc:
                stats["warnings"].append(f"{target.name}: {exc}")
        stats["db_cleared"] = len(to_clear)
        return stats

    seen_inodes = set()
    for target in to_unlink:
        if target in still_referenced:
            continue
        try:
            st = target.stat()
            key = (st.st_dev, st.st_ino)
            sz = st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
            target.unlink()
            stats["files_removed"] += 1
            if key not in seen_inodes:
                seen_inodes.add(key)
                stats["bytes_freed"] += sz
        except FileNotFoundError:
            stats["files_missing"] += 1
        except OSError as exc:
            stats["warnings"].append(f"{target.name}: {exc}")

    stats["dirs_removed"] = _prune_empty_dirs(account_dir / MEDIA_DIR_NAME)
    return stats
