import asyncio
import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from takeover import adopt, write
from takeover import state as old_state
from telethon.tl import functions as f
from telethon.tl import types as t
from test_clone import COPIED_GROUP, GROUP, HERE, NOW, THERE, Telegram, channel, photo, post, repeated_post

from telex import clone, clones, lookup


class Whole(Telegram):
    hidden = 0

    def __init__(self, groups=None):
        super().__init__(channel())
        self.groups = groups or {}
        there = self.chats[THERE]
        for number, i in enumerate((2, 4, 5, 6, 8), 2):
            m = self.chats[HERE][i]
            there[number] = post(number, m.message, peer=THERE, entities=m.entities,
                                 media=m.media, grouped_id=m.grouped_id, pinned=m.pinned)
        there[7] = post(7, "правка: другая программа дописал", peer=THERE)
        there[3].media = photo(999)

    async def get_me(self):
        return SimpleNamespace(id=7)

    async def __call__(self, r):
        if isinstance(r, f.channels.GetFullChannelRequest):
            linked = self.groups.get(getattr(r.channel, "channel_id", r.channel))
            return SimpleNamespace(chats=[], full_chat=SimpleNamespace(linked_chat_id=linked, about="", chat_photo=None))
        if isinstance(r, f.channels.GetSendAsRequest):
            return t.channels.SendAsPeers([t.SendAsPeer(t.PeerChannel(THERE))], [], [])
        return await super().__call__(r)


PAIRS = {2: 2, 4: 3, 5: 4, 6: 5, 8: 6}


def strangers_among_the_comments():
    tg = Whole({HERE: GROUP, THERE: COPIED_GROUP})
    tg.chats[GROUP] = {1: repeated_post(1, GROUP, HERE, 2), 2: post(2, "первый", peer=GROUP), 3: post(3, "второй", peer=GROUP)}
    tg.chats[COPIED_GROUP] = {i: post(i, f"чужое {i}", peer=COPIED_GROUP) for i in range(1, 6)}
    return tg


@pytest.fixture
def old(tmp_path):
    return old_state(tmp_path / "old.db", PAIRS, top=9)


@pytest.fixture
def both(tmp_path):
    """The same channel with a comment, and the old copy of both."""
    tg = Whole({HERE: GROUP, THERE: COPIED_GROUP})
    for chat, home_of, text in ((GROUP, HERE, "класс"), (COPIED_GROUP, THERE, "Аня (@anya): класс")):
        tg.chats[chat] = {1: repeated_post(1, chat, home_of, 2),
                          2: post(2, text, peer=chat, reply_to=t.MessageReplyHeader(reply_to_msg_id=1))}
    tg.chats[GROUP][2]._sender = t.User(5, first_name="Аня")
    return tg, old_state(tmp_path / "both.db", PAIRS, comments=True, top=9)


@pytest.fixture
def home(tmp_path):
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


async def test_a_takeover_sends_nothing_and_names_every_loss(home, old):
    tg = Whole()
    result = (await adopt(tg, home, old))["posts"]
    assert not tg.sent and result["taken"] == 5
    assert result["left_out"] == {"service: MessageActionChannelCreate": 1,
                                  "the other program did not copy it": 2}
    ledger = clone.Ledger(home / f"clone-{HERE}-{THERE}.db")
    assert ledger.pairs() == PAIRS and not ledger.auto
    assert set(ledger.losses()) == {4, 6, 8} and "file" in ledger.losses()[4]
    with pytest.raises(clone.Stop, match="already"):
        await adopt(tg, home, old)


async def test_deleted_sources_keep_their_pairs_without_repairs(home, tmp_path):
    class ReadOnly(Whole):
        async def __call__(self, request):
            assert isinstance(request, f.channels.GetFullChannelRequest)
            return await super().__call__(request)

    tg = ReadOnly()
    tg.chats[HERE] = {1: post(1, media=photo(1))}
    tg.chats[THERE] = {1: post(1, peer=THERE, media=photo(2)), 3: post(3, peer=THERE),
                       4: t.MessageService(4, t.PeerChannel(THERE), action=t.MessageActionPinMessage())}
    pairs = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5}
    old = old_state(tmp_path / "old.db", pairs, top=5)
    await adopt(tg, home, old)
    book = clone.Ledger(home / "clone-1-2.db")
    assert book.pairs() == pairs and not book.left_out()
    before = list(book.db.iterdump())
    report = (await clones.sync(tg, home, HERE, THERE))["posts"]
    assert not report["ok"] and not report["different"] and not report["bytes_to_check"]
    assert report["outcomes"] == {"copied": 1, "deleted, copy missing": 2,
                                  "deleted, copy kept": 1, "deleted, copy unverified": 1}
    assert list(book.db.iterdump()) == before
    saved = json.loads((home / "proof-1-2.json").read_text())["posts"]
    assert saved["ids_by_outcome"] == {"deleted, copy missing": [2, 5], "deleted, copy kept": [3],
                                       "deleted, copy unverified": [4]}
    assert "ids_by_outcome" not in clones.listed(home)[0]["posts"]


