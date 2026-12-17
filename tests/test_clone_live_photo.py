"""clone sync: lossless MessageMediaPhoto live_photo + video support and refusals."""

from pathlib import Path

import pytest
from telethon import errors as telethon_errors
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from tests.conftest import (
    TRANSIENT_ERRORS,
    make_session_fake,
    transient_exit_code,
)
from tests.fakes import messages
from tests.fakes.clone import (
    CloneReuploadClient,
    message,
    refuse_unnamed_photo,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import reupload, state
from tgcli.transfer import CHUNK_SIZE


def _photo(
    photo_id: int,
    *,
    access_hash: int | None = None,
    file_reference: bytes = b"photo-ref",
    size: int = 128,
) -> types.Photo:
    return types.Photo(
        id=photo_id,
        access_hash=photo_id * 13 if access_hash is None else access_hash,
        file_reference=file_reference,
        date=None,
        sizes=[
            types.PhotoSize(type="m", w=160, h=120, size=64),
            types.PhotoSize(type="y", w=1280, h=960, size=size),
        ],
        dc_id=2,
    )


def _motion_doc(
    doc_id: int,
    *,
    access_hash: int | None = None,
    file_reference: bytes = b"video-ref",
    size: int = 64,
    thumbs=None,
) -> types.Document:
    return messages.document(
        id=doc_id,
        access_hash=doc_id * 7 if access_hash is None else access_hash,
        file_reference=file_reference,
        size=size,
        mime_type="video/mp4",
        attributes=[
            types.DocumentAttributeVideo(
                duration=2.5, w=1080, h=1440, supports_streaming=True
            ),
            types.DocumentAttributeFilename(f"live-{doc_id}.mp4"),
        ],
        thumbs=thumbs,
    )


def _live_photo_media(
    photo_id: int = 501,
    doc_id: int = 701,
    *,
    photo_ref: bytes = b"photo-ref",
    video_ref: bytes = b"video-ref",
    photo_hash: int | None = None,
    video_hash: int | None = None,
    spoiler: bool | None = None,
    live_photo: bool | None = True,
    video_size: int = 64,
    video_thumbs=None,
) -> types.MessageMediaPhoto:
    return types.MessageMediaPhoto(
        spoiler=spoiler,
        live_photo=live_photo,
        photo=_photo(photo_id, access_hash=photo_hash, file_reference=photo_ref),
        video=_motion_doc(
            doc_id,
            access_hash=video_hash,
            file_reference=video_ref,
            size=video_size,
            thumbs=video_thumbs,
        ),
    )


def _plain_photo_media(photo_id: int = 502, *, photo_ref: bytes = b"plain-ref"):
    return types.MessageMediaPhoto(photo=_photo(photo_id, file_reference=photo_ref))


def _seed_reply_clone():
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    return clone_state


def _roundtrip(tl_obj):
    return BinaryReader(bytes(tl_obj)).tgread_object()


class LivePhotoClient(CloneReuploadClient):
    """Fake mirroring UploadMedia for documents and live photos plus targeted faults."""

    def __init__(
        self,
        source_messages,
        *,
        protected: bool = False,
        refreshed_by_id=None,
        send_errors=(),
        video_download_error=None,
        video_download_none: bool = False,
        video_upload_error=None,
        video_upload_result=None,
        photo_upload_echoes_video: bool = True,
        photo_upload_result=None,
    ):
        super().__init__(source_messages, protected=protected)
        self.refreshed_by_id = dict(refreshed_by_id or {})
        self.send_errors = list(send_errors)
        self.video_download_error = video_download_error
        self.video_download_none = video_download_none
        self.video_upload_error = video_upload_error
        self.video_upload_result = video_upload_result
        self.photo_upload_echoes_video = photo_upload_echoes_video
        self.photo_upload_result = photo_upload_result
        self.video_downloads: list[types.Document] = []
        self.thumb_downloads: list[tuple[object, object]] = []
        self.refreshes: list[object] = []
        self.send_attempts: list[object] = []
        self.upload_requests: list[functions.messages.UploadMediaRequest] = []
        self.iter_downloads: list[object] = []
        self.uploaded_docs: dict[int, types.Document] = {}

    async def get_messages(self, entity, limit=None, ids=None):
        if ids is not None:
            self.refreshes.append(ids)
            if isinstance(ids, list):
                return [self.refreshed_by_id.get(item_id) for item_id in ids]
            return self.refreshed_by_id.get(ids)
        return await super().get_messages(entity, limit=limit)

    async def download_media(self, target, file=None, thumb=None):
        if thumb is not None:
            self.thumb_downloads.append((target, thumb))
            path = Path(f"{file}.jpg")
            path.write_bytes(b"thumb-bytes")
            self.downloads.append(path)
            return str(path)
        if isinstance(target, types.Document):
            self.video_downloads.append(target)
            if self.video_download_error is not None:
                err = self.video_download_error
                if isinstance(err, list):
                    if err:
                        nxt = err.pop(0)
                        if nxt is not None:
                            raise nxt
                else:
                    raise err
            if self.video_download_none:
                return None
            path = Path(f"{file}.mp4")
            path.write_bytes(b"motion-bytes")
            self.downloads.append(path)
            return str(path)
        return await super().download_media(target, file=file)

    async def iter_download(self, media, *, offset=0, request_size=None, **kw):
        self.iter_downloads.append(media)
        total = getattr(media, "size", 0)
        position = offset
        while position < total:
            chunk = b"M" * min(request_size or CHUNK_SIZE, total - position)
            position += kw.get("stride") or len(chunk)
            yield chunk

    async def __call__(self, request):
        if isinstance(request, functions.messages.UploadMediaRequest):
            refuse_unnamed_photo(request.media)
            bytes(request.media)
            self.upload_requests.append(request)
            self.requests.append(request)
            index = len(self.upload_requests)
            if isinstance(request.media, types.InputMediaUploadedDocument):
                if self.video_upload_error is not None:
                    raise self.video_upload_error
                if self.video_upload_result is not None:
                    return self.video_upload_result
                doc = messages.document(
                    id=800 + index,
                    access_hash=(800 + index) * 11,
                    file_reference=f"uploaded-motion-{index}".encode(),
                    size=64,
                    mime_type=request.media.mime_type,
                    attributes=list(request.media.attributes),
                )
                self.uploaded_docs[doc.id] = doc
                return types.MessageMediaDocument(document=doc)
            if isinstance(request.media, types.InputMediaUploadedPhoto):
                if self.photo_upload_result is not None:
                    return self.photo_upload_result
                photo = _photo(
                    900 + index,
                    access_hash=(900 + index) * 11,
                    file_reference=f"uploaded-photo-{index}".encode(),
                )
                if request.media.live_photo and self.photo_upload_echoes_video:
                    video_doc = self.uploaded_docs.get(request.media.video.id)
                    if video_doc is None:
                        video_doc = _motion_doc(
                            request.media.video.id,
                            access_hash=request.media.video.access_hash,
                            file_reference=request.media.video.file_reference,
                        )
                    return types.MessageMediaPhoto(
                        spoiler=request.media.spoiler,
                        live_photo=True,
                        photo=photo,
                        video=video_doc,
                    )
                return types.MessageMediaPhoto(photo=photo)
        if isinstance(
            request,
            (
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        ):
            if isinstance(request, functions.messages.SendMediaRequest):
                bytes(request.media)
            else:
                for item in request.multi_media:
                    bytes(item.media)
            self.send_attempts.append(request)
            if self.send_errors:
                error = self.send_errors.pop(0)
                if error is not None:
                    raise error
        return await super().__call__(request)


def test_clone_sync_by_reference_preserves_live_photo_and_video(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                message="live",
                media=_live_photo_media(501, 701, spoiler=True),
                reply_to=reply,
            )
        ]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    assert client.downloads == []
    assert client.uploads == []
    [request] = client.send_attempts
    assert isinstance(request, functions.messages.SendMediaRequest)
    assert isinstance(request.media, types.InputMediaPhoto)
    assert request.media.spoiler is True
    assert request.media.live_photo is True
    assert request.media.video == types.InputDocument(
        id=701, access_hash=701 * 7, file_reference=b"video-ref"
    )
    decoded = _roundtrip(request.media)
    assert decoded.live_photo is True
    assert decoded.video == request.media.video
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_by_reference_album_preserves_live_photo_and_plain_photo(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                grouped_id=9,
                media=_live_photo_media(501, 701, spoiler=True),
                reply_to=reply,
            ),
            message(3, grouped_id=9, media=_plain_photo_media(502), reply_to=reply),
        ]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    assert client.downloads == []
    [multi] = client.send_attempts
    assert isinstance(multi, functions.messages.SendMultiMediaRequest)
    first, second = [item.media for item in multi.multi_media]
    assert first.spoiler is True
    assert first.live_photo is True
    assert first.video == types.InputDocument(
        id=701, access_hash=701 * 7, file_reference=b"video-ref"
    )
    assert _roundtrip(first).video == first.video
    assert second.live_photo is None
    assert second.video is None
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]


