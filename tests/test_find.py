import asyncio
import logging
import re
import unicodedata
from datetime import timedelta
from types import SimpleNamespace

import pytest
from conftest import MASHA, MASHA2, NOW, TEAM, Fake, message
from mcp.server.mcpserver import MCPServer
from telethon import TelegramClient, errors
from telethon._updates import EntityCache
from telethon._updates.messagebox import ENTRY_ACCOUNT, State
from telethon.sessions import MemorySession
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import act, server, tg


def row(chat, id, date, sender, text, **extra):
    return {"chat_id": chat, "id": id, "date": f"{date}T10:00:00+00:00", "from_id": sender,
            "text": text, **extra}  # fmt: skip


def tools(account):
    mcp = MCPServer("x")
    server.register(mcp, server.Telex([account], "http://x"))

    async def ask(name, **args):
        return str(await mcp.call_tool(name, args))
    return ask


def answered(id):
    """The owner writes to Masha."""
    mine = message(id, MASHA.id, "да")
    mine.out = True
    return SimpleNamespace(message=mine, chat_id=MASHA.id)


@pytest.fixture
def log():
    log = tg.Log(":memory:")
    log.add([row(5, 1, "2026-12-01", 5, "смета раз"), row(5, 2, "2026-12-02", 7, "смета два"),
             row(-100, 3, "2026-12-03", 5, "смета три"), row(-100, 4, "2026-12-04", 5, "")])  # fmt: skip
    return log


@pytest.mark.parametrize(("args", "ids"), [
    ({"query": "смета"}, [3, 2, 1]),
    ({"query": "смета", "sender": 5}, [3, 1]),
    ({"query": "смета", "sender": 5, "chat_id": 5}, [1]),
    ({"query": "", "sender": 5}, [4, 3, 1]),
    ({"query": "", "sender": 5, "limit": 1}, [4]),
    ({"query": "смета", "since": "2026-12-02T00:00:00"}, [3, 2]),
    ({"query": "", "since": "2026-12-02T00:00:00", "until": "2026-12-04T00:00:00"}, [3, 2]),
    ({"query": ""}, []), ({"query": "!!!", "sender": 5}, []),
])  # fmt: skip
def test_log_by_sender_and_date(log, args, ids):
    assert [m["id"] for m in log.search(**({"chat_id": None, "limit": 9} | args))] == ids


def test_missing_keeps_unknown_rows_in_input_order_including_duplicates(log):
    log.deleted([1], 5)
    large = 2**53 + 1
    log.add([row(large, 1, "2026-12-01", 5, "known")])
    first = {"chat_id": large - 1, "id": 1}
    second = {"chat_id": 5, "id": 3}
    duplicate = first.copy()
    rows = [first, {"chat_id": 5, "id": 1}, second, {"chat_id": large, "id": 1}, duplicate]
    assert log.missing([]) == []
    missing = log.missing(rows)
    assert missing == [first, second, duplicate]
    assert missing[0] is first and missing[1] is second and missing[2] is duplicate


def test_an_end_date_takes_in_its_day():
    assert tg.moment("2026-12-02", end=True) == tg.moment("2026-12-03")
    assert tg.moment("2026-12-02T03:00:00+04:00") == tg.moment("2026-12-01T23:00:00")
    assert tg.moment("") is None


def test_only_people_with_the_last_word_wait_for_an_answer():
    def talk(entity=MASHA, user=True, **extra):
        last = message(1, 101, "?")
        for k, v in extra.items():
            setattr(last, k, v)
        return SimpleNamespace(message=last, entity=entity, is_user=user)

    bot = t.User(id=9, first_name="Бот", bot=True)
    assert tg.unanswered(talk())
    assert not tg.unanswered(talk(out=True)) and not tg.unanswered(talk(bot))
    assert not tg.unanswered(talk(user=False))
    assert not tg.unanswered(talk(t.User(id=7, is_self=True)))
    assert not tg.unanswered(talk(action=t.MessageActionContactSignUp()))


