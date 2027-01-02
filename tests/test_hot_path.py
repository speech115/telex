"""Work whose result nobody takes is not done: each test counts it on the path of an everyday call."""

import json
import re

import pytest
from conftest import MASHA, NOW, Fake, message
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from telethon.tl import types as t
from test_perf_opts import LiveFake

from telex import server, tg, view


@pytest.fixture
def ask():
    account, mcp = LiveFake(), MCPServer("x")
    app = server.Telex([account], "http://x")
    server.register(mcp, app)

    async def ask(name, **args):
        [part] = (await mcp.call_tool(name, args)).content
        return json.loads(re.sub(r"⟦/?\w+⟧", "", part.text))

    ask.account, ask.app = account, app
    return ask


@pytest.fixture
def signed_in():
    turn = auth_context_var.set(AuthenticatedUser(AccessToken(token="one", client_id="c", scopes=[])))
    yield server.Reader("one", "main", 101)
    auth_context_var.reset(turn)


def counted(monkeypatch, place, name) -> list:
    calls, real = [], getattr(place, name)

    def count(*args, **how):
        calls.append(args)
        return real(*args, **how)

    monkeypatch.setattr(place, name, count)
    return calls


def test_an_answer_for_a_remote_client_is_put_into_json_once(monkeypatch):
    made = counted(monkeypatch, server, "_COMPACT")
    assert '"text":"привет"' in server.out({"messages": [{"id": 1, "text": "привет"}]}) and len(made) == 1


@pytest.mark.parametrize("limit, size", [(5, 1), (60, 2000)])
async def test_what_was_shown_is_remembered_after_the_cut_and_without_reading_the_answer_back(ask, signed_in, monkeypatch, limit, size):
    for m in ask.account.chat_rows[101]:
        m.message = "слово " * size
    parsed = counted(monkeypatch, server.local, "bare")
    told = await ask("read", chat="101", limit=limit)
    shown = told.get("result", told)["messages"]
    assert ("truncated" in told) == (size > 1) and not parsed
    assert ask.app.shown[signed_in] == {m["id"] for m in shown} and ask.app.no_news_up_to[signed_in] == 60


async def test_nobody_lists_the_newest_messages_when_no_client_is_to_be_remembered(ask, signed_in):
    assert ask.app.tops() == {"main": {101: 60, 102: 5}}
    turn = server.SHARE_OF_A_BATCH.set(1)
    assert ask.app.tops() == {}
    server.SHARE_OF_A_BATCH.reset(turn)
    auth_context_var.set(None)
    assert ask.app.tops() == {}


async def test_reading_what_is_known_writes_nothing_and_wakes_nobody(ask):
    log = ask.account.log
    first = await ask("read", chat="101", limit=30)
    before, woken = log.db.total_changes, log.changed.gen
    assert await ask("read", chat="101", limit=30) == first
    assert log.db.total_changes == before and log.changed.gen == woken
    ask.account.chat_rows[101].insert(0, message(61, 101, "new"))
    await ask("read", chat="101", limit=30)
    assert log.db.total_changes > before and log.changed.gen > woken


async def test_many_chats_are_read_from_the_log_in_one_trip(ask, monkeypatch):
    a, trips = ask.account, []
    await ask("read", chat="101", limit=60)
    await ask("read", chat="102", limit=60)
    real = a.log.aloof

    async def aloof(name, *args, **how):
        trips.append(name)
        return await real(name, *args, **how)

    monkeypatch.setattr(a.log, "aloof", aloof)
    a.sent.clear()
    rows = [{"id": 101}, {"id": 102}]
    await ask.app.recent(a, rows, 3)
    assert trips == ["fresh_reads"] and not a.sent
    assert [[m["text"] for m in r["messages"]] for r in rows] == [["msg 60", "msg 59", "msg 58"], ["other 5", "other 4", "other 3"]]
    a.log.follow.discard(102)
    await ask.app.recent(a, rows, 3)
    assert trips[1:] == ["fresh_reads", "voiced"] and len(a.sent) == 1


async def test_the_log_is_searched_again_only_if_telegram_changed_it(ask, monkeypatch):
    a, looks = ask.account, []
    await ask("read", chat="101", limit=60)
    real = a.log.search
    monkeypatch.setattr(a.log, "search", lambda *args: looks.append(args) or real(*args))
    found = await ask("search", query="msg", chat="101", limit=10)
    assert len(found["messages"]) == 10 and len(looks) == 1
    a.log.follow.discard(101)
    a.now = {i: message(i, 101, "msg other words") for i in range(1, 61)}
    looks.clear()
    found = await ask("search", query="msg", sender="101", limit=10)
    assert len(looks) > 1 and {m["text"] for m in found["messages"]} == {"msg other words"}


def test_the_pieces_of_the_word_index_are_not_counted_one_by_one():
    log = tg.Log(":memory:")
    parts = lambda: log.db.execute("SELECT count(DISTINCT segid) FROM word_index_idx").fetchone()[0]
    asked = []
    for i in range(3):
        assert parts() == i and log.in_pieces() == (i > 1)
        log.add([{"chat_id": 1, "id": i + 1, "text": f"слово{i}", "date": "2026-12-01T00:00:00+00:00"}])
    log.db.set_trace_callback(asked.append)
    log.in_pieces()
    log.db.set_trace_callback(None)
    plan = [step[3] for step in log.db.execute("EXPLAIN QUERY PLAN " + asked[0])]
    assert not [s for s in plan if s.startswith("SCAN word_index_idx")], plan


@pytest.mark.parametrize("m", [
    message(1, 101, "привет"), message(2, 101, ""),
    t.Message(3, t.PeerUser(101), message="", date=NOW, out=True, media=t.MessageMediaPhoto(photo=t.PhotoEmpty(1))),
    t.Message(4, t.PeerUser(101), message="код", date=NOW, fwd_from=t.MessageFwdHeader(date=NOW, from_id=t.PeerUser(777000))),
    t.MessageService(5, t.PeerUser(101), date=NOW, action=t.MessageActionPinMessage()),
])  # fmt: skip
def test_a_glance_says_the_same_as_the_whole_message(m):
    a = Fake()
    tg.dressed(m, a, {101: MASHA})
    whole = tg.brief(m)
    assert view.glance(m) == {k: whole[k] for k in ("id", "date", "from", "out", "text", "media") if k in whole}


def test_empty_fields_are_left_out_as_before():
    row = {"chat_id": 1, "id": 2, "a": None, "b": False, "c": 0, "d": [], "e": "", "f": {}, "g": "x", "h": 1.5, "i": [0]}
    told = tg.recall(1, 1, json.dumps(row), None, None)
    assert told == {k: v for k, v in row.items() if v not in (None, False, [])}
    [slim] = server.lay(Fake(), [row])["messages"]
    assert slim == {k: v for k, v in row.items() if v not in (None, False, "") and k != "chat_id"}