@pytest.mark.parametrize(
    "error_cls",
    [
        telethon_errors.FileReferenceExpiredError,
        telethon_errors.FileReferenceInvalidError,
    ],
)
@pytest.mark.parametrize("which", ["video", "photo", "both"])
def test_clone_sync_refreshes_expired_live_photo_references_without_reupload(
    config_env, monkeypatch, capsys, error_cls, which
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    source_msg = message(
        2,
        message="orig",
        media=_live_photo_media(
            501, 701, photo_ref=b"p-stale", video_ref=b"v-stale", spoiler=True
        ),
        reply_to=reply,
    )
    refreshed_msg = message(
        2,
        message="edited",
        media=_live_photo_media(
            501,
            701,
            photo_ref=b"p-fresh" if which in ("photo", "both") else b"p-stale",
            video_ref=b"v-fresh" if which in ("video", "both") else b"v-stale",
            spoiler=False,
        ),
        reply_to=reply,
    )
    client = LivePhotoClient(
        [source_msg],
        refreshed_by_id={2: refreshed_msg},
        send_errors=[error_cls(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" not in capsys.readouterr().err
    assert client.downloads == []
    assert client.refreshes == [[2]]
    first, second = client.send_attempts
    assert first.random_id == second.random_id
    assert second.message == "orig"
    assert second.media.spoiler is True
    assert second.media.live_photo is True
    assert second.media.id.file_reference == (
        b"p-fresh" if which in ("photo", "both") else b"p-stale"
    )
    assert second.media.video == types.InputDocument(
        id=701,
        access_hash=701 * 7,
        file_reference=b"v-fresh" if which in ("video", "both") else b"v-stale",
    )
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_refreshes_expired_live_photo_video_in_album_without_reupload(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                grouped_id=9,
                media=_live_photo_media(
                    501, 701, photo_ref=b"p-ok", video_ref=b"v-stale"
                ),
                reply_to=reply,
            ),
            message(
                3,
                grouped_id=9,
                media=_plain_photo_media(502, photo_ref=b"plain-ok"),
                reply_to=reply,
            ),
        ],
        refreshed_by_id={
            2: message(
                2,
                grouped_id=9,
                media=_live_photo_media(
                    501, 701, photo_ref=b"p-ok", video_ref=b"v-fresh"
                ),
                reply_to=reply,
            ),
            3: message(
                3,
                grouped_id=9,
                media=_plain_photo_media(502, photo_ref=b"plain-ok"),
                reply_to=reply,
            ),
        },
        send_errors=[telethon_errors.FileReferenceExpiredError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" not in capsys.readouterr().err
    assert client.downloads == []
    assert client.refreshes == [[2, 3]]
    first, second = client.send_attempts
    assert [i.random_id for i in first.multi_media] == [
        i.random_id for i in second.multi_media
    ]
    live_item, plain_item = [i.media for i in second.multi_media]
    assert live_item.live_photo is True
    assert live_item.video.file_reference == b"v-fresh"
    assert plain_item.live_photo is None
    assert plain_item.video is None
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]


@pytest.mark.parametrize(
    "refreshed_item",
    [
        pytest.param(
            message(
                2,
                media=_live_photo_media(
                    501, 999, photo_ref=b"p-ok", video_ref=b"v-fresh"
                ),
            ),
            id="video-different-id",
        ),
        pytest.param(
            message(
                2,
                media=_live_photo_media(
                    501,
                    701,
                    photo_ref=b"p-ok",
                    video_ref=b"v-fresh",
                    video_hash=99999,
                ),
            ),
            id="video-different-hash",
        ),
        pytest.param(
            message(
                2,
                media=_live_photo_media(501, 701, photo_ref=b"p-ok", video_ref=b""),
            ),
            id="video-empty-ref",
        ),
        pytest.param(
            message(2, media=_plain_photo_media(501, photo_ref=b"p-fresh")),
            id="live-photo-dropped",
        ),
        pytest.param(
            message(
                2,
                media=_live_photo_media(
                    501, 701, photo_ref=b"p-ok", video_ref=b"v-stale"
                ),
            ),
            id="unchanged-ref",
        ),
    ],
)
def test_clone_sync_live_photo_falls_back_to_unprotected_reupload_on_refresh_mismatch(
    config_env, monkeypatch, capsys, refreshed_item
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                media=_live_photo_media(
                    501, 701, photo_ref=b"p-ok", video_ref=b"v-stale", spoiler=True
                ),
                reply_to=reply,
            )
        ],
        refreshed_by_id={2: refreshed_item},
        send_errors=[telethon_errors.FileReferenceExpiredError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" in capsys.readouterr().err
    assert len(client.video_downloads) == 1
    assert len(client.upload_requests) == 1
    assert isinstance(client.upload_requests[0].media, types.InputMediaUploadedDocument)
    first, second = client.send_attempts
    assert first.random_id == second.random_id
    assert isinstance(second.media, types.InputMediaUploadedPhoto)
    assert second.media.spoiler is True
    assert second.media.live_photo is True
    assert second.media.video == types.InputDocument(
        id=801, access_hash=801 * 11, file_reference=b"uploaded-motion-1"
    )
    assert _roundtrip(second.media).video == second.media.video
    assert not reupload.cache_dir(clone_state).exists()
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_unprotected_reupload_single_live_photo_registers_motion_video(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                message="live clip",
                media=_live_photo_media(501, 701, spoiler=True),
                reply_to=reply,
            )
        ],
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" in capsys.readouterr().err
    assert len(client.video_downloads) == 1
    assert client.video_downloads[0].id == 701
    [doc_upload] = client.upload_requests
    assert isinstance(doc_upload.media, types.InputMediaUploadedDocument)
    assert doc_upload.media.mime_type == "video/mp4"
    assert doc_upload.media.nosound_video is True
    assert any(
        isinstance(attr, types.DocumentAttributeVideo)
        for attr in doc_upload.media.attributes
    )
    first, second = client.send_attempts
    assert first.random_id == second.random_id
    assert isinstance(second.media, types.InputMediaUploadedPhoto)
    assert second.media.file.name.endswith(".jpg")
    assert second.media.spoiler is True
    assert second.media.live_photo is True
    assert second.media.video.id == 801
    assert second.media.video.id != 701
    assert not reupload.cache_dir(clone_state).exists()
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


@pytest.mark.parametrize("echoes_video", [True, False])
def test_clone_sync_unprotected_reupload_album_preserves_live_photo(
    config_env, monkeypatch, capsys, echoes_video
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                grouped_id=5,
                media=_live_photo_media(501, 701, spoiler=True),
                reply_to=reply,
            ),
            message(3, grouped_id=5, media=_plain_photo_media(502), reply_to=reply),
        ],
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
        photo_upload_echoes_video=echoes_video,
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" in capsys.readouterr().err
    doc_uploads = [
        req
        for req in client.upload_requests
        if isinstance(req.media, types.InputMediaUploadedDocument)
    ]
    photo_uploads = [
        req
        for req in client.upload_requests
        if isinstance(req.media, types.InputMediaUploadedPhoto)
    ]
    assert len(doc_uploads) == 1
    assert len(photo_uploads) == 2
    first_send, second_send = client.send_attempts
    assert isinstance(second_send, functions.messages.SendMultiMediaRequest)
    assert [i.random_id for i in first_send.multi_media] == [
        i.random_id for i in second_send.multi_media
    ]
    live_item, plain_item = [i.media for i in second_send.multi_media]
    assert isinstance(live_item, types.InputMediaPhoto)
    assert live_item.spoiler is True
    assert live_item.live_photo is True
    assert isinstance(live_item.video, types.InputDocument)
    assert live_item.video.id != 701
    assert _roundtrip(live_item).video == live_item.video
    assert isinstance(plain_item, types.InputMediaPhoto)
    assert plain_item.live_photo is None
    assert plain_item.video is None
    assert not reupload.cache_dir(clone_state).exists()
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]


