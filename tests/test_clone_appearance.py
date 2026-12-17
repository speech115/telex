"""Creation-only appearance and passive differences at the CLI boundary."""

import pytest
from telethon import errors
from telethon.tl import functions as f, types as t

from tests.conftest import make_session_fake
from tests.fakes import messages
from tests.fakes.clone import seed_clone
from tests.fakes.clone_init import CloneInitClient
from tests.test_cli_clone_verify import VerifyClient

SETTINGS = (
    f.channels.UpdateColorRequest,
    f.channels.UpdateEmojiStatusRequest,
    f.channels.SetMainProfileTabRequest,
    f.messages.SetChatThemeRequest,
    f.messages.SetChatWallPaperRequest,
    f.channels.SetEmojiStickersRequest,
)
FORBIDDEN = (
    f.messages.ToggleNoForwardsRequest,
    f.messages.EditChatDefaultBannedRightsRequest,
    f.channels.ToggleSlowModeRequest,
    f.channels.ToggleAutotranslationRequest,
)


class AppearanceClient(CloneInitClient):
    refusal = None

    def __init__(self):
        super().__init__()
        self.source.color = t.PeerColor(0, 32)
        self.source.profile_color = t.PeerColor(9)
        self.source.emoji_status = t.EmojiStatus(71)
        self.source.autotranslation = True
        self.source.default_banned_rights = t.ChatBannedRights(None, send_messages=True)
        self.video = t.VideoSize("u", 640, 640, 4, 0.5)
        self.source.photo = t.ChatPhoto(7, 2, has_video=True)
        self.full = t.Photo(7, 10, b"r", None, [], 2, video_sizes=[self.video])

    async def download_media(self, media, *, file, thumb):
        assert media is self.full and thumb is self.video
        file.write_bytes(b"clip")
        return str(file)

    async def __call__(self, request):
        assert not isinstance(request, FORBIDDEN)
        if isinstance(request, SETTINGS):
            self.requests.append(request)
            if self.refusal and isinstance(request, f.channels.UpdateColorRequest):
                raise self.refusal
            return True
        result = await super().__call__(request)
        if (
            isinstance(request, f.channels.GetFullChannelRequest)
            and request.channel is self.source
        ):
            full = result.full_chat
            full.main_tab = t.ProfileTabMedia()
            full.theme_emoticon = "🌙"
            full.wallpaper = t.WallPaperNoFile(
                73, settings=t.WallPaperSettings(background_color=0x123456)
            )
            full.slowmode_seconds = 30
            full.paid_reactions_available = True
            full.chat_photo = self.full
        return result


def test_creation_only(config_env, monkeypatch, run_json):
    client = AppearanceClient()
    make_session_fake(monkeypatch, client)
    args = ["clone", "init", "@source", "--json"]
    run_json(args)
    settings = [r for r in client.requests if isinstance(r, SETTINGS)]
    assert [
        r.color for r in settings if isinstance(r, f.channels.UpdateColorRequest)
    ] == [0, 9]
    assert settings[0].background_emoji_id == 32 and settings[1].for_profile
    assert {type(r) for r in settings} == set(SETTINGS[:-1])
    assert all(
        getattr(r, "channel", getattr(r, "peer", None)) is client.destination
        for r in settings
    )
    [edit] = [r for r in client.requests if isinstance(r, f.channels.EditPhotoRequest)]
    assert edit.photo.video.name.endswith(".mp4") and edit.photo.video_start_ts == 0.5
    assert all(not path.exists() for path in client.uploads)
    client.requests.clear()
    run_json(args)
    assert not any(isinstance(r, SETTINGS) for r in client.requests)


@pytest.mark.parametrize("flood", [True, False])
def test_rejection(config_env, monkeypatch, run_json, capsys, flood):
    client = AppearanceClient()
    client.refusal = (
        errors.FloodWaitError(None, capture=90)
        if flood
        else errors.ChatAdminRequiredError(None)
    )
    make_session_fake(monkeypatch, client)
    run_json(["clone", "init", "@source", "--json"], code=5 if flood else 0)
    assert any(
        isinstance(r, f.channels.SetMainProfileTabRequest) for r in client.requests
    ) == (not flood)


def test_passive_restrictions_and_events(config_env, monkeypatch, run_json):
    seed_clone()

    class Client(VerifyClient):
        async def __call__(self, request):
            assert not isinstance(request, FORBIDDEN + SETTINGS)
            result = await super().__call__(request)
            if (
                isinstance(request, f.channels.GetFullChannelRequest)
                and request.channel is self.source
            ):
                result.full_chat.slowmode_seconds = 60
                result.full_chat.paid_reactions_available = True
                result.full_chat.guard_bot_id = 777
                result.full_chat.has_welcome_messages = True
            return result

    client = Client(
        [messages.service(2, 123, t.MessageActionTodoCompletions([1], []))], []
    )
    client.source.noforwards = True
    client.source.linked_community_id = 777
    client.source.default_banned_rights = t.ChatBannedRights(None, send_messages=True)
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert {
        "noforwards",
        "default_banned_rights",
        "slowmode_seconds",
        "paid_reactions_available",
        "linked_community_id",
        "guard_bot_id",
        "has_welcome_messages",
    } <= {m["field"] for m in report["mismatches"]}
    assert report["metadata"]["source_events"] == [
        {
            "leg": "posts",
            "source_id": 2,
            "action": "MessageActionTodoCompletions",
            "completed": 1,
            "incompleted": 0,
        }
    ]


