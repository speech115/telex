import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest
from conftest import HISTORY, NOW, Fake, message
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from telethon.tl import types as t

from telex import api, history, local, memory, news, pictures, server, tg, watch

LATER = "2099-01-01T00:00:00+00:00"


def row(id, text="", chat=101, **more):
    return {"chat_id": chat, "id": id, "date": LATER, "from_id": 101, "text": text} | more


@pytest.fixture
def two(monkeypatch):
    monkeypatch.setattr(memory.Memory, "clock", 0)
    pair = Fake(), Fake()
    pair[1].alias = "work"
    return pair


@pytest.fixture
def ask(two, monkeypatch):
    monkeypatch.setattr(server, "get_access_token", lambda: AccessToken(token="t", client_id="c", scopes=[]))
    monkeypatch.setattr(server, "audit", lambda *_: None)
    mcp = MCPServer("x")
    server.register(mcp, server.Telex(list(two), "http://x"))

    async def ask(name, **args):
        return json.loads(local.bare(local.said(await mcp.call_tool(name, args))))
    return ask


async def test_a_batch_remembers_in_which_account_a_chat_was_read(ask, monkeypatch):
    await ask("batch", calls=[{"tool": "read", "args": {"chat": "@masha", "account": "work"}}])
    monkeypatch.setitem(HISTORY, 101, [message(3, 101, "я уже ответил"), *HISTORY[101]])
    with pytest.raises(Exception, match="nothing was sent"):
        await ask("send", chat="@masha", text="буду", account="work")
    assert (await ask("send", chat="@masha", text="буду"))["sent_to"]


def ids(answer):
    return [m["id"] for part in answer["news"] for m in part["messages"]]


async def since(accounts, after, wait=0, settle=0, limit=99, **wish):
    at = news.places(str(after), ["main", "work"])
    at, told, more = await news.since(list(accounts), at, wait, settle, limit, **wish)
    return news.cursor(at), [(a.alias, m["what"], m["id"]) for a, m in told], more


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize("after", ["0", 0])
async def test_an_empty_page_cannot_advance_the_cursor(ask, two, limit, after):
    two[0].log.add([row(1, "one")])
    with pytest.raises(Exception, match="limit"):
        await ask("search", after=after, limit=limit, settle=0)
    assert ids(await ask("search", after=after, limit=1, settle=0)) == [1]


async def test_one_cursor_goes_through_all_accounts(two):
    a, b = two
    start, told, _ = await since(two, "now")
    assert not told
    a.log.add([row(1, "one")])
    b.log.add([row(1, "two")])
    a.log.add([row(2, "three"), row(3, "mine", from_id=7), row(5, "Login code: 1", chat=777000)])
    n, told, more = await since(two, start, limit=2)
    assert told == [("main", "new", 1), ("work", "new", 1)] and "more" in more
    n, told, more = await since(two, n)
    assert told == [("main", "new", 2)] and "more" not in more
    a.log.add([row(1, "one!", edited=LATER)])
    b.log.deleted([1], None)
    assert (await since(two, n))[1] == [("main", "edited", 1), ("work", "deleted", 1)]
    assert (await since(two, start, sender="me"))[1] == [("main", "new", 3)]
    assert (await since(two, start, query="thr* OR zebra"))[1] == [("main", "new", 2)]
    with pytest.raises(api.Refused):
        await since(two, start, chat="nobody at all")


async def test_a_cursor_of_one_account_hides_nothing_of_another(two, ask):
    a, b = two
    start = (await ask("search", after="now"))["next"]
    b.log.add([row(1, "for work")])
    a.log.add([row(2, "for main")])
    one = await ask("search", after=start, settle=0, account="main")
    assert ids(one) == [2]
    other = await ask("search", after=one["next"], settle=0, account="work")
    assert ids(other) == [1]
    assert await ask("search", after=other["next"], settle=0) == {"next": a.log.head(), "news": []}


async def test_an_account_that_does_not_know_the_chat_is_named_and_waited_for(two, ask):
    a, b = two
    b.names, b.named_at, b.looked_at = {}, time.time(), time.time()
    start = (await ask("search", after="now"))["next"]
    b.log.add([row(1, "for work")])
    a.log.add([row(2, "for main")])
    one = await ask("search", after=start, settle=0, chat="Маша Фёдорова")
    assert ids(one) == [2] and "matches no chat" in one["left_out"]["work"]
    b.names = a.names
    assert ids(await ask("search", after=one["next"], settle=0, chat="Маша Фёдорова")) == [1]