def test_clone_sync_unprotected_reupload_streams_large_live_photo_video(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    large_size = 2 * CHUNK_SIZE
    client = LivePhotoClient(
        [
            message(
                2,
                media=_live_photo_media(501, 701, video_size=large_size),
                reply_to=reply,
            )
        ],
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    assert client.iter_downloads
    assert {doc.id for doc in client.iter_downloads} == {701}
    assert client.video_downloads == []
    assert isinstance(client.send_attempts[-1].media, types.InputMediaUploadedPhoto)
    assert client.send_attempts[-1].media.live_photo is True
    assert not reupload.cache_dir(clone_state).exists()


def test_clone_sync_refuses_live_photo_video_exceeding_account_limit(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    too_big = 3 * 1024 * 1024 * 1024
    client = LivePhotoClient(
        [
            message(
                2,
                media=_live_photo_media(501, 701, video_size=too_big),
                reply_to=reply,
            )
        ],
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2

    assert "upload limit" in capsys.readouterr().err
    assert client.downloads == []
    assert client.iter_downloads == []
    assert state.load(clone_state.clone_id).dest_for(2) is None


@pytest.mark.parametrize("scope", ["source", "message", "album-source", "album-item"])
def test_clone_sync_refuses_protected_live_photo_without_bypass(
    config_env, monkeypatch, capsys, scope
):
    clone_state = seed_clone()
    protected_source = scope in ("source", "album-source")
    if scope in ("source", "message"):
        items = [
            message(
                2,
                media=_live_photo_media(501, 701),
                noforwards=scope == "message",
            )
        ]
    else:
        items = [
            message(2, grouped_id=5, media=_plain_photo_media(502)),
            message(
                3,
                grouped_id=5,
                media=_live_photo_media(501, 701),
                noforwards=scope == "album-item",
            ),
        ]
    client = LivePhotoClient(items, protected=protected_source)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2

    assert "protected live photo" in capsys.readouterr().err
    assert client.downloads == []
    assert client.video_downloads == []
    assert client.uploads == []
    assert client.upload_requests == []
    assert client.send_attempts == []
    assert state.load(clone_state.clone_id).cursor == 0


@pytest.mark.parametrize("trigger", ["refresh-noforwards", "forwards-restricted"])
def test_clone_sync_refuses_live_photo_when_protection_appears_mid_sync(
    config_env, monkeypatch, capsys, trigger
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    if trigger == "refresh-noforwards":
        send_errors = [telethon_errors.FileReferenceExpiredError(request=None)]
        refreshed = {
            2: message(
                2,
                media=_live_photo_media(501, 701, video_ref=b"v-fresh"),
                noforwards=True,
                reply_to=reply,
            )
        }
    else:
        send_errors = [telethon_errors.ChatForwardsRestrictedError(request=None)]
        refreshed = {}
    client = LivePhotoClient(
        [message(2, media=_live_photo_media(501, 701), reply_to=reply)],
        refreshed_by_id=refreshed,
        send_errors=send_errors,
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2

    assert "protected live photo" in capsys.readouterr().err
    assert client.downloads == []
    assert client.video_downloads == []
    assert client.upload_requests == []
    assert len(client.send_attempts) == 1
    assert state.load(clone_state.clone_id).dest_for(2) is None


@pytest.mark.parametrize(
    "bad_media",
    [
        pytest.param(
            types.MessageMediaPhoto(live_photo=True, photo=_photo(501), video=None),
            id="live-without-video",
        ),
        pytest.param(
            types.MessageMediaPhoto(
                live_photo=True, photo=_photo(501), video=types.DocumentEmpty(id=701)
            ),
            id="live-empty-video",
        ),
        pytest.param(
            types.MessageMediaPhoto(
                live_photo=False, photo=_photo(501), video=_motion_doc(701)
            ),
            id="video-without-live-flag",
        ),
        pytest.param(
            types.MessageMediaPhoto(
                live_photo=True, photo=types.PhotoEmpty(id=501), video=_motion_doc(701)
            ),
            id="live-empty-photo",
        ),
    ],
)
def test_clone_sync_refuses_incomplete_live_photo_metadata(
    config_env, monkeypatch, capsys, bad_media
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient([message(2, media=bad_media, reply_to=reply)])
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2

    assert "live photo" in capsys.readouterr().err
    assert client.downloads == []
    assert client.send_attempts == []
    assert state.load(clone_state.clone_id).dest_for(2) is None


@pytest.mark.parametrize(
    "fault",
    [
        "download-none",
        "download-refused",
        "upload-refused",
        "upload-empty-doc",
        "album-empty-photo",
    ],
)
def test_clone_sync_unprotected_live_photo_reupload_never_downgrades_to_static(
    config_env, monkeypatch, capsys, fault
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    if fault == "album-empty-photo":
        items = [
            message(2, grouped_id=5, media=_live_photo_media(501, 701), reply_to=reply),
            message(3, grouped_id=5, media=_plain_photo_media(502), reply_to=reply),
        ]
    else:
        items = [message(2, media=_live_photo_media(501, 701), reply_to=reply)]
    client = LivePhotoClient(
        items,
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
        video_download_none=fault == "download-none",
        video_download_error=(
            telethon_errors.MediaEmptyError(request=None)
            if fault == "download-refused"
            else None
        ),
        video_upload_error=(
            telethon_errors.VideoFileInvalidError(request=None)
            if fault == "upload-refused"
            else None
        ),
        video_upload_result=(
            types.MessageMediaDocument(document=types.DocumentEmpty(id=801))
            if fault == "upload-empty-doc"
            else None
        ),
        photo_upload_result=(
            types.MessageMediaPhoto(photo=types.PhotoEmpty(id=901))
            if fault == "album-empty-photo"
            else None
        ),
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2

    assert "live photo" in capsys.readouterr().err
    assert len(client.send_attempts) == 1
    assert state.load(clone_state.clone_id).dest_for(2) is None


@pytest.mark.parametrize("stage", ["download", "upload"])
@pytest.mark.parametrize("make_error", TRANSIENT_ERRORS)
def test_clone_sync_propagates_transient_errors_during_live_photo_reupload(
    config_env, monkeypatch, capsys, stage, make_error
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    error = make_error()
    client = LivePhotoClient(
        [message(2, media=_live_photo_media(501, 701), reply_to=reply)],
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
        video_download_error=error if stage == "download" else None,
        video_upload_error=error if stage == "upload" else None,
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == transient_exit_code(error)

    assert len(client.send_attempts) == 1
    assert state.load(clone_state.clone_id).dest_for(2) is None


@pytest.mark.parametrize("became_protected", [False, True])
def test_clone_sync_live_photo_download_refreshes_expired_video_reference(
    config_env, monkeypatch, capsys, became_protected
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = LivePhotoClient(
        [
            message(
                2,
                media=_live_photo_media(
                    501,
                    701,
                    video_ref=b"v-stale",
                    video_thumbs=[types.PhotoSize(type="m", w=160, h=120, size=11)],
                ),
                reply_to=reply,
            )
        ],
        refreshed_by_id={
            2: message(
                2,
                media=_live_photo_media(501, 701, video_ref=b"v-fresh"),
                noforwards=became_protected,
                reply_to=reply,
            )
        },
        send_errors=[telethon_errors.MediaEmptyError(request=None)],
        video_download_error=[
            telethon_errors.FileReferenceExpiredError(request=None),
            None,
        ],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    code = main(["clone", "sync", "@source", "--json"])
    err = capsys.readouterr().err
    if became_protected:
        assert code == 2
        assert "protected live photo" in err
        assert client.upload_requests == []
        assert state.load(clone_state.clone_id).dest_for(2) is None
    else:
        assert code == 0
        assert [doc.file_reference for doc in client.video_downloads] == [
            b"v-stale",
            b"v-fresh",
        ]
        assert len(client.thumb_downloads) == 1
        assert isinstance(client.thumb_downloads[0][0], types.Document)
        assert client.thumb_downloads[0][0].id == 701
        [doc_upload] = client.upload_requests
        assert doc_upload.media.thumb is not None
        assert not reupload.cache_dir(clone_state).exists()
        assert state.load(clone_state.clone_id).dest_for(2) == 1002
