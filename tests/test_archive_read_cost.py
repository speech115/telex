"""Offline archive reads do not scan the whole store; damage is still refused."""

from __future__ import annotations

import json
import sqlite3

import pytest

from tests.conftest import make_session_fake
from tests.fakes.archive import (
    archive_client,
    block_telegram_session,
    seed_search_corpus,
)
from tgcli.archive import schema
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd

READS = [
    ["--json", "archive", "search", "елка"],
    ["--json", "archive", "read", "7"],
    ["--json", "archive", "status"],
    ["--json", "archive", "list"],
]


@pytest.fixture
def full_scans(monkeypatch):
    seen = []
    original = schema.integrity_report

    def counted(conn):
        seen.append(True)
        return original(conn)

    monkeypatch.setattr(schema, "integrity_report", counted)
    return seen


@pytest.mark.parametrize("argv", READS)
def test_an_offline_read_does_not_scan_the_whole_store(
    archive_config_env, monkeypatch, capsys, full_scans, argv
):
    seed_search_corpus(monkeypatch)
    block_telegram_session(monkeypatch)
    full_scans.clear()

    assert main(argv) == 0

    assert full_scans == []


def test_a_writer_still_checks_the_whole_store(
    archive_config_env, monkeypatch, capsys, full_scans
):
    seed_search_corpus(monkeypatch)
    full_scans.clear()
    make_session_fake(monkeypatch, archive_client())

    main(["--json", "archive", "add", "@news"])

    assert full_scans, "a writer opened the store without the integrity check"


def _damage(path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    data = bytearray(path.read_bytes())
    page = 4096
    for offset in range(page, len(data), page):
        data[offset : offset + 64] = b"\xff" * 64
    path.write_bytes(bytes(data))


@pytest.mark.parametrize("argv", READS)
def test_a_damaged_store_is_refused_by_a_read(
    archive_config_env, monkeypatch, capsys, argv
):
    seed_search_corpus(monkeypatch)
    block_telegram_session(monkeypatch)
    _damage(archive_cmd.db_path("main"))
    capsys.readouterr()

    assert main(argv) == 2

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "BLOCKED"
    assert "corrupted" in error["message"]


def test_archive_sync_and_transcribe_skip_full_integrity_scan(
    archive_config_env, monkeypatch, capsys, full_scans
):
    from datetime import UTC, datetime

    from telethon.tl import functions, types

    from tests.conftest import FakeClient

    seed_search_corpus(monkeypatch)
    full_scans.clear()

    class SyncNoopClient(FakeClient):
        async def __call__(self, request):
            if isinstance(request, functions.updates.GetStateRequest):
                return types.updates.State(
                    pts=1,
                    qts=0,
                    date=datetime(2026, 1, 1, tzinfo=UTC),
                    seq=0,
                    unread_count=0,
                )
            if isinstance(request, functions.updates.GetDifferenceRequest):
                return types.updates.DifferenceEmpty(
                    date=datetime(2026, 1, 1, tzinfo=UTC), seq=0
                )
            return await super().__call__(request)

    client = SyncNoopClient(me=archive_client()._me)
    make_session_fake(monkeypatch, client)

    assert main(["--json", "archive", "sync"]) == 0
    assert main(["--json", "archive", "transcribe"]) == 0
    assert full_scans == []


def test_archive_connect_creates_secondary_indexes(tmp_path):
    path = tmp_path / "archive.db"
    wanted = {
        "idx_messages_message_id",
        "idx_messages_date",
        "idx_messages_peer_date",
        "idx_transcripts_media_queue",
        "idx_transcripts_status",
    }
    for drop_first in (True, False):
        conn = schema.connect(path)
        try:
            q = "SELECT name FROM sqlite_master WHERE type = 'index'"
            assert wanted <= {row[0] for row in conn.execute(q)}
            assert schema.schema_version(conn) == schema.SCHEMA_VERSION
            if drop_first:
                conn.execute("DROP INDEX idx_messages_peer_date")
                conn.commit()
        finally:
            conn.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"since": "2026-01-01T00:00:00+00:00", "until": "2026-01-05T00:00:00+00:00"},
        {"around_date": "2026-01-03T00:00:00+00:00"},
    ],
    ids=["default", "ranged", "around-date"],
)
def test_archive_read_uses_peer_date_index_without_temp_btree(tmp_path, kwargs):
    from datetime import datetime

    from tgcli.archive import explore, store

    conn = schema.connect(tmp_path / "archive.db")
    try:
        with conn:
            store.ensure_meta(conn, account_user_id=42, account_alias="main")
            store.upsert_sync_state(
                conn, 7, oldest_id=1, newest_id=1, more=False, chat_ref="7"
            )
            store.upsert_message(
                conn, 7, {"id": 1, "date": "2026-01-02T00:00:00+00:00", "text": "hi"}
            )
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        explore.read(
            conn,
            "7",
            limit=10,
            **{k: datetime.fromisoformat(v) for k, v in kwargs.items()},
        )
        conn.set_trace_callback(None)
        queries = [q for q in traced if "FROM messages AS m" in q]
        assert queries
        for query in queries:
            plan = "\n".join(
                r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN {query}")
            )
            assert "idx_messages_peer_date" in plan
            assert "USE TEMP B-TREE FOR ORDER BY" not in plan
    finally:
        conn.close()
