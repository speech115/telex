"""CLI-seam tests for forward-first interactive media and safe snapshot fallback."""

from __future__ import annotations

import datetime as dt
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneForumClient,
    CloneReuploadClient,
    message,
    poll_media,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import state


def _photo(photo_id: int = 10) -> types.Photo:
    return types.Photo(
        id=photo_id,
        access_hash=111222333,
        file_reference=b"secret-ref",
        date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        sizes=[types.PhotoSize(type="y", w=640, h=480, size=2048)],
        dc_id=2,
    )


def _doc(doc_id: int = 20) -> types.Document:
    return types.Document(
        id=doc_id,
        access_hash=444555666,
        file_reference=b"secret-doc-ref",
        date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        mime_type="video/mp4",
        size=4096,
        dc_id=2,
        attributes=[types.DocumentAttributeFilename(file_name="clip.mp4")],
    )


def _interactive_media(kind: str):
    if kind == "poll":
        return poll_media(quiz=True)
    if kind == "story":
        return types.MessageMediaStory(
            peer=types.PeerUser(88),
            id=901,
            story=types.StoryItem(
                id=901,
                date=dt.datetime(2026, 7, 1, 8, 0, tzinfo=dt.UTC),
                expire_date=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
                media=types.MessageMediaPhoto(photo=_photo(30)),
                caption="Story caption",
                entities=[types.MessageEntityBold(offset=0, length=5)],
            ),
        )
    if kind == "todo":
        return types.MessageMediaToDo(
            todo=types.TodoList(
                title=types.TextWithEntities(text="Checklist", entities=[]),
                list=[
                    types.TodoItem(
                        id=1, title=types.TextWithEntities(text="Task A", entities=[])
                    )
                ],
                others_can_append=True,
                others_can_complete=False,
            ),
            completions=[
                types.TodoCompletion(
                    id=1,
                    completed_by=types.PeerUser(7),
                    date=dt.datetime(2026, 6, 2, 10, 30, tzinfo=dt.UTC),
                )
            ],
        )
    if kind == "giveaway":
        return types.MessageMediaGiveaway(
            channels=[101],
            quantity=3,
            until_date=dt.datetime(2026, 8, 10, 18, 0, tzinfo=dt.UTC),
            months=6,
            prize_description="Prize",
        )
    if kind == "giveaway_results":
        return types.MessageMediaGiveawayResults(
            channel_id=101,
            launch_msg_id=44,
            winners_count=2,
            unclaimed_count=0,
            winners=[9001, 9002],
            until_date=dt.datetime(2026, 8, 10, 18, 0, tzinfo=dt.UTC),
            months=6,
        )
    if kind == "paid":
        return types.MessageMediaPaidMedia(
            stars_amount=150,
            extended_media=[
                types.MessageExtendedMediaPreview(w=1080, h=720, video_duration=15)
            ],
        )
    if kind == "game":
        return types.MessageMediaGame(
            game=types.Game(
                id=5,
                access_hash=888777666,
                short_name="tetris",
                title="Block Drop",
                description="Classic puzzle",
                photo=_photo(50),
                document=_doc(51),
            )
        )
    if kind == "invoice":
        return types.MessageMediaInvoice(
            title="Pro Plan",
            description="Monthly access",
            currency="XTR",
            total_amount=250,
            start_param="secret_start_param_xyz",
            receipt_msg_id=777,
        )
    if kind == "video_stream":
        return types.MessageMediaVideoStream(
            call=types.InputGroupCall(id=606, access_hash=123987654),
            rtmp_stream=True,
        )
    assert kind == "widget"
    return types.MessageMediaWidget(
        width=320,
        height=240,
        payload=b"<html>widget-payload-bytes</html>",
        is_copy=False,
        can_query=True,
        background_query=True,
        public_data='{"v":1}',
        public_data_hash=99,
        chat_data="super-secret-chat-data-token",
        widget_id=707,
    )


