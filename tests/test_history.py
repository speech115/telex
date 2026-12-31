import asyncio
import random
from datetime import timedelta
from types import SimpleNamespace

import pytest
from conftest import NOW, USERS, Fake
from mcp.server.mcpserver import MCPServer
from telethon import errors
from telethon._updates.messagebox import State
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import history, local, server, tg


class Killed(BaseException):
    pass


class World(Fake):
    online = True

    def __init__(self, log, chats):
        super().__init__(log)
        self.chats, self.asked, self.pages, self.edited, self.meanwhile = chats, [], 0, {}, lambda: None
        self._mb_entity_cache.set_self_user(7, False, 5)
        self.place_all()

    def place_all(self):
        for chat, ids in self.chats.items():
            if ids:
                self.latest[chat] = (NOW, max(ids), False)

    def shown(self, chat, i):
        words = self.edited.get(i)
        return t.Message(i, t.PeerUser(chat), message=words or f"m{i}", date=NOW + timedelta(minutes=i), edit_date=words and NOW + timedelta(days=1))

    async def learn_names(self):
        self.place_all()

    async def __call__(self, r, *a, **k):
        self.pages += 1
        match r:
            case f.messages.GetHistoryRequest():
                chat = r.peer.user_id
                self.asked.append((chat, r.offset_id))
                rows = sorted((i for i in self.chats[chat] if (not r.offset_id or i < r.offset_id) and i > r.min_id), reverse=True)
                shown = [self.shown(chat, i) for i in rows[: r.limit]]
                self.meanwhile()
                return t.messages.MessagesSlice(len(self.chats[chat]), shown, [], [], USERS)
            case f.messages.GetMessagesRequest():
                return t.messages.Messages([t.MessageEmpty(getattr(x, "id", x), None) for x in r.id], [], [], USERS)
            case f.messages.GetDialogFiltersRequest():
                return t.messages.DialogFilters([t.DialogFilter(
                    2, t.TextWithEntities("Работа", []), [], [t.InputPeerUser(102, 2)], [t.InputPeerUser(101, 1)], contacts=True)])
        return await super().__call__(r)


def lane(world, **more):
    made = history.Lane(world, history.USUAL | {"pace": 0} | more)
    world.quiet = -9
    return made


def test_follow_chosen_dates_every_gap_from_its_first_message():
    world = World(tg.Log(":memory:"), {})
    world.latest.clear()
    work = lane(world)
    work.chosen = {101}
    world.log.db.executescript("""
        INSERT INTO spans VALUES(101, 2, 4), (101, 8, 12), (102, 5, 6), (103, 7, 8), (104, 1, 5);
        INSERT INTO messages(peer_id, message_id, date, deleted_at) VALUES
            (101, 4, '2020', NULL), (101, 9, '2024', '2025'), (101, 11, '2022', NULL),
            (102, 5, NULL, NULL), (103, 6, '2023', NULL);
    """)
    work.follow_chosen()
    assert list(work.reached.items()) == [(101, "2024"), (102, None), (103, "9999")]


@pytest.mark.parametrize("seed", range(12))
async def test_the_past_is_whole_after_any_number_of_kills(tmp_path, seed, monkeypatch):
    monkeypatch.setattr(history, "QUIET", 0)
    rng = random.Random(seed)
    chats = {101: set(), 102: set()}
    for i in range(1, 1200):
        if rng.random() < 0.9:
            chats[rng.choice([101, 101, 101, 102])].add(i)
    for _ in range(100):
        world = World(tg.Log(tmp_path / "a.db"), chats)
        work, left = lane(world), rng.randrange(1, 5)
        ask = world.__class__.__call__

        async def dying(self, r, *a, left=[left], ask=ask, **k):
            left[0] -= 1
            if left[0] < 0:
                raise Killed
            return await ask(self, r, *a, **k)

        world.__class__ = type("Dying", (World,), {"__call__": dying})
        page = world.log.page
        world.log.page = lambda *x: page(*x) if rng.random() < 0.95 else (_ for _ in ()).throw(Killed)
        try:
            await work.choose()
            while await work.step():
                pass
            break
        except Killed:
            world.log.db.close()
            top = max(map(max, chats.values()))
            chats[102].add(top + 1)
            chats[101] -= {rng.choice(sorted(chats[101]))}
    else:
        raise AssertionError("it never ends")
    for chat, ids in chats.items():
        assert ids <= set(world.log.within(chat, 0, 9999))
        assert world.log.holes().get(chat) is None
    assert work.report()["whole_since"] == "the beginning"
    world.__class__, world.log.page = World, page
    monkeypatch.setattr(history.asyncio, "sleep", lambda _, sleep=asyncio.sleep: sleep(0))
    checked = await work.check()
    assert not checked["different"] and all(set(world.log.within(c, 0, 9999)) == ids for c, ids in chats.items())


