import asyncio
import base64
import hashlib
import os

import pytest
from conftest import NOW, USERS, Fake, message
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t
from test_local import door, run  # noqa: F401

from telex import local, server, tg

LARGE = b"".join(bytes([n]) * tg.PIECE for n in range(22)) + b"end"


class Telegram(Fake):
    """The account with its own _call, and behind it a line that fails as told."""

    def __init__(self):
        super().__init__()
        self.pieces, self.troubles, self.now_up, self.most_up = {}, {}, 0, 0
        self.tries = 0

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        if isinstance(request, (f.upload.SaveBigFilePartRequest, f.upload.SaveFilePartRequest)):
            return await tg.Account._call(self, self, request)
        return await super().__call__(request)

    def send(self, r, ordered=False):
        return asyncio.ensure_future(self.take(r))

    async def take(self, r):
        self.tries += 1
        self.now_up += 1
        self.most_up = max(self.most_up, self.now_up)
        await REST(0.02)  # longer than it takes to read a piece
        self.now_up -= 1
        if troubles := self.troubles.get(r.file_part):
            raise troubles.pop(0)
        self.pieces[r.file_part] = r.bytes
        return True


REST = asyncio.sleep


@pytest.fixture
def telegram(monkeypatch):
    async def soon(*_):
        await REST(0)
    monkeypatch.setattr("telethon.client.users.asyncio.sleep", soon)
    return Telegram()


async def up(a, data):
    tg.ERRAND.set(tg.Errand.CHANGE)
    (tg.FILES / ("k" * 43)).write_bytes(data)
    return await a.uploaded({"name": "Эфир.mp4", "token": "k" * 43})


@pytest.fixture(autouse=True)
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    tg.FILES.mkdir()
    return tg.FILES


async def test_a_large_file_goes_in_large_pieces_side_by_side(telegram):
    file = await up(telegram, LARGE)
    assert isinstance(file, t.InputFileBig) and (file.name, file.parts) == ("Эфир.mp4", 23)
    assert b"".join(telegram.pieces[n] for n in range(file.parts)) == LARGE
    assert telegram.tries == 23 and telegram.most_up == tg.LANES


@pytest.mark.parametrize("held", ["on the disk", "in memory"])
async def test_a_small_file_goes_side_by_side_too(telegram, held):
    small = LARGE[-9 * tg.PIECE:]
    if held == "on the disk":
        file = await up(telegram, small)
    else:
        file = await telegram.uploaded({"name": "Эфир.mp4", "base64": base64.b64encode(small).decode()})
    assert isinstance(file, t.InputFile) and (file.name, file.parts) == ("Эфир.mp4", 9)
    assert file.md5_checksum == hashlib.md5(small).hexdigest()
    assert b"".join(telegram.pieces[n] for n in range(file.parts)) == small
    assert telegram.tries == 9 and telegram.most_up == tg.LANES


@pytest.mark.parametrize("trouble", [
    errors.TimedOutError(None, "Timeout", 503),
    errors.FloodPremiumWaitError(None, 3),
    errors.FloodWaitError(None, 3),
    ConnectionError(),
    TimeoutError(),
], ids=lambda e: type(e).__name__)
async def test_a_piece_that_did_not_get_through_is_sent_again(telegram, trouble):
    telegram.troubles = {7: [trouble, trouble]}
    file = await up(telegram, LARGE)
    assert b"".join(telegram.pieces[n] for n in range(file.parts)) == LARGE


@pytest.mark.parametrize("trouble", [errors.FloodWaitError(None, 900), ConnectionError(), errors.FilePartsInvalidError(None)],
                         ids=lambda e: type(e).__name__)
async def test_a_trouble_that_stays_ends_the_upload(telegram, trouble):
    telegram.troubles = {7: [trouble] * 1000}
    with pytest.raises(type(trouble)):
        await up(telegram, LARGE)
    tries = telegram.tries
    await REST(0.01)
    assert telegram.tries == tries < 200


async def test_a_file_that_changes_on_the_way_is_not_sent(telegram, files):
    take = telegram.take

    async def meanwhile(r):
        if r.file_part == 9:
            with (files / ("k" * 43)).open("r+b") as other:
                other.write(b"another")
            os.utime(files / ("k" * 43), ns=(1, 1))
        return await take(r)
    telegram.take = meanwhile
    with pytest.raises(tg.api.Refused, match="changed"):
        await up(telegram, LARGE)