async def test_tools_take_the_new_filters(account, monkeypatch):
    async def several(limit):
        for d in [d async for d in account.iter_dialogs() if d.id == 101] * 3:
            yield d

    ask = tools(account)
    await account.learn_names()
    assert "оплатим" in await ask("chats", unanswered=True)
    monkeypatch.setattr(account, "waiting", several)
    assert "other chats" in await ask("chats", unanswered=True, limit=2)
    assert "other chats" not in await ask("chats", unanswered=True, limit=3)
    account.log.add([row(101, 40, "2026-12-05", 101, "из архива")])
    account.now = {40: message(40, 101, "из архива")}
    account.sent.clear()
    assert "из архива" in await ask("search", sender="@masha", since="2026-12-01")
    assert not [r for r in account.sent if "Search" in type(r).__name__]
    assert "из архива" not in await ask("search", sender="@masha", until="2026-12-04")
    assert "оплатим" in await ask("search", query="оплатим", chat="@masha", sender="@masha")
    with pytest.raises(Exception, match="give a query"):
        await ask("search")


def test_own_old_messages_get_their_sender(log):
    log.add([{**row(5, 9, "2026-12-05", None, "мое"), "out": True}, row(5, 8, "2026-12-05", None, "?"),
             {**row(5, 7, "2026-12-04", None, "давно"), "outgoing": True},
             {**row(5, 6, "2026-12-04", None, "true"), "outgoing": False}])
    log.own(77)
    assert [m["id"] for m in log.search("", None, 9, sender=77)] == [9, 7]


async def test_login_codes_in_an_old_archive_stay_closed(account):
    account.log.add([row(777000, 1, "2026-12-05", 777000, "Login code 12345"),
                     row(101, 1, "2026-12-01", 101, "code?")])
    assert [m["chat_id"] for m in account.log.search("code", None, 9)] == [101]
    assert account.log.search("code", 777000, 9) == account.log.search("", None, 9, 777000) == []
    assert [d.id async for d in account.waiting(30)] == [101]


def test_a_kind_narrows_the_log(tmp_path):
    log = tg.Log(tmp_path / "a.db")
    log.add([{"chat_id": 1, "id": i, "date": f"2026-01-0{i}", "text": "счет", "media": media}
             for i, media in ((1, "voice"), (2, "photo"), (3, None))])
    log.db.execute("INSERT INTO messages(peer_id, message_id, date, text, payload) VALUES "
                   "(1, 4, '2026-01-04', '', '{\"id\":4,\"media\":\"X\",\"media_kind\":\"voice\"}')")
    log.number(commit=True)
    assert [r["id"] for r in log.search("", None, 9, kind="voice")] == [4, 1]
    assert [r["id"] for r in log.search("счет", None, 9, kind="voice")] == [1]
    log.add([{"chat_id": 1, "id": 5, "date": "2026-01-05", "text": "", "media": "video_note"}])
    assert log.search("", None, 1, kind="voice")[0]["id"] == 5


async def test_only_the_newest_chats_are_listed_and_the_rest_is_asked_by_name(monkeypatch):
    a = Fake()
    await a.learn_names()
    monkeypatch.setattr(tg, "PAGE", 2)
    old = message(5, MASHA2.id, "давно")
    a.tops = [old]
    a.latest[MASHA2.id], a.kinds[MASHA2.id] = (old.date, 5, False), "person"
    a.sent.clear()
    assert [d.id async for d in a.listed("person", unread=False, limit=30)] == [MASHA.id, MASHA2.id]
    assert [type(r).__name__ for r in a.sent] == ["GetDialogsRequest", "GetPeerDialogsRequest"]
    a.sent.clear()
    a.read_up_to[MASHA2.id] = {"owner": 5}
    assert [d.id async for d in a.listed("", unread=True, limit=30)] == [MASHA.id]
    assert not [d async for d in a.listed("channel", unread=False, limit=30)]
    assert {type(r).__name__ for r in a.sent} == {"GetDialogsRequest"}


