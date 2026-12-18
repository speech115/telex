"""CLI tests for consistent stderr progress across posts, discussion, and pins."""

from __future__ import annotations

import json
import re

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneCommentsClient,
    CloneSyncClient,
    anchor,
    message,
    seed_clone,
    seed_comments_clone,
)
from tgcli import pace
from tgcli.cli import main
from tgcli.clone import progress as clone_progress, state


def _sync_lines(stderr: str, stage: str | None = None) -> list[str]:
    lines = [line for line in stderr.splitlines() if line.startswith("[sync ")]
    if stage is None:
        return lines
    prefix = f"] {stage} ·"
    return [line for line in lines if prefix in line]


def _stage_lines(stderr: str) -> list[str]:
    stages = ("] posts ·", "] discussion ·", "] pins ·", "] pins (discussion) ·")
    return [
        line
        for line in stderr.splitlines()
        if line.startswith("[sync ") and any(token in line for token in stages)
    ]


class _ClockedCommentsPinClient(CloneCommentsClient):
    def __init__(
        self,
        messages,
        comments=(),
        *,
        step,
        source_pins=(),
        discussion_pins=(),
        reported_totals=None,
    ):
        super().__init__(messages, comments)
        self._step = step
        self.source_pins = list(source_pins)
        self.discussion_pins = list(discussion_pins)
        self.reported_totals = dict(reported_totals or {})
        self.total_queries: list[int] = []

    async def get_input_entity(self, ref):
        if ref is self.destination_group:
            return types.InputPeerChannel(channel_id=888, access_hash=1)
        return await super().get_input_entity(ref)

    async def get_messages(
        self, entity, limit=None, ids=None, *, wait_time=None, min_id=0
    ):
        if limit == 0 and entity in (self.source, self.source_group):
            self.total_queries.append(entity.id)
            if entity.id in self.reported_totals:
                value = self.reported_totals[entity.id]
                if isinstance(value, Exception):
                    raise value
                return type("Slice", (), {"total": value})()
        return await super().get_messages(
            entity, limit=limit, ids=ids, wait_time=wait_time, min_id=min_id
        )

    async def iter_messages(
        self, entity, *, min_id=0, reverse=False, wait_time=None, filter=None
    ):
        if isinstance(filter, types.InputMessagesFilterPinned):
            if entity is self.source:
                for item in self.source_pins:
                    yield item
                return
            if entity is self.source_group:
                for item in self.discussion_pins:
                    yield item
                return
            return
        async for item in super().iter_messages(
            entity, min_id=min_id, reverse=reverse, wait_time=wait_time, filter=filter
        ):
            yield item

    async def __call__(self, request):
        if isinstance(
            request,
            (
                functions.messages.ForwardMessagesRequest,
                functions.messages.SendMessageRequest,
                functions.messages.UpdatePinnedMessageRequest,
            ),
        ):
            self._step(request)
        return await super().__call__(request)


