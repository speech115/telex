import copy as copying
import sqlite3
from types import SimpleNamespace

import pytest
from telethon import errors
from telethon.helpers import TotalList
from telethon.tl import functions as f
from telethon.tl import types as t
from test_proof import NOW, photo, post

from telex import clone, match

HERE, THERE = 1, 2


def answer(to, **extra):
    return t.MessageReplyHeader(reply_to_msg_id=to, **extra)


def page(url="https://a.b/"):
    return t.MessageMediaWebPage(t.WebPage(id=1, url=url, display_url="a.b", hash=0))


def poll():
    text = lambda s: t.TextWithEntities(s, [])
    return t.MessageMediaPoll(
        t.Poll(id=5, hash=0, question=text("?"), answers=[t.PollAnswer(text("да"), b"0")]),
        t.PollResults())


def channel():
    header = t.MessageFwdHeader(date=NOW, from_name="кто-то")
    return {
        1: t.MessageService(id=1, peer_id=t.PeerChannel(HERE), date=NOW,
                            action=t.MessageActionChannelCreate("x")),
        2: post(2, "привет", entities=[t.MessageEntityBold(0, 3)], pinned=True),
        3: None,
        4: post(4, "альбом", media=photo(40), grouped_id=7),
        5: post(5, media=photo(50), grouped_id=7),
        6: post(6, "ответ", reply_to=answer(2, quote=True, quote_text="при")),
        7: post(7, media=poll()),
        8: post(8, "чужое", fwd_from=header),
        9: post(9, "фото-ответ", media=photo(90), reply_to=answer(4)),
        10: post(10, "ответы", media=photo(100), grouped_id=9, reply_to=answer(6)),
        11: post(11, media=photo(110), grouped_id=9, reply_to=answer(6)),
        12: post(12, "ссылка https://a.b/", media=page()),
        13: post(13, "https://a.b/ ответ", media=page(), reply_to=answer(12)),
        14: post(14, "последний"),
    }  # fmt: skip


def number(peer):
    return getattr(peer, "channel_id", peer)


class Lost(Exception):
    pass


class Telegram:
    pause = 0
    guarded, name = False, None
    edits = ()

    def __init__(self, source):
        self.chats = {HERE: source, THERE: {
            1: t.MessageService(id=1, peer_id=t.PeerChannel(THERE), date=NOW,
                                action=t.MessageActionChannelCreate("y"))}}  # fmt: skip
        self.sent, self.fail = [], {}

    async def get_me(self):
        return t.User(7)

    async def get_input_entity(self, peer):
        return peer.channel_id

    async def get_entity(self, peer):
        here = peer.channel_id == HERE
        return t.Channel(peer.channel_id, "x", t.ChatPhotoEmpty(), NOW, access_hash=1,
                         noforwards=here and self.guarded, username=None if here else self.name)

    async def get_messages(self, peer, limit=None, offset_id=0, min_id=0, ids=None):
        if ids is not None:
            return [self.chats[number(peer)].get(i) for i in ids]
        real = [m for _, m in sorted(self.chats[number(peer)].items(), reverse=True) if m]
        found = TotalList(m for m in real if m.id > min_id and (not offset_id or m.id < offset_id))
        del found[len(found) if limit is None else limit :]
        found.total = len(real)
        return found

    async def __call__(self, r):
        if isinstance(r, f.help.GetAppConfigRequest):
            return t.help.AppConfig(0, t.JsonObject([]))
        if isinstance(r, f.messages.UpdatePinnedMessageRequest):
            self.chats[number(r.peer)][r.id].pinned = not r.unpin
            self.put(t.MessageService(id=0, peer_id=None, date=NOW,
                                      action=t.MessageActionPinMessage()))  # fmt: skip
            return
        if isinstance(r, f.messages.EditMessageRequest):
            self.edits = (*self.edits, r.id)
            m = self.chats[number(r.peer)][r.id]
            if m.fwd_from:
                raise errors.MessageAuthorRequiredError(r)
            if not r.media and (m.message, m.entities or []) == (r.message, r.entities or []):
                raise errors.MessageNotModifiedError(r)
            m.message, m.entities = r.message, r.entities
            if r.media:
                m.media = photo(r.media.id.id)
            return
        if isinstance(r, f.channels.DeleteMessagesRequest):
            for i in r.id:
                del self.chats[THERE][i]
            return
        self.sent.append(r)
        how = self.fail.get(len(self.sent))
        if how == "before":
            raise Lost
        made = self.deliver(r)
        if how == "after":
            raise Lost
        return SimpleNamespace(updates=[t.UpdateMessageID(i, n) for n, i in made])

    def put(self, m):
        m.id = max(self.chats[THERE]) + 1
        m.peer_id = t.PeerChannel(THERE)
        self.chats[THERE][m.id] = m
        return m.id

    def deliver(self, r):
        if isinstance(r, f.messages.ForwardMessagesRequest):
            assert not self.guarded, "CHAT_FORWARDS_RESTRICTED"
            made, albums = [], [self.chats[HERE][i].grouped_id for i in r.id]
            for i, n in zip(r.id, r.random_id, strict=True):
                m = copying.deepcopy(self.chats[HERE][i])
                m.reply_to, m.pinned, m.grouped_id = None, None, m.grouped_id and albums.count(m.grouped_id) > 1 and m.grouped_id + 50 or None
                if r.drop_author:
                    m.fwd_from = None
                elif not m.fwd_from:
                    assert isinstance(m.from_id, t.PeerUser), "a post of the channel itself needs no author"
                    m.fwd_from = t.MessageFwdHeader(date=NOW, from_id=m.from_id)
                made.append((n, self.put(m)))
            return made
        to = r.reply_to
        header = to and answer(to.reply_to_msg_id, quote=bool(to.quote_text), quote_text=to.quote_text)
        if to and not self.chats[THERE].get(to.reply_to_msg_id):
            raise errors.BadRequestError(r, "REPLY_MESSAGE_ID_INVALID", 400)
        if isinstance(r, f.messages.SendMultiMediaRequest):
            return [(p.random_id, self.put(post(0, p.message, media=photo(p.media.id.id),
                     grouped_id=r.multi_media[0].random_id, reply_to=header, entities=p.entities)))
                    for p in r.multi_media]  # fmt: skip
        if not isinstance(r, f.messages.SendMediaRequest):
            media = None if r.no_webpage or "http" not in r.message else page()
        elif isinstance(r.media, t.InputMediaPoll):
            media = poll()
        else:
            media = photo(r.media.id.id)
        return [(r.random_id, self.put(post(0, r.message, media=media, reply_to=header,
                                            entities=r.entities)))]  # fmt: skip


