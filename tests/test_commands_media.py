import errno
import json
import os
from pathlib import Path

import pytest
from telethon import errors as telethon_errors
from telethon.tl import types

from tgcli.commands import media
from tgcli.commands.media import (
    MediaSource,
    _source_label,
    _state_paths,
    download_media,
    parse_source,
    resolve_message,
)
from tgcli.errors import NotFoundError


def make_channel(channel_id: int) -> types.Channel:
    return types.Channel(
        id=channel_id,
        title="Chan",
        photo=None,
        date=None,
        broadcast=True,
        access_hash=0,
    )


def make_user(user_id: int) -> types.User:
    return types.User(id=user_id, first_name="Same Id", access_hash=0)


def test_parse_source_accepts_private_link():
    assert parse_source("https://t.me/c/3817664407/878", None) == MediaSource(
        chat=None, message_id=878, private_channel_id=3817664407
    )


def test_parse_source_rejects_incomplete_reference():
    with pytest.raises(NotFoundError, match="media source"):
        parse_source("@channel", None)


class FakeDownloadTelegram:
    def __init__(self, chunks, *, fail_after_first=False):
        self.entity = type("Entity", (), {"id": 12})()
        self.message = type(
            "Message",
            (),
            {
                "id": 42,
                "media": object(),
                "file": type("File", (), {"name": "clip.bin", "size": 6})(),
            },
        )()
        self.chunks = chunks
        self.fail_after_first = fail_after_first
        self.iter_download_calls = []

    async def get_entity(self, chat):
        return self.entity

    async def get_messages(self, requested_entity, ids):
        return self.message

    async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
        self.iter_download_calls.append(
            {"media": media, "offset": offset, "request_size": request_size, **kwargs}
        )
        for index, chunk in enumerate(self.chunks):
            yield chunk
            if index == 0 and self.fail_after_first:
                raise RuntimeError("network dropped")


@pytest.mark.real_fsync
async def test_the_serial_part_file_is_synced_before_the_checkpoint_claims_it(
    tmp_path, monkeypatch
):
    """The sidecar fsyncs itself; an unsynced tail would outlive its record."""
    source = MediaSource("@channel", 42, None)
    target = tmp_path / "out.bin"
    fake = FakeDownloadTelegram([b"x"] * 16)
    fake.message.file.size = 16
    order: list[str] = []
    real_fsync = os.fsync
    monkeypatch.setattr(
        os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1]
    )

    original_write_state = media._write_state

    def record_state(*args):
        order.append(f"checkpoint:{args[-1]}")
        original_write_state(*args)

    monkeypatch.setattr(media, "_write_state", record_state)

    await download_media(fake, source, "main", output=str(target))

    checkpoint_16 = order.index("checkpoint:16")
    assert order[checkpoint_16 - 1] == "fsync"


