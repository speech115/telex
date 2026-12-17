"""CLI-seam tests for native forwarding of unprotected RichMessage albums."""

from __future__ import annotations

import datetime as dt
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes import messages
from tests.fakes.clone import (
    CloneForumClient,
    CloneReuploadClient,
    forwarded_ids,
    message,
    seed_clone,
)
from tests.test_clone_rich_layout import slideshow
from tgcli.cli import main
from tgcli.clone import state
from tgcli.errors import PolicyError


def _photo_media(photo_id: int = 101) -> types.MessageMediaPhoto:
    return types.MessageMediaPhoto(
        photo=types.Photo(
            id=photo_id,
            access_hash=111222,
            file_reference=b"src-ref",
            date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
            sizes=[types.PhotoSize(type="y", w=640, h=480, size=2048)],
            dc_id=2,
        )
    )


def _doc_media(doc_id: int = 201) -> types.MessageMediaDocument:
    return types.MessageMediaDocument(
        document=messages.document(id=doc_id, size=4096, mime_type="video/mp4")
    )


def _alt_slideshow() -> types.RichMessage:
    alt = slideshow()
    alt.blocks[1] = types.PageBlockParagraph(types.TextBold(types.TextPlain("Second")))
    return alt


class RichAlbumClient(CloneReuploadClient):
    """Fake client tracking forwarded album copies and readbacks."""

    def __init__(
        self,
        items,
        *,
        forum: bool = False,
        mutate_batch=None,
        reverse_confirm_ids: bool = False,
        reverse_readback: bool = False,
        truncate_readback: bool = False,
        forward_error=None,
        crash_first_forward: str | None = None,
    ):
        super().__init__(items)
        if forum:
            self.source.broadcast = False
            self.source.megagroup = True
            self.source.forum = True
            self.destination.broadcast = False
            self.destination.megagroup = True
            self.destination.forum = True
        self.mutate_batch = mutate_batch
        self.reverse_confirm_ids = reverse_confirm_ids
        self.reverse_readback = reverse_readback
        self.truncate_readback = truncate_readback
        self.forward_error = forward_error
        self.crash_first_forward = crash_first_forward
        self.crashed_once = False
        self.forwarded_store: dict[int, object] = {}
        self._next_group_id = 9000

    async def get_messages(self, entity, limit=None, ids=None):
        if entity is self.destination and ids is not None:
            rows = [self.forwarded_store.get(item_id) for item_id in ids]
            if self.reverse_readback:
                rows.reverse()
            if self.truncate_readback and rows:
                rows[-1] = None
            return rows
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
            if self.crash_first_forward == "never-left" and not self.crashed_once:
                self.crashed_once = True
                self.requests.append(request)
                raise ConnectionError("dropped before send")
            source_by_id = {item.id: item for item in self.messages}
            response = await super().__call__(request)
            updates = list(response.updates)
            if self.reverse_confirm_ids and len(updates) > 1:
                swapped_ids = [u.id for u in reversed(updates)]
                updates = [
                    types.UpdateMessageID(id=new_id, random_id=u.random_id)
                    for new_id, u in zip(swapped_ids, updates, strict=True)
                ]
                response = SimpleNamespace(updates=updates)
            group_map: dict[int, int] = {}
            copies = []
            for src_id, update in zip(request.id, updates, strict=True):
                copied = deepcopy(source_by_id[src_id])
                copied.id = update.id
                copied.peer_id = types.PeerChannel(channel_id=self.destination.id)
                if getattr(copied, "grouped_id", None) is not None:
                    src_gid = copied.grouped_id
                    if src_gid not in group_map:
                        self._next_group_id += 1
                        group_map[src_gid] = self._next_group_id
                    copied.grouped_id = group_map[src_gid]
                if request.top_msg_id is not None:
                    copied.reply_to = types.MessageReplyHeader(
                        reply_to_msg_id=request.top_msg_id, forum_topic=True
                    )
                else:
                    copied.reply_to = None
                copies.append(copied)
            if self.mutate_batch is not None:
                copies = self.mutate_batch(copies)
            if self.crash_first_forward == "lands-partial" and not self.crashed_once:
                self.crashed_once = True
                self.destination_last_id = copies[0].id
                self.forwarded_store[copies[0].id] = copies[0]
                return SimpleNamespace(updates=[])
            for copied in copies:
                self.forwarded_store[copied.id] = copied
            if self.crash_first_forward in ("lands-ok", "lands-damaged") and (
                not self.crashed_once
            ):
                self.crashed_once = True
                return SimpleNamespace(updates=[])
            return response
        return await super().__call__(request)


