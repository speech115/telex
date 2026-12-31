import asyncio
from types import SimpleNamespace

import pytest
from telethon.tl import types as t
from test_clone import HERE, NOW, THERE, answer, photo, post, texts
from test_dress import Dressed

from telex import clone, clones, lookup
from telex import tg as telegram

MARKED = -1000000000000 - HERE


class Live(Dressed):
    """Counts how many messages of the source are read."""

    read = 0

    async def get_messages(self, peer, *a, **k):
        found = await super().get_messages(peer, *a, **k)
        if getattr(peer, "channel_id", peer) == HERE:
            self.read += len(found)
        return found


@pytest.fixture
async def followed(tmp_path, monkeypatch):
    """A copy of 250 posts that is kept fresh."""
    monkeypatch.setattr(clones, "ALBUM", 0.25)  # a busy machine may take 20 ms between two posts
    tg = Live(posts=250, talk=None)

    class Session:
        async def __aenter__(self):
            return tg

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(lookup, "reader", lambda account: Session())
    jobs = clones.Jobs(tg, tmp_path)
    await jobs.run(HERE, THERE, auto=True)
    assert not jobs.failed
    tg.read, tg.sent = 0, []
    return tg, jobs


async def told(jobs, *messages, chat=MARKED, of_channel=True):
    for m in messages:
        await jobs.heard(SimpleNamespace(chat_id=chat, message=SimpleNamespace(id=m.id, post=of_channel, date=NOW)))
        await asyncio.sleep(0.005)
    while jobs.tasks:
        await asyncio.gather(*jobs.tasks)


async def test_an_album_and_an_answer_to_an_old_post_are_copied_at_once(followed):
    tg, jobs = followed
    new = [post(i, f"a{i}", media=photo(i), grouped_id=77) for i in (252, 253, 254)] + [post(255, "ответ", reply_to=answer(5))]
    tg.chats[HERE] |= {m.id: m for m in new}
    await told(jobs, *new)
    assert not jobs.failed and texts(tg)[-4:] == ["a252", "a253", "a254", "ответ"]
    pairs = clone.Ledger(jobs.state / f"clone-{HERE}-{THERE}.db").pairs()
    assert tg.chats[THERE][pairs[255]].reply_to.reply_to_msg_id == pairs[5]
    assert len({tg.chats[THERE][pairs[i]].grouped_id for i in (252, 253, 254)}) == 1
    assert len(tg.sent) == 2 and tg.read <= 105
    assert (await clones.sync(tg, jobs.state, HERE, THERE))["posts"]["ok"] and len(tg.sent) == 2


async def test_more_posts_than_a_page_shows_are_copied_by_a_whole_run(followed):
    tg, jobs = followed
    new = [post(i, f"n{i}") for i in range(252, 402)]
    tg.chats[HERE] |= {m.id: m for m in new}
    await told(jobs, new[-1])
    assert not jobs.failed and texts(tg)[-150:] == [m.message for m in new]


async def test_a_post_that_comes_while_the_last_one_is_copied_is_not_lost(followed):
    tg, jobs = followed
    usual, late = tg.deliver, [post(253, "второй")]
    tg.chats[HERE][252] = post(252, "первый")

    def deliver(r):
        if late:
            m = late.pop()
            tg.chats[HERE][m.id] = m
            asyncio.ensure_future(jobs.heard(SimpleNamespace(chat_id=MARKED, message=SimpleNamespace(post=True, date=NOW))))
        return usual(r)

    tg.deliver = deliver
    await told(jobs, tg.chats[HERE][252])
    await told(jobs)
    assert not jobs.failed and texts(tg)[-2:] == ["первый", "второй"]


@pytest.mark.parametrize("why", ["another channel", "a comment", "not kept fresh"])
async def test_nothing_starts_for_what_is_not_followed(followed, why):
    tg, jobs = followed
    tg.chats[HERE][252] = post(252, "новый")
    if why == "not kept fresh":
        clone.Ledger(jobs.state / f"clone-{HERE}-{THERE}.db").auto = False
    await told(jobs, tg.chats[HERE][252], chat=MARKED - 1 if why == "another channel" else MARKED, of_channel=why != "a comment")
    assert not tg.sent and not tg.read


async def test_the_service_listens(followed):
    tg, jobs = followed
    heard = []
    tg.add_event_handler = lambda what, kind: heard.append((what, type(kind).__name__))
    task = asyncio.create_task(clones.keep(jobs))
    await asyncio.sleep(0)
    task.cancel()
    assert heard == [(jobs.heard, "NewMessage")] and tg.on_lost == jobs.lost and tg.on_own == jobs.posted


@pytest.mark.parametrize("chat", [MARKED, telegram.ALL_CHATS])
async def test_news_that_telegram_left_out_are_asked_for(followed, chat):
    tg, jobs = followed
    tg.chats[HERE][252] = post(252, "без уведомления")
    jobs.lost(chat)
    await told(jobs)
    assert not jobs.failed and texts(tg)[-1] == "без уведомления"


async def test_a_copy_that_failed_is_tried_again_and_not_twice_sent(followed, monkeypatch):
    tg, jobs = followed
    monkeypatch.setattr(clones, "AGAIN", (0, 0))
    usual, breaks = clones.catch_up, [OSError(), clone.Stop("another clone is running")]

    async def shaky(*a):
        if breaks:
            raise breaks.pop()
        return await usual(*a)

    monkeypatch.setattr(clones, "catch_up", shaky)
    tg.chats[HERE][252] = post(252, "новый")
    await told(jobs, tg.chats[HERE][252])
    assert not breaks and not jobs.failed and texts(tg).count("новый") == 1


async def test_a_check_that_fails_is_followed_up_without_waiting_an_hour(followed, monkeypatch):
    tg, jobs = followed
    tg.chats[HERE][252] = post(252, "пока службы не было")

    async def broken(*_):
        raise OSError

    monkeypatch.setattr(clones, "due", broken)
    await clones.fresh(jobs)
    await told(jobs)
    assert not jobs.failed and texts(tg)[-1] == "пока службы не было"


async def test_a_new_post_does_not_wait_for_the_whole_run_of_another_channel(followed):
    tg, jobs = followed
    tg.chats[HERE][252] = post(252, "срочно")
    with clones.alone(jobs.state):
        async with jobs.turn, asyncio.timeout(5):
            await told(jobs, tg.chats[HERE][252])
    assert not jobs.failed and texts(tg)[-1] == "срочно"


async def test_one_copy_is_never_written_by_two_runs(followed):
    tg, jobs = followed
    with clones.alone(jobs.state, f"clone-{HERE}-{THERE}.lock"):
        for run in (clones.catch_up(tg, jobs.state, HERE, THERE, True), clones.sync(tg, jobs.state, HERE, THERE)):
            with pytest.raises(clone.Stop, match="another"):
                await run


async def test_a_post_sent_through_the_service_itself_is_copied_at_once(followed):
    tg, jobs = followed
    tg.chats[HERE][252] = m = post(252, "из Telex", post=True)
    service = SimpleNamespace(on_own=jobs.posted, _record_message=lambda *_: None)
    telegram.Account._record_own(service, None, t.Updates([t.UpdateNewChannelMessage(m, 1, 1)], [], [], NOW, 0))
    await told(jobs)
    assert not jobs.failed and texts(tg)[-1] == "из Telex"