async def test_news_that_are_too_long_come_in_parts(two, ask):
    asked = asyncio.create_task(ask("search", after="now", wait=30, settle=0))
    await asyncio.sleep(0.1)
    two[0].log.add([row(i, "я" * 4000) for i in range(1, 10)])
    got, answer = [], await asked
    while ids(answer):
        got += ids(answer)
        answer = await ask("search", after=answer["next"], settle=0)
    assert got == list(range(1, 10))


async def test_news_count_as_read_and_nothing_else_does(two, ask, monkeypatch):
    start, old = (await ask("search", after="now"))["next"], HISTORY[101]
    two[0].log.add([row(10, "придёшь?")])
    start = (await ask("search", after=start, settle=0))["next"]
    monkeypatch.setitem(HISTORY, 101, [message(11, 101, "да, в 7"), message(10, 101, "придёшь?"), *old])
    with pytest.raises(Exception, match="nothing was sent.*да, в 7"):
        await ask("send", chat="@masha", text="не знаю")
    two[0].log.add([row(12, "отлично")])
    assert ids(await ask("search", after=start, settle=0, account="main")) == [12]
    monkeypatch.setitem(HISTORY, 101, [message(12, 101, "отлично"), *HISTORY[101]])
    assert (await ask("send", chat="@masha", text="до встречи"))["messages"]


async def test_an_old_message_that_was_found_does_not_count_the_newer_as_read(two, ask, monkeypatch):
    await ask("read", chat="@masha")
    monkeypatch.setitem(HISTORY, 101, [message(3, 101, "я уже ответил"), *HISTORY[101]])
    two[0].latest[101] = (NOW, 3, True)
    assert (await ask("search", query="счёт", local=True))["messages"]
    with pytest.raises(Exception, match="nothing was sent.*я уже ответил"):
        await ask("send", chat="@masha", text="буду")


async def test_an_old_cursor_is_told_and_a_future_one_refused(two):
    assert "news are kept from" in (await since(two, "2020-01-01"))[2]["note"]
    assert "note" not in (await since(two, "now"))[2]
    with pytest.raises(api.Refused, match="future"):
        await since(two, memory.now_ms() + 10**9)


@pytest.mark.parametrize("ahead", [0, 50_000])
async def test_it_waits_for_silence_but_not_for_ever(two, monkeypatch, ahead):
    start, elapsed = memory.now_ms(), 0
    incoming = iter(range(1, 5))

    async def advance(seconds):
        nonlocal elapsed
        elapsed += round(seconds * 1000)
        assert elapsed < 10_000
        if i := next(incoming, None):
            two[0].log.add([row(i, "x")])

    monkeypatch.setattr(news, "STEP", 0.08)
    monkeypatch.setattr(news, "asyncio", SimpleNamespace(sleep=advance))
    monkeypatch.setattr(news, "time", SimpleNamespace(monotonic=lambda: elapsed / 1000))
    monkeypatch.setattr(memory, "now_ms", lambda: start + elapsed)
    monkeypatch.setattr(news, "now_ms", memory.now_ms)
    memory.Memory.clock = start + ahead
    n, told, _ = await since(two, "now", wait=5, settle=0.2)
    assert len(told) == 4 and 200 <= elapsed - 4 * 80 < 280

    incoming = iter(range(5, 200))
    began = elapsed
    n, told, _ = await since(two, n, wait=5, settle=0.15)
    deadline = (5000 if ahead else 80) + 3 * 150
    assert 1 < len(told) < 99 and deadline <= elapsed - began < deadline + 80

    incoming = iter(())
    began = elapsed
    assert (await since(two, n, wait=0.05))[1] == []
    assert 50 <= elapsed - began < 130


async def test_who_waits_is_let_go_when_the_service_stops(two, monkeypatch):
    monkeypatch.setattr(news, "LEAVING", asyncio.Event())
    start, *_ = await since(two, "now")
    asked = asyncio.create_task(since(two, start, wait=30))
    await asyncio.sleep(0.05)
    news.LEAVING.set()
    assert (await asyncio.wait_for(asked, 2))[1] == []


