import datetime as dt
import json

import pytest
from telethon.tl import types

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli.cli import main

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


def _msg(msg_id: int, **kwargs) -> types.Message:
    return types.Message(
        id=msg_id,
        peer_id=types.PeerChannel(100),
        date=dt.datetime(2026, 12, 9, 6, 0, tzinfo=dt.UTC),
        message=kwargs.pop("message", ""),
        **kwargs,
    )


def test_read_exposes_poll_todo_contact_geo_venue_story_webpage_and_paid(
    config_env, monkeypatch, capsys
):
    poll = types.MessageMediaPoll(
        poll=types.Poll(
            id=1,
            question=types.TextWithEntities(text="Lunch?", entities=[]),
            answers=[
                types.PollAnswer(
                    text=types.TextWithEntities(text="Pizza", entities=[]),
                    option=b"0",
                ),
                types.PollAnswer(
                    text=types.TextWithEntities(text="Sushi", entities=[]),
                    option=b"1",
                ),
            ],
            hash=0,
        ),
        results=types.PollResults(
            results=[
                types.PollAnswerVoters(option=b"0", voters=3),
                types.PollAnswerVoters(option=b"1", voters=1),
            ],
            total_voters=4,
        ),
    )
    todo = types.MessageMediaToDo(
        todo=types.TodoList(
            title=types.TextWithEntities(text="Release", entities=[]),
            list=[
                types.TodoItem(
                    id=1, title=types.TextWithEntities(text="Tests", entities=[])
                ),
                types.TodoItem(
                    id=2, title=types.TextWithEntities(text="Deploy", entities=[])
                ),
            ],
        ),
        completions=[
            types.TodoCompletion(
                id=1,
                completed_by=types.PeerUser(7),
                date=dt.datetime(2026, 12, 9, 6, 0, tzinfo=dt.UTC),
            )
        ],
    )
    contact = types.MessageMediaContact(
        phone_number="+15551234567",
        first_name="Ada",
        last_name="Lovelace",
        vcard="",
        user_id=42,
    )
    venue = types.MessageMediaVenue(
        geo=types.GeoPoint(long=55.27, lat=25.20, access_hash=0),
        title="Cafe",
        address="Downtown",
        provider="foursquare",
        venue_id="v1",
        venue_type="food",
    )
    story = types.MessageMediaStory(peer=types.PeerUser(99), id=12, via_mention=True)
    webpage = types.MessageMediaWebPage(
        webpage=types.WebPage(
            id=1,
            url="https://example.com/post",
            display_url="example.com/post",
            hash=0,
            site_name="Example",
            title="Article Title",
            description="Short summary",
        )
    )
    paid = types.MessageMediaPaidMedia(
        stars_amount=50,
        extended_media=[types.MessageExtendedMediaPreview(w=100, h=100)],
    )
    invoice = types.MessageMediaInvoice(
        title="Pro Plan",
        description="Monthly",
        currency="USD",
        total_amount=2000,
        start_param="p",
    )
    dice = types.MessageMediaDice(value=6, emoticon="🎲")

    messages = [
        _msg(9, media=poll),
        _msg(8, media=todo),
        _msg(7, media=contact),
        _msg(6, media=venue),
        _msg(5, media=story),
        _msg(4, media=webpage, message="https://example.com/post"),
        _msg(3, media=paid),
        _msg(2, media=invoice),
        _msg(1, media=dice),
    ]
    entity = ns(id=100, title="Chan", username="chan", broadcast=True)
    make_session_fake(
        monkeypatch, FakeClient(messages=messages, entities={"@chan": entity})
    )

    assert main(["--json", "read", "@chan", "--limit", "10"]) == 0
    by_id = {m["id"]: m for m in json.loads(capsys.readouterr().out)["messages"]}

    assert by_id[9]["media_info"]["question"] == "Lunch?"
    assert by_id[9]["media_info"]["total_voters"] == 4
    assert by_id[9]["media_info"]["answers"][0] == {"text": "Pizza", "voters": 3}

    assert by_id[8]["media_info"] == {
        "title": "Release",
        "items": [
            {"id": 1, "text": "Tests", "completed": True},
            {"id": 2, "text": "Deploy", "completed": False},
        ],
    }
    assert by_id[7]["media_info"]["first_name"] == "Ada"
    assert by_id[7]["media_info"]["phone_number"] == "+15551234567"
    assert by_id[6]["media_info"]["title"] == "Cafe"
    assert by_id[6]["media_info"]["lat"] == 25.20
    assert by_id[5]["media_info"] == {
        "peer_id": 99,
        "story_id": 12,
        "via_mention": True,
    }
    assert by_id[4]["media_info"]["title"] == "Article Title"
    assert by_id[4]["media_info"]["site_name"] == "Example"
    assert by_id[3]["media_info"] == {
        "stars_amount": 50,
        "media_count": 1,
        "types": ["MessageExtendedMediaPreview"],
    }
    assert by_id[2]["media_info"]["currency"] == "USD"
    assert by_id[1]["media_info"] == {"emoticon": "🎲", "value": 6}


def test_read_exposes_views_forwards_buttons_factcheck_and_service_action(
    config_env, monkeypatch, capsys
):
    post = _msg(
        20,
        message="Breaking post",
        views=1250,
        forwards=42,
        reply_markup=types.ReplyInlineMarkup(
            rows=[
                types.KeyboardButtonRow(
                    buttons=[
                        types.KeyboardButton(
                            text="Read more",
                            type=types.InlineButtonTypeUrl(url="https://example.com"),
                        ),
                        types.KeyboardButton(
                            text="Vote",
                            type=types.InlineButtonTypeCallback(data=b"1"),
                        ),
                    ]
                )
            ]
        ),
        factcheck=types.FactCheck(
            hash=1,
            text=types.TextWithEntities(text="Verified note", entities=[]),
        ),
    )
    call_msg = types.MessageService(
        id=19,
        peer_id=types.PeerUser(5),
        date=dt.datetime(2026, 12, 9, 5, 0, tzinfo=dt.UTC),
        action=types.MessageActionPhoneCall(
            call_id=1,
            duration=185,
            video=True,
            reason=types.PhoneCallDiscardReasonHangup(),
        ),
    )
    entity = ns(id=100, title="Chan", username="chan", broadcast=True)
    make_session_fake(
        monkeypatch, FakeClient(messages=[post, call_msg], entities={"@chan": entity})
    )

    assert main(["--json", "read", "@chan", "--limit", "5"]) == 0
    by_id = {m["id"]: m for m in json.loads(capsys.readouterr().out)["messages"]}

    assert by_id[20]["views"] == 1250
    assert by_id[20]["forwards"] == 42
    assert by_id[20]["buttons"] == [
        [
            {"text": "Read more", "url": "https://example.com"},
            {"text": "Vote"},
        ]
    ]
    assert by_id[20]["factcheck"] == "Verified note"

    assert by_id[19]["is_service"] is True
    assert by_id[19]["service_action"] == {
        "type": "MessageActionPhoneCall",
        "duration": 185,
        "video": True,
        "reason": "PhoneCallDiscardReasonHangup",
    }
