"""CLI tests for welcome template copy and video avatar fallbacks in `clone init`."""

from __future__ import annotations

import pytest
from telethon import errors
from telethon.tl import functions as f, types as t

from telex.cli import main
from tests.conftest import make_session_fake
from tests.fakes.clone_init import CloneInitClient, channel

FORBIDDEN_WELCOME = (
    f.ephemeral.DeleteWelcomeMessageRequest,
    f.ephemeral.DeleteAllWelcomeMessagesRequest,
    f.ephemeral.DeleteMessageRequest,
    f.ephemeral.EditMessageRequest,
    f.ephemeral.GetCallbackAnswerRequest,
    f.ephemeral.ReportMessageRequest,
)


def _welcome_msg(
    msg_id: int,
    text: str,
    *,
    welcome_template: bool = True,
    entities=None,
    media=None,
    invert_media: bool | None = None,
    noforwards: bool | None = None,
    reply_markup=None,
    rich_message=None,
) -> t.EphemeralMessage:
    return t.EphemeralMessage(
        id=msg_id,
        from_id=t.PeerUser(42),
        receiver_id=0,
        date=None,
        message=text,
        welcome_template=welcome_template,
        entities=entities,
        media=media,
        invert_media=invert_media,
        noforwards=noforwards,
        reply_markup=reply_markup,
        rich_message=rich_message,
    )


def _echo_sent(msg_id: int, req: f.ephemeral.SendMessageRequest) -> t.EphemeralMessage:
    entities = None
    if req.entities:
        entities = [
            t.MessageEntityMentionName(e.offset, e.length, e.user_id.user_id)
            if isinstance(e, t.InputMessageEntityMentionName)
            and isinstance(e.user_id, t.InputUser)
            else e
            for e in req.entities
        ]
    media = None
    if isinstance(req.media, t.InputMediaPhoto) and isinstance(
        req.media.id, t.InputPhoto
    ):
        media = t.MessageMediaPhoto(
            photo=t.Photo(req.media.id.id, req.media.id.access_hash, b"r", None, [], 2),
            spoiler=req.media.spoiler,
        )
    elif isinstance(req.media, t.InputMediaGeoPoint) and isinstance(
        req.media.geo_point, t.InputGeoPoint
    ):
        media = t.MessageMediaGeo(
            geo=t.GeoPoint(req.media.geo_point.long, req.media.geo_point.lat, 1)
        )
    rich = None
    if isinstance(req.rich_message, t.InputRichMessage):
        rich = t.RichMessage(
            blocks=req.rich_message.blocks,
            rtl=req.rich_message.rtl,
            photos=[
                t.Photo(p.id, p.access_hash, b"r", None, [], 2)
                for p in (req.rich_message.photos or ())
                if isinstance(p, t.InputPhoto)
            ],
            documents=[],
        )
    return _welcome_msg(
        msg_id,
        req.message,
        entities=entities,
        media=media,
        invert_media=req.invert_media,
        noforwards=req.noforwards,
        rich_message=rich,
    )


