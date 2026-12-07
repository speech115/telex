"""Unit tests for the shared striped download / parallel upload seam."""

from __future__ import annotations

import asyncio

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import transfer
from tgcli.commands import media


class FakeStrideTelegram:
    def __init__(self, *, fail_at_offset: int | None = None):
        self.calls: list[dict] = []
        self.fail_at_offset = fail_at_offset

    async def iter_download(self, media, *, offset=0, request_size=None, stride=None):
        self.calls.append(
            {
                "media": media,
                "offset": offset,
                "request_size": request_size,
                "stride": stride,
            }
        )
        if self.fail_at_offset is not None and offset == self.fail_at_offset:
            raise RuntimeError("worker boom")
        chunk_index = offset // transfer.CHUNK_SIZE
        yield bytes([65 + chunk_index]) * transfer.CHUNK_SIZE


class FakeUploadTelegram:
    def __init__(
        self, *, fail_on_part: int | None = None, flood_on_part: int | None = None
    ):
        self.requests: list[object] = []
        self.fail_on_part = fail_on_part
        self.flood_on_part = flood_on_part
        self._lock = asyncio.Lock()
        self.started: set[int] = set()

    async def __call__(self, request):
        async with self._lock:
            self.requests.append(request)
            part = request.file_part
            self.started.add(part)
        if self.flood_on_part is not None and part == self.flood_on_part:
            from telethon import errors as telethon_errors

            raise telethon_errors.FloodWaitError(request=None, capture=3)
        if self.fail_on_part is not None and part == self.fail_on_part:
            raise RuntimeError(f"part {part} failed")
        await asyncio.sleep(0)
        return True


@pytest.mark.asyncio
async def test_upload_parts_big_file_uses_save_big_file_part(tmp_path):
    path = tmp_path / "big.bin"
    path.write_bytes(b"y" * (10 * 1024 * 1024 + 1))
    tg = FakeUploadTelegram()

    handle = await transfer.upload_parts(tg, path, parallel=4)

    assert isinstance(handle, types.InputFileBig)
    parts = [
        req
        for req in tg.requests
        if isinstance(req, functions.upload.SaveBigFilePartRequest)
    ]
    assert len(parts) == handle.parts
    assert {req.file_total_parts for req in parts} == {handle.parts}
    assert [req.file_part for req in sorted(parts, key=lambda r: r.file_part)] == list(
        range(handle.parts)
    )


def test_media_download_shares_the_resumable_transfer_seam():
    """T31: media delegates progress cadence with the entire serial loop."""
    assert media.download_resumable is transfer.download_resumable


def _photo_media(*, sizes):
    return types.MessageMediaPhoto(
        photo=types.Photo(
            id=1,
            access_hash=2,
            file_reference=b"ref",
            date=None,
            sizes=list(sizes),
            dc_id=2,
        )
    )


@pytest.mark.asyncio
async def test_windowed_download_selects_largest_photo_size_not_list_order(tmp_path):
    """Telethon's _get_file_info trusts sizes[-1]; we reorder first."""
    from telethon import utils as telethon_utils

    large = types.PhotoSize(type="x", w=1024, h=1024, size=50_000)
    small = types.PhotoSize(type="m", w=256, h=256, size=5_000)
    media = _photo_media(sizes=[large, small])
    tg = FakeStrideTelegram()

    await transfer.download_resumable_windowed(
        tg,
        media,
        tmp_path / "out.part",
        offset=0,
        size=transfer.CHUNK_SIZE,
        parallel=1,
        checkpoint=lambda current: None,
    )

    passed = tg.calls[0]["media"]
    info = telethon_utils._get_file_info(passed)
    assert info.location.thumb_size == "x"
    assert info.size == 50_000
    assert media.photo.sizes[-1].type == "m"