@pytest.mark.parametrize("left", [False, True])
async def test_a_chat_that_was_left_is_not_listed_again(monkeypatch, left):
    a = Fake()
    await a.learn_names()
    monkeypatch.setattr(tg, "PAGE", 2)
    last = t.Message(5, t.PeerChannel(TEAM.id), message="пока", date=NOW)
    await a._seen(SimpleNamespace(message=last, chat_id=tg.utils.get_peer_id(TEAM)))
    a.tops = [last]
    a.team = t.Channel(TEAM.id, TEAM.title, t.ChatPhotoEmpty(), NOW, access_hash=4, megagroup=True, left=left)
    assert (TEAM.title in await tools(a)("chats", kind="group")) != left


async def test_waiting_and_pinned_follow_events():
    a = Fake()
    await a.learn_names()
    ask = tools(a)
    assert MASHA.last_name in await ask("chats", unanswered=True) and a.read_up_to[MASHA.id] == {"owner": 0, "them": 0}
    await a._seen(answered(50))
    assert MASHA.last_name not in await ask("chats", unanswered=True)
    await a._gone(SimpleNamespace(deleted_ids=[50], chat_id=None))
    assert MASHA.last_name in await ask("chats", unanswered=True)
    a.latest[5] = a.latest[MASHA.id]
    peer = t.DialogPeer(t.PeerUser(5))
    await a._pinned(t.UpdateDialogPinned(peer, pinned=True))
    assert max(a.latest, key=a._when) == 5
    await a._pinned(t.UpdateDialogPinned(peer, pinned=False))
    assert not a.pinned


async def test_an_answer_taken_back_by_the_agent_makes_the_person_wait_again(monkeypatch):
    async def gone(*_, **__):
        return [t.messages.AffectedMessages(1, 1)]

    a = Fake()
    monkeypatch.setattr(a, "delete_messages", gone)
    await a.learn_names()
    ask = tools(a)
    await a._seen(answered(50))
    a.gone([50], -1000000000007)
    assert MASHA.last_name not in await ask("chats", unanswered=True)
    await act.delete(a, await a.get_input_entity(MASHA.id), 50)
    assert MASHA.last_name in await ask("chats", unanswered=True)


async def test_the_line_is_asked_not_assumed(monkeypatch):
    a = Fake()
    assert await a.answers()
    a.fail = ConnectionError()
    assert not await a.answers()


async def test_after_a_break_of_the_line_what_was_missed_is_asked_for(monkeypatch):
    a, asked = Fake(), []

    async def note(self, *_):
        asked.append(1)
        await asyncio.sleep(0)

    monkeypatch.setattr(TelegramClient, "get_me", note)
    monkeypatch.setattr(TelegramClient, "catch_up", note)
    await asyncio.gather(*(a._handle_auto_reconnect() for _ in range(5)))
    assert len(asked) == 2
    await a._handle_auto_reconnect()
    assert len(asked) == 4


async def test_a_short_wait_is_waited_out_and_counted(monkeypatch):
    a = tg.Account("main", MemorySession(), 1, "x", tg.Log(":memory:"))
    told = [40, 2]

    async def call(self, *_):
        if told:
            raise errors.FloodWaitError(None, told.pop())
        return "ok"

    async def sleep(_):
        pass
    monkeypatch.setattr(tg.TelegramClient, "_call", call)
    monkeypatch.setattr(tg.asyncio, "sleep", sleep)
    trail = []
    tg.WIRE.set(trail)
    with pytest.raises(errors.FloodWaitError):
        await a(f.help.GetConfigRequest())
    assert await a(f.help.GetConfigRequest()) == "ok"
    assert [name for name, _ in trail] == ["wait", "GetConfig", "GetConfig", "GetConfig"]


