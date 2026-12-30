import asyncio
import os

import pytest
from conftest import MASHA, MASHA2, NOW, USERS, Fake, message
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import tg

SIZE = tg.PIECE * 6 + 1000


class Paged(Fake):
    gaps, count = set(), 500

    async def __call__(self, r, *a, **k):
        if not isinstance(r, f.messages.GetHistoryRequest | f.messages.SearchRequest):
            return await super().__call__(r)
        self.sent.append(r)
        top = min(r.offset_id or self.count + 1, self.count + 1)
        ids = [i for i in range(top - 1, max(0, top - 1 - r.limit), -1) if i not in self.gaps]
        return t.messages.MessagesSlice(self.count, [message(i, 101, "а") for i in ids],
                                        [], [], USERS)  # fmt: skip


@pytest.mark.parametrize(("gaps", "count", "limit", "trips", "got"), [
    ({450}, 500, 100, 1, 99),
    (set(range(420, 480)), 500, 100, 2, 100),
    (set(), 500, 200, 2, 200),
    (set(), 5, 30, 1, 5),
    (set(), 500, 30, 1, 30),
])  # fmt: skip
async def test_a_page_takes_as_few_trips_as_it_can(gaps, count, limit, trips, got):
    a = Paged()
    a.gaps, a.count = gaps, count
    for how in ({}, {"search": "а"}):
        a.sent.clear()
        rows, more = await a.page(101, limit, **how)
        ids = [m.id for m in rows]
        assert len(a.sent) == trips and len(ids) == got, how
        assert ids == [i for i in range(count, ids[-1] - 1, -1) if i not in gaps]
        assert more == (count > got)


async def test_waiting_asks_only_about_likely_chats_and_believes_telegram(account):
    account._mb_entity_cache.extend([t.User(104, first_name="Оля", access_hash=1)], [])
    log = account.log
    row = {"date": "2026-12-01T00:00:00+00:00", "text": "?"}
    log.add([row | {"chat_id": 101, "id": 1, "from_id": 101},
             row | {"chat_id": 102, "id": 2, "from_id": 102},
             row | {"chat_id": 103, "id": 3, "from_id": 103},
             row | {"chat_id": 104, "id": 4, "from_id": 104},
             row | {"chat_id": 104, "id": 5, "from_id": 7},
             row | {"chat_id": -100, "id": 6, "from_id": 101}])  # fmt: skip
    mine = message(9, 102, "ответил с телефона")
    mine.out = True
    account.tops = [message(8, 101, "ау"), mine]
    assert [(d.id, d.message.message) async for d in account.waiting(30)] == [(101, "ау")]
    [asked] = account.sent
    assert {p.peer.user_id for p in asked.peers} == {MASHA.id, MASHA2.id}


async def test_a_deleted_answer_does_not_count(account):
    row = {"date": "2026-12-01T00:00:00+00:00", "text": "?", "chat_id": 101}
    account.log.add([row | {"id": 1, "from_id": 101}, row | {"id": 2, "from_id": 7}])
    assert account.log.last_word_theirs() == []
    account.log.deleted([2], None)
    assert account.log.last_word_theirs() == [101]


async def test_the_log_learns_the_last_message_of_every_private_chat(account):
    await account.learn_names()
    assert account.log.last_word_theirs() == [101]
    account.log.add([{"chat_id": 101, "id": 2, "date": "x", "text": "полнее", "from_id": 101}])
    await account.learn_names()
    assert account.log.search("полнее", None, 5)


class Files(Fake):
    data, real, broken, flood = os.urandom(SIZE), SIZE, False, None

    def iter_download(self, where, *, offset, stride, request_size, dc_id):
        me = self

        class Pieces:
            closed = False

            async def __aiter__(self):
                at = offset
                while True:
                    me.asked.append((type(where).__name__, dc_id, at, request_size))
                    await asyncio.sleep(0.001 * (at % 3))
                    if me.flood or me.broken:
                        raise me.flood or RuntimeError("cdn")
                    piece = me.data[at : at + request_size]
                    yield piece
                    if len(piece) < request_size:
                        return
                    at += stride

            async def close(self):
                me.closed += 1

        return Pieces()

    async def download_media(self, m, sink):
        self.slow = True
        sink.write(self.data)