class WelcomeClient(CloneInitClient):
    def __init__(self, *, creator: bool = True, admin_rights=None):
        super().__init__()
        self.source = channel(
            123,
            "Source group",
            broadcast=False,
            megagroup=True,
            creator=creator,
            admin_rights=admin_rights,
        )
        self.source_has_welcome = True
        self.linked_has_welcome = False
        self.source_welcome: list[t.EphemeralMessage] = []
        self.dest_welcome: list[t.EphemeralMessage] = []
        self.discussion_welcome: list[t.EphemeralMessage] = []
        self.get_source_error = None
        self.get_dest_error = None
        self.send_errors: list[Exception | None] = []
        self._next_welcome_id = 100

    async def get_input_entity(self, ref):
        if isinstance(ref, t.PeerUser):
            if ref.user_id == 77:
                return t.InputPeerUser(77, 99)
            raise ValueError("unknown user")
        return await super().get_input_entity(ref)

    async def __call__(self, request):
        assert not isinstance(request, FORBIDDEN_WELCOME)
        if isinstance(request, f.ephemeral.GetWelcomeMessagesRequest):
            self.requests.append(request)
            assert request.hash == 0
            if request.peer is self.source:
                if self.get_source_error is not None:
                    raise self.get_source_error
                return t.ephemeral.WelcomeMessages(
                    hash=1, messages=list(self.source_welcome)
                )
            if request.peer is self.linked:
                return t.ephemeral.WelcomeMessages(
                    hash=2, messages=list(self.source_welcome)
                )
            if request.peer is self.destination:
                if self.get_dest_error is not None:
                    raise self.get_dest_error
                return t.ephemeral.WelcomeMessages(
                    hash=3, messages=list(self.dest_welcome)
                )
            if request.peer is self.discussion:
                return t.ephemeral.WelcomeMessages(
                    hash=4, messages=list(self.discussion_welcome)
                )
            raise AssertionError(f"unexpected welcome read peer: {request.peer!r}")
        if isinstance(request, f.ephemeral.SendMessageRequest):
            self.requests.append(request)
            assert request.peer is not self.source
            assert request.peer is not self.linked
            assert request.welcome is True
            assert isinstance(request.receiver_id, t.InputUserEmpty)
            assert request.query_id is None
            assert request.anchor is None
            assert request.reply_to is None
            assert request.reply_markup is None
            if self.send_errors:
                err = self.send_errors.pop(0)
                if err is not None:
                    raise err
            self._next_welcome_id += 1
            stored = _echo_sent(self._next_welcome_id, request)
            if request.peer is self.destination:
                self.dest_welcome.append(stored)
            elif request.peer is self.discussion:
                self.discussion_welcome.append(stored)
            else:
                raise AssertionError(f"unexpected welcome target: {request.peer!r}")
            return t.Updates([], [], [], None, 0)
        result = await super().__call__(request)
        if isinstance(request, f.channels.GetFullChannelRequest):
            if request.channel is self.source:
                result.full_chat.has_welcome_messages = self.source_has_welcome
            elif request.channel is self.linked:
                result.full_chat.has_welcome_messages = self.linked_has_welcome
        return result


@pytest.mark.parametrize(
    ("creator", "admin_rights"),
    [
        (True, None),
        (
            False,
            t.ChatAdminRights(change_info=True, manage_welcome_messages=True),
        ),
    ],
)
def test_welcome_templates_copied_on_creation_only(
    config_env, monkeypatch, run_json, creator, admin_rights
):
    client = WelcomeClient(creator=creator, admin_rights=admin_rights)
    photo = t.Photo(55, 11, b"ref", None, [], 2)
    rich = t.RichMessage(
        blocks=[t.PageBlockParagraph(t.TextPlain("Rich welcome"))],
        photos=[photo],
        documents=[],
    )
    client.source_welcome = [
        _welcome_msg(
            1,
            "Hello @alice",
            entities=[
                t.MessageEntityBold(0, 5),
                t.MessageEntityMentionName(6, 6, 77),
                t.MessageEntityDiffInsert(0, 5),
            ],
            invert_media=True,
            noforwards=True,
        ),
        _welcome_msg(
            2,
            "Look",
            media=t.MessageMediaPhoto(photo=photo, spoiler=True),
        ),
        _welcome_msg(
            3,
            "",
            rich_message=rich,
        ),
    ]
    make_session_fake(monkeypatch, client)
    run_json(["clone", "init", "@source", "--json"])

    sent = [r for r in client.requests if isinstance(r, f.ephemeral.SendMessageRequest)]
    assert len(sent) == 3
    assert sent[0].message == "Hello @alice"
    assert sent[0].invert_media is True and sent[0].noforwards is True
    assert len(sent[0].entities) == 2
    assert isinstance(sent[0].entities[1], t.InputMessageEntityMentionName)
    assert sent[0].entities[1].user_id.user_id == 77
    assert isinstance(sent[1].media, t.InputMediaPhoto)
    assert sent[1].media.id.id == 55 and sent[1].media.spoiler is True
    assert isinstance(sent[2].rich_message, t.InputRichMessage)

    client.requests.clear()
    run_json(["clone", "init", "@source", "--json"])
    assert not any(
        isinstance(
            r,
            (
                f.ephemeral.GetWelcomeMessagesRequest,
                f.ephemeral.SendMessageRequest,
            ),
        )
        for r in client.requests
    )