async def test_an_accent_written_as_a_sign_of_its_own_is_the_same_name():
    a = Fake()
    a._learn(t.User(id=201, first_name="José", access_hash=1))
    a._learn(t.User(id=202, first_name="Jose", access_hash=1))
    for form in ("NFC", "NFD"):
        assert a.candidates(unicodedata.normalize(form, "José")) == [201]


@pytest.mark.parametrize("address", ["@masha", "https://t.me/masha", "t.me/masha/5", "+79990000000", "https://telegram.me/masha",
                                     "www.telegram.dog/Masha", "https://t.me/@masha", "t.me/masha/5?single"])
async def test_an_address_leads_to_the_one_who_has_it_now(monkeypatch, address):
    a, new = Fake(), t.User(id=103, first_name="Другая", access_hash=9, username="masha", phone="79990000000")
    was = t.User(id=101, first_name="Маша", access_hash=1, username="masha", phone="79990000000")
    a.session.process_entities(t.contacts.ResolvedPeer(t.PeerUser(101), [], [was]))
    asked = Fake.__call__

    async def call(self, request, *args, **more):
        if isinstance(request, f.contacts.ResolveUsernameRequest | f.contacts.ResolvePhoneRequest):
            return t.contacts.ResolvedPeer(t.PeerUser(103), [], [new])
        if isinstance(request, f.users.GetUsersRequest):
            return [was]
        return await asked(self, request, *args, **more)

    monkeypatch.setattr(Fake, "__call__", call)
    assert (await a.get_input_entity(address)).user_id == 101
    was = t.User(id=101, first_name="Маша", access_hash=1)
    assert (await a.get_input_entity(address)).user_id == 103
    assert a.usernames == {103: "masha"}


@pytest.mark.parametrize("channel", [False, True])
def test_corrections_and_deletions_among_missed_news_are_kept(channel):
    news = tg.News(logging.getLogger("x"))
    gone = t.UpdateDeleteChannelMessages(500, [4], 6, 1) if channel else t.UpdateDeleteMessages([4], 6, 1)
    if channel:
        news.map[500] = State(pts=5, deadline=0)
        news.getting_diff_for = {500}
        ask = f.updates.GetChannelDifferenceRequest(t.InputChannel(500, 4), t.ChannelMessagesFilterEmpty(), 5, 100)
        diff = t.updates.ChannelDifference(9, [], [gone], [], [], final=True)
        got, *_ = news.apply_channel_difference(ask, diff, EntityCache())
    else:
        news.map[ENTRY_ACCOUNT] = State(pts=5, deadline=0)
        news.getting_diff_for = {ENTRY_ACCOUNT}
        diff = t.updates.Difference([], [], [gone], [], [], t.updates.State(9, 0, tg.EPOCH, 0, 0))
        got, *_ = news.apply_difference(diff, EntityCache())
    assert got == [gone]


async def test_a_search_does_not_pass_the_log_for_the_present(account):
    account.log.add([row(101, 50 + i, "2026-12-05", 101, f"смета {i}") for i in range(3)])
    account.now = {50: message(50, 101, "передумала"), 51: None, 52: message(52, 101, "смета 2")}
    said = await tools(account)("search", query="смета")
    assert "смета 2" in said and "смета 0" not in said and "deleted" in said
    account.fail = errors.ChannelPrivateError(None)
    assert await account.confirm([row(-1000000000500, 9, "2026-12-05", 5, "x")]) == {(-1000000000500, 9)}


async def test_the_same_words_again_are_not_a_failure(account, monkeypatch):
    async def same(*_, **__):
        raise errors.MessageNotModifiedError(None)

    monkeypatch.setattr(account, "edit_message", same)
    account.now = {5: message(5, 101, "готово")}
    done = await act.edit(account, await account.get_input_entity(101), 5, "готово")
    assert done["text"] == "готово" and "already" in done["note"]