async def test_the_count_finds_a_message_that_was_lost(monkeypatch):
    monkeypatch.setattr(history, "QUIET", 0)
    monkeypatch.setattr(history.asyncio, "sleep", lambda _, sleep=asyncio.sleep: sleep(0))
    world = World(tg.Log(":memory:"), {101: set(range(1, 300)), 102: {300}})
    work = lane(world)
    await work.choose()
    while await work.step():
        pass
    world.log.db.execute("DELETE FROM messages WHERE message_id=57")
    assert await work.check() == {"counted": 2, "same": 1, "different": {}, "not_whole_yet": 0,
                                  "mended": {"101": {"telegram": 299, "log": 299, "log_had": 298}}}  # fmt: skip


@pytest.mark.parametrize("when", ["before", "count", "equal", "repair", "reconnect"])
async def test_a_check_waits_for_invalidated_history_to_be_read_again(monkeypatch, when):
    monkeypatch.setattr(history.asyncio, "sleep", lambda _, sleep=asyncio.sleep: sleep(0))
    a = World(tg.Log(":memory:"), {101: {1, 2}})
    work = lane(a)
    await work.choose()
    await settled(work)
    if when != "equal":
        a.log.db.execute("DELETE FROM messages WHERE message_id=1")
    a.asked.clear()

    def invalidate():
        if when == "reconnect":
            if a.log.has(101, 1):
                a.log.invalidate(101)
                work.follow_chosen()
        elif when in ("count", "equal") or a.asked[-1][1]:
            a.log.invalidate(101)

    if when == "before":
        a.log.invalidate(101)
    else:
        a.meanwhile = invalidate
    checked = await work.check()
    assert checked == {"counted": 0, "same": 0, "mended": {}, "different": {}, "not_whole_yet": 1}
    if when == "repair":
        assert a.asked[-1][1] != 0
    if when != "reconnect":
        assert a.log.top_span(101) is None
    a.meanwhile = lambda: None
    await work.choose()
    await settled(work)
    assert (await work.check())["same"] == 1 and a.log.has(101, 1)


async def test_check_does_not_count_a_chat_invalidated_while_counting_another():
    a = World(tg.Log(":memory:"), {101: {1}, 102: {2}})
    work = lane(a)
    await work.choose()
    await settled(work)

    def meanwhile():
        if a.asked[-1][0] == 102:
            a.log.invalidate(101)

    a.meanwhile = meanwhile
    checked = await work.check()
    assert checked["counted"] == checked["same"] == checked["not_whole_yet"] == 1


def test_only_unfinished_chats_are_read_and_ties_follow_chat_order():
    log = tg.Log(":memory:")
    work = lane(World(log, {}))
    log.db.executemany("INSERT INTO spans VALUES(?,?,?)", [
        (102, 7, 9), (102, 2, 4), (101, 3, 15), (101, 7, 9), (101, 2, 20),
        (100, 1, 8), (103, 11, 11),
    ])
    seen = []
    log.db.row_factory = lambda cursor, row: seen.append(row) or row
    assert list(log.holes().items()) == [(101, (7, 15)), (102, (7, 4)), (103, (11, 0))]
    assert len(seen) == 3
    log.db.row_factory = None
    assert work.hole() == (101, 7, 15)
    log.db.execute("INSERT INTO spans VALUES(103, 5, NULL)")
    assert log.holes()[103] == (11, None)


async def test_skipped_history_is_read_again_even_when_already_followed():
    a = World(tg.Log(":memory:"), {101: {1, 2}})
    work = lane(a)
    await work.choose()
    await settled(work)
    a.log.remember("skipped 101", 1)
    work.follow_chosen()
    assert (await work.check())["not_whole_yet"] == 1
    await settled(work)
    assert (await work.check())["same"] == 1