class FakeParallelTelegram(FakeDownloadTelegram):
    def __init__(self):
        super().__init__([])
        self.message.file.size = 2 * 512 * 1024

    async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
        self.iter_download_calls.append(
            {"media": media, "offset": offset, "request_size": request_size, **kwargs}
        )
        yield bytes([65 + offset // (512 * 1024)]) * (512 * 1024)


def _cross_filesystem_publish(monkeypatch) -> list[tuple[Path, Path]]:
    """Make every `.part` rename look like a cross-filesystem move (EXDEV)."""
    real_replace = os.replace
    renames: list[tuple[Path, Path]] = []

    def fake_replace(src, dst, **kwargs):
        renames.append((Path(src), Path(dst)))
        if str(src).endswith(".part"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", fake_replace)
    return renames


async def test_download_publishes_onto_another_filesystem(tmp_path, monkeypatch):
    source = MediaSource("@channel", 42, None)
    target = tmp_path / "external" / "out.bin"
    fake = FakeDownloadTelegram([b"abc", b"def"])
    _cross_filesystem_publish(monkeypatch)

    result = await download_media(fake, source, "main", output=str(target))

    assert target.read_bytes() == b"abcdef"
    assert result["bytes"] == 6
    assert list(target.parent.iterdir()) == [target]
    state_path, part_path = _state_paths(source)
    assert not part_path.exists()
    assert not state_path.exists()


def _killed_parallel_transfer(source: MediaSource, destination: Path) -> Path:
    """Leave what a signal-killed parallel transfer leaves behind."""
    state_path, part_path = _state_paths(source)
    part_path.parent.mkdir(parents=True, exist_ok=True)
    part_path.write_bytes(b"scattered stripes")
    state_path.write_text(
        json.dumps(
            {
                "source": _source_label(source),
                "destination": str(destination),
                "offset": 0,
                "resumable": False,
            }
        )
    )
    return part_path


async def test_parallel_download_restarts_after_a_killed_transfer(tmp_path):
    source = MediaSource("@channel", 42, None)
    target = tmp_path / "out.bin"
    part_path = _killed_parallel_transfer(source, target)

    result = await download_media(
        FakeParallelTelegram(), source, "main", output=str(target), parallel=2
    )

    assert target.read_bytes() == b"A" * (512 * 1024) + b"B" * (512 * 1024)
    assert result["resumed"] is False
    assert not part_path.exists()


async def test_private_link_scans_dialogs_and_validates_channel():
    entity = make_channel(3817664407)
    message = type("Message", (), {"id": 878, "media": object()})()

    class FakeTelegram:
        async def iter_dialogs(self):
            yield type("Dialog", (), {"entity": entity})()

        async def get_input_entity(self, requested_entity):
            assert requested_entity is entity
            return "input-channel"

        async def __call__(self, request):
            assert request.id == ["input-channel"]

        async def get_messages(self, requested_entity, ids):
            assert requested_entity is entity
            assert ids == 878
            return message

    resolved_entity, target = await resolve_message(
        FakeTelegram(), MediaSource(None, 878, 3817664407), "main"
    )
    assert resolved_entity is entity
    assert target.media is message.media


async def test_private_link_without_dialog_names_account():
    class FakeTelegram:
        async def iter_dialogs(self):
            if False:
                yield None

    with pytest.raises(NotFoundError, match="account 'main' lacks access"):
        await resolve_message(FakeTelegram(), MediaSource(None, 8, 7), "main")


async def test_private_link_ignores_a_user_with_the_same_id():
    """t.me/c/<id> names a channel; a user whose id collides is not that peer."""
    entity = make_user(3817664407)

    class FakeTelegram:
        async def iter_dialogs(self):
            yield type("Dialog", (), {"entity": entity})()

        async def get_input_entity(self, requested_entity):
            raise AssertionError("a user must never be validated as a channel")

    with pytest.raises(NotFoundError, match="account 'main' lacks access"):
        await resolve_message(
            FakeTelegram(), MediaSource(None, 878, 3817664407), "main"
        )


async def test_private_link_channel_validation_names_account_on_denial():
    entity = make_channel(7)

    class FakeTelegram:
        async def iter_dialogs(self):
            yield type("Dialog", (), {"entity": entity})()

        async def get_input_entity(self, requested_entity):
            return "input-channel"

        async def __call__(self, request):
            raise telethon_errors.ChannelPrivateError(request=None)

    with pytest.raises(NotFoundError, match="account 'main' lacks access"):
        await resolve_message(FakeTelegram(), MediaSource(None, 8, 7), "main")


async def test_resolve_message_rejects_missing_media():
    entity = type("Entity", (), {"id": 12})()
    message = type("Message", (), {"id": 42, "media": None})()

    class FakeTelegram:
        async def get_entity(self, chat):
            return entity

        async def get_messages(self, requested_entity, ids):
            return message

    with pytest.raises(NotFoundError, match="downloadable media"):
        await resolve_message(FakeTelegram(), MediaSource("@channel", 42, None), "main")
