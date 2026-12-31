import asyncio
import json
import re
import threading
import time

import pytest
from conftest import NOW, USERS, Fake, message
from mcp.server.mcpserver import MCPServer
from telethon._updates.messagebox import ENTRY_ACCOUNT
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import act, api, local, server, tg


class LiveFake(Fake):
    def __init__(self):
        super().__init__()
        self._live_online = True
        self._message_box.map[ENTRY_ACCOUNT] = object()
        self.delay_search = 0.0
        self.active_searches = 0
        self.max_concurrent_searches = 0
        self.chat_rows: dict[int, list[t.Message]] = {
            101: [self._dated(i, 101, f"msg {i}") for i in range(60, 0, -1)],
            102: [self._dated(i, 102, f"other {i}") for i in range(5, 0, -1)],
        }
        self.latest[101] = (self.chat_rows[101][0].date, 60, False)
        self.latest[102] = (self.chat_rows[102][0].date, 5, False)
        self.log.follow.update({101, 102})
        self.tops = [self.chat_rows[101][0]]

    @staticmethod
    def _dated(i: int, peer: int, text: str) -> t.Message:
        m = message(i, peer, text)
        m.date = NOW.replace(day=1 + i // 4, hour=6 if i % 4 else 0)
        return m

    @property
    def online(self) -> bool:
        return self._live_online

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        if isinstance(request, f.messages.GetHistoryRequest):
            self.sent.append(request)
            peer = getattr(request.peer, "user_id", 101)
            rows = list(self.chat_rows.get(peer, []))
            if request.offset_date:
                rows = [m for m in rows if m.date <= request.offset_date]
            start = next((n for n, m in enumerate(rows) if not request.offset_id or m.id < request.offset_id), len(rows))
            start = max(0, start + request.add_offset)
            return t.messages.MessagesSlice(len(rows), rows[start : start + request.limit], [], [], USERS)
        if isinstance(request, f.messages.SearchRequest | f.messages.SearchGlobalRequest):
            self.sent.append(request)
            self.active_searches += 1
            self.max_concurrent_searches = max(self.max_concurrent_searches, self.active_searches)
            try:
                if self.delay_search:
                    await asyncio.sleep(self.delay_search)
                q = (request.q or "").lower()
                rows = [m for m in self.chat_rows[101] if not q or q in m.message.lower()]
                return t.messages.Messages(rows[: request.limit], [], [], USERS)
            finally:
                self.active_searches -= 1
        if isinstance(request, f.messages.GetDialogsRequest):
            self.sent.append(request)
            top = [self.chat_rows[101][0]]
            read = t.PeerNotifySettings()
            dialogs = [t.Dialog(m.peer_id, m.id, 0, 0, 2, 0, 0, 0, read) for m in top]
            return t.messages.Dialogs(dialogs, top, [], USERS)
        return await super().__call__(request, ordered, flood_sleep_threshold)


@pytest.fixture
def ask():
    account = LiveFake()
    mcp = MCPServer("x")
    server.register(mcp, server.Telex([account], "http://x"))

    async def ask(name, **args):
        [part] = (await mcp.call_tool(name, args)).content
        return json.loads(re.sub(r"⟦/?\w+⟧", "", part.text))

    ask.account = account
    return ask


async def test_read_historical_log_first_uses_zero_rpcs_and_respects_live_and_safety(ask):
    a = ask.account
    first = await ask("read", chat="101", limit=10)
    assert [m["id"] for m in first["messages"]] == list(range(60, 50, -1))
    assert "older" in first
    assert len([r for r in a.sent if isinstance(r, f.messages.GetHistoryRequest)]) == 1

    # Historical pagination inside covered span uses 0 RPCs
    a.sent.clear()
    page = await ask("read", chat="101", before_id=58, limit=5)
    assert [m["id"] for m in page["messages"]] == [57, 56, 55, 54, 53]
    assert "older" in page
    assert a.sent == []

    # Forced live=True hits Telegram even when span covers the page
    forced = await ask("read", chat="101", before_id=58, limit=5, live=True)
    assert [m["id"] for m in forced["messages"]] == [57, 56, 55, 54, 53]
    assert len([r for r in a.sent if isinstance(r, f.messages.GetHistoryRequest)]) == 1

    # Deleted message excluded from log-first historical read, kept in local=True
    a.gone([56], 101)
    a.sent.clear()
    after_del = await ask("read", chat="101", before_id=58, limit=4)
    assert [m["id"] for m in after_del["messages"]] == [57, 55, 54, 53]
    assert a.sent == []
    local_view = await ask("read", chat="101", before_id=58, limit=4, local=True)
    assert 56 in [m["id"] for m in local_view["messages"]]

    # Own edit via act.edit syncs into log so log-first historical read sees new text
    async def fake_edit(chat, mid, text, parse_mode=None):
        m = message(mid, 101, text)
        m.date = a.chat_rows[101][0].date
        m.edit_date = a.chat_rows[101][0].date
        return m

    a.edit_message = fake_edit
    await ask("act", action="edit", args={"chat": "101", "message_id": 57, "text": "edited 57"})
    a.sent.clear()
    after_edit = await ask("read", chat="101", before_id=58, limit=2)
    assert after_edit["messages"][0]["text"] == "edited 57"
    assert a.sent == []

    # When offline or torn, falls back to Telegram (no silent stale data)
    a._live_online = False
    a.sent.clear()
    await ask("read", chat="101", before_id=58, limit=4)
    assert len([r for r in a.sent if isinstance(r, f.messages.GetHistoryRequest)]) == 1


async def test_read_whole_chat_serves_dates_and_around_with_zero_rpcs(ask):
    a = ask.account
    await ask("read", chat="101", limit=100)
    a.sent.clear()

    r1 = await ask("read", chat="101", since="2026-12-14")
    r2 = await ask("read", chat="101", around_id=30, limit=5)
    r3 = await ask("read", chat="101", before_id=10, limit=3)
    assert [m["id"] for m in r1["messages"]] == list(range(60, 51, -1))
    assert "older" not in r1
    assert [m["id"] for m in r2["messages"]] == [32, 31, 30, 29, 28]
    assert [m["id"] for m in r3["messages"]] == [9, 8, 7]
    assert a.sent == []


async def test_chats_messages_uses_zero_history_rpcs_when_fresh(ask):
    a = ask.account
    await ask("read", chat="101", limit=20)
    a.sent.clear()

    res = await ask("chats", unread=True, messages=5)
    assert res["chats"][0]["id"] == 101
    assert [m["id"] for m in res["chats"][0]["messages"]] == [60, 59, 58, 57, 56]
    assert res["chats"][0]["seen"] == 60
    assert [r for r in a.sent if isinstance(r, f.messages.GetHistoryRequest)] == []


@pytest.mark.parametrize(("low", "top", "expected"), [
    (None, 60, None), (41, 0, None), (41, 61, None), (41, 60, True), (1, 0, False),
])
def test_recent_page_requires_a_known_top_for_partial_history(low, top, expected):
    log = LiveFake().log
    log.add([dict(chat_id=101, id=i, date=NOW.isoformat(), text="item") for i in range(41, 61)])
    if low is not None:
        log.span(101, low, 60)
    rows, more = log.fresh_read(101, 20, 0, 0, 0, "", "", top)
    if expected is None:
        assert (rows, more) == (None, False)
    else:
        assert [r["id"] for r in rows] == list(range(60, 40, -1))
        assert more is expected


async def test_chats_asks_for_history_when_the_partial_page_is_short(ask):
    await ask("read", chat="101", limit=10)
    ask.account.sent.clear()
    result = await ask("chats", unread=True, messages=5)
    assert [m["id"] for m in result["chats"][0]["messages"]] == [60, 59, 58, 57, 56]
    assert len([r for r in ask.account.sent if isinstance(r, f.messages.GetHistoryRequest)]) == 1


async def test_search_parallel_or_skips_fresh_confirm_and_counts(ask):
    a = ask.account
    await ask("read", chat="101", limit=100)
    await ask("read", chat="102", limit=10)
    a.sent.clear()

    # Parallel OR branches run concurrently
    a.delay_search = 0.05
    res = await ask("search", chat="101", query="msg 10 OR msg 20 OR msg 30")
    assert a.max_concurrent_searches >= 2
    assert {m["id"] for m in res["messages"]} >= {10, 20, 30}
    # Fresh spanned log rows do not trigger extra GetMessagesRequest confirm RPCs
    assert [r for r in a.sent if isinstance(r, f.messages.GetMessagesRequest)] == []

    # Counts requires a filter, returns full aggregation in one call with zero RPCs
    a.sent.clear()
    with pytest.raises(Exception, match="give a query"):
        await ask("search", counts=True, local=True)
    counted = await ask("search", since="2026-12-01", counts=True, local=True)
    assert counted["total"] == 65
    assert [(c["id"], c["count"]) for c in counted["chats"]] == [(101, 60), (102, 5)]
    assert a.sent == []

    # Empty search hints about OR
    a.delay_search = 0.0
    empty = await ask("search", query="zzzznonexistentword")
    assert "a OR b" in empty["note"]


async def test_search_checks_gaps_and_rechecks_coverage_after_confirmation(ask):
    a = ask.account
    a.log.follow.remove(102)
    a.log.add([{"chat_id": peer, "id": i, "from_id": peer, "text": "item",
                "date": f"2026-12-0{i}T06:00:00+00:00"}
               for peer, i in [(101, n) for n in range(1, 8)] + [(102, 5)]])
    a.log.deleted([7], 101)
    a.log.span(101, 1, 2)
    a.log.span(101, 4, 5)
    a.log.span(102, 1, 7)
    checks = []

    async def confirm(rows, **more):
        checks.append([(r["chat_id"], r["id"]) for r in rows])
        a.log.db.execute("DELETE FROM spans WHERE peer_id=101 AND low=4")
        return set()

    a.confirm = confirm
    found = await ask("search", since="2026-12-01")
    assert checks == [[(101, 6), (102, 5), (101, 3)], [(101, 5), (101, 4)]]
    assert [r["id"] for r in found["messages"]] == [7, 6, 5, 5, 4, 3, 2, 1]


async def test_log_first_marks_voice_asked_strips_volatile_and_invalidates_on_skip(ask):
    a = ask.account
    await ask("read", chat="101", limit=100)
    voice_row = {
        "id": 55, "chat_id": 101, "date": "2026-12-14T06:00:00+00:00",
        "from_id": 101, "from": "Маша Фёдорова", "media": "voice",
        "not_played": True, "reactions": [{"emoji": "👍", "count": 1}],
    }
    a.log.add([voice_row], asked=False)
    assert a.log.db.execute(
        "SELECT media_status FROM transcripts WHERE peer_id=101 AND message_id=55"
    ).fetchone()[0] == "pending"

    a.sent.clear()
    res = await ask("read", chat="101", before_id=57, limit=3)
    assert a.sent == []
    m55 = next(m for m in res["messages"] if m["id"] == 55)
    assert "not_played" not in m55 and "reactions" not in m55
    assert a.log.db.execute(
        "SELECT media_status FROM transcripts WHERE peer_id=101 AND message_id=55"
    ).fetchone()[0] == "asked"

    # Skip makes trusted_log False even if chat re-enters follow without being re-read whole
    a._lost(0)
    a.torn.clear()
    a.log.db.execute("DELETE FROM facts WHERE name GLOB 'skipped *'")
    a.log.follow.add(101)
    a.sent.clear()
    await ask("read", chat="101", before_id=57, limit=3)
    assert len([r for r in a.sent if isinstance(r, f.messages.GetHistoryRequest)]) == 1


async def test_opus56_findings_spans_own_updates_counts_and_until(ask):
    a = ask.account
    # 1. Non-followed chat (e.g. channel) gets log.add only, never a span
    a.record_top_page(-1009999, [{"id": 10, "chat_id": -1009999, "date": "2026-12-10T00:00:00+00:00", "text": "ch"}], True)
    assert a.log.top_span(-1009999) is None

    # 2. record_top_page does not write a span when stale deleted rows remain inside [low, high]
    a.log.add([{"id": 55, "chat_id": 101, "date": "2026-12-14T00:00:00+00:00", "text": "ghost"}])
    live_rows = [
        {"id": 57, "chat_id": 101, "date": "2026-12-15T00:00:00+00:00", "text": "a"},
        {"id": 54, "chat_id": 101, "date": "2026-12-13T00:00:00+00:00", "text": "b"},
    ]
    a.record_top_page(101, live_rows, True)
    assert a.log.top_span(101) is None

    # 3. _record_own logs Updates, InvitedUsers, and UpdateShortSentMessage
    a.log.span(101, 1, 60)
    own_msg = message(61, 101, "poll created")
    own_msg.out = True
    a._record_own(None, t.Updates([t.UpdateNewMessage(own_msg, 1, 1)], USERS, [], NOW, 0))
    assert a.log.has(101, 61)
    assert a.log.top_span(101) == (1, 61)
    assert a.latest[101][1] == 61 and a.waits[101] is False
    a._record_own(None, t.messages.InvitedUsers(t.Updates([], [], [], NOW, 0), []))
    req = f.messages.SendMessageRequest(peer=t.InputPeerUser(101, 1), message="via short")
    short = t.UpdateShortSentMessage(id=64, pts=2, pts_count=1, date=NOW, out=True)
    a._record_own(req, short)
    assert a.log.has(101, 64)
    assert a.log.top_span(101) == (1, 64)
    assert a.latest[101][1] == 64 and a.waits[101] is False

    # 4. DELETE_METHODS are all real layer methods; readHistory keeps spans; deleteParticipantHistory invalidates only its target
    assert server.DELETE_METHODS <= api.METHODS.keys()

    async def fake_invoke(method, args, write=False):
        return {"pts": 1}

    a.invoke = fake_invoke
    await ask("do", method="messages.readHistory", args={"peer": "101"})
    assert a.log.top_span(101) == (1, 64)
    a.log.span(102, 1, 5)
    await ask("do", method="channels.deleteParticipantHistory", args={"channel": "101", "participant": "102"})
    assert a.log.top_span(101) is None
    assert a.log.top_span(102) == (1, 5)

    # 5. counts shows "the owner" for both out=true and the older outgoing=true
    a.log.add([
        {"id": 62, "chat_id": 101, "date": "2026-12-16T01:00:00+00:00", "from_id": 7, "from": "Я", "out": True, "text": "mine1"},
        {"id": 63, "chat_id": 101, "date": "2026-12-16T02:00:00+00:00", "from_id": 7, "from": "Я", "outgoing": True, "text": "mine2"},
    ])
    counted = await ask("search", chat="101", query="mine1 OR mine2", counts=True)
    assert counted["chats"][0]["by_sender"] == {"the owner": 2}

    # 6. bare until rejected for normal search, allowed for counts=True
    with pytest.raises(Exception, match="give a query"):
        await ask("search", until="2026-12-20")
    until_counted = await ask("search", until="2026-12-20", counts=True)
    assert until_counted["total"] >= 2


def test_compact_act_manual_is_shorter_and_keeps_hints():
    full = act.manual()
    short = act.manual(compact=True)
    assert len(short) < len(full)
    for name in act.ACTIONS:
        assert f"{name}(" in short
    assert "join/create/profile" in short
    assert "take the reaction back" in short
    assert "makes it a quiz" in short


@pytest.fixture
def long_chat(ask, monkeypatch):
    monkeypatch.setattr(server, "local_call", lambda: True)
    a, count = ask.account, 350
    a.chat_rows[101] = [message(i, 101, f"msg {i}") for i in range(count, 0, -1)]
    a.latest[101] = (NOW, count, False)
    return a


def trips(a) -> int:
    n = len([r for r in a.sent if isinstance(r, f.messages.GetHistoryRequest)])
    a.sent.clear()
    return n


async def test_a_long_read_asks_telegram_for_the_newest_page_only(ask, long_chat):
    a = long_chat
    before = await ask("read", chat="101", limit=300)
    assert trips(a) == 3
    a.chat_rows[101].insert(0, message(351, 101, "new"))
    again = await ask("read", chat="101", limit=300)
    assert trips(a) == 1
    assert [m["id"] for m in again["messages"]] == list(range(351, 51, -1))
    assert again["messages"][1:] == before["messages"][:-1] and again["seen"] == 351 and "older" in again
    await ask("read", chat="101", limit=300, live=True)
    assert trips(a) == 3


async def test_a_long_read_to_the_beginning_says_that_nothing_is_older(ask, long_chat):
    a = long_chat
    await ask("read", chat="101", limit=500)
    a.sent.clear()
    whole = await ask("read", chat="101", limit=500)
    assert trips(a) == 1 and len(whole["messages"]) == 350 and "older" not in whole


async def test_what_the_log_lacks_is_asked_for(ask, long_chat):
    a = long_chat
    await ask("read", chat="101", limit=150)
    a.sent.clear()
    rows = (await ask("read", chat="101", limit=300))["messages"]
    assert trips(a) == 3 and [m["id"] for m in rows] == list(range(350, 50, -1))


async def test_a_log_that_missed_a_deletion_is_not_believed(ask, long_chat):
    a = long_chat
    await ask("read", chat="101", limit=300)
    a.sent.clear()
    a.chat_rows[101] = [m for m in a.chat_rows[101] if m.id not in (340, 200)]
    rows = (await ask("read", chat="101", limit=300))["messages"]
    assert trips(a) == 3 and not {340, 200} & {m["id"] for m in rows}


async def test_a_long_read_of_a_log_that_is_behind_asks_telegram_for_all(ask, long_chat):
    a = long_chat
    await ask("read", chat="101", limit=300)
    a.sent.clear()
    a.log.follow.discard(101)
    assert len((await ask("read", chat="101", limit=300))["messages"]) == 300 and trips(a) == 3


async def test_a_chat_that_ends_where_the_read_ends_has_nothing_older(ask, long_chat):
    a = long_chat
    whole = await ask("read", chat="101", limit=350)
    assert len(whole["messages"]) == 350 and "older" not in whole
    a.log.db.execute("DELETE FROM spans")
    a.chat_rows[101] = a.chat_rows[101][-200:]
    a.log.db.execute("DELETE FROM messages WHERE message_id>200")
    a.sent.clear()
    whole = await ask("read", chat="101", limit=200)
    assert trips(a) == 2 and len(whole["messages"]) == 200 and "older" not in whole
    assert "older" in await ask("read", chat="101", limit=199, live=True)


async def test_counts_of_a_period_do_not_read_the_whole_log(ask):
    log, seen = ask.account.log, []
    log.add([{"chat_id": 101, "id": i, "from_id": 101, "text": "item", "date": f"2026-12-{i:02}T06:00:00+00:00"}
             for i in range(1, 21)])
    log.deleted([19], 101)
    log.db.set_trace_callback(seen.append)
    counted = await ask("search", since="2026-12-15", until="2026-12-19", counts=True, local=True)
    log.db.set_trace_callback(None)
    assert counted["total"] == 4
    asked = next(q for q in seen if "COUNT(*)" in q)
    plan = [step[3] for step in log.db.execute("EXPLAIN QUERY PLAN " + asked)]
    assert not [step for step in plan if step.startswith("SCAN m")], plan


SLOW = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<:most) SELECT max(i) FROM n"