def files(size=SIZE, photo=False):
    a = Files()
    a.data, a.asked, a.closed, a.slow = a.data[:size], [], 0, False
    if photo:
        media = t.MessageMediaPhoto(photo=t.Photo(1, 2, b"r", NOW, [
            t.PhotoSizeProgressive("y", 9, 9, [min(10, size), size]), t.PhotoStrippedSize("i", b"x"),
            t.PhotoSize("m", 5, 5, size // 2)], 4))  # fmt: skip
    else:
        media = t.MessageMediaDocument(document=t.Document(1, 2, b"r", NOW, "a/b", size, 4, []))
    return a, t.Message(id=1, peer_id=t.PeerUser(101), message="", date=NOW, media=media)


@pytest.mark.parametrize("size", [1, tg.PIECE - 1, tg.PIECE, tg.PIECE * 4, tg.PIECE * 5, SIZE])
@pytest.mark.parametrize("photo", [False, True])
async def test_a_file_arrives_whole_in_large_pieces(tmp_path, size, photo):
    a, m = files(size, photo)
    await a.fetch(m, tmp_path / "f")
    assert (tmp_path / "f").read_bytes() == a.data and not a.slow
    assert len(a.asked) == -(-size // tg.PIECE)
    assert {x[1] for x in a.asked} == {4} and a.closed == min(tg.AT_ONCE, len(a.asked))


@pytest.mark.parametrize("why", ["broken", "short"])
async def test_the_slow_way_saves_what_the_fast_one_cannot(tmp_path, why):
    a, m = files()
    if why == "broken":
        a.broken = True
    else:
        m.media.document.size += 5
    await a.fetch(m, tmp_path / "f")
    assert a.slow and (tmp_path / "f").read_bytes() == a.data


async def test_a_rate_limit_is_said_not_worked_around(tmp_path):
    a, m = files()
    a.flood = errors.FloodWaitError(request=None, capture=30)
    with pytest.raises(errors.FloodWaitError):
        await a.fetch(m, tmp_path / "f")
    assert not a.slow


async def test_the_owners_id_costs_no_trip(account):
    await account.get_me()
    account.sent.clear()
    assert await account.marked(t.InputPeerSelf()) == 7 and not account.sent


def test_reading_the_same_message_again_writes_nothing():
    log = tg.Log(":memory:")
    row = {"chat_id": 5, "id": 1, "date": "2026-12-01", "text": "раз", "from_id": 5}
    log.add([row])
    before = log.db.total_changes
    log.add([row])
    assert log.db.total_changes == before
    log.add([row | {"text": "два"}])
    assert [m["text"] for m in log.search("два", None, 5)] == ["два"]
    assert log.db.execute("SELECT count(*) FROM revisions").fetchone() == (1,)


async def test_many_files_at_once_keep_to_one_pace(tmp_path):
    a, m = files(1)
    now = most = 0

    def one_piece(*_, **__):
        class Pieces:
            async def __aiter__(self):
                nonlocal now, most
                now += 1
                most = max(most, now)
                await asyncio.sleep(0.001)
                now -= 1
                yield a.data

            async def close(self):
                pass
        return Pieces()
    a.iter_download = one_piece
    await asyncio.gather(*(a.fetch(m, tmp_path / str(i)) for i in range(3 * tg.AT_ONCE)))
    assert most == tg.AT_ONCE and all((tmp_path / str(i)).read_bytes() == a.data for i in range(3 * tg.AT_ONCE))


class Long(Fake):
    """A chat as Telegram pages it: by number and by how many to leave out."""

    def __init__(self, count):
        super().__init__()
        self.ids, self.open, self.most, self.meanwhile = list(range(count, 0, -1)), 0, 0, lambda: None

    async def __call__(self, r, *a, **k):
        if not isinstance(r, f.messages.GetHistoryRequest):
            return await super().__call__(r)
        self.sent.append(r)
        self.open += 1
        self.most = max(self.most, self.open)
        await asyncio.sleep(0.01 * (1 + r.add_offset // 100))
        rows = [i for i in self.ids if not r.offset_id or i < r.offset_id][r.add_offset : r.add_offset + r.limit]
        total = len(self.ids)
        self.meanwhile()
        self.open -= 1
        return t.messages.MessagesSlice(total, [message(i, 101, "а") for i in rows], [], [], USERS)


@pytest.mark.parametrize(("count", "limit", "how", "got", "left"), [
    (2000, 500, {}, 500, True), (500, 500, {}, 500, False), (450, 1000, {}, 450, False), (101, 150, {}, 101, False),
    (2000, 300, {"offset_id": 1001, "min_id": 0, "offset_date": None}, 300, True), (2000, 400, {"offset_id": 201}, 200, False),
    (2000, 400, {"offset_id": 1901, "had": 100}, 400, True),
])  # fmt: skip
async def test_a_long_read_takes_its_pages_side_by_side(count, limit, how, got, left):
    a = Long(count)
    top = how.get("offset_id") or count + 1
    rows, more = await a.page(101, limit, **how)
    assert [m.id for m in rows] == list(range(top - 1, top - 1 - got, -1)) and more == left
    assert a.most > 1 or got <= 200


async def test_a_message_deleted_during_a_long_read_takes_no_other_with_it():
    a = Long(2000)

    def delete():
        if len(a.sent) > 1 and 1850 in a.ids:
            a.ids.remove(1850)

    a.meanwhile = delete
    rows, _ = await a.page(101, 500)
    ids = [m.id for m in rows]
    assert set(range(min(ids), 2001)) - set(ids) <= {1850} and len(ids) == 500


async def test_a_message_that_comes_during_a_long_read_leaves_the_oldest_one_to_be_told_of():
    a = Long(500)

    def come():
        if a.ids[0] == 500:
            a.ids.insert(0, 501)

    a.meanwhile = come
    rows, more = await a.page(101, 500)
    assert [m.id for m in rows] == list(range(501, 1, -1)) and more