def test_fresh_posts_discussion_and_pins_progress_privacy_and_rpc_budget(
    config_env, monkeypatch, capsys
):
    """Fresh sync reports consistent posts, discussion, and pins progress with
    honest percent, rate, and ETA, without leaking private text or extra RPCs."""
    seed_comments_clone(source_title="Secret Channel Title")
    now = 0.0
    monkeypatch.setattr(clone_progress, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(clone_progress, "PROGRESS_INTERVAL_S", 10.0, raising=False)

    def advance(request):
        nonlocal now
        if isinstance(request, functions.messages.UpdatePinnedMessageRequest):
            now += 6.0
        else:
            now += 6.0

    posts = [
        message(2, message="secret-post-alpha", silent=False),
        message(3, message="secret-post-beta", silent=True),
        message(4, message="secret-post-gamma", silent=False),
        message(5, message="secret-post-delta", silent=True),
    ]
    disc = [
        anchor(10, 2),
        message(
            11,
            chat=55,
            message="secret-comment-one",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
        ),
        anchor(12, 3),
        message(
            13,
            chat=55,
            message="secret-comment-two",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=12),
        ),
        message(
            14,
            chat=55,
            message="secret-comment-three",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=12),
        ),
    ]
    client = _ClockedCommentsPinClient(
        posts,
        disc,
        step=advance,
        source_pins=[message(2), message(3), message(4)],
        discussion_pins=[
            message(11, chat=55),
            message(13, chat=55),
        ],
    )
    client.source.title = "Secret Channel Title"
    client.destination.title = "Secret Channel Title"
    client.source_group.title = "Secret Group Title"
    client.destination_group.title = "Secret Group Title"
    client.anchor_ids = {2: 500, 3: 501, 4: 502, 5: 503}
    client.group_last_id = 503
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--posts-first", "--pins", "--json"]) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["sync"]["copied"] == 7
    assert doc["remaining"] is False

    err = captured.err
    for secret in (
        "Secret Channel Title",
        "Secret Group Title",
        "secret-post-alpha",
        "secret-comment-one",
    ):
        assert secret not in err

    posts_lines = _sync_lines(err, "posts")
    assert any(
        "/~4 (" in line and "msg/s" in line and "ETA ~" in line for line in posts_lines
    )
    assert "done · 4/~4 (100.0%)" in posts_lines[-1]
    assert "ETA ~" not in posts_lines[-1]

    disc_lines = _sync_lines(err, "discussion")
    assert any(
        "/~5 (" in line and "msg/s" in line and "ETA ~" in line for line in disc_lines
    )
    assert "done · 5/~5 (100.0%)" in disc_lines[-1]
    assert "copied=3 skipped=2" in disc_lines[-1]
    assert "ETA ~" not in disc_lines[-1]

    pin_lines = _sync_lines(err, "pins")
    assert any(
        "/3 (" in line and "pin/s" in line and "ETA ~" in line for line in pin_lines
    )
    assert "done · 3/3 (100.0%)" in pin_lines[-1]
    assert "ETA ~" not in pin_lines[-1]

    disc_pin_lines = _sync_lines(err, "pins (discussion)")
    assert any("done · 2/2 (100.0%)" in line for line in disc_pin_lines)

    assert client.total_queries == [123, 55]


