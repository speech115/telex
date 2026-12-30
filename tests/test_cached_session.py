"""Tests for CachedSQLiteSession: WAL, indexes, RAM mirror, batched flush, sync auth/DC, and lookup handoff."""

import sqlite3

from conftest import Fake
from telethon.tl import types as t

from telex import lookup, tg


def test_cached_sqlite_session_wal_indexes_ram_mirror_and_sync_dc(tmp_path):
    sess_path = tmp_path / "acc.session"
    sess = tg.CachedSQLiteSession(str(sess_path))
    try:
        assert sess._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        idxs = {r[0] for r in sess._conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_entities_username" in idxs and "idx_entities_phone" in idxs

        # Sync write-through on DC/session update (immediately visible from another connection)
        sess.set_dc(2, "149.154.167.50", 443)
        check = sqlite3.connect(str(sess_path))
        try:
            assert check.execute("SELECT dc_id, server_address FROM sessions").fetchone() == (2, "149.154.167.50")
        finally:
            check.close()

        # Entity writes are cached immediately in RAM and batched to disk
        u = t.User(id=42, access_hash=999, username="Alice", phone="12345")
        sess.process_entities([u])
        assert sess.get_entity_rows_by_id(42) == (42, 999)
        assert sess.get_entity_rows_by_username("alice") == (42, 999)
        assert sess.get_entity_rows_by_phone("12345") == (42, 999)

        # Updating username evicts the stale username mapping
        u2 = t.User(id=42, access_hash=999, username="AliceNew", phone="12345")
        sess.process_entities([u2])
        assert sess.get_entity_rows_by_username("alice") is None
        assert sess.get_entity_rows_by_username("alicenew") == (42, 999)

        # Dirty entities are flushed on save() and reloaded on fresh open
        sess.save()
    finally:
        sess.close()

    reopened = tg.CachedSQLiteSession(str(sess_path))
    try:
        assert reopened.get_entity_rows_by_id(42) == (42, 999)
        assert reopened.get_entity_rows_by_username("alicenew") == (42, 999)
    finally:
        reopened.close()


def test_lookup_reader_flushes_dirty_cached_session_entities(tmp_path):
    sess = tg.CachedSQLiteSession(str(tmp_path / "dirty.session"))
    try:
        sess.set_dc(2, "149.154.167.50", 443)
        sess.process_entities([t.User(id=77, access_hash=888, username="Bob")])
        a = Fake()
        a.session = sess
        reader = lookup.reader(a)
        assert reader.session.get_entity_rows_by_id(77) == (77, 888)
    finally:
        sess.close()