async def test_a_long_count_holds_nobody_and_stops_with_its_asker(tmp_path):
    log = tg.Log(tmp_path / "a.db")
    log.add([{"chat_id": 1, "id": 1, "from_id": 1, "from": "Маша", "text": "счет", "date": "2026-12-01T06:00:00+00:00"}])
    assert await log.counts("счет", None) == [(1, 1, "Маша", 0, 1)]

    long = asyncio.create_task(log.aside(SLOW, {"most": 10**12}))
    begun = asyncio.get_running_loop().time()
    await asyncio.sleep(0.05)
    log.add([{"chat_id": 1, "id": 2, "from_id": 1, "text": "счет", "date": "2026-12-01T06:01:00+00:00"}])
    assert len(log.search("счет", None, 9)) == 2 and not long.done()
    long.cancel()
    with pytest.raises(asyncio.CancelledError):
        await long
    assert asyncio.get_running_loop().time() - begun < 5
    assert [row[4] for row in await log.counts("счет", None)] == [2]


def test_a_start_reads_only_the_messages_without_a_sender(tmp_path):
    log, seen = tg.Log(tmp_path / "a.db"), []
    log.add([{"chat_id": 1, "id": i, "from_id": None if i == 5 else 1, "out": i == 5, "text": "item",
              "date": f"2026-12-{i:02}T06:00:00+00:00"} for i in range(1, 21)])  # fmt: skip
    log.db.set_trace_callback(seen.append)
    log.own(7)
    log.db.set_trace_callback(None)
    asked = next(q for q in seen if "from_id IS NULL" in q)
    plan = [step[3] for step in log.db.execute("EXPLAIN QUERY PLAN " + asked)]
    assert plan == ["SCAN messages USING INDEX unsigned"]
    assert log.db.execute("SELECT from_id FROM messages WHERE message_id=5").fetchone() == (7,)
    assert [m["id"] for m in log.search("item", None, 9, 7)] == [5]