def walk(count):
    """An account with many chats: how many pages of them were asked for shows in `sent`."""
    a = Fake()
    people = [t.User(id=1000 + i, first_name=f"Гость{i}", access_hash=1) for i in range(count)]
    a.people = people

    async def dialogs():
        for i, who in enumerate(a.people):
            if i % tg.PAGE == 0:
                a.sent.append("page")
            yield SimpleNamespace(entity=who, id=who.id, is_user=True, message=None, dialog=SimpleNamespace(
                read_inbox_max_id=0, read_outbox_max_id=0, pinned=False, unread_mark=False))

    a.iter_dialogs = dialogs
    return a


async def test_a_username_without_its_sign_is_found_without_listing_every_chat(monkeypatch):
    a = Fake()
    await a.learn_names()
    a.named_at = 1
    monkeypatch.setattr(a, "learn_names", None)
    assert (await a.get_input_entity("masha")).user_id == MASHA.id


async def test_a_wrong_name_asks_for_the_newest_chats_only(monkeypatch):
    monkeypatch.setattr(tg, "PAGE", 10)
    a = walk(100)
    await a.learn_names()
    assert a.sent.count("page") == 10
    a.named_at -= 100
    a.looked_at, a.sent[:] = 0, []
    tries = await asyncio.gather(*(a.get_input_entity("Никто") for _ in range(3)), return_exceptions=True)
    assert all("matches no chat" in str(e) for e in tries) and a.sent.count("page") <= 2


async def test_a_new_chat_is_found_by_name(monkeypatch):
    monkeypatch.setattr(tg, "PAGE", 10)
    a = walk(100)
    await a.learn_names()
    a.looked_at, a.sent[:] = 0, []
    a.people.insert(0, t.User(id=5, first_name="Новенький", access_hash=1))
    a._mb_entity_cache.extend([a.people[0]], [])
    assert (await a.get_input_entity("Новенький")).user_id == 5 and a.sent.count("page") <= 3


async def test_a_name_changed_in_silence_is_found_once_a_day(monkeypatch):
    monkeypatch.setattr(tg, "PAGE", 10)
    a = walk(100)
    await a.learn_names()
    a.people[95] = t.User(id=1095, first_name="Переименован", access_hash=1)
    a._mb_entity_cache.extend([a.people[95]], [])
    a.looked_at, a.named_at = 0, a.named_at - 2 * tg.DAY
    assert (await a.get_input_entity("Переименован")).user_id == 1095


async def test_reading_asks_who_has_a_username_once_and_a_change_asks_again():
    a = Fake()
    tg.ERRAND.set(tg.Errand.READ)
    assert await a.get_input_entity("@masha") == await a.get_input_entity("@Masha")
    asked = len(a.sent)
    assert asked == 1
    tg.ERRAND.set(tg.Errand.CHANGE)
    await a.get_input_entity("@masha")
    assert len(a.sent) > asked


class Crowd(Fake):
    """Telegram with many chats, listed by page and by date as the real one does."""

    def __init__(self, count, log=None):
        super().__init__(log)
        self.order = [(i, NOW - timedelta(minutes=i)) for i in range(1, count + 1)]
        self.busy_now = self.most = self.asked = 0
        self.meanwhile = lambda: None

    async def __call__(self, r, *a, **k):
        if not isinstance(r, f.messages.GetDialogsRequest):
            return await super().__call__(r)
        self.asked, self.busy_now = self.asked + 1, self.busy_now + 1
        self.most = max(self.most, self.busy_now)
        await asyncio.sleep(0.01)
        rows = [(i, d) for i, d in self.order if not r.offset_date or d < r.offset_date][: r.limit]
        self.meanwhile()
        self.busy_now -= 1
        people = [t.User(i, first_name=f"Гость{i}", access_hash=1) for i, _ in rows]
        tops = [t.Message(i, t.PeerUser(i), message="а", date=d) for i, d in rows]
        return t.messages.DialogsSlice(len(self.order), [
            t.Dialog(m.peer_id, m.id, 0, 0, 0, 0, 0, 0, t.PeerNotifySettings()) for m in tops], tops, [], people)


