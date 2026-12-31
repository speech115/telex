"""Regression tests for Account._pages() ABA/arrival/tail fixes and Account.media() null guard."""

import pytest
from conftest import USERS, Fake, message
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import tg


async def test_pages_catches_aba_race_and_avoids_false_aborts_on_arrivals_and_tail_messages():
    class Chat(Fake):
        def __init__(self, mode: str):
            super().__init__()
            self.mode = mode
            self.ids = list(range(350, 0, -1))
            self.calls = 0

        async def __call__(self, r, *a, **k):
            if not isinstance(r, f.messages.GetHistoryRequest):
                return await super().__call__(r)
            self.calls += 1
            if self.mode == "arrivals" and self.calls == 4:
                self.ids.insert(0, 352)
            rows = [i for i in self.ids if (not r.offset_id or i < r.offset_id) and i > r.min_id][r.add_offset : r.add_offset + r.limit]
            total = len(self.ids)
            if self.mode == "aba" and self.calls == 2:
                self.ids.insert(0, 351)
                self.ids.remove(200)
                self.gone([200], 101)
            elif self.mode in ("arrival", "arrivals") and self.calls == 2:
                self.ids.insert(0, 351)
            elif self.mode == "tail" and len(rows) < r.limit:
                return t.messages.Messages([message(i, 101, "x") for i in rows], [], [], USERS)
            return t.messages.MessagesSlice(total, [message(i, 101, "x") for i in rows], [], [], USERS)

    # ABA race (+1 arrival, -1 older deletion keeping total identical): live deletion guard catches it
    aba = Chat("aba")
    got, _ = await aba.page(101, 300)
    ids = [m.id for m in got]
    assert set(range(min(ids), max(ids) + 1)) - set(ids) <= {200} and len(ids) == 300

    # Harmless new arrival above anchor: must NOT trigger full sequential re-fetch (3 parallel + 1 delta = 4)
    arr = Chat("arrival")
    got_arr, _ = await arr.page(101, 300)
    assert len(got_arr) == 300 and got_arr[0].id == 351 and arr.calls == 4

    # One more that comes before the new ones are asked for leaves no gap
    two = Chat("arrivals")
    assert [m.id for m in (await two.page(101, 300))[0]] == list(range(352, 52, -1))

    # Tail page returning messages.Messages (no .count): must NOT trigger full sequential re-fetch (4 vs 8)
    tail = Chat("tail")
    got_tail, more_tail = await tail.page(101, 400)
    assert len(got_tail) == 350 and not more_tail and tail.calls == 4


async def test_media_raises_refused_on_empty_upload_media_response():
    class EmptyMediaFake(Fake):
        async def __call__(self, req, *a, **k):
            if isinstance(req, f.upload.SaveFilePartRequest):
                return True
            if isinstance(req, f.messages.UploadMediaRequest):
                return t.MessageMediaEmpty()
            return await super().__call__(req, *a, **k)

    em = EmptyMediaFake()
    tg.ERRAND.set(tg.Errand.CHANGE)
    with pytest.raises(tg.api.Refused):
        await em.media(t.InputPeerUser(101, 1), [{"name": "a.txt", "text": "1"}, {"name": "b.txt", "text": "2"}])