@pytest.fixture
def ledger(tmp_path):
    book = clone.Ledger(tmp_path / "c.db")
    book.begin(HERE, THERE, 1)
    return book


def texts(tg):
    return [m.message for m in tg.chats[THERE].values() if isinstance(m, t.Message)]


@pytest.mark.parametrize("count", [0, 1, 3])
async def test_proof_reads_the_link_only_once_for_present_pairs(ledger, count):
    source = {i: post(i, str(i)) for i in range(1, count + 2)}
    tg = Telegram(source)
    ledger.arrived({1: 2}, {})
    for i in range(2, count + 2):
        shown = clone.instead.told(source[i], f"https://t.me/c/{HERE}")
        tg.chats[THERE][i + 1] = post(i + 1, shown.message, THERE, entities=shown.entities)
        ledger.arrived({i: i + 1}, {"words": "text only"})
    queries = []
    ledger.db.set_trace_callback(queries.append)
    report = await clone.prove(tg, ledger)
    ledger.db.set_trace_callback(None)
    assert report.outcomes == {1: "COPY MISSING"} | {i: "copied" for i in range(2, count + 2)}
    assert report.explained == {i: {"words": "text only"} for i in range(2, count + 2)}
    assert not report.different and not tg.sent
    assert queries.count("SELECT source, copy, base FROM clone") == 1 + bool(count)


async def test_a_whole_channel_is_copied_and_proven(ledger):
    tg = Telegram(channel())
    report = await clone.run(tg, ledger)
    assert report.ok and not report.explained, report.summary()
    assert report.outcomes[1].startswith("left out") and report.outcomes[3] == "absent in source"
    assert len(ledger.pairs()) == 12
    count = len(tg.sent)
    assert (await clone.run(tg, ledger)).ok and len(tg.sent) == count
    tg.chats[HERE][15] = post(15, "новый")
    assert (await clone.run(tg, ledger)).ok and len(tg.sent) == count + 1


@pytest.mark.parametrize("how", ["before", "after"])
@pytest.mark.parametrize("n", range(1, 10))
async def test_a_crash_at_any_send_loses_and_doubles_nothing(ledger, how, n):
    whole = Telegram(channel())
    other = clone.Ledger(":memory:")
    other.begin(HERE, THERE, 1)
    await clone.run(whole, other)
    assert n <= len(whole.sent) == 9, len(whole.sent)
    tg = Telegram(channel())
    tg.fail = {n: how}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    assert (await clone.run(tg, ledger)).ok
    assert texts(tg) == texts(whole)


