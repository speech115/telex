"""clone sync: single file-reference refresh retry on by-reference sends."""

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import (
    TRANSIENT_ERRORS,
    make_session_fake,
    transient_exit_code,
)
from tests.fakes import messages
from tests.fakes.clone import CloneReuploadClient, message, seed_clone
from tgcli.cli import main
from tgcli.clone import state


def _photo(
    photo_id: int,
    *,
    access_hash: int | None = None,
    file_reference: bytes = b"stale",
    spoiler: bool | None = None,
) -> types.MessageMediaPhoto:
    return types.MessageMediaPhoto(
        spoiler=spoiler,
        photo=types.Photo(
            id=photo_id,
            access_hash=photo_id * 7 if access_hash is None else access_hash,
            file_reference=file_reference,
            date=None,
            sizes=[],
            dc_id=2,
        ),
    )


def _document(
    doc_id: int,
    *,
    access_hash: int | None = None,
    file_reference: bytes = b"stale",
    spoiler: bool | None = None,
) -> types.MessageMediaDocument:
    return types.MessageMediaDocument(
        spoiler=spoiler,
        document=messages.document(
            id=doc_id,
            access_hash=doc_id * 7 if access_hash is None else access_hash,
            file_reference=file_reference,
            size=64,
            mime_type="application/pdf",
            attributes=[types.DocumentAttributeFilename("doc.pdf")],
        ),
    )


def _seed_reply_clone():
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    return clone_state


