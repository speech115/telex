"""Regression tests enforcing chat deny policy across archive ingestion and queries."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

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
from tgcli.config import Account, Config
from tgcli.errors import PolicyError

pytestmark = pytest.mark.real_sqlite

DENIED_PEER = 123456
DENIED_CHANNEL_RAW = 555666
DENIED_CHANNEL_PEER = telethon_utils.get_peer_id(types.PeerChannel(DENIED_CHANNEL_RAW))

CONFIG = f"""
default_account = "main"

[safety]
deny_chats = [{DENIED_PEER}, {DENIED_CHANNEL_PEER}]

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""


@pytest.fixture
def deny_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    return tmp_path


def _init_db(monkeypatch, capsys) -> None:
    make_session_fake(monkeypatch, archive_client())
    assert main(["archive", "init", "--json"]) == 0
    capsys.readouterr()


def _channel(channel_id: int, title: str, username: str) -> types.Channel:
    return types.Channel(
        id=channel_id,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        access_hash=99,
        megagroup=False,
        username=username,
    )


def _seed_messages(conn, entries: list[tuple[int, int, str, str, str | None]]) -> None:
    with conn:
        for peer_id, mid, text, title, username in entries:
            store_mod.upsert_message(
                conn,
                peer_id,
                {
                    "id": mid,
                    "peer_id": peer_id,
                    "date": "2026-01-02T10:00:00+00:00",
                    "text": text,
                    "from": {"id": peer_id, "name": title, "username": username},
                },
            )
            store_mod.upsert_sync_state(
                conn,
                peer_id,
                oldest_id=mid,
                newest_id=mid,
                more=False,
                kind="user",
                title=title,
                username=username,
                chat_ref=f"@{username}" if username else str(peer_id),
            )


def test_sync_apply_events_skips_777000_and_denied_chats(deny_env, monkeypatch, capsys):
    _init_db(monkeypatch, capsys)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        events = [
            {
                "type": "message_new",
                "peer": 777000,
                "message": {
                    "id": 1,
                    "date": "2026-01-02T10:00:00+00:00",
                    "text": "ARCHIVE_777000_MARKER",
                },
            },
            {
                "type": "message_new",
                "peer": DENIED_PEER,
                "message": {
                    "id": 2,
                    "date": "2026-01-02T10:01:00+00:00",
                    "text": "ARCHIVE_DENY_CHAT_MARKER",
                },
            },
            {
                "type": "message_new",
                "peer": 7,
                "message": {
                    "id": 3,
                    "date": "2026-01-02T10:02:00+00:00",
                    "text": "ARCHIVE_ALLOWED_MARKER",
                },
            },
            {
                "type": "message_delete",
                "peer": DENIED_PEER,
                "ids": [2],
            },
        ]
        applied = sync_mod.apply_events(conn, events)
        assert applied["skipped_out_of_scope"] == 3
        assert applied["inserted"] == 1
        rows = conn.execute("SELECT peer_id, message_id FROM messages").fetchall()
        assert [(int(r["peer_id"]), int(r["message_id"])) for r in rows] == [(7, 3)]
        assert store_mod.get_sync_state(conn, 777000) is None
        assert store_mod.get_sync_state(conn, DENIED_PEER) is None
    finally:
        conn.close()


