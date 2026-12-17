"""clone sync: video_cover, video_timestamp, and EFFECT_CHAT_INVALID fallback."""

import json
from pathlib import Path

import pytest
from telethon import errors as telethon_errors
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
from tgcli import safety
from tgcli.cli import main
from tgcli.clone import reupload, state


def _photo(
    photo_id: int,
    *,
    access_hash: int | None = None,
    file_reference: bytes = b"cover-ref",
) -> types.Photo:
    return types.Photo(
        id=photo_id,
        access_hash=photo_id * 13 if access_hash is None else access_hash,
        file_reference=file_reference,
        date=None,
        sizes=[
            types.PhotoSize(type="m", w=160, h=90, size=100),
            types.PhotoSize(type="y", w=1280, h=720, size=5000),
        ],
        dc_id=2,
    )


def _video_media(
    doc_id: int,
    *,
    file_reference: bytes = b"doc-ref",
    spoiler: bool | None = None,
    video_cover=None,
    video_timestamp: int | None = None,
) -> types.MessageMediaDocument:
    return types.MessageMediaDocument(
        spoiler=spoiler,
        video=True,
        document=messages.document(
            id=doc_id,
            access_hash=doc_id * 7,
            file_reference=file_reference,
            size=64,
            mime_type="video/mp4",
            attributes=[
                types.DocumentAttributeVideo(
                    duration=90.0, w=1280, h=720, supports_streaming=True
                ),
                types.DocumentAttributeFilename(f"clip-{doc_id}.mp4"),
            ],
        ),
        video_cover=video_cover,
        video_timestamp=video_timestamp,
    )


def _seed_reply_clone():
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    return clone_state


def _effect_chat_invalid(request=None) -> telethon_errors.BadRequestError:
    return telethon_errors.BadRequestError(
        request=request, message="EFFECT_CHAT_INVALID", code=400
    )


class VideoFidelityClient(CloneReuploadClient):
    """Clone reupload fake that mirrors Telegram's UploadMedia return types,
    records send attempts before retries, and injects targeted errors."""

    def __init__(
        self,
        source_messages,
        *,
        protected: bool = False,
        refreshed_by_id=None,
        send_errors=(),
        cover_download_error=None,
        cover_upload_error=None,
    ):
        super().__init__(source_messages, protected=protected)
        self.refreshed_by_id = dict(refreshed_by_id or {})
        self.send_errors = list(send_errors)
        self.cover_download_error = cover_download_error
        self.cover_upload_error = cover_upload_error
        self.cover_downloads: list[types.Photo] = []
        self.refreshes: list[object] = []
        self.send_attempts: list[object] = []
        self.upload_requests: list[functions.messages.UploadMediaRequest] = []

    async def get_messages(self, entity, limit=None, ids=None):
        if ids is not None:
            self.refreshes.append(ids)
            if isinstance(ids, list):
                return [self.refreshed_by_id.get(item_id) for item_id in ids]
            return self.refreshed_by_id.get(ids)
        return await super().get_messages(entity, limit=limit)

    async def download_media(self, target, file=None):
        if isinstance(target, types.Photo):
            self.cover_downloads.append(target)
            if self.cover_download_error is not None:
                raise self.cover_download_error
            path = Path(f"{file}.bin")
            path.write_bytes(b"cover-bytes")
            self.downloads.append(path)
            return str(path)
        return await super().download_media(target, file=file)

    async def __call__(self, request):
        if isinstance(request, functions.messages.UploadMediaRequest):
            refuse_unnamed_photo(request.media)
            self.upload_requests.append(request)
            if isinstance(request.media, types.InputMediaUploadedPhoto):
                if self.cover_upload_error is not None:
                    raise self.cover_upload_error
                self.requests.append(request)
                index = len(self.upload_requests)
                return types.MessageMediaPhoto(
                    photo=types.Photo(
                        id=900 + index,
                        access_hash=(900 + index) * 11,
                        file_reference=f"uploaded-cover-{index}".encode(),
                        date=None,
                        sizes=[],
                        dc_id=2,
                    )
                )
            if isinstance(request.media, types.InputMediaUploadedDocument):
                self.requests.append(request)
                index = len(self.upload_requests)
                return types.MessageMediaDocument(
                    document=messages.document(
                        id=800 + index,
                        access_hash=(800 + index) * 11,
                        file_reference=f"uploaded-doc-{index}".encode(),
                        size=64,
                        mime_type=request.media.mime_type,
                        attributes=list(request.media.attributes),
                    )
                )
        if isinstance(
            request,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        ):
            self.send_attempts.append(request)
            if self.send_errors:
                error = self.send_errors.pop(0)
                if error is not None:
                    raise error
        return await super().__call__(request)


