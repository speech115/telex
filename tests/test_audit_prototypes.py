"""Failing-first regression & performance invariant tests for PRs #728-#750 audit and prototypes."""

import asyncio
import json
import os
import plistlib
import socket
import time

import pytest
from conftest import USERS, Fake, message
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import events, local, server, service, tg


# 1. PR #740: _pages() ABA silent message loss, false abort on new arrival, false abort on tail messages.Messages
async def test_pages_catches_aba_race_and_avoids_false_aborts_on_arrivals_and_tail_messages():
    class Chat(Fake):
        def __init__(self, mode: str):
            super().__init__()
            self.mode = mode
            self.ids = list(range(350, 0, -1))
            self.calls = 0

        async def __call__(self, r, *a, **k):
            if not isinstance(r, f.messages.GetHistoryRequest):
                return await super().__call__(r)
            self.calls += 1
            rows = [i for i in self.ids if not r.offset_id or i < r.offset_id][r.add_offset : r.add_offset + r.limit]
            total = len(self.ids)
            if self.mode == "aba" and self.calls == 2:
                self.ids.insert(0, 351)
                self.ids.remove(200)
                self.gone([200], 101)
            elif self.mode == "arrival" and self.calls == 2:
                self.ids.insert(0, 351)
            elif self.mode == "tail" and len(rows) < r.limit:
                return t.messages.Messages([message(i, 101, "x") for i in rows], [], [], USERS)
            return t.messages.MessagesSlice(total, [message(i, 101, "x") for i in rows], [], [], USERS)

    # ABA race (+1 arrival, -1 older deletion keeping total identical): live deletion guard catches it without extra RPCs!
    aba = Chat("aba")
    got, _ = await aba.page(101, 300)
    ids = [m.id for m in got]
    assert set(range(min(ids), max(ids) + 1)) - set(ids) <= {200} and len(ids) == 300

    # Harmless new arrival above anchor: must NOT trigger sequential re-fetch! (3 parallel + 1 single-RPC delta = 4 vs 6)
    arr = Chat("arrival")
    got_arr, _ = await arr.page(101, 300)
    assert len(got_arr) == 300 and got_arr[0].id == 351 and arr.calls == 4

    # Tail page returning messages.Messages (no .count): must NOT trigger sequential re-fetch! (4 parallel vs 8)
    tail = Chat("tail")
    got_tail, more_tail = await tail.page(101, 400)
    assert len(got_tail) == 350 and not more_tail and tail.calls == 4


# 2. PR #741: _fit() must NOT serialize JSON when local_call() is True, and lay() must not feed "None" to signs_in()
def test_out_local_call_serializes_once_and_lay_skips_none_in_signs(monkeypatch):
    calls = 0
    real_dumps = json.dumps
    real_compact = server._COMPACT

    def count_dumps(*a, **kw):
        nonlocal calls
        calls += 1
        return real_dumps(*a, **kw)

    def count_compact(o):
        nonlocal calls
        calls += 1
        return real_compact(o)

    monkeypatch.setattr(json, "dumps", count_dumps)
    monkeypatch.setattr(server, "_COMPACT", count_compact)
    tok = local.HERE.set(True)
    try:
        server.out({"messages": [{"id": 1, "text": "hello"}]})
    finally:
        local.HERE.reset(tok)
    assert calls == 1

    seen_inputs = []
    monkeypatch.setattr(server, "signs_in", lambda text: seen_inputs.append(text) or [])
    a = Fake()
    server.lay(a, [{"chat_id": 101, "id": 1, "text": "hello"}])
    assert seen_inputs == ["hello"]


# 3. PR #742: tidy() must compact <4 segments (usermerge=2) and not fire spurious checkpoint on no-op merge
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


# 4. PR #736 / #739: sent_up() short-read safety, semaphore released during retry sleep, media() empty-media safety
async def test_sent_up_handles_short_reads_and_releases_semaphore_during_sleep(tmp_path, monkeypatch):
    # Short-read simulation: raw read returns only 64 KiB at a time
    data = os.urandom(tg.PIECE * 2 + 123)
    p = tmp_path / "short.bin"
    p.write_bytes(data)

    orig_pread = getattr(os, "pread", None)
    if orig_pread is not None:
        monkeypatch.setattr(os, "pread", lambda fd, n, off: orig_pread(fd, min(n, 65536), off))

    class UploadFake(Fake):
        def __init__(self):
            super().__init__()
            self.parts = {}

        async def __call__(self, req, *a, **k):
            if isinstance(req, (f.upload.SaveFilePartRequest, f.upload.SaveBigFilePartRequest)):
                self.parts[req.file_part] = req.bytes
                return True
            return await super().__call__(req, *a, **k)

    a = UploadFake()
    res = await a.sent_up(str(p), "short.bin")
    assert res.parts == 3
    assert len(a.parts[0]) == tg.PIECE and len(a.parts[1]) == tg.PIECE
    assert b"".join(a.parts[i] for i in range(3)) == data

    # Semaphore must NOT be held across _insist() retry sleep
    first_failed = False
    slept_with_free_sem = False

    class FlakyUploadFake(UploadFake):
        async def __call__(self, req, *a, **k):
            nonlocal first_failed
            if not first_failed and isinstance(req, f.upload.SaveFilePartRequest):
                first_failed = True
                raise TimeoutError()
            return await super().__call__(req, *a, **k)

    a2 = FlakyUploadFake()
    a2.sending = asyncio.Semaphore(1)

    async def check_sleep(sec):
        nonlocal slept_with_free_sem
        if not a2.sending.locked():
            slept_with_free_sem = True

    monkeypatch.setattr(asyncio, "sleep", check_sleep)
    await a2.sent_up(b"hello", "small.txt")
    assert slept_with_free_sem

    # media() must raise Refused (not AttributeError) if Telegram returns MessageMediaEmpty
    class EmptyMediaFake(Fake):
        async def __call__(self, req, *a, **k):
            if isinstance(req, f.upload.SaveFilePartRequest):
                return True
            if isinstance(req, f.messages.UploadMediaRequest):
                return t.MessageMediaEmpty()
            return await super().__call__(req, *a, **k)

    em = EmptyMediaFake()
    tg.ERRAND.set(tg.Errand.CHANGE)
    with pytest.raises(tg.api.Refused):
        await em.media(t.InputPeerUser(101, 1), [{"name": "a.txt", "text": "1"}, {"name": "b.txt", "text": "2"}])


