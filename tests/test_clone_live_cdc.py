"""Tests for PR 3: live CDC/PTS, edit-as-reply history, polls, pins, topics, drift."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time

import pytest
from telethon.tl import functions, types
from telethon.tl.types.updates import ChannelDifference

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneReuploadClient,
    CloneSyncClient,
    message,
    poll_media,
    seed_clone,
)
from tgcli import serve
from tgcli.cli import main
from tgcli.clone import state


class CdcClient(CloneReuploadClient):
    """Fake serving GetChannelDifference, EditMessage, EditTitle, and deletes."""

    def __init__(self, messages, *, edits=(), deleted_ids=(), next_pts=10):
        super().__init__(messages, protected=False)
        self.cdc_edits = list(edits)
        self.cdc_deleted_ids = list(deleted_ids)
        self.next_pts = next_pts
        self.deleted_calls: list[list[int]] = []

    async def delete_messages(self, entity, message_ids):
        self.deleted_calls.append(list(message_ids))
        return True

    async def __call__(self, request):
        if isinstance(request, functions.updates.GetChannelDifferenceRequest):
            self.requests.append(request)
            other: list = [
                types.UpdateEditChannelMessage(
                    message=item, pts=self.next_pts, pts_count=1
                )
                for item in self.cdc_edits
            ]
            if self.cdc_deleted_ids:
                other.append(
                    types.UpdateDeleteChannelMessages(
                        channel_id=self.source.id,
                        messages=self.cdc_deleted_ids,
                        pts=self.next_pts,
                        pts_count=1,
                    )
                )
            return ChannelDifference(
                pts=self.next_pts,
                new_messages=[],
                other_updates=other,
                chats=[],
                users=[],
                final=True,
            )
        if isinstance(request, functions.messages.EditMessageRequest):
            self.requests.append(request)
            return True
        if isinstance(request, functions.channels.EditTitleRequest):
            self.requests.append(request)
            self.destination.title = request.title
            return True
        if isinstance(request, functions.messages.EditForumTopicRequest):
            self.requests.append(request)
            return True
        return await super().__call__(request)


def test_edit_posts_reply_preserving_original_and_is_idempotent(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    clone_state.source_pts = 5
    state.save(clone_state)

    edited = message(
        2,
        message="updated body",
        entities=[types.MessageEntityBold(offset=0, length=7)],
        edit_date=dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC),
    )
    client = CdcClient([], edits=[edited], next_pts=6)
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["sync"]
    assert out["edits_replied"] == 1

    sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert len(sends) == 1
    assert sends[0].message == "✏️ Изменено:\n\nupdated body"
    assert sends[0].reply_to == types.InputReplyToMessage(reply_to_msg_id=20)
    assert sends[0].entities[0].offset > 0
    loaded = state.load(clone_state.clone_id)
    assert loaded.source_pts == 6
    assert loaded.edit_map[2] == 21
    assert loaded.max_destination_id() == 21

    assert main(["clone", "sync", "@source", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)["sync"]
    assert out2["edits_replied"] == 0


@pytest.mark.parametrize("native", [True, False])
def test_poll_edit_updates_snapshot_in_place(config_env, monkeypatch, capsys, native):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    clone_state.source_pts = 5
    state.save(clone_state)

    updated_poll = message(
        2,
        media=poll_media(total_voters=25),
        edit_date=dt.datetime(2026, 12, 6, 12, 5, tzinfo=dt.UTC),
    )

    class PollClient(CdcClient):
        async def get_messages(self, entity, limit=None, ids=None):
            if ids is not None:
                assert entity is self.destination and ids == [20]
                return [
                    message(
                        20,
                        chat=999,
                        media=poll_media() if native else None,
                        message="" if native else "📊 Результаты опроса",
                    )
                ]
            return await super().get_messages(entity, limit=limit)

    client = PollClient([], edits=[updated_poll], next_pts=7)
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["sync"]
    if native:
        assert out["polls_updated"] == 0
        assert not any(
            isinstance(r, functions.messages.EditMessageRequest)
            for r in client.requests
        )
        return
    assert out["polls_updated"] == 1
    edits = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.EditMessageRequest)
    ]
    assert len(edits) == 1
    assert edits[0].id == 20
    assert "Проголосовало: 25" in edits[0].message


def test_tombstone_policy_archives_by_default_and_deletes_with_flag(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    clone_state.source_pts = 5
    state.save(clone_state)

    client = CdcClient([], deleted_ids=[2], next_pts=6)
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert client.deleted_calls == []
    assert json.loads(capsys.readouterr().out)["sync"]["deleted_mirrored"] == 0

    reloaded = state.load(clone_state.clone_id)
    reloaded.source_pts = 5
    state.save(reloaded)

    assert main(["clone", "sync", "@source", "--mirror-deletes", "--json"]) == 0
    assert client.deleted_calls == [[20]]
    assert json.loads(capsys.readouterr().out)["sync"]["deleted_mirrored"] == 1


def test_pin_service_message_refreshes_existing_pin(config_env, monkeypatch):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.pinned_dest_id = 20
    clone_state.cursor = 2
    state.save(clone_state)

    client = CloneSyncClient(
        [
            message(3, message="new announcement"),
            message(4, action=types.MessageActionPinMessage()),
        ]
    )
    client.destination_last_id = 20
    client.source_pinned_msg_id = 3
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--pins", "--json"]) == 0

    pins = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.UpdatePinnedMessageRequest)
    ]
    assert len(pins) == 1
    assert pins[0].id == 21
    assert state.load(clone_state.clone_id).pinned_dest_id == 21


def test_video_processing_pending_defers_without_advancing_cursor(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    client = CloneSyncClient(
        [
            message(2, message="ready"),
            message(3, message="transcoding", video_processing_pending=True),
        ]
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    captured = capsys.readouterr()
    sync = json.loads(captured.out)["sync"]
    assert sync["copied"] == 1
    assert sync["more"] is True
    assert state.load(clone_state.clone_id).cursor == 2
    assert "video processing" in captured.err


def test_profile_title_drift_updates_destination_title(config_env, monkeypatch, capsys):
    clone_state = seed_clone(title="Old Title")
    client = CdcClient([message(2, message="hi")])
    client.source.title = "New Title"
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["sync"]
    assert out["profile_synced"] is True
    assert client.destination.title == "[Clone] New Title"
    assert state.load(clone_state.clone_id).source_title == "New Title"


def test_forum_topic_edit_mirrors_rename_to_destination(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone(kind="forum")
    clone_state.record_topic(10, 100)
    clone_state.cursor = 10
    state.save(clone_state)

    edit_action = message(
        11,
        action=types.MessageActionTopicEdit(title="Renamed Topic", closed=True),
        reply_to=types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True),
    )
    client = CdcClient([edit_action])
    client.source.broadcast = False
    client.source.megagroup = True
    client.source.forum = True
    client.destination.broadcast = False
    client.destination.megagroup = True
    client.destination.forum = True
    client.destination_last_id = 100
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["sync"]
    assert out["topics_edited"] == 1
    edits = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.EditForumTopicRequest)
    ]
    assert len(edits) == 1
    assert edits[0].topic_id == 100
    assert edits[0].title == "Renamed Topic"
    assert edits[0].closed is True


def test_listener_watches_discussion_peer_and_syncs_only_dirty_source(
    config_env, monkeypatch
):
    clone_state = seed_clone()
    clone_state.comments = state.Comments.ENABLED
    clone_state.discussion_source_peer_id = 55
    clone_state.discussion_destination_peer_id = 888
    clone_state.discussion_linked = True
    state.save(clone_state)

    peers = serve._cloned_peers_for(42)
    assert -1000000000123 in peers
    assert -1000000000055 in peers
    assert peers[-1000000000055] == "-1000000000123"

    invoked: list[list[str]] = []
    monkeypatch.setattr(
        serve,
        "invoke",
        lambda argv, parser, stdin="": (
            invoked.append(list(argv))
            or {"exit_code": 0, "stdout": "{}\n", "stderr": ""}
        ),
    )
    listener = serve.Listener("main", ["--account", "main"], clone_sync=True)
    listener.parser = serve.build_parser()
    listener.user_id = 42
    listener.cloned_peers = peers
    listener.synced = time.monotonic()
    listener.synced_wall = time.time()
    listener.clone_synced = time.monotonic()
    listener.clone_synced_wall = time.time()

    comment_update = types.UpdateNewChannelMessage(
        message=types.Message(
            id=9, peer_id=types.PeerChannel(55), date=None, message="new comment"
        ),
        pts=3,
        pts_count=1,
    )
    asyncio.run(listener.on_update(comment_update))
    assert listener.clone_dirty_sources == {"-1000000000123"}

    listener.clone_last = time.monotonic() - serve.CLONE_QUIET_SECONDS - 0.1
    listener.tick()

    assert len(invoked) == 1
    assert invoked[0][-3:] == ["clone", "sync", "-1000000000123"]
    assert "--all" not in invoked[0]


def test_mirror_deletes_removes_tail_mapping_so_next_sync_does_not_brick(
    config_env, monkeypatch, capsys
):
    from tgcli.clone import cdc, legs

    clone_state = seed_clone()
    leg = legs.posts(clone_state)
    leg.record_raw_mapping(2, 10)
    leg.record_raw_mapping(3, 11)
    leg.record_raw_caption_rest(3, 12)
    leg.record_raw_edit(3, 13, 1_700_000_000)
    clone_state.cursor = 3
    state.save(clone_state)

    deleted: list[list[int]] = []

    class DeleteTg:
        async def delete_messages(self, _dest, ids):
            deleted.append(list(ids))

    count = asyncio.run(
        cdc.apply_deletes(
            DeleteTg(),
            object(),
            clone_state,
            leg,
            [3],
            "main",
            mirror_deletes=True,
        )
    )
    assert count == 3
    assert deleted == [[11, 12, 13]]
    reloaded = state.load(clone_state.clone_id)
    assert reloaded.max_destination_id() == 10
    assert reloaded.dest_for(state.SourcePostId(3)) is None
    assert reloaded.caption_rest_for(state.SourcePostId(3)) is None
    assert state.SourcePostId(3) not in reloaded.edit_map


def test_edit_intent_adoption_preserves_edit_ts_and_prevents_duplicate_reply(
    config_env,
):
    from tgcli.clone import journal, legs

    clone_state = seed_clone()
    leg = legs.posts(clone_state)
    leg.record_raw_mapping(2, 10)
    journal.begin(
        clone_state, leg, "edit", [2], random_ids=[999], edit_ts=1_700_000_050
    )

    class TailTg:
        async def get_messages(self, _dest, limit=1):
            if limit == 1:
                return [message(11, message="edit reply")]
            return [message(11, message="edit reply")]

    asyncio.run(
        journal.guard_tail(TailTg(), object(), leg, 10, "destination", lambda _m: False)
    )
    reloaded = state.load(clone_state.clone_id)
    assert reloaded.edit_dates[state.SourcePostId(2)] == 1_700_000_050
    assert reloaded.edit_map[state.SourcePostId(2)] == state.DestPostId(11)


def test_idle_up_to_date_is_false_when_send_intents_remain(config_env):
    from tgcli.clone import idle, journal, legs

    clone_state = seed_clone()
    clone_state.cursor = 5
    leg = legs.posts(clone_state)
    journal.begin(clone_state, leg, "rest", [5], random_ids=[123])

    class NeverCalledTg:
        async def get_messages(self, *_a, **_k):
            raise AssertionError("should not probe Telegram when send_intents exist")

    assert asyncio.run(idle.up_to_date(NeverCalledTg(), clone_state, object())) is False


def test_forum_caption_rest_sets_top_msg_id(config_env):
    from types import SimpleNamespace

    from tgcli.clone import legs, send as clone_send

    clone_state = seed_clone(kind="forum")
    leg = legs.posts(clone_state)
    sent_requests: list = []

    class CaptureTg:
        async def __call__(self, req):
            sent_requests.append(req)
            return types.Updates(
                updates=[types.UpdateMessageID(id=55, random_id=req.random_id)],
                users=[],
                chats=[],
                date=None,
                seq=0,
            )

    run = clone_send.SendRun(
        tg=CaptureTg(),
        me=SimpleNamespace(id=42, premium=False),
        clone_state=clone_state,
        account_alias="main",
        paces=clone_send.RunPace("main"),
    )
    overflow = [
        clone_send.CaptionRest(message(2, message="x"), "rest body", None, 1024)
    ]
    asyncio.run(
        clone_send.send_caption_rests(
            run,
            object(),
            leg,
            overflow,
            {2: 50},
            threaded=True,
            topic_dest=77,
        )
    )
    assert len(sent_requests) == 1
    assert sent_requests[0].reply_to.reply_to_msg_id == 50
    assert sent_requests[0].reply_to.top_msg_id == 77


def test_cdc_source_pts_not_advanced_when_edit_fails_mid_delta(config_env, monkeypatch):
    from types import SimpleNamespace

    from tgcli import pace as tg_pace
    from tgcli.clone import cdc, legs, sync as clone_sync

    clone_state = seed_clone()
    clone_state.source_pts = 10
    leg = legs.posts(clone_state)
    leg.record_raw_mapping(2, 20)
    leg.record_raw_mapping(3, 21)
    state.save(clone_state)

    async def fake_diff(_tg, _src, _pts):
        return cdc.ChannelDelta(
            pts=25,
            edited=[message(2, message="e1"), message(3, message="e2")],
            deleted_ids=[],
        )

    calls = 0

    async def fake_apply_edit(*_a, **_k):
        nonlocal calls
        calls += 1
        if calls == 1:
            state.save(clone_state)
            return "edit"
        raise RuntimeError("boom on edit 2")

    monkeypatch.setattr(cdc, "collect_channel_difference", fake_diff)
    monkeypatch.setattr(cdc, "apply_edit", fake_apply_edit)
    monkeypatch.setattr(tg_pace, "exhausted", lambda: False)
    run = SimpleNamespace(
        clone_state=clone_state,
        pending_edits=[],
        tg=object(),
        source_entity=object(),
        destination=object(),
        posts_leg=leg,
        send=object(),
        forum=False,
        counters={"edits_replied": 0, "polls_updated": 0, "deleted_mirrored": 0},
        account_alias="main",
        mirror_deletes=False,
    )
    with pytest.raises(RuntimeError, match="boom on edit 2"):
        asyncio.run(clone_sync._apply_cdc_mutations(run))
    assert state.load(clone_state.clone_id).source_pts == 10


def test_topic_intent_rejects_unrelated_message_in_destination_tail(config_env):
    """Covers review #4: topic adoption verifies MessageActionTopicCreate + title."""
    from tgcli.clone import journal, legs
    from tgcli.errors import PolicyError

    clone_state = seed_clone(kind="forum")
    leg = legs.posts(clone_state)
    journal.begin(
        clone_state, "posts", "topic", [2], random_ids=[123], title="Expected Topic"
    )

    class UnrelatedTailTg:
        async def get_messages(self, _dest, limit=1):
            return [message(5, message="random intruder post")]

    with pytest.raises(PolicyError, match="unexpected tail"):
        asyncio.run(
            journal.guard_tail(
                UnrelatedTailTg(), object(), leg, None, "destination", lambda _m: False
            )
        )
    assert state.load(clone_state.clone_id).topic_map == {}


@pytest.mark.parametrize("damaged", [True, False])
def test_rich_edit_never_becomes_empty_reply(
    config_env, monkeypatch, run_json, damaged
):
    from tests.test_clone_rich_layout import slideshow

    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    clone.source_pts = 5
    state.save(clone)
    edited = message(
        2,
        message="",
        rich_message=slideshow(),
        edit_date=dt.datetime(2026, 12, 6, tzinfo=dt.UTC),
    )

    class Client(CdcClient):
        async def get_messages(self, entity, limit=None, ids=None):
            if entity is self.destination and self.destination_last_id == 21:
                return [
                    message(
                        21,
                        chat=999,
                        rich_message=None if damaged else slideshow(),
                        reply_to=types.MessageReplyHeader(reply_to_msg_id=20),
                    )
                ]
            return await super().get_messages(entity, limit=limit)

    client = Client([], edits=[edited], next_pts=7)
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--json"]
    result = run_json(args, code=2 if damaged else 0)
    if damaged:
        assert "RichMessage" in str(result)
        run_json(args, code=2)
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert isinstance(sent.rich_message, types.InputRichMessage)
    assert sent.reply_to.reply_to_msg_id == 20
    assert state.load(clone.clone_id).source_pts == (5 if damaged else 7)
