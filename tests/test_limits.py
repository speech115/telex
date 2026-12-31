import asyncio
from types import SimpleNamespace

import pytest
from conftest import MASHA, MASHA2, Fake
from telethon import TelegramClient, errors
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import api, limits, tg

KNOWN, NEW = t.InputPeerUser(101, 1), t.InputPeerUser(102, 2)
GROUP, CHANNEL = t.InputPeerChannel(500, 4), t.InputPeerChannel(600, 4)


def say(peer, words="а"):
    return f.messages.SendMessageRequest(peer, words)


class Wired(Fake):
    """Goes through the real `_call`, where the counting is."""

    __call__ = TelegramClient.__call__


@pytest.fixture
def a(monkeypatch):
    a = Wired()
    a.reached, a.trouble, a.answer = [], None, SimpleNamespace()

    async def wire(self, sender, request, *_):
        if isinstance(request, f.messages.GetHistoryRequest):
            known = getattr(request.peer, "user_id", 0) == 101
            return t.messages.Messages([t.MessageEmpty(1, None)] if known else [], [], [], [])
        self.reached.append(request)
        if self.trouble:
            raise self.trouble
        return self.answer

    monkeypatch.setattr(TelegramClient, "_call", wire)
    a._sender, a.kinds[-1000000000600] = object(), "channel"
    a.daily = limits.Daily(a.log.db, 10, 2)
    a.session.process_entities(t.contacts.Found([], [], [], [t.User(i, access_hash=i) for i in range(1, 9)]))
    return a


async def test_a_day_has_so_many_messages(a):
    for _ in range(10):
        await a(say(KNOWN))
    with pytest.raises(api.Refused, match="10 messages in 24 hours.*next place is free at"):
        await a(say(KNOWN))
    assert len(a.reached) == 10
    a.log.db.execute("UPDATE spent SET at=at-?", (limits.DAY,))
    await a(say(KNOWN))


async def test_an_album_and_a_forward_count_as_many(a):
    await a(f.messages.ForwardMessagesRequest(KNOWN, list(range(1, 10)), KNOWN))
    with pytest.raises(api.Refused):
        await a(f.messages.SendMultiMediaRequest(KNOWN, [t.InputSingleMedia(t.InputMediaEmpty(), "") for _ in range(2)]))
    await a(say(KNOWN))


async def test_only_new_people_count_as_strangers(a):
    await a(say(KNOWN))
    for i in (1, 1, 2, 1):
        await a(say(t.InputPeerUser(i, i)))
    with pytest.raises(api.Refused, match="2 new people"):
        await a(say(t.InputPeerUser(3, 3)))
    a.latest[3] = (tg.EPOCH, 1, False)  # this one wrote first
    await a(say(t.InputPeerUser(3, 3)))


@pytest.mark.parametrize("request_", [
    f.channels.InviteToChannelRequest(t.InputChannel(500, 4), [t.InputUser(i, i) for i in (1, 2, 3)]),
    f.messages.CreateChatRequest([t.InputUser(i, i) for i in (1, 2, 3)], "а"),
    f.contacts.ImportContactsRequest([t.InputPhoneContact(i, f"+{i}", "", "") for i in (1, 2, 3)]),
    f.chatlists.JoinChatlistInviteRequest("x", [t.InputPeerChannel(i, i) for i in (1, 2, 3)]),
    f.chatlists.JoinChatlistUpdatesRequest(t.InputChatlistDialogFilter(2), [t.InputPeerChannel(i, i) for i in (1, 2, 3)]),
])  # fmt: skip
async def test_strangers_cannot_be_gathered_in_other_ways(a, request_):
    with pytest.raises(api.Refused, match="new people"):
        await a(request_)
    assert not a.reached


async def test_groups_can_be_joined_only_so_often(a):
    await a(f.channels.JoinChannelRequest(t.InputChannel(500, 4)))
    await a(f.messages.ImportChatInviteRequest("x"))
    with pytest.raises(api.Refused):
        await a(f.messages.ImportChatInviteRequest("y"))


async def test_a_phone_number_is_looked_up_only_so_often(a):
    for number in ("71", "+7 1", "72"):
        await a(f.contacts.ResolvePhoneRequest(number))
    with pytest.raises(api.Refused, match="new people"):
        await a(f.contacts.ResolvePhoneRequest("73"))


async def test_ones_own_places_are_free(a):
    for _ in range(12):
        await a(say(t.InputPeerSelf()))
        await a(say(t.InputPeerUser(a._self_id, 1)))  # what Telethon makes of one's own number
        await a(say(CHANNEL))
    await a(f.messages.SetTypingRequest(KNOWN, t.SendMessageTypingAction()))
    assert not a.log.db.execute("SELECT count(*) FROM spent").fetchone()[0]


async def test_what_telegram_refused_is_not_counted(a):
    a.trouble = errors.PeerFloodError(None)
    with pytest.raises(errors.PeerFloodError):
        await a(say(NEW))
    a.trouble = errors.ServerError(None, "", 500)
    with pytest.raises(errors.ServerError):
        await a(say(NEW))
    assert a.log.db.execute("SELECT what, who FROM spent").fetchall() == [("message", ""), ("stranger", str(MASHA2.id))]


async def test_a_batch_that_does_not_fit_takes_no_places(a):
    for _ in range(9):
        await a(say(KNOWN))
    with pytest.raises(api.Refused):
        await a([say(KNOWN), say(KNOWN)])
    assert len(a.reached) == 9
    await a(say(KNOWN))


@pytest.mark.parametrize("request_", [
    f.channels.InviteToChannelRequest(t.InputChannel(500, 4), [t.InputUser(1, 1), t.InputUser(2, 2)]),
    f.messages.CreateChatRequest([t.InputUser(1, 1), t.InputUser(2, 2)], "а"),
])  # fmt: skip
async def test_whom_telegram_could_not_add_is_not_counted(a, request_):
    a.answer = t.messages.InvitedUsers(t.UpdatesTooLong(), [t.MissingInvitee(2)])
    await a(request_)
    assert a.log.db.execute("SELECT who FROM spent").fetchall() == [("1",)]


async def test_calls_at_once_cannot_share_the_last_place(a):
    done = await asyncio.gather(*(a(say(t.InputPeerUser(i, i))) for i in range(1, 7)), return_exceptions=True)
    assert sum(isinstance(x, api.Refused) for x in done) == 4 and len(a.reached) == 2


async def test_an_ordinary_telex_counts_nothing(a):
    a.daily = None
    for _ in range(12):
        await a(say(NEW))
    assert MASHA.id == 101 and len(a.reached) == 12


async def test_every_way_to_send_that_telethon_knows_was_thought_of():
    """A new method that sends has to be counted, or named here as harmless."""
    fine = {"messages.sendReaction", "messages.sendPaidReaction", "messages.sendVote", "messages.sendScheduledMessages",
            "messages.sendWebViewData", "messages.sendWebViewResultMessage", "messages.sendBotRequestedPeer",
            "messages.sendEncrypted", "messages.sendEncryptedFile", "messages.sendEncryptedService"}  # fmt: skip
    ways = {name for name in api.METHODS if name.startswith(("messages.send", "messages.forward"))}
    counted = {api.name_of(kind) for kind in limits.SENDS}
    assert ways - counted == fine & ways
    ways = {name for name in api.METHODS if ".join" in name or name.startswith("contacts.resolvePhone")}
    fine = {"phone.joinGroupCall", "phone.joinGroupCallPresentation", "smsjobs.join"}  # of a chat that one is in; closed
    assert ways - {api.name_of(kind) for kind in limits.ENTERS} == fine & ways