async def test_what_was_read_in_a_channel_is_not_news(two):
    a = two[0]
    a.kinds[-1000000000502] = "channel"
    start, *_ = await since(two, "now")
    a.log.add([row(1, "read by chance", chat=-1000000000502)])
    assert (await since(two, start))[1] == []
    a.log.channels = {-1000000000502}
    assert len((await since(two, start))[1]) == 1


class Stop(Exception):
    pass


def service(*answers):
    asked, left = [], list(answers)

    def ask(words):
        asked.append(dict(w.split("=", 1) for w in words[1:]))
        if not left:
            raise Stop
        a = left.pop(0)
        return a if isinstance(a, tuple) else (0, json.dumps(a).encode())

    return asked, ask


def batch(n, *texts):
    return {"next": n, "news": [{"messages": [{"text": x} for x in texts]}] if texts else []}


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(watch.time, "sleep", lambda _: None)


@pytest.mark.skipif(os.name == "nt", reason="the command here is for a Unix shell")
def test_a_batch_comes_as_it_was_until_the_command_takes_it(tmp_path, monkeypatch):
    out, pauses = tmp_path / "out", []
    command = f"cat >> {out}; test -e {tmp_path}/fine"

    def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 3:
            raise Stop
    monkeypatch.setattr(watch.time, "sleep", pause)
    asked, ask = service(batch(5), batch("5/main:9", "a"))
    with pytest.raises(Stop):
        watch.main(["--run", command, "--name", "bot", "chat=@x"], ask, str(tmp_path))
    assert [q["after"] for q in asked] == ["now", "5"] and out.read_text().count('"a"') == 3 and pauses == [1, 2, 4]
    assert (tmp_path / "watch/bot").read_text() == "5\n"
    (tmp_path / "fine").touch()
    asked, ask = service((3, b""), (1, b"the service went away"), batch(12))
    with pytest.raises(Stop):
        watch.main(["--run", command, "--name", "bot", "chat=@x"], ask, str(tmp_path))
    assert [q["after"] for q in asked] == ["5/main:9"] * 3 + ["12"] and asked[0]["chat"] == "@x"
    assert out.read_text().count('"a"') == 4 and (tmp_path / "watch/bot").read_text() == "12\n"


def test_the_same_bot_runs_once_and_others_beside_it(tmp_path):
    first = watch.Place(str(tmp_path), "bot")
    with pytest.raises(SystemExit, match="runs already"):
        watch.Place(str(tmp_path), "bot")
    watch.Place(str(tmp_path), "other")
    assert first.read() == ""


def test_lines_keep_the_marks_unless_told_otherwise(tmp_path, capsys):
    marked = (0, "⟦ab⟧{\"next\": 3, \"news\": [{\"messages\": []}]}⟦/ab⟧\n".encode())
    for more, begins in ((), "⟦"), (("--plain",), "{"):
        with pytest.raises(Stop):
            watch.main(["after=2", *more], service(marked)[1], str(tmp_path))
        assert capsys.readouterr().out.startswith(begins)
    assert watch.main(["kind=x"], lambda _: (1, b"no such word\n"), str(tmp_path)) == 1


class Album(Fake):
    online = True

    async def get_messages(self, peer, ids):
        photo = t.MessageMediaPhoto(photo=t.Photo(1, 1, b"", NOW, [], 2))
        return t.Message(id=ids, peer_id=t.PeerUser(101), date=NOW, message="", media=photo)

    async def fetch(self, m, path):
        path.write_bytes(b"the same receipt" if m.id < 3 else b"another %d" % m.id)


