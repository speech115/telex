"""CLI-seam regression pins for Telethon RPC reductions."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

from telethon import utils as telethon_utils
from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import keep as keep_mod
from tgcli.archive import dialogs_cache, fast_read, store as archive_store
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd
from tgcli.config import Account


def _channel(channel_id: int = 2000, username: str = "engteam") -> types.Channel:
    return types.Channel(
        id=channel_id,
        title="Engineering",
        photo=types.ChatPhotoEmpty(),
        date=dt.datetime(2026, 4, 1, 12, 0, tzinfo=dt.UTC),
        access_hash=12345,
        username=username,
        broadcast=True,
    )


def _cached_session(channel: types.Channel):
    marked = telethon_utils.get_peer_id(channel)
    return ns(
        takeout_id=None,
        get_entity_rows_by_username=lambda u: (
            (marked, channel.access_hash)
            if u.casefold() == (channel.username or "").casefold()
            else None
        ),
        get_entity_rows_by_name=lambda _n: None,
    )


def test_dialogs_passes_bounded_limit_and_uses_iterator_total(
    config_env, monkeypatch, capsys
):
    now = dt.datetime(2026, 4, 1, 12, 0, tzinfo=dt.UTC)
    rows = [
        ns(
            id=1000 + i,
            name=f"Chat {i}",
            is_group=False,
            is_channel=False,
            entity=ns(id=1000 + i, username=None),
            unread_count=0,
            dialog=ns(unread_mentions_count=0),
            date=now,
        )
        for i in range(10)
    ]

    class _TotalIter:
        def __init__(self, items, total: int):
            self._items = items
            self.total = total
            self.yielded = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.yielded >= len(self._items):
                raise StopAsyncIteration
            item = self._items[self.yielded]
            self.yielded += 1
            return item

    created: list[_TotalIter] = []

    class _DialogClient(FakeClient):
        def iter_dialogs(self, limit=None, **kwargs):
            self.iter_dialogs_calls.append({"limit": limit})
            it = _TotalIter(rows[:limit], total=50)
            created.append(it)
            return it

    client = _DialogClient(dialogs=rows)
    make_session_fake(monkeypatch, client)

    code = main(["--json", "dialogs", "--limit", "5", "--live"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["dialogs"]) == 5
    assert payload["more"] is True
    assert client.iter_dialogs_calls[0]["limit"] == 7
    assert created[0].yielded == 5


def test_fast_read_role_session_recognizes_primary_listener(
    config_env, tmp_path, monkeypatch
):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    conn = archive_store.connect(archive_cmd.db_path("main"))
    stale_ts = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).isoformat()
    try:
        archive_store.ensure_meta(conn, account_user_id=1, account_alias="main")
        conn.execute(
            "INSERT OR REPLACE INTO account_sync (id, last_sync_at) VALUES (1, ?)",
            (stale_ts,),
        )
        conn.commit()
    finally:
        conn.close()
    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": 7,
                "name": "Alice",
                "kind": "user",
                "username": "alice",
                "unread": 0,
                "mentions": 0,
                "last_message_at": stale_ts,
            }
        ],
        fetched_limit=50,
        has_more=False,
    )
    conn = archive_store.connect(archive_cmd.db_path("main"))
    try:
        conn.execute(
            "UPDATE dialogs_cache_meta SET updated_at = ? WHERE id = 1", (stale_ts,)
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(keep_mod, "listener_alive", lambda name: name == "main")
    account = Account(alias="main", api_id=1, api_hash="h", session="main")
    args = SimpleNamespace(
        command="dialogs",
        live=False,
        session_role="mcp",
        limit=10,
        unread_only=False,
        kind=None,
    )

    result = fast_read.try_command(args, account)

    assert result is not None
    assert result["source"] == "archive"
    assert [d["id"] for d in result["dialogs"]] == [7]


def test_info_full_uses_single_rpc_for_cached_channel(config_env, monkeypatch, capsys):
    chan = _channel()
    entity_calls: list[object] = []
    rpc_calls: list[object] = []

    class _CachedInfoClient(FakeClient):
        async def get_entity(self, key):
            entity_calls.append(key)
            return chan

        async def __call__(self, request):
            rpc_calls.append(request)
            assert isinstance(request, functions.channels.GetFullChannelRequest)
            return ns(
                full_chat=ns(slowmode_seconds=0, participants_count=99, about="Team"),
                chats=[chan],
            )

    client = _CachedInfoClient()
    client.session = _cached_session(chan)
    make_session_fake(monkeypatch, client)

    code = main(["--json", "info", "--full", "@engteam"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["participants_count"] == 99
    assert payload["about"] == "Team"
    assert entity_calls == []
    assert len(rpc_calls) == 1


def test_media_manifest_and_album_skip_get_entity_for_cached_channel(
    config_env, tmp_path, monkeypatch, capsys
):
    chan = _channel()
    entity_calls: list[object] = []
    photo = types.Photo(
        id=11,
        access_hash=22,
        file_reference=b"r",
        date=dt.datetime(2026, 4, 1, 12, 0, tzinfo=dt.UTC),
        sizes=[types.PhotoSize(type="y", w=10, h=10, size=4)],
        dc_id=2,
    )
    msg = ns(
        id=100,
        date=dt.datetime(2026, 4, 1, 12, 0, tzinfo=dt.UTC),
        chat=chan,
        grouped_id=777,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        file=ns(name="a.jpg", mime_type="image/jpeg", size=4, ext=".jpg"),
    )

    class _CachedMediaClient(FakeClient):
        async def get_entity(self, key):
            entity_calls.append(key)
            return chan

        async def iter_download(self, *_args, **_kwargs):
            yield b"1234"

    client = _CachedMediaClient(messages=[msg])
    client.session = _cached_session(chan)
    make_session_fake(monkeypatch, client)

    code_manifest = main(["--json", "media", "manifest", "@engteam"])
    assert code_manifest == 0
    capsys.readouterr()

    out_dir = tmp_path / "album"
    code_album = main(
        [
            "--json",
            "media",
            "download",
            "@engteam",
            "100",
            "--album",
            "--output",
            str(out_dir),
        ]
    )
    assert code_album == 0
    capsys.readouterr()
    assert entity_calls == []
    assert len(client.get_messages_calls) == 1


def test_send_skips_duplicate_get_input_entity_for_tl_entity(
    config_env, monkeypatch, capsys
):
    user = types.User(id=42, first_name="Alice", access_hash=999)
    input_calls: list[object] = []

    class _SendTLClient(FakeClient):
        async def get_input_entity(self, key):
            input_calls.append(key)
            return await super().get_input_entity(key)

        async def __call__(self, request):
            self.call_requests.append(request)
            return types.UpdateShortSentMessage(
                id=123, pts=1, pts_count=1, date=dt.datetime(2026, 4, 1, tzinfo=dt.UTC)
            )

    client = _SendTLClient(entities={"Alice": user})
    make_session_fake(monkeypatch, client)
    monkeypatch.setenv("TGCLI_READONLY", "0")

    code = main(["--json", "send", "Alice", "hello"])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["message_id"] == 123
    assert input_calls == []
