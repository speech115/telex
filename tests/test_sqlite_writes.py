"""Tests for SQLite partial index, O(1) messages_count triggers, FTS5 usermerge/tidy guard, and count_within."""

from telex import tg


async def test_tidy_compacts_small_segment_residue_without_spurious_checkpoint(tmp_path):
    log = tg.Log(tmp_path / "a.db")
    for i in range(1, 4):
        log.add([{"chat_id": 1, "id": i * 100 + n, "text": f"слово{n} часть{i}", "date": "2026-12-01T00:00:00+00:00"}
                 for n in range(25)])
    assert log.db.execute("SELECT count(DISTINCT segid) FROM word_index_idx").fetchone()[0] == 3
    carries = 0
    orig_carry = log._carry

    def count_carry():
        nonlocal carries
        carries += 1
        return orig_carry()

    log._carry = count_carry
    await log.tidy()
    assert log.db.execute("SELECT count(DISTINCT segid) FROM word_index_idx").fetchone()[0] == 1
    first_carries = carries
    await log.tidy()
    assert carries == first_carries


def test_transcripts_active_index_messages_count_triggers_and_count_within(tmp_path):
    log = tg.Log(tmp_path / "idx.db")
    log.add([
        {"chat_id": 101, "id": 1, "date": "2026-12-01T00:00:00+00:00", "text": "a", "media": "voice"},
        {"chat_id": 101, "id": 2, "date": "2026-12-01T00:01:00+00:00", "text": "b", "media": "voice"},
        {"chat_id": 202, "id": 3, "date": "2026-12-01T00:02:00+00:00", "text": "c"},
    ])
    tr_plan = [r[3] for r in log.db.execute(
        "EXPLAIN QUERY PLAN SELECT t.peer_id, t.message_id FROM transcripts t "
        "JOIN messages m USING(peer_id, message_id) "
        "WHERE t.status IN ('pending', 'retryable') AND t.attempts < 5"
    )]
    assert any("transcripts_active" in s for s in tr_plan), tr_plan

    assert log.held() == 3
    assert log.count_within(101, 0, 1 << 60) == len(log.within(101, 0, 1 << 60)) == 2
    with log.db:
        log.db.execute("DELETE FROM messages WHERE peer_id=202 AND message_id=3")
    assert log.held() == 2

    # Parameterized json_each(:skip) in news()
    rows = log.news(0, 10, skip=[101])
    assert all(r[4] != 101 for r in rows)


def test_a_write_does_not_carry_the_journal_itself_so_early(tmp_path):
    assert tg.Log(tmp_path / "main.db").db.execute("PRAGMA wal_autocheckpoint").fetchone() == (20000,)