class InteractiveClient(CloneReuploadClient):
    def __init__(
        self,
        messages,
        *,
        protected: bool = False,
        forward_error: Exception | None = None,
        mutate_readback=None,
    ):
        super().__init__(messages, protected=protected)
        self.forward_error = forward_error
        self.mutate_readback = mutate_readback
        self.forwarded_store: dict[int, object] = {}

    async def get_entity(self, ref):
        if isinstance(ref, types.PeerUser) and ref.user_id == 88:
            return SimpleNamespace(
                id=88, first_name="Alice", last_name="Ng", username="aliceng"
            )
        return await super().get_entity(ref)

    async def get_messages(self, entity, limit=None, ids=None):
        if entity is self.destination and ids is not None:
            return [self.forwarded_store.get(item_id) for item_id in ids]
        if entity is self.destination:
            return [
                self.forwarded_store.get(
                    item_id,
                    message(
                        item_id,
                        chat=self.destination,
                        action=self.destination_actions.get(item_id),
                    ),
                )
                for item_id in range(
                    self.destination_last_id,
                    max(self.destination_last_id - limit, 0),
                    -1,
                )
            ]
        return await super().get_messages(entity, limit=limit)

    async def __call__(self, request):
        if isinstance(request, functions.messages.ForwardMessagesRequest):
            if self.forward_error is not None:
                self.requests.append(request)
                raise self.forward_error
            source_by_id = {item.id: item for item in self.messages}
            response = await super().__call__(request)
            for src_id, update in zip(request.id, response.updates, strict=True):
                copied = deepcopy(source_by_id[src_id])
                copied.id = update.id
                copied.peer_id = types.PeerChannel(channel_id=self.destination.id)
                if request.top_msg_id is not None:
                    copied.reply_to = types.MessageReplyHeader(
                        reply_to_msg_id=request.top_msg_id, forum_topic=True
                    )
                else:
                    copied.reply_to = None
                if self.mutate_readback is not None:
                    copied = self.mutate_readback(copied)
                self.forwarded_store[update.id] = copied
            return response
        return await super().__call__(request)


class InteractiveForumClient(CloneForumClient):
    def __init__(self, messages, *, forward_error=None, mutate_readback=None):
        super().__init__(messages)
        self.forward_error = forward_error
        self.mutate_readback = mutate_readback
        self.forwarded_store: dict[int, object] = {}

    async def get_messages(self, entity, limit=None, ids=None):
        if entity is self.destination and ids is not None:
            return [self.forwarded_store.get(item_id) for item_id in ids]
        if entity is self.destination:
            return [
                self.forwarded_store.get(
                    item_id,
                    message(
                        item_id,
                        chat=self.destination,
                        action=self.destination_actions.get(item_id),
                    ),
                )
                for item_id in range(
                    self.destination_last_id,
                    max(self.destination_last_id - limit, 0),
                    -1,
                )
            ]
        return await super().get_messages(entity, limit=limit)

    async def __call__(self, request):
        if isinstance(request, functions.messages.ForwardMessagesRequest):
            if self.forward_error is not None:
                self.requests.append(request)
                raise self.forward_error
            source_by_id = {item.id: item for item in self.messages}
            response = await super().__call__(request)
            for src_id, update in zip(request.id, response.updates, strict=True):
                copied = deepcopy(source_by_id[src_id])
                copied.id = update.id
                copied.peer_id = types.PeerChannel(channel_id=self.destination.id)
                if request.top_msg_id is not None:
                    copied.reply_to = types.MessageReplyHeader(
                        reply_to_msg_id=request.top_msg_id, forum_topic=True
                    )
                else:
                    copied.reply_to = None
                if self.mutate_readback is not None:
                    copied = self.mutate_readback(copied)
                self.forwarded_store[update.id] = copied
            return response
        return await super().__call__(request)