@pytest.mark.parametrize("asked", [("read", {"chat": "101", "before_id": 1501}), ("read", {"chat": "101", "local": True}),
                                   ("search", {"query": "слово", "local": True})])  # fmt: skip
async def test_a_long_answer_is_made_aside_and_says_the_same(tmp_path, monkeypatch, asked):
    log = tg.Log(tmp_path / "a.db")
    log.add([{"chat_id": 101, "id": i, "from_id": 101, "from": "Маша", "text": f"слово {i}", "media": "voice",
              "date": f"2026-12-{1 + i // 100:02}T06:00:00+00:00"} for i in range(1, 1501)])  # fmt: skip
    log.heard((101, 1500), "сказано", "x")
    with log.db:
        log.span(101, 1, 1500)
    log.follow.add(101)
    a = LiveFake()
    a.log, a.latest[101] = log, (NOW, 1500, False)
    monkeypatch.setattr(server, "local_call", lambda: True)
    mcp = MCPServer("x")
    server.register(mcp, server.Telex([a], "http://x"))
    name, args = asked
    here, used = threading.get_ident(), []
    monkeypatch.setattr(tg, "recall", lambda *row, old=tg.recall: used.append(threading.get_ident()) or old(*row))

    async def ask():
        used.clear()
        result = str(await mcp.call_tool(name, args | {"limit": 1200}))
        return re.sub(r"[0-9a-f]{6}⟧|⟦[0-9a-f]{6}", "", result), len(used) > 1000 and here not in used

    a_long_one = await ask()
    monkeypatch.setattr(tg, "LONG", 100_000)
    a_plain_one = await ask()
    assert "сказано" in a_long_one[0] and a_long_one[0] == a_plain_one[0]
    assert (a_long_one[1], a_plain_one[1]) == (True, name == "search")


