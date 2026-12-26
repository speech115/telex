import json
import re
from datetime import timedelta

import pytest
from conftest import NOW, TEAM, USERS, Fake
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import drafts, server

FORUM = t.Channel(id=600, title="Стройка", photo=t.ChatPhotoEmpty(), date=NOW, access_hash=9, megagroup=True, forum=True)


class Field(Fake):
    def __init__(self):
        super().__init__()
        self._mb_entity_cache.extend([], [FORUM])
        self._learn(FORUM)
        self.fields, self.before, self.after, self.lost = {}, None, None, False

    async def __call__(self, r, *a, **k):
        if isinstance(r, f.messages.GetPeerDialogsRequest):
            peer = tg_peer(r.peers[0].peer)
            row = t.Dialog(peer, 0, 0, 0, 0, 0, 0, 0, t.PeerNotifySettings(), draft=self.fields.get((id_of(peer), 0)))
            return t.messages.PeerDialogs([row], [], [TEAM, FORUM], USERS, None)
        if isinstance(r, f.messages.GetForumTopicsByIDRequest):
            row = t.ForumTopic(r.topics[0], NOW, t.PeerChannel(600), "т", 0, 0, 0, 0, 0, 0, 0, 0, t.PeerUser(101),
                               t.PeerNotifySettings(), draft=self.fields.get((600, r.topics[0])))  # fmt: skip
            return t.messages.ForumTopics(1, [row], [], [], [], 1)
        if isinstance(r, f.messages.GetAllDraftsRequest):
            rows = [t.UpdateDraftMessage(t.PeerUser(c) if c < 500 else t.PeerChannel(c), d, top_msg_id=top or None) for (c, top), d in self.fields.items()]
            return t.Updates(rows, USERS, [TEAM, FORUM], NOW, 0)
        if isinstance(r, f.channels.GetMessagesRequest):
            id = getattr(r.id[0], "id", r.id[0])
            at = t.MessageReplyHeader(reply_to_msg_id=40, forum_topic=True) if id not in (40, 41) else None
            row = t.Message(id, t.PeerChannel(600), NOW, "а", reply_to=at) if at else t.MessageService(
                id, t.PeerChannel(600), NOW, action=t.MessageActionTopicCreate("т", 0))  # fmt: skip
            return t.messages.ChannelMessages(1, 1, [row], [], [FORUM], USERS)
        if isinstance(r, f.messages.SendMessageRequest) and id_of(r.peer) == 600:
            at = t.MessageReplyHeader(reply_to_msg_id=r.reply_to.reply_to_msg_id, forum_topic=True)
            row = t.Message(90, t.PeerChannel(600), NOW, r.message, reply_to=at, out=True)
            return t.Updates([t.UpdateMessageID(90, r.random_id), t.UpdateNewChannelMessage(row, 1, 1)], USERS, [FORUM], NOW, 0)
        if isinstance(r, f.messages.SaveDraftRequest):
            [act() for act in [self.before] if act]
            self.sent.append(r)
            place = id_of(r.peer), getattr(r.reply_to, "top_msg_id", None) or 0
            if self.lost != "request":
                self.fields[place] = t.DraftMessage(r.message, NOW, reply_to=r.reply_to, entities=r.entities)
            if self.after:
                await self.after()
            if self.lost:
                raise ConnectionError
            return True
        return await super().__call__(r, *a, **k)

    def typed(self, text, chat=101, **more):
        self.fields[chat, 0] = t.DraftMessage(text, NOW + timedelta(hours=1), **more)

    async def hears(self, text):
        for event, callback in list(self._event_builders):
            if getattr(event, "types", None) is t.UpdateDraftMessage:
                await callback(t.UpdateDraftMessage(t.PeerUser(101), t.DraftMessage(text, NOW)))

    @property
    def saved(self):
        return [r for r in self.sent if isinstance(r, f.messages.SaveDraftRequest)]


def id_of(peer):
    return getattr(peer, "user_id", None) or peer.channel_id


def tg_peer(peer):
    return t.PeerUser(peer.user_id) if hasattr(peer, "user_id") else t.PeerChannel(peer.channel_id)


