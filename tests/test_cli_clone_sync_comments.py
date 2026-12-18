"""clone sync: the comments leg, discussion threads and windows."""

import json

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import (
    make_session_fake,
)
from tests.fakes.clone import (
    CloneCommentsClient,
    anchor,
    forwarded_ids,
    group_sends,
    message,
    seed_comments_clone,
)
from tgcli.cli import main
from tgcli.clone import state


class GroupInputClient(CloneCommentsClient):
    async def get_input_entity(self, ref):
        if ref is self.destination_group:
            return types.InputPeerChannel(channel_id=888, access_hash=1)
        return await super().get_input_entity(ref)


def test_sync_keeps_the_quote_of_a_direct_comment(config_env, monkeypatch, capsys):
    """A comment replying straight to the anchor gets a rebuilt reply header;
    its quote must survive the rebuild."""
    seed_comments_clone()
    client = CloneCommentsClient(
        [message(2)],
        [
            anchor(10, 2),
            message(
                12,
                message="agreed",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=10,
                    quote=True,
                    quote_text="the claim",
                    quote_offset=4,
                    quote_entities=[
                        types.MessageEntityBold(offset=0, length=3),
                        types.MessageEntityUnknown(4, 5),
                    ],
                ),
            ),
        ],
    )
    client.anchor_ids = {2: 500}
    client.group_last_id = 500
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    [send] = group_sends(client)
    assert send.reply_to.reply_to_msg_id == 500
    assert send.reply_to.quote_text == "the claim"
    assert send.reply_to.quote_offset == 4
    assert send.reply_to.quote_entities == [types.MessageEntityBold(offset=0, length=3)]


def test_sync_defers_cross_leg_comment_beyond_posts_cursor(
    config_env, monkeypatch, capsys
):
    """Comment quoting a channel post newer than the posts cursor must leave
    discussion_cursor unmoved past that comment and send nothing; once the
    post is mapped, the next run copies it."""
    from tgcli.clone import legs

    monkeypatch.setattr(legs, "WINDOW", 2)
    clone_state = seed_comments_clone(cursor=1, discussion_cursor=1)

    class FloodBeforeParent(CloneCommentsClient):
        async def __call__(self, request):
            peer = getattr(request, "peer", None) or getattr(request, "to_peer", None)
            if (
                peer is self.destination
                and isinstance(request, functions.messages.ForwardMessagesRequest)
                and list(request.id) == [5]
            ):
                self.requests.append(request)
                raise telethon_errors.FloodWaitError(request=request, capture=61)
            return await super().__call__(request)

    client = FloodBeforeParent(
        [message(2), message(3), message(5, message="parent post")],
        [
            anchor(10, 2),
            message(
                12,
                message="waiting",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=5,
                    reply_to_peer_id=types.PeerChannel(123),
                ),
            ),
        ],
    )
    client.anchor_ids = {2: 500, 3: 600, 5: 700}
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 5
    capsys.readouterr()
    assert group_sends(client) == []
    mid = state.load(clone_state.clone_id)
    assert mid is not None
    assert mid.discussion_cursor == 10
    assert mid.discussion_dest_for(12) is None
    assert mid.cursor == 3
    assert mid.dest_for(5) is None

    mid.retry_not_before = None
    state.save(mid)

    client2 = CloneCommentsClient(
        [message(5, message="parent post")],
        [
            anchor(10, 2),
            message(
                12,
                message="waiting",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=5,
                    reply_to_peer_id=types.PeerChannel(123),
                ),
            ),
        ],
    )
    client2.destination_last_id = max(mid.max_destination_id() or 0, 1)
    client2.group_last_id = max(mid.max_discussion_destination_id() or 0, 1)
    client2.anchor_ids = {5: 700}
    make_session_fake(monkeypatch, client2)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] >= 2
    assert group_sends(client2)
    done = state.load(clone_state.clone_id)
    assert done is not None
    assert done.dest_for(5) is not None
    assert done.discussion_dest_for(12) is not None
    assert done.discussion_cursor >= 12


