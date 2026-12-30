"""Tests for clone.Ledger WAL+FULL buffered piece watermarks and carry.Carrier overlapped pipeline + single-flight STALE refresh."""

import asyncio
import time

from conftest import NOW, Fake, message
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import carry, clone, instead, tg


async def test_clone_ledger_wal_full_and_carry_overlapped_and_singleflight(tmp_path):
    ledger = clone.Ledger(tmp_path / "clone.db")
    try:
        assert ledger.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert ledger.db.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        ledger.pieces("f1", 0, time.time(), 12345)
        for k in range(20):
            ledger.piece("f1", k % 4, k + 4)
        in_db_before = ledger.db.execute("SELECT count(*) FROM pieces WHERE name='f1' AND lane>=0").fetchone()[0]
        assert in_db_before == 0, "Expected buffered piece watermarks before flush"
        ledger.flush_pieces()
        in_db_after = ledger.db.execute("SELECT count(*) FROM pieces WHERE name='f1' AND lane>=0").fetchone()[0]
        assert in_db_after == 4

        # Single-flight STALE file_reference refresh across 4 concurrent lanes
        refreshes = 0
        doc = t.Document(id=99, access_hash=1, file_reference=b"old", date=NOW, mime_type="application/octet-stream",
                         size=tg.PIECE * 4, dc_id=2, attributes=[])
        msg = message(10, -1001234567890, "")
        msg.media = t.MessageMediaDocument(document=doc)

        class _CloseableIter:
            def __init__(self, gen):
                self._gen = gen

            def __aiter__(self):
                return self._gen

            async def close(self):
                await self._gen.aclose()

        class StaleClient(Fake):
            def iter_download(self, loc, offset=0, stride=0, request_size=0, file_size=0, dc_id=None):
                async def gen():
                    if loc.file_reference == b"old":
                        await asyncio.sleep(0.01)
                        raise errors.FileReferenceExpiredError(None)
                    pos = offset
                    while pos < file_size:
                        await asyncio.sleep(0.02)
                        yield b"x" * min(request_size, file_size - pos)
                        pos += stride or request_size

                return _CloseableIter(gen())

            async def get_messages(self, peer, ids=None, **kw):
                nonlocal refreshes
                refreshes += 1
                await asyncio.sleep(0.02)
                fresh = t.Document(id=99, access_hash=1, file_reference=b"new", date=NOW, mime_type="application/octet-stream",
                                   size=tg.PIECE * 4, dc_id=2, attributes=[])
                m2 = message(10, -1001234567890, "")
                m2.media = t.MessageMediaDocument(document=fresh)
                return [m2]

            async def __call__(self, req, *a, **k):
                if isinstance(req, (f.upload.SaveFilePartRequest, f.upload.SaveBigFilePartRequest)):
                    await asyncio.sleep(0.02)
                    return True
                return await super().__call__(req, *a, **k)

        c = carry.Carrier(StaleClient(), ledger, 1234567890, 9876543210, instead.Room())
        await c.file(msg, doc, "doc99", None, "file.bin")
        assert refreshes == 1, f"Expected single-flight STALE refresh == 1, got {refreshes}"
    finally:
        ledger.close()
