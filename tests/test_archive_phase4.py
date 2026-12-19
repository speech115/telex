"""Archive Phase 4 store and transcription-boundary tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from telex.archive import (
    explore as explore_module,
    media as media_module,
    store,
    transcribe as transcribe_module,
)
from telex.errors import PolicyError


def _payload(message_id: int, text: str, *, media_kind: str = "voice") -> dict:
    return {
        "id": message_id,
        "date": f"2026-01-{message_id:02d}T00:00:00+00:00",
        "from": {"id": 7},
        "text": text,
        "media": "MessageMediaDocument",
        "media_info": {"mime": "audio/ogg", "size": 10},
        "media_kind": media_kind,
    }


def _connection(tmp_path):
    conn = store.connect(tmp_path / "archive.db")
    store.ensure_meta(conn, account_user_id=42, account_alias="main")
    return conn


def test_message_edit_rebuild_preserves_transcript_in_fts(tmp_path):
    conn = _connection(tmp_path)
    try:
        assert store.upsert_message(conn, 7, _payload(1, "caption")) == "inserted"
        media_module.set_media_path(
            conn,
            7,
            1,
            path="media/7/1.ogg",
            media_kind="voice",
        )
        store.record_transcript_success(
            conn,
            7,
            1,
            text="русский transcript",
            model="fluidaudio-parakeet-v3",
            model_version="v3",
        )

        edited = _payload(1, "edited caption")
        assert store.upsert_message(conn, 7, edited) == "updated"
        rows = conn.execute(
            "SELECT text, transcript FROM messages_fts WHERE messages_fts MATCH ?",
            (store.fold_yo("русский"),),
        ).fetchall()
        assert [(row["text"], row["transcript"]) for row in rows] == [
            ("edited caption", "русский transcript")
        ]
        assert store.transcript_row(conn, 7, 1)["text"] == "русский transcript"
    finally:
        conn.close()


def test_media_relative_path_uses_controlled_suffixes():
    assert media_module.media_relative_path(7, 9, media_kind="voice") == "media/7/9.ogg"
    assert (
        media_module.media_relative_path(7, 9, media_kind="video_note")
        == "media/7/9.mp4"
    )
    assert media_module.media_relative_path(
        7, 9, media_kind="audio", mime="audio/mp4"
    ) == ("media/7/9.m4a")


def test_transcribe_queue_stores_parakeet_text_and_metadata(tmp_path, monkeypatch):
    conn = _connection(tmp_path)
    media_dir = tmp_path / "account" / "media" / "7"
    media_dir.mkdir(parents=True)
    media_path = media_dir / "1.ogg"
    media_path.write_bytes(b"voice")
    try:
        store.upsert_message(conn, 7, _payload(1, "caption"))
        media_module.set_media_path(
            conn, 7, 1, path="media/7/1.ogg", media_kind="voice"
        )
        conn.commit()

        monkeypatch.setattr(
            transcribe_module.shutil, "which", lambda _: "/bin/transcribe"
        )

        def fake_run(argv, **_kwargs):
            output_dir = Path(argv[argv.index("--out") + 1])
            (output_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "engine": "fluidaudio-parakeet-v3",
                        "asr_model": "v3",
                    }
                )
            )
            (output_dir / "transcript.json").write_text(
                json.dumps(
                    {
                        "turns": [
                            {"text": "первая реплика"},
                            {"text": "вторая реплика"},
                        ]
                    }
                )
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(transcribe_module.subprocess, "run", fake_run)
        result = transcribe_module.run_queue(
            conn,
            tmp_path / "account",
            limit=20,
            max_attempts=3,
        )
        assert result["transcribed"] == 1
        row = store.transcript_row(conn, 7, 1)
        assert row["status"] == "done"
        assert row["text"] == "первая реплика\nвторая реплика"
        assert row["model"] == "fluidaudio-parakeet-v3"
        assert row["model_version"] == "v3"
        hits = conn.execute(
            "SELECT peer_id, message_id FROM messages_fts WHERE messages_fts MATCH ?",
            (store.fold_yo("вторая"),),
        ).fetchall()
        assert [(row["peer_id"], row["message_id"]) for row in hits] == [(7, 1)]
        result = explore_module.search(conn, "вторая")
        assert result["hits"][0]["transcript"] == "первая реплика\nвторая реплика"
        assert result["hits"][0]["transcript_status"] == "done"
    finally:
        conn.close()


def test_transcribe_stops_between_rows_at_the_wall_clock_cap(tmp_path, monkeypatch):
    conn = _connection(tmp_path)
    media_dir = tmp_path / "account" / "media" / "7"
    media_dir.mkdir(parents=True)
    try:
        for message_id in (1, 2, 3):
            (media_dir / f"{message_id}.ogg").write_bytes(b"voice")
            store.upsert_message(conn, 7, _payload(message_id, "caption"))
            media_module.set_media_path(
                conn,
                7,
                message_id,
                path=f"media/7/{message_id}.ogg",
                media_kind="voice",
            )
        conn.commit()
        monkeypatch.setattr(
            transcribe_module.shutil, "which", lambda _: "/bin/transcribe"
        )
        runs = []

        def fake_run(argv, **_kwargs):
            runs.append(argv)
            output_dir = Path(argv[argv.index("--out") + 1])
            (output_dir / "manifest.json").write_text('{"engine": "parakeet-v3"}')
            (output_dir / "transcript.json").write_text('{"turns": [{"text": "t"}]}')
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(transcribe_module.subprocess, "run", fake_run)
        result = transcribe_module.run_queue(
            conn,
            tmp_path / "account",
            limit=20,
            max_attempts=3,
            should_stop=lambda: len(runs) >= 1,
        )
        assert len(runs) == transcribe_module.TRANSCRIBE_WORKERS
        assert result["transcribed"] == transcribe_module.TRANSCRIBE_WORKERS
        assert result["remaining"] is True
        assert result["stop_reason"] == "wall_clock_cap"
    finally:
        conn.close()


def test_transcribe_runs_ready_files_concurrently(tmp_path, monkeypatch):
    import threading
    import time

    conn = _connection(tmp_path)
    media_dir = tmp_path / "account" / "media" / "7"
    media_dir.mkdir(parents=True)
    try:
        for message_id in (1, 2, 3, 4):
            (media_dir / f"{message_id}.ogg").write_bytes(b"voice")
            store.upsert_message(conn, 7, _payload(message_id, "caption"))
            media_module.set_media_path(
                conn,
                7,
                message_id,
                path=f"media/7/{message_id}.ogg",
                media_kind="voice",
            )
        conn.commit()
        monkeypatch.setattr(
            transcribe_module.shutil, "which", lambda _: "/bin/transcribe"
        )
        lock = threading.Lock()
        active = 0
        peak = 0

        def fake_run(argv, **_kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            output_dir = Path(argv[argv.index("--out") + 1])
            (output_dir / "manifest.json").write_text('{"engine": "parakeet-v3"}')
            (output_dir / "transcript.json").write_text('{"turns": [{"text": "ok"}]}')
            with lock:
                active -= 1
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(transcribe_module.subprocess, "run", fake_run)
        result = transcribe_module.run_queue(
            conn, tmp_path / "account", limit=20, max_attempts=3
        )
        assert result["transcribed"] == 4
        assert peak > 1
    finally:
        conn.close()


@pytest.mark.parametrize("version", [1, 11, store.SCHEMA_VERSION + 1])
def test_a_store_at_another_schema_version_is_refused(tmp_path, version):
    """Only the current schema opens; the migrations to it are gone."""
    path = tmp_path / "archive.db"
    store.connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version={version}")
    raw.commit()
    raw.close()

    with pytest.raises(PolicyError, match="unsupported schema version"):
        store.connect(path)


def test_archive_connect_issues_busy_timeout_pragma(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    statements: list[str] = []

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr("telex.archive.schema.sqlite3.connect", traced_connect)
    conn = store.connect(tmp_path / "archive.db")
    conn.close()

    assert f"PRAGMA busy_timeout = {store.BUSY_TIMEOUT_MS}" in statements


def test_peers_resolve_prefers_explicit_scope_over_sync_state(tmp_path):
    from telex.archive import peers as peers_mod, search as search_mod

    conn = store.connect(tmp_path / "archive.db")
    try:
        store.ensure_meta(conn, account_user_id=1, account_alias="t")
        store.add_scope(
            conn,
            peer_id=10,
            kind="user",
            title="Scope Title",
            username="scoped",
            chat_ref="@scoped",
        )
        store.upsert_sync_state(
            conn,
            10,
            oldest_id=1,
            newest_id=1,
            more=False,
            kind="user",
            title="Sync Title",
            username="syncu",
            chat_ref="@syncu",
        )
        store.upsert_sync_state(
            conn,
            20,
            oldest_id=1,
            newest_id=1,
            more=False,
            kind="user",
            title="Only Sync",
            username="onlysync",
            chat_ref="@onlysync",
        )

        assert peers_mod.resolve(conn, 10) == {
            "chat_ref": "@scoped",
            "title": "Scope Title",
            "username": "scoped",
            "kind": "user",
        }
        assert peers_mod.resolve(conn, 20)["username"] == "onlysync"
        assert peers_mod.resolve(conn, 99) == {
            "chat_ref": "99",
            "title": None,
            "username": None,
            "kind": None,
        }
        assert search_mod.resolve_peer_id(conn, "@scoped") == 10
        assert search_mod.resolve_peer_id(conn, "@onlysync") == 20
        assert "COALESCE(s.chat_ref, ss.chat_ref)" in peers_mod.IDENTITY_SELECT
        assert "LEFT JOIN scope" in peers_mod.IDENTITY_JOINS
        assert "LEFT JOIN sync_state" in peers_mod.IDENTITY_JOINS
    finally:
        conn.close()


def test_explore_search_rowid_join_date_rank_and_drifted_fts_fallback(tmp_path):
    from telex.archive import explore

    conn = _connection(tmp_path)
    try:
        rows = [
            {
                "id": 1,
                "date": "2026-01-01T10:00:00+00:00",
                "text": "alpha budget note",
                "from": {"id": 11, "username": "Alice", "name": "Alice Smith"},
            },
            {
                "id": 2,
                "date": "2026-01-02T10:00:00+00:00",
                "text": "alpha voice note",
                "media_kind": "voice",
                "from": {"id": 12, "username": "bob_x", "name": 'Bob "Q"'},
            },
            {
                "id": 3,
                "date": "2026-01-03T10:00:00+00:00",
                "text": "alpha cyrillic note",
                "from": {"id": 13, "username": "ivan", "name": "Иван Петров"},
            },
            {
                "id": 4,
                "date": "2026-01-04T10:00:00+00:00",
                "text": "alpha unicode fold",
                "from": {"id": 14, "username": "street", "name": "Straße"},
            },
        ]
        for row in rows:
            store.upsert_message(conn, 10, row)
        conn.commit()

        by_rel = explore.search(conn, "alpha", sort="relevance", limit=10)["hits"]
        by_date = explore.search(conn, "alpha", sort="date", limit=10)["hits"]
        assert [h["message_id"] for h in by_date] == [4, 3, 2, 1]
        ranks_by_id = {h["message_id"]: h["rank"] for h in by_rel}
        assert {h["message_id"]: h["rank"] for h in by_date} == ranks_by_id

        assert [
            h["message_id"]
            for h in explore.search(conn, "alpha", kind="text", limit=10)["hits"]
        ] == [4, 3, 1]
        assert [
            h["message_id"]
            for h in explore.search(conn, "alpha", kind="voice", limit=10)["hits"]
        ] == [2]
        assert [
            h["message_id"]
            for h in explore.search(conn, "alpha", from_user="@ALICE", limit=10)["hits"]
        ] == [1]
        assert [
            h["message_id"]
            for h in explore.search(conn, "alpha", from_user='Bob "Q"', limit=10)[
                "hits"
            ]
        ] == [2]
        assert [
            h["message_id"]
            for h in explore.search(conn, "alpha", from_user="иван петров", limit=10)[
                "hits"
            ]
        ] == [3]
        assert [
            h["message_id"]
            for h in explore.search(conn, "alpha", from_user="STRASSE", limit=10)[
                "hits"
            ]
        ] == [4]

        conn.execute("DROP TABLE fts_meta")
        conn.execute(
            "DELETE FROM messages_fts WHERE peer_id = 10 AND message_id IN (1, 2)"
        )
        conn.execute(
            "INSERT INTO messages_fts(rowid, text, transcript, peer_id, message_id) "
            "VALUES (2, 'alpha budget note', '', 10, 1), "
            "(1, 'alpha voice note', '', 10, 2)"
        )
        conn.commit()
        swapped = explore.search(conn, "budget", limit=10)["hits"]
        assert [h["message_id"] for h in swapped] == [1]
        assert swapped[0]["text"] == "alpha budget note"
    finally:
        conn.close()

    from telex.archive import schema as schema_mod

    reopened = store.connect(tmp_path / "archive.db", verify=True)
    try:
        assert schema_mod.fts_rowid_aligned(reopened) is True
        repaired = explore.search(reopened, "budget", limit=10)["hits"]
        assert [h["message_id"] for h in repaired] == [1]
        assert repaired[0]["text"] == "alpha budget note"

        reopened.execute(
            "DELETE FROM messages_fts WHERE peer_id = 10 AND message_id IN (1, 2)"
        )
        reopened.execute(
            "INSERT INTO messages_fts(rowid, text, transcript, peer_id, message_id) "
            "VALUES (2, 'alpha budget note', '', 10, 1), "
            "(1, 'alpha voice note', '', 10, 2)"
        )
        reopened.commit()
    finally:
        reopened.close()

    repaired_stale = store.connect(tmp_path / "archive.db", verify=True)
    try:
        assert schema_mod.fts_rowid_aligned(repaired_stale) is True
        hits = explore.search(repaired_stale, "budget", limit=10)["hits"]
        assert [h["message_id"] for h in hits] == [1]

        repaired_stale.execute(
            "INSERT INTO messages_fts(rowid, text, transcript, peer_id, message_id) "
            "VALUES (5, 'occupied', '', 10, 999)"
        )
        store.upsert_message(
            repaired_stale,
            10,
            {
                "id": 5,
                "date": "2026-01-05T10:00:00+00:00",
                "text": "alpha collision note",
            },
        )
        repaired_stale.commit()
        assert schema_mod.fts_rowid_aligned(repaired_stale) is False
        collided = explore.search(repaired_stale, "collision", limit=10)["hits"]
        assert [h["message_id"] for h in collided] == [5]
    finally:
        repaired_stale.close()
