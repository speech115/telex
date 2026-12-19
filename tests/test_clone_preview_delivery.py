from copy import deepcopy

import pytest
from telethon import errors
from telethon.tl import functions as f, types as t

from telex.clone import state
from tests.conftest import make_session_fake
from tests.fakes.clone import message, seed_clone
from tests.test_cli_clone_verify import _real_doc, _real_photo, _verify
from tests.test_clone_interactive_forward import InteractiveClient


def preview():
    return t.MessageReplyHeader(
        reply_from=t.MessageFwdHeader(date=None, from_name="Original"),
        quote_text="excerpt",
        reply_media=_real_photo(44, 320, 240),
    )


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "document",
        "foreign",
        "foreign_changed",
        "restricted",
        "missing",
        "swapped",
        "quote",
        "refused",
        "flood",
        "protected",
        "ttl",
        "read_error",
    ],
)
def test_preview_delivery(config_env, monkeypatch, run_json, case):
    clone = seed_clone()
    header = preview()
    if case.startswith("foreign"):
        header.reply_to_peer_id = t.PeerChat(456)
        header.reply_to_msg_id = 321
    if case == "document":
        header.reply_media = _real_doc(66)
    if case == "ttl":
        header.reply_media.ttl_seconds = 5

    def readback(item):
        h = deepcopy(header)
        (
            getattr(h.reply_media, "photo", None) or h.reply_media.document
        ).file_reference = b"renewed"
        if case == "foreign_changed":
            h.reply_to_msg_id += 1
        if case == "swapped":
            h.reply_media.photo.id += 1
        if case == "quote":
            h.quote_text = "changed"
        item.reply_to = None if case == "missing" else h
        return item

    class Client(InteractiveClient):
        async def get_messages(self, entity, limit=None, ids=None):
            if ids and entity is self.destination and case == "read_error":
                raise errors.MessageIdInvalidError(None)
            return await super().get_messages(entity, limit=limit, ids=ids)

    error = {
        "restricted": errors.ChatForwardsRestrictedError(None),
        "refused": errors.MessageIdInvalidError(None),
        "flood": errors.FloodWaitError(None, capture=81),
    }.get(case)
    client = Client(
        [message(2, message="body", reply_to=header)],
        protected=case == "protected",
        forward_error=error,
        mutate_readback=readback,
    )
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--json"]
    report = run_json(
        args,
        code={
            "ok": 0,
            "restricted": 1,
            "document": 0,
            "foreign": 0,
            "flood": 5,
            "read_error": 1,
        }.get(case, 2),
    )
    if case in {"missing", "swapped", "quote", "read_error", "foreign_changed"}:
        if case == "missing":
            assert "reply preview" in report["error"]["message"]
        saved = state.load(clone.clone_id)
        assert saved is not None and not saved.id_map and saved.send_intents
        run_json(args, code=0 if case == "read_error" else 2)
    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    texts = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    assert len(forwards) == int(case not in {"protected", "ttl"})
    assert not client.downloads
    if case in {"refused", "protected", "ttl"}:
        assert len(texts) == 1 and "excerpt" in texts[0].message
        assert (
            report["sync"]["quote_flattened"][0]["reply_media"] == "MessageMediaPhoto"
        )
    else:
        assert not texts
    if case == "ok":
        assert (
            report["sync"]["forwarded"] == 1 and not report["sync"]["quote_flattened"]
        )


def test_verify_preserved_detached_preview(config_env, monkeypatch, run_json):
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="body", reply_to=preview())],
        [message(20, message="body", reply_to=preview())],
    )
    assert not report["expected_degradations"]


