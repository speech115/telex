import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest
from conftest import NOW, Fake
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import tg, voice


def spoken(id, size=100):
    sound = t.Document(id=id, access_hash=1, file_reference=b"", date=NOW, size=size, dc_id=2,
                       mime_type="audio/ogg",
                       attributes=[t.DocumentAttributeAudio(duration=3, voice=True)])
    return t.Message(id=id, peer_id=t.PeerUser(101), date=NOW, message="",
                     media=t.MessageMediaDocument(document=sound, voice=True))


class Talker(Fake):
    def __init__(self, *messages):
        super().__init__()
        self.recordings = {m.id: m for m in messages}
        self.log.add([tg.brief(m) for m in messages])

    async def get_messages(self, peer, ids):
        return self.recordings.get(ids)

    async def download_media(self, message, sink):
        return b"sound"


def server(status=200, ok=True, seen=None):
    def answer(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": ok})
        if status is None:
            raise httpx.ConnectError("asleep")
        assert b"sound" in request.content and b'name="file"' in request.content
        assert request.url.path == "/v1/audio/transcriptions"
        return httpx.Response(status, json={"text": "купи ёлку", "model": "p"})
    return httpx.AsyncClient(base_url="http://speech.test/v1/audio/transcriptions", transport=httpx.MockTransport(answer))


def row(account, id=1):
    return account.log.db.execute(
        "SELECT status, attempts FROM transcripts WHERE message_id=?", (id,)).fetchone()


def test_voiced_matches_media_by_chat_and_message_even_before_archiving():
    log = tg.Log(":memory:")
    log.db.executescript("""
        INSERT INTO transcripts(peer_id, message_id, text) VALUES(101, 1, 'voice'), (102, 1, '');
        INSERT INTO pictures VALUES(102, 1, 'photo');
        INSERT INTO picture_texts(hash, text) VALUES('photo', 'caption');
    """)
    voice = dict(chat_id=101, id=1, media="voice")
    photo = dict(chat_id=102, id=1, media="photo", transcript="keep")
    plain = dict(chat_id=101, id=1)
    missing = dict(chat_id=103, id=1, media="photo", picture_text="keep")
    rows = [voice.copy(), plain.copy(), photo.copy(), missing.copy(), voice.copy()]
    assert log.voiced(rows) is rows
    assert rows == [voice | {"transcript": "voice"}, plain, photo | {"picture_text": "caption"},
                    missing, voice | {"transcript": "voice"}]


async def test_a_voice_message_becomes_searchable_text():
    account = Talker(spoken(1), spoken(2))
    assert await voice.catch_up(account, server()) == 2
    assert account.log.search("елку", None, 5)[0]["transcript"] == "купи ёлку"
    assert account.log.voiced([tg.brief(spoken(1))])[0]["transcript"] == "купи ёлку"
    account.log.add([tg.brief(spoken(1))])
    assert row(account) == ("done", 0) and await voice.catch_up(account, server()) == 0


@pytest.mark.parametrize("http", [server(ok=False), server(None), server(401)])
async def test_a_sleeping_mac_costs_no_attempt(http):
    account = Talker(spoken(1))
    assert await voice.catch_up(account, http) == 0
    assert row(account) == ("pending", 0)


async def test_failures_end_after_five_attempts_or_at_once():
    account = Talker(spoken(1), spoken(2, size=30 * 2**20), spoken(3))
    del account.recordings[3]
    for _ in range(6):
        await voice.catch_up(account, server(500))
    assert row(account) == ("no_transcript", 5)
    assert row(account, 2) == ("no_transcript", 1) == row(account, 3)


def test_the_speech_service_is_named_in_the_settings():
    http = voice.speech_server({"url": "http://h/v1", "token": "abc"})
    assert http.headers["Authorization"] == "Bearer abc" and http.base_url.host == "h"
    assert "Authorization" not in voice.speech_server({"url": "http://h/v1"}).headers


async def test_without_a_speech_service_nothing_is_fetched():
    assert await voice.listen([None], None) is None


async def test_channel_voice_waits_until_the_chat_is_read():
    account = Talker(spoken(1))
    account.log.db.execute("UPDATE messages SET peer_id=-1000000000500")
    account.log.db.execute("UPDATE transcripts SET peer_id=-1000000000500")
    assert not account.log.unheard(5)
    account.log.add([tg.brief(spoken(1)) | {"chat_id": -1000000000500}], asked=True)
    assert account.log.unheard(5) == [(-1000000000500, 1)]


async def test_channel_posts_are_not_copied():
    from types import SimpleNamespace
    account = Talker()
    for id, post in ((1, True), (2, False)):
        message = spoken(id)
        message.post = post
        await account._seen(SimpleNamespace(chat_id=101, message=message))
    assert [r[0] for r in account.log.db.execute("SELECT message_id FROM messages")] == [2]


@pytest.mark.parametrize("wait", [errors.FloodWaitError, errors.FloodPremiumWaitError])
async def test_short_wait_leaves_the_rpc_loop_and_survives_restart(wait, monkeypatch, tmp_path):
    account = Talker(spoken(1))
    account.log = tg.Log(tmp_path / "queue.db")
    account.log.add([tg.brief(spoken(1))])
    rpc = AsyncMock(side_effect=wait(request=None, capture=6))
    monkeypatch.setattr(tg.TelegramClient, "_call", rpc)

    async def download(*args):
        return await account._call(None, f.upload.GetFileRequest(None, 0, 131072))

    account.download_media = download
    before = tg.ERRAND.get()
    async with asyncio.timeout(1):
        assert await voice.catch_up(account, server()) == 0
    assert tg.ERRAND.get() == before and not account.busy
    account.log.db.close()
    account.log = tg.Log(tmp_path / "queue.db")
    account.recordings[2] = spoken(2)
    account.log.add([tg.brief(account.recordings[2])])
    assert await voice.catch_up(account, server()) == 0
    rpc.assert_awaited_once()
    assert row(account) == row(account, 2) == ("pending", 0)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 65)
    account.download_media = AsyncMock(return_value=b"sound")
    assert await voice.catch_up(account, server()) == 1
    assert row(account, 2) == ("done", 0) and row(account) == ("pending", 0)
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    assert await voice.catch_up(account, server()) == 1
    assert row(account) == ("done", 0)


