import asyncio
import json
import re

import pytest
from conftest import HISTORY, Fake, message
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer

from telex import batch, news, server


@pytest.fixture
def ask():
    account, mcp = Fake(), MCPServer("x")
    server.register(mcp, server.Telex([account], "http://x"))

    async def ask(*calls):
        [part] = (await mcp.call_tool("batch", {"calls": [{"tool": tool, "args": args} for tool, args in calls]})).content
        return json.loads(re.sub(r"⟦/?\w+⟧", "", part.text))["answers"]
    ask.account, ask.mcp = account, mcp
    return ask


async def test_one_that_fails_does_not_spoil_the_others(ask):
    got = await ask(("read", {"chat": "@masha"}), ("read", {"chat": "Никто"}), ("read", {"limit": 5}), ("search", {"query": "счёт"}))
    assert [("result" in x, x["tool"]) for x in got] == [(True, "read"), (False, "read"), (False, "read"), (True, "search")]
    assert "matches no chat" in got[1]["error"] and got[0]["result"]["messages"]


async def test_a_batch_changes_nothing(ask):
    writes = [("send", {"chat": "me", "text": "x"}), ("act", {"action": "pin", "args": {}}), ("do", {"method": "messages.readHistory"}),
              ("draft_message", {"chat": "me", "text": "x"}), ("clone_run", {"source": "me"}), ("file", {}), ("batch", {"calls": []}),
              ("get", {"method": "messages.sendMessage", "args": {"peer": "me", "message": "x"}})]  # fmt: skip
    assert all("error" in x for x in await ask(*writes)) and not ask.account.sent


async def test_they_run_side_by_side(ask, monkeypatch):
    running, most, plain = 0, 0, ask.account.page

    async def slow(*a, **k):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        return await plain(*a, **k)
    monkeypatch.setattr(ask.account, "page", slow)
    await ask(*[("read", {"chat": "@masha"})] * 10)
    assert most == 10


async def test_too_many_or_none_are_refused(ask):
    for n in (0, 11):
        with pytest.raises(Exception, match="1 to 10"):
            await ask(*[("read", {"chat": "@masha"})] * n)


def test_short_answers_stay_whole_and_long_ones_share_the_rest():
    assert batch.shares([10, 500, 20, 400], 330) == [10, 150, 20, 150] and batch.shares([5, 5], 100) == [5, 5]


async def test_a_long_answer_says_that_it_was_cut(ask, monkeypatch):
    monkeypatch.setattr(server, "MAX_CHARS", 1300)
    one, two = await ask(("read", {"chat": "@masha"}), ("schema", {"query": "message"}))
    assert "truncated" in two and "truncated" not in one


async def test_what_a_batch_has_not_told_yet_holds_an_answer_back(ask, monkeypatch):
    monkeypatch.setattr(server, "get_access_token", lambda: AccessToken(token="t", client_id="c", scopes=[]))
    monkeypatch.setattr(news, "LEAVING", asyncio.Event())
    monkeypatch.setattr(server, "audit", lambda *_: None)
    await ask(("read", {"chat": "@masha"}))
    monkeypatch.setitem(HISTORY, 101, [message(3, 101, "я уже ответил"), *HISTORY[101]])
    asked = asyncio.create_task(ask(("read", {"chat": "@masha"}), ([], {}), ("search", {"after": "now", "wait": 30})))
    await asyncio.sleep(0.1)
    with pytest.raises(Exception, match="nothing was sent.*я уже ответил"):
        await ask.mcp.call_tool("send", {"chat": "@masha", "text": "буду"})
    news.LEAVING.set()
    assert ["result" in x for x in await asked] == [True, False, True]


@pytest.fixture
def small(ask, monkeypatch):
    monkeypatch.setattr(server, "get_access_token", lambda: AccessToken(token="t", client_id="c", scopes=[]))
    monkeypatch.setattr(server, "audit", lambda *_: None)
    monkeypatch.setattr(server, "MAX_CHARS", 4000)
    return ask


async def test_a_chat_cut_out_of_a_batch_is_not_seen(small, monkeypatch):
    monkeypatch.setitem(HISTORY, 102, [message(2, 102, "придёшь?")])
    await small(("read", {"chat": "102"}))
    monkeypatch.setitem(HISTORY, 102, [message(3, 102, "я уже ответил"), *HISTORY[102]])
    monkeypatch.setitem(HISTORY, 101, [message(i, 101, "ж" * 400) for i in range(9, 0, -1)])
    chats, *_ = await small(("chats", {"query": "Маша", "messages": 9}), *[("read", {"chat": "101"})] * 3)
    assert "truncated" in chats and "я уже ответил" not in json.dumps(chats, ensure_ascii=False)
    with pytest.raises(Exception, match="nothing was sent.*я уже ответил"):
        await small.mcp.call_tool("send", {"chat": "102", "text": "приду"})
    monkeypatch.setitem(HISTORY, 102, [message(4, 102, "жду"), *HISTORY[102]])
    assert "жду" in json.dumps(await small(("read", {"chat": "102"})), ensure_ascii=False)
    await small.mcp.call_tool("send", {"chat": "102", "text": "приду"})


@pytest.mark.parametrize("long, some", [(200, True), (3000, False)])
async def test_a_batch_loses_no_news_when_it_shares_the_room(small, monkeypatch, long, some):
    monkeypatch.setitem(HISTORY, 101, [message(i, 101, "ж" * 400) for i in range(9, 0, -1)])
    [begun] = await small(("search", {"after": "now"}))
    later = {"date": "2099-01-01T00:00:00+00:00", "chat_id": 102, "from_id": 102}
    small.account.log.add([later | {"id": i, "text": "я" * long} for i in range(1, 9)])
    got, after = [], begun["result"]["next"]
    news_, *_ = await small(("search", {"after": str(after), "settle": 0}), *[("read", {"chat": "101"})] * 3)
    assert "truncated" not in news_ and "more" in news_["result"] and bool(news_["result"]["news"]) is some
    while True:
        got += [m["id"] for part in news_["result"]["news"] for m in part["messages"]]
        if "more" not in news_["result"]:
            break
        [news_] = await small(("search", {"after": str(news_["result"]["next"]), "settle": 0}))
    assert got == list(range(1, 9))