async def test_words_in_pictures_are_read_once_for_each_file(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    a, runs = Album(), tmp_path / "runs"
    a.log.add([row(i, media="photo") for i in (1, 2, 3)] + [row(4, media="photo", date="2020-01-01T00:00:00+00:00")])
    lane = history.Lane(a, history.USUAL | {"pace": 0})
    a.quiet = -9
    code = f"import sys; open({str(runs)!r}, 'a').write('x'); d = open(sys.argv[1]).read(); print('Квитанция за свет') if 'receipt' in d else sys.exit(1)"
    command = [sys.executable, "-c", code, "{file}"]
    n = a.log.head()
    assert await pictures.look(lane, command, history=False) == 3 and runs.read_text() == "xx"
    assert {m["id"] for m in a.log.search("квитанция", None, 9)} == {1, 2} and a.log.unfindable() == 0
    assert [m["what"] for _, m in (await news.since([a], {"main": n}, 0, 0, 9))[1]] == ["heard", "heard"]
    assert await pictures.look(lane, command, history=False) == 0 and not list((tmp_path / "files").iterdir())
    assert await pictures.look(lane, command, history=True) == 1
    a.log.add([row(9, media="photo")])
    with pytest.raises(FileNotFoundError):
        await pictures.look(lane, ["/no/such/program"], history=False)
    assert await pictures.look(lane, command, history=False) == 1
    assert await pictures.keep(lane, None) is None and await pictures.keep(lane, {}) is None


@pytest.mark.parametrize("meanwhile", [False, True])
async def test_another_picture_in_the_same_message_has_words_of_its_own(tmp_path, monkeypatch, meanwhile):
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    a, shown = Album(), ["сто"]
    replaced = lambda: (a.log.add([row(1, media="photo", edited=LATER)], live=True), shown.append("двести"))

    async def recognise(command, path):
        words = shown[-1]
        if meanwhile and len(shown) == 1:
            replaced()
        return words, "test"

    async def fetch(m, path):
        path.write_text(shown[-1])
    monkeypatch.setattr(pictures, "recognise", recognise)
    monkeypatch.setattr(a, "fetch", fetch)
    a.log.add([row(1, media="photo")])
    lane = history.Lane(a, history.USUAL | {"pace": 0})
    a.quiet = -9
    await pictures.look(lane, ["x"], history=False)
    if not meanwhile:
        assert a.log.search("сто", None, 9)
        replaced()
    assert not a.log.search("сто", None, 9) and "picture_text" not in a.log.voiced([row(1, media="photo")])[0]
    await pictures.look(lane, ["x"], history=False)
    assert a.log.search("двести", None, 9) and not a.log.search("сто", None, 9)


async def test_the_next_picture_comes_while_the_program_reads_and_the_program_runs_one_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    a, seen, inside = Album(), [], []
    reading, came = asyncio.Event(), asyncio.Event()

    async def recognise(command, path):
        inside.append(1)
        seen.append(f"reads {len(inside)}")
        reading.set()
        await asyncio.wait_for(came.wait(), 5)  # the first one goes on until the next picture is here
        inside.pop()
        return "слово", "test"

    async def fetch(m, path):
        if seen:
            await asyncio.wait_for(reading.wait(), 5)
        seen.append(f"fetches {m.id}, {len(inside)} inside")
        if inside:
            came.set()
        path.write_bytes(b"%d" % m.id)
    monkeypatch.setattr(pictures, "recognise", recognise)
    monkeypatch.setattr(a, "fetch", fetch)
    a.log.add([row(i, media="photo") for i in (1, 2, 3)])
    lane = history.Lane(a, history.USUAL | {"pace": 0})
    a.quiet = -9
    assert await pictures.look(lane, ["x"], history=False) == 3
    assert any(x.endswith("1 inside") for x in seen) and seen.count("reads 1") == 3
    assert len(a.log.search("слово", None, 9)) == 3 and not list((tmp_path / "files").iterdir())


async def test_a_pause_that_telegram_asks_for_keeps_the_words_already_being_read(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    a, asked = Album(), []

    async def recognise(command, path):
        await asyncio.sleep(0.02)
        return "слово", "test"

    async def fetch(m, path):
        path.write_bytes(b"%d" % m.id)
        asked.append(m.id)
        if len(asked) == 2:
            raise tg.errors.FloodWaitError(None, 30)
    monkeypatch.setattr(pictures, "recognise", recognise)
    monkeypatch.setattr(a, "fetch", fetch)
    a.log.add([row(i, media="photo") for i in (1, 2, 3)])
    lane = history.Lane(a, history.USUAL | {"pace": 0})
    a.quiet = -9
    with pytest.raises(tg.errors.FloodWaitError):
        await pictures.look(lane, ["x"], history=False)
    assert len(a.log.search("слово", None, 9)) == 1 and not list((tmp_path / "files").iterdir())
