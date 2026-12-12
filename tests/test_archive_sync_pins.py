"""Characterization pins for archive sync catch-ups and the media queue."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors, utils
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.updates import (
    GetChannelDifferenceRequest,
    GetDifferenceRequest,
    GetStateRequest,
)
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageEmpty,
    PeerChannel,
    PeerUser,
    UpdateChannelTooLong,
    UpdateDeleteChannelMessages,
    UpdateEditChannelMessage,
    UpdateNewChannelMessage,
    UpdateReadHistoryInbox,
    User,
)
from telethon.tl.types.updates import (
    ChannelDifference,
    ChannelDifferenceEmpty,
    ChannelDifferenceTooLong,
    Difference,
    State,
)

from tests.conftest import FakeClient, make_session_fake
from tests.fakes.archive import archive_me
from tgcli.archive import (
    changes_cursor,
    dialogs_cache,
    media as media_mod,
    store as store_mod,
    sync as sync_mod,
)
from tgcli.archive.changes_cursor import ChangesCursor
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd
from tgcli.errors import PolicyError, RateLimitError
from tgcli.transfer import DownloadBusyError

CHANNEL = Channel(
    id=1234,
    title="News",
    photo=ChatPhotoEmpty(),
    date=datetime(2026, 1, 1, tzinfo=UTC),
    access_hash=99,
    megagroup=False,
    username="news",
)
PEER = utils.get_peer_id(CHANNEL)


def _flood(seconds: int = 30):
    exc = telethon_errors.FloodWaitError(request=None)
    exc.seconds = seconds
    return exc


class ChannelClient(FakeClient):
    def __init__(self, *, channel_diff, get_entity_error=None, full_channel=None, **kw):
        self._other_updates = kw.pop("other_updates", None)
        super().__init__(**kw)
        self._channel_diff = channel_diff
        self._get_entity_error = get_entity_error
        self._full_channel = full_channel

    async def get_entity(self, key):
        if self._get_entity_error is not None:
            raise self._get_entity_error
        return await super().get_entity(key)

    async def get_input_entity(self, key):
        if isinstance(self._channel_diff, ValueError):
            raise self._channel_diff
        return key

    async def __call__(self, request):
        self.call_requests.append(request)
        if isinstance(request, GetStateRequest):
            return State(
                pts=5,
                qts=1,
                date=datetime(2026, 1, 1, tzinfo=UTC),
                seq=1,
                unread_count=0,
            )
        if isinstance(request, GetDifferenceRequest):
            updates = (
                self._other_updates
                if self._other_updates is not None
                else [UpdateChannelTooLong(channel_id=1234, pts=None)]
            )
            return Difference(
                new_messages=list(getattr(self, "_new_messages", ())),
                new_encrypted_messages=[],
                other_updates=updates,
                chats=[CHANNEL],
                users=[],
                state=State(
                    pts=6,
                    qts=1,
                    date=datetime(2026, 1, 1, tzinfo=UTC),
                    seq=2,
                    unread_count=0,
                ),
            )
        if isinstance(request, GetChannelDifferenceRequest):
            if isinstance(self._channel_diff, BaseException):
                raise self._channel_diff
            return (
                self._channel_diff(request)
                if callable(self._channel_diff)
                else self._channel_diff
            )
        if isinstance(request, GetFullChannelRequest):
            if isinstance(self._full_channel, BaseException):
                raise self._full_channel
            return (
                self._full_channel()
                if callable(self._full_channel)
                else self._full_channel
            )
        raise AssertionError(request)


def _run_channel_sync(
    monkeypatch,
    capsys,
    client,
    *,
    channel_pts: int | None = 40,
    argv: list[str] | None = None,
) -> tuple[int, dict, dict]:
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    capsys.readouterr()
    path = archive_cmd.db_path("main")
    conn = store_mod.connect(path)
    try:
        store_mod.add_scope(
            conn,
            peer_id=PEER,
            kind="channel",
            title="News",
            username="news",
            chat_ref="@news",
        )
        store_mod.upsert_sync_state(
            conn,
            PEER,
            oldest_id=1,
            newest_id=5,
            more=False,
            kind="channel",
            title="News",
            username="news",
            chat_ref="@news",
            channel_pts=channel_pts,
        )
        cursor = ChangesCursor(pts=5, qts=1, date=1_735_689_600, seq=1)
        store_mod.write_account_sync(conn, changes_cursor=changes_cursor.encode(cursor))
        conn.commit()
    finally:
        conn.close()
    code = main(argv or ["archive", "sync", "--json"])
    captured = capsys.readouterr()
    data = json.loads(captured.out) if code == 0 else json.loads(captured.err or "{}")
    conn = store_mod.connect(path)
    try:
        state = store_mod.get_sync_state(conn, PEER)
        assert state is not None
    finally:
        conn.close()
    return code, data, state


def _history(message_id: int = 12) -> list[Message]:
    return [
        Message(
            id=message_id,
            peer_id=PeerChannel(1234),
            message="history catchup",
            date=datetime(2026, 1, 5, tzinfo=UTC),
        )
    ]


def test_channel_difference_flood_records_the_wait_and_exits_rate_limited(
    archive_config_env, monkeypatch, capsys
):
    client = ChannelClient(
        channel_diff=_flood(30), me=archive_me(), entities={PEER: CHANNEL}
    )
    code, _, state = _run_channel_sync(monkeypatch, capsys, client)
    assert code == 5
    assert state["last_error"] == "FLOOD_WAIT:30"
    assert state["newest_id"] == 5
    assert state["more"] == 0
    assert client.iter_messages_calls == []


@pytest.mark.parametrize("concurrent_pts", [None, 45, -99])
def test_channel_page_never_partially_commits_or_rewinds(
    archive_config_env, monkeypatch, capsys, concurrent_pts
):
    from contextlib import closing

    path = archive_cmd.db_path("main")

    def page(request):
        assert request.pts == 40
        with closing(store_mod.connect(path)) as other, other:
            if concurrent_pts is None:
                other.execute(
                    "CREATE TRIGGER stop_checkpoint BEFORE UPDATE ON sync_state "
                    "WHEN NEW.channel_pts = 41 BEGIN SELECT RAISE(ABORT, 'stop'); END"
                )
            else:
                other.execute(
                    "UPDATE sync_state SET channel_pts = ?", (concurrent_pts,)
                )
        return ChannelDifference(
            pts=41,
            new_messages=_history(),
            other_updates=[],
            chats=[CHANNEL],
            users=[],
            final=True,
        )

    client = ChannelClient(channel_diff=page, me=archive_me(), entities={PEER: CHANNEL})
    code, data, state = _run_channel_sync(monkeypatch, capsys, client)
    assert state["channel_pts"] == (concurrent_pts or 40)
    assert state["newest_id"] == 5
    with closing(store_mod.connect(path)) as conn:
        assert not conn.execute("SELECT 1 FROM messages").fetchone()
        if concurrent_pts is None:
            assert code == 2 and data["error"]["code"] == "BLOCKED"
        else:
            assert code == 0 and data["remaining"]
            assert store_mod.read_account_sync(conn)["pending_catchups"] == [PEER]


def test_channel_difference_on_a_lost_channel_reports_it_unavailable(
    archive_config_env, monkeypatch, capsys
):
    client = ChannelClient(
        channel_diff=telethon_errors.ChannelPrivateError(request=None),
        me=archive_me(),
        entities={PEER: CHANNEL},
    )
    code, data, state = _run_channel_sync(monkeypatch, capsys, client)
    assert code == 0
    assert data["catchups"] == [
        {"peer_id": PEER, "stored": 0, "error": "channelUnavailable"}
    ]
    assert data["remaining"] is False
    assert state["last_error"] == "channelUnavailable"
    assert client.iter_messages_calls == []


def test_channel_difference_unresolvable_input_falls_back_to_history(
    archive_config_env, monkeypatch, capsys
):
    client = ChannelClient(
        channel_diff=ValueError("no input entity"),
        full_channel=RuntimeError("no full channel"),
        me=archive_me(),
        entities={PEER: CHANNEL},
        messages=_history(),
        message_total=1,
    )
    code, data, state = _run_channel_sync(monkeypatch, capsys, client)
    assert code == 0
    assert data["catchups"] == [{"peer_id": PEER, "stored": 1, "more": False}]
    assert state["newest_id"] == 12
    assert state["channel_pts"] == 40


def test_history_catch_up_seeds_channel_pts_from_the_full_channel(
    archive_config_env, monkeypatch, capsys
):
    from types import SimpleNamespace

    client = ChannelClient(
        channel_diff=AssertionError("no channel difference without pts"),
        full_channel=SimpleNamespace(full_chat=SimpleNamespace(pts=77)),
        me=archive_me(),
        entities={PEER: CHANNEL},
        messages=_history(),
        message_total=1,
    )
    code, data, state = _run_channel_sync(monkeypatch, capsys, client, channel_pts=None)
    assert code == 0
    assert data["catchups"] == [{"peer_id": PEER, "stored": 1, "more": False}]
    assert state["channel_pts"] == 77


def test_history_catch_up_without_full_channel_keeps_no_pts(
    archive_config_env, monkeypatch, capsys
):
    client = ChannelClient(
        channel_diff=AssertionError("no channel difference without pts"),
        full_channel=RuntimeError("no full channel"),
        me=archive_me(),
        entities={PEER: CHANNEL},
        messages=_history(),
        message_total=1,
    )
    code, _, state = _run_channel_sync(monkeypatch, capsys, client, channel_pts=None)
    assert code == 0
    assert state["channel_pts"] is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("no entity"), "unresolvable"),
        (telethon_errors.ChannelPrivateError(request=None), "channelUnavailable"),
    ],
    ids=["unresolvable", "channel-lost"],
)
def test_catch_up_of_a_chat_that_cannot_be_resolved(
    archive_config_env, monkeypatch, capsys, error, expected
):
    client = ChannelClient(
        channel_diff=AssertionError("never asked"),
        get_entity_error=error,
        me=archive_me(),
        entities={PEER: CHANNEL},
    )
    code, data, state = _run_channel_sync(monkeypatch, capsys, client)
    assert code == 0
    assert data["catchups"] == [{"peer_id": PEER, "stored": 0, "error": expected}]
    assert data["remaining"] is False
    assert state["last_error"] is None


def _payload(message_id: int) -> dict:
    return {
        "id": message_id,
        "date": f"2026-01-{message_id:02d}T00:00:00+00:00",
        "from": {"id": 7},
        "text": "caption",
        "media": "MessageMediaDocument",
        "media_info": {"mime": "audio/ogg", "size": 10},
        "media_kind": "voice",
    }


@pytest.fixture
def media_queue(tmp_path):
    conn = store_mod.connect(tmp_path / "archive.db")
    store_mod.ensure_meta(conn, account_user_id=42, account_alias="main")
    account_dir = tmp_path / "account"
    account_dir.mkdir()
    yield conn, account_dir
    conn.close()


def _queue(conn, *message_ids: int) -> None:
    for message_id in message_ids:
        store_mod.upsert_message(conn, 7, _payload(message_id))
    conn.commit()


def _downloader(monkeypatch, behavior):
    asked: list[int] = []

    async def fake_download(_tg, source, _alias, *, output, parallel):
        asked.append(source.message_id)
        outcome = behavior.get(source.message_id, "write")
        if outcome == "write":
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"voice")
            return {"path": output}
        if outcome == "nothing":
            return {"path": output}
        raise outcome

    monkeypatch.setattr(sync_mod.media_cmd, "download_media", fake_download)
    return asked


async def _fetch(conn, account_dir, *, limit=10, should_stop=None):
    return await sync_mod.fetch_media(
        object(),
        conn,
        account_alias="main",
        account_user_id=42,
        account_dir=account_dir,
        limit=limit,
        should_stop=should_stop,
    )


def _media_row(conn, message_id: int) -> dict:
    row = store_mod.transcript_row(conn, 7, message_id)
    assert row is not None
    return row


@pytest.mark.asyncio
async def test_a_flood_in_a_chunk_still_records_the_rest_of_the_chunk(
    media_queue, monkeypatch
):
    conn, account_dir = media_queue
    _queue(conn, 1, 2, 3, 4)
    asked = _downloader(monkeypatch, {3: _flood(17), 2: RuntimeError("gone")})
    with pytest.raises(RateLimitError) as raised:
        await _fetch(conn, account_dir)
    assert raised.value.details == {"retry_after": 17}
    assert "archive media fetch of 3" in str(raised.value)
    assert sorted(asked) == [2, 3, 4]
    assert _media_row(conn, 4)["media_path"] == "media/7/4.ogg"
    assert _media_row(conn, 2)["media_attempts"] == 1
    assert _media_row(conn, 3)["media_attempts"] == 0


@pytest.mark.asyncio
async def test_an_aborting_error_beats_a_flood_in_the_same_chunk(
    media_queue, monkeypatch
):
    conn, account_dir = media_queue
    _queue(conn, 1, 2, 3)
    _downloader(monkeypatch, {3: _flood(17), 2: ConnectionError("lost")})
    with pytest.raises(ConnectionError):
        await _fetch(conn, account_dir)
    assert _media_row(conn, 1)["media_path"] == "media/7/1.ogg"


@pytest.mark.asyncio
async def test_a_transient_error_ends_the_pass_after_its_chunk(
    media_queue, monkeypatch, capsys
):
    conn, account_dir = media_queue
    _queue(conn, 1, 2, 3, 4)
    server = telethon_errors.ServerError(request=None, message="INTERNAL", code=500)
    asked = _downloader(monkeypatch, {4: server})
    result = await _fetch(conn, account_dir)
    assert sorted(asked) == [2, 3, 4]
    assert result["downloaded"] == 2
    assert result["skipped"] == 0
    assert result["failed"] == []
    assert result["remaining"] is True
    assert "media pass stopped at 7/4: ServerError" in capsys.readouterr().err
    assert _media_row(conn, 4)["media_attempts"] == 0


@pytest.mark.asyncio
async def test_busy_and_already_present_media_count_as_skipped(
    media_queue, monkeypatch
):
    conn, account_dir = media_queue
    _queue(conn, 1, 2)
    present = account_dir / "media/7/2.ogg"
    present.parent.mkdir(parents=True)
    present.write_bytes(b"voice")
    asked = _downloader(monkeypatch, {1: DownloadBusyError("busy")})
    result = await _fetch(conn, account_dir)
    assert asked == [1]
    assert result["downloaded"] == 0
    assert result["skipped"] == 2
    assert result["failed"] == []
    assert _media_row(conn, 2)["media_path"] == "media/7/2.ogg"
    assert _media_row(conn, 1)["media_attempts"] == 0


@pytest.mark.asyncio
async def test_unpublished_and_escaping_media_are_failures(media_queue, monkeypatch):
    conn, account_dir = media_queue
    _queue(conn, 1, 2)
    media_mod.set_media_path(conn, 7, 2, path="../escape.ogg", media_kind="voice")
    conn.commit()
    asked = _downloader(monkeypatch, {1: "nothing"})
    result = await _fetch(conn, account_dir)
    assert asked == [1]
    assert result["failed"] == [
        {
            "peer_id": 7,
            "message_id": 1,
            "error": "RuntimeError:media downloader returned without publishing a file",
        },
        {
            "peer_id": 7,
            "message_id": 2,
            "error": "PolicyError:archive media path escapes the account store",
        },
    ]
    assert issubclass(PolicyError, Exception)


@pytest.mark.asyncio
async def test_should_stop_before_the_first_chunk_downloads_nothing(
    media_queue, monkeypatch
):
    conn, account_dir = media_queue
    _queue(conn, 1, 2)
    asked = _downloader(monkeypatch, {})
    result = await _fetch(conn, account_dir, should_stop=lambda: True)
    assert asked == []
    assert result == {
        "limit": 10,
        "queued": 2,
        "downloaded": 0,
        "skipped": 0,
        "failed": [],
        "remaining": True,
    }


def test_apply_events_counts_unknown_events_but_not_malformed_messages(media_queue):
    conn, _ = media_queue
    store_mod.add_scope(
        conn,
        peer_id=PEER,
        kind="channel",
        title="News",
        username=None,
        chat_ref="@news",
    )
    applied = sync_mod.apply_events(
        conn,
        [
            {"type": "message_new", "peer": None, "message": {"id": 1}},
            {"type": "message_new", "peer": 7, "message": "not a dict"},
            {"type": "message_edit", "peer": 7, "message": {}},
            {"type": "message_new", "peer": -5, "message": {"id": 1}},
            {"type": "message_delete", "peer": -5, "ids": [1]},
            {"type": "message_delete", "peer": 7, "ids": [1, 2]},
            {"type": "message_delete", "peer": None, "ids": None},
            {"type": "channel_activity", "peer": PEER},
            {"type": "channel_activity", "peer": -5},
            {"type": "channel_activity", "peer": None},
            {"type": "something_else"},
            {"no": "type"},
        ],
    )
    assert applied == {
        "events": 9,
        "inserted": 0,
        "updated": 0,
        "edits": 0,
        "tombstones": 0,
        "skipped_out_of_scope": 5,
        "channel_activity": 1,
        "activity_peers": [PEER],
    }


def test_apply_events_edit_without_change_still_counts_an_edit(media_queue):
    conn, _ = media_queue
    message = {"id": 1, "date": "2026-01-01T00:00:00+00:00", "text": "a"}
    sync_mod.apply_events(
        conn, [{"type": "message_new", "peer": 7, "message": message}]
    )
    applied = sync_mod.apply_events(
        conn,
        [
            {"type": "message_edit", "peer": 7, "message": message},
            {"type": "message_new", "peer": 7, "message": message},
            {"type": "message_new", "peer": 7, "message": {**message, "text": "b"}},
        ],
    )
    assert {k: applied[k] for k in ("events", "inserted", "updated", "edits")} == {
        "events": 3,
        "inserted": 0,
        "updated": 1,
        "edits": 2,
    }


def test_a_message_in_a_new_private_chat_records_it_as_a_user(media_queue):
    conn, _ = media_queue
    message = {"id": 5, "date": "2026-01-01T00:00:00+00:00", "text": "hi"}
    sync_mod.apply_events(
        conn, [{"type": "message_new", "peer": 7, "message": message}]
    )
    state = store_mod.get_sync_state(conn, 7)
    assert state is not None
    assert (state["kind"], state["chat_ref"], state["more"]) == ("user", "7", 1)
    assert (state["oldest_id"], state["newest_id"]) == (5, 5)


def test_only_an_unchanged_edit_counts_as_an_edit(media_queue):
    conn, _ = media_queue
    message = {"id": 1, "date": "2026-01-01T00:00:00+00:00", "text": "a"}
    sync_mod.apply_events(
        conn, [{"type": "message_new", "peer": 7, "message": message}]
    )
    for etype, edits in (("message_edit", 1), ("message_new", 0)):
        event = {"type": etype, "peer": 7, "message": message}
        assert sync_mod.apply_events(conn, [event])["edits"] == edits


def test_sync_skips_truncated_stubs(archive_config_env, monkeypatch, capsys):
    peer = PeerChannel(1234)
    updates = [
        UpdateEditChannelMessage(MessageEmpty(5, peer), pts=1, pts_count=1),
        UpdateNewChannelMessage(MessageEmpty(9, peer), pts=2, pts_count=1),
    ]
    client = ChannelClient(
        channel_diff=AssertionError(),
        other_updates=updates,
        me=archive_me(),
        entities={PEER: CHANNEL},
    )
    code, data, state = _run_channel_sync(monkeypatch, capsys, client)
    assert code == 0 and data["applied"]["events"] == 0
    assert data["skipped"] == {"truncated": 2} and state["newest_id"] == 5


@pytest.mark.parametrize(
    ("base_ed", "ed", "action", "text", "revs"),
    [
        ("2026-01-01T12:00Z", None, "unchanged", "v2", 0),
        ("2026-01-01T12:00Z", "2026-01-01T13:30+02:00", "unchanged", "v2", 0),
        (None, ..., "unchanged", "v2", 0),
        ("2026-01-01T12:00Z", "2026-01-01T13:00Z", "updated", "v3", 1),
    ],
    ids=["unedited-stale", "older-edit-tz", "id-only-stub", "newer-edit"],
)
def test_upsert_guards_stale_edits_and_stubs(
    media_queue, base_ed, ed, action, text, revs
):
    conn, _ = media_queue
    base = {"id": 1, "date": "2026-01-01T00:00Z", "text": "v2", "edited_at": base_ed}
    store_mod.upsert_message(conn, 7, base)
    inc = {"id": 1} if ed is ... else {**base, "text": "v3", "edited_at": ed}
    assert store_mod.upsert_message(conn, 7, inc) == action
    row = conn.execute(
        "SELECT m.text, f.text, (SELECT COUNT(*) FROM revisions WHERE peer_id=7) "
        "FROM messages m JOIN messages_fts f USING (peer_id, message_id) "
        "WHERE m.peer_id=7"
    ).fetchone()
    assert tuple(row) == (text, text, revs)


def test_channel_diff_too_long_multipage_preserves_pts_and_deletes(
    archive_config_env, monkeypatch, capsys
):
    del_upd = UpdateDeleteChannelMessages(
        channel_id=1234, messages=[6], pts=100, pts_count=1
    )
    client = ChannelClient(
        channel_diff=lambda r: (
            ChannelDifference(
                pts=100,
                new_messages=[],
                other_updates=[del_upd],
                chats=[CHANNEL],
                users=[],
                final=True,
            )
            if r.pts == 99
            else ChannelDifferenceEmpty(pts=100)
            if r.pts >= 100
            else ChannelDifferenceTooLong(
                dialog=SimpleNamespace(pts=99), messages=[], chats=[CHANNEL], users=[]
            )
        ),
        full_channel=SimpleNamespace(full_chat=SimpleNamespace(pts=100)),
        me=archive_me(),
        entities={PEER: CHANNEL},
        messages=[_history(i)[0] for i in (8, 7, 6)],
        message_total=3,
    )
    argv = ["archive", "sync", "--max-events", "2", "--json"]
    code, first, st1 = _run_channel_sync(monkeypatch, capsys, client, argv=argv)
    assert code == 0 and first["remaining"] is True
    assert st1["channel_pts"] == -99 and st1["newest_id"] == 7
    client._other_updates = []
    assert main(argv) == 0 and json.loads(capsys.readouterr().out)["remaining"] is False
    with store_mod.connect(archive_cmd.db_path("main")) as conn:
        st2 = store_mod.get_sync_state(conn, PEER)
        assert st2 is not None and st2["channel_pts"] == 100 and st2["newest_id"] == 8
        ids = [r[0] for r in conn.execute("SELECT message_id FROM messages ORDER BY 1")]
        tombs = [r[0] for r in conn.execute("SELECT message_id FROM tombstones")]
        assert ids == [6, 7, 8] and tombs == [6]
    assert not any(isinstance(r, GetFullChannelRequest) for r in client.call_requests)


def test_channel_first_head_catchup_keeps_pts_on_full_page(
    archive_config_env, monkeypatch, capsys
):
    client = ChannelClient(
        channel_diff=AssertionError("unused"),
        full_channel=SimpleNamespace(full_chat=SimpleNamespace(pts=99)),
        me=archive_me(),
        entities={PEER: CHANNEL},
        messages=[_history(i)[0] for i in (4, 3, 2, 1)],
        message_total=4,
    )
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    capsys.readouterr()
    with store_mod.connect(archive_cmd.db_path("main")) as conn:
        store_mod.add_scope(
            conn, peer_id=PEER, kind="channel", title="N", username="n", chat_ref="@n"
        )
    assert main(["archive", "sync", "--max-events", "2", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["remaining"] is False
    with store_mod.connect(archive_cmd.db_path("main")) as conn:
        st = store_mod.get_sync_state(conn, PEER)
        acct = store_mod.read_account_sync(conn)
        assert st is not None and st["channel_pts"] == 99 and st["more"] is True
        assert acct["pending_catchups"] == []


@pytest.mark.parametrize(
    ("initial_pts", "concurrent_pts", "expected_pts"),
    [(None, None, 55), (40, None, 40), (None, 302, 302)],
    ids=["unset", "lagging", "concurrent"],
)
def test_backfill_seeds_channel_pts_only_when_unset(
    archive_config_env, monkeypatch, capsys, initial_pts, concurrent_pts, expected_pts
):
    pts_iter = iter([55, 99])
    client = ChannelClient(
        channel_diff=AssertionError("unused"),
        full_channel=lambda: SimpleNamespace(
            full_chat=SimpleNamespace(pts=next(pts_iter))
        ),
        me=archive_me(),
        entities={"@news": CHANNEL, PEER: CHANNEL},
        messages=[_history(i)[0] for i in (3, 2, 1)],
        message_total=3,
    )
    if concurrent_pts is not None:
        orig_iter = client.iter_messages

        async def racing_iter(*args, **kwargs):
            with store_mod.connect(archive_cmd.db_path("main")) as conn:
                store_mod.upsert_sync_state(
                    conn,
                    PEER,
                    oldest_id=None,
                    newest_id=3,
                    more=False,
                    channel_pts=concurrent_pts,
                )
            async for item in orig_iter(*args, **kwargs):
                yield item

        client.iter_messages = racing_iter
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    assert main(["archive", "add", "@news", "--json"]) == 0
    if initial_pts is not None:
        with store_mod.connect(archive_cmd.db_path("main")) as conn:
            store_mod.upsert_sync_state(
                conn,
                PEER,
                oldest_id=None,
                newest_id=1,
                more=False,
                channel_pts=initial_pts,
            )
    for expected_oldest in (2, 1):
        assert main(["archive", "backfill", "@news", "--limit", "2", "--json"]) == 0
        with store_mod.connect(archive_cmd.db_path("main")) as conn:
            st = store_mod.get_sync_state(conn, PEER)
            assert st is not None
            assert (st["channel_pts"], st["oldest_id"]) == (
                expected_pts,
                expected_oldest,
            )
    capsys.readouterr()


def test_sync_detects_behind_dialogs_before_applying_gap_events(
    archive_config_env, monkeypatch, capsys
):
    alice = User(id=7, access_hash=1, first_name="Alice", username="alice")
    msgs = [
        Message(
            id=i,
            peer_id=PeerUser(7),
            message=f"m{i}",
            date=datetime(2026, 1, 5, tzinfo=UTC),
        )
        for i in (8, 7, 6)
    ]
    stale_read = UpdateReadHistoryInbox(
        peer=PeerUser(7), max_id=5, still_unread_count=2, pts=2, pts_count=1
    )
    client = ChannelClient(
        channel_diff=AssertionError("unused"),
        other_updates=[stale_read],
        me=archive_me(),
        entities={7: alice},
        dialogs=[
            SimpleNamespace(
                id=7,
                entity=alice,
                message=msgs[0],
                unread_count=0,
                dialog=SimpleNamespace(read_inbox_max_id=8, read_outbox_max_id=8),
            )
        ],
        messages=msgs,
        message_total=3,
    )
    client._new_messages = [msgs[0]]
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    with store_mod.connect(archive_cmd.db_path("main")) as conn:
        store_mod.upsert_sync_state(
            conn, 7, oldest_id=1, newest_id=5, more=False, kind="user", chat_ref="7"
        )
        store_mod.write_account_sync(conn, changes_cursor="corrupt")
    dialogs_cache.save_dialogs(
        "main",
        [{"id": 7, "name": "Alice", "kind": "user", "unread": 2}],
        fetched_limit=10,
        has_more=False,
    )
    assert main(["archive", "sync", "--json"]) == 0
    capsys.readouterr()
    with store_mod.connect(archive_cmd.db_path("main")) as conn:
        ids = [r[0] for r in conn.execute("SELECT message_id FROM messages ORDER BY 1")]
        unread = conn.execute(
            "SELECT unread FROM dialogs_cache WHERE peer_id = 7"
        ).fetchone()
        assert ids == [6, 7, 8] and unread is not None and unread[0] == 0