class RichForumAlbumClient(CloneForumClient):
    """Forum clone fake supporting multi-item RichMessage albums."""

    def __init__(self, items, *, mutate_batch=None, crash_first_forward=None):
        super().__init__(items)
        self.mutate_batch = mutate_batch
        self.crash_first_forward = crash_first_forward
        self.crashed_once = False
        self.forwarded_store: dict[int, object] = {}
        self._next_group_id = 9100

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
            source_by_id = {item.id: item for item in self.messages}
            response = await super().__call__(request)
            self._next_group_id += 1
            dest_gid = self._next_group_id
            copies = []
            for src_id, update in zip(request.id, response.updates, strict=True):
                copied = deepcopy(source_by_id[src_id])
                copied.id = update.id
                copied.peer_id = types.PeerChannel(channel_id=self.destination.id)
                if getattr(copied, "grouped_id", None) is not None:
                    copied.grouped_id = dest_gid
                copied.reply_to = (
                    types.MessageReplyHeader(
                        reply_to_msg_id=request.top_msg_id, forum_topic=True
                    )
                    if request.top_msg_id is not None
                    else None
                )
                copies.append(copied)
            if self.mutate_batch is not None:
                copies = self.mutate_batch(copies)
            for copied in copies:
                self.forwarded_store[copied.id] = copied
            if self.crash_first_forward == "lands-ok" and not self.crashed_once:
                self.crashed_once = True
                return SimpleNamespace(updates=[])
            return response
        return await super().__call__(request)