@pytest.mark.parametrize("case", ["same", "swapped", "new_ids", "mixed", "partial"])
def test_album_same_dimensions(config_env, monkeypatch, run_json, case):
    def album(first, ids):
        return [
            message(
                first + i,
                chat=123 if first == 2 else 999,
                message="",
                grouped_id=first,
                media=_real_photo(uid, 800, 600),
            )
            for i, uid in enumerate(ids)
        ]

    ids = {
        "same": [10, 11, 12],
        "swapped": [11, 10, 12],
        "new_ids": [21, 22, 23],
        "mixed": [11, 10, 23],
        "partial": [10, 11, 23],
    }[case]
    reordered = case in {"swapped", "mixed"}
    report = _verify(
        monkeypatch,
        run_json,
        album(2, [10, 11, 12]),
        album(20, ids),
        mapped=((2, 20), (3, 21), (4, 22)),
        code=2 if reordered else 0,
    )
    assert (
        any(m.get("reason") == "item_order_mismatch" for m in report["mismatches"])
        == reordered
    )


@pytest.mark.parametrize("loss", [False, True])
def test_preview_on_photo_caption(config_env, monkeypatch, run_json, loss):
    seed_clone()
    header = preview()

    def readback(item):
        item.reply_to = deepcopy(header)
        if loss:
            item.media.photo.id += 1
        return item

    client = InteractiveClient(
        [
            message(
                2, message="caption", media=_real_photo(55, 800, 600), reply_to=header
            )
        ],
        mutate_readback=readback,
    )
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"], code=2 if loss else 0)
    assert (
        sum(isinstance(r, f.messages.ForwardMessagesRequest) for r in client.requests)
        == 1
    )
    assert not client.downloads


@pytest.mark.parametrize("wrong", [False, True])
def test_detached_forum_preview(config_env, monkeypatch, run_json, wrong):
    from tests.test_clone_interactive_forward import InteractiveForumClient

    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(2, 1002)
    clone.cursor = 2
    state.save(clone)
    header = preview()
    header.forum_topic = True
    header.reply_to_msg_id = 2

    def readback(item):
        item.reply_to = deepcopy(header)
        item.reply_to.reply_to_msg_id = 1003 if wrong else 1002
        return item

    client = InteractiveForumClient(
        [message(3, message="body", reply_to=header)], mutate_readback=readback
    )
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"], code=2 if wrong else 0)
    assert [
        r.top_msg_id
        for r in client.requests
        if isinstance(r, f.messages.ForwardMessagesRequest)
    ] == [1002]
    saved = state.load(clone.clone_id)
    assert saved is not None and bool(saved.id_map) != wrong


@pytest.mark.parametrize("nested", [False, True])
def test_verify_forum_preview_uses_mapped_topic(
    config_env, monkeypatch, run_json, nested
):
    def post(i, topic):
        header = preview()
        header.forum_topic = True
        header.reply_to_msg_id = topic
        if nested and i == 60:
            header.reply_to_msg_id = 49
            header.reply_to_top_id = topic
        return message(
            i,
            chat=123 if i == 6 else 999,
            message="body",
            reply_to=header,
            from_id=t.PeerUser(88),
            fwd_from=None
            if i == 6
            else t.MessageFwdHeader(date=None, from_id=t.PeerUser(88)),
        )

    _verify(
        monkeypatch,
        run_json,
        [post(6, 5)],
        [post(60, 50)],
        mapped=((6, 60),),
        topics=((5, 50),),
        code=2 if nested else 0,
        kind="forum",
    )


@pytest.mark.parametrize(
    "case", ["missing", "wrong", "stripped", "sender", "style", "renewed"]
)
def test_verify_damaged_preview(config_env, monkeypatch, run_json, case):
    source = preview()
    source.quote_entities = [t.MessageEntityBold(0, 4)]
    copied = deepcopy(source)
    if case == "missing":
        copied = None
    elif case == "wrong":
        copied.reply_media.photo.id += 1
    elif case == "stripped":
        copied.reply_media = None
    elif case == "sender":
        copied.reply_from.from_name = "Changed"
    elif case == "style":
        copied.quote_entities = []
    else:
        copied.reply_media.photo.file_reference = b"fresh"
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="body", reply_to=source)],
        [message(20, message="body", reply_to=copied)],
        code=0 if case == "renewed" else 2,
    )
    assert bool(report["mismatches"]) == (case != "renewed")


