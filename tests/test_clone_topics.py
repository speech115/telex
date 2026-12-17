"""Forum topic metadata fidelity: title_missing, closed, hidden, and pinned order."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import CloneForumClient, message, seed_clone
from tgcli import pace, safety
from tgcli.cli import main
from tgcli.clone import state, topics


def _forum_topic(
    topic_id: int,
    title: str = "Topic",
    *,
    pinned: bool = False,
    closed: bool = False,
    hidden: bool = False,
    title_missing: bool = False,
    top_message: int | None = None,
    date: datetime | None = None,
):
    return types.ForumTopic(
        id=topic_id,
        date=date or datetime(2026, 1, 1, tzinfo=UTC),
        peer=types.PeerChannel(channel_id=123),
        title=title,
        icon_color=0,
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


class _TopicStateForumClient(CloneForumClient):
    """Stateful fake serving GetForumTopicsRequest, topic pins, reorder, and edits."""

    def __init__(
        self,
        messages=(),
        *,
        source_topics=(),
        dest_topics=(),
        max_dest_pins: int | None = None,
        fail_on=None,
    ):
        super().__init__(messages)
        self.source_topics = list(source_topics)
        self.dest_topics = list(dest_topics)
        self.max_dest_pins = max_dest_pins
        self.fail_on = fail_on

    def _topics_for(self, peer) -> list[Any]:
        return self.source_topics if peer is self.source else self.dest_topics

    def _ordered_topics(self, items: list[Any]) -> list[Any]:
        pinned = [
            t for t in items if not isinstance(t, types.ForumTopicDeleted) and t.pinned
        ]
        rest = [
            t for t in items if isinstance(t, types.ForumTopicDeleted) or not t.pinned
        ]
        return [*pinned, *rest]

    async def __call__(self, request):
        if self.fail_on is not None:
            self.fail_on(request)
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            self.requests.append(request)
            ordered = self._ordered_topics(self._topics_for(request.peer))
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
        if isinstance(request, functions.messages.UpdatePinnedForumTopicRequest):
            self.requests.append(request)
            pinned_now = [
                t
                for t in self.dest_topics
                if not isinstance(t, types.ForumTopicDeleted) and t.pinned
            ]
            target = next(
                (
                    t
                    for t in self.dest_topics
                    if getattr(t, "id", None) == request.topic_id
                ),
                None,
            )
            assert target is not None
            if request.pinned and not target.pinned:
                if (
                    self.max_dest_pins is not None
                    and len(pinned_now) >= self.max_dest_pins
                ):
                    raise telethon_errors.PinnedDialogsTooMuchError(request=request)
                target.pinned = True
                self.dest_topics.remove(target)
                self.dest_topics.insert(0, target)
            elif not request.pinned:
                target.pinned = False
            return SimpleNamespace(updates=[])
        if isinstance(request, functions.messages.ReorderPinnedForumTopicsRequest):
            self.requests.append(request)
            by_id = {
                t.id: t
                for t in self.dest_topics
                if not isinstance(t, types.ForumTopicDeleted)
            }
            pinned_ids = [
                t.id
                for t in self.dest_topics
                if not isinstance(t, types.ForumTopicDeleted) and t.pinned
            ]
            if request.force:
                for tid in pinned_ids:
                    if tid not in request.order:
                        by_id[tid].pinned = False
                new_pinned = [by_id[tid] for tid in request.order if tid in by_id]
                for item in new_pinned:
                    item.pinned = True
            else:
                new_pinned = [by_id[tid] for tid in request.order if tid in pinned_ids]
                seen = {t.id for t in new_pinned}
                new_pinned.extend(by_id[tid] for tid in pinned_ids if tid not in seen)
            unpinned = [
                t
                for t in self.dest_topics
                if isinstance(t, types.ForumTopicDeleted) or not t.pinned
            ]
            self.dest_topics = [*new_pinned, *unpinned]
            return SimpleNamespace(updates=[])
        if isinstance(request, functions.messages.EditForumTopicRequest):
            self.requests.append(request)
            target = next(
                (
                    t
                    for t in self.dest_topics
                    if getattr(t, "id", None) == request.topic_id
                ),
                None,
            )
            if target is not None:
                if request.title is not None:
                    target.title = request.title
                if request.closed is not None:
                    target.closed = request.closed
                if request.hidden is not None:
                    target.hidden = request.hidden
            return SimpleNamespace(updates=[])
        return await super().__call__(request)


def _topic_audits() -> list[dict]:
    path = safety.audit_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize(
    ("title", "refuse_icon"),
    [("Auto", False), ("", False), ("Auto", True)],
)
def test_cli_lazy_topic_recovery_forwards_title_missing(
    title, refuse_icon, config_env, monkeypatch, capsys
):
    seed_clone(kind="forum", title="Forum chat")

    class Client(CloneForumClient):
        async def __call__(self, request):
            if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
                self.requests.append(request)
                return SimpleNamespace(
                    topics=[
                        SimpleNamespace(
                            id=2,
                            title=title,
                            icon_color=0x6FB9F0,
                            icon_emoji_id=753 if refuse_icon else None,
                            title_missing=True,
                        )
                    ]
                )
            if (
                refuse_icon
                and isinstance(request, functions.messages.CreateForumTopicRequest)
                and request.icon_emoji_id is not None
            ):
                self.requests.append(request)
                raise telethon_errors.PremiumAccountRequiredError(request=request)
            return await super().__call__(request)

    client = Client(
        [
            message(
                5,
                reply_to=types.MessageReplyHeader(reply_to_msg_id=2, forum_topic=True),
            )
        ]
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    captured = capsys.readouterr()
    sync = json.loads(captured.out)["sync"]
    assert sync["topics_created"] == 1
    created = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.CreateForumTopicRequest)
    ]
    assert created[-1].title == title
    assert created[-1].title_missing is True
    assert not any(
        isinstance(req, functions.messages.GetForumTopicsRequest)
        for req in client.requests
    )


def test_cli_general_topic_edit_mirrors_hidden_and_closed(
    config_env, monkeypatch, capsys
):
    seed_clone(kind="forum", title="Forum chat")
    client = _TopicStateForumClient(
        [
            message(
                3,
                message=None,
                action=types.MessageActionTopicEdit(hidden=True, closed=True),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=1, forum_topic=True),
            )
        ],
        dest_topics=[_forum_topic(1, "General")],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["topics_edited"] == 1
    edits = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.EditForumTopicRequest)
    ]
    assert len(edits) == 1
    assert edits[0].topic_id == topics.GENERAL_TOPIC_ID
    assert edits[0].hidden is True
    assert edits[0].closed is True


def test_cli_non_general_hidden_edit_warns_and_preserves_other_fields(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    clone_state.cursor = 2
    state.save(clone_state)
    client = _TopicStateForumClient(
        [
            message(
                3,
                message=None,
                action=types.MessageActionTopicEdit(hidden=True),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=2, forum_topic=True),
            ),
            message(
                4,
                message=None,
                action=types.MessageActionTopicEdit(hidden=True, closed=True),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=2, forum_topic=True),
            ),
        ],
        dest_topics=[_forum_topic(1, "General"), _forum_topic(20, "News")],
    )
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    captured = capsys.readouterr()
    sync = json.loads(captured.out)["sync"]
    assert sync["topics_edited"] == 1
    assert "warning:" in captured.err and "General" in captured.err
    edits = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.EditForumTopicRequest)
    ]
    assert len(edits) == 1
    assert edits[0].topic_id == 20
    assert edits[0].hidden is None
    assert edits[0].closed is True


def test_cli_topic_not_modified_is_treated_as_noop(config_env, monkeypatch, capsys):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    clone_state.cursor = 2
    state.save(clone_state)

    def raise_not_modified(request):
        if isinstance(request, functions.messages.EditForumTopicRequest):
            raise telethon_errors.BadRequestError(
                request=request, message="TOPIC_NOT_MODIFIED"
            )

    client = _TopicStateForumClient(
        [
            message(
                3,
                message=None,
                action=types.MessageActionTopicEdit(closed=True),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=2, forum_topic=True),
            )
        ],
        fail_on=raise_not_modified,
    )
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["topics_edited"] == 0


@pytest.mark.asyncio
async def test_sync_topic_states_mirrors_pins_order_closed_hidden_and_is_idempotent(
    config_env, capsys
):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    clone_state.record_topic(3, 30)
    clone_state.record_topic(4, 40)
    state.save(clone_state)

    client = _TopicStateForumClient(
        source_topics=[
            _forum_topic(3, "Pinned 1", pinned=True),
            _forum_topic(1, "General", pinned=True, hidden=True),
            _forum_topic(2, "Pinned 3", pinned=True, closed=True),
            _forum_topic(4, "Reopened", closed=False),
            _forum_topic(9, "Unmapped", pinned=True, closed=True),
            types.ForumTopicDeleted(id=99),
        ],
        dest_topics=[
            _forum_topic(777, "Manual Pin", pinned=True),
            _forum_topic(20, "Pinned 3", pinned=True, closed=False),
            _forum_topic(1, "General", pinned=False, hidden=False),
            _forum_topic(30, "Pinned 1", pinned=False),
            _forum_topic(40, "Reopened", closed=True),
        ],
    )
    counters = {"topics_edited": 0}

    first = await topics.sync_topic_states(
        client,
        client.source,
        client.destination,
        clone_state,
        client,
        account_alias="main",
        counters=counters,
    )
    err = capsys.readouterr().err

    assert first["pinned"] == 2
    assert first["reordered"] is True
    assert first["edited"] == 3
    assert counters["topics_edited"] == 3
    assert "warning:" in err and "topic 9" in err

    pin_reqs = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.UpdatePinnedForumTopicRequest)
    ]
    assert [(r.topic_id, r.pinned) for r in pin_reqs] == [(30, True), (1, True)]

    reorder_reqs = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ReorderPinnedForumTopicsRequest)
    ]
    assert len(reorder_reqs) == 1
    assert reorder_reqs[0].order == [30, 1, 20, 777]
    assert reorder_reqs[0].force is False

    edit_reqs = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.EditForumTopicRequest)
    ]
    assert [(r.topic_id, r.closed, r.hidden) for r in edit_reqs] == [
        (1, None, True),
        (20, True, None),
        (40, False, None),
    ]
    assert [t.id for t in client.dest_topics if t.pinned] == [30, 1, 20, 777]

    actions = [row["action"] for row in _topic_audits()]
    assert actions.count("clone-sync-topic-pin") == 2
    assert actions.count("clone-sync-topic-reorder") == 1
    assert actions.count("clone-sync-topic-edit") == 3

    requests_before = len(client.requests)
    second = await topics.sync_topic_states(
        client,
        client.source,
        client.destination,
        clone_state,
        client,
        account_alias="main",
        counters=counters,
    )
    assert second["pinned"] == 0
    assert second["reordered"] is False
    assert second["edited"] == 0
    new_reqs = client.requests[requests_before:]
    assert all(
        isinstance(r, functions.messages.GetForumTopicsRequest) for r in new_reqs
    )


@pytest.mark.asyncio
async def test_sync_topic_states_preserves_manual_pin_position_when_relative_order_ok(
    config_env,
):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    clone_state.record_topic(3, 30)
    state.save(clone_state)

    client = _TopicStateForumClient(
        source_topics=[
            _forum_topic(2, "A", pinned=True),
            _forum_topic(3, "B", pinned=True),
        ],
        dest_topics=[
            _forum_topic(777, "Manual Top", pinned=True),
            _forum_topic(20, "A", pinned=True),
            _forum_topic(30, "B", pinned=True),
        ],
    )

    result = await topics.sync_topic_states(
        client,
        client.source,
        client.destination,
        clone_state,
        client,
        account_alias="main",
    )
    assert result == {"edited": 0, "pinned": 0, "reordered": False, "warnings": []}
    assert all(
        isinstance(r, functions.messages.GetForumTopicsRequest) for r in client.requests
    )
    assert [t.id for t in client.dest_topics if t.pinned] == [777, 20, 30]


@pytest.mark.asyncio
async def test_sync_topic_states_warns_on_pinned_limit_and_preserves_manual_pins(
    config_env, capsys
):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    clone_state.record_topic(3, 30)
    clone_state.record_topic(4, 40)
    state.save(clone_state)

    client = _TopicStateForumClient(
        source_topics=[
            _forum_topic(2, "Top 1", pinned=True),
            _forum_topic(3, "Top 2", pinned=True),
            _forum_topic(4, "Top 3", pinned=True),
        ],
        dest_topics=[
            _forum_topic(777, "Manual 1", pinned=True),
            _forum_topic(20, "Top 1"),
            _forum_topic(30, "Top 2"),
            _forum_topic(40, "Top 3"),
        ],
        max_dest_pins=3,
    )

    result = await topics.sync_topic_states(
        client,
        client.source,
        client.destination,
        clone_state,
        client,
        account_alias="main",
    )
    err = capsys.readouterr().err

    assert result["pinned"] == 2
    assert result["reordered"] is True
    assert len(result["warnings"]) == 1
    assert "warning:" in err and "topic 4" in err
    assert [t.id for t in client.dest_topics if t.pinned] == [20, 30, 777]


@pytest.mark.asyncio
async def test_sync_topic_states_paginates_topics_and_respects_runtime_cap(
    config_env, monkeypatch, pace_clock
):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    for tid in range(2, 110):
        clone_state.record_topic(tid, 1000 + tid)
    state.save(clone_state)

    src_topics = [_forum_topic(1, "General")] + [
        _forum_topic(tid, f"T{tid}", closed=(tid == 109)) for tid in range(2, 110)
    ]
    dst_topics = [_forum_topic(1, "General")] + [
        _forum_topic(1000 + tid, f"T{tid}", closed=False) for tid in range(2, 110)
    ]
    client = _TopicStateForumClient(source_topics=src_topics, dest_topics=dst_topics)

    result = await topics.sync_topic_states(
        client,
        client.source,
        client.destination,
        clone_state,
        client,
        account_alias="main",
    )
    assert result["edited"] == 1
    list_reqs = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.GetForumTopicsRequest)
    ]
    assert len(list_reqs) == 4
    assert any(req.offset_topic > 0 for req in list_reqs)
    assert pace_clock.sleeps

    monkeypatch.setattr(pace, "remaining", lambda: 0.0)
    capped_client = _TopicStateForumClient(
        source_topics=src_topics, dest_topics=dst_topics
    )
    capped = await topics.sync_topic_states(
        capped_client,
        capped_client.source,
        capped_client.destination,
        clone_state,
        capped_client,
        account_alias="main",
    )
    assert capped == {"edited": 0, "pinned": 0, "reordered": False, "warnings": []}
    assert capped_client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flood_cls",
    [telethon_errors.FloodWaitError, telethon_errors.FloodPremiumWaitError],
)
async def test_sync_topic_states_propagates_flood_errors(config_env, flood_cls):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    state.save(clone_state)

    def raise_flood(request):
        if isinstance(request, functions.messages.UpdatePinnedForumTopicRequest):
            raise flood_cls(request=request, capture=15)

    client = _TopicStateForumClient(
        source_topics=[_forum_topic(2, "News", pinned=True)],
        dest_topics=[_forum_topic(20, "News", pinned=False)],
        fail_on=raise_flood,
    )
    with pytest.raises(flood_cls):
        await topics.sync_topic_states(
            client,
            client.source,
            client.destination,
            clone_state,
            client,
            account_alias="main",
        )


@pytest.mark.asyncio
async def test_sync_topic_states_warns_on_unrepresentable_hidden_and_missing_dest(
    config_env, capsys
):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    clone_state.record_topic(2, 20)
    clone_state.record_topic(3, 30)
    state.save(clone_state)

    client = _TopicStateForumClient(
        source_topics=[
            _forum_topic(2, "Weird", hidden=True, closed=True),
            _forum_topic(3, "Missing on dest", pinned=True),
        ],
        dest_topics=[
            _forum_topic(20, "Weird", closed=False),
        ],
    )
    result = await topics.sync_topic_states(
        client,
        client.source,
        client.destination,
        clone_state,
        client,
        account_alias="main",
    )
    err = capsys.readouterr().err
    assert result["edited"] == 1
    assert len(result["warnings"]) == 2
    assert "General" in err
    assert "topic 3 -> 30" in err


@pytest.mark.asyncio
async def test_create_topic_passes_title_missing_flag_only_when_true(config_env):
    clone_state = seed_clone(kind="forum", title="Forum chat")
    client = _TopicStateForumClient()

    await topics.create_topic(
        client,
        client.destination,
        clone_state,
        2,
        account_alias="main",
        title="Auto",
        title_missing=True,
    )
    await topics.create_topic(
        client,
        client.destination,
        clone_state,
        3,
        account_alias="main",
        title="Explicit",
        title_missing=False,
    )
    created = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.CreateForumTopicRequest)
    ]
    assert [r.title_missing for r in created] == [True, None]