@pytest.mark.parametrize(
    "shape",
    [
        "first-rich",
        "non-first-rich",
        "middle-rich",
        "all-rich",
        "repost-non-first-rich",
        "volatile-refs",
    ],
)
def test_eligible_unprotected_rich_album_forwards_natively(
    config_env, monkeypatch, run_json, shape
):
    clone = seed_clone()
    fwd = types.MessageFwdHeader(date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    if shape == "first-rich":
        items = [
            message(2, grouped_id=77, message="", rich_message=slideshow()),
            message(3, grouped_id=77, message="cap", media=_photo_media()),
        ]
    elif shape == "non-first-rich":
        items = [
            message(2, grouped_id=77, message="cap", media=_photo_media()),
            message(3, grouped_id=77, message="", rich_message=slideshow()),
        ]
    elif shape == "middle-rich":
        items = [
            message(2, grouped_id=77, message="first", media=_photo_media(101)),
            message(3, grouped_id=77, message="", rich_message=slideshow()),
            message(4, grouped_id=77, message="third", media=_doc_media(201)),
        ]
    elif shape == "all-rich":
        items = [
            message(2, grouped_id=77, message="", rich_message=slideshow()),
            message(3, grouped_id=77, message="", rich_message=_alt_slideshow()),
        ]
    elif shape == "repost-non-first-rich":
        items = [
            message(
                2, grouped_id=77, message="cap", media=_photo_media(), fwd_from=fwd
            ),
            message(
                3, grouped_id=77, message="", rich_message=slideshow(), fwd_from=fwd
            ),
        ]
    else:
        items = [
            message(2, grouped_id=77, message="cap", media=_photo_media()),
            message(3, grouped_id=77, message="", rich_message=slideshow()),
        ]

    def rotate_refs(copies):
        if shape != "volatile-refs":
            return copies
        copies[0].media.photo.file_reference = b"rotated"
        copies[0].media.photo.access_hash = 999888
        copies[1].rich_message.documents[0].file_reference = b"rotated-doc"
        return copies

    client = RichAlbumClient(items, mutate_batch=rotate_refs)
    make_session_fake(monkeypatch, client)

    result = run_json(["clone", "sync", "@source", "--json"])
    assert result["sync"]["forwarded"] == len(items)
    assert result["sync"]["reuploaded"] == 0
    assert result["sync"]["snapshots"] == 0
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    assert forwards[0].id == [item.id for item in items]
    assert forwards[0].drop_author is (shape != "repost-non-first-rich")
    saved = state.load(clone.clone_id)
    assert saved is not None
    assert saved.cursor == items[-1].id
    assert saved.id_map == {item.id: idx + 2 for idx, item in enumerate(items)}
    assert not saved.send_intents


def test_rich_album_forum_placement_non_first_rich(config_env, monkeypatch, run_json):
    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(10, 1002)
    state.save(clone)
    topic_header = types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True)
    items = [
        message(
            2,
            grouped_id=77,
            message="lead",
            media=_photo_media(),
            reply_to=topic_header,
        ),
        message(3, grouped_id=77, message="", rich_message=slideshow()),
    ]
    client = RichForumAlbumClient(items)
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    result = run_json(["clone", "sync", "@source", "--json"])
    assert result["sync"]["forwarded"] == 2
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    assert forwards[0].id == [2, 3]
    assert forwards[0].top_msg_id == 1002
    saved = state.load(clone.clone_id)
    assert saved is not None
    assert saved.id_map == {2: 1003, 3: 1004}


