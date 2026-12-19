"""CLI verify tests for forum topics, pins (posts/anchors), and discussion profiles."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex import pace
from telex.clone import state
from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneCommentsClient,
    CloneForumClient,
    CloneSyncClient,
    anchor,
    channel,
    legacy_group,
    message,
    seed_clone,
    seed_comments_clone,
)

MUTATING_REQUESTS = (
    functions.messages.CreateForumTopicRequest,
    functions.messages.EditForumTopicRequest,
    functions.messages.UpdatePinnedForumTopicRequest,
    functions.messages.ReorderPinnedForumTopicsRequest,
    functions.messages.UpdatePinnedMessageRequest,
    functions.messages.EditChatAboutRequest,
    functions.channels.EditTitleRequest,
    functions.channels.EditPhotoRequest,
    functions.channels.ToggleForumRequest,
    functions.channels.ToggleViewForumAsMessagesRequest,
    functions.channels.SetDiscussionGroupRequest,
    functions.channels.UpdateColorRequest,
)


def _topic(
    topic_id: int,
    title: str = "Topic",
    *,
    pinned: bool = False,
    closed: bool = False,
    hidden: bool = False,
    title_missing: bool = False,
    icon_color: int = 0,
    icon_emoji_id: int | None = None,
    top_message: int | None = None,
    date: datetime | None = None,
) -> types.ForumTopic:
    return types.ForumTopic(
        id=topic_id,
        date=date or datetime(2026, 1, 1, tzinfo=UTC),
        peer=types.PeerChannel(channel_id=123),
        title=title,
        icon_color=icon_color,
        icon_emoji_id=icon_emoji_id,
        top_message=topic_id if top_message is None else top_message,
        read_inbox_max_id=0,
        read_outbox_max_id=0,
        unread_count=0,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        from_id=types.PeerUser(user_id=42),
        notify_settings=types.PeerNotifySettings(),
        closed=closed,
        pinned=pinned,
        hidden=hidden,
        title_missing=title_missing,
    )


class _ForumVerifyClient(CloneForumClient):
    """Read-only forum verify fake with paginated topic listing and full-chat hooks."""

    def __init__(
        self,
        source_msgs=(),
        dest_msgs=(),
        *,
        source_topics=(),
        dest_topics=(),
        source_full: dict[str, Any] | None = None,
        dest_full: dict[str, Any] | None = None,
        fail_on=None,
    ):
        super().__init__(source_msgs)
        self.dest_msgs = list(dest_msgs)
        self.destination.title = "[Clone] Forum chat"
        self.source_topics = list(source_topics)
        self.dest_topics = list(dest_topics)
        self.source_full = dict(source_full or {})
        self.dest_full = dict(dest_full or {})
        self.fail_on = fail_on

    async def iter_messages(
        self,
        entity,
        *,
        min_id=0,
        limit=None,
        reverse=False,
        wait_time=None,
        filter=None,
    ):
        pool = self.messages if entity is self.source else self.dest_msgs
        ordered = sorted(pool, key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            ordered = ordered[:limit]
        for item in ordered:
            yield item

    def _ordered_topics(self, items: list[Any]) -> list[Any]:
        pinned = [
            t for t in items if not isinstance(t, types.ForumTopicDeleted) and t.pinned
        ]
        rest = [
            t for t in items if isinstance(t, types.ForumTopicDeleted) or not t.pinned
        ]
        return [*pinned, *rest]

    async def __call__(self, request):
        assert not isinstance(request, MUTATING_REQUESTS)
        if self.fail_on is not None:
            self.fail_on(request)
        if isinstance(request, functions.channels.GetFullChannelRequest):
            self.requests.append(request)
            data = (
                self.source_full
                if getattr(request.channel, "id", None) == self.source.id
                else self.dest_full
            )
            payload = {"pinned_msg_id": None}
            payload.update(data)
            return SimpleNamespace(full_chat=SimpleNamespace(**payload))
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            self.requests.append(request)
            items = (
                self.source_topics if request.peer is self.source else self.dest_topics
            )
            ordered = self._ordered_topics(items)
            start = 0
            if request.offset_topic:
                for idx, item in enumerate(ordered):
                    if getattr(item, "id", None) == request.offset_topic:
                        start = idx + 1
                        break
            page = ordered[start : start + request.limit]
            top_msgs = [
                message(item.top_message, date=item.date)
                for item in page
                if not isinstance(item, types.ForumTopicDeleted)
            ]
            return types.messages.ForumTopics(
                count=len(ordered),
                topics=page,
                messages=top_msgs,
                chats=[],
                users=[],
                pts=1,
            )
        return await super().__call__(request)


class _DiscussionVerifyClient(CloneCommentsClient):
    """Read-only comments verify fake with full-chat profile hooks for both peers."""

    def __init__(
        self,
        src_posts,
        dst_posts,
        src_comments,
        dst_comments,
        *,
        src_full: dict[str, Any] | None = None,
        dst_full: dict[str, Any] | None = None,
        src_group_full: dict[str, Any] | None = None,
        dst_group_full: dict[str, Any] | None = None,
    ):
        super().__init__(src_posts, src_comments)
        self.dst_posts = list(dst_posts)
        self.dst_comments = list(dst_comments)
        self.destination.title = "[Clone] Source channel"
        self.destination_group.title = "[Clone] Source chat"
        self.full_by_id = {
            self.source.id: dict(src_full or {}),
            self.destination.id: dict(dst_full or {}),
            self.source_group.id: dict(src_group_full or {}),
            self.destination_group.id: dict(dst_group_full or {}),
        }

    async def iter_messages(
        self,
        entity,
        *,
        min_id=0,
        limit=None,
        reverse=False,
        wait_time=None,
        filter=None,
    ):
        pools = {
            id(self.source): self.messages,
            id(self.destination): self.dst_posts,
            id(self.source_group): self.comments,
            id(self.destination_group): self.dst_comments,
        }
        ordered = sorted(pools[id(entity)], key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            ordered = ordered[:limit]
        for item in ordered:
            yield item

    async def __call__(self, request):
        assert not isinstance(request, MUTATING_REQUESTS)
        if isinstance(request, functions.channels.GetFullChannelRequest):
            self.requests.append(request)
            cid = getattr(request.channel, "id", None)
            payload = {"pinned_msg_id": None}
            payload.update(self.full_by_id.get(cid, {}))
            return SimpleNamespace(full_chat=SimpleNamespace(**payload))
        return await super().__call__(request)


class _SimplePeerVerifyClient(CloneSyncClient):
    """Read-only verify fake supporting basic groups, dialogs, and megagroups."""

    def __init__(self, source_entity, source_msgs, dest_msgs, *, dest_title):
        super().__init__(source_msgs)
        self.source = source_entity
        self.dest_msgs = list(dest_msgs)
        self.destination.title = dest_title

    async def iter_messages(
        self,
        entity,
        *,
        min_id=0,
        limit=None,
        reverse=False,
        wait_time=None,
        filter=None,
    ):
        pool = self.messages if entity is self.source else self.dest_msgs
        ordered = sorted(pool, key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            ordered = ordered[:limit]
        for item in ordered:
            yield item

    async def __call__(self, request):
        assert not isinstance(request, MUTATING_REQUESTS)
        return await super().__call__(request)


def _seed_forum(*, mapped=(), topics_map=(), cursor=0):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    for src_id, dst_id in mapped:
        clone_state.record_mapping(src_id, dst_id)
    for src_tid, dst_tid in topics_map:
        clone_state.record_topic(src_tid, dst_tid)
    clone_state.cursor = cursor
    state.save(clone_state)
    return clone_state


def test_forum_verify_clean_with_manual_pin_and_no_mutations(
    config_env, monkeypatch, run_json
):
    _seed_forum(mapped=((2, 20),), topics_map=((5, 50), (6, 60)), cursor=2)
    src_msgs = [
        message(
            2,
            message="hello",
            pinned=True,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=5, forum_topic=True),
        )
    ]
    dst_msgs = [
        message(
            20,
            chat=999,
            message="Alice: \n\nhello",
            pinned=True,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=50, forum_topic=True),
        )
    ]
    client = _ForumVerifyClient(
        src_msgs,
        dst_msgs,
        source_topics=[
            _topic(5, "News", pinned=True, icon_color=0x6FB9F0, icon_emoji_id=753),
            _topic(1, "General", pinned=True, hidden=True, closed=True),
            _topic(6, "Archive", closed=True, title_missing=True),
            types.ForumTopicDeleted(id=99),
        ],
        dest_topics=[
            _topic(777, "Manual Pin", pinned=True),
            _topic(50, "News", pinned=True, icon_color=0x6FB9F0, icon_emoji_id=753),
            _topic(1, "General", pinned=True, hidden=True, closed=True),
            _topic(60, "Archive", closed=True, title_missing=True),
        ],
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=0)
    assert report["ok"] is True
    assert report["mismatches"] == []
    assert "pinned" not in report["metadata"]["unchecked_fields"]
    assert not any(isinstance(r, MUTATING_REQUESTS) for r in client.requests)


@pytest.mark.parametrize(
    ("src_topics", "dst_topics", "topics_map", "expected_field"),
    [
        (
            [_topic(1, "General"), _topic(5, "Renamed")],
            [_topic(1, "General"), _topic(50, "Old name")],
            ((5, 50),),
            "topic_title",
        ),
        (
            [_topic(1, "Lobby")],
            [_topic(1, "General")],
            (),
            "topic_title",
        ),
        (
            [_topic(1, "General"), _topic(5, "Auto", title_missing=True)],
            [_topic(1, "General"), _topic(50, "Auto", title_missing=False)],
            ((5, 50),),
            "topic_title_missing",
        ),
        (
            [_topic(1, "General"), _topic(5, "Unmapped")],
            [_topic(1, "General")],
            (),
            "topic_missing",
        ),
        (
            [_topic(1, "General"), _topic(5, "Deleted on dest")],
            [_topic(1, "General")],
            ((5, 50),),
            "topic_missing",
        ),
        (
            [_topic(1, "General"), _topic(5, "Pinned", pinned=True)],
            [_topic(1, "General"), _topic(50, "Pinned", pinned=False)],
            ((5, 50),),
            "topic_pinned",
        ),
        (
            [_topic(1, "General"), _topic(5, "Unpinned", pinned=False)],
            [_topic(1, "General"), _topic(50, "Unpinned", pinned=True)],
            ((5, 50),),
            "topic_pinned",
        ),
        (
            [
                _topic(5, "First", pinned=True),
                _topic(6, "Second", pinned=True),
                _topic(1, "General"),
            ],
            [
                _topic(777, "Manual", pinned=True),
                _topic(60, "Second", pinned=True),
                _topic(50, "First", pinned=True),
                _topic(1, "General"),
            ],
            ((5, 50), (6, 60)),
            "topic_pinned_order",
        ),
        (
            [_topic(1, "General"), _topic(5, "Closed", closed=True)],
            [_topic(1, "General"), _topic(50, "Closed", closed=False)],
            ((5, 50),),
            "topic_closed",
        ),
        (
            [_topic(1, "General", hidden=True)],
            [_topic(1, "General", hidden=False)],
            (),
            "topic_hidden",
        ),
        (
            [_topic(1, "General"), _topic(5, "Emoji", icon_color=1, icon_emoji_id=753)],
            [
                _topic(1, "General"),
                _topic(50, "Emoji", icon_color=1, icon_emoji_id=None),
            ],
            ((5, 50),),
            "topic_icon",
        ),
        (
            [_topic(1, "General"), _topic(5, "Color", icon_color=0x6FB9F0)],
            [_topic(1, "General"), _topic(50, "Color", icon_color=0xFFD67E)],
            ((5, 50),),
            "topic_icon",
        ),
    ],
    ids=[
        "title-drift",
        "general-title-drift",
        "title-missing-flag-drift",
        "unmapped-source-topic",
        "mapped-topic-missing-on-dest",
        "topic-pin-lost",
        "topic-pin-spurious",
        "topic-pinned-order-swapped",
        "topic-closed-drift",
        "general-hidden-drift",
        "topic-icon-emoji-drift",
        "topic-icon-color-drift",
    ],
)
def test_forum_verify_catches_topic_metadata_drift_even_with_empty_history(
    config_env,
    monkeypatch,
    run_json,
    src_topics,
    dst_topics,
    topics_map,
    expected_field,
):
    _seed_forum(topics_map=topics_map, cursor=0)
    client = _ForumVerifyClient(
        [],
        [],
        source_topics=src_topics,
        dest_topics=dst_topics,
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert report["ok"] is False
    assert expected_field in {
        m["field"] for m in report["mismatches"] if m["leg"] == "topics"
    }


def test_forum_verify_catches_forum_layout_settings_drift(
    config_env, monkeypatch, run_json
):
    _seed_forum()
    client = _ForumVerifyClient(
        [],
        [],
        source_topics=[_topic(1, "General")],
        dest_topics=[_topic(1, "General")],
        source_full={"view_forum_as_messages": True},
        dest_full={"view_forum_as_messages": False},
    )
    client.source.forum_tabs = True
    client.source.forum_sidebar = True
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert {"forum_tabs", "forum_sidebar", "view_forum_as_messages"} <= {
        m["field"] for m in report["mismatches"] if m["leg"] == "channel"
    }


def test_forum_verify_paginates_topics_with_pace(
    config_env, monkeypatch, run_json, pace_clock
):
    pairs = tuple((tid, 1000 + tid) for tid in range(2, 110))
    _seed_forum(topics_map=pairs, cursor=110)
    src_topics = [_topic(1, "General")] + [
        _topic(tid, f"T{tid}", closed=(tid == 109)) for tid in range(2, 110)
    ]
    dst_topics = [_topic(1, "General")] + [
        _topic(1000 + tid, f"T{tid}", closed=False) for tid in range(2, 110)
    ]
    client = _ForumVerifyClient(
        [], [], source_topics=src_topics, dest_topics=dst_topics
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    list_reqs = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.GetForumTopicsRequest)
    ]
    assert len(list_reqs) == 4
    assert any(r.offset_topic > 0 for r in list_reqs)
    assert pace_clock.sleeps
    assert any(
        m["field"] == "topic_closed" and m["source_topic_id"] == 109
        for m in report["mismatches"]
    )


def test_forum_verify_no_false_match_when_pace_exhausts_mid_paging(
    config_env, monkeypatch, run_json
):
    pairs = tuple((tid, 1000 + tid) for tid in range(2, 110))
    _seed_forum(topics_map=pairs, cursor=110)
    src_topics = [_topic(1, "General")] + [
        _topic(tid, f"T{tid}") for tid in range(2, 110)
    ]
    dst_topics = [_topic(1, "General")] + [
        _topic(1000 + tid, f"T{tid}") for tid in range(2, 110)
    ]
    calls = 0

    def exhaust_after_first_page():
        return 0.0 if calls >= 1 else 60.0

    def count_page(request):
        nonlocal calls
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            calls += 1

    monkeypatch.setattr(pace, "remaining", exhaust_after_first_page)
    client = _ForumVerifyClient(
        [], [], source_topics=src_topics, dest_topics=dst_topics, fail_on=count_page
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert report["ok"] is False
    assert {
        "leg": "topics",
        "field": "topics",
        "side": "source",
        "reason": "pace_exhausted",
    } in report["mismatches"]


@pytest.mark.parametrize(
    ("side", "exc_cls"),
    [
        ("source", telethon_errors.ChatAdminRequiredError),
        ("destination", telethon_errors.ChannelPrivateError),
    ],
    ids=["source-refusal", "dest-refusal"],
)
def test_forum_verify_no_false_match_on_topic_rpc_refusal(
    config_env, monkeypatch, run_json, side, exc_cls
):
    _seed_forum(topics_map=((5, 50),), cursor=5)

    def fail_topics(request):
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            is_src = request.peer is client.source
            if (side == "source" and is_src) or (side == "destination" and not is_src):
                raise exc_cls(request=request)

    client = _ForumVerifyClient(
        [],
        [],
        source_topics=[_topic(1, "General"), _topic(5, "News")],
        dest_topics=[_topic(1, "General"), _topic(50, "News")],
        fail_on=fail_topics,
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert report["ok"] is False
    assert {
        "leg": "topics",
        "field": "topics",
        "side": side,
        "reason": exc_cls.__name__,
    } in report["mismatches"]


@pytest.mark.parametrize(
    ("src_topics", "dst_topics", "expected_side"),
    [
        ([], [_topic(1, "General")], "source"),
        ([_topic(1, "General")], [], "destination"),
        ([], [], "source"),
    ],
    ids=["empty-source-topics", "empty-dest-topics", "both-empty-topics"],
)
def test_forum_verify_no_false_match_on_empty_topic_lists(
    config_env, monkeypatch, run_json, src_topics, dst_topics, expected_side
):
    _seed_forum()
    client = _ForumVerifyClient(
        [], [], source_topics=src_topics, dest_topics=dst_topics
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert report["ok"] is False
    assert {
        "leg": "topics",
        "field": "topics",
        "side": expected_side,
        "reason": "empty",
    } in report["mismatches"]


def test_forum_verify_no_false_match_when_pace_exhausted(
    config_env, monkeypatch, run_json
):
    _seed_forum()
    client = _ForumVerifyClient(
        [],
        [],
        source_topics=[_topic(1, "General")],
        dest_topics=[_topic(1, "General")],
    )
    monkeypatch.setattr(pace, "remaining", lambda: 0.0)
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert report["ok"] is False
    assert {
        "leg": "topics",
        "field": "topics",
        "side": "source",
        "reason": "pace_exhausted",
    } in report["mismatches"]
    assert not any(
        isinstance(r, functions.messages.GetForumTopicsRequest) for r in client.requests
    )


@pytest.mark.parametrize(
    "flood_cls",
    [telethon_errors.FloodWaitError, telethon_errors.FloodPremiumWaitError],
)
def test_forum_verify_propagates_flood_errors(
    config_env, monkeypatch, run_json, flood_cls
):
    _seed_forum()

    def raise_flood(request):
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            raise flood_cls(request=request, capture=30)

    client = _ForumVerifyClient([], [], fail_on=raise_flood)
    make_session_fake(monkeypatch, client)

    run_json(["clone", "verify", "@source", "--json"], code=5)


@pytest.mark.parametrize(
    ("kind", "source_factory", "dest_title"),
    [
        ("forum", None, "[Clone] Forum chat"),
        (
            "megagroup",
            lambda: channel(123, "Mega", broadcast=False, megagroup=True),
            "[Clone] Mega",
        ),
        ("basic", legacy_group, "[Clone] Legacy group"),
        (
            "dialog",
            lambda: types.User(id=123, access_hash=5, first_name="Alex"),
            "[Clone] Alex",
        ),
    ],
    ids=["forum", "megagroup", "basic", "dialog"],
)
def test_posts_pin_drift_reported_as_mismatch_not_unchecked_field(
    config_env, monkeypatch, run_json, kind, source_factory, dest_title
):
    clone_state = seed_clone(kind=kind, title="Source")
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    state.save(clone_state)

    src_msg = message(2, message="pinned post", pinned=True)
    dst_msg = message(20, chat=999, message="Alice: \n\npinned post", pinned=False)
    if kind == "forum":
        client = _ForumVerifyClient(
            [src_msg],
            [dst_msg],
            source_topics=[_topic(1, "General")],
            dest_topics=[_topic(1, "General")],
        )
    else:
        client = _SimplePeerVerifyClient(
            source_factory(), [src_msg], [dst_msg], dest_title=dest_title
        )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert any(
        m["leg"] == "posts" and m["field"] == "pinned" and m["source_id"] == 2
        for m in report["mismatches"]
    )
    assert "pinned" not in report["metadata"]["unchecked_fields"]


def test_posts_top_pin_caught_from_full_chat_when_history_empty(
    config_env, monkeypatch, run_json
):
    _seed_forum(mapped=((2, 20),), cursor=2)
    client = _ForumVerifyClient(
        [],
        [],
        source_topics=[_topic(1, "General")],
        dest_topics=[_topic(1, "General")],
        source_full={"pinned_msg_id": 2},
        dest_full={"pinned_msg_id": None},
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert any(
        m["leg"] == "posts"
        and m["field"] == "pinned"
        and m["source_id"] == 2
        and m["dest_id"] == 20
        for m in report["mismatches"]
    )


@pytest.mark.parametrize(
    (
        "src_comments",
        "dst_comments",
        "comment_map",
        "anchor_map",
        "src_group_full",
        "dst_group_full",
        "code",
        "expected_src_id",
        "expected_dst_id",
    ),
    [
        (
            [
                anchor(10, 2, source_channel_id=123, chat=55),
                message(11, chat=55, message="comment", pinned=True),
            ],
            [
                anchor(100, 20, source_channel_id=999, chat=888),
                message(110, chat=888, message="Alice: \n\ncomment", pinned=True),
            ],
            ((11, 110),),
            (),
            {},
            {},
            0,
            None,
            None,
        ),
        (
            [
                anchor(10, 2, source_channel_id=123, chat=55),
                message(11, chat=55, message="comment", pinned=True),
            ],
            [
                anchor(100, 20, source_channel_id=999, chat=888),
                message(110, chat=888, message="Alice: \n\ncomment", pinned=False),
            ],
            ((11, 110),),
            (),
            {},
            {},
            2,
            11,
            110,
        ),
        (
            [
                message(
                    10,
                    chat=55,
                    message="post 2",
                    pinned=True,
                    fwd_from=types.MessageFwdHeader(
                        date=None,
                        channel_post=2,
                        saved_from_peer=types.PeerChannel(channel_id=123),
                        saved_from_msg_id=2,
                    ),
                )
            ],
            [anchor(100, 20, source_channel_id=999, chat=888)],
            (),
            (),
            {},
            {},
            2,
            10,
            100,
        ),
        (
            [anchor(10, 2, source_channel_id=123, chat=55)],
            [
                message(
                    100,
                    chat=888,
                    message="post 20",
                    pinned=True,
                    fwd_from=types.MessageFwdHeader(
                        date=None,
                        channel_post=20,
                        saved_from_peer=types.PeerChannel(channel_id=999),
                        saved_from_msg_id=20,
                    ),
                )
            ],
            (),
            (),
            {},
            {},
            2,
            10,
            100,
        ),
        (
            [
                message(
                    10,
                    chat=55,
                    message="post 2",
                    pinned=True,
                    fwd_from=types.MessageFwdHeader(
                        date=None,
                        channel_post=2,
                        saved_from_peer=types.PeerChannel(channel_id=123),
                        saved_from_msg_id=2,
                    ),
                )
            ],
            [],
            (),
            (),
            {},
            {},
            2,
            10,
            None,
        ),
        (
            [],
            [],
            (),
            ((10, 100),),
            {"pinned_msg_id": 10},
            {"pinned_msg_id": None},
            2,
            10,
            100,
        ),
    ],
    ids=[
        "comment-pin-ok",
        "comment-pin-lost",
        "anchor-pin-lost",
        "anchor-pin-spurious",
        "anchor-pin-missing-dest-anchor",
        "anchor-top-pin-empty-history",
    ],
)
def test_discussion_pin_drift_covers_comments_and_anchors(
    config_env,
    monkeypatch,
    run_json,
    src_comments,
    dst_comments,
    comment_map,
    anchor_map,
    src_group_full,
    dst_group_full,
    code,
    expected_src_id,
    expected_dst_id,
):
    clone_state = seed_comments_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    for src_id, dst_id in comment_map:
        clone_state.record_discussion_mapping(src_id, dst_id)
    for src_a, dst_a in anchor_map:
        clone_state.record_anchor(src_a, dst_a)
    clone_state.discussion_cursor = max((m.id for m in src_comments), default=0)
    state.save(clone_state)

    client = _DiscussionVerifyClient(
        [message(2, message="post")],
        [message(20, chat=999, message="post")],
        src_comments,
        dst_comments,
        src_group_full=src_group_full,
        dst_group_full=dst_group_full,
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "verify", "@source", "--json"], code=code)
    assert "pinned" not in report["metadata"]["unchecked_fields"]
    if code == 0:
        assert report["ok"] is True
    else:
        assert any(
            m["leg"] == "discussion"
            and m["field"] == "pinned"
            and m["source_id"] == expected_src_id
            and m["dest_id"] == expected_dst_id
            for m in report["mismatches"]
        )


def test_discussion_profile_drift_and_clean_match(config_env, monkeypatch, run_json):
    clone_state = seed_comments_clone()
    clone_state.record_avatar(55, 501)
    state.save(clone_state)

    clean = _DiscussionVerifyClient(
        [],
        [],
        [],
        [],
        src_full={"linked_chat_id": 55, "about": ""},
        dst_full={"linked_chat_id": 888, "about": None},
        src_group_full={
            "about": "Rules",
            "linked_chat_id": 123,
            "hidden_prehistory": False,
            "stickerset": SimpleNamespace(id=77),
            "theme_emoticon": "",
        },
        dst_group_full={
            "about": "Rules",
            "linked_chat_id": 999,
            "hidden_prehistory": False,
            "stickerset": SimpleNamespace(id=77),
            "theme_emoticon": None,
        },
    )
    clean.source_group.photo = types.ChatPhoto(501, 2)
    clean.destination_group.photo = types.ChatPhoto(901, 2)
    make_session_fake(monkeypatch, clean)

    ok_report = run_json(["clone", "verify", "@source", "--json"], code=0)
    assert ok_report["ok"] is True

    drifted = _DiscussionVerifyClient(
        [],
        [],
        [],
        [],
        src_full={"linked_chat_id": 55},
        dst_full={"linked_chat_id": 777},
        src_group_full={
            "about": "Updated rules",
            "linked_chat_id": 123,
            "hidden_prehistory": False,
            "stickerset": SimpleNamespace(id=77),
            "slowmode_seconds": 30,
        },
        dst_group_full={
            "about": "Old rules",
            "linked_chat_id": 444,
            "hidden_prehistory": True,
            "stickerset": SimpleNamespace(id=88),
            "slowmode_seconds": 0,
        },
    )
    drifted.destination_group.title = "Wrong discussion title"
    drifted.source_group.photo = types.ChatPhoto(602, 2, has_video=True)
    drifted.destination_group.photo = types.ChatPhoto(901, 2, has_video=False)
    drifted.source_group.color = types.PeerColor(3)
    make_session_fake(monkeypatch, drifted)

    bad_report = run_json(["clone", "verify", "@source", "--json"], code=2)
    disc_fields = {
        m["field"] for m in bad_report["mismatches"] if m["leg"] == "discussion"
    }
    assert {
        "title",
        "about",
        "photo",
        "video_avatar",
        "color",
        "stickerset",
        "slowmode_seconds",
        "hidden_prehistory",
        "linked_chat_id",
    } <= disc_fields
    assert {"leg": "channel", "field": "linked_chat_id"} in bad_report["mismatches"]


def test_repeated_topic_page_is_incomplete(
    config_env, monkeypatch, run_json, pace_clock
):
    _seed_forum(topics_map=tuple((i, i) for i in range(2, 102)), cursor=102)

    class Repeated(_ForumVerifyClient):
        async def __call__(self, request):
            if isinstance(request, functions.messages.GetForumTopicsRequest):
                request.offset_topic = 0
            return await super().__call__(request)

    topics = [_topic(i, str(i)) for i in range(1, 102)]
    client = Repeated(source_topics=topics, dest_topics=topics)
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert any(
        row.get("reason") == "incomplete_pagination" for row in report["mismatches"]
    )