# 5. SQLite partial/covering indexes & O(1) held() & pooled RO connections
async def test_sqlite_indexes_and_o1_held_and_ro_pool(tmp_path):
    log = tg.Log(tmp_path / "idx.db")
    log.add([
        {"chat_id": 101, "id": 1, "date": "2026-12-01T00:00:00+00:00", "text": "a", "media": "photo"},
        {"chat_id": 101, "id": 2, "date": "2026-12-01T00:01:00+00:00", "text": "b", "media": "voice"},
    ])
    pic_plan = [r[3] for r in log.db.execute(
        "EXPLAIN QUERY PLAN SELECT peer_id, message_id, edited_at FROM messages m "
        "WHERE payload->>'$.media'='photo' AND deleted_at IS NULL "
        "AND NOT EXISTS(SELECT 1 FROM pictures p WHERE p.peer_id=m.peer_id AND p.message_id=m.message_id) "
        "ORDER BY date DESC LIMIT 20"
    )]
    assert any("photos_by_date" in s for s in pic_plan), pic_plan
    assert not any("TEMP B-TREE" in s for s in pic_plan), pic_plan

    tr_plan = [r[3] for r in log.db.execute(
        "EXPLAIN QUERY PLAN SELECT t.peer_id, t.message_id FROM transcripts t "
        "JOIN messages m USING(peer_id, message_id) "
        "WHERE t.status IN ('pending', 'retryable') AND t.attempts < 5"
    )]
    assert any("transcripts_active" in s for s in tr_plan), tr_plan

    assert await log.aloof("held") == 2
    assert log.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    log.close()


# 6. macOS launchd ProcessType != Background, Linux systemd MALLOC_ARENA_MAX=2, TCP_NODELAY on local INET server
def test_service_defaults_avoid_ecore_clamp_and_glibc_arena_bloat():
    plist = plistlib.loads(service.plist())
    assert plist["ProcessType"] != "Background"
    unit = service.systemd()
    assert "MALLOC_ARENA_MAX=2" in unit


async def test_local_inet_server_sets_tcp_nodelay(tmp_path):
    seen_nodelay = []

    async def talk(reader, writer):
        sock = writer.get_extra_info("socket")
        local._set_nodelay(sock)
        seen_nodelay.append(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        writer.close()

    door = await local.behind_a_password(talk, tmp_path / "telex.door", "pw")
    try:
        port = door.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.close()
        await r.read()
    finally:
        door.close()
        await door.wait_closed()
    assert seen_nodelay and all(v != 0 for v in seen_nodelay)


# 7. local.py:keep() zero-copy hardlink on same filesystem
def test_local_keep_uses_zero_copy_hardlink_when_same_fs(tmp_path):
    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    src.write_bytes(b"hello world")
    placed = local.keep(src, dst, free=False)
    assert placed == dst and src.samefile(dst)


# 8. Memory leaks: Telex.turns WeakValueDictionary & Account.held bounded
async def test_telex_turns_reclaims_idle_locks_and_held_is_bounded():
    a = Fake()
    app = server.Telex([a], "")
    async with app.turns["main", 101]:
        assert ("main", 101) in app.turns
    assert ("main", 101) not in app.turns

    for i in range(1500):
        a.held[f"@u{i}"] = (time.monotonic() - 999, None)
    a._remember_held("@fresh", t.InputPeerUser(1, 1))
    assert len(a.held) <= 1024 and "@fresh" in a.held


# 9. events.py: coalesces disk saves per step() round & avoids retry-reset race
async def test_events_coalesces_saves_per_batch(tmp_path, monkeypatch):
    a = Fake()
    a.log.begun = 0
    a.log.add([{"chat_id": 100 + i, "id": i, "from_id": 100 + i, "text": f"hi {i}", "date": "2026-12-01T00:00:00+00:00"}
               for i in range(1, 9)])
    owner = type("O", (), {"db": {"access": {}, "refresh": {}}})()
    ev = events.Events([a], owner, tmp_path, lambda acc, r: {"chat_id": r["chat_id"], "message_id": r["id"], "date": r["date"]})
    ev.subs["s1"] = {"client": "c", "url": "https://example.com/hook", "keys": [], "wish": {}, "chat": 0, "at": {"main": 0}, "until": time.time() + 999}
    saves = 0
    orig_save = ev.save

    def count_save():
        nonlocal saves
        saves += 1
        orig_save()

    monkeypatch.setattr(ev, "save", count_save)
    monkeypatch.setattr(ev, "deliver", lambda _id, _e: asyncio.sleep(0, result=True))
    await ev.step("s1")
    assert saves <= 2  # coalesced instead of 8 separate disk rewrites!
