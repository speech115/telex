"""Regression tests for off-loop fetch() writes, sent_up() short reads & retry semaphore, and voice chunking."""

import asyncio
import os
from pathlib import Path

from conftest import NOW, Fake, message
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import tg


async def test_fetch_writes_each_piece_to_its_place_via_atomic_part_file(tmp_path, monkeypatch):
    writes = []
    out = tmp_path / "dl.bin"
    payload = b"".join(bytes([i + 1]) * tg.PIECE for i in range(4))

    class _CloseableIter:
        def __init__(self, gen):
            self._gen = gen

        def __aiter__(self):
            return self._gen

        async def close(self):
            await self._gen.aclose()

    class OutOfOrderClient(Fake):
        def iter_download(self, loc, offset=0, stride=0, request_size=0, file_size=0, dc_id=None):
            lane = offset // tg.PIECE

            async def gen():
                await asyncio.sleep(0.005 * (3 - lane))
                yield payload[offset : offset + request_size]

            return _CloseableIter(gen())

    orig_open = Path.open

    class TrackedFile:
        def __init__(self, fobj):
            self._f = fobj

        def write(self, data):
            writes.append(self._f.tell())
            return self._f.write(data)

        def __getattr__(self, name):
            return getattr(self._f, name)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._f.__exit__(*a)

    def spy_path_open(self, mode="r", *a, **kw):
        fobj = orig_open(self, mode, *a, **kw)
        return TrackedFile(fobj) if self.name.startswith("dl.bin") and "w" in mode else fobj

    monkeypatch.setattr(Path, "open", spy_path_open)
    a = OutOfOrderClient()
    doc = t.Document(id=1, access_hash=1, file_reference=b"", date=NOW, mime_type="application/octet-stream",
                     size=len(payload), dc_id=2, attributes=[])
    m = message(1, 101, "")
    m.media = t.MessageMediaDocument(document=doc)
    await a.fetch(m, out)
    assert out.read_bytes() == payload
    assert sorted(writes) == [n * tg.PIECE for n in range(4)]
    assert not any(p.name.endswith(".part") for p in tmp_path.iterdir())


async def test_sent_up_handles_short_reads_and_releases_semaphore_during_retry_sleep(tmp_path, monkeypatch):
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


def test_voice_parts_defaults_iter_download_request_size_to_piece(monkeypatch):
    seen = {}

    def fake_super_iter_download(self, *args, **kwargs):
        seen.update(kwargs)
        return iter(())

    monkeypatch.setattr(tg.TelegramClient, "_iter_download", fake_super_iter_download)
    a = Fake()
    tok = tg.VOICE_PARTS.set(lambda parts: parts)
    try:
        a._iter_download(object())
    finally:
        tg.VOICE_PARTS.reset(tok)
    assert seen["request_size"] == tg.PIECE


async def test_a_piece_that_is_not_whole_sends_the_file_the_slow_way(tmp_path):
    total = 40 * tg.PIECE

    class Pieces:
        def __init__(self, at):
            self.at, self.over = at, False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.over or self.at >= total:
                raise StopAsyncIteration
            await asyncio.sleep(0.001)
            at, self.at = self.at, self.at + tg.LANES * tg.PIECE
            self.over = at == 4 * tg.PIECE
            return b"x" * (tg.PIECE // 2 if self.over else tg.PIECE)

        async def close(self):
            pass

    class Torn(Fake):
        def iter_download(self, loc, offset=0, **how):
            return Pieces(offset)

        async def download_media(self, m, sink):
            sink.write(b"y" * total)

    m = message(1, 101, "")
    m.media = t.MessageMediaDocument(document=t.Document(
        id=1, access_hash=1, file_reference=b"", date=NOW, mime_type="", size=total, dc_id=2, attributes=[]))
    async with asyncio.timeout(10):
        await Torn().fetch(m, tmp_path / "whole.bin")
    assert (tmp_path / "whole.bin").read_bytes() == b"y" * total
