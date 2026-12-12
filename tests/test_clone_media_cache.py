"""Persistent clone reupload media cache."""

import pytest
from telethon import errors as telethon_errors
from telethon.tl import types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneReuploadClient,
    message,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import reupload, state
from tgcli.errors import PolicyError
from tgcli.transfer import CHUNK_SIZE


def _photo_message(message_id=2, size=100):
    photo = types.Photo(
        id=7,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=1, h=1, size=size)],
        dc_id=2,
    )
    return message(
        message_id, message="caption", media=types.MessageMediaPhoto(photo=photo)
    )


def _striped_clone_state():
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="S"
    )
    clone_state.destination_peer_id = 9
    state.save(clone_state)
    return clone_state


def test_successful_reupload_removes_media_cache(config_env, monkeypatch, capsys):
    clone_state = seed_clone()
    photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7))
    client = CloneReuploadClient(
        [message(2, message="caption", media=photo)], protected=True
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    cache = state.clones_dir() / f"{clone_state.clone_id}-media"
    assert not cache.exists()


@pytest.mark.asyncio
async def test_resumed_download_reports_absolute_progress(state_dir_env, monkeypatch):
    """The percentage must describe the file, not this run's slice of it."""
    from tgcli import transfer

    monkeypatch.setattr(transfer, "PROGRESS_EVERY_CHUNKS", 1)
    clone_state = _striped_clone_state()
    cache = reupload.cache_dir(clone_state)
    cache.mkdir(parents=True)
    size = 4 * CHUNK_SIZE
    msg = _photo_message(2, size=size)
    seen: list[tuple[int, int]] = []

    class Tg:
        def __init__(self):
            self.flooded = False

        async def download_media(self, message, file=None):
            raise AssertionError("large media must stream")

        async def iter_download(self, media, *, offset=0, request_size=None, **kw):
            position = offset
            while position < size:
                if not self.flooded and position >= 2 * CHUNK_SIZE:
                    self.flooded = True
                    raise telethon_errors.FloodWaitError(request=None, capture=1)
                chunk = b"N" * min(request_size or CHUNK_SIZE, size - position)
                position += kw.get("stride") or len(chunk)
                yield chunk

    class Progress:
        def transfer(self, filename, direction):
            return lambda current, total: seen.append((current, total))

    tg = Tg()
    with pytest.raises(telethon_errors.FloodWaitError):
        await reupload.download_for_reupload(tg, msg, cache, progress=Progress())
    await reupload.download_for_reupload(tg, msg, cache, progress=Progress())

    assert seen == sorted(seen)
    assert sorted(set(seen)) == [
        (CHUNK_SIZE, size),
        (2 * CHUNK_SIZE, size),
        (3 * CHUNK_SIZE, size),
        (size, size),
    ]


@pytest.mark.asyncio
async def test_short_stream_never_publishes_the_final_name(state_dir_env):
    """The final name means complete; a stream that ends early is not.

    The striped path pre-allocated the file, so a truncated download left a
    full-size *sparse* file the reuse check would have uploaded as media.
    """
    clone_state = _striped_clone_state()
    cache = reupload.cache_dir(clone_state)
    cache.mkdir(parents=True)
    size = 4 * CHUNK_SIZE
    msg = _photo_message(2, size=size)

    class ShortTg:
        async def download_media(self, message, file=None):
            raise AssertionError("large media must stream")

        async def iter_download(self, media, *, offset=0, request_size=None, **kw):
            if offset == 0:
                yield b"N" * CHUNK_SIZE

    with pytest.raises(PolicyError, match="stopped at"):
        await reupload.download_for_reupload(ShortTg(), msg, cache)

    assert not (cache / "src-2").exists()
    assert (cache / "src-2.part").stat().st_size == CHUNK_SIZE


def test_cached_album_items_skip_media_pace_wait(
    config_env, monkeypatch, capsys, pace_clock
):
    clone_state = seed_clone()
    cache = reupload.ensure_cache_dir(clone_state)
    album_messages = []
    for msg_id in range(2, 9):
        payload = b"p" * 100
        target = cache / f"src-{msg_id}"
        target.write_bytes(payload)
        reupload.complete_marker(target).touch()
        msg = _photo_message(msg_id, size=len(payload))
        msg.grouped_id = 777
        album_messages.append(msg)

    class NoDownloadReupload(CloneReuploadClient):
        async def download_media(self, message, file=None):
            raise AssertionError("cached media must not download")

    client = NoDownloadReupload(album_messages, protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    assert pace_clock.sleeps == []


@pytest.mark.real_fsync
@pytest.mark.asyncio
async def test_small_download_marker_skips_fsync(tmp_path, monkeypatch):
    from tgcli import atomic

    fsyncs: list[int] = []
    monkeypatch.setattr(atomic.os, "fsync", fsyncs.append)
    msg = _photo_message(2, size=100)

    class SmallTg:
        async def download_media(self, message, file=None):
            out = file.with_suffix(".jpg")
            out.write_bytes(b"p" * 100)
            return str(out)

    path = await reupload.download_for_reupload(SmallTg(), msg, tmp_path)

    assert fsyncs == []
    assert path == tmp_path / "src-2.jpg"
    assert reupload.completed_download(tmp_path / "src-2") == path