@pytest.mark.parametrize(
    "kind",
    [
        "poll",
        "story",
        "todo",
        "giveaway",
        "giveaway_results",
        "paid",
        "game",
        "invoice",
        "video_stream",
        "widget",
    ],
)
def test_unprotected_interactive_media_forwards_first_and_verifies_readback(
    config_env, monkeypatch, run_json, kind
):
    clone = seed_clone()
    item = message(2, media=_interactive_media(kind), message="Caption", silent=True)

    def server_transform(copied):
        if kind == "widget":
            copied.media.chat_data = None
            copied.media.can_query = False
            copied.media.background_query = False
            copied.media.is_copy = True
        elif kind == "poll":
            copied.media.poll.id = 99999
            copied.media.poll.hash = 12345
            copied.media.poll.creator = True
            copied.media.results = types.PollResults(results=[], total_voters=0)
        elif kind == "invoice":
            copied.media.receipt_msg_id = None
        return copied

    client = InteractiveClient([item], mutate_readback=server_transform)
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    assert out["sync"]["forwarded"] == 1
    assert out["sync"]["snapshots"] == 0
    [fwd] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert fwd.id == [2]
    assert fwd.silent is True
    assert fwd.drop_author is (kind != "widget")
    assert not any(
        isinstance(r, functions.messages.SendMessageRequest) for r in client.requests
    )
    assert state.load(clone.clone_id).dest_for(2) == 2


def test_interactive_forward_does_not_coalesce_with_plain_forwards(
    config_env, monkeypatch, run_json
):
    seed_clone()
    client = InteractiveClient(
        [
            message(2, message="before"),
            message(3, media=_interactive_media("game")),
            message(4, message="after"),
        ]
    )
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    assert out["sync"]["forwarded"] == 3
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert [r.id for r in forwards] == [[2], [3], [4]]


@pytest.mark.parametrize(
    ("kind", "refusal", "expected_reason"),
    [
        (
            "poll",
            telethon_errors.ChatForwardsRestrictedError(request=None),
            "ChatForwardsRestrictedError",
        ),
        (
            "story",
            telethon_errors.BadRequestError(request=None, message="STORY_NOT_FOUND"),
            "STORY_NOT_FOUND",
        ),
        (
            "game",
            telethon_errors.MediaEmptyError(request=None),
            "MediaEmptyError",
        ),
        (
            "paid",
            telethon_errors.ForbiddenError(
                request=None, message="CHAT_FORWARDS_RESTRICTED"
            ),
            "CHAT_FORWARDS_RESTRICTED",
        ),
        (
            "widget",
            telethon_errors.BadRequestError(request=None, message="MEDIA_INVALID"),
            "MEDIA_INVALID",
        ),
    ],
)
def test_explicit_telegram_refusal_falls_back_to_marked_snapshot_with_reason(
    config_env, monkeypatch, capsys, kind, refusal, expected_reason
):
    clone = seed_clone()
    item = message(2, media=_interactive_media(kind), silent=True)
    client = InteractiveClient([item], forward_error=refusal)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    captured = capsys.readouterr()
    sync = json.loads(captured.out)["sync"]
    assert sync["forwarded"] == 0
    assert sync["snapshots"] == 1
    assert expected_reason in captured.err
    assert not any(
        isinstance(r, functions.messages.SendVoteRequest)
        or "stories" in type(r).__module__.lower()
        or "payments" in type(r).__module__.lower()
        for r in client.requests
    )
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert sent.silent is True
    assert expected_reason in sent.message
    assert "Пересылка отклонена Telegram" in sent.message
    assert "super-secret-chat-data-token" not in sent.message
    assert "super-secret-chat-data-token" not in captured.err
    assert "widget-payload-bytes" not in sent.message
    assert "888777666" not in sent.message
    assert state.load(clone.clone_id).cursor == 2