@pytest.mark.parametrize("asked", [("read", {"chat": "101", "local": True, "limit": 100}), ("status", {}),
                                   ("search", {"query": "слово", "local": True, "limit": 5})])  # fmt: skip
async def test_nobody_waits_while_the_disk_is_asked(tmp_path, monkeypatch, asked):
    a = LiveFake()
    a.log = tg.Log(tmp_path / "a.db")
    a.log.add([{"chat_id": 101, "id": i, "from_id": 101, "from": "Маша", "text": f"слово {i}",
                "date": f"2026-12-{1 + i // 100:02}T06:00:00+00:00"} for i in range(1, 301)])  # fmt: skip
    monkeypatch.setattr(server, "local_call", lambda: True)
    mcp, app, seen = MCPServer("x"), server.Telex([a], "http://x"), []
    server.register(mcp, app)
    a.log.db.set_trace_callback(seen.append)
    if asked[0] == "status":
        assert (await local.status(tmp_path, app))["messages"] == {a.alias: 300}
    else:
        assert "слово 300" in str(await mcp.call_tool(*asked))
    assert not any("MATCH" in q or "count(*)" in q or "payload" in q for q in seen), seen


def work(log, ask) -> int:
    """How many steps of SQLite a question takes: unlike time, the same on every machine."""
    steps = [0]

    def step():
        steps[0] += 1

    log.db.set_progress_handler(step, 1)
    ask()
    log.db.set_progress_handler(None, 0)
    return steps[0]


