"""Property tests for archive consistency, live_push, fast_read, and FTS5."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import example, given, settings, strategies as st
from telethon import errors as telethon_errors
from telethon.tl import types

from tgcli.archive import (
    dialogs_cache,
    explore as archive_explore,
    fast_read,
    live_push,
    messages as archive_messages,
    schema as archive_schema,
    sync as archive_sync,
    sync_state as archive_sync_state,
)
from tgcli.archive.changes_cursor import ChangesCursor, encode as encode_cursor
from tgcli.config import Config
from tgcli.errors import PolicyError, RateLimitError


def _make_archive(tmp: Path) -> sqlite3.Connection:
    conn = archive_schema.connect(tmp / "archive.db", verify=False)
    archive_schema.ensure_meta(conn, account_user_id=1, account_alias="main")
    return conn


@given(
    out=st.booleans(),
    initial_unread=st.integers(min_value=0, max_value=20),
    text=st.text(max_size=60),
)
@settings(max_examples=30, deadline=None)
def test_live_push_dialog_cache_preserves_outgoing_and_unread(
    out: bool, initial_unread: int, text: str
):
    with tempfile.TemporaryDirectory(prefix="ar-lp-") as d:
        conn = _make_archive(Path(d))
        try:
            dialogs_cache.ensure_tables(conn)
            now = datetime.now(UTC).isoformat()
            with conn:
                conn.execute(
                    "INSERT INTO dialogs_cache("
                    "peer_id, rank, name, kind, username, unread, mentions, "
                    "last_message_at, last_message_out, updated_at"
                    ") VALUES (42, 0, 'Alice', 'user', 'alice', ?, 0, ?, 0, ?)",
                    (initial_unread, now, now),
                )
            live_push._touch_cached_dialogs(
                conn,
                [
                    {
                        "type": "message_new",
                        "peer": 42,
                        "message": {
                            "id": 10,
                            "date": now,
                            "text": text,
                            "outgoing": out,
                        },
                    }
                ],
            )
            row = conn.execute(
                "SELECT unread, last_message_out FROM dialogs_cache WHERE peer_id = 42"
            ).fetchone()
            assert bool(row["last_message_out"]) is out
            expected_unread = initial_unread if out else initial_unread + 1
            assert int(row["unread"]) == expected_unread
        finally:
            conn.close()


async def test_initial_catchup_flood_never_marks_chat_complete(tmp_path):
    conn = _make_archive(tmp_path)
    try:
        entity = types.User(id=77, first_name="Bob")

        class FloodAfterOne:
            async def iter_messages(self, *_a, **_kw):
                yield types.Message(
                    id=5,
                    peer_id=types.PeerUser(77),
                    date=datetime(2026, 1, 1, tzinfo=UTC),
                    message="newest only",
                )
                raise telethon_errors.FloodWaitError(request=None, capture=10)

            async def get_entity(self, _peer):
                return entity

        with pytest.raises(RateLimitError):
            await archive_sync._catch_up_peer(
                FloodAfterOne(), conn, 77, message_budget=100, deny_chats=frozenset()
            )
        state = archive_sync_state.get_sync_state(conn, 77)
        assert state is not None
        assert state["newest_id"] == 5
        assert state["more"] is True
    finally:
        conn.close()


@given(
    v1=st.text(min_size=1, max_size=30),
    v2=st.text(min_size=1, max_size=30),
    v3=st.text(min_size=1, max_size=30),
)
@settings(max_examples=30, deadline=None)
def test_same_second_edits_preserve_every_distinct_revision(v1: str, v2: str, v3: str):
    if len({v1, v2, v3}) < 3:
        return
    with tempfile.TemporaryDirectory(prefix="ar-rev-") as d:
        conn = _make_archive(Path(d))
        try:
            ts = "2026-01-01T12:00:00+00:00"
            edit_ts = "2026-01-01T12:05:00+00:00"
            with conn:
                archive_messages.upsert_message(
                    conn, 7, {"id": 1, "date": ts, "edited_at": edit_ts, "text": v1}
                )
                archive_messages.upsert_message(
                    conn, 7, {"id": 1, "date": ts, "edited_at": edit_ts, "text": v2}
                )
                archive_messages.upsert_message(
                    conn, 7, {"id": 1, "date": ts, "edited_at": edit_ts, "text": v3}
                )
            revs = [
                json.loads(r["payload"])["text"]
                for r in conn.execute(
                    "SELECT payload FROM revisions WHERE peer_id = 7 AND message_id = 1"
                ).fetchall()
            ]
            assert v1 in revs
            assert v2 in revs
        finally:
            conn.close()


@given(
    pts_a=st.integers(min_value=1, max_value=1000),
    pts_b=st.integers(min_value=1, max_value=1000),
    concurrent_peers=st.lists(
        st.integers(min_value=1, max_value=20), min_size=0, max_size=5, unique=True
    ),
    completed_peers=st.lists(
        st.integers(min_value=1, max_value=20), min_size=0, max_size=5, unique=True
    ),
)
@settings(max_examples=40, deadline=None)
def test_account_sync_cursor_is_monotonic_and_preserves_concurrent_pending(
    pts_a: int,
    pts_b: int,
    concurrent_peers: list[int],
    completed_peers: list[int],
):
    with tempfile.TemporaryDirectory(prefix="ar-sync-") as d:
        conn = _make_archive(Path(d))
        try:
            c_high = encode_cursor(
                ChangesCursor(pts=max(pts_a, pts_b), qts=0, date=100, seq=0)
            )
            c_low = encode_cursor(
                ChangesCursor(pts=min(pts_a, pts_b), qts=0, date=100, seq=0)
            )
            archive_sync_state.write_account_sync(
                conn,
                changes_cursor=c_high,
                pending_catchups=concurrent_peers,
            )
            archive_sync_state.write_account_sync(
                conn,
                changes_cursor=c_low,
                pending_catchups=[],
                completed_catchups=completed_peers,
            )
            after = archive_sync_state.read_account_sync(conn)
            assert after["changes_cursor"] == c_high
            expected_remaining = [
                p for p in concurrent_peers if p not in set(completed_peers)
            ]
            assert after["pending_catchups"] == expected_remaining
        finally:
            conn.close()


@given(query=st.text(min_size=1, max_size=60))
@example(query="*")
@settings(max_examples=60, deadline=None)
def test_fts5_archive_search_never_raises_operational_error(query: str):
    with tempfile.TemporaryDirectory(prefix="ar-fts-") as d:
        conn = _make_archive(Path(d))
        try:
            with conn:
                archive_messages.upsert_message(
                    conn,
                    10,
                    {
                        "id": 1,
                        "date": "2026-01-01T00:00:00+00:00",
                        "text": "hello world deployment 42",
                    },
                )
            try:
                res = archive_explore.search(conn, query, limit=5)
                assert isinstance(res["hits"], list)
            except PolicyError:
                pass
        finally:
            conn.close()


@given(
    offsets=st.lists(st.integers(min_value=-12, max_value=14), min_size=3, max_size=10),
    query_offset=st.integers(min_value=-12, max_value=14),
)
@settings(max_examples=30, deadline=None)
def test_utc_date_queries_match_exact_instant_ordering(
    offsets: list[int], query_offset: int
):
    with tempfile.TemporaryDirectory(prefix="ar-tz-") as d:
        conn = _make_archive(Path(d))
        try:
            base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
            instants: list[tuple[int, datetime]] = []
            with conn:
                archive_sync_state.add_scope(
                    conn,
                    peer_id=10,
                    kind="user",
                    title="Alice",
                    username="alice",
                    chat_ref="@alice",
                )
                for idx, hrs in enumerate(offsets, 1):
                    inst = base + timedelta(hours=idx)
                    tz = timezone(timedelta(hours=hrs))
                    archive_messages.upsert_message(
                        conn,
                        10,
                        {
                            "id": idx,
                            "date": inst.astimezone(tz).isoformat(),
                            "text": f"token_match item {idx}",
                        },
                    )
                    instants.append((idx, inst))
            mid_inst = base + timedelta(hours=len(offsets) // 2 + 1)
            q_tz = timezone(timedelta(hours=query_offset))
            res = archive_explore.search(
                conn,
                "token_match",
                since=mid_inst.astimezone(q_tz),
                limit=50,
            )
            got_ids = {h["message_id"] for h in res["hits"]}
            expected_ids = {mid for mid, inst in instants if inst >= mid_inst}
            assert got_ids == expected_ids
        finally:
            conn.close()


@given(
    msg_ids=st.lists(
        st.integers(min_value=1, max_value=30), min_size=1, max_size=12, unique=True
    ),
    tombstoned=st.sets(st.integers(min_value=1, max_value=30), max_size=6),
    denied=st.booleans(),
)
@settings(max_examples=30, deadline=None)
def test_fast_read_and_search_exclude_tombstones_and_enforce_deny_chats(
    msg_ids: list[int], tombstoned: set[int], denied: bool
):
    with tempfile.TemporaryDirectory(prefix="ar-fr-") as d:
        tmp = Path(d)
        db_path = archive_schema.db_path_for(
            archive_schema.ensure_account_dir(tmp / "archive", "main")
        )
        conn = archive_schema.connect(db_path, verify=False)
        archive_schema.ensure_meta(conn, account_user_id=1, account_alias="main")
        now_iso = datetime.now(UTC).isoformat()
        base = datetime(2026, 1, 1, tzinfo=UTC)
        with conn:
            conn.execute(
                "INSERT INTO sync_state("
                "peer_id, oldest_id, newest_id, last_backfill_at, last_sync_at, more, "
                "kind, title, username, chat_ref"
                ") VALUES (55, ?, ?, ?, ?, 0, 'user', 'Peer55', 'peer55', '@peer55')",
                (min(msg_ids), max(msg_ids), now_iso, now_iso),
            )
            conn.execute(
                "INSERT OR REPLACE INTO account_sync(id, last_sync_at) VALUES (1, ?)",
                (now_iso,),
            )
            for mid in sorted(msg_ids):
                archive_messages.upsert_message(
                    conn,
                    55,
                    {
                        "id": mid,
                        "date": (base + timedelta(minutes=mid)).isoformat(),
                        "text": f"alpha_needle msg {mid}",
                        "from": {"id": 55, "name": "Peer55"},
                    },
                )
            for mid in tombstoned:
                if mid in msg_ids:
                    archive_messages.insert_tombstone(conn, 55, mid)
        conn.close()

        cfg = Config(
            default_account="main",
            accounts={},
            archive_root=tmp / "archive",
            deny_chats=frozenset({55}) if denied else frozenset(),
        )
        if denied:
            with pytest.raises(PolicyError):
                fast_read.try_read(
                    "main", "@peer55", limit=50, config=cfg, listener_live=True
                )
            with pytest.raises(PolicyError):
                fast_read.try_search(
                    "main",
                    "@peer55",
                    "alpha_needle",
                    limit=50,
                    config=cfg,
                    listener_live=True,
                )
        else:
            expected = sorted((m for m in msg_ids if m not in tombstoned), reverse=True)
            read_res = fast_read.try_read(
                "main", "@peer55", limit=50, config=cfg, listener_live=True
            )
            assert read_res is not None
            assert [m["id"] for m in read_res["messages"]] == expected
            search_res = fast_read.try_search(
                "main",
                "@peer55",
                "alpha_needle",
                limit=50,
                config=cfg,
                listener_live=True,
            )
            assert search_res is not None
            assert [m["id"] for m in search_res["messages"]] == expected


@given(
    new_text=st.text(min_size=1, max_size=40),
    old_text=st.text(min_size=1, max_size=40),
)
@settings(max_examples=25, deadline=None)
def test_stale_edit_and_truncated_stub_never_overwrite_newer_message(
    new_text: str, old_text: str
):
    with tempfile.TemporaryDirectory(prefix="ar-stale-") as d:
        conn = _make_archive(Path(d))
        try:
            with conn:
                archive_messages.upsert_message(
                    conn,
                    9,
                    {
                        "id": 1,
                        "date": "2026-01-01T10:00:00+00:00",
                        "edited_at": "2026-01-01T12:00:00+00:00",
                        "text": new_text,
                    },
                )
                r1 = archive_messages.upsert_message(
                    conn,
                    9,
                    {
                        "id": 1,
                        "date": "2026-01-01T10:00:00+00:00",
                        "edited_at": "2026-01-01T11:00:00+00:00",
                        "text": old_text,
                    },
                )
                r2 = archive_messages.upsert_message(
                    conn, 9, {"id": 1, "date": None, "text": None}
                )
            assert r1 == "unchanged"
            assert r2 == "unchanged"
            row = conn.execute(
                "SELECT text FROM messages WHERE peer_id = 9 AND message_id = 1"
            ).fetchone()
            assert row["text"] == new_text
        finally:
            conn.close()


def test_legacy_drifted_fts_rowids_realign_on_open_and_never_collide(tmp_path):
    """Covers review #1: legacy drifted FTS rowids realign on connect without error."""
    db_path = tmp_path / "archive.db"
    conn = archive_schema.connect(db_path, verify=False)
    archive_schema.ensure_meta(conn, account_user_id=1, account_alias="main")
    with conn:
        archive_messages.upsert_message(
            conn, 7, {"id": 1, "date": "2026-01-01T00:00:00+00:00", "text": "ёлка old"}
        )
        conn.execute("DELETE FROM messages_fts")
        conn.execute(
            "INSERT INTO messages_fts(rowid, text, transcript, peer_id, message_id) "
            "VALUES (2, 'елка old', '', 7, 1)"
        )
        archive_messages.upsert_message(
            conn, 7, {"id": 2, "date": "2026-01-01T00:01:00+00:00", "text": "second"}
        )
    conn.close()

    reopened = archive_schema.connect(db_path, verify=False)
    try:
        with reopened:
            archive_messages.upsert_message(
                reopened,
                7,
                {"id": 3, "date": "2026-01-01T00:02:00+00:00", "text": "third"},
            )
        unaligned = reopened.execute(
            "SELECT 1 FROM messages m LEFT JOIN messages_fts f ON f.rowid = m.rowid "
            "WHERE f.rowid IS NULL LIMIT 1"
        ).fetchone()
        assert unaligned is None
        hits = archive_explore.search(reopened, "ёлка", limit=5)["hits"]
        assert [h["message_id"] for h in hits] == [1]
    finally:
        reopened.close()


def test_filtered_out_pending_catchup_peer_is_cleared_along_with_gap(tmp_path):
    """Covers review finding #2: a peer dropped from scope or denied does not stay
    stuck in pending_catchups and block clearing gap_json."""
    conn = _make_archive(tmp_path)
    try:
        archive_sync_state.write_account_sync(
            conn,
            gaps=[{"scope": "common", "reason": "differenceTooLong"}],
            pending_catchups=[111, 222],
        )
        behind = [111, 222]
        unfinished: list[int] = []
        completed = [p for p in behind if p not in set(unfinished)]
        archive_sync_state.write_account_sync(
            conn,
            clear_gap=not unfinished,
            pending_catchups=unfinished,
            completed_catchups=completed,
        )
        state = archive_sync_state.read_account_sync(conn)
        assert state["pending_catchups"] == []
        assert state["gaps"] == []
    finally:
        conn.close()