@pytest.mark.parametrize("fail", [None, errors.ChatWriteForbiddenError(None)])
async def test_nothing_of_a_sent_file_stays_on_the_disk(door, monkeypatch, capsys, fail):  # noqa: F811
    account, state = door

    async def sent(peer, file, **_):
        assert file.name == "a.txt"
        if fail:
            raise fail
        return message(5, 101, "")
    monkeypatch.setattr(account, "send_file", sent)
    paper = state / "a.txt"
    paper.write_text("привет")
    code = await run(monkeypatch, "send", "chat=@masha", f"files={paper}")
    assert code == bool(fail), capsys.readouterr().err
    assert not list(tg.FILES.iterdir()) and paper.read_text() == "привет"


async def test_one_file_that_cannot_be_read_leaves_nothing_of_the_others(door, monkeypatch, capsys):  # noqa: F811
    account, state = door
    (state / "a.txt").write_text("привет")
    assert await run(monkeypatch, "send", "chat=@masha", f"files={state / 'a.txt'},{state / 'none.txt'}") == 1
    assert "cannot read" in capsys.readouterr().err and not account.done and not list(tg.FILES.iterdir())


async def test_a_large_local_file_takes_no_second_place_on_the_disk(tmp_path):
    (tmp_path / "a.mp4").write_bytes(LARGE)
    lent = tg.FILES / local.upload(tmp_path / "a.mp4")["token"]
    assert lent.samefile(tmp_path / "a.mp4")


class Albums(Telegram):
    """Gives every file a place, the first ones last, and remembers what album came in the end."""

    broken = ""

    async def __call__(self, r, *a, **k):
        if isinstance(r, f.messages.UploadMediaRequest):
            self.sent.append(r)
            name = r.media.file.name
            self.now_up += 1
            self.most_up = max(self.most_up, self.now_up)
            await REST(0.04 - 0.01 * int(name[0]))
            self.now_up -= 1
            if name == self.broken:
                raise errors.MediaInvalidError(r)
            made = t.Photo(int(name[0]), 1, b"", NOW, [], 2) if name.endswith("jpg") else t.Document(
                int(name[0]), 1, b"", NOW, "text/plain", 1, 2, [])
            return t.MessageMediaPhoto(photo=made) if name.endswith("jpg") else t.MessageMediaDocument(document=made)
        if isinstance(r, f.messages.SendMultiMediaRequest):
            self.sent.append(r)
            return t.Updates([u for n, x in enumerate(r.multi_media, 50) for u in (
                t.UpdateMessageID(n, x.random_id), t.UpdateNewMessage(message(n, 101, x.message), 1, 1))], USERS, [], NOW, 0)
        return await super().__call__(r, *a, **k)


def album(account):
    mcp = MCPServer("x")
    server.register(mcp, server.Telex([account], "http://x"))
    files = [{"name": f"{n}.{end}", "text": "а"} for n, end in enumerate(("jpg", "txt", "jpg", "txt"))]
    return mcp.call_tool("send", {"chat": "101", "text": "подпись", "files": files})


async def test_the_files_of_an_album_go_side_by_side_and_keep_their_order(monkeypatch):
    a = Albums()
    monkeypatch.setattr(server, "audit", lambda *_: None)
    await album(a)
    [sent] = [r for r in a.sent if isinstance(r, f.messages.SendMultiMediaRequest)]
    assert [x.media.id.id for x in sent.multi_media] == [0, 1, 2, 3]
    assert [type(x.media) for x in sent.multi_media] == [t.InputMediaPhoto, t.InputMediaDocument] * 2
    assert "подпись" in [x.message for x in sent.multi_media]
    assert a.most_up == 4 and sum(isinstance(r, f.messages.UploadMediaRequest) for r in a.sent) == 4


async def test_an_album_with_a_bad_file_is_not_sent(monkeypatch):
    a = Albums()
    a.broken = "2.jpg"
    monkeypatch.setattr(server, "audit", lambda *_: None)
    with pytest.raises(ToolError):
        await album(a)
    assert not any(isinstance(r, f.messages.SendMultiMediaRequest) for r in a.sent)