@pytest.mark.asyncio
async def test_windowed_download_already_sorted_photo_sizes_unchanged(tmp_path):
    from telethon import utils as telethon_utils

    small = types.PhotoSize(type="m", w=256, h=256, size=5_000)
    large = types.PhotoSize(type="x", w=1024, h=1024, size=50_000)
    media = _photo_media(sizes=[small, large])
    tg = FakeStrideTelegram()

    await transfer.download_resumable_windowed(
        tg,
        media,
        tmp_path / "out.part",
        offset=0,
        size=transfer.CHUNK_SIZE,
        parallel=1,
        checkpoint=lambda current: None,
    )

    passed = tg.calls[0]["media"]
    info = telethon_utils._get_file_info(passed)
    assert info.location.thumb_size == "x"
    assert info.size == 50_000
    assert [s.type for s in passed.photo.sizes] == ["m", "x"]


@pytest.mark.asyncio
async def test_windowed_download_document_path_unaffected(tmp_path):
    document = types.Document(
        id=9,
        access_hash=8,
        file_reference=b"ref",
        date=None,
        mime_type="application/pdf",
        size=transfer.CHUNK_SIZE,
        dc_id=2,
        attributes=[],
    )
    media = types.MessageMediaDocument(document=document)
    tg = FakeStrideTelegram()

    await transfer.download_resumable_windowed(
        tg,
        media,
        tmp_path / "out.part",
        offset=0,
        size=transfer.CHUNK_SIZE,
        parallel=1,
        checkpoint=lambda current: None,
    )

    assert tg.calls[0]["media"] is media


class FakeSerialTelegram:
    """Streams `size` bytes from the requested offset, optionally flooding."""

    def __init__(self, size: int, *, flood_after: int | None = None):
        self.size = size
        self.flood_after = flood_after

    async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
        position = offset
        while position < self.size:
            if self.flood_after is not None and position >= self.flood_after:
                raise telethon_errors.FloodWaitError(request=None, capture=7)
            step = min(request_size or transfer.CHUNK_SIZE, self.size - position)
            position += step
            yield b"N" * step


@pytest.mark.asyncio
async def test_a_failing_checkpoint_never_replaces_the_flood_it_was_recording(
    tmp_path,
):
    """A FloodWait that unwinds into an OSError loses its retry_after.

    The whole contract is exit 5 plus a server-issued wait; bookkeeping
    on the failure path must never be able to take that away (review finding).
    """
    part = tmp_path / "src-1.part"

    def exploding_checkpoint(current: int) -> None:
        raise OSError("no space left on device")

    with pytest.raises(telethon_errors.FloodWaitError) as caught:
        await transfer.download_resumable(
            FakeSerialTelegram(
                8 * transfer.CHUNK_SIZE, flood_after=transfer.CHUNK_SIZE
            ),
            object(),
            part,
            offset=0,
            size=8 * transfer.CHUNK_SIZE,
            checkpoint=exploding_checkpoint,
        )

    assert caught.value.seconds == 7


@pytest.mark.asyncio
async def test_upload_parts_steps_down_to_serial_after_premium_flood(
    tmp_path, monkeypatch
):
    real_sleep = asyncio.sleep
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(transfer.asyncio, "sleep", fake_sleep)
    path = tmp_path / "medium.bin"
    path.write_bytes(b"z" * (2 * 1024 * 1024))

    class StepDownUploadTelegram:
        def __init__(self):
            self.attempts: list[int] = []
            self.succeeded: list[int] = []
            self._flooded = False
            self._lock = asyncio.Lock()

        async def __call__(self, request):
            async with self._lock:
                part = request.file_part
                self.attempts.append(part)
                if part == 2 and not self._flooded:
                    self._flooded = True
                    raise telethon_errors.FloodPremiumWaitError(request=None, capture=2)
            await real_sleep(0)
            async with self._lock:
                self.succeeded.append(part)
            return True

    tg = StepDownUploadTelegram()
    handle = await transfer.upload_parts(tg, path, parallel=4)

    assert sleeps == [2]
    assert sorted(tg.succeeded) == list(range(handle.parts))
    assert len(tg.succeeded) == handle.parts


