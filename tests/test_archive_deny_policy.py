"""Chat deny policy (777000 plus `deny_chats`) across archive ingestion and queries."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from unittest import mock

import pytest
from telethon import utils as telethon_utils
from telethon.tl import types

from tests.conftest import make_session_fake, ns
from tests.fakes.archive import (
    archive_client,
    archive_msg,
    archive_user,
    block_telegram_session,
)
from tgcli import serve
from tgcli.archive import (
    backfill as backfill_mod,
    changes as changes_engine,
    changes_cursor,
    dialogs_cache,
    explore as explore_mod,
    live_push,
    media as media_mod,
    store as store_mod,
    sync as sync_mod,
)
from tgcli.archive.changes_cursor import ChangesCursor
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd
from tgcli.config import load_config
from tgcli.errors import PolicyError

pytestmark = pytest.mark.real_sqlite

DENIED = 123456
DENIED_CHANNEL_RAW = 555666
DENIED_CHANNEL = telethon_utils.get_peer_id(types.PeerChannel(DENIED_CHANNEL_RAW))
ALLOWED_CHANNEL = telethon_utils.get_peer_id(types.PeerChannel(999111))
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
DATE = "2026-01-02T10:00:00+00:00"


@pytest.fixture
def db(archive_config_env, monkeypatch, capsys):
    make_session_fake(monkeypatch, archive_client())
    assert main(["archive", "init", "--json"]) == 0
    capsys.readouterr()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    yield conn
    conn.close()


@pytest.fixture
def deny_db(db, tmp_path):
    with (tmp_path / "config.toml").open("a") as cfg:
        cfg.write(f"[safety]\ndeny_chats = [{DENIED}, {DENIED_CHANNEL}]\n")
    return db


def _users():
    return [
        archive_user(user_id=uid, username=name, first=name)
        for uid, name in ((777000, "Telegram"), (DENIED, "secret"), (7, "alice"))
    ]


def _denied_channel():
    return types.Channel(
        id=DENIED_CHANNEL_RAW,
        title="DeniedNews",
        photo=types.ChatPhotoEmpty(),
        date=NOW,
        access_hash=99,
        username="deniednews",
    )


def _new(peer, mid, text):
    return {
        "type": "message_new",
        "peer": peer,
        "message": {"id": mid, "date": DATE, "text": text},
    }


def _dm(pts, user_id):
    return types.UpdateShortMessage(
        id=pts, user_id=user_id, message="secret", pts=pts, pts_count=1, date=NOW
    )


def _channel_post(mid):
    msg = types.Message(
        id=mid, peer_id=types.PeerChannel(DENIED_CHANNEL_RAW), date=NOW, message="x"
    )
    return types.UpdateNewChannelMessage(message=msg, pts=1, pts_count=1)


def _seed(conn, *rows):
    with conn:
        for peer, mid, text, name in rows:
            message = {"id": mid, "peer_id": peer, "date": DATE, "text": text}
            store_mod.upsert_message(conn, peer, message | {"from": {"id": peer}})
            store_mod.upsert_sync_state(
                conn,
                peer,
                oldest_id=mid,
                newest_id=mid,
                more=False,
                kind="user",
                title=name,
                username=name,
                chat_ref=f"@{name}",
            )


def _scope(conn, peer, name):
    store_mod.add_scope(
        conn, peer_id=peer, kind="channel", title=name, username=name, chat_ref=name
    )


def _blocked(capsys, *argv):
    assert main(["archive", *argv, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"


def _ok(capsys, *argv):
    assert main(["archive", *argv, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def test_apply_events_skips_service_and_denied_chats(deny_db):
    events = [
        _new(777000, 1, "code"),
        _new(DENIED, 2, "secret"),
        _new(7, 3, "hi"),
        {"type": "message_delete", "peer": DENIED, "ids": [2]},
    ]
    applied = sync_mod.apply_events(deny_db, events)
    assert (applied["skipped_out_of_scope"], applied["inserted"]) == (3, 1)
    rows = deny_db.execute("SELECT peer_id, message_id FROM messages").fetchall()
    assert [tuple(r) for r in rows] == [(7, 3)]
    assert store_mod.get_sync_state(deny_db, 777000) is None
    assert store_mod.get_sync_state(deny_db, DENIED) is None


def test_dialogs_behind_and_scoped_skip_service_and_denied_chats(deny_db):
    users = _users()
    dialogs = [
        ns(
            id=u.id,
            name=u.first_name,
            entity=u,
            unread_count=1,
            message=ns(id=10),
            dialog=ns(read_inbox_max_id=0, read_outbox_max_id=0),
        )
        for u in users
    ]
    assert [sync_mod._scoped(deny_db, u.id) for u in users] == [False, False, True]
    behind = sync_mod._dialogs_behind(archive_client(dialogs=dialogs), deny_db)
    assert asyncio.run(behind) == [7]


def test_backfill_skips_and_refuses_service_and_denied_chats(deny_db):
    *refused, alice = _users()
    client = archive_client(
        dialogs=[ns(id=u.id, entity=u) for u in (*refused, alice)],
        messages=[archive_msg(text="secret code")],
    )
    refs, skipped, entities = asyncio.run(
        backfill_mod.enumerate_private_dialogs(client, deny_db, max_dialogs=10)
    )
    assert (refs, skipped, [e.id for e in entities]) == (["@alice"], 0, [7])
    for user in refused:
        with pytest.raises(PolicyError):
            asyncio.run(
                backfill_mod.backfill_one(
                    client,
                    deny_db,
                    str(user.id),
                    limit=10,
                    account_user_id=42,
                    entity=user,
                )
            )
        assert store_mod.get_sync_state(deny_db, user.id) is None


def test_archive_cli_blocks_and_hides_service_and_denied_chats(
    deny_db, monkeypatch, capsys
):
    client = archive_client(entities={"@deniednews": _denied_channel()})
    make_session_fake(monkeypatch, client)
    _blocked(capsys, "add", "@deniednews")
    block_telegram_session(monkeypatch)
    _blocked(capsys, "read", "777000")
    _blocked(capsys, "read", str(DENIED))
    _seed(
        deny_db,
        (777000, 1, "SERVICE_MARKER", "Telegram"),
        (DENIED, 2, "DENIED_MARKER", "secret"),
        (7, 3, "ALLOWED_MARKER", "alice"),
    )
    edit = {
        "id": 2,
        "date": DATE,
        "edited_at": NOW.isoformat(),
        "text": "DENIED_MARKER!",
    }
    with deny_db:
        store_mod.upsert_message(deny_db, DENIED, edit)
        store_mod.insert_tombstone(deny_db, DENIED, 99)
        for peer, mid in ((DENIED, 2), (7, 3)):
            store_mod.ensure_transcript_queue(deny_db, peer, mid, media_kind="voice")
            store_mod.record_transcript_failure(
                deny_db, peer, mid, status="retryable", error="err"
            )
    _scope(deny_db, DENIED_CHANNEL, "deniednews")
    _scope(deny_db, ALLOWED_CHANNEL, "allowednews")

    _blocked(capsys, "read", "@secret")
    _blocked(capsys, "search", "DENIED_MARKER", "--chat", str(DENIED))
    assert _ok(capsys, "search", "SERVICE_MARKER")["hits"] == []
    assert _ok(capsys, "search", "DENIED_MARKER")["hits"] == []
    hits = _ok(capsys, "search", "ALLOWED_MARKER")["hits"]
    assert [h["peer_id"] for h in hits] == [7]
    status = _ok(capsys, "status")
    assert status["counts"] == {
        "messages": 1,
        "revisions": 0,
        "tombstones": 0,
        "transcripts": 1,
        "scope": 1,
        "transcript_queue": 1,
    }
    assert status["transcript_queue"] == 1
    assert status["transcript_status"]["retryable"] == 1
    assert [e["peer_id"] for e in status["transcript_errors"]] == [7]
    assert [d["peer_id"] for d in status["dialogs"]] == [7]


def test_explicit_deny_chats_apply_without_a_config_entry(db, monkeypatch):
    deny = frozenset({DENIED, DENIED_CHANNEL})
    config = load_config()._replace(deny_chats=deny)
    _seed(db, (DENIED, 1, "DENIED_MARKER", "secret"), (7, 2, "hi", "alice"))
    with pytest.raises(PolicyError):
        explore_mod.read(db, str(DENIED), deny_chats=deny)
    assert explore_mod.search(db, "DENIED_MARKER", deny_chats=deny)["hits"] == []
    assert [d["peer_id"] for d in archive_cmd.status("main", config)["dialogs"]] == [7]

    channel = _denied_channel()
    client = archive_client(entities={"@deniednews": channel, DENIED_CHANNEL: channel})
    with pytest.raises(PolicyError):
        asyncio.run(archive_cmd.add_chat(client, "main", "@deniednews", config=config))

    async def poll_channel(tg, input_ch, pts, *, limit):
        events = [_new(DENIED_CHANNEL, 10, "secret")]
        return {"too_long": False, "pts": pts + 1, "final": True, "events": events}

    monkeypatch.setattr(changes_engine, "poll_channel", poll_channel)
    _scope(db, DENIED_CHANNEL, "deniednews")
    caught = sync_mod._catch_up_by_difference(
        client,
        db,
        DENIED_CHANNEL,
        None,
        channel,
        pts=5,
        chat="@deniednews",
        limit=10,
        deny_chats=deny,
    )
    assert asyncio.run(caught)["stored"] == 0
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_media_and_transcript_queues_skip_denied_rows(deny_db):
    voice = [(777000, 1), (DENIED, 2), (7, 3), (DENIED, 20)]
    with deny_db:
        for peer, mid in voice:
            message = {"id": mid, "peer_id": peer, "date": DATE, "text": ""}
            store_mod.upsert_message(deny_db, peer, message, media_kind="voice")
        media_mod.set_media_path(
            deny_db, DENIED, 20, path="media/vanished.ogg", media_kind="voice"
        )
    account_dir = archive_cmd.account_dir("main")
    candidates = sync_mod._media_candidates(deny_db, account_dir, limit=10)
    assert [(r["peer_id"], r["message_id"]) for r in candidates] == [(7, 3)]

    with deny_db:
        for peer, mid in voice[:3]:
            media_mod.set_media_path(
                deny_db, peer, mid, path=f"media/{peer}_{mid}.ogg", media_kind="voice"
            )
    queued = store_mod.list_transcript_queue(deny_db, limit=10, max_attempts=3)
    assert [(r["peer_id"], r["message_id"]) for r in queued] == [(7, 3)]
    with deny_db:
        deny_db.execute("UPDATE transcripts SET attempts = 3")
        assert store_mod.exhaust_transcripts(deny_db, max_attempts=3) == 1
    assert store_mod.transcript_row(deny_db, DENIED, 2)["status"] == "pending"
    assert store_mod.transcript_row(deny_db, 7, 3)["status"] == "no_transcript"


def test_serve_ignores_denied_archived_channels(deny_db):
    _scope(deny_db, DENIED_CHANNEL, "deniednews")
    _scope(deny_db, ALLOWED_CHANNEL, "allowednews")
    assert serve._archived_channels("main") == frozenset({ALLOWED_CHANNEL})

    listener = serve.Listener("main", [])
    listener.channels = frozenset({DENIED_CHANNEL})
    asyncio.run(listener._push_archive(_channel_post(9), 100.0))
    assert (listener.first, listener.last) == (None, None)


def test_live_push_skips_denied_chats_and_still_advances_cursor(deny_db, monkeypatch):
    cursor = ChangesCursor(pts=10, qts=0, date=1_700_000_000, seq=1)
    with deny_db:
        store_mod.write_account_sync(
            deny_db, changes_cursor=changes_cursor.encode(cursor), touch_sync=True
        )
    dialogs_cache.save_dialogs(
        "main",
        [{"id": DENIED, "name": "Secret", "last_message_at": DATE}],
        fetched_limit=1,
        has_more=False,
    )
    _scope(deny_db, DENIED_CHANNEL, "deniednews")

    assert live_push.apply_push("main", _dm(11, 777000), frozenset()) == "applied"
    assert live_push.apply_push("main", _dm(12, DENIED), frozenset()) == "applied"
    read = types.UpdateReadHistoryInbox(
        peer=types.PeerUser(DENIED),
        max_id=12,
        still_unread_count=0,
        pts=13,
        pts_count=1,
    )
    assert live_push.apply_push("main", read, frozenset()) == "applied"
    channels = frozenset({DENIED_CHANNEL})
    assert live_push.apply_push("main", _channel_post(5), channels) == "ignore"

    assert deny_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    sync = store_mod.read_account_sync(deny_db)
    assert changes_cursor.decode(sync["changes_cursor"]).pts == 13
    row = deny_db.execute(
        "SELECT last_message_at, unread, read_inbox_max_id FROM dialogs_cache"
    ).fetchone()
    assert tuple(row) == (DATE, 0, None)

    stat_error = mock.Mock(side_effect=PermissionError("cannot stat config"))
    monkeypatch.setattr("tgcli.config.load_config", stat_error)
    assert live_push.apply_push("main", _dm(14, 7), frozenset()) == "fallback"