def filled(many: int) -> tg.Log:
    log = tg.Log(":memory:")
    log.own(7)
    log.begun = 0
    log.add([{"chat_id": 1 + i % 5, "id": i, "from_id": 1 + i % 5, "from": "Аня", "text": "редкость" if i % 400 == 7 else "слово",
              "date": f"2026-{1 + i // 28 // 60 % 12:02}-{1 + i // 60 % 28:02}T06:{i % 60:02}:00+00:00"} for i in range(1, many + 1)])  # fmt: skip
    return log


@pytest.mark.parametrize("ask", [
    lambda log: log.read(1, 30, since="2026-01-02T00:00:00+00:00", until="2026-01-03T00:00:00+00:00"),
    lambda log: log.last_word_theirs(),
])
def test_a_longer_log_does_not_make_an_answer_dearer(ask):
    small, large = filled(1000), filled(8000)
    assert ask(small) and ask(large)
    assert work(large, lambda: ask(large)) < 2 * work(small, lambda: ask(small))


def test_messages_between_two_dates_come_by_number_as_before():
    log = tg.Log(":memory:")
    log.add([{"chat_id": 1, "id": i, "from_id": 1, "text": "слово", "date": f"2026-12-{day:02}T06:00:00+00:00"}
             for i, day in ((1, 1), (2, 2), (3, 4), (4, 3), (5, 5))] + [
             {"chat_id": 2, "id": 6, "from_id": 2, "text": "слово", "date": "2026-12-03T06:00:00+00:00"}])  # fmt: skip
    log.deleted([2], None)
    since, until = "2026-12-02T00:00:00+00:00", "2026-12-05T06:00:00+00:00"
    assert [m["id"] for m in log.read(1, 9, since=since, until=until)] == [4, 3, 2]
    assert [m["id"] for m in log.read(1, 9, since=since, until=until, live_only=True)] == [4, 3]
    assert [m["id"] for m in log.read(1, 9, since=since)] == [5, 4, 3, 2]
    assert [m["id"] for m in log.read(1, 9, before=4, since=since)] == [3, 2]


async def test_counts_name_a_sender_and_tell_the_owner_apart():
    log = tg.Log(":memory:")
    log.own(7)
    row = {"chat_id": -5, "text": "слово", "date": "2026-12-02T06:00:00+00:00"}
    log.add([row | {"id": 1, "from_id": 1, "from": "Аня"}, row | {"id": 2, "from_id": 1},
             row | {"id": 3, "from_id": 7, "from": "Я", "out": True}, row | {"id": 4, "from_id": -9, "from": "Канал", "out": True},
             row | {"id": 5, "from_id": -9, "from": "Канал"}, row | {"id": 6, "from": "Группа"}])  # fmt: skip
    assert sorted(await log.counts("слово", None), key=str) == sorted(
        [(-5, 1, "Аня", 0, 2), (-5, 7, "Я", 1, 1), (-5, -9, "Канал", 1, 1), (-5, -9, "Канал", 0, 1), (-5, None, "Группа", 0, 1)], key=str)


def test_news_with_a_word_are_the_same_after_a_minute_and_after_a_month():
    log = filled(1000)
    start = log.head()
    log.add([{"chat_id": 3, "id": 2, "from_id": 3, "text": "редкость", "edited": "2026-12-20T06:00:00+00:00",
              "date": "2026-01-01T06:02:00+00:00"}])  # fmt: skip
    word = log.match("редкость")
    assert [row[5] for row in log.news(start, 30, match=word)] == [3]
    assert [json.loads(row[6])["id"] for row in log.news(0, 30, match=word)] == [7, 407, 807, 2]