@pytest.mark.asyncio
async def test_windowed_download_steps_down_to_serial_after_premium_flood(
    tmp_path, monkeypatch
):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(transfer.asyncio, "sleep", fake_sleep)
    total_chunks = 4
    total_size = total_chunks * transfer.CHUNK_SIZE
    part = tmp_path / "video.part"

    class StepDownDownloadTelegram:
        def __init__(self):
            self.calls: list[dict] = []
            self._flooded = False

        async def iter_download(
            self, media, *, offset=0, request_size=None, stride=None
        ):
            self.calls.append({"offset": offset, "stride": stride})
            pos = offset
            step = stride or (request_size or transfer.CHUNK_SIZE)
            while pos < total_size:
                if (
                    stride is not None
                    and pos == transfer.CHUNK_SIZE
                    and not self._flooded
                ):
                    self._flooded = True
                    raise telethon_errors.FloodPremiumWaitError(request=None, capture=2)
                chunk_idx = pos // transfer.CHUNK_SIZE
                yield bytes([65 + chunk_idx]) * transfer.CHUNK_SIZE
                pos += step

    tg = StepDownDownloadTelegram()
    checkpoints: list[int] = []
    written = await transfer.download_resumable_windowed(
        tg,
        object(),
        part,
        offset=0,
        size=total_size,
        parallel=4,
        checkpoint=checkpoints.append,
    )

    assert written == total_size
    assert sleeps == [2]
    assert any(call["stride"] is None for call in tg.calls)
    expected = b"".join(
        bytes([65 + idx]) * transfer.CHUNK_SIZE for idx in range(total_chunks)
    )
    assert part.read_bytes() == expected


@pytest.mark.asyncio
async def test_download_resumable_refreshes_expired_file_reference(tmp_path):
    total_chunks = 3
    total_size = total_chunks * transfer.CHUNK_SIZE
    part = tmp_path / "ref.part"
    refreshes = 0

    class ExpiringSerialTelegram:
        async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
            pos = offset
            while pos < total_size:
                if media == "stale" and pos >= transfer.CHUNK_SIZE:
                    raise telethon_errors.FileReferenceExpiredError(request=None)
                idx = pos // transfer.CHUNK_SIZE
                yield bytes([65 + idx]) * transfer.CHUNK_SIZE
                pos += transfer.CHUNK_SIZE

    async def refresh():
        nonlocal refreshes
        refreshes += 1
        return "fresh"

    written = await transfer.download_resumable(
        ExpiringSerialTelegram(),
        "stale",
        part,
        offset=0,
        size=total_size,
        checkpoint=lambda _: None,
        refresh_media=refresh,
    )
    assert written == total_size
    assert refreshes == 1
    expected = b"".join(
        bytes([65 + idx]) * transfer.CHUNK_SIZE for idx in range(total_chunks)
    )
    assert part.read_bytes() == expected


@pytest.mark.asyncio
async def test_download_resumable_windowed_refreshes_expired_file_reference(tmp_path):
    total_chunks = 4
    total_size = total_chunks * transfer.CHUNK_SIZE
    part = tmp_path / "ref-win.part"
    refreshes = 0

    class ExpiringWindowedTelegram:
        async def iter_download(
            self, media, *, offset=0, request_size=None, stride=None
        ):
            pos = offset
            step = stride or transfer.CHUNK_SIZE
            while pos < total_size:
                if media == "stale" and pos >= transfer.CHUNK_SIZE:
                    raise telethon_errors.FileReferenceExpiredError(request=None)
                idx = pos // transfer.CHUNK_SIZE
                yield bytes([65 + idx]) * transfer.CHUNK_SIZE
                pos += step

    async def refresh():
        nonlocal refreshes
        refreshes += 1
        return "fresh"

    written = await transfer.download_resumable_windowed(
        ExpiringWindowedTelegram(),
        "stale",
        part,
        offset=0,
        size=total_size,
        parallel=2,
        checkpoint=lambda _: None,
        refresh_media=refresh,
    )
    assert written == total_size
    assert refreshes == 1
    expected = b"".join(
        bytes([65 + idx]) * transfer.CHUNK_SIZE for idx in range(total_chunks)
    )
    assert part.read_bytes() == expected