@pytest.mark.parametrize("case", ["resumed", "no_total", "limit", "stale_total"])
def test_honest_omission_of_percent_or_eta_without_full_traversal(
    config_env, monkeypatch, capsys, case
):
    """Never fabricate percent or ETA when remaining count is unknown or capped."""
    if case == "resumed":
        clone_state = seed_comments_clone(cursor=10, discussion_cursor=20)
        clone_state.record_mapping(10, 10)
        state.save(clone_state)
        posts = [
            message(11, message="p1", silent=False),
            message(12, message="p2", silent=True),
            message(13, message="p3", silent=False),
        ]
        disc = [
            anchor(21, 10),
            message(
                22,
                chat=55,
                message="c1",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=21),
            ),
            message(
                23,
                chat=55,
                message="c2",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=21),
            ),
        ]
        totals = {123: 500, 55: 400}
    else:
        seed_clone()
        posts = [
            message(2, message="p1", silent=False),
            message(3, message="p2", silent=True),
            message(4, message="p3", silent=False),
        ]
        disc = []
        if case == "no_total":
            totals = {123: telethon_errors.ChatAdminRequiredError(request=None)}
        elif case == "stale_total":
            totals = {123: 1}
        else:
            totals = {123: 10}

    now = 0.0
    monkeypatch.setattr(clone_progress, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(clone_progress, "PROGRESS_INTERVAL_S", 10.0, raising=False)

    def advance(_request):
        nonlocal now
        now += 12.0

    client = _ClockedCommentsPinClient(
        posts, disc, step=advance, reported_totals=totals
    )
    if case == "resumed":
        client.destination_last_id = 10
    client.anchor_ids = {10: 500}
    client.group_last_id = 500
    make_session_fake(monkeypatch, client)

    argv = ["clone", "sync", "@source", "--json"]
    if case == "limit":
        argv.extend(["--limit", "2"])

    assert main(argv) == 0
    err = capsys.readouterr().err
    posts_lines = _sync_lines(err, "posts")
    assert posts_lines
    assert all("ETA ~" not in line for line in posts_lines)
    assert any("msg/s" in line for line in posts_lines)

    if case in ("resumed", "no_total", "stale_total"):
        assert all("%)" not in line for line in posts_lines)
    if case == "resumed":
        disc_lines = _sync_lines(err, "discussion")
        assert disc_lines
        assert all("%)" not in line and "ETA ~" not in line for line in disc_lines)
        assert any("msg/s" in line for line in disc_lines)


def test_progress_is_rate_limited_and_reports_paused_on_cap(
    config_env, monkeypatch, capsys
):
    """Burst batches within one interval do not spam; wall-clock cap reports paused."""
    seed_clone()
    now = 0.0
    monkeypatch.setattr(clone_progress, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(clone_progress, "PROGRESS_INTERVAL_S", 10.0, raising=False)

    sent_count = 0

    def step(_request):
        nonlocal now, sent_count
        sent_count += 1
        now += 1.0

    posts = [message(i, message=f"m{i}", silent=bool(i % 2)) for i in range(2, 22)]
    client = _ClockedCommentsPinClient(posts, step=step)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    posts_lines = _sync_lines(capsys.readouterr().err, "posts")
    assert 2 <= len(posts_lines) <= 4
    assert "done · 20/~20 (100.0%)" in posts_lines[-1]

    clone_state = seed_clone()
    for i in (2, 3, 4):
        clone_state.record_mapping(i, i * 10)
    clone_state.cursor = 4
    state.save(clone_state)

    pin_calls = 0

    def cap_after_first(request):
        nonlocal now, pin_calls
        if isinstance(request, functions.messages.UpdatePinnedMessageRequest):
            pin_calls += 1
            now += 12.0

    monkeypatch.setattr(pace, "exhausted", lambda: pin_calls >= 1)
    client2 = _ClockedCommentsPinClient(
        [],
        step=cap_after_first,
        source_pins=[message(2), message(3), message(4)],
    )
    client2.destination_last_id = 40
    make_session_fake(monkeypatch, client2)

    assert main(["clone", "sync", "@source", "--posts-first", "--pins", "--json"]) == 0
    pin_lines = _sync_lines(capsys.readouterr().err, "pins")
    assert pin_lines
    assert "paused · 1/3 (33.3%)" in pin_lines[-1]
    assert "100.0%" not in pin_lines[-1]


def test_skips_only_discussion_spends_zero_total_rpcs_and_idle_stays_silent(
    config_env, monkeypatch, capsys
):
    """Anchor-only discussion never fetches ~total; idle sync emits no stage lines."""
    clone_state = seed_comments_clone(cursor=2)
    clone_state.record_mapping(2, 2)
    state.save(clone_state)
    now = 0.0
    monkeypatch.setattr(clone_progress, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(clone_progress, "PROGRESS_INTERVAL_S", 10.0, raising=False)

    client = _ClockedCommentsPinClient(
        [message(2)],
        [
            anchor(10, 2),
            message(11, chat=55, action=types.MessageActionChatAddUser([7])),
        ],
        step=lambda _req: None,
    )
    client.destination_last_id = 2
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    err = capsys.readouterr().err
    disc_lines = _sync_lines(err, "discussion")
    assert disc_lines
    assert "done · 2 msg · copied=0 skipped=2" in disc_lines[-1]
    assert client.total_queries == []

    idle_client = CloneSyncClient([message(2)])
    idle_client.destination_last_id = 2
    reloaded = state.load(clone_state.clone_id)
    assert reloaded is not None
    reloaded.comments = state.Comments.NONE
    state.save(reloaded)
    make_session_fake(monkeypatch, idle_client)
    from tests.test_cli_clone_sync_idle import fresh_roster

    fresh_roster(reloaded)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert _stage_lines(capsys.readouterr().err) == []
    assert not re.search(r"ETA|msg/s|pin/s", capsys.readouterr().err)