@pytest.mark.parametrize("original", [
    pytest.param("f36f3f756728797438693a0f7db51872351e0feb18b332c9a191a04eccfd834e", id="old-without-renditions"),
    pytest.param("215efcf6f9155925250b14416944dbd4eb14e34a90de7bf2e675746ba06c3812", id="old-with-renditions"),
])
async def test_video_renditions_do_not_reopen_an_imported_file_loss(home, original):
    def doc(i):
        return t.Document(i, 0, b"", NOW, "video/mp4", 900, 4, [])

    tg = Whole()
    source = post(1, media=t.MessageMediaDocument(video=True, document=doc(5), alt_documents=[doc(6)]))
    tg.chats[HERE] = {1: source}
    tg.chats[THERE] = {2: post(2, peer=THERE, media=t.MessageMediaDocument(video=True, document=doc(7)))}
    book = clone.Ledger(home / "clone-1-2.db")
    book.begin(HERE, THERE, 0)
    book.owner = 7
    assert clone.mark(source) == clone.mark(post(1, media=t.MessageMediaDocument(video=True, document=doc(5))))
    write(book, {1: 2}, {}, {1: {"file": "uploaded anew"}}, {1: original})
    report = await clone.prove(tg, book)
    assert report.ok and not report.rehash and not report.different
    assert (await clones.sync(tg, home, HERE, THERE))["posts"]["ok"]
    assert not tg.edits and not tg.sent and book.marks() == {1: original}
    source.media.document = doc(8)
    assert (await clone.prove(tg, book)).rehash == {1}


async def test_file_checks_are_saved_by_id_but_not_published_in_status(home):
    tg = Whole()
    tg.chats[HERE] = {1: post(1, media=photo(1))}
    tg.chats[THERE] = {2: post(2, peer=THERE, media=photo(2))}
    book = clone.Ledger(home / "clone-1-2.db")
    book.begin(HERE, THERE, 0)
    book.owner = 7
    book.arrived({1: 2}, {"guess": clone.GUESS})
    await clones.sync(tg, home, HERE, THERE)
    saved = json.loads((home / "proof-1-2.json").read_text())["posts"]
    assert saved["check_bytes"] == [1] and not tg.edits and not tg.sent
    summary = clones.listed(home)[0]["posts"]
    assert summary["bytes_to_check"] == 1 and "check_bytes" not in summary


async def test_after_a_takeover_only_new_posts_and_edits_travel(home, old):
    tg = Whole()
    await adopt(tg, home, old)
    report = (await clones.sync(tg, home, HERE, THERE))["posts"]
    assert report["different"] == {} and report["extra_in_copy"] == 0 and not tg.edits
    pairs = clone.Ledger(home / f"clone-{HERE}-{THERE}.db").pairs()
    assert set(pairs) == {*PAIRS, 10, 11, 12, 13, 14} and min(pairs[i] for i in (10, 14)) > 7
    source = tg.chats[HERE]
    source[4].message = "исправлено"
    source[6].message = "ответ исправлен"
    report = (await clones.sync(tg, home, HERE, THERE))["posts"]
    assert tg.chats[THERE][3].message == "исправлено" and tg.chats[THERE][5].message == "ответ исправлен"
    assert report["different"] == {} and tg.edits == (3, 5)


async def test_a_copy_whose_record_was_lost_goes_on(home):
    tg = Whole()
    tg.chats[HERE][8].message = tg.chats[THERE][6].message = "чужое, но длинное: его ни с чем не спутать"
    report = (await clones.sync(tg, home, HERE, THERE))["posts"]
    ledger = clone.Ledger(home / f"clone-{HERE}-{THERE}.db")
    assert {i: ledger.pairs()[i] for i in PAIRS if i in ledger.pairs()} == PAIRS
    assert report["own_notes"] == 1 and tg.chats[THERE][7].message == "правка: другая программа дописал"


async def test_a_copy_of_unknown_origin_is_not_continued(home):
    tg = Whole()
    for i in PAIRS.values():
        tg.chats[THERE][i].message, tg.chats[THERE][i].media = f"чужое {i}", None
    before = len(tg.chats[THERE])
    with pytest.raises(clone.Stop, match="no record"):
        await clones.sync(tg, home, HERE, THERE)
    assert len(tg.chats[THERE]) == before and not list(home.glob("clone-*.db"))