def test_messages_of_one_second_are_cut_by_number_however_they_came():
    log = tg.Log(":memory:")
    rows = [{"chat_id": 101, "id": i, "text": "а", "date": f"2026-12-01T06:00:{0 if i < 5 else 1:02}+00:00"} for i in range(1, 10)]
    log.add(rows[::-1])  # history comes newest first
    for limit in range(1, 11):
        got = [m["id"] for m in log.read(101, limit, since="2026-12-01", until="2026-12-02")]
        assert got == list(range(9, 0, -1))[:limit]


def store(log, *rows, **more):
    log.add([{"chat_id": 101, "id": i, "text": text, "date": "2026-12-01T06:00:00+00:00", **more} for i, text in rows])


def test_new_views_do_not_put_a_message_into_the_word_index_again():
    log = tg.Log(":memory:")
    store(log, (1, "договор"), views=1)
    asked = []
    log.db.set_trace_callback(asked.append)
    store(log, (1, "договор"), views=2)
    assert log.read(101, 1)[0]["views"] == 2 and not [q for q in asked if "INTO word_index" in q]
    store(log, (1, "договор"), views=2, media="photo")
    assert log.search("договор", None, 5, kind="photo")
    store(log, (1, "оплата"), edited="2026-12-02T06:00:00+00:00")
    assert not log.search("договор", None, 5) and log.search("оплата", None, 5)


async def test_the_word_index_is_put_together_after_the_writes_and_not_in_them(tmp_path):
    log = tg.Log(tmp_path / "a.db")
    parts = lambda: log.db.execute("SELECT count(DISTINCT segid) FROM word_index_idx").fetchone()[0]
    for i in range(1, 13):
        store(log, *((i * 100 + n, f"слово{n} часть{i}") for n in range(40)))
    assert parts() == 12
    before = (tmp_path / "a.db").stat().st_size
    await log.tidy()
    assert parts() < 6 and (tmp_path / "a.db").stat().st_size > before
    assert len(log.search("слово7", None, 50)) == 12 and len(log.search("часть5", None, 50)) == 40 and not log.unfindable()


async def test_status_survives_a_call_log_that_is_put_away_meanwhile(tmp_path, monkeypatch):
    (tmp_path / "calls.jsonl").write_text(json.dumps({"at": time.time(), "tool": "read", "ms": 5, "error": ""}) + "\n")
    aside = asyncio.to_thread

    async def later(fn, *args):
        (tmp_path / "calls.jsonl").unlink(missing_ok=True)
        return await aside(fn, *args)
    monkeypatch.setattr(asyncio, "to_thread", later)
    status = await local.status(tmp_path, server.Telex([LiveFake()], "http://x"))
    assert status["calls_7_days"]["read"]["calls"] == 1


async def test_pictures_look_uses_covering_index_and_runs_off_loop(tmp_path, monkeypatch):
    from telex import history, pictures

    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    a = LiveFake()
    a.log = tg.Log(tmp_path / "a.db")
    a.log.add([
        {"chat_id": 101, "id": 1, "date": "2026-12-01T00:00:00+00:00", "text": "", "media": "photo"},
        {"chat_id": 101, "id": 2, "date": "2026-12-02T00:00:00+00:00", "text": "plain"},
    ], live=True)

    for hist in (True, False):
        seen = []
        a.log.db.set_trace_callback(seen.append)
        got = a.log.unpictured(hist, 20)
        a.log.db.set_trace_callback(None)
        assert got == [(101, 1, None)]
        asked = next(q for q in seen if "pictures" in q)
        plan = " ".join(r[3] for r in a.log.db.execute("EXPLAIN QUERY PLAN " + asked))
        ops = [r[1] for r in a.log.db.execute("EXPLAIN " + asked)]
        assert "INDEX photos_by_date" in plan and "TEMP B-TREE" not in plan, plan
        assert "SeekRowid" not in ops, ops

    # pictures.look() must query off the event loop (not on log.db)
    seen = []
    a.log.db.set_trace_callback(seen.append)
    monkeypatch.setattr(pictures, "recognise", lambda cmd, p: asyncio.sleep(0, result=("ok", "t")))
    async def fetch(m, path):
        path.write_bytes(b"img")
    a.fetch = fetch
    a.get_messages = lambda chat, ids: asyncio.sleep(0, result=None)
    lane = history.Lane(a, history.USUAL | {"pace": 0})
    a.quiet = -9
    await pictures.look(lane, ["x"], history=True)
    a.log.db.set_trace_callback(None)
    assert not any("NOT EXISTS" in q for q in seen), seen
    a.log.close_readers()