@pytest.mark.parametrize(
    "admin_rights",
    [None, t.ChatAdminRights(change_info=True, manage_welcome_messages=False)],
)
def test_welcome_templates_skipped_with_warning_without_rights(
    config_env, monkeypatch, capsys, admin_rights
):
    client = WelcomeClient(creator=False, admin_rights=admin_rights)
    client.source_welcome = [_welcome_msg(1, "Hi")]
    make_session_fake(monkeypatch, client)
    assert main(["clone", "init", "@source", "--json"]) == 0
    assert "warning:" in capsys.readouterr().err
    assert not any(
        isinstance(
            r,
            (
                f.ephemeral.GetWelcomeMessagesRequest,
                f.ephemeral.SendMessageRequest,
            ),
        )
        for r in client.requests
    )


def test_welcome_templates_resume_dedups_and_preserves_existing(
    config_env, monkeypatch, run_json
):
    client = WelcomeClient(creator=True)
    client.source_welcome = [
        _welcome_msg(1, "First"),
        _welcome_msg(2, "Second"),
    ]
    client.dest_welcome = [_welcome_msg(90, "Preexisting")]
    client.send_errors = [None, errors.FloodWaitError(None, capture=30)]
    make_session_fake(monkeypatch, client)

    run_json(["clone", "init", "@source", "--json"], code=5)
    assert [m.message for m in client.dest_welcome] == ["Preexisting", "First"]

    client.requests.clear()
    run_json(["clone", "init", "@source", "--json"], code=0)
    sent = [r for r in client.requests if isinstance(r, f.ephemeral.SendMessageRequest)]
    assert [r.message for r in sent] == ["Second"]
    assert [m.message for m in client.dest_welcome] == [
        "Preexisting",
        "First",
        "Second",
    ]


def test_welcome_templates_skip_unsafe_media_and_strip_markup_with_warnings(
    config_env, monkeypatch, capsys
):
    client = WelcomeClient(creator=True)
    paid = t.MessageMediaPaidMedia(stars_amount=10, extended_media=[])
    buy_markup = t.ReplyInlineMarkup(
        [
            t.KeyboardInlineButtonRow(
                [t.KeyboardInlineButton(text="Buy", type=t.InlineButtonTypeBuy())]
            )
        ]
    )
    client.source_welcome = [
        _welcome_msg(1, "Paid", media=paid),
        _welcome_msg(2, "Not template", welcome_template=False),
        _welcome_msg(3, "Safe with buttons", reply_markup=buy_markup),
    ]
    make_session_fake(monkeypatch, client)
    assert main(["clone", "init", "@source", "--json"]) == 0

    err = capsys.readouterr().err
    assert "warning:" in err
    sent = [r for r in client.requests if isinstance(r, f.ephemeral.SendMessageRequest)]
    assert [r.message for r in sent] == ["Safe with buttons"]
    assert sent[0].reply_markup is None


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (errors.ChatAdminRequiredError(None), 0),
        (errors.FloodWaitError(None, capture=60), 5),
        (errors.AuthKeyUnregisteredError(None), 1),
    ],
)
@pytest.mark.parametrize("stage", ["read_source", "read_dest", "send"])
def test_welcome_templates_refusal_vs_abort_errors(
    config_env, monkeypatch, capsys, stage, exc, expected_code
):
    client = WelcomeClient(creator=True)
    client.source_welcome = [_welcome_msg(1, "Welcome")]
    if stage == "read_source":
        client.get_source_error = exc
    elif stage == "read_dest":
        client.get_dest_error = exc
    else:
        client.send_errors = [exc]
    make_session_fake(monkeypatch, client)
    assert main(["clone", "init", "@source", "--json"]) == expected_code
    if expected_code == 0:
        assert "warning:" in capsys.readouterr().err