async def test_it_gives_way_and_slows_down_for_good(monkeypatch):
    elapsed, attempts = 0.0, []

    class Timed(World):
        async def __call__(self, request, *args, **kwargs):
            if isinstance(request, f.messages.GetHistoryRequest):
                attempts.append(elapsed)
                if len(attempts) == 2:
                    raise errors.FloodWaitError(request, capture=2)
            return await super().__call__(request, *args, **kwargs)

    world = Timed(tg.Log(":memory:"), {101: set(range(1, 900))})
    work = lane(world, pace=0.01)
    await work.choose()
    world.busy = 1

    async def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert elapsed < 5
        if world.busy and elapsed >= 0.2:
            world.busy, world.quiet = 0, elapsed

    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(history, "asyncio", SimpleNamespace(sleep=advance, timeout=asyncio.timeout))
    await work.step()
    assert len(attempts) == 1 and not world.busy and attempts[0] - world.quiet >= 0.5

    await work.step()
    _, refused, retried = attempts
    assert 3 <= retried - refused < 3.1
    assert len(world.asked) == 2
    assert work.pace == 1.0 and lane(world, pace=0.01).pace == 1.0


async def test_pace_recovers_after_calm_pages(monkeypatch):
    elapsed, faults = 0.0, {1: errors.FloodWaitError(None, capture=2), 2: errors.FloodPremiumWaitError(None, capture=2)}
    calls = 0

    class Recovering(World):
        async def __call__(self, request, *args, **kwargs):
            nonlocal calls
            if isinstance(request, f.messages.GetHistoryRequest):
                calls += 1
                if err := faults.pop(calls, None):
                    raise err
            return await super().__call__(request, *args, **kwargs)

    world = Recovering(tg.Log(":memory:"), {101: set(range(1, 15000))})
    work = lane(world, pace=1.0)
    await work.choose()

    async def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(history, "asyncio", SimpleNamespace(sleep=advance, timeout=asyncio.timeout))

    # Two consecutive waits push pace from 1.0 -> 2.0 -> 4.0, and the single clean retry does not lower it.
    await work.step()
    assert work.pace == 4.0 and world.log.fact("pace") == 4.0

    # Idle time alone never lowers pace without actual clean pages.
    elapsed += 3600
    assert work.pace == 4.0

    # A FloodWait after CALM - 1 clean pages (1 retry + CALM - 2 steps) resets the streak instead of recovering early.
    for _ in range(history.CALM - 2):
        await work.step()
    assert work.pace == 4.0
    faults[calls + 1] = errors.FloodWaitError(None, capture=1)
    await work.step()
    assert work.pace == 8.0

    # The retry above counted as clean page 1; pace stays 8.0 through page CALM - 1, then halves on page CALM.
    for _ in range(history.CALM - 2):
        await work.step()
    assert work.pace == 8.0
    await work.step()
    assert work.pace == 4.0 and lane(world, pace=1.0).pace == 4.0

    # Further sustained calm pages ease pace all the way back to rules["pace"], persisted across restarts.
    for expected in (2.0, 1.0):
        for _ in range(history.CALM):
            await work.step()
        assert work.pace == expected and lane(world, pace=1.0).pace == expected

    # Never drops below configured pace.
    for _ in range(history.CALM):
        await work.step()
    assert work.pace == 1.0



@pytest.mark.parametrize(("keep", "skip", "chosen"), [
    (["people"], [], {101, 102}), (["people", "bots"], ["@masha"], {102, 9}), (["folder работа"], [], {102}),
    (["groups"], [], {-1000000000500}), (["crowds", "channels"], [], {-1000000000501, -1000000000502}),
    (["Маша"], [], {101, 102}), (["101"], ["people"], set()), ([], [], set())])  # fmt: skip