def test_sync_points_channel_post_at_comment_copied_by_an_earlier_run(
    config_env, monkeypatch, capsys
):
    """On a later run the posts window runs before the comments leg: the
    destination group comes from clone state, so the reply still names the
    group instead of flattening for good or pointing at a channel message
    that merely shares the group comment's id."""
    clone_state = seed_comments_clone(discussion_cursor=12)
    clone_state.record_mapping(2, 2)
    clone_state.record_discussion_mapping(12, 3)
    clone_state.cursor = 2
    state.save(clone_state)

    client = GroupInputClient(
        [
            message(2),
            message(
                4,
                message="answer",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=12, reply_to_peer_id=types.PeerChannel(55)
                ),
            ),
        ],
        [anchor(10, 2), message(12)],
    )
    client.destination_last_id = 2
    client.group_last_id = 3
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 1
    assert sync["reply_flattened"] == 0
    [post] = [
        item
        for item in client.requests
        if getattr(item, "peer", None) is client.destination
        or getattr(item, "to_peer", None) is client.destination
    ]
    assert isinstance(post, functions.messages.SendMessageRequest)
    assert (
        post.reply_to.to_dict()
        == types.InputReplyToMessage(
            reply_to_msg_id=3,
            reply_to_peer_id=types.InputPeerChannel(channel_id=888, access_hash=1),
        ).to_dict()
    )


def test_sync_limit_spends_phase_one_first(config_env, monkeypatch, run_json):
    """--limit 1 with pending posts and comments: only a post batch is
    copied, more is True, discussion_cursor unchanged.

    Under the interleave the shared budget still ends the run when posts exhaust
    it inside a window (limit < WINDOW); comments are not entered.
    """
    clone_state = seed_comments_clone()
    client = CloneCommentsClient(
        [message(2), message(3)],
        [
            anchor(10, 2),
            message(
                12,
                message="nice",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
            ),
        ],
    )
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)

    result = run_json(["clone", "sync", "@source", "--limit", "1", "--json"])
    assert result["remaining"] is True
    sync = result["sync"]
    assert sync["copied"] == 1
    assert sync["more"] is True
    assert sync["discussion_cursor"] == 0
    assert sync["skipped_autoforward"] == 0
    assert group_sends(client) == []
    assert forwarded_ids(client.requests) == [2]
    assert client.iter_messages_calls == [("posts", 0)]
    assert state.load(clone_state.clone_id).discussion_cursor == 0


def test_sync_limit_smaller_than_window_saves_both_cursors(
    config_env, monkeypatch, capsys
):
    """--limit smaller than one window still terminates and saves both
    cursors after a posts+comments window that fits under the budget."""
    from tgcli.clone import legs

    monkeypatch.setattr(legs, "WINDOW", 50)
    clone_state = seed_comments_clone()
    client = CloneCommentsClient(
        [message(2), message(3)],
        [
            anchor(10, 2),
            message(
                12,
                message="on 2",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
            ),
            anchor(13, 3),
        ],
    )
    client.anchor_ids = {2: 500, 3: 600}
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--limit", "3", "--json"]) == 0
    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 3
    assert sync["more"] is True
    saved = state.load(clone_state.clone_id)
    assert saved is not None
    assert saved.cursor == 3
    assert saved.discussion_cursor >= 12
    assert saved.dest_for(2) is not None
    assert saved.discussion_dest_for(12) is not None


def test_sync_warns_when_a_run_leaves_comments_unstarted(
    config_env, monkeypatch, capsys
):
    """Posts copied, comments never reached: the destination group holds only
    Telegram's anchors and reads as a duplicate of the channel. Say so."""
    seed_comments_clone()
    client = CloneCommentsClient(
        [message(2), message(3)],
        [
            anchor(10, 2),
            message(
                12,
                message="nice",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
            ),
        ],
    )
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--limit", "1", "--json"]) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out)["sync"]["discussion_cursor"] == 0
    assert "warning: clone comments not started" in captured.err


def test_sync_warns_on_resume_while_comments_are_still_unstarted(
    config_env, monkeypatch, capsys
):
    """The misleading state outlives the run that created it: a clone resumed
    after any interruption warns before it does more work, exactly once."""
    clone_state = seed_comments_clone()
    clone_state.record_mapping(2, 2)
    clone_state.cursor = 2
    state.save(clone_state)
    client = CloneCommentsClient([message(2)], [anchor(10, 2)])
    client.destination_last_id = 2
    client.anchor_ids = {2: 2}
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--limit", "1", "--json"]) == 0

    assert capsys.readouterr().err.count("warning: clone comments not started") == 1


def test_sync_stays_quiet_once_the_comments_leg_has_progressed(
    config_env, monkeypatch, capsys
):
    """A discussion cursor past zero means the group is no longer a bare
    anchor list — nothing to warn about."""
    clone_state = seed_comments_clone(discussion_cursor=12)
    clone_state.record_mapping(2, 2)
    clone_state.record_discussion_mapping(12, 3)
    clone_state.cursor = 2
    state.save(clone_state)
    client = CloneCommentsClient([message(2)], [anchor(10, 2), message(12)])
    client.destination_last_id = 2
    client.group_last_id = 3
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "warning: clone comments not started" not in capsys.readouterr().err