async def test_comments_of_unknown_origin_do_not_stop_the_posts(home):
    tg = strangers_among_the_comments()
    before = dict(tg.chats[COPIED_GROUP])
    for text in ("свежий", "ещё один"):
        new = max(tg.chats[HERE]) + 1
        tg.chats[HERE][new] = post(new, text)
        result = await clones.sync(tg, home, HERE, THERE)
        copy = clone.Ledger(home / f"clone-{HERE}-{THERE}.db").pairs()[new]
        assert tg.chats[THERE][copy].message == text
        assert not result["comments"]["ok"] and "no record" in result["comments"]["missing"]
        assert json.loads((home / f"proof-{HERE}-{THERE}.json").read_text())["posts"]["ids"] == new
    assert tg.chats[COPIED_GROUP] == before and not list(home.glob("talk-*.db"))


async def test_no_ledger_is_left_open(home, monkeypatch):
    lines, connect = [], sqlite3.connect
    monkeypatch.setattr(clone.sqlite3, "connect", lambda *a, **k: lines.append(connect(*a, **k)) or lines[-1])

    def left_open():
        found = 0
        for line in lines:
            with contextlib.suppress(sqlite3.ProgrammingError):
                line.execute("SELECT 1")
                found += 1
        lines.clear()
        return found

    class Session:
        async def __aenter__(self):
            tg.get_dialogs = lambda: asyncio.sleep(0)
            return tg

        async def __aexit__(self, *_):
            pass

    tg = strangers_among_the_comments()
    monkeypatch.setattr(lookup, "reader", lambda account: Session())
    jobs = clones.Jobs(tg, home)
    clone.Ledger(home / "clone-8-9.db").db.close()
    await jobs.start(HERE, THERE, auto=True)
    await asyncio.gather(*jobs.tasks)
    assert not jobs.failed and lines and not left_open()
    tg.groups = {}
    tg.chats[HERE][15] = post(15, "свежий")
    await clones.fresh(jobs)
    assert lines and not left_open()
    await jobs.run(HERE, THERE, at_once=True)
    assert not jobs.failed and lines and not left_open()
    assert jobs.rows() and lines and not left_open()
    jobs.lost(-1000000000000 - HERE)
    await asyncio.gather(*jobs.tasks)
    assert not jobs.failed and lines and not left_open()
    tg.get_me = lambda: asyncio.sleep(0, SimpleNamespace(id=8))
    with pytest.raises(clone.Stop, match="another account"):
        await clones.Jobs(tg, home, sole=False).start(HERE, THERE)
    assert lines and not left_open()


async def test_a_takeover_that_fails_leaves_no_ledger(home, old):
    tg = Whole()
    tg.get_me = lambda: asyncio.sleep(0, SimpleNamespace(id=8))
    with pytest.raises(clone.Stop, match="another account"):
        await adopt(tg, home, old)
    assert not list(home.glob("clone-*.db"))


@pytest.mark.parametrize("where", ["reading", "putting in place"])
async def test_a_takeover_that_fails_at_the_comments_is_made_again(home, both, monkeypatch, where):
    (tg, old), rename, done = both, Path.replace, []

    def second_fails(path, to):
        done.append(to)
        return rename(path, to) if len(done) == 1 else os.stat(home / "no such file")
    real = tg.get_messages

    async def broken(peer, *a, **k):
        if peer == GROUP:
            raise ConnectionError
        return await real(peer, *a, **k)
    with monkeypatch.context() as m, pytest.raises(OSError):
        m.setattr(*(tg, "get_messages", broken) if where == "reading" else (Path, "replace", second_fails))
        await adopt(tg, home, old)
    assert not list(home.glob("clone-*.db"))
    assert {leg: r["taken"] for leg, r in (await adopt(tg, home, old)).items()} == {"posts": 5, "comments": 1}


async def test_old_comments_are_not_rewritten(home, both):
    tg, old = both
    await adopt(tg, home, old)
    await clones.sync(tg, home, HERE, THERE)
    copy, raw = tg.chats[COPIED_GROUP][2], tg.chats[GROUP][2]
    assert copy.message == "Аня (@anya): класс" and not tg.edits
    raw.message = "супер"
    await clones.sync(tg, home, HERE, THERE)
    assert copy.message == "Аня\nсупер"


async def test_a_new_comment_alone_makes_a_check_due(tmp_path, monkeypatch):
    (tmp_path / "proof-1-2.json").write_text(json.dumps({"posts": {"ids": 5}, "comments": {"ids": 7}}))
    newest = {1: 5, 9: 7}

    class Tops:
        async def get_input_entity(self, peer):
            return peer.channel_id

        async def get_messages(self, chat, limit):
            return [SimpleNamespace(id=newest[chat])]

    async def talk(client, channel):
        return 9
    monkeypatch.setattr(clone, "group", talk)
    assert not await clones.due(Tops(), tmp_path, 1, 2)
    newest[9] = 8
    assert await clones.due(Tops(), tmp_path, 1, 2)