async def test_a_resend_repeats_the_same_random_ids(ledger):
    tg = Telegram(channel())
    tg.fail = {1: "before"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    await clone.run(tg, ledger)
    assert tg.sent[0].random_id == tg.sent[1].random_id


async def test_a_message_of_somebody_else_stays_and_is_taken_for_no_post(ledger):
    tg = Telegram(channel())
    tg.fail = {1: "before"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    for i in range(len(tg.sent[0].random_id)):
        tg.put(post(0, f"чужое {i}"))
    count = len(tg.sent[0].random_id)
    report = await clone.run(tg, ledger)
    assert report.ok and len(report.notes) == count and len(ledger.pairs()) == 12
    assert [x for x in texts(tg) if x.startswith("чужое ")] == [f"чужое {i}" for i in range(count)]


@pytest.mark.parametrize("words", ["первый пост канала о погоде", "первый"])
async def test_a_note_between_a_new_post_and_its_edit_is_never_rewritten(ledger, words):
    tg = Telegram({2: post(2, words)})
    tg.fail = {1: "after"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    tg.put(post(0, "заметка хозяина"))
    tg.chats[HERE][2] = post(2, "совсем другое", edit_date=NOW)
    report = await clone.run(tg, ledger)
    if len(words) > match.ENOUGH:
        assert report.ok and texts(tg) == ["совсем другое", "заметка хозяина"], report
    else:
        assert texts(tg) == [words, "заметка хозяина"] and report.different and "note" in report.explained[2]["guess"]


async def test_a_double_is_no_note(ledger):
    tg = Telegram(channel())
    await clone.run(tg, ledger)
    twin = tg.put(post(0, "последний"))
    report = await clone.run(tg, ledger)
    assert not report.ok and report.strays == [twin] and not report.notes


async def test_a_lost_record_is_read_from_the_copy(ledger, tmp_path):
    tg = Telegram(channel())
    whole = await clone.run(tg, ledger)
    before = ledger.pairs()
    tg.put(post(0, "заметка"))
    count = len(texts(tg))
    tg.chats[HERE][4].message, tg.chats[HERE][4].edit_date = "альбом, правка", NOW
    fresh = clone.Ledger(tmp_path / "fresh.db")
    fresh.begin(HERE, THERE, 0)
    report = await clone.run(tg, fresh)
    assert report.ok and fresh.pairs() == before and len(texts(tg)) == count, report
    assert not whole.explained and "альбом, правка" in texts(tg)
    assert report.explained == {i: {"guess": clone.GUESS} for i in (2, 6, 7, 8, 12, 13, 14)}


class Remembering(Telegram):

    def __init__(self, source):
        super().__init__(source)
        self.known = {}

    def deliver(self, r):
        randoms = r.random_id if isinstance(r.random_id, list) else [r.random_id]
        if not any(n in self.known for n in randoms):
            self.known |= dict(super().deliver(r))
        return [(n, self.known[n]) for n in randoms]


@pytest.mark.parametrize("kind", [Telegram, Remembering])
async def test_a_new_answer_to_a_deleted_post_without_a_record_loses_its_link_and_says_so(ledger, tmp_path, kind):
    tg = kind({2: post(2, "вопрос"), 3: post(3, "дальше")})
    await clone.run(tg, ledger)
    tg.chats[HERE] = {2: None, 3: tg.chats[HERE][3], 4: post(4, "ответ", reply_to=answer(2))}
    fresh = clone.Ledger(tmp_path / "fresh.db")
    fresh.begin(HERE, THERE, 0)
    report = await clone.run(tg, fresh)
    assert report.ok and texts(tg) == ["вопрос", "дальше", "ответ"]
    assert not tg.chats[THERE][fresh.pairs()[4]].reply_to and "reply_to" in report.explained[4]


@pytest.mark.parametrize("kind", [Telegram, Remembering])
async def test_a_post_rewritten_whole_after_its_record_was_lost(ledger, tmp_path, kind):
    tg = kind({2: post(2, "первый")})
    await clone.run(tg, ledger)
    tg.chats[HERE][2] = post(2, "совсем другое", edit_date=NOW)
    fresh = clone.Ledger(tmp_path / "fresh.db")
    fresh.begin(HERE, THERE, 0)
    report = await clone.run(tg, fresh)
    if kind is Remembering:
        assert report.ok and texts(tg) == ["совсем другое"] and not report.explained
    else:
        assert texts(tg) == ["первый", "совсем другое"] and "twice" in report.explained[2] and report.notes


async def test_a_post_deleted_before_the_retry_is_left_out(ledger):
    tg = Telegram(channel())
    tg.fail = {1: "before"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    tg.chats[HERE][2] = None
    report = await clone.run(tg, ledger)
    assert report.outcomes[2] == "absent in source" and 2 not in ledger.pairs()
    assert report.ok and ledger.losses() == {
        6: {"reply_to": "the message it answers does not exist any more"}}  # fmt: skip


@pytest.mark.parametrize("how", [None, "before", "after"])
async def test_the_newest_posts_may_be_deleted_later(ledger, how):
    tg = Telegram(channel())
    if how:
        tg.fail = {1: how}
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
    else:
        await clone.run(tg, ledger)
    newest = ledger.newest
    for i in [i for i in tg.chats[HERE] if i >= newest]:
        del tg.chats[HERE][i]
    report = await clone.run(tg, ledger)
    assert report.ok and report.outcomes[newest] in ("deleted, copy kept", "absent in source")


@pytest.mark.parametrize("reason", ["TOPIC_CLOSED", "REPLY_MESSAGE_ID_INVALID", "QUOTE_TEXT_INVALID"])
async def test_a_refused_reply_is_not_sent_again_unchanged(ledger, reason):
    attempts = []

    class Refusing(Telegram):
        async def __call__(self, r):
            if isinstance(r, f.messages.SendMessageRequest) and r.reply_to:
                assert r.reply_to not in attempts
                attempts.append(r.reply_to)
                raise errors.BadRequestError(r, reason, 400)
            return await super().__call__(r)

    tg = Refusing({2: post(2, "root"), 3: post(3, "reply", reply_to=answer(2, quote_text="root"))})
    with pytest.raises(errors.BadRequestError, match=reason):
        await clone.run(tg, ledger)
    assert len(attempts) == (2 if reason.startswith("QUOTE_") else 1)
    assert 3 not in ledger.pairs()


async def test_a_refused_quote_keeps_the_reply_and_records_the_loss(ledger):
    quotes = []

    class WithoutQuote(Telegram):
        async def __call__(self, r):
            if isinstance(r, f.messages.SendMessageRequest) and r.reply_to:
                quotes.append(r.reply_to.quote_text)
                if r.reply_to.quote_text:
                    raise errors.BadRequestError(r, "QUOTE_TEXT_INVALID", 400)
            return await super().__call__(r)

    tg = WithoutQuote({2: post(2, "root"), 3: post(3, "reply", reply_to=answer(2, quote_text="root"))})
    await clone.run(tg, ledger)
    assert quotes == ["root", None] and "reply_to" in ledger.losses()[3]
    assert tg.chats[THERE][ledger.pairs()[3]].reply_to.reply_to_msg_id == ledger.pairs()[2]


async def test_an_answer_to_what_was_removed_from_the_copy_by_hand(ledger):
    tg = Telegram(channel())
    await clone.run(tg, ledger)
    asked, new = 2, max(tg.chats[HERE]) + 1
    del tg.chats[THERE][ledger.pairs()[asked]]
    tg.chats[HERE][new] = post(new, "ответ", reply_to=answer(asked))
    report = await clone.run(tg, ledger)
    assert report.outcomes[new] == "copied" and "reply_to" in ledger.losses()[new]
    assert not report.ok and report.outcomes[asked] == "COPY MISSING"


async def test_losses_are_announced_and_nothing_else_is_forgiven(ledger):
    source = channel()
    source[7].media, source[7].reply_to = t.MessageMediaDice(6, "x"), answer(2)
    source[14].post_author, source[14].from_id = "Имя", t.PeerUser(5)
    tg = Telegram(source)
    real = tg.deliver
    def signed(r):
        made = real(r)
        for m in tg.chats[THERE].values():
            m.post_author = m.from_id = None
        return made
    tg.deliver = signed
    report = await clone.run(tg, ledger)
    assert report.ok and set(report.explained) == {7, 14}, report.summary()
    tg.chats[THERE][ledger.pairs()[14]].message = "другой"
    assert (await clone.prove(tg, ledger)).different == {14: ["message"]}


async def test_what_was_in_the_copy_before_is_not_an_extra(tmp_path):
    tg = Telegram(channel())
    old = tg.put(post(0, "старое"))
    book = clone.Ledger(tmp_path / "c.db")
    book.begin(HERE, THERE, old)
    assert (await clone.run(tg, book, limit=3)).ok
    assert (await clone.run(tg, book)).ok


@pytest.mark.parametrize("stop", ["limit", "crash"])
async def test_a_later_service_message_does_not_hide_uncopied_posts(ledger, stop):
    source = channel()
    source[15] = t.MessageService(id=15, peer_id=t.PeerChannel(HERE), date=NOW,
                                  action=t.MessageActionPinMessage())
    tg = Telegram(source)
    if stop == "limit":
        part = await clone.run(tg, ledger, limit=2)
        assert part.ok and part.top == 5 and len(ledger.pairs()) == 3
    else:
        tg.fail = {2: "before"}
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
    report = await clone.run(tg, ledger)
    assert report.ok and report.top == 15 and len(ledger.pairs()) == 12
    with ledger.db:
        ledger.db.execute("DELETE FROM ledger WHERE id=8")
    assert (await clone.prove(tg, ledger)).outcomes[8] == "UNACCOUNTED"


async def test_later_edits_are_repeated_and_refused_ones_are_reported(ledger):
    tg = Telegram(channel())
    await clone.run(tg, ledger)
    source = tg.chats[HERE]
    source[2].message, source[2].entities = "привет снова", [t.MessageEntityItalic(0, 3)]
    source[9].media = photo(91)
    source[8].message = "чужое, исправлено"  # a forward cannot be edited
    report = await clone.run(tg, ledger)
    assert report.different == {8: ["message"]} and not report.rehash
    assert texts(tg)[0] == "привет снова" and len(ledger.pairs()) == 12


async def test_a_public_copy_is_refused(ledger):
    tg = Telegram(channel())
    tg.name = "open"
    with pytest.raises(clone.Stop):
        await clone.run(tg, ledger)
    assert not tg.sent


def test_every_kind_is_made_anew_exactly_or_refused():
    point = t.GeoPoint(long=1.0, lat=2.0, access_hash=0)
    kept = [t.MessageMediaGeo(point), t.MessageMediaContact("1", "a", "b", "card", 0),
            t.MessageMediaVenue(point, "a", "b", "c", "d", "e")]  # fmt: skip
    for media in kept:
        made = clone.again(post(1, media=media))
        for name in {"title", "address", "vcard", "venue_type", "phone_number"}:
            assert getattr(made, name, None) == getattr(media, name, None)
    quiz = poll()
    quiz.poll.quiz = True
    refused = [t.MessageMediaDice(6, "x"), t.MessageMediaUnsupported(), quiz,
               t.MessageMediaPhoto(photo=photo(1).photo, ttl_seconds=5)]  # fmt: skip
    for media in refused:
        with pytest.raises(TypeError):
            clone.again(post(1, media=media))
    why = {"solution": "потому", "solution_entities": [t.MessageEntityBold(0, 3)]}
    quiz.results = t.PollResults(results=[t.PollAnswerVoters(b"0", correct=True)], **why)
    made = clone.again(post(1, media=quiz))
    assert made.correct_answers == [0] and {k: getattr(made, k) for k in why} == why


GROUP, COPIED_GROUP = 11, 12


def repeated_post(id, chat, channel, number):
    return post(id, "пост", peer=chat, fwd_from=t.MessageFwdHeader(
        date=NOW, saved_from_peer=t.PeerChannel(channel), saved_from_msg_id=number))


class Group(Telegram):
    def __init__(self):
        def said(id, text, to, name="Аня", **extra):
            m = post(id, text, peer=GROUP, from_id=t.PeerUser(5), reply_to=to and answer(to), **extra)
            m._sender = t.User(5, first_name=name)
            return m
        self.chats = {
            GROUP: {
                1: repeated_post(1, GROUP, HERE, 2),
                2: said(2, "класс", 1, entities=[t.MessageEntityItalic(0, 5)]),
                3: said(3, "ответ", 2, name="Боб 😀"), 4: None,
                5: repeated_post(5, GROUP, HERE, 4),
                6: said(6, "фото", 5, media=photo(60), grouped_id=3),
                7: said(7, "", 5, media=photo(70), grouped_id=3),
                8: said(8, "просто так", None),
                9: said(9, "", 2, media=t.MessageMediaDice(6, "x")),
                10: post(10, "от канала", peer=GROUP, from_id=t.PeerChannel(HERE), reply_to=answer(5)),
                11: repeated_post(11, GROUP, HERE, 9), 12: said(12, "рано", 11),
            },
            COPIED_GROUP: {9: post(9, "до клона"), 10: repeated_post(10, COPIED_GROUP, THERE, 102),
                           11: repeated_post(11, COPIED_GROUP, THERE, 104)},
        }  # fmt: skip
        self.sent, self.fail, self.speakers = [], {}, [THERE]

    async def __call__(self, r):
        if isinstance(r, f.channels.GetSendAsRequest):
            peers = [t.SendAsPeer(t.PeerChannel(c)) for c in self.speakers]
            return t.channels.SendAsPeers(peers, [], [])
        return await super().__call__(r)

    def put(self, m):
        m.id = max(self.chats[COPIED_GROUP]) + 1
        self.chats[COPIED_GROUP][m.id] = m
        return m.id

    def deliver(self, r):
        self.chats[HERE], self.chats[THERE] = self.chats[GROUP], self.chats[COPIED_GROUP]
        if isinstance(r, f.messages.ForwardMessagesRequest):
            assert not r.drop_author
            made = []
            for i, n in zip(r.id, r.random_id, strict=True):
                m = copying.copy(self.chats[GROUP][i])
                m.fwd_from = t.MessageFwdHeader(date=NOW, from_id=m.from_id)
                m.from_id = m.reply_to = None
                made.append((n, self.put(m)))
            return made
        self.as_channel = getattr(r, "send_as", None)
        if self.as_channel and THERE not in self.speakers:
            raise errors.SendAsPeerInvalidError(r)
        return super().deliver(r)


@pytest.fixture
def talk(tmp_path):
    book = clone.Ledger(tmp_path / "t.db")
    book.begin(GROUP, COPIED_GROUP, 9)
    return book


ABOVE = clone.Posts(HERE, THERE, {2: 102, 4: 104})


async def test_comments_keep_their_authors_and_places(talk):
    tg = Group()
    report = await clone.run(tg, talk, posts=ABOVE)
    copy = tg.chats[COPIED_GROUP]
    shown = {s: copy[d] for s, d in talk.pairs().items()}
    assert report.ok and report.top == 10, (report.summary(), report.different)
    assert shown[2].message == "Аня\nкласс" and shown[2].reply_to.reply_to_msg_id == 10
    assert shown[2].entities[1].offset == 4 and shown[3].message == "Боб 😀\nответ"
    assert shown[3].entities[0].length == 6
    assert shown[3].reply_to.reply_to_msg_id == shown[2].id
    assert shown[6].message == "Аня\nфото" and shown[7].message == ""
    assert shown[8].fwd_from.from_id.user_id == 5 and shown[10].message == "от канала"
    assert set(shown) == {2, 3, 6, 7, 8, 9, 10}
    count = len(tg.sent)
    assert (await clone.run(tg, talk, posts=ABOVE)).ok and len(tg.sent) == count


@pytest.mark.parametrize("how", ["before", "after"])
@pytest.mark.parametrize("n", range(1, 6))
async def test_a_crash_among_comments_loses_and_doubles_nothing(talk, how, n):
    tg = Group()
    tg.fail = {n: how}
    with pytest.raises(Lost):
        await clone.run(tg, talk, posts=ABOVE)
    tg.put(repeated_post(0, COPIED_GROUP, THERE, 109))
    report = await clone.run(tg, talk, posts=ABOVE)
    assert report.ok and len(talk.pairs()) == 7, (report.summary(), report.different)


class Crowd(Telegram):
    def __init__(self):
        def said(id, text, name, **extra):
            m = post(id, text, from_id=t.PeerUser(id % 2 + 5), **extra)
            m._sender = t.User(id % 2 + 5, first_name=name)
            return m
        super().__init__({1: said(1, "привет", "Аня"), 2: said(2, "и тебе", "Боб", reply_to=answer(1)), 3: said(3, "пока", "Аня")})

    async def get_entity(self, peer):
        found = await super().get_entity(peer)
        found.megagroup = peer.channel_id == HERE
        return found


@pytest.mark.parametrize(("n", "how"), [(0, ""), (1, "before"), (1, "after"), (2, "before"), (2, "after"), (3, "after")])
async def test_a_copy_of_a_group_says_who_wrote_what(ledger, n, how):
    tg = Crowd()
    tg.fail = {n: how} if n else {}
    if n:
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
    report = await clone.run(tg, ledger)
    shown = {s: tg.chats[THERE][d] for s, d in ledger.pairs().items()}
    assert report.ok and set(shown) == {1, 2, 3}, (report.summary(), report.different)
    assert shown[2].message == "Боб\nи тебе"
    assert not any(r.drop_author for r in tg.sent if isinstance(r, f.messages.ForwardMessagesRequest))


async def test_a_lost_letter_in_a_comment_is_seen(talk):
    tg = Group()
    await clone.run(tg, talk, posts=ABOVE)
    tg.chats[COPIED_GROUP][talk.pairs()[3]].message = "Боб 😀\nотве"
    report = await clone.prove(tg, talk, ABOVE)
    assert report.different == {3: ["message"]}
    assert (await clone.run(tg, talk, posts=ABOVE)).ok


async def test_a_comment_under_a_post_that_is_not_there_is_named(talk):
    tg = Group()
    del tg.chats[COPIED_GROUP][10]
    report = await clone.run(tg, talk, posts=ABOVE)
    assert not report.ok and "without comments" in report.outcomes[1]
    assert "reply_to" in report.explained[2] and len(talk.pairs()) == 7


async def test_comments_of_a_post_deleted_long_ago_spoil_nothing(talk):
    tg = Group()
    report = await clone.run(tg, talk, posts=clone.Posts(HERE, THERE, {4: 104}))
    assert report.ok and "its post was deleted" in report.outcomes[1] and "reply_to" in report.explained[2]


async def test_a_sticker_keeps_its_place_and_its_lost_author_is_named(talk):
    tg = Group()
    tg.chats[GROUP][2].message, tg.chats[GROUP][2].entities = "а" * 4000, None
    report = await clone.run(tg, talk, posts=ABOVE)
    assert report.ok and report.explained[2]["from_id"] == "there is no room for the author's name"
    assert "channel" in report.explained[3]["from_id"]


async def test_a_protected_comment_is_said_anew(talk):
    tg = Group()
    for i in (1, 8, 9):
        tg.chats[GROUP][i].noforwards = True
    report = await clone.run(tg, talk, posts=ABOVE)
    shown = {s: tg.chats[COPIED_GROUP][d] for s, d in talk.pairs().items()}
    assert report.ok and not any({8, 9} & set(r.id) for r in tg.sent if isinstance(r, f.messages.ForwardMessagesRequest))
    assert shown[8].message == "просто так" and shown[9].message.startswith("[Telex] Аня: бросок, оригинал: https://t.me/c/11/9\nx 6")
    assert "dice told in words" in report.explained[9]["words"]


async def test_a_link_telegram_makes_of_a_name_is_no_difference(talk):
    tg = Group()
    await clone.run(tg, talk, posts=ABOVE)
    found = tg.chats[COPIED_GROUP][talk.pairs()[2]]
    found.entities = [t.MessageEntityUrl(0, 3), *found.entities]
    assert (await clone.prove(tg, talk, ABOVE)).ok
    found.entities = [*found.entities, t.MessageEntityUrl(4, 5)]
    assert (await clone.prove(tg, talk, ABOVE)).different == {2: ["entities"]}


async def test_the_channel_is_named_where_it_cannot_speak(talk):
    tg = Group()
    tg.speakers = []
    report = await clone.run(tg, talk, posts=ABOVE)
    sent = tg.chats[COPIED_GROUP][talk.pairs()[10]]
    assert report.ok and sent.message.endswith("\nот канала") and "from_id" in report.explained[10]
    count = len(tg.sent)
    tg.speakers = [THERE]
    assert (await clone.run(tg, talk, posts=ABOVE)).ok and len(tg.sent) == count


async def test_a_picture_without_words_and_a_thread_that_lost_its_start(talk):
    tg = Group()
    bare = tg.chats[GROUP][3]
    bare.message, bare.media = "", photo(33)
    bare.reply_to.reply_to_top_id = 4
    report = await clone.run(tg, talk, posts=ABOVE)
    assert report.ok, report.different
    assert tg.chats[COPIED_GROUP][talk.pairs()[3]].message.strip() == "Боб 😀"
    tg.chats[COPIED_GROUP][talk.pairs()[3]].message = "Боб 😀"
    count = len(tg.sent)
    assert (await clone.run(tg, talk, posts=ABOVE)).ok and len(tg.sent) == count


async def test_a_refused_comment_is_sent_again_with_a_name(talk, monkeypatch):
    tg = Group()

    async def yes(*_):
        return True
    with monkeypatch.context() as m:
        m.setattr(clone, "speaks", yes)
        tg.speakers = []
        with pytest.raises(errors.SendAsPeerInvalidError):
            await clone.run(tg, talk, posts=ABOVE)
    report = await clone.run(tg, talk, posts=ABOVE)
    assert report.ok and len(talk.pairs()) == 7


def refusing(tg, bad, error, ways=(f.messages.ForwardMessagesRequest,)):
    """Telegram takes a batch whole or not at all."""
    usual = type(tg).__call__
    numbers = {clone.number(HERE, THERE, i) for i in bad}

    class Picky(type(tg)):
        async def __call__(self, r):
            asked = getattr(r, "random_id", None)
            if isinstance(r, ways) and numbers & set(asked if isinstance(asked, list) else [asked]):
                raise error(r)
            return await usual(self, r)

    tg.__class__ = Picky
    return tg


ANEW = (f.messages.ForwardMessagesRequest, f.messages.SendMediaRequest)
EVERY = (*ANEW, f.messages.SendMessageRequest)
odd = lambda r: errors.BadRequestError(r, "MEDIA_NEW_ODD", 400)


@pytest.mark.parametrize("error", [errors.WebpageCurlFailedError, errors.FileReferenceExpiredError, odd])
async def test_a_post_that_cannot_be_forwarded_is_made_anew(ledger, error):
    posts = {i: post(i, f"p{i}") for i in range(2, 9)}
    tg = refusing(Telegram(posts), [5], error)
    report = await clone.run(tg, ledger)
    assert report.ok and texts(tg) == [f"p{i}" for i in posts] and not report.explained


async def test_a_post_that_cannot_be_made_anew_is_told_in_words(ledger):
    posts = {i: post(i, f"p{i}") for i in range(2, 9)}
    posts[5].media = t.MessageMediaContact("+1", "Анна", "Б", "", 0)
    tg = refusing(Telegram(posts), [5], odd, ANEW)
    report = await clone.run(tg, ledger)
    assert report.ok and texts(tg)[3] == "[Telex] контакт, оригинал: https://t.me/c/1/5\nАнна Б\n+1\np5"
    assert [type(e).__name__ for e in list(tg.chats[THERE].values())[4].entities] == ["MessageEntityItalic", "MessageEntityBlockquote"]
    assert list(report.explained) == [5] and "MEDIA_NEW_ODD" in report.explained[5]["words"]
    posts[5].message = "правка"
    assert (await clone.run(tg, ledger)).ok and texts(tg)[3].endswith("+1\nправка")


async def test_only_what_telegram_takes_in_no_way_is_left_out_and_the_rest_goes_on(ledger):
    posts = {i: post(i, f"p{i}") for i in range(2, 9)}
    tg = refusing(Telegram(posts), [5], odd, EVERY)
    report = await clone.run(tg, ledger)
    assert texts(tg) == [f"p{i}" for i in posts if i != 5]
    assert not report.ok and list(ledger.left_out()) == [5] and "post 5: Telegram refuses it" in ledger.left_out()[5]


@pytest.mark.parametrize(("bad", "error"), [(range(2, 9), errors.WebpageCurlFailedError), ([5], errors.ChatAdminRequiredError)])
async def test_a_refusal_that_is_not_about_one_post_stops_the_copy(ledger, bad, error):
    tg = refusing(Telegram({i: post(i, f"p{i}") for i in range(2, 9)}), bad, error, EVERY)
    with pytest.raises(errors.BadRequestError):
        await clone.run(tg, ledger)
    assert not ledger.left_out()


async def test_a_batch_that_an_older_version_was_about_to_send_is_forgotten(tmp_path):
    book = sqlite3.connect(tmp_path / "c.db")
    book.executescript("""CREATE TABLE ledger(id INTEGER PRIMARY KEY, copy INTEGER UNIQUE, left_out TEXT, losses TEXT,
        random INTEGER, after INTEGER); INSERT INTO ledger VALUES(2, NULL, NULL, '{}', 77, 1)""")
    book.close()
    ledger = clone.Ledger(tmp_path / "c.db")
    ledger.begin(HERE, THERE, 1)
    assert (await clone.run(Telegram(channel()), ledger)).ok and len(ledger.pairs()) == 12


@pytest.mark.parametrize("partial", [False, True])
async def test_recall_uses_one_snapshot_after_reading_the_copy(ledger, monkeypatch, partial):
    source = {2: post(2, "new")}
    tg = Telegram(source)
    work = clone.Work(tg, ledger, HERE, THERE, source=source, twins={1: 10, 2: 20} if partial else {})
    work.tail = {4: post(4, "new", THERE)}
    statements = []

    async def reading(work):
        if partial:
            ledger.arrived({1: 2, 5: 6}, {"split": "part"})
        ledger.db.set_trace_callback(statements.append)
        rows = {1: [post(3, "end", THERE)], 2: [work.tail[4]]} if partial else {}
        return match.Found(pairs=rows, guessed={1, 2}, lost=[7], unsure={8})

    async def plan(work, album, pairs):
        assert pairs == {1: 10, 2: 4, 5: 6}
        return clone.Unit(album, "copy")

    monkeypatch.setattr(clone, "reading", reading)
    monkeypatch.setattr(clone, "plan", plan)
    await clone.recall(work)
    ledger.db.set_trace_callback(None)
    assert ledger.pairs() == ({1: 2, 2: 4, 5: 6} if partial else {})
    assert ledger.rest() == ({1: [3]} if partial else {})
    assert ledger.left_out() == {7: clone.ABSENT}
    assert work.unsure == {8} and not tg.sent
    if partial:
        assert ledger.losses()[1] == {"split": "part", "guess": clone.GUESS}
        assert ledger.losses()[2] == {"guess": clone.GUESS}
    assert statements.count("SELECT id, copy FROM ledger WHERE copy IS NOT NULL") == 1


class Counted(Telegram):
    pages = ()

    async def get_messages(self, peer, limit=None, offset_id=0, min_id=0, ids=None):
        if limit == 100 and not min_id:
            self.pages = (*self.pages, number(peer))
        return await super().get_messages(peer, limit, offset_id, min_id, ids)


async def test_a_run_reads_each_channel_whole_only_as_often_as_it_changes(ledger):
    tg = Counted(channel())
    assert (await clone.run(tg, ledger)).ok
    tg.pages = ()
    assert (await clone.run(tg, ledger)).ok
    assert sorted(tg.pages) == [HERE, HERE, THERE, THERE], "a page and the empty one after it, each once"
    tg.pages, tg.edits = (), ()
    tg.chats[HERE][14].message = "исправлен"
    tg.chats[HERE][2].pinned = False
    report = await clone.run(tg, ledger)
    assert report.ok and not report.different and tg.edits and "исправлен" in texts(tg)
    assert sorted(tg.pages) == [HERE, HERE, THERE, THERE]


async def test_an_edit_that_telegram_did_not_keep_is_not_called_done(ledger):
    class Deaf(Telegram):
        async def __call__(self, r):
            if isinstance(r, f.messages.EditMessageRequest):
                return
            return await super().__call__(r)

    tg = Deaf(channel())
    await clone.run(tg, ledger)
    tg.chats[HERE][14].message = "исправлен"
    assert (await clone.run(tg, ledger)).different == {14: ["message"]}


async def test_a_copy_reads_its_first_pages_at_once_and_the_rest_one_a_second(monkeypatch):
    now, slept = [0.0], []

    async def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds
    monkeypatch.setattr(clone.lookup, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(clone.lookup, "asyncio", SimpleNamespace(sleep=sleep))
    pace = clone.lookup.Pace()
    for _ in range(clone.lookup.AT_ONCE + 30):
        await pace.turn()
    assert len(slept) == 30 and now[0] == pytest.approx(30)
    now[0] += 5
    for _ in range(6):
        await pace.turn()
    assert now[0] == pytest.approx(36)


async def test_the_parts_of_split_posts_are_read_as_often_for_many_posts_as_for_few(ledger):
    tg = Telegram(channel())
    await clone.run(tg, ledger)
    asked, rest = [], ledger.rest
    ledger.rest = lambda: asked.append(1) or rest()
    assert (await clone.run(tg, ledger)).ok
    assert len(asked) < 5 < len(ledger.pairs())


def test_the_pieces_of_a_file_are_noted_once_a_second(tmp_path, monkeypatch):
    now, ledger, seen = [100.0], clone.Ledger(tmp_path / "c.db"), []
    monkeypatch.setattr(clone.time, "monotonic", lambda: now[0])
    ledger.pieces("f", 0, 1, 7)
    ledger.db.set_trace_callback(seen.append)
    for at in range(4, 400):
        ledger.piece("f", at % 4, at)
        now[0] += 0.01
    assert sum(x == "COMMIT" for x in seen) <= 5
    ledger.note_pieces()
    assert clone.Ledger(tmp_path / "c.db").pieces("f", 0, 1, 8) == (7, {0: 396, 1: 397, 2: 398, 3: 399})