def test_sync_copies_remaining_posts_alone_after_comments_degrade_mid_run(
    config_env, monkeypatch, capsys
):
    """A group that turns private in window 1 degrades comments.
    The interleave loop used to call the comments leg again in window 2: it
    re-read the group from cursor 0 into a clone marked "unavailable", and
    that state no longer loaded."""
    from tgcli.clone import legs

    monkeypatch.setattr(legs, "WINDOW", 1)
    clone_state = seed_comments_clone()

    class TurnsPrivateOnce(CloneCommentsClient):
        refused = False

        async def iter_messages(
            self, entity, *, min_id=0, reverse=False, wait_time=None
        ):
            if entity is self.source_group and not self.refused:
                self.refused = True
                self.iter_messages_calls.append(("group", min_id))
                raise telethon_errors.ChannelPrivateError(request=None)
            async for item in super().iter_messages(
                entity, min_id=min_id, reverse=reverse
            ):
                yield item

    client = TurnsPrivateOnce(
        [message(2), message(3), message(4)], [anchor(10, 2), message(12)]
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 3
    assert [call for call in client.iter_messages_calls if call[0] == "group"] == [
        ("group", 0)
    ]
    assert forwarded_ids(client.requests) == [2, 3, 4]
    assert group_sends(client) == []
    saved = state.load(clone_state.clone_id)
    assert saved is not None
    assert saved.comments == "unavailable"
    assert [saved.dest_for(post) is not None for post in (2, 3, 4)] == [True] * 3


def _title_change(message_id, *, chat):
    return message(
        message_id, chat=chat, action=types.MessageActionChatEditTitle(title="t")
    )


def test_sync_counts_discussion_service_messages_and_moves_the_cursor(
    config_env, monkeypatch, capsys
):
    """A service message in the group is skipped, counted and passed by the
    discussion cursor; the comment after it is still copied."""
    clone_state = seed_comments_clone()
    client = CloneCommentsClient(
        [message(2)],
        [anchor(10, 2), _title_change(11, chat=55), message(12, message="hi")],
    )
    client.anchor_ids = {2: 500}
    client.group_last_id = 500
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["skipped_service"] == 1
    assert sync["skipped_autoforward"] == 1
    assert len(group_sends(client)) == 1
    assert state.load(clone_state.clone_id).discussion_cursor == 12


def test_sync_saves_the_discussion_cursor_every_fifty_skips(
    config_env, monkeypatch, capsys
):
    """A long run of service messages saves the discussion cursor every
    fifty skips, so a flood while reading keeps that progress on disk."""
    clone_state = seed_comments_clone()

    class FloodAfterSkips(CloneCommentsClient):
        async def iter_messages(
            self, entity, *, min_id=0, reverse=False, wait_time=None
        ):
            async for item in super().iter_messages(
                entity, min_id=min_id, reverse=reverse, wait_time=wait_time
            ):
                yield item
            if entity is self.source_group:
                raise telethon_errors.FloodWaitError(request=None, capture=61)

    client = FloodAfterSkips(
        [message(2)], [_title_change(item, chat=55) for item in range(11, 62)]
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) != 0

    capsys.readouterr()
    assert state.load(clone_state.clone_id).discussion_cursor == 60


def test_posts_first_spends_budget_on_posts_across_windows(
    config_env, monkeypatch, run_json
):
    clone = seed_comments_clone()
    client = CloneCommentsClient(
        [message(i) for i in range(2, 105)],
        [anchor(10, 2), message(12), message(13)],
    )
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)
    result = run_json(
        ["clone", "sync", "@source", "--posts-first", "--limit", "101", "--json"]
    )
    saved = state.load(clone.clone_id)
    assert result["remaining"]
    assert len(saved.id_map) == 101
    assert saved.discussion_cursor == 0
    assert client.iter_messages_calls == [("posts", 0)]


def test_clone_trace_separates_nested_work_from_wall_time(
    config_env, monkeypatch, run_json, tmp_path
):
    seed_comments_clone()
    client = CloneCommentsClient([message(2)], [anchor(10, 2), message(12)])
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)
    path = tmp_path / "clone.jsonl"
    monkeypatch.setenv("TGCLI_TRACE_FILE", str(path))
    run_json(["clone", "sync", "@source", "--json"])
    record = json.loads(path.read_text())
    assert {"posts", "comments", "persist", "plan", "history"} <= record[
        "clone_ms"
    ].keys()
    assert record["closure_ratio"] < 1.05