async def test_voice_and_attachments_tidy_run_off_loop(tmp_path, monkeypatch):
    import os

    from telex import attachments, voice

    monkeypatch.setattr(tg, "KEPT", tmp_path / "kept")
    a = LiveFake()
    a.log = tg.Log(tmp_path / "a.db")
    a.log.add([
        {"chat_id": 101, "id": 1, "date": "2026-12-01T00:00:00+00:00", "text": "", "media": "voice"},
        {"chat_id": 101, "id": 2, "date": "2026-12-01T00:00:00+00:00", "text": "", "media": "photo"},
        {"chat_id": 101, "id": 3, "date": "2026-12-01T00:00:00+00:00", "text": "", "media": "photo"},
    ], live=True)
    a.log.deleted([3], 101)

    # voice.catch_up() queries transcripts off the event loop
    import httpx2 as httpx
    http = httpx.AsyncClient(
        base_url="http://speech.test/v1/audio/transcriptions",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": False})),
    )
    seen = []
    a.log.db.set_trace_callback(seen.append)
    async with http:
        assert await voice.catch_up(a, http) == 0
    a.log.db.set_trace_callback(None)
    assert not any("FROM transcripts" in q for q in seen), seen

    # attachments.Shelf.tidy_aside() checks deleted messages off the event loop
    shelf = attachments.Shelf(a, attachments.USUAL)
    old_ts = time.time() - 20 * 86_400
    f_expired = shelf.folder / "101_2_99.jpg"
    f_deleted = shelf.folder / "101_3_99.jpg"
    f_fresh = shelf.folder / "101_1_99.ogg"
    for path in (f_expired, f_deleted, f_fresh):
        path.write_bytes(b"x")
    for path in (f_expired, f_deleted):
        os.utime(path, (old_ts, old_ts))

    seen.clear()
    a.log.db.set_trace_callback(seen.append)
    await shelf.tidy_aside()
    a.log.db.set_trace_callback(None)
    assert not f_expired.exists() and f_deleted.exists() and f_fresh.exists()
    assert sum("deleted_at" in q for q in seen) == 1, seen  # only the file that goes is looked at once more

    # A message that is deleted while the others are looked at keeps its file
    late = shelf.folder / "101_1_98.jpg"
    late.write_bytes(b"x")
    os.utime(late, (old_ts, old_ts))
    aloof = a.log.aloof

    async def then_deleted(name, *args):
        found = await aloof(name, *args)
        a.log.deleted([1], 101)
        return found

    monkeypatch.setattr(a.log, "aloof", then_deleted)
    await shelf.tidy_aside()
    assert late.exists()
    a.log.close_readers()


async def test_chats_messages_and_read_around_run_disk_reads_off_loop(tmp_path, monkeypatch):
    a = LiveFake()
    a.log = tg.Log(tmp_path / "a.db")
    a.log.add([
        {"chat_id": 101, "id": i, "from_id": 101, "from": "Маша", "text": f"слово {i}", "media": "voice",
         "date": f"2026-12-{1 + i // 40:02}T06:00:00+00:00"} for i in range(1, 201)
    ], live=True)
    a.log.heard((101, 200), "голос", "m")
    with a.log.db:
        a.log.span(101, 1, 200)
    a.log.follow.add(101)
    a.latest[101] = (NOW, 200, False)
    a.names[101] = ("маша", "Маша")
    monkeypatch.setattr(server, "local_call", lambda: True)
    mcp = MCPServer("x")
    server.register(mcp, server.Telex([a], "http://x"))

    # chats(query=..., messages=5) runs fresh_read off loop and skips redundant voiced()
    seen = []
    a.log.db.set_trace_callback(seen.append)
    res_chats = str(await mcp.call_tool("chats", {"query": "Маша", "messages": 5}))
    a.log.db.set_trace_callback(None)
    assert "голос" in res_chats and "слово 200" in res_chats
    assert not any("FROM messages" in q or "LEFT JOIN transcripts" in q for q in seen), seen

    # read(local=True, around_id=100, limit=100) runs BOTH read and after off loop
    seen.clear()
    a.log.db.set_trace_callback(seen.append)
    res_read = str(await mcp.call_tool("read", {"chat": "101", "local": True, "around_id": 100, "limit": 100}))
    a.log.db.set_trace_callback(None)
    assert "слово 100" in res_read and "слово 120" in res_read
    assert not any("FROM messages" in q for q in seen), seen

    # read(before_id=..., limit=100) via fresh_read skips redundant voiced()
    seen.clear()
    a.log.db.set_trace_callback(seen.append)
    res_hist = str(await mcp.call_tool("read", {"chat": "101", "before_id": 201, "limit": 100}))
    a.log.db.set_trace_callback(None)
    assert "голос" in res_hist
    assert not any("LEFT JOIN transcripts" in q for q in seen), seen
    a.log.close_readers()


async def test_aloof_reuses_ro_connections_without_pinning_wal_and_span_seeks(tmp_path, monkeypatch):
    import sqlite3

    log = tg.Log(tmp_path / "a.db")
    log.add([{"chat_id": 101, "id": i, "date": "2026-12-01T00:00:00+00:00", "text": f"проект {i}"} for i in range(1, 51)])
    with log.db:
        log.db.executemany("INSERT OR REPLACE INTO spans VALUES(101, ?, ?)", [(i * 10, i * 10 + 5) for i in range(1, 200)])

    # span_containing uses reverse index seek instead of scanning from lowest span
    seen = []
    log.db.set_trace_callback(seen.append)
    assert log.span_containing(101, 1992) == (1990, 1995)
    log.db.set_trace_callback(None)
    asked = next(q for q in seen if "FROM spans" in q)
    assert "ORDER BY low DESC" in asked, asked

    # Sequential aloof() calls reuse pooled RO connection (1 connect for 5 calls) and do not pin WAL
    opens = 0
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        nonlocal opens
        opens += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(tg.sqlite3, "connect", counting_connect)
    for _ in range(5):
        rows = await log.aloof("search", "проект", None, 10)
        assert len(rows) == 10
    assert opens == 1, f"expected 1 pooled RO connect for 5 sequential aloof() calls, got {opens}"

    # Open idle pooled RO connection must not pin WAL checkpoint
    log.add([{"chat_id": 101, "id": 999, "date": "2026-12-02T00:00:00+00:00", "text": "fresh"}])
    busy, _, _ = log.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert busy == 0
    log.close_readers()


def test_the_lines_for_reading_of_four_logs_keep_little_memory(tmp_path):
    log = tg.Log(tmp_path / "small.db")
    lines = [log._borrow_ro() for _ in range(6)]
    kib = -lines[0].execute("PRAGMA cache_size").fetchone()[0]
    for line in lines:
        log._return_ro(line)
    assert 4 * len(log._ro_pool) * kib <= 64_000
    log.close_readers()