def test_transient_error_on_interactive_forward_does_not_fallback_to_snapshot(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    client = InteractiveClient(
        [message(2, media=_interactive_media("game"))],
        forward_error=telethon_errors.TimedOutError(request=None, message="TIMED_OUT"),
    )
    make_session_fake(monkeypatch, client)

    run_json(["clone", "sync", "@source", "--json"], code=1)
    assert not any(
        isinstance(r, functions.messages.SendMessageRequest) for r in client.requests
    )
    loaded = state.load(clone.clone_id)
    assert loaded.cursor == 0
    assert "media_digest" in loaded.send_intents["posts"]


@pytest.mark.parametrize(
    "protection",
    ["source", "message", "story", "contacts", "close_friends", "selected_contacts"],
)
def test_protected_interactive_media_skips_forward_and_uses_snapshot(
    config_env, monkeypatch, run_json, protection
):
    seed_clone()
    media = _interactive_media("story")
    if protection == "story":
        media.story.noforwards = True
    elif protection in {"contacts", "close_friends", "selected_contacts"}:
        setattr(media.story, protection, True)
    item = message(2, media=media, noforwards=(protection == "message"))
    client = InteractiveClient([item], protected=(protection == "source"))
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    assert out["sync"]["forwarded"] == 0
    assert out["sync"]["snapshots"] == 1
    assert not any(
        isinstance(r, functions.messages.ForwardMessagesRequest)
        for r in client.requests
    )


def test_reply_bound_interactive_media_preserves_reply_via_snapshot(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)

    client = InteractiveClient(
        [
            message(
                2,
                media=_interactive_media("poll"),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=1),
            )
        ]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    assert out["sync"]["forwarded"] == 0
    assert out["sync"]["snapshots"] == 1
    assert not any(
        isinstance(r, functions.messages.ForwardMessagesRequest)
        for r in client.requests
    )
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert sent.reply_to.reply_to_msg_id == 1001


def test_forum_topic_interactive_forward_preserves_topic_and_fallback_keeps_topic(
    config_env, monkeypatch, run_json
):
    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(10, 1002)
    state.save(clone)

    msg = message(
        2,
        media=_interactive_media("game"),
        reply_to=types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True),
    )
    client = InteractiveForumClient([msg])
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    assert out["sync"]["forwarded"] == 1
    [fwd] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert fwd.top_msg_id == 1002

    clone2 = seed_clone(kind="forum", title="Forum chat")
    clone2.record_topic(10, 1002)
    state.save(clone2)
    client2 = InteractiveForumClient(
        [msg], forward_error=telethon_errors.MediaEmptyError(request=None)
    )
    client2.destination_last_id = 1002
    make_session_fake(monkeypatch, client2)

    out2 = run_json(["clone", "sync", "@source", "--json"])
    assert out2["sync"]["snapshots"] == 1
    [sent] = [
        r
        for r in client2.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert sent.reply_to.reply_to_msg_id == 1002


@pytest.mark.parametrize(
    ("kind", "damage"),
    [
        ("poll", "strip_media"),
        ("poll", "drop_option"),
        ("story", "deleted_story"),
        ("game", "wrong_title"),
        ("widget", "payload_corrupted"),
        ("widget", "public_data_changed"),
    ],
)
def test_damaged_readback_stops_and_resume_refuses_without_duplicates(
    config_env, monkeypatch, run_json, kind, damage
):
    clone = seed_clone()

    def corrupt(copied):
        if damage == "strip_media":
            copied.media = None
        elif damage == "drop_option":
            copied.media.poll.answers.pop()
        elif damage == "deleted_story":
            copied.media.story = types.StoryItemDeleted(id=901)
        elif damage == "wrong_title":
            copied.media.game.title = "Corrupted"
        elif damage == "payload_corrupted":
            copied.media.payload = b"corrupted"
        elif damage == "public_data_changed":
            copied.media.public_data = '{"v":999}'
        return copied

    client = InteractiveClient(
        [message(2, media=_interactive_media(kind))],
        mutate_readback=corrupt,
    )
    make_session_fake(monkeypatch, client)

    res1 = run_json(["clone", "sync", "@source", "--json"], code=2)
    assert "super-secret-chat-data-token" not in res1["error"]["message"]
    assert "widget-payload-bytes" not in res1["error"]["message"]
    assert state.load(clone.clone_id).cursor == 0

    res2 = run_json(["clone", "sync", "@source", "--json"], code=2)
    assert "super-secret-chat-data-token" not in res2["error"]["message"]
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    assert state.load(clone.clone_id).cursor == 0


def test_forum_topic_mismatch_on_readback_stops_without_duplicates(
    config_env, monkeypatch, run_json
):
    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(10, 1002)
    state.save(clone)

    msg = message(
        2,
        media=_interactive_media("game"),
        reply_to=types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True),
    )

    def drop_topic(copied):
        copied.reply_to = None
        return copied

    client = InteractiveForumClient([msg], mutate_readback=drop_topic)
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    run_json(["clone", "sync", "@source", "--json"], code=2)
    run_json(["clone", "sync", "@source", "--json"], code=2)
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    assert state.load(clone.clone_id).cursor == 0