@pytest.mark.parametrize("stage", ["message", "download", "post"])
async def test_stalled_item_cannot_hold_other_accounts_or_duplicate_work(stage, monkeypatch, capsys):
    first, other = Talker(spoken(1)), Talker(spoken(2))
    first.alias = "private-alias"
    started, stopped, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    async def hang(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    async def post(url, files):
        sound = files["file"][1]
        seen.append(sound)
        if sound == b"private-audio":
            await hang()
        await started.wait()
        done.set()
        return httpx.Response(200, json={"text": "private-result"})

    http = server()
    http.post = post
    monkeypatch.setattr(voice, "speech_server", lambda settings: http)
    if stage == "message":
        first.get_messages = hang
    elif stage == "download":
        first.download_media = hang
    else:
        first.download_media = AsyncMock(return_value=b"private-audio")
    task = asyncio.create_task(voice.listen([first, other], {"url": "x"}))
    try:
        await asyncio.wait_for(done.wait(), 1)
        assert not stopped.is_set()
        assert row(other, 2) == ("done", 0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stopped.is_set() and row(first) == ("pending", 0)
    assert seen.count(b"sound") == 1
    events = capsys.readouterr().err
    assert "private" not in events
    assert f"stage={stage}" in events and "cancel" in events and "last_done=" in events


@pytest.mark.parametrize("stage", ["message", "download", "post"])
async def test_deadline_rotates_past_stuck_head_without_spending_attempts(stage, monkeypatch):
    account = Talker(spoken(1), spoken(2))
    attempts = []
    original = account.get_messages
    http = server()
    post = http.post

    async def once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            await asyncio.Future()
        if stage == "message":
            return await original(*args, **kwargs)
        if stage == "post":
            return await post(*args, **kwargs)
        return b"sound"

    monkeypatch.setattr(voice, "MEDIA_TIMEOUT", 0.05)
    monkeypatch.setattr(voice, "POST_TIMEOUT", 0.05)
    target = {"message": (account, "get_messages"), "download": (account, "download_media"), "post": (http, "post")}
    monkeypatch.setattr(*target[stage], once)
    async with asyncio.timeout(1):
        assert await voice.catch_up(account, http, 1) == 0
        assert await voice.catch_up(account, http, 1) == 1
        assert await voice.catch_up(account, http, 1) == 0
    assert len(attempts) == 2
    assert sorted([row(account), row(account, 2)]) == [("done", 0), ("pending", 0)]


async def test_old_work_gets_a_turn_amid_new_arrivals():
    account = Talker(*(spoken(i) for i in range(1, 25)))
    account.log.db.execute("UPDATE messages SET date='2020-01-01' WHERE message_id=1")
    assert await voice.catch_up(account, server()) == 20
    assert row(account) == ("done", 0)
    assert len(account.log.unheard(30)) == 4


@pytest.mark.parametrize("status", [400, 413, 401, 404, 429, 503, 500])
async def test_speech_status_is_applied_only_to_the_right_recording(status):
    account = Talker(spoken(1), spoken(2))
    assert await voice.catch_up(account, server(status)) == 0
    if status in (401, 404, 429, 503):
        assert row(account) == row(account, 2) == ("pending", 0)
    elif status == 500:
        assert row(account) == row(account, 2) == ("retryable", 1)
    else:
        assert row(account) == row(account, 2) == ("no_transcript", 1)


async def test_bad_response_and_cancelled_rpc_do_not_kill_worker_or_cost_attempts(monkeypatch, capsys):
    account = Talker(spoken(1), spoken(2), spoken(3))
    http = server()
    http.post = AsyncMock(side_effect=[httpx.Response(200, content=b"private-broken"), asyncio.CancelledError(),
                                       httpx.Response(200, json={"text": "ok"})])
    monkeypatch.setattr(voice, "speech_server", lambda settings: http)
    monkeypatch.setattr(voice, "EVERY", 0.01)
    task = asyncio.create_task(voice.listen([account], {"url": "x"}))
    try:
        async with asyncio.timeout(1):
            while not account.log.search("ok", None, 1):
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert http.post.await_count == 3
    assert sorted(row(account, i) for i in (1, 2, 3)) == [("done", 0), ("pending", 0), ("pending", 0)]
    assert "private" not in capsys.readouterr().err


@pytest.mark.parametrize("error", [TimeoutError(), errors.FloodWaitError(None, capture=6), httpx.ReadError("broken")])
async def test_bad_files_cannot_rotate_forever_ahead_of_good_ones(monkeypatch, error):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    account = Talker(*(spoken(i) for i in range(1, 33)))
    account.log.db.execute("UPDATE messages SET date=datetime('2025-01-01', '+'||message_id||' days')")
    http = server()

    async def download(message, sink):
        if message.id > 24 and not isinstance(error, httpx.HTTPError):
            raise error
        return b"bad" if message.id > 24 else b"ok"

    async def post(url, files):
        if files["file"][1] == b"bad":
            raise error
        return httpx.Response(200, json={"text": "yes"})

    account.download_media = download
    http.post = post
    for _ in range(40):
        await voice.catch_up(account, http)
        now += 180
    assert all(row(account, i) == ("done", 0) for i in range(1, 25))
    assert all(row(account, i) == ("pending", 0) for i in range(25, 33))


@pytest.mark.parametrize("mode", ["resume", "repeat", "timeout", "cancel"])
async def test_telethon_keeps_completed_parts_and_returns_the_borrowed_sender(mode, monkeypatch):
    size = 128 * 1024
    account = Talker(spoken(1, size + 1))
    account.download_media = tg.Account.download_media.__get__(account)
    sender = object()
    account._borrow_exported_sender = AsyncMock(return_value=sender)
    account._return_exported_sender = AsyncMock()
    offsets = []
    stuck = asyncio.Event()

    async def rpc(self, connection, request, *args):
        offsets.append(request.offset)
        if connection is not sender:
            raise errors.FileMigrateError(request=request, capture=5)
        if request.offset == 0:
            return t.upload.File(None, 0, b"a" * size)
        if mode in ("timeout", "cancel"):
            stuck.set()
            await asyncio.Future()
        if mode == "repeat" or offsets.count(size) == 1:
            raise errors.FloodWaitError(request=request, capture=1)
        return t.upload.File(None, 0, b"b")

    monkeypatch.setattr(tg.TelegramClient, "_call", rpc)
    if mode == "timeout":
        monkeypatch.setattr(voice, "MEDIA_TIMEOUT", 0.05)
    http = server()
    http.post = AsyncMock(return_value=httpx.Response(200, json={"text": "ok"}))
    task = asyncio.create_task(voice.catch_up(account, http))
    if mode == "cancel":
        await asyncio.wait_for(stuck.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await asyncio.wait_for(task, 5) == int(mode == "resume")
    account._return_exported_sender.assert_awaited_once_with(sender)
    if mode == "resume":
        assert offsets == [0, 0, size, size]
        assert http.post.await_args.kwargs["files"]["file"][1] == b"a" * size + b"b"
        assert row(account) == ("done", 0)
    else:
        http.post.assert_not_awaited()
        assert row(account) == ("pending", 0)


@pytest.mark.parametrize("wait", [errors.FloodWaitError, errors.FloodPremiumWaitError])
@pytest.mark.parametrize(("place", "floods", "heard"), [("part", 1, 1), ("line", 1, 1), ("part", 9, 0)])
async def test_a_short_wait_before_the_first_part_is_waited_out_once(place, floods, heard, wait, monkeypatch):
    account = Talker(spoken(1))
    account.download_media = tg.Account.download_media.__get__(account)
    sender, calls, lent = object(), [], []

    def flood(where):
        calls.append(where)
        if where == place and calls.count(where) <= floods:
            raise wait(request=None, capture=0)

    async def borrow(dc_id):
        flood("line")
        lent.append(sender)
        return sender

    async def give_back(sender):
        lent.remove(sender)

    async def rpc(self, connection, request, *args):
        if connection is not sender:
            raise errors.FileMigrateError(request=request, capture=5)
        flood("part")
        return t.upload.File(None, 0, b"sound")

    account._borrow_exported_sender, account._return_exported_sender = borrow, give_back
    monkeypatch.setattr(tg.TelegramClient, "_call", rpc)
    assert await voice.catch_up(account, server()) == heard
    assert calls.count(place) == 2 and not lent
    assert row(account) == ("done" if heard else "pending", 0)


async def test_long_flood_blocks_even_new_items_until_telegram_deadline(monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    account = Talker(spoken(1))
    account.download_media = AsyncMock(side_effect=errors.FloodWaitError(None, capture=3600))
    await voice.catch_up(account, server())
    account.recordings[2] = spoken(2)
    account.log.add([tg.brief(account.recordings[2])])
    now += 3599
    assert await voice.catch_up(account, server()) == 0
    account.download_media.assert_awaited_once()
    now += 3
    account.download_media = AsyncMock(return_value=b"sound")
    assert await voice.catch_up(account, server()) == 2
    assert row(account) == row(account, 2) == ("done", 0)


@pytest.mark.parametrize("status", [429, 503])
async def test_one_overloaded_request_leaves_a_turn_for_the_rest(status, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    account = Talker(*(spoken(i) for i in range(1, 31)))
    account.log.db.execute("UPDATE messages SET date='2027-01-01' WHERE message_id=30")
    http = server()
    sent = []

    async def download(message, sink):
        return bytes([message.id])

    async def post(url, files):
        sent.append(files["file"][1][0])
        return httpx.Response(status if sent[-1] == 30 else 200, json={"text": "ok"})

    account.download_media = download
    http.post = post
    for _ in range(30):
        await voice.catch_up(account, http)
        now += 60
    assert row(account, 30) == ("pending", 0)
    assert all(row(account, i) == ("done", 0) and sent.count(i) == 1 for i in range(1, 30))
    assert 1 < sent.count(30) <= 3


@pytest.mark.parametrize("hours, now, quiet", [([0, 9], 8, True), ([0, 9], 9, False), ([22, 6], 23, True),
                                                ([22, 6], 5, True), ([22, 6], 12, False), (None, 12, True)])  # fmt: skip
def test_old_recordings_wait_for_the_hours_of_the_owner(hours, now, quiet):
    assert voice.quiet_hour(datetime(2026, 12, 26, now, 30).astimezone(), hours) is quiet


async def listen_until(account, http, monkeypatch, enough, seconds=1.0, hours=None):
    monkeypatch.setattr(voice, "speech_server", lambda settings: http)
    task = asyncio.create_task(voice.listen([account], {"old_ones_between": hours, "url": "x"}))
    try:
        async with asyncio.timeout(seconds):
            while not enough():
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_by_day_only_new_recordings_are_heard(monkeypatch):
    hour = datetime.now().hour
    monkeypatch.setattr(voice, "EVERY", 0.01)
    old, new = spoken(1), spoken(2)
    old.date, new.date = datetime.now(UTC) - timedelta(days=2), datetime.now(UTC)
    account = Talker(old, new)
    await listen_until(account, server(), monkeypatch, lambda: row(account, 2) == ("done", 0),
                       hours=[(hour + 2) % 24, (hour + 3) % 24])
    assert row(account) == ("pending", 0)
    await listen_until(account, server(), monkeypatch, lambda: row(account) == ("done", 0))


async def test_by_night_batches_follow_without_a_pause(monkeypatch):
    account = Talker(*(spoken(i) for i in range(1, 51)))
    await listen_until(account, server(), monkeypatch, lambda: not account.log.unheard(1), 5)


async def test_lanes_work_at_once_count_right_and_stop_together():
    account = Talker(*(spoken(i) for i in range(1, 13)))
    now, most = 0, 0

    async def download(message, sink):
        nonlocal now, most
        now, most = now + 1, max(most, now + 1)
        await asyncio.sleep(0.01)
        now -= 1
        return b"sound"

    account.download_media = download
    assert await voice.catch_up(account, server(), 9, lanes=3) == 9 and most == 3
    account.download_media = AsyncMock(side_effect=errors.FloodWaitError(None, capture=60))
    assert await voice.catch_up(account, server(), lanes=3) == 0
    assert account.download_media.await_count <= 3
    assert await voice.catch_up(account, server(), lanes=3) == 0
    assert account.download_media.await_count <= 3