def test_non_first_rich_album_never_coalesces_with_plain_neighbors(
    config_env, monkeypatch, run_json
):
    seed_clone()
    items = [
        message(2, message="before"),
        message(3, grouped_id=77, message="lead", media=_photo_media()),
        message(4, grouped_id=77, message="", rich_message=slideshow()),
        message(5, message="after"),
    ]
    client = RichAlbumClient(items)
    make_session_fake(monkeypatch, client)

    result = run_json(["clone", "sync", "@source", "--json"])
    assert result["sync"]["forwarded"] == 4
    batches = [
        list(r.id)
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert batches == [[2], [3, 4], [5]]


@pytest.mark.parametrize(
    "damage",
    [
        "rich-stripped",
        "rich-block-changed",
        "rich-incomplete",
        "order-swapped",
        "ungrouped-all",
        "ungrouped-one",
        "split-groups",
        "plain-media-dropped",
        "plain-caption-changed",
        "dest-ids-reversed",
        "readback-out-of-order",
        "readback-truncated",
    ],
)
def test_rich_album_readback_damage_fails_closed_without_fallback(
    config_env, monkeypatch, run_json, damage
):
    clone = seed_clone()
    items = [
        message(2, grouped_id=77, message="lead", media=_photo_media()),
        message(3, grouped_id=77, message="", rich_message=slideshow()),
    ]

    def corrupt(copies):
        if damage == "rich-stripped":
            copies[1].rich_message = None
        elif damage == "rich-block-changed":
            copies[1].rich_message.documents[0].size += 1
        elif damage == "rich-incomplete":
            copies[1].rich_message.part = True
        elif damage == "order-swapped":
            first_id, second_id = copies[0].id, copies[1].id
            copies = [copies[1], copies[0]]
            copies[0].id, copies[1].id = first_id, second_id
        elif damage == "ungrouped-all":
            copies[0].grouped_id = None
            copies[1].grouped_id = None
        elif damage == "ungrouped-one":
            copies[1].grouped_id = None
        elif damage == "split-groups":
            copies[1].grouped_id = copies[0].grouped_id + 1
        elif damage == "plain-media-dropped":
            copies[0].media = None
        elif damage == "plain-caption-changed":
            copies[0].message = "altered"
        return copies

    client = RichAlbumClient(
        items,
        mutate_batch=corrupt,
        reverse_confirm_ids=damage == "dest-ids-reversed",
        reverse_readback=damage == "readback-out-of-order",
        truncate_readback=damage == "readback-truncated",
    )
    make_session_fake(monkeypatch, client)

    args = ["clone", "sync", "@source", "--json"]
    result = run_json(args, code=2)
    assert "RichMessage" in result["error"]["message"]
    assert not any(
        isinstance(
            r,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        )
        for r in client.requests
    )
    saved = state.load(clone.clone_id)
    assert saved is not None
    assert saved.cursor == 0 and saved.id_map == {}
    assert saved.send_intents["posts"]["sources"] == [2, 3]

    if damage not in (
        "dest-ids-reversed",
        "readback-out-of-order",
        "readback-truncated",
    ):
        retry = run_json(args, code=2)
        assert "RichMessage" in retry["error"]["message"]
        assert forwarded_ids(client.requests) == [2, 3]


@pytest.mark.parametrize("loss", ["topic-lost", "wrong-topic", "ordinary-reply"])
def test_rich_album_forum_topic_loss_fails_closed(
    config_env, monkeypatch, run_json, loss
):
    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(10, 1002)
    state.save(clone)
    topic_header = types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True)
    items = [
        message(
            2,
            grouped_id=77,
            message="lead",
            media=_photo_media(),
            reply_to=topic_header,
        ),
        message(3, grouped_id=77, message="", rich_message=slideshow()),
    ]

    def misplace(copies):
        copies[1].reply_to = (
            None
            if loss == "topic-lost"
            else types.MessageReplyHeader(
                reply_to_msg_id=1002 if loss == "ordinary-reply" else 999,
                forum_topic=loss != "ordinary-reply",
            )
        )
        return copies

    client = RichForumAlbumClient(items, mutate_batch=misplace)
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    args = ["clone", "sync", "@source", "--json"]
    result = run_json(args, code=2)
    assert "RichMessage" in result["error"]["message"]
    retry = run_json(args, code=2)
    assert "RichMessage" in retry["error"]["message"]
    assert forwarded_ids(client.requests) == [2, 3]
    assert state.load(clone.clone_id).id_map == {}


def test_rich_album_forward_refusal_never_falls_back(config_env, monkeypatch, capsys):
    clone = seed_clone()
    items = [
        message(2, grouped_id=77, message="lead", media=_photo_media()),
        message(3, grouped_id=77, message="", rich_message=slideshow()),
    ]
    client = RichAlbumClient(
        items,
        forward_error=telethon_errors.ChatForwardsRestrictedError(request=None),
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) != 0
    capsys.readouterr()
    assert forwarded_ids(client.requests) == [2, 3]
    assert not any(
        isinstance(
            r,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        )
        for r in client.requests
    )
    assert not client.downloads
    assert state.load(clone.clone_id).id_map == {}


def test_all_rich_album_swapped_order_fails_closed(config_env, monkeypatch, run_json):
    clone = seed_clone()
    items = [
        message(2, grouped_id=77, message="", rich_message=slideshow()),
        message(3, grouped_id=77, message="", rich_message=_alt_slideshow()),
    ]

    def swap(copies):
        first_id, second_id = copies[0].id, copies[1].id
        copies = [copies[1], copies[0]]
        copies[0].id, copies[1].id = first_id, second_id
        return copies

    client = RichAlbumClient(items, mutate_batch=swap)
    make_session_fake(monkeypatch, client)

    args = ["clone", "sync", "@source", "--json"]
    result = run_json(args, code=2)
    assert "RichMessage" in result["error"]["message"]
    retry = run_json(args, code=2)
    assert "RichMessage" in retry["error"]["message"]
    assert forwarded_ids(client.requests) == [2, 3]
    assert state.load(clone.clone_id).id_map == {}