async def test_which_chats(keep, skip, chosen):
    world = World(tg.Log(":memory:"), {101: {1}, 102: {2}})
    look = {"photo": t.ChatPhotoEmpty(), "date": NOW, "access_hash": 1}
    world._learn(t.User(9, bot=True, first_name="Бот", access_hash=1))
    world._learn(t.Channel(501, "Площадь", megagroup=True, username="square", **look))
    world._learn(t.Channel(502, "Новости", broadcast=True, **look))
    for i in (101, 102):
        world.names[i] = ("маша", "Маша")
    for p in (9, -1000000000500, -1000000000501, -1000000000502, 777000):
        world.latest[p] = (NOW, 3, False)
    work = lane(world, keep=keep, skip=skip)
    await work.choose()
    assert work.chosen == chosen and not work.unknown
    assert world.log.follow == {101, 102, 9, -1000000000500, -1000000000501} | (chosen & {-1000000000502})


def test_the_settings_are_read_with_care():
    assert history.rules({}, "main") == history.USUAL
    own = {"history": {"pace": 2, "work": {"keep": ["folder X"]}, "spare": False}}
    assert history.rules(own, "main")["pace"] == 2 and history.rules(own, "work") == {"keep": ["folder X"], "skip": [], "pace": 2, "most_mb": 0}
    assert history.rules(own, "spare") is None and history.rules({"history": False}, "main") is None
    with pytest.raises(SystemExit, match="kep"):
        history.rules({"history": {"kep": []}}, "main")


async def test_skipped_news_leave_a_mark(account):
    box, log = account._message_box, account.log
    everybody = {101, -1000000000500}
    box.load(t.updates.State(5, 0, int(NOW.timestamp()), 0, 0), [])
    log.follow = set(everybody)
    box.try_begin_get_diff(500, "news of a channel that was never counted")
    assert account.torn == {-1000000000500} and log.follow == {101}
    account.torn, log.follow = set(), set(everybody)
    box.map[500] = State(pts=5, deadline=0)
    box.try_begin_get_diff(500, "x")
    assert not account.torn
    asked = box.get_channel_difference(account._mb_entity_cache)
    dialog = t.Dialog(t.PeerChannel(500), 9, 0, 0, 0, 0, 0, 0, t.PeerNotifySettings(), pts=99)
    box.apply_channel_difference(asked, t.updates.ChannelDifferenceTooLong(dialog, [], [], [], final=True), account._mb_entity_cache)
    assert account.torn == {-1000000000500}
    account.torn, log.follow = set(), set(everybody)
    box.try_begin_get_diff(tg.ENTRY_ACCOUNT, "x")
    box.apply_difference(t.updates.DifferenceTooLong(50), account._mb_entity_cache)
    assert account.torn == {0} and not log.follow


async def test_a_look_at_the_settings_does_not_hide_what_was_skipped(monkeypatch):
    a, listed = World(tg.Log(":memory:"), {101: set(range(1, 11))}), []

    async def learn():
        listed.append(1)
        await asyncio.sleep(0)
        a.place_all()
    monkeypatch.setattr(a, "learn_names", learn)
    work = lane(a, keep=["people"])
    await work.choose()
    while await work.step():
        pass
    a.chats[101] |= set(range(11, 17))
    a._lost(0)
    await work.choose()
    a.log.add([tg.brief(t.Message(16, t.PeerUser(101), message="m16", date=NOW))], live=True)
    await asyncio.gather(*(tg.Account.caught_up(a) for _ in range(3)))
    while await work.step():
        pass
    assert set(a.log.within(101, 0, 99)) == a.chats[101] and listed == [1]


async def settled(work):
    while await work.step():
        pass


async def test_what_changes_while_a_page_is_on_its_way_stays_changed():
    a = World(tg.Log(":memory:"), {101: set(range(1, 51))})
    work = lane(a)
    await work.choose()

    def meanwhile():
        a.meanwhile = lambda: None
        a.edited[5] = "new words"
        a.log.add([tg.brief(a.shown(101, 5))], live=True)
        del a.edited[5]
        a.gone([7], None)
    a.meanwhile = meanwhile
    await settled(work)
    there = {m["id"]: m for m in a.log.read(101, 99)}
    assert there[5]["text"] == "new words" and there[7]["deleted"] and 7 not in a.log.within(101, 0, 99)