@pytest.mark.asyncio
async def test_windowed_download_uses_multi_conn_sender_pool_for_large_files(
    tmp_path, monkeypatch
):
    total_chunks = 8
    total_size = total_chunks * transfer.CHUNK_SIZE
    part = tmp_path / "big-pool.part"
    doc = types.Document(
        id=99,
        access_hash=88,
        file_reference=b"ref",
        date=None,
        mime_type="video/mp4",
        size=total_size,
        dc_id=2,
        attributes=[],
    )
    media_obj = types.MessageMediaDocument(document=doc)
    senders: list[object] = []

    class FakeSender:
        def __init__(self, idx: int):
            self.idx = idx
            self.offsets: list[int] = []
            self.disconnected = False

        async def send(self, request):
            assert isinstance(request, functions.upload.GetFileRequest)
            self.offsets.append(request.offset)
            chunk_idx = request.offset // transfer.CHUNK_SIZE
            return types.upload.File(
                type=types.storage.FileMp4(),
                mtime=0,
                bytes=bytes([65 + chunk_idx]) * transfer.CHUNK_SIZE,
            )

        async def disconnect(self):
            self.disconnected = True

    async def fake_open(tg, dc_id: int):
        assert dc_id == 2
        sender = FakeSender(len(senders))
        senders.append(sender)
        return sender

    monkeypatch.setattr(transfer, "MULTI_CONN_THRESHOLD", 4 * transfer.CHUNK_SIZE)
    monkeypatch.setattr(transfer, "_supports_multi_conn", lambda _tg: True)
    monkeypatch.setattr(transfer, "_open_dc_sender", fake_open)

    written = await transfer.download_resumable_windowed(
        object(),
        media_obj,
        part,
        offset=0,
        size=total_size,
        parallel=4,
        checkpoint=lambda _: None,
    )
    assert written == total_size
    assert len(senders) == 4
    assert all(s.disconnected for s in senders)
    assert all(len(s.offsets) == 2 for s in senders)
    expected = b"".join(
        bytes([65 + idx]) * transfer.CHUNK_SIZE for idx in range(total_chunks)
    )
    assert part.read_bytes() == expected


@pytest.mark.asyncio
async def test_windowed_download_multi_conn_falls_back_on_cdn_redirect(
    tmp_path, monkeypatch
):
    total_chunks = 4
    total_size = total_chunks * transfer.CHUNK_SIZE
    part = tmp_path / "cdn.part"
    doc = types.Document(
        id=101,
        access_hash=88,
        file_reference=b"ref",
        date=None,
        mime_type="video/mp4",
        size=total_size,
        dc_id=2,
        attributes=[],
    )
    media_obj = types.MessageMediaDocument(document=doc)
    senders: list[object] = []

    class CdnSender:
        def __init__(self):
            self.disconnected = False

        async def send(self, request):
            return types.upload.FileCdnRedirect(
                dc_id=203,
                file_token=b"tok",
                encryption_key=b"k" * 32,
                encryption_iv=b"v" * 16,
                file_hashes=[],
            )

        async def disconnect(self):
            self.disconnected = True

    class FallbackClient:
        def __init__(self):
            self.fallback_called = False

        async def iter_download(
            self, media, *, offset=0, request_size=None, stride=None
        ):
            self.fallback_called = True
            pos = offset
            step = stride or transfer.CHUNK_SIZE
            while pos < total_size:
                chunk_idx = pos // transfer.CHUNK_SIZE
                yield bytes([65 + chunk_idx]) * transfer.CHUNK_SIZE
                pos += step

    async def fake_open(tg, dc_id: int):
        sender = CdnSender()
        senders.append(sender)
        return sender

    monkeypatch.setattr(transfer, "MULTI_CONN_THRESHOLD", 2 * transfer.CHUNK_SIZE)
    monkeypatch.setattr(transfer, "_supports_multi_conn", lambda _tg: True)
    monkeypatch.setattr(transfer, "_open_dc_sender", fake_open)
    client = FallbackClient()

    written = await transfer.download_resumable_windowed(
        client,
        media_obj,
        part,
        offset=0,
        size=total_size,
        parallel=2,
        checkpoint=lambda _: None,
    )
    assert written == total_size
    assert client.fallback_called is True
    assert len(senders) == 2
    assert all(s.disconnected for s in senders)
    expected = b"".join(
        bytes([65 + idx]) * transfer.CHUNK_SIZE for idx in range(total_chunks)
    )
    assert part.read_bytes() == expected


