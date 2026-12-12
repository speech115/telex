"""Characterization pins for when the archive-first fast path answers."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes.archive import block_telegram_session, seed_search_corpus
from tgcli.archive import dialogs_cache, fast_read, store as store_mod
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd

pytestmark = pytest.mark.real_sqlite

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""


@pytest.fixture
def archive(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    with conn:
        for peer_id, title, kind, more, oldest in (
            (7, "Alice", "user", False, 1),
            (-1001234, "News", "channel", False, 10),
            (-55, "Twins", "basic", True, 3),
            (-66, "Twins", "basic", False, 1),
            (42, "Me", "user", False, None),
            (-1000000000099, "Big", "channel", False, None),
        ):
            store_mod.upsert_sync_state(
                conn,
                peer_id,
                oldest_id=oldest,
                newest_id=oldest,
                more=more,
                kind=kind,
                title=title,
                chat_ref=str(peer_id),
            )
        for message_id in (3, 4, 5, 6):
            store_mod.upsert_message(
                conn,
                -55,
                {
                    "id": message_id,
                    "date": f"2026-01-{message_id:02d}T00:00:00+00:00",
                    "text": f"group {message_id}",
                    "from": {"id": 7},
                },
            )
        _set_sync(conn, datetime.now(UTC) - timedelta(seconds=5))
    yield conn
    conn.close()


def _set_sync(conn, synced: datetime | str, gap=None, pending=None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO account_sync "
        "(id, last_sync_at, gap_json, pending_catchups_json) VALUES (1, ?, ?, ?)",
        (synced if isinstance(synced, str) else synced.isoformat(), gap, pending),
    )


def _read(chat: str, **kw):
    kw.setdefault("limit", 10)
    result = fast_read.try_read("main", chat, **kw)
    return None if result is None else [m["id"] for m in result["messages"]]


def _now(seconds: int = 0) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


@pytest.mark.parametrize(
    ("synced", "gap", "pending", "live", "served"),
    [
        (5, None, None, False, True),
        (5, None, "[]", False, True),
        (5, None, "null", False, True),
        ("naive5", None, None, False, True),
        (5, '[{"scope": "common"}]', None, False, False),
        (5, None, "[7]", False, False),
        ("not a date", None, None, False, False),
        ("", None, None, False, False),
        (-60, None, None, False, False),
        (600, None, None, False, False),
        (600, None, None, True, True),
        (2000, None, None, True, False),
    ],
)
def test_the_archive_answers_only_when_fresh_and_complete(
    archive, synced, gap, pending, live, served
):
    if isinstance(synced, int):
        synced = _now(synced)
    elif synced == "naive5":
        synced = _now(5).replace(tzinfo=None)
    with archive:
        _set_sync(archive, synced, gap, pending)
    assert (_read("7", listener_live=live) is not None) is served


def test_a_missing_or_unreadable_archive_never_answers(archive):
    with archive:
        archive.execute("DROP TABLE account_sync")
    assert _read("7") is None
    archive_cmd.db_path("main").unlink()
    assert _read("7") is None


@pytest.mark.parametrize(
    ("chat", "found"),
    [
        ("7", [2, 1]),
        (" 7 ", [2, 1]),
        ("@alice", [2, 1]),
        ("alice", [2, 1]),
        ("ALICE", [2, 1]),
        ("Alice", [2, 1]),
        ("-1001234", [10]),
        ("@news", [10]),
        ("me", []),
        ("Self", []),
        ("Twins", None),
        ("--7", None),
        ("   ", None),
        ("nobody", None),
        ("99", None),
    ],
)
def test_peer_references_resolve_against_stored_identities(archive, chat, found):
    with archive:
        archive.execute("UPDATE sync_state SET username = 'alice' WHERE peer_id = 7")
        archive.execute(
            "UPDATE sync_state SET username = '@news', chat_ref = '@news' "
            "WHERE peer_id = -1001234"
        )
    assert _read(chat) == found


def test_me_without_meta_does_not_resolve(archive):
    with archive:
        archive.execute("DELETE FROM meta")
    assert _read("me") is None


def _dialog(chat: str) -> dict:
    result = fast_read.try_read("main", chat, limit=1)
    assert result is not None
    return result["dialog"]


def test_dialog_ids_use_the_bot_api_shape_by_kind(archive):
    assert _dialog("7") == {
        "id": 7,
        "name": "Alice",
        "read_inbox_max_id": None,
        "read_outbox_max_id": None,
    }
    assert _dialog("-1001234")["id"] == -1001234
    assert _dialog("-1000000000099")["id"] == 99
    assert _dialog("-66")["id"] == 66
    with archive:
        archive.execute("UPDATE sync_state SET kind = NULL, title = NULL")
    assert _dialog("-66") == {
        "id": -66,
        "name": "-66",
        "read_inbox_max_id": None,
        "read_outbox_max_id": None,
    }


@pytest.mark.parametrize(
    ("kw", "found"),
    [
        ({"topic": 5}, None),
        ({"limit": 2}, [6, 5]),
        ({"limit": 10}, None),
        ({"limit": 4}, [6, 5, 4, 3]),
        ({"limit": 10, "before_id": 5}, None),
        ({"limit": 1, "before_id": 5}, [4]),
        ({"limit": 10, "after_id": 4}, [6, 5]),
        ({"limit": 10, "after_id": 2}, None),
        ({"limit": 10, "since": datetime(2026, 1, 5, tzinfo=UTC)}, [6, 5]),
        ({"limit": 1, "until": datetime(2026, 1, 6, tzinfo=UTC)}, [5]),
        ({"limit": 10, "until": datetime(2026, 1, 6, tzinfo=UTC)}, None),
    ],
)
def test_a_chat_with_more_history_answers_only_when_the_page_is_covered(
    archive, kw, found
):
    assert _read("-55", **kw) == found


def test_messages_without_a_date_pass_every_date_filter(archive):
    with archive:
        archive.execute("UPDATE messages SET date = NULL WHERE peer_id = -55")
    assert _read(
        "-55",
        limit=2,
        since=datetime(2030, 1, 1, tzinfo=UTC),
        until=datetime(2020, 1, 1, tzinfo=UTC),
    ) == [6, 5]


def _search(chat, query="хакатоны", **kw):
    kw.setdefault("limit", 10)
    result = fast_read.try_search("main", chat, query, **kw)
    if result is None:
        return None
    return [m["id"] for m in result["messages"]], result["more"]


def test_search_answers_only_a_single_complete_chat(archive):
    assert _search("7") == ([2], False)
    assert _search(None) is None
    assert _search("7", from_user="alice") is None
    assert _search("-55", query="group") is None
    assert _search("7", since=datetime(2030, 1, 1, tzinfo=UTC)) == ([], False)
    with archive:
        store_mod.upsert_message(
            archive, 7, {"id": 3, "date": None, "text": "хакатоны ещё", "from": {}}
        )
    assert _search("7", limit=1) == ([3], True)
    assert _search("7", since=datetime(2030, 1, 1, tzinfo=UTC)) == ([3], False)


def _cache(archive, *, age: int = 5, fetched_limit: int = 3, has_more: bool) -> None:
    dialogs_cache.ensure_tables(archive)
    stamp = _now(age).isoformat()
    with archive:
        archive.execute("DELETE FROM dialogs_cache")
        for rank, (peer_id, kind, last) in enumerate(
            ((7, "user", "2026-01-03"), (-55, "group", None), (777000, "user", "z"))
        ):
            archive.execute(
                "INSERT INTO dialogs_cache("
                "peer_id, rank, name, kind, username, unread, mentions, "
                "last_message_at, updated_at"
                ") VALUES (?, ?, ?, ?, NULL, 1, 0, ?, ?)",
                (peer_id, rank, f"d{peer_id}", kind, last, stamp),
            )
        archive.execute(
            "INSERT OR REPLACE INTO dialogs_cache_meta VALUES (1, ?, ?, ?)",
            (stamp, fetched_limit, int(has_more)),
        )


def _dialogs(**kw):
    kw.setdefault("limit", 10)
    result = fast_read.try_dialogs("main", **kw)
    if result is None:
        return None
    return [d["id"] for d in result["dialogs"]], result["more"]


def test_dialogs_need_a_fresh_cache(archive):
    assert _dialogs() is None
    _cache(archive, has_more=False)
    assert _dialogs() == ([7, -55], False)
    assert _dialogs(unread_only=True) is None
    assert _dialogs(limit=1) == ([7], True)
    assert _dialogs(kind="group") == ([-55], False)
    _cache(archive, has_more=False, age=dialogs_cache.DIALOGS_CACHE_FRESH_SECONDS + 5)
    assert _dialogs() is None
    assert _dialogs(listener_live=True) == ([7, -55], False)
    with archive:
        archive.execute("UPDATE dialogs_cache_meta SET updated_at = 'bad'")
    assert _dialogs() is None


def test_a_truncated_dialogs_cache_answers_only_within_its_limit(archive):
    _cache(archive, has_more=True, fetched_limit=3)
    assert _dialogs(limit=4) is None
    assert _dialogs(kind="user") is None
    assert _dialogs(limit=3) == ([7, -55], True)
    assert _dialogs(limit=2) == ([7, -55], False)
    assert _dialogs(limit=1) == ([7], True)


def test_a_broken_archive_query_falls_back(archive, monkeypatch):
    def broken(*_a, **_k):
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(fast_read, "_resolve_peer", broken)
    assert _read("7") is None
    assert _search("7") is None


def _cli(argv: list[str], monkeypatch, capsys) -> dict | None:
    opened = block_telegram_session(monkeypatch)
    capsys.readouterr()
    with contextlib.suppress(AssertionError):
        code = main(["--json", *argv])
        if opened["n"] == 0:
            assert code == 0
            return json.loads(capsys.readouterr().out)
    assert opened["n"] == 1
    return None


@pytest.mark.parametrize(
    ("argv", "served"),
    [
        (["read", "-55", "--limit", "2"], [6, 5]),
        (["read", "-55", "--limit", "10"], None),
        (["read", "-55", "--limit", "10", "--after-id", "4"], [6, 5]),
        (["read", "-55", "--limit", "10", "--after-id", "2"], None),
        (["read", "-55", "--limit", "1", "--before-id", "5"], [4]),
        (["read", "-55", "--limit", "10", "--since", "2026-01-05"], [6, 5]),
        (["read", "Twins", "--limit", "1"], None),
        (["read", "7", "--limit", "5", "--live"], None),
        (["search", "7", "хакатоны"], [2]),
        (["search", "-55", "group"], None),
    ],
)
def test_the_cli_answers_from_the_archive_or_opens_telegram(
    archive, monkeypatch, capsys, argv, served
):
    payload = _cli(argv, monkeypatch, capsys)
    if served is None:
        assert payload is None
    else:
        assert payload is not None
        assert payload["source"] == "archive"
        assert [m["id"] for m in payload["messages"]] == served


@pytest.mark.parametrize(
    ("gap", "pending"), [('[{"scope": "common"}]', None), (None, "[7]")]
)
def test_the_cli_opens_telegram_while_the_archive_is_incomplete(
    archive, monkeypatch, capsys, gap, pending
):
    with archive:
        _set_sync(archive, _now(5), gap, pending)
    assert _cli(["read", "7", "--limit", "5"], monkeypatch, capsys) is None


def test_the_cli_serves_dialogs_only_within_the_cached_limit(
    archive, monkeypatch, capsys
):
    _cache(archive, has_more=True, fetched_limit=3)
    payload = _cli(["dialogs", "--limit", "3"], monkeypatch, capsys)
    assert payload is not None
    assert ([d["id"] for d in payload["dialogs"]], payload["more"]) == ([7, -55], True)
    assert _cli(["dialogs", "--limit", "4"], monkeypatch, capsys) is None