async def test_status_auto_and_when_a_check_is_due(home, old, monkeypatch):
    tg = Whole()
    await adopt(tg, home, old)
    assert await clones.due(tg, home, HERE, THERE)
    await clones.sync(tg, home, HERE, THERE)
    assert not await clones.due(tg, home, HERE, THERE)
    tg.chats[HERE][15] = post(15, "свежий")
    assert await clones.due(tg, home, HERE, THERE)
    await clones.sync(tg, home, HERE, THERE)
    verdict = home / f"proof-{HERE}-{THERE}.json"
    os.utime(verdict, (time.time() - 2 * clones.DAY,) * 2)
    assert await clones.due(tg, home, HERE, THERE)

    class Session:
        async def __aenter__(self):
            tg.get_dialogs = lambda: asyncio.sleep(0)
            return tg

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(lookup, "reader", lambda account: Session())
    jobs = clones.Jobs(tg, home)
    assert await jobs.start(HERE, THERE, auto=True) == "started"
    assert await jobs.start(HERE, THERE) == "already running"
    assert jobs.rows()[0]["now"] == "waiting"
    await asyncio.gather(*jobs.tasks)
    [row] = jobs.rows()
    assert row["auto"] and row["source"] == -1000000000000 - HERE and "now" not in row and row["looked_at"]
    assert row["posts"]["ids"] == 15 and "different" not in row["posts"]
    tg.name = "open"
    await jobs.run(HERE, THERE)
    assert "private" in jobs.rows()[0]["failed"]
    tg.name = None
    await jobs.run(HERE, THERE)
    assert "failed" not in jobs.rows()[0]


async def test_a_refusal_before_the_first_post_is_shown(home, monkeypatch):
    class Closed:
        async def __aenter__(self):
            raise clone.Stop("the copy is not empty")

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(lookup, "reader", lambda account: Closed())
    jobs = clones.Jobs(None, home / "none")
    await jobs.run(HERE, THERE)
    [row] = jobs.rows()
    assert "not empty" in row["failed"] and row["source"] == -1000000000000 - HERE


def test_only_one_clone_runs_at_a_time(home):
    with clones.alone(home), pytest.raises(clone.Stop), clones.alone(home):
        pass


async def test_an_old_ledger_file_opens_as_before(tmp_path):
    db = sqlite3.connect(tmp_path / "c.db")
    db.executescript("CREATE TABLE clone(source INTEGER, copy INTEGER, base INTEGER);"
                     "INSERT INTO clone VALUES(1,2,3);")
    db.close()
    book = clone.Ledger(tmp_path / "c.db")
    assert book.chats == (1, 2, 3) and not book.auto and book.marks() == {}
    book.auto = True
    assert book.auto


async def test_the_tools_find_the_copy_and_refuse_a_second_one(home, account, monkeypatch):
    from mcp.server.mcpserver import MCPServer

    from telex import server

    monkeypatch.setattr(server, "STATE", home)
    app, mcp, asked = server.Telex([account], "http://x"), MCPServer("x"), []
    monkeypatch.setattr(clones.Jobs, "start", lambda _, *a: asyncio.sleep(0, asked.append(a) or "started"))
    server.register(mcp, app)
    team = str(-1000000000500)
    with pytest.raises(Exception, match="needs `copy`"):
        await mcp.call_tool("clone_run", {"source": team})
    clone.Ledger(home / "clone-500-600.db").begin(500, 600, 0)
    assert "started" in str(await mcp.call_tool("clone_run", {"source": team, "auto": True}))
    assert asked == [(500, 600, None, True, False)]
    with pytest.raises(Exception, match="already"):
        await mcp.call_tool("clone_run", {"source": team, "copy": "-1000000000500"})
    with pytest.raises(Exception, match="only channels"):
        await mcp.call_tool("clone_run", {"source": "@masha", "copy": team})
    assert "Команда" in str(await mcp.call_tool("clone_status", {}))


async def test_a_message_deep_under_service_ones_is_seen(home):
    tg = Whole()
    tg.chats[THERE] = {1: post(1, "личное", peer=THERE)} | {
        i: t.MessageService(i, t.PeerChannel(THERE), NOW, t.MessageActionPinMessage()) for i in range(2, 200)}  # fmt: skip
    with pytest.raises(clone.Stop, match="already holds"):
        await clones.book(tg, home / "clone-1-2.db", HERE, THERE)