@pytest.fixture
def ask(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATE", tmp_path)
    account, mcp = Field(), MCPServer("x")
    server.register(mcp, server.Telex([account], "http://x"))

    async def ask(name, **args):
        [part] = (await mcp.call_tool(name, args)).content
        return json.loads(re.sub(r"⟦/?\w+⟧", "", part.text))

    ask.account = account
    return ask


async def test_words_lie_in_the_field_as_send_would_send_them(ask):
    done = await ask("draft_message", chat="@masha", text="буду **в 7**", reply_to=2, format="md")
    [r] = ask.account.saved
    assert (r.message, r.reply_to.reply_to_msg_id, type(r.entities[0])) == ("буду в 7", 2, t.MessageEntityBold)
    assert done["chat"]["name"] == "Маша Фёдорова" and done["draft"]["text"] == "буду **в 7**" and "nothing was sent" in done["note"]
    assert not any(isinstance(x, f.messages.SendMessageRequest) for x in ask.account.sent)
    one = await ask("read_draft", chat="@masha")
    [every] = (await ask("read_draft"))["drafts"]
    assert one["draft"] == done["draft"] and (every["chat"], every["mark"]) == (101, done["draft"]["mark"])


async def test_a_draft_link_can_change_without_changing_its_label(ask):
    for url in ("one", "two", "two"):
        text = f"[here](https://{url}.test)"
        done = await ask("draft_message", chat="@masha", text=text, format="md")
        assert done["draft"]["text"] == text
    assert len(ask.account.saved) == 2


async def test_a_different_link_already_in_the_field_belongs_to_the_owner(ask):
    ask.account.typed("here", entities=[t.MessageEntityTextUrl(0, 4, "https://owner.test")])
    with pytest.raises(Exception, match="nothing was saved.*owner.test"):
        await ask("draft_message", chat="@masha", text="[here](https://one.test)", format="md")
    assert not ask.account.saved


async def test_a_different_link_after_saving_is_not_ours(ask):
    async def later():
        ask.account.typed("here", entities=[t.MessageEntityTextUrl(0, 4, "https://owner.test")])

    ask.account.after = later
    with pytest.raises(Exception, match="not saved.*owner.test"):
        await ask("draft_message", chat="@masha", text="[here](https://one.test)", format="md")


async def test_what_the_owner_typed_stays_until_he_wants_it_gone(ask):
    a = ask.account
    for own in ({"text": "я тут думаю"}, {"text": "", "reply_to": t.InputReplyToMessage(1)}):
        a.typed(**own)
        with pytest.raises(Exception, match="nothing was saved.*mark") as e:
            await ask("draft_message", chat="@masha", text="да")
        assert not a.saved and own["text"] in str(e.value)
    a.typed("я тут думаю")
    old = (await ask("read_draft", chat="@masha"))["draft"]["mark"]
    a.typed("я тут думаю ещё")
    with pytest.raises(Exception, match="ещё"):
        await ask("draft_message", chat="@masha", text="да", replace=old)
    now = (await ask("read_draft", chat="@masha"))["draft"]["mark"]
    done = await ask("draft_message", chat="@masha", text="да", replace=now)
    assert done["draft"]["text"] == "да" and done["replaced"]["text"] == "я тут думаю ещё"


async def test_its_own_draft_is_improved_freely_until_the_owner_touches_it(ask):
    a = ask.account
    await ask("draft_message", chat="@masha", text="раз")
    await ask("draft_message", chat="@masha", text="раз")
    assert len(a.saved) == 1
    await ask("draft_message", chat="@masha", text="два")
    a.typed("два и три")
    with pytest.raises(Exception, match="два и три"):
        await ask("draft_message", chat="@masha", text="четыре")
    a.typed("")
    a.fields.clear()
    await ask("draft_message", chat="@masha", text="пять")
    assert (await ask("draft_message", chat="@masha", text=""))["note"] == "the field is empty now"
    assert not drafts.real(a.fields[101, 0])


async def test_words_that_were_sent_leave_the_field(ask):
    a = ask.account
    for sent, left in (("буду", ""), ("другое", "буду")):
        await ask("draft_message", chat="@masha", text="буду")
        await ask("send", chat="@masha", text=sent)
        assert a.fields[101, 0].message == left
    a.typed("буду")
    before = len(a.saved)
    await ask("send", chat="@masha", text="буду")
    assert len(a.saved) == before


async def test_words_sent_to_one_topic_stay_in_the_field_of_another(ask):
    for topic in (40, 41):
        await ask("draft_message", chat="-1000000000600", text="да", reply_to=topic)
    await ask("send", chat="-1000000000600", text="да", reply_to=41)
    assert [ask.account.fields[600, topic].message for topic in (40, 41)] == ["да", ""]


async def test_what_the_owner_typed_while_the_field_was_cleared_is_named(ask):
    await ask("draft_message", chat="@masha", text="буду")
    ask.account.after = lambda: ask.account.hears("нет, постой")
    assert (await ask("send", chat="@masha", text="буду"))["draft"]["overwritten"]["text"] == "нет, постой"


async def test_words_that_could_not_be_cleared_are_named(ask):
    await ask("draft_message", chat="@masha", text="буду")
    ask.account.lost = "request"
    sent = await ask("send", chat="@masha", text="буду")
    assert sent["messages"] and "read_draft" in sent["draft"]


async def test_a_lost_answer_is_neither_yes_nor_no(ask):
    a = ask.account
    a.lost = "answer"
    assert (await ask("draft_message", chat="@masha", text="да"))["draft"]["text"] == "да"
    a.fields.clear()
    a.lost = "request"
    with pytest.raises(Exception, match="not in the field; it may still get there"):
        await ask("draft_message", chat="@masha", text="да")


async def test_the_owner_types_at_that_very_moment(ask):
    a = ask.account

    async def later():
        a.typed("нет, постой")
    a.after = later
    with pytest.raises(Exception, match="not saved.*нет, постой"):
        await ask("draft_message", chat="@masha", text="да")

    async def heard():
        await a.hears("это моё")
    a.fields.clear()
    a.after = heard
    done = await ask("draft_message", chat="@masha", text="да")
    assert done["overwritten"]["text"] == "это моё" and "tell him" in done["note"]
    assert not [b for b, _ in a._event_builders if getattr(b, "types", None) is t.UpdateDraftMessage]


async def test_in_a_forum_every_topic_has_a_field(ask):
    a = ask.account
    a.fields[600, 41] = t.DraftMessage("чужая тема", NOW)
    with pytest.raises(Exception, match="which one"):
        await ask("draft_message", chat="-1000000000600", text="да")
    for to in (40, 45):
        a.fields.pop((600, 40), None)
        done = await ask("draft_message", chat="-1000000000600", text="да", reply_to=to)
        assert a.saved[-1].reply_to.top_msg_id == 40 and done["draft"].get("reply_to") == (45 if to == 45 else None)
    found = (await ask("read_draft", chat="-1000000000600"))["drafts"]
    assert {(d["topic"], d["text"]) for d in found} == {(40, "да"), (41, "чужая тема")}


async def test_the_guards_of_send_hold_for_a_draft(ask):
    ask.account.names[102] = ask.account.names[101]
    with pytest.raises(Exception, match="pass an id"):
        await ask("draft_message", chat="Маша Фёдорова", text="да")
    with pytest.raises(Exception, match="nothing was saved: this came.*оплатим"):
        await ask("draft_message", chat="@masha", text="да", seen=1)
    with pytest.raises(Exception, match="closed"):
        await ask("draft_message", chat="777000", text="да")
    token = AccessToken(token="r", client_id="c", scopes=["read_only"])
    turn = auth_context_var.set(AuthenticatedUser(token))
    try:
        with pytest.raises(Exception, match="read-only"):
            await ask("draft_message", chat="@masha", text="да")
        assert await ask("read_draft") == {"drafts": []}
    finally:
        auth_context_var.reset(turn)
    assert not ask.account.saved
