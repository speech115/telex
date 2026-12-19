"""CLI-seam tests for dialog, react/pin/vote/bot, profile, and send/read extras."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex.cli import main
from tests.conftest import FakeClient, make_session_fake


class _ExtrasFake(FakeClient):
    def __init__(self, *, handler, messages_by_id=None, **kwargs):
        super().__init__(**kwargs)
        self._handler = handler
        self._messages_by_id = dict(messages_by_id or {})

    async def __call__(self, request):
        if isinstance(
            request,
            (
                functions.upload.SaveFilePartRequest,
                functions.upload.SaveBigFilePartRequest,
            ),
        ):
            return True
        self.call_requests.append(request)
        return self._handler(request)

    async def get_messages(self, peer, *, ids=None):
        if isinstance(ids, int):
            return self._messages_by_id.get(ids)
        return [self._messages_by_id.get(i) for i in (ids or ())]

    async def get_input_entity(self, ref):
        entity = await self.get_entity(ref)
        if isinstance(entity, types.Channel):
            return types.InputPeerChannel(entity.id, entity.access_hash or 0)
        if isinstance(entity, types.Chat):
            return types.InputPeerChat(entity.id)
        return types.InputPeerUser(entity.id, entity.access_hash or 0)


def _channel(cid: int = 1001, title: str = "Chan", megagroup: bool = False):
    return types.Channel(
        id=cid,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        access_hash=555,
        broadcast=not megagroup,
        megagroup=megagroup,
    )


def test_dialog_state_commands(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel()
    fake = _ExtrasFake(handler=lambda _r: True, entities={"@chan": ch})
    make_session_fake(monkeypatch, fake)

    assert main(["--json", "dialog", "mark-read", "@chan", "--max-id", "50"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "read"
    assert isinstance(fake.call_requests[-1], functions.channels.ReadHistoryRequest)

    assert main(["--json", "dialog", "mark-unread", "@chan"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unread"
    assert isinstance(
        fake.call_requests[-1], functions.messages.MarkDialogUnreadRequest
    )

    assert (
        main(["--json", "dialog", "mute", "@chan", "--until", "2027-01-01T00:00:00Z"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "muted"
    assert isinstance(
        fake.call_requests[-1], functions.account.UpdateNotifySettingsRequest
    )

    assert main(["--json", "dialog", "mute", "@chan", "--unmute"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unmuted"

    assert main(["--json", "dialog", "pin", "@chan"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pinned"
    assert isinstance(fake.call_requests[-1], functions.messages.ToggleDialogPinRequest)

    assert main(["--json", "dialog", "archive", "@chan"]) == 0
    assert json.loads(capsys.readouterr().out)["folder_id"] == 1
    assert isinstance(fake.call_requests[-1], functions.folders.EditPeerFoldersRequest)

    assert main(["--json", "dialog", "archive", "@chan", "--unarchive"]) == 0
    assert json.loads(capsys.readouterr().out)["folder_id"] == 0


def test_react_pin_vote_and_bot_click(config_env, monkeypatch, capsys):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel()
    poll_msg = SimpleNamespace(
        id=10,
        media=types.MessageMediaPoll(
            poll=types.Poll(
                id=99,
                question=types.TextWithEntities(text="Pick?", entities=[]),
                answers=[
                    types.PollAnswer(
                        text=types.TextWithEntities(text="Yes", entities=[]),
                        option=b"0",
                    ),
                    types.PollAnswer(
                        text=types.TextWithEntities(text="No", entities=[]),
                        option=b"1",
                    ),
                ],
                hash=0,
            ),
            results=types.PollResults(),
        ),
    )
    btn_msg = SimpleNamespace(
        id=11,
        reply_markup=types.ReplyInlineMarkup(
            rows=[
                types.KeyboardInlineButtonRow(
                    buttons=[
                        types.KeyboardInlineButton(
                            text="Pay now",
                            type=types.InlineButtonTypeCallback(data=b"pay:1"),
                        ),
                        types.KeyboardInlineButton(
                            text="Docs",
                            type=types.InlineButtonTypeUrl(url="https://example.com"),
                        ),
                    ]
                )
            ]
        ),
    )

    def on_call(req):
        if isinstance(req, functions.messages.GetBotCallbackAnswerRequest):
            if req.data == b"slow":
                raise telethon_errors.BotResponseTimeoutError(request=req)
            return SimpleNamespace(message="Paid", alert=False, url=None, cache_time=0)
        return SimpleNamespace()

    fake = _ExtrasFake(
        handler=on_call,
        entities={"@chan": ch},
        messages_by_id={10: poll_msg, 11: btn_msg},
    )
    make_session_fake(monkeypatch, fake)

    assert main(["--json", "react", "@chan", "10", "🔥", "--big"]) == 0
    assert json.loads(capsys.readouterr().out)["emoji"] == "🔥"

    assert main(["--json", "react", "@chan", "10", "--clear"]) == 0
    assert json.loads(capsys.readouterr().out)["cleared"] is True

    assert main(["--json", "pin", "@chan", "10", "--silent"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pinned"

    assert main(["--json", "vote", "@chan", "10", "Yes"]) == 0
    assert json.loads(capsys.readouterr().out)["voted"] == ["Yes"]
    assert fake.call_requests[-1].options == [b"0"]

    assert main(["--json", "bot", "click", "@chan", "11", "--button", "Pay now"]) == 0
    clicked = json.loads(capsys.readouterr().out)
    assert clicked["status"] == "ok"
    assert clicked["callback_message"] == "Paid"

    assert main(["--json", "bot", "click", "@chan", "11", "--index", "1"]) == 0
    url_btn = json.loads(capsys.readouterr().out)
    assert url_btn["kind"] == "url"
    assert url_btn["callback_url"] == "https://example.com"

    assert main(["--json", "bot", "click", "@chan", "11", "--data-hex", "706179"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert fake.call_requests[-1].data == b"pay"

    assert main(["--json", "bot", "click", "@chan", "11", "--data", "slow"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "timeout"


def test_send_album_schedule_poll_and_comments_and_profile(
    config_env, monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("TELEX_READONLY", "0")
    ch = _channel(1001, "MainChan")
    disc = _channel(2002, "MainChan Chat", megagroup=True)
    f1 = tmp_path / "a.jpg"
    f2 = tmp_path / "b.jpg"
    f1.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
    f2.write_bytes(b"\xff\xd8\xff\xe0" + b"1" * 32)

    comment_msg = SimpleNamespace(
        id=901,
        date=datetime(2026, 12, 14, tzinfo=UTC),
        message="great post",
        raw_text="great post",
        out=False,
        media=None,
        entities=None,
        sender=types.User(id=55, first_name="Fan"),
        sender_id=55,
        reply_to=None,
        reply_to_msg_id=500,
        fwd_from=None,
        forward=None,
        grouped_id=None,
        edit_date=None,
        views=None,
        forwards=None,
        post=False,
        pinned=False,
        noforwards=False,
        reactions=None,
        via_bot_id=None,
        action=None,
        topic=500,
        chat=disc,
    )

    def on_call(req):
        if isinstance(req, functions.messages.UploadMediaRequest):
            return types.MessageMediaPhoto(
                photo=types.Photo(
                    id=1,
                    access_hash=2,
                    file_reference=b"ref",
                    date=datetime(2026, 1, 1, tzinfo=UTC),
                    sizes=[],
                    dc_id=2,
                )
            )
        if isinstance(req, functions.messages.SendMultiMediaRequest):
            return SimpleNamespace(
                updates=[
                    types.UpdateMessageID(id=100 + i, random_id=item.random_id)
                    for i, item in enumerate(req.multi_media)
                ]
            )
        if isinstance(
            req,
            (
                functions.messages.SendMessageRequest,
                functions.messages.SendMediaRequest,
            ),
        ):
            return SimpleNamespace(
                updates=[types.UpdateMessageID(id=77, random_id=req.random_id)]
            )
        if isinstance(req, functions.messages.GetDiscussionMessageRequest):
            return SimpleNamespace(
                messages=[SimpleNamespace(id=500, peer_id=types.PeerChannel(2002))],
                chats=[disc],
            )
        return SimpleNamespace()

    fake = _ExtrasFake(
        handler=on_call,
        entities={"@chan": ch},
        messages=[comment_msg],
    )
    make_session_fake(monkeypatch, fake)

    assert (
        main(
            [
                "--json",
                "send",
                "@chan",
                "--file",
                str(f1),
                "--file",
                str(f2),
                "--caption",
                "two pics",
                "--schedule",
                "2027-01-01T10:00:00Z",
            ]
        )
        == 0
    )
    album = json.loads(capsys.readouterr().out)
    assert album["message_ids"] == [100, 101]
    assert album["file_names"] == ["a.jpg", "b.jpg"]
    assert album["scheduled"] is True
    assert album["schedule_date"].startswith("2027-01-01T10:00:00")

    assert (
        main(
            [
                "--json",
                "send",
                "@chan",
                "--poll",
                "Best?",
                "--option",
                "A",
                "--option",
                "B",
                "--quiz",
                "--correct",
                "0",
            ]
        )
        == 0
    )
    polled = json.loads(capsys.readouterr().out)
    assert polled["poll"] == "Best?"
    assert isinstance(fake.call_requests[-1].media, types.InputMediaPoll)

    assert main(["--json", "send", "@chan", "Nice!", "--comments-of", "42"]) == 0
    commented = json.loads(capsys.readouterr().out)
    assert commented["to"]["id"] == 2002
    assert fake.call_requests[-1].reply_to.reply_to_msg_id == 500

    assert main(["--json", "read", "@chan", "--comments-of", "42", "--live"]) == 0
    read_comments = json.loads(capsys.readouterr().out)
    assert read_comments["comments_of"] == 42
    assert read_comments["messages"][0]["id"] == 901

    assert (
        main(
            [
                "--json",
                "profile",
                "set",
                "--first-name",
                "Alex",
                "--bio",
                "Builder",
                "--username",
                "@alex_test",
                "--photo",
                str(f1),
            ]
        )
        == 0
    )
    prof = json.loads(capsys.readouterr().out)
    assert prof["updated"] == ["first_name", "bio", "username", "photo"]

    assert main(["--json", "profile", "set", "--username", ""]) == 2
    capsys.readouterr()

    assert (
        main(
            [
                "--json",
                "send",
                "@chan",
                "past",
                "--schedule",
                "2020-01-01T00:00:00Z",
            ]
        )
        == 2
    )
    capsys.readouterr()