def test_crash_after_intact_interactive_forward_adopts_on_resume_without_duplicates(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    item = message(2, media=_interactive_media("todo"))

    class CrashOnReadbackClient(InteractiveClient):
        def __init__(self, messages):
            super().__init__(messages)
            self.fail_once = True

        async def get_messages(self, entity, limit=None, ids=None):
            if entity is self.destination and ids is not None and self.fail_once:
                self.fail_once = False
                raise ConnectionError("network lost before readback")
            return await super().get_messages(entity, limit=limit, ids=ids)

    client = CrashOnReadbackClient([item])
    make_session_fake(monkeypatch, client)

    run_json(["clone", "sync", "@source", "--json"], code=1)
    assert state.load(clone.clone_id).cursor == 0

    out = run_json(["clone", "sync", "@source", "--json"], code=0)
    assert out["sync"]["copied"] == 0
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    loaded = state.load(clone.clone_id)
    assert loaded.cursor == 2
    assert loaded.dest_for(2) == 2


def test_foreign_reply_interactive_media_stays_snapshot_not_reupload(
    config_env, monkeypatch, run_json
):
    seed_clone()
    foreign_reply = types.MessageReplyHeader(
        reply_to_msg_id=55,
        reply_to_peer_id=types.PeerChannel(channel_id=777),
        quote_text="Quoted",
        quote_entities=[types.MessageEntityBold(offset=0, length=6)],
    )
    client = InteractiveClient(
        [message(2, media=_interactive_media("game"), reply_to=foreign_reply)]
    )
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"], code=2)
    assert out["sync"]["snapshots"] == 1
    assert out["sync"]["reuploaded"] == 0
    assert not any(
        isinstance(r, functions.messages.ForwardMessagesRequest)
        for r in client.requests
    )
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "Block Drop" in sent.message
    assert "Quoted" in sent.message


def test_reposted_interactive_media_fallback_preserves_author_attribution(
    config_env, monkeypatch, run_json
):
    seed_clone()
    item = message(
        2,
        media=_interactive_media("game"),
        fwd_from=types.MessageFwdHeader(
            date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
            from_name="Original Author",
        ),
    )
    client = InteractiveClient(
        [item],
        forward_error=telethon_errors.MediaEmptyError(request=None),
    )
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    assert out["sync"]["snapshots"] == 1
    [fwd] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert fwd.drop_author is False
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "Original Author" in sent.message
    assert "Block Drop" in sent.message
    assert "MediaEmptyError" in sent.message


@pytest.mark.parametrize(
    "bad_intent",
    [
        {
            "kind": "batch",
            "sources": [2],
            "media_digest": "a" * 64,
            "story_reference": "bad",
        },
        {
            "kind": "batch",
            "sources": [2],
            "media_digest": "a" * 64,
            "story_author": True,
        },
        {"kind": "batch", "sources": [2], "media_digest": "not-hex"},
        {"kind": "batch", "sources": [2, 3], "media_digest": "a" * 64},
        {"kind": "edit", "sources": [2], "media_digest": "a" * 64},
        {
            "kind": "batch",
            "sources": [2],
            "rich_digest": "a" * 64,
            "media_digest": "b" * 64,
        },
    ],
)
def test_state_rejects_invalid_media_digest_intent(config_env, bad_intent):
    from tgcli.errors import PolicyError

    clone = seed_clone()
    clone.send_intents["posts"] = bad_intent
    state.save(clone)
    with pytest.raises(PolicyError, match="invalid"):
        state.load(clone.clone_id)


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "denied",
        "timeout",
        "flood",
        "restricted",
        "expired",
        "bad_author",
        "crash",
    ],
)
def test_story_retry_with_original_author(config_env, monkeypatch, run_json, case):
    clone = seed_clone()

    class StoryClient(InteractiveClient):
        attempts = 0

        async def __call__(self, request):
            if isinstance(request, functions.messages.ForwardMessagesRequest):
                self.attempts += 1
                if self.attempts == 1 or case in {"denied", "timeout", "flood"}:
                    self.requests.append(request)
                    if case == "restricted":
                        raise telethon_errors.ChatForwardsRestrictedError(request)
                    if case == "expired":
                        raise telethon_errors.BadRequestError(
                            request, "STORY_NOT_FOUND"
                        )
                    if self.attempts == 2 and case == "timeout":
                        raise telethon_errors.TimedOutError(request, "TIMED_OUT")
                    if self.attempts == 2 and case == "flood":
                        raise telethon_errors.FloodWaitError(request, capture=100)
                    raise telethon_errors.BadRequestError(request, "MEDIA_INVALID")
                response = await super().__call__(request)
                item = self.forwarded_store[response.updates[0].id]
                item.fwd_from = types.MessageFwdHeader(
                    date=None,
                    from_id=types.PeerChannel(123),
                    channel_post=3 if case == "bad_author" else 2,
                )
                if case == "crash":
                    raise ConnectionError("lost response")
                return response
            return await super().__call__(request)

    client = StoryClient([message(2, media=_interactive_media("story"), silent=True)])
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--json"]
    out = run_json(
        args, code={"timeout": 1, "flood": 5, "bad_author": 2, "crash": 1}.get(case, 0)
    )
    if case in {"crash", "bad_author"}:
        run_json(args, code=2 if case == "bad_author" else 0)
    sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert [r.drop_author for r in sends] == (
        [True] if case in {"restricted", "expired"} else [True, False]
    )
    assert all(r.silent and r.random_id == sends[0].random_id for r in sends)
    snapshots = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert len(snapshots) == int(case in {"denied", "restricted", "expired"})
    if case == "success":
        assert out["sync"]["forwarded"] == 1
    assert state.load(clone.clone_id).cursor == (
        0 if case in {"timeout", "flood", "bad_author"} else 2
    )


