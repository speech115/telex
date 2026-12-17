"""Read-back contracts for slideshow posts and nested formatting."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes import messages
from tests.fakes.clone import CloneSyncClient, message, poll_media, seed_clone
from tests.test_cli_clone_verify import _verify
from tgcli.clone import state


def slideshow():
    caption = types.PageCaption(types.TextEmpty(), types.TextEmpty())
    return types.RichMessage(
        blocks=[
            types.PageBlockSlideshow(
                [types.PageBlockVideo(i, caption) for i in (11, 12, 13)], caption
            ),
            types.PageBlockParagraph(types.TextBold(types.TextPlain("Title"))),
            types.PageBlockBlockquote(types.TextPlain("Quote"), types.TextEmpty()),
            types.PageBlockParagraph(
                types.TextSpoiler(
                    types.TextBold(
                        types.TextAutoUrl(types.TextPlain("https://example.org"))
                    )
                )
            ),
        ],
        photos=[],
        documents=[
            messages.document(id=i, size=100, mime_type="video/mp4")
            for i in (11, 12, 13)
        ],
    )


@pytest.mark.parametrize(
    "loss",
    [
        "plain",
        "style",
        "order",
        "attachment",
        "caption",
        "spoiler",
        "quote",
        "url",
        "rtl",
        "wrong-file",
        "empty-file",
        "size",
        "mime",
        "unchanged",
    ],
)
def test_rich_layout(config_env, monkeypatch, run_json, loss):
    original = slideshow()
    copy = deepcopy(original)
    slides = copy.blocks[0].items
    match loss:
        case "plain":
            copy = None
        case "style":
            copy.blocks[1].text = types.TextPlain("Title")
        case "order":
            slides.reverse()
        case "attachment":
            copy.documents.pop()
        case "caption":
            slides[1].caption = types.PageCaption(
                types.TextPlain("Changed"), types.TextEmpty()
            )
        case "spoiler":
            copy.blocks[3].text = copy.blocks[3].text.text
        case "quote":
            copy.blocks[2] = types.PageBlockParagraph(types.TextPlain("Quote"))
        case "url":
            copy.blocks[3].text.text.text = types.TextPlain("https://example.org")
        case "rtl":
            copy.rtl = True
        case "empty-file":
            copy.documents[1] = types.DocumentEmpty(12)
        case "size":
            copy.documents[1].size += 1
        case "mime":
            copy.documents[1].mime_type = "application/octet-stream"
        case "wrong-file":
            copy.documents[1].id = 99
        case "unchanged":
            copy.documents.reverse()
            copy.documents[0].file_reference = b"fresh"
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="", rich_message=original)],
        [
            message(
                20,
                message="" if copy else "Title Quote Вложения: video, video, video",
                rich_message=copy,
            )
        ],
        code=0 if loss == "unchanged" else 2,
    )
    if loss != "unchanged":
        assert report["mismatches"][0]["field"] == "rich_message"


@pytest.mark.parametrize(
    "media",
    [
        poll_media(),
        types.MessageMediaPaidMedia(stars_amount=5, extended_media=[]),
        types.MessageMediaWebPage(
            types.WebPage(
                id=1,
                url="https://example.org",
                display_url="example.org",
                hash=1,
                title="Title",
            )
        ),
    ],
)
def test_visible_media_cannot_pass_as_plain_text(
    config_env, monkeypatch, run_json, media
):
    _verify(
        monkeypatch,
        run_json,
        [message(2, message="body", media=media)],
        [message(20, message="body")],
        code=2,
    )


class RichClient(CloneSyncClient):
    damaged = False

    async def get_messages(self, entity, limit=None, ids=None):
        if entity is self.destination and self.destination_last_id > 1:
            return [
                message(
                    2,
                    chat=999,
                    message="",
                    rich_message=None if self.damaged else slideshow(),
                )
            ]
        return await super().get_messages(entity, limit=limit)


@pytest.mark.parametrize("case", ["ok", "protected", "damaged"])
def test_forward_then_read_back(config_env, monkeypatch, run_json, case):
    clone = seed_clone()
    client = RichClient([message(2, message="", rich_message=slideshow())])
    client.source.noforwards = case == "protected"
    client.damaged = case == "damaged"
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--json"]
    result = run_json(args, code=0 if case == "ok" else 2)
    if case != "ok":
        assert "RichMessage" in result["error"]["message"]
    if case == "damaged":
        run_json(args, code=2)
    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == int(case != "protected")
    if forwards:
        assert forwards[0].drop_author and forwards[0].id == [2]
    saved = state.load(clone.clone_id)
    assert saved.cursor == (2 if case == "ok" else 0)


def manual_card():
    return types.MessageMediaWebPage(
        types.WebPage(
            id=1,
            url="https://example.org/card",
            display_url="example.org",
            hash=0,
            title="Original",
            photo=types.PhotoEmpty(1),
        ),
        manual=True,
    )


def test_manual_preview_without_size_flags(config_env, monkeypatch, run_json):
    from tests.fakes.clone import CloneReuploadClient

    seed_clone()
    client = CloneReuploadClient(
        [message(2, media=manual_card(), message="https://example.org/other")],
        protected=True,
    )
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"])
    [request] = [
        r for r in client.requests if isinstance(r, functions.messages.SendMediaRequest)
    ]
    assert request.media.url == "https://example.org/card"


@pytest.mark.parametrize("missing", ["photo", "title", "url"])
def test_preview_contents(config_env, monkeypatch, run_json, missing):
    card = manual_card()
    setattr(
        card.webpage, missing, None if missing != "url" else "https://wrong.example"
    )
    _verify(
        monkeypatch,
        run_json,
        [message(2, media=manual_card(), message="same")],
        [message(20, media=card, message="same")],
        code=2,
    )


def test_manual_telegram_card_uses_exact_display_address(
    config_env, monkeypatch, run_json
):
    from tests.fakes.clone import CloneReuploadClient

    seed_clone()
    media = manual_card()
    media.webpage.url = "http://t.me/example_bot"
    media.webpage.display_url = "t.me/example_bot"
    client = CloneReuploadClient(
        [message(2, media=media, message="unrelated")], protected=True
    )
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"])
    [request] = [
        r for r in client.requests if isinstance(r, functions.messages.SendMediaRequest)
    ]
    assert request.media.url == "t.me/example_bot"
    assert not request.media.optional


def test_verify_reports_missing_parent_only_with_complete_history(
    config_env, monkeypatch, run_json
):
    src = message(
        2, message="same", reply_to=types.MessageReplyHeader(reply_to_msg_id=1)
    )
    report = _verify(monkeypatch, run_json, [src], [message(20, message="same")])
    assert report["expected_degradations"] == [
        {
            "leg": "posts",
            "source_id": 2,
            "parent_id": 1,
            "reason": "reply_parent_unavailable",
        }
    ]
    sampled = run_json(["clone", "verify", "@source", "--limit", "1", "--json"])
    assert not sampled["expected_degradations"]


@pytest.mark.parametrize("damage", ["none", "parent", "blocks"])
def test_rich_reply_must_survive_readback_and_resume(
    config_env, monkeypatch, run_json, damage
):
    from tests.fakes.clone import CloneReuploadClient

    clone = seed_clone()
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)

    class Client(CloneReuploadClient):
        async def get_messages(self, entity, limit=None, ids=None):
            if entity is self.destination and self.destination_last_id == 1002:
                reply = types.MessageReplyHeader(
                    reply_to_msg_id=1001 if damage != "parent" else 777
                )
                return [
                    message(
                        1002,
                        chat=999,
                        message="",
                        rich_message=None if damage == "blocks" else slideshow(),
                        reply_to=reply,
                    )
                ]
            return await super().get_messages(entity, limit=limit)

    client = Client(
        [
            message(
                2,
                message="",
                rich_message=slideshow(),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=1),
            )
        ]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--json"]
    run_json(args, code=0 if damage == "none" else 2)
    if damage != "none":
        run_json(args, code=2)
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    from telethon.extensions import BinaryReader

    wire = BinaryReader(bytes(sent.rich_message)).tgread_object()
    assert isinstance(wire, types.InputRichMessage)
    assert [d.id for d in wire.documents] == [11, 12, 13]
    assert all(isinstance(d, types.InputDocument) for d in wire.documents)
    assert bytes(wire.blocks[0]) == bytes(slideshow().blocks[0])
    assert isinstance(wire.blocks[3].text.text.text, types.TextPlain)
    assert isinstance(
        client.messages[0].rich_message.blocks[3].text.text.text, types.TextAutoUrl
    )
    assert sent.reply_to.reply_to_msg_id == 1001
    assert state.load(clone.clone_id).cursor == (2 if damage == "none" else 1)


@pytest.mark.parametrize(
    "damage", ["empty", "absent", "partial", "poster", "avatar", "article", "inline"]
)
def test_incomplete_rich_source_never_sent(config_env, monkeypatch, run_json, damage):
    clone = seed_clone()
    original = slideshow()
    caption = types.PageCaption(types.TextEmpty(), types.TextEmpty())
    if damage == "poster":
        original.blocks.append(types.PageBlockEmbed(caption, poster_photo_id=88))
    elif damage == "avatar":
        original.blocks.append(
            types.PageBlockEmbedPost("url", 1, 88, "author", None, [], caption)
        )
    elif damage == "article":
        original.blocks.append(
            types.PageBlockRelatedArticles(
                types.TextEmpty(), [types.PageRelatedArticle("url", 1, photo_id=88)]
            )
        )
    elif damage == "inline":
        original.blocks.append(
            types.PageBlockParagraph(types.TextBold(types.TextImage(88, 20, 20)))
        )
    elif damage == "absent":
        original.documents.pop()
    elif damage == "empty":
        original.documents[0] = types.DocumentEmpty(11)
    else:
        original.part = True
    client = RichClient([message(2, message="", rich_message=original)])
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"], code=2)
    assert not any(
        isinstance(r, functions.messages.ForwardMessagesRequest)
        for r in client.requests
    )
    saved = state.load(clone.clone_id)
    assert not saved.send_intents and not saved.id_map
    result = _verify(
        monkeypatch,
        run_json,
        [message(2, message="", rich_message=original)],
        [message(20, chat=999, message="", rich_message=deepcopy(original))],
        code=2,
    )
    assert any(m["field"] == "rich_message" for m in result["mismatches"])


def test_rich_placement_only_in_forum(config_env, monkeypatch, run_json):
    from tests.test_clone_interactive_forward import InteractiveForumClient

    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(10, 1002)
    state.save(clone)
    msg = message(
        2,
        message="",
        rich_message=slideshow(),
        reply_to=types.MessageReplyHeader(reply_to_msg_id=10, forum_topic=True),
    )
    client = InteractiveForumClient([msg])
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--json"])
    assert report["sync"]["forwarded"] == 1
    assert any(
        isinstance(r, functions.messages.ForwardMessagesRequest)
        and r.top_msg_id == 1002
        for r in client.requests
    )


@pytest.mark.parametrize("wrong", [False, True])
def test_rich_reply_to_comment(config_env, monkeypatch, run_json, wrong):
    from tests.test_cli_clone_sync_comments import GroupInputClient, seed_comments_clone

    clone = seed_comments_clone()
    clone.record_discussion_mapping(12, 501)
    clone.discussion_cursor = 12
    state.save(clone)

    class Client(GroupInputClient):
        async def get_messages(self, entity, limit=None, ids=None):
            if ids is not None and entity is self.destination:
                return [
                    message(
                        ids[0],
                        message="",
                        rich_message=slideshow(),
                        reply_to=types.MessageReplyHeader(
                            reply_to_msg_id=501,
                            reply_to_peer_id=types.PeerChannel(887 if wrong else 888),
                        ),
                    )
                ]
            return await super().get_messages(entity, limit=limit)

    item = message(
        2,
        message="",
        rich_message=slideshow(),
        reply_to=types.MessageReplyHeader(
            reply_to_msg_id=12, reply_to_peer_id=types.PeerChannel(55)
        ),
    )
    client = Client([item], [])
    client.group_last_id = 501
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"], code=2 if wrong else 0)
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert (
        sent.reply_to.reply_to_msg_id == 501
        and sent.reply_to.reply_to_peer_id.channel_id == 888
    )
    assert sent.message == "" and sent.entities is None
    assert bool(state.load(clone.clone_id).id_map) == (not wrong)


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "self-peer",
        "protected-peer",
        "protected-target",
        "missing-target",
        "unreachable",
        "send-rejected",
        "quote-rejected",
    ],
)
def test_rich_foreign_reply_unprotected_and_fail_closed(
    config_env, monkeypatch, run_json, case
):
    from tests.fakes.clone import CloneReuploadClient

    clone = seed_clone()
    is_self = case == "self-peer"
    foreign_peer = types.PeerUser(42) if is_self else types.PeerChannel(777)
    foreign_entity = SimpleNamespace(
        id=42 if is_self else 777,
        title="Foreign",
        noforwards=case == "protected-peer",
    )
    quote_entities = [types.MessageEntityBold(offset=0, length=7)]

    class Client(CloneReuploadClient):
        async def get_entity(self, ref):
            if ref == foreign_peer:
                if case == "unreachable":
                    raise telethon_errors.ChannelPrivateError(request=None)
                return foreign_entity
            return await super().get_entity(ref)

        async def get_input_entity(self, ref):
            if ref == foreign_peer:
                return (
                    types.InputPeerSelf()
                    if is_self
                    else types.InputPeerChannel(channel_id=777, access_hash=9)
                )
            return await super().get_input_entity(ref)

        async def get_messages(self, entity, limit=None, ids=None):
            if entity is foreign_entity:
                if ids is not None:
                    if case == "missing-target":
                        return None
                    return message(
                        88,
                        chat=foreign_entity.id,
                        message="excerpt text",
                        noforwards=case == "protected-target",
                    )
                return [message(1, chat=foreign_entity.id)]
            if entity is self.destination and ids is not None:
                return [
                    message(
                        ids[0],
                        chat=999,
                        message="",
                        rich_message=slideshow(),
                        reply_to=types.MessageReplyHeader(
                            reply_to_msg_id=88,
                            reply_to_peer_id=foreign_peer,
                            quote=True,
                            quote_text="excerpt",
                            quote_entities=quote_entities,
                            quote_offset=4,
                        ),
                    )
                ]
            return await super().get_messages(entity, limit=limit)

        async def __call__(self, request):
            if isinstance(request, functions.messages.SendMessageRequest):
                if case == "send-rejected":
                    self.requests.append(request)
                    raise telethon_errors.ChannelPrivateError(request=None)
                if case == "quote-rejected":
                    self.requests.append(request)
                    err = telethon_errors.BadRequestError(
                        request=None, message="QUOTE_TEXT_INVALID"
                    )
                    err.message = "QUOTE_TEXT_INVALID"
                    raise err
            return await super().__call__(request)

    item = message(
        2,
        message="",
        rich_message=slideshow(),
        reply_to=types.MessageReplyHeader(
            reply_to_msg_id=88,
            reply_to_peer_id=foreign_peer,
            quote=True,
            quote_text="excerpt",
            quote_entities=quote_entities,
            quote_offset=4,
        ),
    )
    client = Client([item])
    make_session_fake(monkeypatch, client)
    ok = case in ("ok", "self-peer")
    result = run_json(["clone", "sync", "@source", "--json"], code=0 if ok else 2)
    sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    saved = state.load(clone.clone_id)
    if ok:
        assert len(sends) == 1
        assert sends[0].message == "" and sends[0].entities is None
        assert sends[0].reply_to.reply_to_msg_id == 88
        assert sends[0].reply_to.quote_text == "excerpt"
        assert saved.cursor == 2 and saved.id_map == {2: 2}
    else:
        assert "RichMessage" in result["error"]["message"]
        expected_sends = 1 if case in ("send-rejected", "quote-rejected") else 0
        assert len(sends) == expected_sends
        assert saved.cursor == 0 and not saved.id_map
        if expected_sends == 0:
            assert not saved.send_intents


@pytest.mark.parametrize(
    "loss",
    [
        "top",
        "quote-text",
        "quote-offset",
        "quote-entities",
        "quote-rich",
        "doc-size",
        "doc-mime",
    ],
)
def test_rich_readback_catches_silent_delivery_losses(
    config_env, monkeypatch, run_json, loss
):
    from tests.fakes.clone import CloneReuploadClient

    is_forum = loss == "top"
    clone = seed_clone(
        kind="forum" if is_forum else "broadcast",
        title="Forum chat" if is_forum else "Source",
    )
    if is_forum:
        clone.record_topic(10, 1000)
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)

    rich_quote = [types.TextBold(types.TextPlain("excerpt"))]
    quote_entities = [types.MessageEntityBold(offset=0, length=7)]

    if loss == "top":
        src_reply = types.MessageReplyHeader(
            reply_to_msg_id=1, reply_to_top_id=10, forum_topic=True
        )
        dst_reply = types.MessageReplyHeader(
            reply_to_msg_id=1001, reply_to_top_id=None, forum_topic=True
        )
    elif loss == "quote-rich":
        src_reply = types.MessageReplyHeader(
            reply_to_msg_id=1, quote=True, quote_rich=rich_quote, quote_offset=2
        )
        dst_reply = types.MessageReplyHeader(reply_to_msg_id=1001)
    else:
        src_reply = types.MessageReplyHeader(
            reply_to_msg_id=1,
            quote=True,
            quote_text="excerpt",
            quote_entities=quote_entities,
            quote_offset=4,
        )
        dst_reply = types.MessageReplyHeader(
            reply_to_msg_id=1001,
            quote=loss != "quote-text",
            quote_text=None if loss == "quote-text" else "excerpt",
            quote_entities=None if loss == "quote-entities" else quote_entities,
            quote_offset=0 if loss == "quote-offset" else 4,
        )

    returned_rich = slideshow()
    if loss == "doc-size":
        returned_rich.documents[0].size += 1
    elif loss == "doc-mime":
        returned_rich.documents[0].mime_type = "application/octet-stream"

    class Client(CloneReuploadClient):
        def __init__(self, items):
            super().__init__(items)
            if is_forum:
                self.source.broadcast = False
                self.source.megagroup = True
                self.source.forum = True
                self.destination.broadcast = False
                self.destination.megagroup = True
                self.destination.forum = True

        async def get_messages(self, entity, limit=None, ids=None):
            if entity is self.destination and self.destination_last_id == 1002:
                return [
                    message(
                        1002,
                        chat=999,
                        message="",
                        rich_message=returned_rich,
                        reply_to=dst_reply,
                    )
                ]
            return await super().get_messages(entity, limit=limit)

    client = Client(
        [message(2, message="", rich_message=slideshow(), reply_to=src_reply)]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--json"]
    result = run_json(args, code=2)
    assert "RichMessage" in result["error"]["message"]
    run_json(args, code=2)
    assert state.load(clone.clone_id).cursor == 1


@pytest.mark.parametrize("case", ["ok", "unresolved-mention", "unsupported-block"])
def test_rich_reply_mentions_map_and_unsupported_blocks(
    config_env, monkeypatch, run_json, case
):
    from telethon.extensions import BinaryReader

    from tests.fakes.clone import CloneReuploadClient

    clone = seed_clone()
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)

    def build_rich(*, geo_hash: int = 5):
        blocks = [
            types.PageBlockParagraph(
                types.TextConcat(
                    [
                        types.TextMentionName(types.TextPlain("Alice"), user_id=77),
                        types.TextPlain(" "),
                        types.TextAutoEmail(types.TextPlain("a@example.org")),
                        types.TextPlain(" "),
                        types.TextAutoPhone(types.TextPlain("+1234567")),
                    ]
                )
            ),
            types.PageBlockMap(
                geo=types.GeoPoint(long=2.5, lat=1.5, access_hash=geo_hash),
                zoom=12,
                w=300,
                h=200,
                caption=types.PageCaption(types.TextEmpty(), types.TextEmpty()),
            ),
        ]
        if case == "unsupported-block":
            blocks.append(types.PageBlockUnsupported())
        return types.RichMessage(blocks=blocks, photos=[], documents=[])

    class Client(CloneReuploadClient):
        async def get_input_entity(self, ref):
            if isinstance(ref, types.PeerUser) and ref.user_id == 77:
                if case == "unresolved-mention":
                    raise ValueError("unknown user")
                return types.InputPeerUser(user_id=77, access_hash=555)
            return await super().get_input_entity(ref)

        async def get_messages(self, entity, limit=None, ids=None):
            if entity is self.destination and self.destination_last_id == 1002:
                return [
                    message(
                        1002,
                        chat=999,
                        message="",
                        rich_message=build_rich(geo_hash=999),
                        reply_to=types.MessageReplyHeader(reply_to_msg_id=1001),
                    )
                ]
            return await super().get_messages(entity, limit=limit)

    client = Client(
        [
            message(
                2,
                message="",
                rich_message=build_rich(geo_hash=5),
                reply_to=types.MessageReplyHeader(reply_to_msg_id=1),
            )
        ]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"], code=0 if case == "ok" else 2)
    sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    if case == "ok":
        [sent] = sends
        wire = BinaryReader(bytes(sent.rich_message)).tgread_object()
        assert isinstance(wire, types.InputRichMessage)
        assert [u.user_id for u in wire.users] == [77]
        assert isinstance(wire.blocks[1], types.InputPageBlockMap)
        assert isinstance(wire.blocks[0].text.texts[2], types.TextPlain)
        assert isinstance(wire.blocks[0].text.texts[4], types.TextPlain)
        assert state.load(clone.clone_id).cursor == 2
    else:
        assert not sends
        assert state.load(clone.clone_id).cursor == 1


@pytest.mark.parametrize("case", ["anchor-ok", "unreachable-foreign-in-thread"])
def test_rich_discussion_anchor_and_unreachable_foreign_thread(
    config_env, monkeypatch, run_json, case
):
    from tests.fakes.clone import anchor
    from tests.test_cli_clone_sync_comments import GroupInputClient, seed_comments_clone

    clone = seed_comments_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    class Client(GroupInputClient):
        async def get_messages(self, entity, limit=None, ids=None, **kwargs):
            if ids is not None and entity is self.destination_group:
                return [
                    message(
                        ids[0],
                        chat=888,
                        message="",
                        rich_message=slideshow(),
                        reply_to=types.MessageReplyHeader(reply_to_msg_id=500),
                    )
                ]
            return await super().get_messages(entity, limit=limit, ids=ids, **kwargs)

    reply_header = (
        types.MessageReplyHeader(reply_to_msg_id=10)
        if case == "anchor-ok"
        else types.MessageReplyHeader(
            reply_to_msg_id=88,
            reply_to_peer_id=types.PeerChannel(777),
            reply_to_top_id=10,
        )
    )
    client = Client(
        [message(2)],
        [
            anchor(10, 2),
            message(
                12, chat=55, message="", rich_message=slideshow(), reply_to=reply_header
            ),
        ],
    )
    client.anchor_ids = {20: 500}
    client.destination_last_id = 20
    client.group_last_id = 500
    make_session_fake(monkeypatch, client)
    run_json(
        ["clone", "sync", "@source", "--json"], code=0 if case == "anchor-ok" else 2
    )
    sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    saved = state.load(clone.clone_id)
    if case == "anchor-ok":
        assert len(sends) == 1
        assert sends[0].reply_to.reply_to_msg_id == 500
        assert saved.discussion_id_map == {12: 501}
    else:
        assert not sends
        assert not saved.discussion_id_map


@pytest.mark.parametrize(
    "case", ["post", "reply", "size", "quote", "parent", "missing", "moved"]
)
def test_recover_prior_rich_fingerprint(config_env, monkeypatch, run_json, case):
    clone = seed_clone()
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    digest = (
        "0049c5c81e977ff050272cb4ea33fc1ec232b36d361952c367decaa7aa385ec4"
        if case == "post"
        else "5d2fba9f876c3ccdead77dc4afe9fe12ef23f48df6b5c681f399673ea5e72458"
    )
    clone.send_intents["posts"] = {
        "kind": "batch",
        "sources": [2],
        "random_ids": [44],
        "rich_digest": digest,
    }
    state.save(clone)

    def item(src):
        rich = slideshow()
        if not src and case == "size":
            rich.documents[0].size += 1
        header = (
            None
            if case == "post"
            else types.MessageReplyHeader(
                reply_to_msg_id=(3 if case == "moved" else 1)
                if src
                else (333 if case == "parent" else 1001),
                quote_text="changed" if case == "quote" and not src else None,
            )
        )
        return message(
            2 if src else 1002,
            chat=123 if src else 999,
            message="",
            rich_message=rich,
            reply_to=header,
        )

    class Client(CloneSyncClient):
        async def get_messages(self, entity, limit=None, ids=None):
            if entity is self.destination:
                return [item(False)]
            if ids is not None:
                assert entity is self.source and ids == [2]
                return [None if case == "missing" else item(True)]
            return await super().get_messages(entity, limit=limit)

    client = Client([item(True)])
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)
    valid = case in ("post", "reply")
    run_json(["clone", "sync", "@source", "--json"], code=0 if valid else 2)
    saved = state.load(clone.clone_id)
    assert (saved.id_map.get(2) == 1002) == valid
    assert bool(saved.send_intents) != valid
    assert not any(
        isinstance(
            r,
            (
                functions.messages.SendMessageRequest,
                functions.messages.ForwardMessagesRequest,
            ),
        )
        for r in client.requests
    )


@pytest.mark.parametrize("moved", [True, False])
def test_rich_map_credentials(config_env, monkeypatch, run_json, moved):
    original = slideshow()
    original.blocks.append(
        types.PageBlockMap(
            types.GeoPoint(1.0, 2.0, 33),
            5,
            40,
            30,
            types.PageCaption(types.TextEmpty(), types.TextEmpty()),
        )
    )
    copied = deepcopy(original)
    copied.blocks[-1].geo.access_hash = 42
    if moved:
        copied.blocks[-1].geo.lat += 1
    _verify(
        monkeypatch,
        run_json,
        [message(2, rich_message=original)],
        [message(20, message="message 2", rich_message=copied)],
        code=2 if moved else 0,
    )