def test_sync_dialogs_behind_and_scoped_exclude_denied_peers(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    service = archive_user(user_id=777000, username="Telegram", first="Telegram")
    denied = archive_user(user_id=DENIED_PEER, username="secret", first="Secret")
    alice = archive_user(user_id=7, username="alice", first="Alice")

    def mk_dialog(entity, top_id: int):
        return ns(
            id=entity.id,
            name=entity.first_name,
            entity=entity,
            unread_count=1,
            message=ns(id=top_id),
            dialog=ns(read_inbox_max_id=0, read_outbox_max_id=0),
        )

    client = archive_client(
        dialogs=[
            mk_dialog(service, 10),
            mk_dialog(denied, 20),
            mk_dialog(alice, 30),
        ]
    )
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        assert not sync_mod._scoped(conn, 777000)
        assert not sync_mod._scoped(conn, DENIED_PEER)
        assert sync_mod._scoped(conn, 7)
        moved = asyncio.run(sync_mod._dialogs_behind(client, conn))
        assert moved == [7]
    finally:
        conn.close()


def test_backfill_enumerate_omits_denied_and_backfill_one_raises(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    service = archive_user(user_id=777000, username="Telegram", first="Telegram")
    denied = archive_user(user_id=DENIED_PEER, username="secret", first="Secret")
    alice = archive_user(user_id=7, username="alice", first="Alice")
    client = archive_client(
        dialogs=[
            ns(id=777000, entity=service),
            ns(id=DENIED_PEER, entity=denied),
            ns(id=7, entity=alice),
        ],
        entities={777000: service, DENIED_PEER: denied, 7: alice},
        messages=[archive_msg(mid=1, text="secret code")],
    )
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        refs, skipped, entities = asyncio.run(
            backfill_mod.enumerate_private_dialogs(client, conn, max_dialogs=10)
        )
        assert refs == ["@alice"]
        assert skipped == 0
        assert [e.id for e in entities] == [7]

        with pytest.raises(PolicyError):
            asyncio.run(
                backfill_mod.backfill_one(
                    client,
                    conn,
                    "777000",
                    limit=10,
                    account_user_id=42,
                    entity=service,
                )
            )
        with pytest.raises(PolicyError):
            asyncio.run(
                backfill_mod.backfill_one(
                    client,
                    conn,
                    str(DENIED_PEER),
                    limit=10,
                    account_user_id=42,
                    entity=denied,
                )
            )
        assert store_mod.get_sync_state(conn, 777000) is None
        assert store_mod.get_sync_state(conn, DENIED_PEER) is None
    finally:
        conn.close()


def test_archive_add_rejects_denied_channel(deny_env, monkeypatch, capsys):
    _init_db(monkeypatch, capsys)
    denied_ch = _channel(DENIED_CHANNEL_RAW, "DeniedNews", "deniednews")
    client = archive_client(entities={"@deniednews": denied_ch})
    make_session_fake(monkeypatch, client)

    assert main(["archive", "add", "@deniednews", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"


def test_live_push_skips_denied_private_and_channel_while_advancing_cursor(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        dialogs_cache.ensure_tables(conn)
        with conn:
            store_mod.write_account_sync(
                conn,
                changes_cursor=changes_cursor.encode(
                    ChangesCursor(pts=10, qts=0, date=1_700_000_000, seq=1)
                ),
                touch_sync=True,
            )
            conn.execute(
                "INSERT INTO dialogs_cache("
                "peer_id, rank, name, kind, username, unread, mentions, "
                "last_message_at, updated_at, read_inbox_max_id, read_outbox_max_id"
                ") VALUES (?, 0, 'Secret', 'user', 'secret', 0, 0, "
                "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 0, 0)",
                (DENIED_PEER,),
            )
            store_mod.add_scope(
                conn,
                peer_id=DENIED_CHANNEL_PEER,
                kind="channel",
                title="DeniedNews",
                username="deniednews",
                chat_ref="@deniednews",
            )
    finally:
        conn.close()

    now = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    service_upd = types.UpdateShortMessage(
        id=101,
        user_id=777000,
        message="Login code: 99999",
        pts=11,
        pts_count=1,
        date=now,
    )
    assert live_push.apply_push("main", service_upd, frozenset()) == "applied"

    denied_upd = types.UpdateShortMessage(
        id=102,
        user_id=DENIED_PEER,
        message="Secret live push",
        pts=12,
        pts_count=1,
        date=now,
    )
    assert live_push.apply_push("main", denied_upd, frozenset()) == "applied"

    denied_read = types.UpdateReadHistoryInbox(
        peer=types.PeerUser(DENIED_PEER),
        max_id=102,
        still_unread_count=0,
        pts=13,
        pts_count=1,
    )
    assert live_push.apply_push("main", denied_read, frozenset()) == "applied"

    ch_msg = types.Message(
        id=5,
        peer_id=types.PeerChannel(DENIED_CHANNEL_RAW),
        date=now,
        message="Denied channel msg",
    )
    ch_upd = types.UpdateNewChannelMessage(message=ch_msg, pts=1, pts_count=1)
    assert (
        live_push.apply_push("main", ch_upd, frozenset({DENIED_CHANNEL_PEER}))
        == "ignore"
    )

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        cursor = changes_cursor.decode(
            store_mod.read_account_sync(conn)["changes_cursor"]
        )
        assert cursor.pts == 13
        cached = conn.execute(
            "SELECT last_message_at, unread, read_inbox_max_id "
            "FROM dialogs_cache WHERE peer_id = ?",
            (DENIED_PEER,),
        ).fetchone()
        assert cached["last_message_at"] == "2026-01-01T00:00:00+00:00"
        assert cached["unread"] == 0
        assert cached["read_inbox_max_id"] == 0
    finally:
        conn.close()


def test_archive_read_search_and_status_enforce_deny_policy(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        _seed_messages(
            conn,
            [
                (777000, 1, "ARCHIVE_777000_MARKER", "Telegram", "Telegram"),
                (DENIED_PEER, 2, "ARCHIVE_DENY_CHAT_MARKER", "Secret", "secret"),
                (7, 3, "ARCHIVE_ALLOWED_MARKER", "Alice", "alice"),
            ],
        )
    finally:
        conn.close()

    block_telegram_session(monkeypatch)

    assert main(["archive", "read", "777000", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

    assert main(["archive", "read", str(DENIED_PEER), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

    assert main(["archive", "read", "@secret", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

    assert main(["archive", "search", "ARCHIVE_777000_MARKER", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hits"] == []

    assert main(["archive", "search", "ARCHIVE_DENY_CHAT_MARKER", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hits"] == []

    assert (
        main(
            [
                "archive",
                "search",
                "ARCHIVE_DENY_CHAT_MARKER",
                "--chat",
                str(DENIED_PEER),
                "--json",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

    assert main(["archive", "search", "ARCHIVE_ALLOWED_MARKER", "--json"]) == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert [h["peer_id"] for h in hits] == [7]

    assert main(["archive", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert [d["peer_id"] for d in status["dialogs"]] == [7]


def test_archive_read_blocks_denied_numeric_peer_even_when_absent_from_db(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    block_telegram_session(monkeypatch)

    assert main(["archive", "read", "777000", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

    assert main(["archive", "read", str(DENIED_PEER), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"


def test_explicit_config_deny_chats_is_respected(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""
    )
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg_path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    _init_db(monkeypatch, capsys)

    explicit_cfg = Config(
        default_account="main",
        accounts={
            "main": Account(
                alias="main",
                api_id=12345,
                api_hash="abcdef0123456789",
                session="main",
            )
        },
        deny_chats=frozenset({888999}),
    )
    conn = store_mod.connect(archive_cmd.db_path("main", explicit_cfg))
    try:
        _seed_messages(
            conn,
            [
                (888999, 1, "EXPLICIT_DENY_MARKER", "Hidden", "hidden"),
                (7, 2, "EXPLICIT_ALLOW_MARKER", "Alice", "alice"),
            ],
        )
        with pytest.raises(PolicyError):
            explore_mod.read(conn, "888999", deny_chats=explicit_cfg.deny_chats)
        res = explore_mod.search(
            conn, "EXPLICIT_DENY_MARKER", deny_chats=explicit_cfg.deny_chats
        )
        assert res["hits"] == []
    finally:
        conn.close()

    status = archive_cmd.status("main", explicit_cfg)
    assert [d["peer_id"] for d in status["dialogs"]] == [7]

    explicit_ch = _channel(777888, "ExplicitDenied", "explicitdenied")
    explicit_ch_peer = telethon_utils.get_peer_id(explicit_ch)
    explicit_cfg_ch = Config(
        default_account="main",
        accounts=explicit_cfg.accounts,
        deny_chats=frozenset({explicit_ch_peer}),
    )
    client = archive_client(entities={"@explicitdenied": explicit_ch})
    with pytest.raises(PolicyError):
        asyncio.run(
            archive_cmd.add_chat(
                client, "main", "@explicitdenied", config=explicit_cfg_ch
            )
        )


def test_fetch_media_and_transcript_queue_skip_preexisting_denied_rows(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    account_dir = archive_cmd.account_dir("main")
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            for peer_id, mid in ((777000, 1), (DENIED_PEER, 2), (7, 3)):
                store_mod.upsert_message(
                    conn,
                    peer_id,
                    {
                        "id": mid,
                        "peer_id": peer_id,
                        "date": "2026-01-02T10:00:00+00:00",
                        "text": "",
                        "media_kind": "voice",
                    },
                    media_kind="voice",
                )
            store_mod.upsert_message(
                conn,
                DENIED_PEER,
                {
                    "id": 20,
                    "peer_id": DENIED_PEER,
                    "date": "2026-01-02T10:05:00+00:00",
                    "text": "",
                    "media_kind": "voice",
                },
                media_kind="voice",
            )
            media_mod.set_media_path(
                conn,
                DENIED_PEER,
                20,
                path="media/vanished.ogg",
                media_kind="voice",
            )
        candidates = sync_mod._media_candidates(conn, account_dir, limit=10)
        assert [(int(r["peer_id"]), int(r["message_id"])) for r in candidates] == [
            (7, 3)
        ]

        with conn:
            for peer_id, mid in ((777000, 1), (DENIED_PEER, 2), (7, 3)):
                media_mod.set_media_path(
                    conn,
                    peer_id,
                    mid,
                    path=f"media/{peer_id}_{mid}.ogg",
                    media_kind="voice",
                )
        queued = store_mod.list_transcript_queue(conn, limit=10, max_attempts=3)
        assert [(r["peer_id"], r["message_id"]) for r in queued] == [(7, 3)]

        with conn:
            conn.execute("UPDATE transcripts SET attempts = 3")
            exhausted = store_mod.exhaust_transcripts(conn, max_attempts=3)
        assert exhausted == 1
        assert store_mod.transcript_row(conn, DENIED_PEER, 2)["status"] == "pending"
        assert store_mod.transcript_row(conn, 7, 3)["status"] == "no_transcript"
    finally:
        conn.close()


def test_serve_archived_channels_and_push_archive_ignore_denied_channels(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    allowed_channel_peer = telethon_utils.get_peer_id(types.PeerChannel(999111))
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.add_scope(
                conn,
                peer_id=DENIED_CHANNEL_PEER,
                kind="channel",
                title="DeniedNews",
                username="deniednews",
                chat_ref="@deniednews",
            )
            store_mod.add_scope(
                conn,
                peer_id=allowed_channel_peer,
                kind="channel",
                title="AllowedNews",
                username="allowednews",
                chat_ref="@allowednews",
            )
    finally:
        conn.close()

    assert serve._archived_channels("main") == frozenset({allowed_channel_peer})

    listener = serve.Listener("main", [])
    listener.channels = frozenset({DENIED_CHANNEL_PEER})
    ch_msg = types.Message(
        id=9,
        peer_id=types.PeerChannel(DENIED_CHANNEL_RAW),
        date=datetime(2026, 1, 2, 12, 0, tzinfo=UTC),
        message="Denied channel push",
    )
    ch_upd = types.UpdateNewChannelMessage(message=ch_msg, pts=1, pts_count=1)
    asyncio.run(listener._push_archive(ch_upd, 100.0))
    assert listener.first is None
    assert listener.last is None


def test_channel_catchup_forwards_explicit_deny_chats(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""
    )
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg_path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    _init_db(monkeypatch, capsys)

    ch = _channel(777888, "ExplicitDenied", "explicitdenied")
    ch_peer = telethon_utils.get_peer_id(ch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.add_scope(
                conn,
                peer_id=ch_peer,
                kind="channel",
                title="ExplicitDenied",
                username="explicitdenied",
                chat_ref="@explicitdenied",
            )

        async def fake_poll_channel(tg, input_ch, pts, *, limit):
            return {
                "too_long": False,
                "pts": pts + 1,
                "final": True,
                "events": [
                    {
                        "type": "message_new",
                        "peer": ch_peer,
                        "message": {
                            "id": 10,
                            "date": "2026-01-02T10:00:00+00:00",
                            "text": "DENIED_BY_EXPLICIT_ARG",
                        },
                    }
                ],
            }

        monkeypatch.setattr(changes_engine, "poll_channel", fake_poll_channel)
        client = archive_client(entities={ch_peer: ch})
        res = asyncio.run(
            sync_mod._catch_up_by_difference(
                client,
                conn,
                ch_peer,
                None,
                ch,
                pts=5,
                chat="@explicitdenied",
                limit=10,
                deny_chats=frozenset({ch_peer}),
            )
        )
        assert res["stored"] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        conn.close()


def test_archive_status_filters_denied_peers_from_counts_and_transcript_errors(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    allowed_channel_peer = telethon_utils.get_peer_id(types.PeerChannel(999111))
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        _seed_messages(
            conn,
            [
                (DENIED_PEER, 1, "original denied", "Secret", "secret"),
                (7, 2, "original allowed", "Alice", "alice"),
            ],
        )
        with conn:
            store_mod.upsert_message(
                conn,
                DENIED_PEER,
                {
                    "id": 1,
                    "peer_id": DENIED_PEER,
                    "date": "2026-01-02T10:00:00+00:00",
                    "edited_at": "2026-01-02T10:05:00+00:00",
                    "text": "edited denied",
                },
            )
            store_mod.insert_tombstone(conn, DENIED_PEER, 99)
            store_mod.add_scope(
                conn,
                peer_id=DENIED_CHANNEL_PEER,
                kind="channel",
                title="DeniedNews",
                username="deniednews",
                chat_ref="@deniednews",
            )
            store_mod.add_scope(
                conn,
                peer_id=allowed_channel_peer,
                kind="channel",
                title="AllowedNews",
                username="allowednews",
                chat_ref="@allowednews",
            )
            store_mod.ensure_transcript_queue(conn, DENIED_PEER, 1, media_kind="voice")
            store_mod.record_transcript_failure(
                conn, DENIED_PEER, 1, status="retryable", error="denied err"
            )
            store_mod.ensure_transcript_queue(conn, 7, 2, media_kind="voice")
            store_mod.record_transcript_failure(
                conn, 7, 2, status="retryable", error="allowed err"
            )
    finally:
        conn.close()

    block_telegram_session(monkeypatch)
    assert main(["archive", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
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


def test_live_push_returns_fallback_on_config_stat_oserror(
    deny_env, monkeypatch, capsys
):
    _init_db(monkeypatch, capsys)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.write_account_sync(
                conn,
                changes_cursor=changes_cursor.encode(
                    ChangesCursor(pts=10, qts=0, date=1_700_000_000, seq=1)
                ),
                touch_sync=True,
            )
    finally:
        conn.close()

    def raise_perm_error(*args, **kwargs):
        raise PermissionError("cannot stat config")

    monkeypatch.setattr("tgcli.config.load_config", raise_perm_error)
    upd = types.UpdateShortMessage(
        id=101,
        user_id=7,
        message="hello",
        pts=11,
        pts_count=1,
        date=datetime(2026, 1, 2, 12, 0, tzinfo=UTC),
    )
    assert live_push.apply_push("main", upd, frozenset()) == "fallback"