def test_discussion_threaded_rich_album_fails_before_send(
    config_env, monkeypatch, run_json
):
    from tests.fakes.clone import anchor
    from tests.test_cli_clone_sync_comments import GroupInputClient, seed_comments_clone

    clone = seed_comments_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)
    client = GroupInputClient(
        [message(2)],
        [
            anchor(10, 2),
            message(
                12,
                chat=55,
                grouped_id=88,
                message="lead",
                media=_photo_media(),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
            ),
            message(13, chat=55, grouped_id=88, message="", rich_message=slideshow()),
        ],
    )
    client.anchor_ids = {20: 500}
    client.destination_last_id = 20
    client.group_last_id = 500
    make_session_fake(monkeypatch, client)

    result = run_json(["clone", "sync", "@source", "--json"], code=2)
    assert "RichMessage" in result["error"]["message"]
    assert not any(
        isinstance(
            r,
            (
                functions.messages.ForwardMessagesRequest,
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        )
        for r in client.requests
    )
    assert state.load(clone.clone_id).discussion_id_map == {}


@pytest.mark.parametrize(
    "case",
    [
        "protected-source",
        "protected-first",
        "protected-non-first-rich",
        "reply-in-leg",
        "reply-foreign",
        "reply-forum-thread",
        "incomplete-non-first-rich",
    ],
)
def test_ineligible_or_protected_rich_album_fails_before_send(
    config_env, monkeypatch, run_json, case
):
    is_forum = case == "reply-forum-thread"
    clone = seed_clone(
        kind="forum" if is_forum else "broadcast",
        title="Forum chat" if is_forum else "Source channel",
    )
    if is_forum:
        clone.record_topic(10, 1000)
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)

    rich = slideshow()
    if case == "incomplete-non-first-rich":
        rich.part = True
    reply_header = None
    if case == "reply-in-leg":
        reply_header = types.MessageReplyHeader(reply_to_msg_id=1)
    elif case == "reply-foreign":
        reply_header = types.MessageReplyHeader(
            reply_to_msg_id=88, reply_to_peer_id=types.PeerChannel(777)
        )
    elif case == "reply-forum-thread":
        reply_header = types.MessageReplyHeader(
            reply_to_msg_id=1, reply_to_top_id=10, forum_topic=True
        )

    items = [
        message(
            2,
            grouped_id=77,
            message="lead",
            media=_photo_media(),
            noforwards=case == "protected-first",
            reply_to=reply_header,
        ),
        message(
            3,
            grouped_id=77,
            message="",
            rich_message=rich,
            noforwards=case == "protected-non-first-rich",
        ),
    ]
    client = RichAlbumClient(items, forum=is_forum)
    client.destination_last_id = 1001
    client.source.noforwards = case == "protected-source"
    make_session_fake(monkeypatch, client)

    result = run_json(["clone", "sync", "@source", "--json"], code=2)
    assert "RichMessage" in result["error"]["message"]
    assert not any(
        isinstance(
            r,
            (
                functions.messages.ForwardMessagesRequest,
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        )
        for r in client.requests
    )
    assert not client.downloads
    saved = state.load(clone.clone_id)
    assert saved is not None
    assert saved.cursor == 1 and saved.id_map == {1: 1001}
    assert not saved.send_intents


@pytest.mark.parametrize(
    "mode",
    [
        "lands-ok",
        "never-left",
        "lands-partial",
        "lands-split-group",
        "lands-swapped-order",
        "lands-damaged-rich",
    ],
)
def test_rich_album_crash_recovery(config_env, monkeypatch, capsys, mode):
    clone = seed_clone()
    items = [
        message(2, grouped_id=77, message="lead", media=_photo_media()),
        message(3, grouped_id=77, message="", rich_message=slideshow()),
    ]

    def mutate(copies):
        if mode == "lands-split-group":
            copies[1].grouped_id = copies[0].grouped_id + 1
        elif mode == "lands-swapped-order":
            first_id, second_id = copies[0].id, copies[1].id
            copies = [copies[1], copies[0]]
            copies[0].id, copies[1].id = first_id, second_id
        elif mode == "lands-damaged-rich":
            copies[1].rich_message = None
        return copies

    crash_kind = (
        "lands-damaged"
        if mode in ("lands-split-group", "lands-swapped-order", "lands-damaged-rich")
        else mode
    )
    client = RichAlbumClient(
        items,
        mutate_batch=mutate,
        crash_first_forward=crash_kind,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) != 0
    capsys.readouterr()
    interrupted = state.load(clone.clone_id)
    assert interrupted is not None
    assert interrupted.send_intents["posts"]["sources"] == [2, 3]
    assert len(interrupted.send_intents["posts"]["rich_digest"]) == 64

    code = main(["clone", "sync", "@source", "--json"])
    err = capsys.readouterr().err
    saved = state.load(clone.clone_id)
    assert saved is not None

    if mode == "lands-ok":
        assert code == 0
        assert "adopted 2 message" in err
        assert saved.id_map == {2: 2, 3: 3}
        assert saved.cursor == 3
        assert not saved.send_intents
        assert forwarded_ids(client.requests) == [2, 3]
    elif mode == "never-left":
        assert code == 0
        assert saved.id_map == {2: 2, 3: 3}
        assert saved.cursor == 3
        assert not saved.send_intents
        assert forwarded_ids(client.requests) == [2, 3, 2, 3]
    else:
        assert code == 2
        assert saved.id_map == {}
        assert saved.cursor == 0
        assert saved.send_intents["posts"]["sources"] == [2, 3]
        assert forwarded_ids(client.requests) == [2, 3]
        if mode == "lands-partial":
            assert "unexpected tail" in json.loads(err)["error"]["message"]
        else:
            assert "RichMessage" in json.loads(err)["error"]["message"]


def test_rich_album_forum_crash_recovery_adopts_ordered_group(
    config_env, monkeypatch, capsys
):
    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(10, 1002)
    state.save(clone)
    topic_header = types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True)
    items = [
        message(
            2,
            grouped_id=77,
            message="lead",
            media=_photo_media(),
            reply_to=topic_header,
        ),
        message(3, grouped_id=77, message="", rich_message=slideshow()),
    ]
    client = RichForumAlbumClient(items, crash_first_forward="lands-ok")
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2
    capsys.readouterr()

    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert "adopted 2 message" in capsys.readouterr().err
    saved = state.load(clone.clone_id)
    assert saved is not None
    assert saved.id_map == {2: 1003, 3: 1004}
    assert saved.cursor == 3
    assert not saved.send_intents
    assert forwarded_ids(client.requests) == [2, 3]


@pytest.mark.parametrize(
    ("intent", "valid"),
    [
        (
            {
                "kind": "batch",
                "sources": [2, 3],
                "random_ids": [11, 22],
                "rich_digest": "a" * 64,
            },
            True,
        ),
        (
            {"kind": "edit", "sources": [2, 3], "rich_digest": "a" * 64},
            False,
        ),
        (
            {"kind": "batch", "sources": [3, 2], "rich_digest": "a" * 64},
            False,
        ),
        (
            {"kind": "batch", "sources": [2, 2], "rich_digest": "a" * 64},
            False,
        ),
        (
            {"kind": "batch", "sources": [2, 3], "rich_digest": "not-hex"},
            False,
        ),
    ],
)
def test_state_validates_rich_album_send_intent(config_env, intent, valid):
    clone = seed_clone()
    clone.send_intents["posts"] = intent
    state.save(clone)
    if valid:
        loaded = state.load(clone.clone_id)
        assert loaded is not None
        assert loaded.send_intents["posts"] == intent
    else:
        with pytest.raises(PolicyError, match="invalid"):
            state.load(clone.clone_id)