@pytest.mark.parametrize(
    "case", ["same", "stripped", "moved", "nested_order", "broken_group"]
)
def test_verify_album_with_nested_slideshow(config_env, monkeypatch, run_json, case):
    from tests.test_clone_rich_layout import slideshow

    def album(first):
        return [
            message(
                first + i,
                chat=123 if first == 2 else 999,
                message="",
                grouped_id=first,
                media=_real_photo(70 + i, 800, 600),
                rich_message=slideshow() if i == 1 else None,
            )
            for i in range(3)
        ]

    copied = album(20)
    if case == "stripped":
        copied[1].rich_message = None
    elif case == "moved":
        copied[0].rich_message, copied[1].rich_message = copied[1].rich_message, None
    elif case == "nested_order":
        copied[1].rich_message.blocks[0].items.reverse()
    elif case == "broken_group":
        copied[1].grouped_id = None
    report = _verify(
        monkeypatch,
        run_json,
        album(2),
        copied,
        mapped=((2, 20), (3, 21), (4, 22)),
        code=0 if case == "same" else 2,
    )
    fields = {item["field"] for item in report["mismatches"]}
    assert fields == (
        set()
        if case == "same"
        else {"album" if case == "broken_group" else "rich_message"}
    )


@pytest.mark.parametrize("case", ["kept", "removed", "added", "swapped"])
def test_verify_album_nonleading_preview(config_env, monkeypatch, run_json, case):
    def album(first, header):
        return [
            message(
                first + i,
                chat=123 if first == 2 else 999,
                message="",
                grouped_id=first,
                media=_real_photo(10 + i, 800, 600),
                reply_to=header if i else None,
            )
            for i in range(2)
        ]

    copied = preview()
    if case == "swapped":
        copied.reply_media.photo.id += 1
    report = _verify(
        monkeypatch,
        run_json,
        album(2, None if case == "added" else preview()),
        album(20, None if case == "removed" else copied),
        mapped=((2, 20), (3, 21)),
        code=0 if case == "kept" else 2,
    )
    assert {m["source_id"] for m in report["mismatches"]} == (
        set() if case == "kept" else {3}
    )


def test_verify_rich_preview_offset(config_env, monkeypatch, run_json):
    original = preview()
    original.quote_text = None
    original.quote_rich = [t.TextBold(t.TextPlain("excerpt"))]
    original.quote_offset = 2
    copied = deepcopy(original)
    copied.quote_offset = 12
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="body", reply_to=original)],
        [message(20, message="body", reply_to=copied)],
        code=2,
    )
    assert [m["field"] for m in report["mismatches"]] == ["reply_quote_offset"]


@pytest.mark.parametrize("case", ["deleted", "album"])
def test_wrong_parent(config_env, monkeypatch, run_json, case):
    def posts(first):
        album = case == "album"
        return [
            message(
                first + i,
                message="body",
                grouped_id=first if album else None,
                reply_to=t.MessageReplyHeader(reply_to_msg_id=1 if first == 2 else 20)
                if i and (not album or first == 20)
                else None,
            )
            for i in range(2)
        ]

    report = _verify(
        monkeypatch, run_json, posts(2), posts(20), mapped=((2, 20), (3, 21)), code=2
    )
    assert any(m["field"] == "reply_to" for m in report["mismatches"])


def test_repeated_album_parent(config_env, monkeypatch, run_json):
    def posts(start):
        return [
            message(
                start + i,
                message="body",
                grouped_id=start if i else None,
                reply_to=t.MessageReplyHeader(reply_to_msg_id=start)
                if i == 1 or (i == 2 and start == 20)
                else None,
            )
            for i in range(3)
        ]

    _verify(
        monkeypatch, run_json, posts(2), posts(20), mapped=((2, 20), (3, 21), (4, 22))
    )