@pytest.mark.asyncio
async def test_upload_parts_uses_multi_conn_sender_pool_and_transfer_pool_reuses(
    tmp_path, monkeypatch
):
    total_chunks = 6
    total_size = total_chunks * transfer.CHUNK_SIZE
    src = tmp_path / "big.bin"
    src.write_bytes(b"Z" * total_size)
    part1 = tmp_path / "d1.part"
    part2 = tmp_path / "d2.part"
    doc = types.Document(
        id=202,
        access_hash=88,
        file_reference=b"ref",
        date=None,
        mime_type="video/mp4",
        size=total_size,
        dc_id=2,
        attributes=[],
    )
    media_obj = types.MessageMediaDocument(document=doc)
    opened: list[object] = []

    class PoolSender:
        def __init__(self, idx: int):
            self.idx = idx
            self.gets: list[int] = []
            self.puts: list[int] = []
            self.disconnected = False

        async def send(self, request):
            if isinstance(request, functions.upload.GetFileRequest):
                self.gets.append(request.offset)
                return types.upload.File(
                    type=types.storage.FileMp4(),
                    mtime=0,
                    bytes=b"D" * transfer.CHUNK_SIZE,
                )
            if isinstance(
                request,
                (
                    functions.upload.SaveFilePartRequest,
                    functions.upload.SaveBigFilePartRequest,
                ),
            ):
                self.puts.append(request.file_part)
                return True
            raise AssertionError(f"unexpected request {request}")

        async def disconnect(self):
            self.disconnected = True

    async def fake_open(tg, dc_id: int):
        assert dc_id == 2
        sender = PoolSender(len(opened))
        opened.append(sender)
        return sender

    class DummyTg:
        session = type("S", (), {"dc_id": 2})()

        async def __call__(self, request):
            raise AssertionError("large upload must use multi-conn DC senders")

    monkeypatch.setattr(transfer, "MULTI_CONN_THRESHOLD", 2 * transfer.CHUNK_SIZE)
    monkeypatch.setattr(transfer, "_supports_multi_conn", lambda _tg: True)
    monkeypatch.setattr(transfer, "_open_dc_sender", fake_open)
    tg = DummyTg()

    async with transfer.transfer_pool(tg):
        assert (
            await transfer.download_resumable_windowed(
                tg,
                media_obj,
                part1,
                offset=0,
                size=total_size,
                parallel=3,
                checkpoint=lambda _: None,
            )
            == total_size
        )
        assert (
            await transfer.download_resumable_windowed(
                tg,
                media_obj,
                part2,
                offset=0,
                size=total_size,
                parallel=3,
                checkpoint=lambda _: None,
            )
            == total_size
        )
        handle = await transfer.upload_parts(tg, src, parallel=3)
        assert len(opened) == 3
        assert all(not s.disconnected for s in opened)
        assert sum(len(s.puts) for s in opened) == handle.parts

    assert all(s.disconnected for s in opened)