class RefRetryClient(CloneReuploadClient):
    def __init__(
        self,
        source_messages,
        *,
        refreshed_by_id=None,
        send_errors=(),
        refresh_error=None,
    ):
        super().__init__(source_messages)
        self.destination_last_id = 1001
        self.refreshed_by_id = dict(refreshed_by_id or {})
        self.send_errors = list(send_errors)
        self.refresh_error = refresh_error
        self.refreshes: list[object] = []
        self.send_attempts: list[object] = []

    async def get_messages(self, entity, limit=None, ids=None):
        if ids is not None:
            assert entity is self.source
            self.refreshes.append(ids)
            if self.refresh_error is not None:
                raise self.refresh_error
            if isinstance(ids, list):
                return [self.refreshed_by_id.get(item_id) for item_id in ids]
            return self.refreshed_by_id.get(ids)
        return await super().get_messages(entity, limit=limit)

    async def __call__(self, request):
        if isinstance(
            request,
            (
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


@pytest.mark.parametrize(
    "error_cls",
    [
        telethon_errors.FileReferenceExpiredError,
        telethon_errors.FileReferenceInvalidError,
    ],
)
@pytest.mark.parametrize("kind", ["photo", "document"])
def test_clone_sync_retries_by_reference_once_after_file_reference_error(
    config_env, monkeypatch, capsys, error_cls, kind
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    bold = [types.MessageEntityBold(offset=0, length=4)]
    stale = (
        _photo(70, file_reference=b"stale", spoiler=True)
        if kind == "photo"
        else _document(70, file_reference=b"stale", spoiler=True)
    )
    fresh = (
        _photo(70, file_reference=b"fresh", spoiler=False)
        if kind == "photo"
        else _document(70, file_reference=b"fresh", spoiler=False)
    )
    source_msg = message(
        2,
        message="orig caption",
        entities=bold,
        media=stale,
        reply_to=reply,
        invert_media=True,
        effect=555,
    )
    refreshed_msg = message(
        2,
        message="edited caption",
        entities=[],
        media=fresh,
        reply_to=reply,
        invert_media=False,
        effect=999,
    )
    client = RefRetryClient(
        [source_msg],
        refreshed_by_id={2: refreshed_msg},
        send_errors=[error_cls(request=None)],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    captured = capsys.readouterr()
    assert "media by reference refused" not in captured.err
    assert client.downloads == []
    assert client.uploads == []
    assert client.refreshes == [[2]]
    assert len(client.send_attempts) == 2
    first, second = client.send_attempts
    assert isinstance(first, functions.messages.SendMediaRequest)
    assert isinstance(second, functions.messages.SendMediaRequest)
    assert first.random_id == second.random_id
    assert second.message == "orig caption"
    assert second.entities == bold
    assert second.invert_media is True
    assert second.effect == 555
    assert second.media.spoiler is True
    assert second.media.id.file_reference == b"fresh"
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_retries_album_by_reference_preserving_order_and_flags(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    source_messages = [
        message(
            2,
            grouped_id=9,
            message="first cap",
            media=_photo(70, file_reference=b"ok-2", spoiler=True),
            reply_to=reply,
            invert_media=True,
            effect=777,
        ),
        message(
            3,
            grouped_id=9,
            message="second cap",
            media=_photo(71, file_reference=b"stale-3"),
            reply_to=reply,
        ),
    ]
    refreshed = {
        2: message(
            2,
            grouped_id=9,
            message="changed 1",
            media=_photo(70, file_reference=b"ok-2", spoiler=False),
            reply_to=reply,
        ),
        3: message(
            3,
            grouped_id=9,
            message="changed 2",
            media=_photo(71, file_reference=b"fresh-3", spoiler=True),
            reply_to=reply,
        ),
    }
    client = RefRetryClient(
        source_messages,
        refreshed_by_id=refreshed,
        send_errors=[telethon_errors.FileReferenceExpiredError(request=None)],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" not in capsys.readouterr().err
    assert client.downloads == []
    assert client.uploads == []
    assert client.refreshes == [[2, 3]]
    assert len(client.send_attempts) == 2
    first, second = client.send_attempts
    assert isinstance(first, functions.messages.SendMultiMediaRequest)
    assert isinstance(second, functions.messages.SendMultiMediaRequest)
    assert [i.random_id for i in second.multi_media] == [
        i.random_id for i in first.multi_media
    ]
    assert [i.message for i in second.multi_media] == ["first cap", "second cap"]
    assert [i.media.id.id for i in second.multi_media] == [70, 71]
    assert [i.media.id.file_reference for i in second.multi_media] == [
        b"ok-2",
        b"fresh-3",
    ]
    assert [i.media.spoiler for i in second.multi_media] == [True, None]
    assert second.invert_media is True
    assert second.effect == 777
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]


@pytest.mark.parametrize(
    "refreshed_item",
    [
        pytest.param(
            message(2, media=_photo(71, file_reference=b"fresh")), id="different-id"
        ),
        pytest.param(
            message(2, media=_photo(70, access_hash=999, file_reference=b"fresh")),
            id="different-hash",
        ),
        pytest.param(
            message(2, media=_document(70, access_hash=490, file_reference=b"fresh")),
            id="different-kind",
        ),
        pytest.param(None, id="deleted"),
        pytest.param(message(2, media=_photo(70, file_reference=b"")), id="empty-ref"),
        pytest.param(
            message(2, media=_photo(70, file_reference=b"stale")), id="unchanged-ref"
        ),
        pytest.param(
            message(2, media=_photo(70, file_reference=b"fresh"), noforwards=True),
            id="became-noforwards",
        ),
    ],
)
def test_clone_sync_falls_back_when_refreshed_media_fails_identity_check(
    config_env, monkeypatch, capsys, refreshed_item
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = RefRetryClient(
        [message(2, media=_photo(70, file_reference=b"stale"), reply_to=reply)],
        refreshed_by_id={2: refreshed_item},
        send_errors=[telethon_errors.FileReferenceExpiredError(request=None)],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" in capsys.readouterr().err
    assert client.refreshes == [[2]]
    assert len(client.send_attempts) == 2
    first, second = client.send_attempts
    assert isinstance(first.media, types.InputMediaPhoto)
    assert isinstance(second.media, types.InputMediaUploadedPhoto)
    assert first.random_id == second.random_id
    assert len(client.downloads) == 1
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_album_falls_back_when_one_item_fails_identity_check(
    config_env, monkeypatch, capsys
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = RefRetryClient(
        [
            message(
                2,
                grouped_id=9,
                media=_photo(70, file_reference=b"stale-2"),
                reply_to=reply,
            ),
            message(
                3,
                grouped_id=9,
                media=_photo(71, file_reference=b"stale-3"),
                reply_to=reply,
            ),
        ],
        refreshed_by_id={
            2: message(
                2,
                grouped_id=9,
                media=_photo(70, file_reference=b"fresh-2"),
                reply_to=reply,
            ),
            3: message(
                3,
                grouped_id=9,
                media=_photo(99, file_reference=b"fresh-3"),
                reply_to=reply,
            ),
        },
        send_errors=[telethon_errors.FileReferenceExpiredError(request=None)],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" in capsys.readouterr().err
    assert client.refreshes == [[2, 3]]
    assert len(client.send_attempts) == 2
    first, second = client.send_attempts
    assert [i.random_id for i in first.multi_media] == [
        i.random_id for i in second.multi_media
    ]
    assert len(client.downloads) == 2
    assert any(
        isinstance(req, functions.messages.UploadMediaRequest)
        for req in client.requests
    )
    saved = state.load(clone_state.clone_id)
    assert [saved.dest_for(2), saved.dest_for(3)] == [1002, 1003]


@pytest.mark.parametrize(
    ("send_errors", "refresh_error", "expected_refreshes", "expected_attempts"),
    [
        pytest.param(
            [
                telethon_errors.FileReferenceExpiredError(request=None),
                telethon_errors.FileReferenceExpiredError(request=None),
            ],
            None,
            [[2]],
            3,
            id="single-retry-cap",
        ),
        pytest.param(
            [
                telethon_errors.FileReferenceInvalidError(request=None),
                telethon_errors.MediaEmptyError(request=None),
            ],
            None,
            [[2]],
            3,
            id="retry-definitive-refusal",
        ),
        pytest.param(
            [telethon_errors.FileReferenceExpiredError(request=None)],
            telethon_errors.ChannelPrivateError(request=None),
            [[2]],
            2,
            id="refresh-definitive-refusal",
        ),
        pytest.param(
            [telethon_errors.FileReferenceEmptyError(request=None)],
            None,
            [],
            2,
            id="non-target-rpc-skips-refresh",
        ),
    ],
)
def test_clone_sync_falls_back_on_definitive_failures_without_retrying_twice(
    config_env,
    monkeypatch,
    capsys,
    send_errors,
    refresh_error,
    expected_refreshes,
    expected_attempts,
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    client = RefRetryClient(
        [message(2, media=_photo(70, file_reference=b"stale"), reply_to=reply)],
        refreshed_by_id={
            2: message(2, media=_photo(70, file_reference=b"fresh"), reply_to=reply)
        },
        send_errors=send_errors,
        refresh_error=refresh_error,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert "media by reference refused" in capsys.readouterr().err
    assert client.refreshes == expected_refreshes
    assert len(client.send_attempts) == expected_attempts
    assert isinstance(client.send_attempts[-1].media, types.InputMediaUploadedPhoto)
    assert len({req.random_id for req in client.send_attempts}) == 1
    assert len(client.downloads) == 1
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


@pytest.mark.parametrize("stage", ["refresh", "retry"])
@pytest.mark.parametrize("make_error", TRANSIENT_ERRORS)
def test_clone_sync_propagates_flood_and_transient_errors_during_ref_retry(
    config_env, monkeypatch, capsys, stage, make_error
):
    clone_state = _seed_reply_clone()
    reply = types.MessageReplyHeader(reply_to_msg_id=1)
    error = make_error()
    send_errors = [telethon_errors.FileReferenceExpiredError(request=None)]
    refresh_error = None
    if stage == "refresh":
        refresh_error = error
    else:
        send_errors.append(error)
    client = RefRetryClient(
        [message(2, media=_photo(70, file_reference=b"stale"), reply_to=reply)],
        refreshed_by_id={
            2: message(2, media=_photo(70, file_reference=b"fresh"), reply_to=reply)
        },
        send_errors=send_errors,
        refresh_error=refresh_error,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == transient_exit_code(error)

    assert "media by reference refused" not in capsys.readouterr().err
    assert client.downloads == []
    assert client.uploads == []
    assert client.requests == []
    assert state.load(clone_state.clone_id).dest_for(2) is None