def _untrusted(a, *ids):
    a.log.follow.discard(102)
    a.log.add([{"chat_id": 102, "id": i, "from_id": 102, "text": "rareword", "date": f"2026-12-0{i}T06:00:00+00:00"} for i in ids])
    a.now.update({i: message(i, 102, "rareword") for i in ids})


async def test_search_asks_about_the_log_beside_the_search(ask):
    a = ask.account
    _untrusted(a, 3, 4)
    order, page, confirm = [], a.page, a.confirm

    async def slow_page(*args, **more):
        order.append("search")
        await asyncio.wait_for(asked.wait(), 5)
        return await page(*args, **more)

    async def seen(rows, **more):
        order.append("confirm")
        asked.set()
        return await confirm(rows, **more)

    asked, a.page, a.confirm = asyncio.Event(), slow_page, seen
    found = await ask("search", query="rareword")
    assert {m["id"] for m in found["messages"]} == {3, 4}
    assert sorted(order) == ["confirm", "search"]


async def test_search_asks_again_when_the_question_beside_it_failed(ask):
    a, tries = ask.account, []
    _untrusted(a, 3)
    confirm = a.confirm

    async def once_refused(rows, **more):
        tries.append(len(rows))
        if len(tries) == 1:
            raise tg.errors.RpcCallFailError(None)
        return await confirm(rows, **more)

    a.confirm = once_refused
    found = await ask("search", query="rareword")
    assert tries == [1, 1] and [m["id"] for m in found["messages"]] == [3]


async def test_what_telegram_found_itself_is_not_called_unconfirmed(ask):
    a = ask.account
    a.log.follow.discard(101)
    a.log.add([{"chat_id": 101, "id": 7, "from_id": 101, "text": "msg 7", "date": "2026-12-02T06:00:00+00:00"}])

    async def lost(rows, **more):
        return {(r["chat_id"], r["id"]) for r in rows}

    a.confirm = lost
    found = await ask("search", query="msg 7")
    assert not any("unconfirmed" in m for m in found["messages"] if m["id"] == 7)


async def test_search_of_many_chats_does_not_ask_ahead(ask, monkeypatch):
    a = ask.account
    monkeypatch.setattr(server, "AHEAD", 0)
    _untrusted(a, 3)
    order, page, confirm = [], a.page, a.confirm

    async def paged(*args, **more):
        await asyncio.sleep(0.02)
        order.append("search")
        return await page(*args, **more)

    async def seen(rows, **more):
        order.append("confirm")
        return await confirm(rows, **more)

    a.page, a.confirm = paged, seen
    await ask("search", query="rareword")
    assert order == ["search", "confirm"]


def _paused(a, monkeypatch, seconds=20):
    """Telegram wants a pause before any question about a message; `slept` is what Telex waited."""
    slept, sleep = [], asyncio.sleep

    async def refuse(self, sender, request, ordered=False, flood_sleep_threshold=None):
        if isinstance(request, f.messages.GetMessagesRequest) and not slept:
            raise tg.errors.FloodWaitError(request, capture=seconds)
        return await type(self).__call__(self, request)

    async def counted(delay, *rest):
        if delay >= seconds:
            slept.append(delay)
            delay = 0
        return await sleep(delay, *rest)

    async def through(request, ordered=False, flood_sleep_threshold=None):
        if isinstance(request, f.messages.GetMessagesRequest):
            a.sent.append(request)
            return await tg.Account._call(a, None, request)
        return await type(a).__call__(a, request)

    monkeypatch.setattr(tg.TelegramClient, "_call", refuse)
    monkeypatch.setattr(tg.asyncio, "sleep", counted)
    return slept, through


async def test_search_does_not_wait_out_a_pause_for_the_log(ask, monkeypatch):
    a = ask.account
    _untrusted(a, 3)
    slept, through = _paused(a, monkeypatch)
    real = a.get_messages

    async def get_messages(peer, *args, ids=None, **more):
        return await through(f.messages.GetMessagesRequest([t.InputMessageID(i) for i in ids])) if ids else await real(peer, *args, **more)

    a.get_messages = get_messages
    found = await ask("search", query="rareword")
    assert slept == []
    assert len([r for r in a.sent if isinstance(r, f.messages.GetMessagesRequest)]) == 1
    [row] = found["messages"]
    assert row["id"] == 3 and "pause" in row["unconfirmed"]


async def test_others_still_wait_out_a_pause(account, monkeypatch):
    slept, _ = _paused(account, monkeypatch)
    tg.ERRAND.set(tg.Errand.READ)
    account._sender = None
    monkeypatch.setattr(type(account), "online", property(lambda self: True))
    await tg.Account._call(account, None, f.messages.GetMessagesRequest([t.InputMessageID(1)]))
    assert slept == [20]
    with pytest.raises(tg.errors.FloodWaitError):
        slept.clear()
        tg.HURRY.set(True)
        await tg.Account._call(account, None, f.messages.GetMessagesRequest([t.InputMessageID(1)]))


async def test_many_searches_in_a_minute_ask_after_the_search_again(ask, monkeypatch):
    a = ask.account
    monkeypatch.setattr(server, "AHEAD_A_MINUTE", 2)
    _untrusted(a, 3)
    order, page, confirm = [], a.page, a.confirm

    async def paged(*args, **more):
        await asyncio.sleep(0.02)
        order.append("search")
        return await page(*args, **more)

    async def seen(rows, **more):
        order.append("confirm")
        return await confirm(rows, **more)

    a.page, a.confirm = paged, seen
    for _ in range(3):
        await ask("search", query="rareword")
    assert order == ["confirm", "search"] * 2 + ["search", "confirm"]