def test_discussion_settings_and_call_summary(config_env, monkeypatch, run_json):
    from tests.fakes.clone import seed_comments_clone
    from tests.test_cli_clone_verify import VerifyCommentsClient

    seed_comments_clone()
    event = messages.service(
        7,
        55,
        t.MessageActionConferenceCall(
            99, video=True, duration=42, other_participants=[t.PeerUser(91234)]
        ),
    )
    client = VerifyCommentsClient([], [], [event], [])
    client.source_group.noforwards = True
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "verify", "@source", "--json"], code=2)
    assert {"leg": "discussion", "field": "noforwards"} in report["mismatches"]
    [row] = report["metadata"]["source_events"]
    assert row["duration"] == 42 and row["video"] and row["participant_count"] == 1
    assert "91234" not in str(row)


def test_service_event_details_are_read_only(config_env, monkeypatch, run_json):
    seed_clone()
    answer = t.PollAnswer(t.TextWithEntities("private text", []), b"option")
    actions = [
        t.MessageActionPollAppendAnswer(answer),
        t.MessageActionPollDeleteAnswer(answer),
        t.MessageActionPhoneCall(123456, reason=t.PhoneCallDiscardReasonMissed()),
        t.MessageActionTodoAppendTasks(
            [t.TodoItem(8, t.TextWithEntities("private text", []))]
        ),
    ]
    items = [messages.service(i, 123, a) for i, a in enumerate(actions, 2)]
    for item in items:
        item.reply_to = t.MessageReplyHeader(reply_to_msg_id=1)
    client = VerifyClient(items, [])
    make_session_fake(monkeypatch, client)
    rows = run_json(["clone", "verify", "@source", "--json"])["metadata"][
        "source_events"
    ]
    events = {r["source_id"]: r for r in rows}
    assert events[2]["option_hex"] == events[3]["option_hex"] == b"option".hex()
    assert events[4]["discard_reason"] == "PhoneCallDiscardReasonMissed"
    assert events[5]["task_ids"] == [8]
    assert all(row["parent_id"] == 1 for row in rows)
    assert "123456" not in str(rows) and "private text" not in str(rows)


def test_linked_discussion_creation_only(config_env, monkeypatch, run_json):
    from tests.fakes.clone_init import channel

    client = AppearanceClient()
    client.linked = channel(
        777, "discussion", broadcast=False, megagroup=True, color=t.PeerColor(5)
    )
    make_session_fake(monkeypatch, client)
    args = ["clone", "init", "@source", "--json"]
    run_json(args)
    assert any(
        isinstance(r, f.channels.UpdateColorRequest)
        and r.channel is client.discussion
        and r.color == 5
        for r in client.requests
    )
    client.requests.clear()
    run_json(args)
    assert not any(isinstance(r, SETTINGS) for r in client.requests)


@pytest.mark.parametrize("case", ["same", "loss", "denied", "empty", "defaults"])
def test_compare_template_content_without_recipient_data(
    config_env, monkeypatch, run_json, case
):
    seed_clone()

    class Client(VerifyClient):
        async def __call__(self, request):
            if isinstance(request, f.ephemeral.GetWelcomeMessagesRequest):
                origin = request.peer is self.source
                if case == "denied":
                    raise errors.ChatAdminRequiredError(None)
                item = t.EphemeralMessage(
                    3 if origin else 55,
                    t.PeerUser(7),
                    0,
                    None,
                    "private template",
                    welcome_template=True,
                    invert_media=False if case == "defaults" and origin else None,
                    entities=[]
                    if case == "loss" and not origin
                    else [t.MessageEntityBold(0, 7)],
                )
                return t.ephemeral.WelcomeMessages(9, [] if case == "empty" else [item])
            result = await super().__call__(request)
            if isinstance(request, f.channels.GetFullChannelRequest):
                result.full_chat.has_welcome_messages = True
            return result

    client = Client([], [])
    make_session_fake(monkeypatch, client)
    report = run_json(
        ["clone", "verify", "@source", "--json"],
        code=0 if case in {"same", "defaults"} else 2,
    )
    assert "private template" not in str(report)
    if case not in {"same", "defaults"}:
        assert report["mismatches"][0]["field"] == "welcome_messages"
    if case == "denied":
        assert report["mismatches"][0]["reason"] == "admin_required"


@pytest.mark.parametrize("side", ["source", "destination", "both"])
def test_community_uses_fresh_matching_peer_only(
    config_env, monkeypatch, run_json, side
):
    from copy import copy

    seed_clone()

    class Client(VerifyClient):
        async def __call__(self, request):
            assert not type(request).__module__.endswith(".communities")
            result = await super().__call__(request)
            if isinstance(request, f.channels.GetFullChannelRequest):
                current = t.Channel(request.channel.id, "x", t.ChatPhotoEmpty(), None)
                current.linked_community_id = (
                    777
                    if side == "both" or current.id == getattr(self, side).id
                    else None
                )
                unrelated = copy(current)
                unrelated.id = 4321
                unrelated.linked_community_id = 3344
                result.chats = [unrelated, current]
            return result

    client = Client([], [])
    make_session_fake(monkeypatch, client)
    report = run_json(
        ["clone", "verify", "@source", "--json"], code=0 if side == "both" else 2
    )
    assert [m["field"] for m in report["mismatches"]] == (
        [] if side == "both" else ["linked_community_id"]
    )
