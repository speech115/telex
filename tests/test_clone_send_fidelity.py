"""CLI-seam tests for silent delivery, stickers, mentions, and custom emoji loss."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes import messages
from tests.fakes.clone import (
    CloneReuploadClient,
    CloneSyncClient,
    message,
    poll_media,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import state


def _roundtrip(tl_obj):
    return BinaryReader(bytes(tl_obj)).tgread_object()


def _roundtrip_request(request):
    clone = copy.copy(request)
    peer = types.InputPeerChannel(channel_id=999, access_hash=1)
    if hasattr(clone, "peer"):
        clone.peer = peer
    if hasattr(clone, "from_peer"):
        clone.from_peer = types.InputPeerChannel(channel_id=123, access_hash=1)
    if hasattr(clone, "to_peer"):
        clone.to_peer = peer
    return _roundtrip(clone)


def _photo(photo_id: int) -> types.MessageMediaPhoto:
    return types.MessageMediaPhoto(
        photo=types.Photo(
            id=photo_id,
            access_hash=photo_id * 7,
            file_reference=b"photo-ref",
            date=None,
            sizes=[types.PhotoSize(type="m", w=160, h=120, size=64)],
            dc_id=2,
        )
    )


def _sticker_media(
    doc_id: int = 700,
    *,
    stickerset=None,
    alt: str = "🔥",
    mask: bool | None = True,
    mask_coords=None,
    custom_emoji_attr: types.DocumentAttributeCustomEmoji | None = None,
) -> types.MessageMediaDocument:
    attrs: list = [
        types.DocumentAttributeImageSize(w=512, h=512),
        types.DocumentAttributeFilename(f"sticker-{doc_id}.webp"),
    ]
    if custom_emoji_attr is not None:
        attrs.append(custom_emoji_attr)
    else:
        attrs.append(
            types.DocumentAttributeSticker(
                alt=alt,
                stickerset=(
                    types.InputStickerSetID(id=99, access_hash=12345)
                    if stickerset is None
                    else stickerset
                ),
                mask=mask,
                mask_coords=mask_coords,
            )
        )
    return types.MessageMediaDocument(
        document=messages.document(
            id=doc_id,
            access_hash=doc_id * 11,
            file_reference=b"sticker-ref",
            size=64,
            mime_type="image/webp",
            attributes=attrs,
        )
    )


def _seed_reply_clone():
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    return clone_state


class FidelityClient(CloneReuploadClient):
    """Fake with configurable premium tier, mention resolution, and send faults."""

    def __init__(
        self,
        source_messages,
        *,
        protected: bool = False,
        premium: bool = False,
        known_users: set[int] | None = None,
        send_errors=(),
        reject_emoji: set[int] | None = None,
        caption_limit: int = 1024,
    ):
        super().__init__(source_messages, protected=protected)
        self.premium = premium
        self.known_users = set(known_users or ())
        self.send_errors = list(send_errors)
        self.reject_emoji = set(reject_emoji or ())
        self.caption_limit = caption_limit
        self.upload_requests: list[functions.messages.UploadMediaRequest] = []

    async def get_me(self, input_peer=False):
        if input_peer:
            return types.InputPeerUser(user_id=self._self_id, access_hash=1)
        return SimpleNamespace(id=self._self_id, first_name="Me", premium=self.premium)

    async def get_input_entity(self, ref):
        if isinstance(ref, types.PeerUser) and ref.user_id in self.known_users:
            return types.InputPeerUser(
                user_id=ref.user_id, access_hash=ref.user_id * 17
            )
        return await super().get_input_entity(ref)

    async def __call__(self, request):
        if isinstance(request, functions.messages.UploadMediaRequest):
            self.upload_requests.append(request)
            if isinstance(request.media, types.InputMediaUploadedDocument):
                self.requests.append(request)
                index = len(self.upload_requests)
                return types.MessageMediaDocument(
                    document=messages.document(
                        id=800 + index,
                        access_hash=(800 + index) * 11,
                        file_reference=f"up-doc-{index}".encode(),
                        size=64,
                        mime_type=request.media.mime_type,
                        attributes=list(request.media.attributes),
                    )
                )
        if isinstance(request, functions.messages.GetCustomEmojiDocumentsRequest):
            self.requests.append(request)
            return [types.DocumentEmpty(id=doc_id) for doc_id in request.document_id]
        if isinstance(
            request,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        ):
            if self.send_errors:
                err = self.send_errors.pop(0)
                if err is not None:
                    raise err
            bodies = getattr(request, "multi_media", None) or [request]
            if self.reject_emoji and any(
                isinstance(entity, types.MessageEntityCustomEmoji)
                and entity.document_id in self.reject_emoji
                for body in bodies
                for entity in body.entities or ()
            ):
                self.requests.append(request)
                raise telethon_errors.DocumentInvalidError(request=None)
            if isinstance(
                request,
                (
                    functions.messages.SendMediaRequest,
                    functions.messages.SendMultiMediaRequest,
                ),
            ) and any(
                len((body.message or "").encode("utf-16-le")) // 2 > self.caption_limit
                for body in bodies
            ):
                raise telethon_errors.MediaCaptionTooLongError(request=None)
        return await super().__call__(request)


def test_clone_sync_splits_and_preserves_silent_on_coalesced_forwards(
    config_env, monkeypatch, run_json
):
    seed_clone()
    client = CloneSyncClient(
        [
            message(2, message="loud-1", silent=False),
            message(3, message="quiet-1", silent=True),
            message(4, message="quiet-2", silent=True),
            message(5, message="loud-2", silent=False),
        ]
    )
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--json"])

    forwards = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.ForwardMessagesRequest)
    ]
    assert [(list(req.id), req.silent) for req in forwards] == [
        ([2], None),
        ([3, 4], True),
        ([5], None),
    ]
    assert _roundtrip_request(forwards[1]).silent is True
    assert payload["sync"]["forwarded"] == 4


def test_clone_sync_silent_coalesced_forward_fallback_keeps_silent(
    config_env, monkeypatch, run_json
):
    seed_clone()

    class RejectMultiForward(CloneSyncClient):
        async def __call__(self, request):
            if (
                isinstance(request, functions.messages.ForwardMessagesRequest)
                and len(request.id) > 1
            ):
                raise telethon_errors.BadRequestError(
                    request=request, message="MESSAGE_ID_INVALID", code=400
                )
            return await super().__call__(request)

    client = RejectMultiForward([message(2, silent=True), message(3, silent=True)])
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--json"])

    forwards = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.ForwardMessagesRequest)
    ]
    assert [(list(req.id), req.silent) for req in forwards] == [
        ([2], True),
        ([3], True),
    ]
    assert payload["sync"]["forwarded"] == 2


@pytest.mark.parametrize("silent", [True, False])
@pytest.mark.parametrize(
    "shape",
    [
        "text",
        "media-ref",
        "media-upload",
        "album-ref",
        "album-upload",
        "snapshot",
        "caption-rest",
    ],
)
def test_clone_sync_preserves_silent_across_reuploads_multi_snapshots_and_rests(
    config_env, monkeypatch, capsys, shape, silent
):
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    if shape == "text":
        seed_clone()
        items = [message(2, message="hello", silent=silent)]
        protected = True
    elif shape == "media-ref":
        _seed_reply_clone()
        items = [message(2, media=_photo(50), reply_to=reply, silent=silent)]
        protected = False
    elif shape == "media-upload":
        seed_clone()
        items = [message(2, media=_photo(50), silent=silent)]
        protected = True
    elif shape == "album-ref":
        _seed_reply_clone()
        items = [
            message(2, grouped_id=9, media=_photo(50), reply_to=reply, silent=silent),
            message(3, grouped_id=9, media=_photo(51), reply_to=reply, silent=False),
        ]
        protected = False
    elif shape == "album-upload":
        seed_clone()
        items = [
            message(2, grouped_id=9, media=_photo(50), silent=silent),
            message(3, grouped_id=9, media=_photo(51), silent=False),
        ]
        protected = True
    elif shape == "snapshot":
        seed_clone()
        items = [message(2, media=poll_media(), silent=silent)]
        protected = True
    else:
        seed_clone()
        items = [
            message(
                2,
                media=_photo(50),
                message="a" * 1200,
                silent=silent,
            )
        ]
        protected = True

    client = FidelityClient(items, protected=protected)
    if not protected and shape in ("media-ref", "album-ref"):
        client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0
    capsys.readouterr()

    expected_silent = True if silent else None
    send_reqs = [
        req
        for req in client.requests
        if isinstance(
            req,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        )
    ]
    assert send_reqs
    for req in send_reqs:
        assert req.silent is expected_silent
        if silent:
            assert _roundtrip_request(req).silent is True
    if shape == "caption-rest":
        assert len(send_reqs) == 2
        assert isinstance(send_reqs[0], functions.messages.SendMediaRequest)
        assert isinstance(send_reqs[1], functions.messages.SendMessageRequest)


def test_clone_sync_reupload_detaches_foreign_stickerset_preserving_sticker_attrs(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    coords = types.MaskCoords(n=0, x=0.1, y=0.2, zoom=1.5)
    foreign_set = types.InputStickerSetID(id=99, access_hash=12345)
    media = _sticker_media(
        701, stickerset=foreign_set, alt="🔥", mask=True, mask_coords=coords
    )
    client = FidelityClient([message(2, media=media)], protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "clone source message 2" in err
    assert "sticker" in err.lower()
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMediaRequest)
    ]
    assert isinstance(sent.media, types.InputMediaUploadedDocument)
    [sticker_attr] = [
        attr
        for attr in sent.media.attributes
        if isinstance(attr, types.DocumentAttributeSticker)
    ]
    assert sticker_attr.alt == "🔥"
    assert sticker_attr.mask is True
    assert sticker_attr.mask_coords == coords
    assert isinstance(sticker_attr.stickerset, types.InputStickerSetEmpty)
    assert _roundtrip(sent.media).attributes == sent.media.attributes
    [orig_attr] = [
        attr
        for attr in media.document.attributes
        if isinstance(attr, types.DocumentAttributeSticker)
    ]
    assert orig_attr.stickerset == foreign_set
    assert state.load(clone_state.clone_id).dest_for(2) == 2


def test_clone_sync_reupload_standalone_sticker_empty_set_warns_nothing(
    config_env, monkeypatch, capsys
):
    seed_clone()
    media = _sticker_media(
        702, stickerset=types.InputStickerSetEmpty(), alt="⭐", mask=None
    )
    client = FidelityClient([message(2, media=media)], protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "detached from source sticker set" not in err
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMediaRequest)
    ]
    [sticker_attr] = [
        attr
        for attr in sent.media.attributes
        if isinstance(attr, types.DocumentAttributeSticker)
    ]
    assert isinstance(sticker_attr.stickerset, types.InputStickerSetEmpty)
    assert sticker_attr.alt == "⭐"


def test_clone_sync_by_reference_sticker_keeps_source_document_without_warning(
    config_env, monkeypatch, capsys
):
    _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    media = _sticker_media(703)
    client = FidelityClient([message(2, media=media, reply_to=reply)], protected=False)
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "detached from source sticker set" not in err
    assert client.downloads == []
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMediaRequest)
    ]
    assert isinstance(sent.media, types.InputMediaDocument)
    assert sent.media.id.id == 703


def test_clone_sync_reupload_detaches_foreign_custom_emoji_doc_stickerset(
    config_env, monkeypatch, capsys
):
    seed_clone()
    foreign_set = types.InputStickerSetID(id=55, access_hash=777)
    ce_attr = types.DocumentAttributeCustomEmoji(
        alt="🎉", stickerset=foreign_set, free=True, text_color=True
    )
    media = _sticker_media(704, custom_emoji_attr=ce_attr)
    client = FidelityClient([message(2, media=media)], protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "clone source message 2" in err
    assert "sticker" in err.lower()
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMediaRequest)
    ]
    [sent_ce] = [
        attr
        for attr in sent.media.attributes
        if isinstance(attr, types.DocumentAttributeCustomEmoji)
    ]
    assert sent_ce.alt == "🎉"
    assert sent_ce.free is True
    assert sent_ce.text_color is True
    assert isinstance(sent_ce.stickerset, types.InputStickerSetEmpty)
    assert ce_attr.stickerset == foreign_set


def test_clone_sync_reports_unresolved_mention_name_drop_and_keeps_resolved(
    config_env, monkeypatch, capsys
):
    seed_clone()
    entities = [
        types.MessageEntityBold(offset=0, length=2),
        types.MessageEntityMentionName(offset=3, length=4, user_id=777),
        types.MessageEntityMentionName(offset=8, length=4, user_id=888),
        types.MessageEntityMentionName(offset=13, length=2, user_id=42),
    ]
    client = FidelityClient(
        [message(2, message="Hi Lost Good Me", entities=entities)],
        protected=True,
        known_users={888},
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out)["sync"]["copied"] == 1
    assert "clone source message 2" in captured.err
    assert "777" in captured.err
    assert "888" not in captured.err
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    assert len(sent.entities) == 3
    assert isinstance(sent.entities[0], types.MessageEntityBold)
    assert sent.entities[1] == types.InputMessageEntityMentionName(
        offset=8, length=4, user_id=types.InputUser(user_id=888, access_hash=888 * 17)
    )
    assert sent.entities[2] == types.InputMessageEntityMentionName(
        offset=13, length=2, user_id=types.InputUserSelf()
    )


def test_clone_sync_deduplicates_unresolved_mention_warning_across_ref_fallback(
    config_env, monkeypatch, capsys
):
    _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    entities = [types.MessageEntityMentionName(offset=0, length=4, user_id=777)]
    client = FidelityClient(
        [
            message(
                2, message="Lost", media=_photo(50), entities=entities, reply_to=reply
            )
        ],
        protected=False,
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert err.count("unresolved user(s) [777]") == 1


@pytest.mark.parametrize("premium", [False, True])
def test_clone_sync_warns_on_custom_emoji_only_for_non_premium_accounts(
    config_env, monkeypatch, capsys, premium
):
    seed_clone()
    ce = types.MessageEntityCustomEmoji(offset=3, length=2, document_id=501)
    client = FidelityClient(
        [message(2, message="hi 🔥", entities=[ce])],
        protected=True,
        premium=premium,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    assert sent.entities == [ce]
    if premium:
        assert "non-Premium" not in err
    else:
        assert "non-Premium" in err
        assert "[2]" in err


def test_clone_sync_non_premium_native_forward_and_dropped_emoji_skip_warning(
    config_env, monkeypatch, capsys
):
    seed_clone()
    ce = types.MessageEntityCustomEmoji(offset=3, length=2, document_id=501)
    forward_client = FidelityClient(
        [message(2, message="hi 🔥", entities=[ce])],
        protected=False,
        premium=False,
    )
    make_session_fake(monkeypatch, forward_client)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    assert "non-Premium" not in capsys.readouterr().err

    seed_clone()
    dropped_client = FidelityClient(
        [message(2, message="hi 🔥", entities=[ce])],
        protected=True,
        premium=False,
        reject_emoji={501},
    )
    make_session_fake(monkeypatch, dropped_client)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    err = capsys.readouterr().err
    assert "unavailable custom emoji" in err
    assert "non-Premium" not in err


def test_clone_sync_non_premium_album_custom_emoji_and_album_sticker_reupload(
    config_env, monkeypatch, capsys
):
    seed_clone()
    ce = types.MessageEntityCustomEmoji(offset=0, length=2, document_id=501)
    client = FidelityClient(
        [
            message(
                2,
                grouped_id=11,
                media=_sticker_media(705),
                message="🔥",
                entities=[ce],
            ),
            message(
                3,
                grouped_id=11,
                media=_photo(52),
                message="ok",
            ),
        ],
        protected=True,
        premium=False,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "clone source message 2: reuploaded sticker detached" in err
    assert "clone source message(s) [2]: 1 custom emoji sent by non-Premium" in err
    doc_uploads = [
        req.media
        for req in client.upload_requests
        if isinstance(req.media, types.InputMediaUploadedDocument)
    ]
    assert len(doc_uploads) == 1
    [sticker_attr] = [
        attr
        for attr in doc_uploads[0].attributes
        if isinstance(attr, types.DocumentAttributeSticker)
    ]
    assert isinstance(sticker_attr.stickerset, types.InputStickerSetEmpty)


def test_clone_sync_reforward_preserves_source_silent_flag(
    config_env, monkeypatch, run_json
):
    from datetime import UTC, datetime

    from tests.test_cli_clone_sync_media import (
        CloneReforwardClient,
        seed_clone_with_discussion_source,
    )

    seed_clone_with_discussion_source()
    repost_date = datetime(2026, 7, 25, 13, 55, tzinfo=UTC)
    photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7))
    post = message(
        2,
        message="repost body",
        media=photo,
        silent=True,
        fwd_from=types.MessageFwdHeader(
            date=repost_date, from_id=types.PeerUser(user_id=973293498)
        ),
    )
    group_original = message(
        501, message="repost body", media=photo, date=repost_date, silent=False
    )
    client = CloneReforwardClient([post], group_messages=[group_original])
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--json"])

    [forward] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.ForwardMessagesRequest)
    ]
    assert forward.id == [501]
    assert forward.silent is True
    assert payload["sync"]["forwarded"] == 1


def test_clone_sync_snapshot_reports_unresolved_mention_and_non_premium_emoji(
    config_env, monkeypatch, capsys
):
    seed_clone()
    poll = poll_media()
    poll.poll.question = types.TextWithEntities(
        text="Hi User 🔥",
        entities=[
            types.MessageEntityMentionName(offset=3, length=4, user_id=654),
            types.MessageEntityCustomEmoji(offset=8, length=2, document_id=501),
        ],
    )
    client = FidelityClient([message(2, media=poll)], protected=True, premium=False)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert (
        "clone source message 2: 1 user mention(s) for unresolved user(s) [654]" in err
    )
    assert "clone source message(s) [2]: 1 custom emoji sent by non-Premium" in err