def test_linked_discussion_welcome_templates_creation_only(
    config_env, monkeypatch, run_json
):
    client = WelcomeClient(creator=True)
    client.source = channel(123, "Broadcast", broadcast=True, megagroup=False)
    client.source_has_welcome = False
    client.linked_has_welcome = True
    client.linked = channel(
        777,
        "Discussion",
        broadcast=False,
        megagroup=True,
        creator=True,
    )
    client.source_welcome = [_welcome_msg(1, "Discussion rules")]
    make_session_fake(monkeypatch, client)
    run_json(["clone", "init", "@source", "--json"])
    assert [m.message for m in client.discussion_welcome] == ["Discussion rules"]

    client.requests.clear()
    run_json(["clone", "init", "@source", "--json"])
    assert not any(
        isinstance(r, f.ephemeral.SendMessageRequest) for r in client.requests
    )


class VideoAvatarClient(CloneInitClient):
    def __init__(self, *, dm: bool = False):
        super().__init__()
        self.video = t.VideoSize("u", 640, 640, 4, 0.5)
        self.full_photo = t.Photo(7, 10, b"r", None, [], 2, video_sizes=[self.video])
        self.dm = dm
        if dm:
            self.source = t.User(
                id=123,
                first_name="Alice",
                photo=t.UserProfilePhoto(photo_id=7, dc_id=2, has_video=True),
            )
        else:
            self.source = channel(
                123,
                "Source channel",
                noforwards=True,
                photo=t.ChatPhoto(7, 2, has_video=True),
            )
        self.download_video_error = None
        self.upload_video_error = None
        self.edit_video_error = None

    async def download_media(self, media, *, file, thumb):
        assert media is self.full_photo and thumb is self.video
        if self.download_video_error is not None:
            raise self.download_video_error
        file.write_bytes(b"clip")
        return str(file)

    async def upload_file(self, path):
        if str(path).endswith(".mp4") and self.upload_video_error is not None:
            raise self.upload_video_error
        return await super().upload_file(path)

    async def __call__(self, request):
        if (
            isinstance(request, f.channels.EditPhotoRequest)
            and request.photo.video is not None
            and self.edit_video_error is not None
        ):
            self.requests.append(request)
            raise self.edit_video_error
        result = await super().__call__(request)
        if isinstance(request, f.users.GetFullUserRequest) and self.dm:
            result.full_user.profile_photo = self.full_photo
        elif (
            isinstance(request, f.channels.GetFullChannelRequest)
            and request.channel is self.source
        ):
            result.full_chat.chat_photo = self.full_photo
        return result


def test_dm_video_avatar_uses_full_user_profile_photo(
    config_env, monkeypatch, run_json
):
    client = VideoAvatarClient(dm=True)
    make_session_fake(monkeypatch, client)
    run_json(["clone", "init", "@source", "--json"])
    [edit] = [r for r in client.requests if isinstance(r, f.channels.EditPhotoRequest)]
    assert edit.photo.video is not None
    assert edit.photo.video.name.endswith(".mp4")
    assert edit.photo.video_start_ts == 0.5
    assert all(not path.exists() for path in client.uploads)


@pytest.mark.parametrize("stage", ["download", "upload", "edit"])
@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (errors.VideoFileInvalidError(None), 0),
        (errors.FloodWaitError(None, capture=45), 5),
        (errors.FloodPremiumWaitError(None, capture=45), 5),
        (errors.AuthKeyUnregisteredError(None), 1),
    ],
)
def test_video_avatar_refusal_keeps_still_without_suppressing_flood_or_auth(
    config_env, monkeypatch, capsys, stage, exc, expected_code
):
    client = VideoAvatarClient(dm=False)
    if stage == "download":
        client.download_video_error = exc
    elif stage == "upload":
        client.upload_video_error = exc
    else:
        client.edit_video_error = exc
    make_session_fake(monkeypatch, client)
    assert main(["clone", "init", "@source", "--json"]) == expected_code
    if expected_code == 0:
        assert "warning:" in capsys.readouterr().err
        edits = [
            r for r in client.requests if isinstance(r, f.channels.EditPhotoRequest)
        ]
        assert edits[-1].photo.file is not None
        assert edits[-1].photo.video is None
        assert client.destination is not None
        assert client.destination.photo.video is None
