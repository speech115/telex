import asyncio
import os
import time
from types import SimpleNamespace

import pytest
from conftest import NOW, Fake
from mcp.server.mcpserver import MCPServer
from telethon.tl import types as t
from test_voice import row, spoken
from test_voice import server as speech

from telex import attachments, server, tg, voice


def photo(id=1, user=101, out=False, once=None, picture=9):
    media = t.MessageMediaPhoto(photo=t.Photo(picture, 1, b"", NOW, [t.PhotoSize("x", 9, 9, 100)], 2), ttl_seconds=once)
    return t.Message(id=id, peer_id=t.PeerUser(user), from_id=None, date=tg.datetime.now(tg.UTC), message="", media=media, out=out)


class Sender(Fake):
    def __init__(self):
        super().__init__()
        self.there, self.fetched = {}, []

    async def get_messages(self, peer, ids):
        return self.there.get(ids)

    async def fetch(self, m, path):
        self.fetched.append(m.id)
        path.write_bytes(b"file %d" % m.id)

    async def comes(self, m):
        m._finish_init(self, {}, None)
        self.there[m.id] = m
        await self._seen(SimpleNamespace(message=m, chat_id=m.chat_id, chat=None))


@pytest.fixture
def shelf(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    monkeypatch.setattr(tg, "KEPT", tmp_path / "kept")
    a = Sender()
    shelf = attachments.Shelf(a, attachments.USUAL)
    a.on_came = shelf.came
    return shelf


async def settled(shelf):
    await asyncio.gather(*shelf.works.values())


async def test_a_photo_deleted_at_once_can_still_be_opened(shelf):
    a = shelf.a
    await a.comes(photo())
    a.gone([1], None)
    del a.there[1]
    await settled(shelf)
    mcp = MCPServer("x")
    server.register(mcp, server.Telex([a], "http://x"))
    got = await mcp.call_tool("file", {"chat": "101", "message_id": 1})
    assert got.content[0].type == "image" and not list(shelf.folder.glob("*.part"))


async def test_only_what_people_send_and_may_be_kept_is_saved(shelf):
    a = shelf.a
    a.kinds[102] = "bot"
    for m in (photo(1, out=True), photo(2, once=30), photo(3, user=102), spoken(4, size=60 << 20),
              t.Message(5, t.PeerUser(101), date=NOW, message="слова")):  # fmt: skip
        await a.comes(m)
    await a.comes(photo(6))
    await a.comes(photo(6))
    await settled(shelf)
    assert a.fetched == [6]


async def test_another_picture_in_a_message_does_not_replace_the_first(shelf):
    for picture in (1, 2):
        await shelf.a.comes(photo(picture=picture))
        await settled(shelf)
    assert len(list(shelf.folder.iterdir())) == 2


async def test_what_came_while_telex_was_down_is_fetched(shelf):
    a = shelf.a
    for id in (1, 2):
        m = photo(id)
        m._finish_init(a, {}, None)
        a.there[id] = m
        a.log.add([tg.brief(m) | {"from_id": 101}], live=True)
    a.gone([2], None)
    await shelf.missed()
    await shelf.missed()
    assert a.fetched == [1]


async def test_old_files_go_and_those_of_deleted_messages_stay(shelf):
    a = shelf.a
    for id in (1, 2, 3):
        await a.comes(photo(id))
    await settled(shelf)
    a.gone([2], None)
    for id in (1, 2):
        os.utime(attachments.find("main", 101, id), (time.time() - 15 * 86_400,) * 2)
    shelf.tidy()
    assert [bool(attachments.find("main", 101, id)) for id in (1, 2, 3)] == [False, True, True]


async def test_a_deleted_voice_message_is_still_heard(shelf, monkeypatch):
    a = shelf.a

    async def fetch(m, path):
        path.write_bytes(b"sound")
    monkeypatch.setattr(a, "fetch", fetch)
    await a.comes(spoken(1))
    await settled(shelf)
    a.gone([1], None)
    del a.there[1]
    assert await voice.catch_up(a, speech()) == 1 and row(a)[0] == "done"


def test_the_folder_can_be_entered_whatever_the_umask(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "KEPT", tmp_path / "kept")
    old = os.umask(0o177)
    try:
        shelf = attachments.Shelf(Sender(), attachments.USUAL)
        (shelf.folder / "x").write_bytes(b"x")
    finally:
        os.umask(old)


def test_the_settings_are_read_with_care():
    assert attachments.rules({}) is None and attachments.rules({"attachments": False}) is None
    assert attachments.rules({"attachments": {"days": 3}}) == {"days": 3, "largest_mb": 50}
    with pytest.raises(SystemExit, match="dayz"):
        attachments.rules({"attachments": {"dayz": 3}})
