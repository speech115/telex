"""CLI-seam tests for edit rest intents, crash recovery, and fault sweeps."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex.cli import main
from telex.clone import cdc, state
from tests.conftest import make_session_fake
from tests.fakes.clone import message, seed_clone
from tests.models.clone_sweep import Scenario, faulty, sweep
from tests.test_cli_clone_caption import PHOTO, units
from tests.test_clone_live_cdc import CdcClient

EDIT_DATE = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)


class LongEditClient(CdcClient):
    """CdcClient enforcing non-Premium text/caption limits and source lookup."""

    def __init__(
        self,
        messages,
        *,
        edits=(),
        next_pts=10,
        text_limit=4096,
        caption_limit=1024,
        fail_send_at: int | None = None,
        fail_kind: str = "flood",
    ):
        super().__init__(messages, edits=edits, next_pts=next_pts)
        self.text_limit = text_limit
        self.caption_limit = caption_limit
        self.fail_send_at = fail_send_at
        self.fail_kind = fail_kind
        self.accepted_sends = 0
        self.source_by_id = {item.id: item for item in (*messages, *edits)}
        self.sent_requests: list = []

    async def get_messages(self, entity, limit=None, ids=None):
        if ids is not None and entity is self.source:
            id_list = [ids] if isinstance(ids, int) else list(ids)
            return [self.source_by_id.get(mid) for mid in id_list]
        return await super().get_messages(entity, limit=limit)

    async def __call__(self, request):
        if isinstance(request, functions.messages.SendMessageRequest):
            if units(request.message or "") > self.text_limit:
                raise telethon_errors.MessageTooLongError(request=None)
        elif isinstance(
            request,
            (
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        ):
            bodies = getattr(request, "multi_media", None) or [request]
            if any(units(body.message or "") > self.caption_limit for body in bodies):
                raise telethon_errors.MediaCaptionTooLongError(request=None)

        is_send = isinstance(
            request,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        )
        if is_send:
            self.accepted_sends += 1
            if self.fail_send_at == self.accepted_sends:
                self.fail_send_at = None
                if self.fail_kind == "flood":
                    raise telethon_errors.FloodWaitError(request=None, capture=60)
                if self.fail_kind == "connection_before":
                    raise ConnectionError("dropped before send")
                if self.fail_kind == "unconfirmed_after":
                    await super().__call__(request)
                    self.sent_requests.append(request)
                    return SimpleNamespace(updates=[])
                if self.fail_kind == "connection_after":
                    await super().__call__(request)
                    self.sent_requests.append(request)
                    raise ConnectionError("dropped after send")
        response = await super().__call__(request)
        if is_send:
            self.sent_requests.append(request)
        return response


def _long_text_edit() -> object:
    return message(
        2,
        message="a" * 3000 + "\n" + "b" * 1600,
        entities=[
            types.MessageEntityBold(offset=0, length=4),
            types.MessageEntityItalic(offset=4200, length=10),
        ],
        edit_date=EDIT_DATE,
    )


def _long_caption_edit() -> object:
    return message(
        2,
        media=PHOTO,
        message="x" * 700 + "\n" + "y" * 600,
        entities=[types.MessageEntityItalic(offset=1100, length=8)],
        edit_date=EDIT_DATE,
    )


def _seed_copied_post(*, with_prior_rest: bool = False, kind: str = "broadcast"):
    clone_state = seed_clone(kind=kind)
    clone_state.record_mapping(2, 19)
    if with_prior_rest:
        clone_state.record_caption_rest(2, 20)
    clone_state.cursor = 2
    clone_state.source_pts = 5
    state.save(clone_state)
    return clone_state


@pytest.mark.parametrize(
    ("make_edit", "expected_limit"),
    [
        (_long_text_edit, 4096),
        (_long_caption_edit, 1024),
    ],
    ids=["text", "caption"],
)
def test_floodwait_after_edit_mark_rest_pending_keeps_db_loadable_and_recovers(
    config_env, monkeypatch, capsys, make_edit, expected_limit
):
    clone_state = _seed_copied_post()
    edited = make_edit()
    client = LongEditClient(
        [], edits=[edited], next_pts=7, fail_send_at=1, fail_kind="flood"
    )
    client.destination_last_id = 19
    make_session_fake(monkeypatch, client)

    now = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(state, "_now", lambda: now)

    code = main(["clone", "sync", "@source", "--json"])
    assert code != 0
    err = capsys.readouterr().err
    assert "manual repair" not in err

    loaded = state.load(clone_state.clone_id)
    assert loaded is not None
    assert state.load_meta(clone_state.clone_id) is not None
    assert loaded.retry_not_before is not None
    assert loaded.send_intents["posts"]["kind"] == "edit"
    assert loaded.send_intents["posts"]["rest_sources"] == [2]
    assert loaded.send_intents["posts"]["rest_limits"] == {"2": expected_limit}
    assert loaded.edit_map == {}

    now = now + dt.timedelta(minutes=5)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    finished = state.load(clone_state.clone_id)
    assert finished is not None
    assert finished.send_intents == {}
    assert finished.source_pts == 7
    assert finished.edit_map[2] == 20
    assert finished.caption_rest_map[2] == 21
    assert len(client.sent_requests) == 2
    assert client.sent_requests[0].message.startswith(cdc.EDIT_PREFIX)
    assert client.sent_requests[0].reply_to == types.InputReplyToMessage(
        reply_to_msg_id=19
    )
    assert client.sent_requests[1].reply_to == types.InputReplyToMessage(
        reply_to_msg_id=20
    )

    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert len(client.sent_requests) == 2


@pytest.mark.parametrize(
    ("make_edit", "fail_send_at", "fail_kind", "with_prior_rest"),
    [
        (_long_text_edit, 1, "unconfirmed_after", False),
        (_long_caption_edit, 1, "connection_after", True),
        (_long_text_edit, 2, "flood", False),
        (_long_caption_edit, 2, "connection_before", True),
        (_long_caption_edit, 2, "connection_after", True),
    ],
    ids=[
        "text-after-main-before-settle",
        "caption-after-main-with-prior-rest",
        "text-flood-before-rest",
        "caption-fail-before-rest-with-prior-rest",
        "caption-fail-after-rest-before-settle",
    ],
)
def test_edit_rest_crash_recovery_is_idempotent_without_loss_or_duplicates(
    config_env,
    monkeypatch,
    capsys,
    make_edit,
    fail_send_at,
    fail_kind,
    with_prior_rest,
):
    clone_state = _seed_copied_post(with_prior_rest=with_prior_rest)
    edited = make_edit()
    new_post = message(3, message="new post after crash")
    client = LongEditClient(
        [],
        edits=[edited],
        next_pts=7,
        fail_send_at=fail_send_at,
        fail_kind=fail_kind,
    )
    client.destination_last_id = 20 if with_prior_rest else 19
    make_session_fake(monkeypatch, client)

    now = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(state, "_now", lambda: now)

    assert main(["clone", "sync", "@source", "--json"]) != 0
    capsys.readouterr()
    assert state.load(clone_state.clone_id) is not None

    client.messages = [new_post]
    client.source_by_id[3] = new_post
    now = now + dt.timedelta(minutes=5)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    finished = state.load(clone_state.clone_id)
    assert finished is not None
    assert finished.send_intents == {}
    assert finished.source_pts == 7
    assert finished.cursor == 3
    edit_dest = finished.edit_map[2]
    rest_dest = finished.caption_rest_map[2]
    assert rest_dest == edit_dest + 1
    assert finished.dest_for(3) == rest_dest + 1
    assert len(client.sent_requests) == 2
    assert client.sent_requests[0].reply_to == types.InputReplyToMessage(
        reply_to_msg_id=19
    )
    assert client.sent_requests[1].reply_to == types.InputReplyToMessage(
        reply_to_msg_id=edit_dest
    )

    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert len(client.sent_requests) == 2


@pytest.mark.parametrize(
    ("fail_send_at", "fail_kind"),
    [(2, "connection_after"), (3, "flood")],
    ids=["after-chunk1-before-settle", "before-chunk2"],
)
def test_multichunk_edit_rest_recovers_remaining_chunk_without_duplicating_first(
    config_env, monkeypatch, capsys, fail_send_at, fail_kind
):
    clone_state = _seed_copied_post()
    edited = message(
        2,
        message="p" * 4000 + "\n" + "q" * 4000 + "\n" + "r" * 1500,
        edit_date=EDIT_DATE,
    )
    client = LongEditClient(
        [],
        edits=[edited],
        next_pts=7,
        fail_send_at=fail_send_at,
        fail_kind=fail_kind,
    )
    client.destination_last_id = 19
    make_session_fake(monkeypatch, client)

    now = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(state, "_now", lambda: now)

    assert main(["clone", "sync", "@source", "--json"]) != 0
    capsys.readouterr()

    now = now + dt.timedelta(minutes=5)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    assert len(client.sent_requests) == 3
    assert client.sent_requests[0].message.startswith(cdc.EDIT_PREFIX)
    reconstructed = "\n".join(req.message for req in client.sent_requests)
    assert reconstructed == cdc.EDIT_PREFIX + edited.message
    finished = state.load(clone_state.clone_id)
    assert finished is not None
    assert finished.send_intents == {}
    assert finished.edit_map[2] == 20
    assert finished.caption_rest_map[2] == 22


def test_forum_edit_rest_recovery_preserves_topic_top_msg_id(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone(kind="forum")
    clone_state.record_topic(10, 100)
    clone_state.record_mapping(12, 101)
    clone_state.cursor = 12
    clone_state.source_pts = 5
    state.save(clone_state)

    edited = message(
        12,
        media=PHOTO,
        message="f" * 700 + "\n" + "g" * 600,
        reply_to=types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True),
        edit_date=EDIT_DATE,
    )
    client = LongEditClient(
        [], edits=[edited], next_pts=7, fail_send_at=2, fail_kind="connection_before"
    )
    client.source.broadcast = False
    client.source.megagroup = True
    client.source.forum = True
    client.destination.broadcast = False
    client.destination.megagroup = True
    client.destination.forum = True
    client.destination_last_id = 101
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) != 0
    capsys.readouterr()
    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    assert len(client.sent_requests) == 2
    assert client.sent_requests[1].reply_to == types.InputReplyToMessage(
        reply_to_msg_id=102, top_msg_id=100
    )


def test_edit_rest_recovers_via_source_fetch_without_source_pts_or_pending_edits(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 19)
    clone_state.record_edit(2, 20, int(EDIT_DATE.timestamp()))
    clone_state.cursor = 2
    clone_state.source_pts = None
    clone_state.send_intents["posts"] = {
        "kind": "pending_rest",
        "sources": [2],
        "rest_limits": {"2": 1024},
        "edit_ts": int(EDIT_DATE.timestamp()),
    }
    state.save(clone_state)

    edited = _long_caption_edit()
    client = LongEditClient([], edits=[], next_pts=7)
    client.source_by_id[2] = edited
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    finished = state.load(clone_state.clone_id)
    assert finished is not None
    assert finished.send_intents == {}
    assert finished.caption_rest_map[2] == 21
    assert len(client.sent_requests) == 1
    assert client.sent_requests[0].reply_to == types.InputReplyToMessage(
        reply_to_msg_id=20
    )


def test_newer_edit_supersedes_stale_pending_edit_rest_without_splicing(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_copied_post()
    old_ts = int(EDIT_DATE.timestamp())
    clone_state.record_edit(2, 20, old_ts)
    clone_state.send_intents["posts"] = {
        "kind": "pending_rest",
        "sources": [2],
        "rest_limits": {"2": 1024},
        "edit_ts": old_ts,
    }
    state.save(clone_state)

    newer = message(
        2,
        message="short newer edit",
        edit_date=EDIT_DATE + dt.timedelta(minutes=10),
    )
    client = LongEditClient([], edits=[newer], next_pts=7)
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    err = capsys.readouterr().err
    assert "skipping stale rest" in err

    finished = state.load(clone_state.clone_id)
    assert finished is not None
    assert finished.send_intents == {}
    assert finished.edit_map[2] == 21
    assert finished.edit_dates[2] == int(
        (EDIT_DATE + dt.timedelta(minutes=10)).timestamp()
    )
    assert len(client.sent_requests) == 1
    assert client.sent_requests[0].message == cdc.EDIT_PREFIX + "short newer edit"


@pytest.mark.parametrize(
    ("name", "make_edit"),
    [
        ("long text edit", _long_text_edit),
        ("long caption edit", _long_caption_edit),
    ],
)
def test_exhaustive_fault_sweep_for_long_edit_never_loses_or_duplicates(
    name, make_edit
):
    faulty_client = faulty(LongEditClient)

    def make():
        _seed_copied_post(with_prior_rest=True)
        client = faulty_client([], edits=[make_edit()], next_pts=7)
        client.destination_last_id = 20
        return client

    tried, found = sweep(Scenario(name, make))
    assert tried > 15
    assert not found, found[0]


@pytest.mark.parametrize(
    ("intent", "valid"),
    [
        (
            {
                "kind": "edit",
                "sources": [2],
                "edit_ts": 100,
                "rest_sources": [2],
                "rest_limits": {"2": 4096},
            },
            True,
        ),
        (
            {
                "kind": "pending_rest",
                "sources": [2],
                "rest_limits": {"2": 1024},
                "edit_ts": 100,
                "rest_offset": 500,
            },
            True,
        ),
        (
            {
                "kind": "rest",
                "sources": [2],
                "rest_limits": {"2": 1024},
                "edit_ts": 100,
                "rest_offset": 500,
                "next_rest_offset": 900,
            },
            True,
        ),
        (
            {
                "kind": "edit",
                "sources": [2],
                "edit_ts": 100,
                "rest_sources": [2, 2],
                "rest_limits": {"2": 4096},
            },
            False,
        ),
        (
            {"kind": "batch", "sources": [2], "edit_ts": 100},
            False,
        ),
        (
            {
                "kind": "pending_rest",
                "sources": [2, 3],
                "rest_limits": {"2": 1024},
                "edit_ts": 100,
            },
            False,
        ),
        (
            {
                "kind": "rest",
                "sources": [2],
                "rest_limits": {"2": 1024},
                "rest_offset": 500,
                "next_rest_offset": 500,
            },
            False,
        ),
        (
            {"kind": "batch", "sources": [2], "rest_offset": 10},
            False,
        ),
    ],
)
def test_state_validates_edit_rest_intent_invariants(
    tmp_path, monkeypatch, intent, valid
):
    monkeypatch.setenv("TELEX_STATE_DIR", str(tmp_path))
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="Ch"
    )
    state.save(clone_state)
    conn = sqlite3.connect(state.path_for(clone_state.clone_id))
    conn.execute("UPDATE meta SET send_intents = ?", (json.dumps({"posts": intent}),))
    conn.commit()
    conn.close()
    if valid:
        loaded = state.load(clone_state.clone_id)
        assert loaded is not None
        assert loaded.send_intents["posts"] == intent
    else:
        with pytest.raises(state.PolicyError, match="manual repair"):
            state.load(clone_state.clone_id)