async def test_many_chats_are_listed_side_by_side_and_whole():
    a = Crowd(1000)
    await a.learn_names()
    assert a.most == 1 and a.asked <= 11 and len(a.names) >= 1000
    a.asked = 0
    assert [d.id for d in await a.dialogs()] == list(range(1, 1001))
    assert 1 < a.most <= tg.LANES and a.asked <= 12
    a.asked = 0
    assert [d.id for d in await a.dialogs(250)] == list(range(1, 251)) and a.asked <= 3


async def test_a_start_knows_from_the_last_one_how_to_list_side_by_side():
    first = Crowd(1000)
    await first.learn_names()
    again = Crowd(1000, first.log)
    again.order = [(i, NOW + timedelta(minutes=2500 - i)) for i in range(2001, 2151)] + again.order
    await again.learn_names()
    assert again.most > 1 and set(range(1, 1001)) | set(range(2001, 2151)) <= set(again.names)


async def test_a_chat_that_moved_up_while_the_chats_were_listed_is_not_lost():
    a = Crowd(1000)
    await a.learn_names()

    def move():
        a.meanwhile = lambda: None
        a.order = [(700, NOW + timedelta(minutes=1)), *(x for x in a.order if x[0] != 700)]

    a.meanwhile = move
    assert sorted(d.id for d in await a.dialogs()) == list(range(1, 1001))


async def test_chats_asked_for_by_name_go_side_by_side(monkeypatch):
    a = Crowd(1000)
    await a.learn_names()
    now, most = 0, 0

    async def asked(peers):
        nonlocal now, most
        now, most = now + 1, max(most, now + 1)
        await asyncio.sleep(0.01)
        now -= 1
        return []

    monkeypatch.setattr(a, "_asked", asked)
    assert not [d async for d in a.confirmed(list(range(1, 1001)), 300)]
    assert most == tg.LANES


async def test_a_list_with_the_service_chat_in_it_still_says_that_there_are_more(monkeypatch):
    a = Crowd(200)
    a.order[5] = (server.api.SERVICE_PEER, a.order[5][1])
    monkeypatch.setattr(server, "local_call", lambda: True)
    assert server.MANY.keys() <= set(re.findall(r"\w+", await tools(a)("chats", limit=101)))
    assert not server.MANY.keys() & set(re.findall(r"\w+", await tools(a)("chats", limit=199)))


def sick(a, times, trouble=errors.RpcCallFailError):
    """One page in the middle is refused so many times, and the other ones come."""
    ask, a.refused, a.after = a.__class__.__call__, 0, 0

    class Sick(a.__class__):
        async def __call__(self, r, *args, **k):
            if isinstance(r, f.messages.GetDialogsRequest):
                self.after += bool(self.refused)
                if r.offset_date and r.offset_date < NOW - timedelta(minutes=400) and self.refused < times:
                    self.refused += 1
                    raise trouble(r)
            return await ask(self, r, *args, **k)

    a.__class__ = Sick


async def test_a_page_of_chats_that_telegram_fails_to_give_is_asked_for_again_and_the_others_are_kept(monkeypatch):
    monkeypatch.setattr(tg, "RECOVERY", 0, raising=False)
    a = Crowd(1000)
    await a.learn_names()
    a.asked = 0
    sick(a, 2)
    assert [d.id for d in await a.dialogs()] == list(range(1, 1001))
    assert a.refused == 2 and a.asked <= 13


@pytest.mark.parametrize("trouble", [errors.RpcCallFailError, lambda r: errors.FloodWaitError(r, 900)])
async def test_when_telegram_goes_on_failing_the_list_of_chats_stops_asking(monkeypatch, trouble):
    monkeypatch.setattr(tg, "RECOVERY", 0, raising=False)
    a = Crowd(3000)
    await a.learn_names()
    sick(a, 1000, trouble)
    with pytest.raises(errors.RPCError):
        await a.dialogs()
    asked = a.after
    await asyncio.sleep(0.1)
    assert a.after == asked <= 12