@pytest.mark.parametrize("killed", [False, True])
async def test_after_a_break_the_known_past_is_read_again(killed):
    log, chats = tg.Log(":memory:"), {101: set(range(1, 101)), 102: set(range(201, 211))}
    a = World(log, chats)
    work = lane(a, keep=["101"])
    await work.choose()
    await settled(work)
    a.edited[40] = "corrected"
    chats[101].remove(41)
    chats[102].add(212)
    a._lost(tg.ALL_CHATS)
    if killed:
        a, edited = World(log, chats), a.edited
        a.edited, work = edited, lane(a, keep=["101"])
        await work.choose()
    assert work.report()["whole"] == 0 and work.report()["state"] != "whole"
    a.asked.clear()
    await settled(work)
    there = {m["id"]: m for m in log.read(101, 999)}
    assert there[40]["text"] == "corrected" and there[41]["deleted"] and work.report()["whole"] == 1
    assert log.within(102, 0, 999) == [212] and min(at for chat, at in a.asked if chat == 102) > 210


def test_unchecked_warns_for_gaps_and_chats_outside_the_followed_history():
    a = World(tg.Log(":memory:"), {})
    app, work = server.Telex([a], "http://x"), lane(a)
    app.lanes[a.alias] = work
    work.chosen = {101, 102, 103, 104, 105, 106}
    a.log.follow = {101, 102, 103, 104, 105, 107}
    work.closed[105] = "closed"
    a.log.remember("unchecked 0", "2026-12-25")
    a.log.db.executemany("INSERT INTO spans VALUES(?,?,?)",
                         [(101, 1, 5), (102, 1, 3), (102, 6, 9), (103, 0, 4), (105, 1, 8)])
    assert work.whole() == {101, 103, 104}
    for chat in (None, 101, 102, 103, 104, 105, 106, 107):
        assert ("unchecked" in app.unchecked(a, chat, [], None)) == (chat not in work.whole())
    assert not app.unchecked(a, 102, [{"date": "2026-12-26"}], None)


async def test_the_log_says_what_was_not_checked_since_news_were_skipped():
    a, mcp = World(tg.Log(":memory:"), {101: set(range(1, 101)), 102: set(range(201, 211))}), MCPServer("x")
    app, work = server.Telex([a], "http://x"), lane(a, keep=["101"])
    server.register(mcp, app)
    app.lanes = {"main": work}

    async def unchecked(tool="read", **how):
        return "unchecked" in local.said(await mcp.call_tool(tool, {"local": True} | how))
    await work.choose()
    await settled(work)
    a.log.add([tg.brief(a.shown(102, 205)), {"chat_id": 102, "id": 300, "date": "2099-01-01T00:00:00+00:00", "text": "m300"}])
    assert not await unchecked(chat="102")
    a._lost(tg.ALL_CHATS)
    assert await unchecked(chat="101") and await unchecked(chat="102") and await unchecked("search", query="m205")
    assert not await unchecked(chat="102", limit=1) and not await unchecked("search", query="m300", since="2098-01-01")
    assert not await unchecked(chat="-1000000000500")
    await a.mend()
    await work.choose()
    assert await unchecked(chat="101")
    await settled(work)
    assert not await unchecked(chat="101") and await unchecked(chat="102")


async def test_a_look_at_the_settings_while_the_lists_begin_anew_hides_nothing(monkeypatch):
    a, go = World(tg.Log(":memory:"), {101: set(range(1, 11))}), asyncio.Event()

    async def learn():
        await go.wait()
        a.place_all()
    monkeypatch.setattr(a, "learn_names", learn)
    work = lane(a)
    await work.choose()
    await settled(work)
    a.chats[101] |= set(range(11, 17))
    a._lost(tg.ALL_CHATS)
    asked = asyncio.create_task(tg.Account.caught_up(a))
    await asyncio.sleep(0.01)
    await work.choose()
    go.set()
    await asked
    a.chats[101].add(17)
    a.log.add([tg.brief(a.shown(101, 17))], live=True)
    await settled(work)
    assert set(a.log.within(101, 0, 99)) == a.chats[101]


async def test_the_past_stops_at_the_size_that_the_settings_allow(tmp_path):
    world = World(tg.Log(tmp_path / "main.db"), {101: list(range(1, 900))})
    work = lane(world, most_mb=1)
    await work.choose()
    assert await work.step()
    world.log.db.execute("CREATE TABLE much(x)")
    world.log.db.execute("INSERT INTO much VALUES(zeroblob(2000000))")
    world.log.db.commit()
    world.log.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    pages = world.pages
    assert not await work.step() and "1 MB" in work.state and world.pages == pages