def test_clone_sync_by_reference_preserves_video_cover_and_timestamp(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    cover = _photo(501)
    client = VideoFidelityClient(
        [
            message(
                2,
                media=_video_media(
                    70, spoiler=True, video_cover=cover, video_timestamp=42
                ),
                reply_to=reply,
            )
        ]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    assert client.downloads == []
    [request] = client.send_attempts
    assert isinstance(request, functions.messages.SendMediaRequest)
    assert isinstance(request.media, types.InputMediaDocument)
    assert request.media.spoiler is True
    assert request.media.video_timestamp == 42
    assert request.media.video_cover == types.InputPhoto(
        id=501, access_hash=501 * 13, file_reference=b"cover-ref"
    )
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_by_reference_album_preserves_video_cover_and_timestamp(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    cover = _photo(502)
    client = VideoFidelityClient(
        [
            message(
                2,
                grouped_id=9,
                media=_video_media(70, video_cover=cover, video_timestamp=0),
                reply_to=reply,
            ),
            message(
                3,
                grouped_id=9,
                media=_video_media(
                    71, video_cover=types.PhotoEmpty(id=503), video_timestamp=None
                ),
                reply_to=reply,
            ),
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
    assert first.video_cover == types.InputPhoto(
        id=502, access_hash=502 * 13, file_reference=b"cover-ref"
    )
    assert first.video_timestamp == 0
    assert second.video_cover is None
    assert second.video_timestamp is None
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]


def test_clone_sync_refreshes_expired_video_cover_reference_without_reupload(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    source_msg = message(
        2,
        media=_video_media(
            70,
            file_reference=b"doc-ok",
            video_cover=_photo(501, file_reference=b"cover-stale"),
            video_timestamp=15,
        ),
        reply_to=reply,
    )
    refreshed_msg = message(
        2,
        media=_video_media(
            70,
            file_reference=b"doc-ok",
            video_cover=_photo(501, file_reference=b"cover-fresh"),
            video_timestamp=99,
        ),
        reply_to=reply,
    )
    client = VideoFidelityClient(
        [source_msg],
        refreshed_by_id={2: refreshed_msg},
        send_errors=[telethon_errors.FileReferenceExpiredError(request=None)],
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" not in capsys.readouterr().err
    assert client.downloads == []
    assert client.refreshes == [[2]]
    first, second = client.send_attempts
    assert first.random_id == second.random_id
    assert second.media.video_cover == types.InputPhoto(
        id=501, access_hash=501 * 13, file_reference=b"cover-fresh"
    )
    assert second.media.video_timestamp == 15
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_reupload_single_video_preserves_cover_and_timestamp(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    cover = _photo(601)
    client = VideoFidelityClient(
        [
            message(
                2,
                message="clip",
                media=_video_media(
                    70, spoiler=True, video_cover=cover, video_timestamp=75
                ),
            )
        ],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    assert len(client.cover_downloads) == 1
    assert len(client.upload_requests) == 1
    assert isinstance(client.upload_requests[0].media, types.InputMediaUploadedPhoto)
    assert client.upload_requests[0].media.file.name.endswith(".jpg")
    [request] = client.send_attempts
    assert isinstance(request, functions.messages.SendMediaRequest)
    assert isinstance(request.media, types.InputMediaUploadedDocument)
    assert request.media.spoiler is True
    assert request.media.video_timestamp == 75
    assert request.media.video_cover == types.InputPhoto(
        id=901, access_hash=901 * 11, file_reference=b"uploaded-cover-1"
    )
    assert not reupload.cache_dir(clone_state).exists()


def test_clone_sync_reupload_album_preserves_video_cover_and_timestamp(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    client = VideoFidelityClient(
        [
            message(
                2,
                grouped_id=5,
                media=_video_media(
                    70, spoiler=True, video_cover=_photo(601), video_timestamp=19
                ),
            ),
            message(
                3,
                grouped_id=5,
                media=_video_media(71, video_cover=None, video_timestamp=None),
            ),
        ],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    doc_uploads = [
        req.media
        for req in client.upload_requests
        if isinstance(req.media, types.InputMediaUploadedDocument)
    ]
    assert len(doc_uploads) == 2
    [multi] = client.send_attempts
    assert isinstance(multi, functions.messages.SendMultiMediaRequest)
    first, second = [item.media for item in multi.multi_media]
    assert isinstance(first, types.InputMediaDocument)
    assert first.spoiler is True
    assert first.video_timestamp == 19
    assert isinstance(first.video_cover, types.InputPhoto)
    assert second.spoiler is None
    assert second.video_timestamp is None
    assert second.video_cover is None
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [2, 3]
    assert not reupload.cache_dir(clone_state).exists()


def test_clone_sync_reupload_drops_refused_video_cover_and_keeps_timestamp(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    client = VideoFidelityClient(
        [
            message(
                2,
                media=_video_media(70, video_cover=_photo(601), video_timestamp=33),
            )
        ],
        protected=True,
        cover_download_error=telethon_errors.FileReferenceExpiredError(request=None),
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "video cover skipped" in capsys.readouterr().err
    [request] = client.send_attempts
    assert request.media.video_cover is None
    assert request.media.video_timestamp == 33
    assert state.load(clone_state.clone_id).dest_for(2) == 2


@pytest.mark.parametrize("stage", ["download", "upload"])
@pytest.mark.parametrize("make_error", TRANSIENT_ERRORS)
def test_clone_sync_propagates_transient_errors_during_video_cover_reupload(
    config_env, monkeypatch, capsys, stage, make_error
):
    clone_state = seed_clone()
    error = make_error()
    client = VideoFidelityClient(
        [
            message(
                2,
                media=_video_media(70, video_cover=_photo(601), video_timestamp=33),
            )
        ],
        protected=True,
        cover_download_error=error if stage == "download" else None,
        cover_upload_error=error if stage == "upload" else None,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == transient_exit_code(error)

    assert client.send_attempts == []
    assert state.load(clone_state.clone_id).dest_for(2) is None


@pytest.mark.parametrize("shape", ["text", "media-ref", "media-upload", "album-ref"])
def test_clone_sync_falls_back_on_effect_chat_invalid_preserving_random_ids(
    config_env, monkeypatch, capsys, shape
):
    effect_id = 5104841245755180586
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    if shape == "text":
        clone_state = _seed_reply_clone()
        items = [message(2, message="hello", reply_to=reply, effect=effect_id)]
        protected = False
    elif shape == "media-ref":
        clone_state = _seed_reply_clone()
        items = [message(2, media=_video_media(70), reply_to=reply, effect=effect_id)]
        protected = False
    elif shape == "media-upload":
        clone_state = seed_clone()
        items = [message(2, media=_video_media(70), effect=effect_id)]
        protected = True
    else:
        clone_state = _seed_reply_clone()
        items = [
            message(
                2,
                grouped_id=9,
                media=_video_media(70),
                reply_to=reply,
                effect=effect_id,
            ),
            message(3, grouped_id=9, media=_video_media(71), reply_to=reply),
        ]
        protected = False

    client = VideoFidelityClient(
        items, protected=protected, send_errors=[_effect_chat_invalid()]
    )
    if not protected:
        client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "sent without effect" in err
    assert "media by reference refused" not in err
    assert len(client.send_attempts) == 2
    first, second = client.send_attempts
    assert first.effect == effect_id
    assert second.effect is None
    if shape == "album-ref":
        assert [i.random_id for i in first.multi_media] == [
            i.random_id for i in second.multi_media
        ]
        assert client.downloads == []
        saved = state.load(clone_state.clone_id)
        assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]
    else:
        assert first.random_id == second.random_id
        if shape != "media-upload":
            assert client.downloads == []
        expected_dest = 2 if protected else 1002
        assert state.load(clone_state.clone_id).dest_for(2) == expected_dest
    audits = [json.loads(line) for line in safety.audit_path().read_text().splitlines()]
    assert any(
        record["action"] == "clone-sync-effect-fallback"
        and record["effect"] == effect_id
        for record in audits
    )


@pytest.mark.parametrize("stage", ["initial", "retry"])
@pytest.mark.parametrize("make_error", TRANSIENT_ERRORS)
def test_clone_sync_effect_fallback_preserves_flood_and_transient_errors(
    config_env, monkeypatch, capsys, stage, make_error
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    error = make_error()
    send_errors = [error] if stage == "initial" else [_effect_chat_invalid(), error]
    client = VideoFidelityClient(
        [message(2, media=_video_media(70), reply_to=reply, effect=555)],
        send_errors=send_errors,
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == transient_exit_code(error)

    assert "media by reference refused" not in capsys.readouterr().err
    assert client.downloads == []
    assert len(client.send_attempts) == (1 if stage == "initial" else 2)
    if stage == "retry":
        assert client.send_attempts[0].random_id == client.send_attempts[1].random_id
    assert state.load(clone_state.clone_id).dest_for(2) is None


def test_clone_sync_does_not_retry_unrelated_bad_request_as_effect_fallback(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    client = VideoFidelityClient(
        [message(2, message="hello", effect=555)],
        protected=True,
        send_errors=[
            telethon_errors.BadRequestError(
                request=None, message="CHAT_WRITE_FORBIDDEN", code=400
            )
        ],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) != 0

    assert len(client.send_attempts) == 1
    assert state.load(clone_state.clone_id).dest_for(2) is None