def _pool_document(total_size: int) -> types.MessageMediaDocument:
    return types.MessageMediaDocument(
        document=types.Document(
            id=303,
            access_hash=88,
            file_reference=b"ref",
            date=None,
            mime_type="video/mp4",
            size=total_size,
            dc_id=2,
            attributes=[],
        )
    )


class _ChunkSender:
    def __init__(self, fail: BaseException | None = None):
        self.fail = fail
        self.disconnected = False

    async def send(self, request):
        if self.fail is not None:
            raise self.fail
        return types.upload.File(
            type=types.storage.FileMp4(),
            mtime=0,
            bytes=bytes([65 + request.offset // transfer.CHUNK_SIZE])
            * transfer.CHUNK_SIZE,
        )

    async def disconnect(self):
        self.disconnected = True


def _expected_bytes(total_chunks: int) -> bytes:
    return b"".join(
        bytes([65 + idx]) * transfer.CHUNK_SIZE for idx in range(total_chunks)
    )


def _patch_pool(monkeypatch, open_sender) -> None:
    monkeypatch.setattr(transfer, "MULTI_CONN_THRESHOLD", 2 * transfer.CHUNK_SIZE)
    monkeypatch.setattr(transfer, "_supports_multi_conn", lambda _tg: True)
    monkeypatch.setattr(transfer, "_open_dc_sender", open_sender)


@pytest.mark.asyncio
async def test_windowed_download_partial_sender_open_failure_falls_back(
    tmp_path, monkeypatch
):
    opened: list[_ChunkSender] = []
    calls = 0

    async def flaky_open(tg, dc_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("connect refused")
        sender = _ChunkSender()
        opened.append(sender)
        return sender

    _patch_pool(monkeypatch, flaky_open)
    total = 4 * transfer.CHUNK_SIZE
    part = tmp_path / "partial.part"
    client = FakeStrideTelegram()
    written = await transfer.download_resumable_windowed(
        client,
        _pool_document(total),
        part,
        offset=0,
        size=total,
        parallel=4,
        checkpoint=lambda _: None,
    )
    assert written == total
    assert client.calls
    assert opened and all(s.disconnected for s in opened)
    assert part.read_bytes() == _expected_bytes(4)


@pytest.mark.asyncio
async def test_windowed_download_aborting_error_while_opening_senders_raises(
    tmp_path, monkeypatch
):
    opened: list[_ChunkSender] = []

    async def dead_open(tg, dc_id):
        if opened:
            raise telethon_errors.AuthKeyUnregisteredError(request=None)
        sender = _ChunkSender()
        opened.append(sender)
        return sender

    _patch_pool(monkeypatch, dead_open)
    total = 4 * transfer.CHUNK_SIZE
    with pytest.raises(telethon_errors.UnauthorizedError):
        await transfer.download_resumable_windowed(
            FakeStrideTelegram(),
            _pool_document(total),
            tmp_path / "dead.part",
            offset=0,
            size=total,
            parallel=2,
            checkpoint=lambda _: None,
        )
    assert all(s.disconnected for s in opened)


@pytest.mark.asyncio
async def test_windowed_download_file_migrate_closes_senders_and_falls_back(
    tmp_path, monkeypatch
):
    opened: list[_ChunkSender] = []

    async def migrating_open(tg, dc_id):
        sender = _ChunkSender(telethon_errors.FileMigrateError(request=None, capture=4))
        opened.append(sender)
        return sender

    _patch_pool(monkeypatch, migrating_open)
    total = 4 * transfer.CHUNK_SIZE
    part = tmp_path / "migrate.part"
    tg = FakeStrideTelegram()
    async with transfer.transfer_pool(tg):
        written = await transfer.download_resumable_windowed(
            tg,
            _pool_document(total),
            part,
            offset=0,
            size=total,
            parallel=4,
            checkpoint=lambda _: None,
        )
        assert len(opened) == 4
        assert all(s.disconnected for s in opened)
    assert written == total
    assert part.read_bytes() == _expected_bytes(4)


@pytest.mark.asyncio
async def test_pooled_senders_stay_open_after_a_premium_flood(tmp_path, monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(transfer.asyncio, "sleep", fake_sleep)
    opened: list[_ChunkSender] = []

    async def flooding_open(tg, dc_id):
        sender = _ChunkSender(
            telethon_errors.FloodPremiumWaitError(request=None, capture=1)
        )
        opened.append(sender)
        return sender

    _patch_pool(monkeypatch, flooding_open)
    total = 4 * transfer.CHUNK_SIZE
    part = tmp_path / "flood.part"
    tg = FakeSerialTelegram(total)
    async with transfer.transfer_pool(tg):
        written = await transfer.download_resumable_windowed(
            tg,
            _pool_document(total),
            part,
            offset=0,
            size=total,
            parallel=2,
            checkpoint=lambda _: None,
        )
        assert len(opened) == 2
        assert not any(s.disconnected for s in opened)
    assert written == total
    assert sleeps == [1]
    assert part.read_bytes() == b"N" * total
    assert all(s.disconnected for s in opened)


def test_best_photo_size_ignores_inline_previews():
    photo = types.Photo(
        id=1,
        access_hash=2,
        file_reference=b"ref",
        date=None,
        sizes=[types.PhotoStrippedSize(type="i", bytes=b"\x01\x02")],
        dc_id=2,
    )
    assert transfer.best_photo_size(photo) is None
    assert transfer.photo_best_byte_size(photo) is None


def test_largest_size_moves_last_and_keeps_every_other_size():
    small = types.PhotoSize(type="x", w=10, h=10, size=500)
    large = types.PhotoSize(type="y", w=100, h=100, size=400)
    medium = types.PhotoSize(type="m", w=50, h=50, size=300)
    media_obj = types.MessageMediaPhoto(
        photo=types.Photo(
            id=1,
            access_hash=2,
            file_reference=b"ref",
            date=None,
            sizes=[small, large, medium],
            dc_id=2,
        )
    )
    reordered = transfer._photo_with_largest_size_last(media_obj)
    assert reordered.photo.sizes == [small, medium, large]


@pytest.mark.asyncio
async def test_premium_flood_longer_than_the_runtime_budget_is_raised(
    tmp_path, monkeypatch
):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(transfer.asyncio, "sleep", fake_sleep)
    path = tmp_path / "medium.bin"
    path.write_bytes(b"z" * (2 * 1024 * 1024))

    class FloodingUpload:
        async def __call__(self, request):
            raise telethon_errors.FloodPremiumWaitError(request=None, capture=20)

    transfer.pace.reset(5)
    try:
        with pytest.raises(telethon_errors.FloodPremiumWaitError):
            await transfer.upload_parts(FloodingUpload(), path, parallel=4)
    finally:
        transfer.pace.reset(None)
    assert sleeps == []


@pytest.mark.asyncio
async def test_file_reference_refreshes_stop_after_the_limit(tmp_path):
    refreshes = 0

    class AlwaysExpired:
        async def iter_download(self, media, **kwargs):
            raise telethon_errors.FileReferenceExpiredError(request=None)
            yield b""

    async def refresh():
        nonlocal refreshes
        refreshes += 1
        if refreshes > transfer.MAX_FILE_REF_REFRESHES:
            raise AssertionError("refreshed past the limit")
        return object()

    with pytest.raises(telethon_errors.FileReferenceExpiredError):
        await transfer.download_resumable(
            AlwaysExpired(),
            object(),
            tmp_path / "expired.part",
            offset=0,
            size=None,
            checkpoint=lambda _: None,
            refresh_media=refresh,
        )
    assert refreshes == transfer.MAX_FILE_REF_REFRESHES