def test_posts_first_returns_to_posts_after_required_comment(
    config_env, monkeypatch, run_json
):
    clone = seed_comments_clone()
    client = GroupInputClient(
        [
            message(2),
            message(
                3,
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=12, reply_to_peer_id=types.PeerChannel(55)
                ),
            ),
            message(4),
        ],
        [anchor(10, 2), message(12), message(13), message(14)],
    )
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)
    result = run_json(
        ["clone", "sync", "@source", "--posts-first", "--limit", "3", "--json"]
    )
    saved = state.load(clone.clone_id)
    assert result["sync"]["reply_flattened"] == 0
    assert saved.cursor == 3
    assert saved.discussion_cursor == 12
    assert saved.discussion_dest_for(12) is not None


def test_posts_first_pins_before_comment_backlog(config_env, monkeypatch, run_json):
    seed_comments_clone()
    client = CloneCommentsClient([message(2)], [anchor(10, 2), message(12)])
    client.source_pinned_msg_id = 2
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--posts-first", "--pins", "--json"])
    [pin] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.UpdatePinnedMessageRequest)
    ]
    assert client.requests.index(pin) < client.requests.index(group_sends(client)[0])


def test_posts_first_paces_long_discussion_tail(config_env, monkeypatch, run_json):
    from tgcli import pace

    class Client(CloneCommentsClient):
        pauses = []

        async def get_messages(self, entity, limit=None, ids=None, **kwargs):
            if entity is self.destination_group and limit and limit > 100:
                self.pauses.append(kwargs.get("wait_time"))
            return await super().get_messages(entity, limit=limit, ids=ids)

    seed_comments_clone()
    client = Client([message(2)], [anchor(10, 2)])
    client.group_last_id = 140
    client.anchor_ids = {i: i for i in range(2, 141)}
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--posts-first", "--json"])
    assert client.pauses == [pace.PAGE_WAIT_S]


def test_inaccessible_source_keeps_existing_comment_mappings(
    config_env, monkeypatch, run_json
):
    clone = seed_comments_clone()
    clone.record_discussion_mapping(12, 2)
    clone.discussion_cursor = 12
    state.save(clone)

    class Client(CloneCommentsClient):
        async def get_entity(self, ref):
            if getattr(ref, "channel_id", None) == 55:
                raise telethon_errors.ChannelPrivateError(request=None)
            return await super().get_entity(ref)

    client = Client([message(2)])
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"], code=2)
    saved = state.load(clone.clone_id)
    assert saved.discussion_cursor == 12 and saved.discussion_id_map == {12: 2}


def test_invalid_discussion_lookup_recovers_exact_anchor(
    config_env, monkeypatch, run_json
):
    seed_comments_clone()

    class Client(CloneCommentsClient):
        async def __call__(self, request):
            if isinstance(request, functions.messages.GetDiscussionMessageRequest):
                raise telethon_errors.MsgIdInvalidError(request)
            return await super().__call__(request)

        async def iter_messages(self, entity, **kwargs):
            if entity is self.destination_group:
                assert kwargs["wait_time"] > 0
                yield anchor(498, 2, source_channel_id=444, chat=888)
                yield anchor(499, 3, source_channel_id=999, chat=888)
                yield anchor(500, 2, source_channel_id=999, chat=888)
                return
            async for item in super().iter_messages(entity, **kwargs):
                yield item

    client = Client(
        [message(2)],
        [
            anchor(10, 2),
            message(12, reply_to=types.MessageReplyHeader(reply_to_msg_id=10)),
        ],
    )
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"])
    [send] = group_sends(client)
    assert send.reply_to.reply_to_msg_id == 500


@pytest.mark.parametrize("cursor", [0, 1])
def test_initial_unlimited_sync_prioritizes_posts(
    config_env, monkeypatch, run_json, cursor
):
    seed_comments_clone(cursor=cursor)
    client = CloneCommentsClient(
        [message(i) for i in range(2, 105)],
        [anchor(10, 2), message(12)],
    )
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)
    result = run_json(["clone", "sync", "@source", "--json"])
    assert not result["remaining"]
    assert [x for x in client.iter_messages_calls if x[0] == "posts"] == [
        ("posts", cursor)
    ]
