import pytest
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t
from test_clone import HERE, NOW, THERE, Telegram, answer, photo, post, texts

from telex import clone
from telex.quota import HOUR, MOST, Quota


class Clock:
    def __init__(self):
        self.at, self.slept = 1_000_000.0, 0.0

    def now(self):
        return self.at

    async def sleep(self, seconds):
        self.at, self.slept = self.at + seconds, self.slept + seconds


class Counting(Telegram):
    """Refuses as Telegram was seen to: 2000 messages an hour of each kind, the hour begins with the first."""

    limit = 2000

    def __init__(self, source, clock, path=None):
        super().__init__(source)
        self.clock, self.hours, self.refusals, self.asked = clock, {}, [], 0
        self.quota = Quota(path, clock.now, clock.sleep)

    async def get_messages(self, peer, *a, ids=None, **k):
        self.asked += ids is not None
        return await super().get_messages(peer, *a, ids=ids, **k)

    def deliver(self, r):
        kind = isinstance(r, f.messages.ForwardMessagesRequest)
        many = len(r.id) if kind else len(getattr(r, "multi_media", "1"))
        began, spent = self.hours.get(kind, (0, 0))
        if self.clock.at >= began + HOUR:
            began, spent = self.clock.at, 0
        if spent + many > self.limit:
            self.refusals.append(kind)
            raise errors.FloodWaitError(r, capture=int(began + HOUR - self.clock.at) + 1)
        self.hours[kind] = began, spent + many
        return super().deliver(r)


@pytest.fixture
def ledger():
    book = clone.Ledger(":memory:")
    book.begin(HERE, THERE, 1)
    return book


def dreamer(size):
    """Like the channel that stood still on 2026-12-26: an answer now and then, a few forwards of others."""
    header = t.MessageFwdHeader(date=NOW, from_name="кто-то")
    found = {}
    for i in range(2, size + 2):
        extra = {"reply_to": answer(i - 1)} if i % 23 == 0 else {"fwd_from": header} if i % 28 == 0 else {}
        found[i] = post(i, f"пост номер {i}", media=photo(i) if i % 3 == 0 else None, **extra)
    return found


async def test_a_channel_larger_than_one_count_is_copied_without_a_refusal_or_a_wait(ledger):
    clock = Clock()
    tg = Counting(dreamer(3200), clock)
    report = await clone.run(tg, ledger)
    assert report.ok and not tg.refusals and not clock.slept
    assert texts(tg) == [f"пост номер {i}" for i in range(2, 3202)]
    assert not any("fwd_from" in names for names in ledger.losses().values())
    assert 0 < tg.asked < 60


async def test_a_still_larger_one_waits_for_the_next_hour_and_is_never_refused(ledger):
    clock = Clock()
    tg = Counting(dreamer(4500), clock)
    assert (await clone.run(tg, ledger)).ok
    assert not tg.refusals and 0 < clock.slept <= HOUR + 60 and tg.quota.until is None


async def test_when_the_owner_has_used_up_the_forwards_the_copy_goes_on_the_other_way(ledger):
    clock = Clock()
    tg = Counting({i: post(i, f"пост номер {i}") for i in range(2, 502)}, clock)
    tg.hours[True] = clock.at, 2000
    report = await clone.run(tg, ledger)
    assert report.ok and tg.refusals == [True] and not clock.slept and len(texts(tg)) == 500


async def test_what_would_look_different_waits_instead(ledger):
    clock = Clock()
    header = t.MessageFwdHeader(date=NOW, from_name="кто-то")
    tg = Counting({2: post(2, "чужое", fwd_from=header)}, clock)
    tg.hours[True] = clock.at, 2000
    report = await clone.run(tg, ledger)
    assert report.ok and tg.refusals == [True] and clock.slept > 3000 and tg.chats[THERE][2].fwd_from


async def test_a_refusal_in_the_middle_of_a_long_post_repeats_nothing(ledger):
    clock = Clock()
    long = "слово " * 1500
    tg = Counting({2: post(2, "начало"), 3: post(3, long, reply_to=answer(2)), 4: post(4, "дальше")}, clock)
    tg.hours[False] = clock.at, 1999
    assert (await clone.run(tg, ledger)).ok
    assert " ".join(texts(tg)[1:-1]).split() == long.split() and tg.refusals == [False]


def test_the_count_outlives_a_restart_and_the_hour_ends_at_once(tmp_path):
    clock = Clock()
    path = tmp_path / "quota-7.json"
    Quota(path, clock.now).spend("forward", 1500)
    clock.at += HOUR - 10
    again = Quota(path, clock.now)
    again.spend("forward", 100)
    assert (again.left("forward"), again.left("send")) == (MOST - 1600, MOST)
    clock.at += 12
    assert again.left("forward") == MOST
    again.refused("send", 90)
    assert again.left("send") == 0
    clock.at += 92
    assert again.left("send") == MOST


async def test_a_right_to_read_that_ran_out_early_is_asked_for_again(ledger):
    tg = Counting({i: post(i, f"p{i}", media=photo(i), reply_to=answer(i - 1) if i > 2 else None) for i in range(2, 6)}, Clock())
    usual, stale = tg.deliver, [True]

    def deliver(r):
        if isinstance(r, f.messages.SendMediaRequest) and tg.asked == 1 and stale:
            stale.pop()
            raise errors.FileReferenceExpiredError(r)
        return usual(r)

    tg.deliver = deliver
    assert (await clone.run(tg, ledger)).ok
    assert not stale and tg.asked == 2 and not any(isinstance(r, f.upload.SaveFilePartRequest) for r in tg.sent)


def test_two_copies_of_one_account_share_the_count(tmp_path):
    clock = Clock()
    one, two = (Quota(tmp_path / "quota-7.json", clock.now) for _ in range(2))
    one.spend("forward", 100)
    two.spend("forward", 50)
    two.spend("send", 7)
    one.spend("forward", 1)
    assert one.left("forward") == two.left("forward") == MOST - 151 and one.left("send") == MOST - 7