@pytest.mark.parametrize(
    "case",
    [
        "mention",
        "peer",
        "caption",
        "missing_details",
        "extra_details",
        "inner_id",
        "missing_mention",
        "skipped",
        "expanded",
    ],
)
def test_story_readback_integrity(config_env, monkeypatch, run_json, case):
    clone = seed_clone()
    media = _interactive_media("story")
    full = deepcopy(media.story)
    if case == "extra_details":
        media.story = None
    if case == "expanded":
        media.story = types.StoryItemSkipped(901, None, None)
    if case == "missing_mention":
        media.via_mention = True

    def transform(item):
        if case == "peer":
            item.media.peer = types.PeerUser(89)
        elif case == "caption":
            item.media.story.caption = "wrong"
        elif case == "missing_details":
            item.media.story = None
        elif case == "skipped":
            item.media.story = types.StoryItemSkipped(901, None, None)
        elif case in {"extra_details", "expanded"}:
            item.media.story = full
        elif case == "inner_id":
            item.media.story.id += 1
        else:
            item.media.via_mention = case == "mention"
        return item

    client = InteractiveClient([message(2, media=media)], mutate_readback=transform)
    make_session_fake(monkeypatch, client)
    ok = case in {"missing_details", "extra_details", "skipped", "expanded"}
    for _ in range(2):
        run_json(["clone", "sync", "@source", "--json"], code=0 if ok else 2)
    assert state.load(clone.clone_id).cursor == (2 if ok else 0)
    assert (
        sum(
            isinstance(r, functions.messages.ForwardMessagesRequest)
            for r in client.requests
        )
        == 1
    )


def test_story_retry_budget_stop_has_no_pending_send(
    config_env, monkeypatch, run_json, pace_clock
):
    from tgcli import pace

    monkeypatch.setattr(pace, "FORWARD_HOURLY_BUDGET", 1)
    clone = seed_clone()
    client = InteractiveClient(
        [message(2, media=_interactive_media("story"))],
        forward_error=telethon_errors.MediaInvalidError(None),
    )
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--max-runtime", "10", "--json"])
    assert report["remaining"]
    assert (
        sum(
            isinstance(r, functions.messages.ForwardMessagesRequest)
            for r in client.requests
        )
        == 1
    )
    saved = state.load(clone.clone_id)
    assert saved.cursor == 0 and not saved.send_intents
