import asyncio
from types import SimpleNamespace

import pytest
from conftest import NOW, TEAM, Fake
from telethon import errors
from telethon._updates.messagebox import State
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import groups, tg

GROUP = -1000000000500


class Silent(Fake):
    """Telegram that tells nothing about a group by itself."""
    online = True

    def __init__(self, there=7, timeout=20):
        super().__init__()
        self.there, self.timeout = there, timeout
        self._message_box.map[500] = State(pts=5, deadline=9e9)

    async def __call__(self, r, *a, **k):
        if not isinstance(r, f.updates.GetChannelDifferenceRequest):
            return await super().__call__(r)
        self.sent.append(r)
        if self.fail:
            raise self.fail
        if r.pts >= self.there:
            return t.updates.ChannelDifferenceEmpty(self.there, final=True, timeout=self.timeout)
        m = t.Message(3, t.PeerChannel(500), message="на минуту", date=NOW)
        return t.updates.ChannelDifference(self.there, [m], [], [TEAM], [], final=True, timeout=self.timeout)


async def test_what_did_not_come_by_itself_is_fetched_at_once():
    a = Silent()
    assert await groups.look(a, GROUP) == 20 and a.sent[-1].pts == 5
    box, late = a._message_box, a._updates_queue.get_nowait()
    box.process_updates(late, a._mb_entity_cache, [])
    asked = box.get_channel_difference(a._mb_entity_cache)
    news, *_ = box.apply_channel_difference(asked, await a(asked), a._mb_entity_cache)
    assert [u.message.message for u in news if isinstance(u, t.UpdateNewChannelMessage)] == ["на минуту"] and box.map[500].pts == 7


async def test_nothing_is_fetched_twice():
    a = Silent(there=5)
    assert await groups.look(a, GROUP) == 20 and a._updates_queue.empty()
    a._message_box.getting_diff_for.add(500)
    asked = len(a.sent)
    assert await groups.look(a, GROUP) == groups.LATEST and len(a.sent) == asked


async def test_ten_groups_are_open_from_the_start_first_those_where_the_owner_speaks():
    a = Silent()
    a._mb_entity_cache.set_self_user(7, False, 5)
    row = lambda chat, id, who: {"chat_id": chat, "id": id, "from_id": who, "text": "а", "date": tg.datetime.now(tg.UTC).isoformat()}
    for n in range(12):
        a.log.add([row(GROUP - n, i, 101) for i in range(1, 3 + n)], live=True)
    a.kinds[GROUP - 50] = "channel"
    a.log.db.execute("INSERT INTO chats(peer_id, kind) VALUES(?, 'channel')", (GROUP - 51,))
    for channel in (GROUP - 50, GROUP - 51):
        a.log.add([row(channel, i, 101) for i in range(1, 40)], live=True)
    a.log.add([row(GROUP, 90, 7), row(101, 1, 7)], live=True)
    found = await groups.chosen(a)
    assert found == [GROUP, *(GROUP - n for n in range(11, 2, -1))]


async def test_trouble_in_one_group_does_not_silence_the_others(monkeypatch):
    a, asked = Silent(), []

    async def chosen(_):
        return [1, 2, 3]

    async def look(_, chat):
        asked.append(chat)
        if chat == 2:
            raise errors.PersistentTimestampOutdatedError(None)
        return 30

    async def sleep(_):
        raise asyncio.CancelledError
    monkeypatch.setattr(groups, "chosen", chosen)
    monkeypatch.setattr(groups, "look", look)
    monkeypatch.setattr(groups, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await groups.keep(a)
    assert asked == [1, 2, 3]


async def test_a_closed_group_is_left_alone_and_a_pause_is_kept(monkeypatch):
    a, slept = Silent(), []

    async def chosen(_):
        return [GROUP]

    async def sleep(seconds):
        slept.append(seconds)
        a.fail = {1: errors.FloodWaitError(None, 77), 2: errors.ChannelPrivateError(None)}.get(len(slept))
        if len(slept) == 4:
            raise asyncio.CancelledError
    monkeypatch.setattr(groups, "chosen", chosen)
    monkeypatch.setattr(groups, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await groups.keep(a)
    assert slept == [20, 78, 30, 30] and len(a.sent) == 3


@pytest.mark.parametrize(("name", "args"), [("busiest", (7,)), ("attached", ("2026-12-30T00:00:00+00:00", ("photo",)))])
def test_only_the_last_day_of_a_large_log_is_read(name, args):
    log, asked = tg.Log(":memory:"), []
    log.db.set_trace_callback(asked.append)
    getattr(log, name)(*args)
    log.db.set_trace_callback(None)
    [plan] = [" ".join(r[3] for r in log.db.execute(f"EXPLAIN QUERY PLAN {sql}")) for sql in asked]
    assert "messages USING INDEX by_seq (seq>?)" in plan
