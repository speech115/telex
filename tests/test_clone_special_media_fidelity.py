"""CLI-seam TDD tests for maximal safe fidelity across special Telegram media."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import CloneReuploadClient, message, seed_clone
from tgcli.cli import main
from tgcli.clone import fidelity


def _utf16_slices(request) -> list[tuple[type, str]]:
    raw = (request.message or "").encode("utf-16-le")
    return [
        (
            type(ent),
            raw[2 * ent.offset : 2 * (ent.offset + ent.length)].decode("utf-16-le"),
        )
        for ent in request.entities or []
    ]


def _sample_photo(photo_id: int = 10, w: int = 1280, h: int = 720) -> types.Photo:
    return types.Photo(
        id=photo_id,
        access_hash=111222333,
        file_reference=b"ref",
        date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        sizes=[types.PhotoSize(type="y", w=w, h=h, size=4096)],
        dc_id=2,
    )


def _sample_doc(
    doc_id: int = 20,
    *,
    filename: str = "clip.mp4",
    mime: str = "video/mp4",
    size: int = 2048,
    attributes: list | None = None,
) -> types.Document:
    attrs = (
        attributes
        if attributes is not None
        else [
            types.DocumentAttributeFilename(file_name=filename),
            types.DocumentAttributeVideo(duration=12.0, w=640, h=480),
        ]
    )
    return types.Document(
        id=doc_id,
        access_hash=444555666,
        file_reference=b"ref",
        date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        mime_type=mime,
        size=size,
        dc_id=2,
        attributes=attrs,
    )


def test_cli_poll_preserves_flags_correct_option_and_nested_attachments_without_voting(
    config_env, monkeypatch, capsys
):
    seed_clone()
    media = types.MessageMediaPoll(
        poll=types.Poll(
            id=55,
            question=types.TextWithEntities(
                text="🚀 Quiz?", entities=[types.MessageEntityBold(offset=3, length=4)]
            ),
            answers=[
                types.PollAnswer(
                    text=types.TextWithEntities(
                        text="Alpha",
                        entities=[types.MessageEntityItalic(offset=0, length=5)],
                    ),
                    option=b"0",
                    media=types.MessageMediaPhoto(photo=_sample_photo(11, 800, 600)),
                    added_by=types.PeerUser(42),
                ),
                types.PollAnswer(
                    text=types.TextWithEntities(text="Beta", entities=[]),
                    option=b"1",
                ),
            ],
            hash=0,
            closed=True,
            public_voters=True,
            multiple_choice=True,
            quiz=True,
            open_answers=True,
            revoting_disabled=True,
            shuffle_answers=True,
            hide_results_until_close=True,
            subscribers_only=True,
            close_period=90,
            close_date=dt.datetime(2026, 5, 1, 12, 0, tzinfo=dt.UTC),
            countries_iso2=["US", "DE"],
        ),
        results=types.PollResults(
            results=[
                types.PollAnswerVoters(option=b"0", voters=3, correct=True),
                types.PollAnswerVoters(option=b"1", voters=1, correct=False),
            ],
            total_voters=4,
            solution="Because math",
            solution_entities=[types.MessageEntityUnderline(offset=8, length=4)],
            solution_media=types.MessageMediaDocument(
                document=_sample_doc(21, filename="proof.pdf", mime="application/pdf")
            ),
        ),
        attached_media=types.MessageMediaPhoto(
            photo=_sample_photo(12, 1920, 1080), spoiler=True
        ),
    )
    client = CloneReuploadClient([message(2, media=media)], protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["snapshots"] == 1
    assert not any(
        isinstance(req, functions.messages.SendVoteRequest) for req in client.requests
    )
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    text = sent.message
    assert "викторина" in text
    assert "закрыт" in text
    assert "публичный" in text
    assert "несколько вариантов" in text
    assert "свободные варианты" in text
    assert "без переголосования" in text
    assert "перемешивание вариантов" in text
    assert "скрыты до закрытия" in text
    assert "подписчиков" in text
    assert "90 сек." in text
    assert "2026-05-01 12:00 UTC" in text
    assert "US, DE" in text
    assert "✓ Alpha" in text
    assert "user:42" in text
    assert "800×600" in text
    assert "1920×1080" in text
    assert "спойлер" in text
    assert "proof.pdf" in text
    assert "111222333" not in text
    assert "444555666" not in text
    assert _utf16_slices(sent) == [
        (types.MessageEntityBold, "Quiz"),
        (types.MessageEntityItalic, "Alpha"),
        (types.MessageEntityUnderline, "math"),
    ]


def test_cli_todo_preserves_permissions_completions_and_entities(
    config_env, monkeypatch, capsys
):
    seed_clone()
    todo = types.MessageMediaToDo(
        todo=types.TodoList(
            title=types.TextWithEntities(
                text="🎯 Release",
                entities=[types.MessageEntityBold(offset=3, length=7)],
            ),
            list=[
                types.TodoItem(
                    id=1,
                    title=types.TextWithEntities(
                        text="Ship",
                        entities=[types.MessageEntityCode(offset=0, length=4)],
                    ),
                ),
                types.TodoItem(
                    id=2,
                    title=types.TextWithEntities(text="Celebrate", entities=[]),
                ),
            ],
            others_can_append=True,
            others_can_complete=True,
        ),
        completions=[
            types.TodoCompletion(
                id=1,
                completed_by=types.PeerUser(7),
                date=dt.datetime(2026, 6, 2, 10, 30, tzinfo=dt.UTC),
            )
        ],
    )
    client = CloneReuploadClient([message(2, media=todo)], protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["snapshots"] == 1
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    assert "[x] Ship" in sent.message
    assert "user:7" in sent.message
    assert "2026-06-02 10:30 UTC" in sent.message
    assert "[ ] Celebrate" in sent.message
    assert "добавление другими" in sent.message
    assert "отметка выполнения другими" in sent.message
    assert _utf16_slices(sent) == [
        (types.MessageEntityBold, "Release"),
        (types.MessageEntityCode, "Ship"),
    ]


def test_cli_story_renders_hydrated_item_and_never_fetches_story_rpcs(
    config_env, monkeypatch, capsys
):
    seed_clone()
    story_item = types.StoryItem(
        id=901,
        date=dt.datetime(2026, 7, 1, 8, 0, tzinfo=dt.UTC),
        expire_date=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
        media=types.MessageMediaPhoto(photo=_sample_photo(30, 1080, 1920)),
        pinned=True,
        noforwards=True,
        close_friends=True,
        caption="🔥 Story caption",
        entities=[types.MessageEntityBold(offset=3, length=5)],
        music=_sample_doc(
            31,
            filename="track.mp3",
            mime="audio/mpeg",
            attributes=[
                types.DocumentAttributeAudio(
                    duration=180, title="Theme", performer="Band"
                )
            ],
        ),
        media_areas=[
            types.MediaAreaUrl(
                coordinates=types.MediaAreaCoordinates(0, 0, 1, 1, 0),
                url="https://example.org/story",
            ),
            types.MediaAreaChannelPost(
                coordinates=types.MediaAreaCoordinates(0, 0, 1, 1, 0),
                channel_id=777,
                msg_id=12,
            ),
        ],
    )
    skipped_story = types.MessageMediaStory(
        peer=types.PeerUser(88),
        id=902,
        story=types.StoryItemSkipped(
            id=902,
            date=dt.datetime(2026, 7, 1, 9, 0, tzinfo=dt.UTC),
            expire_date=dt.datetime(2026, 7, 2, 9, 0, tzinfo=dt.UTC),
            close_friends=True,
        ),
    )
    deleted_story = types.MessageMediaStory(
        peer=types.PeerUser(88),
        id=903,
        story=types.StoryItemDeleted(id=903),
    )

    class StoryClient(CloneReuploadClient):
        async def get_entity(self, ref):
            if isinstance(ref, types.PeerUser):
                return SimpleNamespace(
                    id=88, first_name="Alice", last_name="Ng", username="aliceng"
                )
            return await super().get_entity(ref)

    client = StoryClient(
        [
            message(
                2,
                media=types.MessageMediaStory(
                    peer=types.PeerUser(88),
                    id=901,
                    via_mention=True,
                    story=story_item,
                ),
                message="Outer note",
                entities=[types.MessageEntityItalic(offset=0, length=5)],
            ),
            message(3, media=skipped_story),
            message(4, media=deleted_story),
        ],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["snapshots"] == 3
    assert not any(
        "stories" in type(req).__module__.lower()
        or "story" in type(req).__name__.lower()
        for req in client.requests
    )
    sends = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    hydrated = sends[0]
    assert "Alice Ng" in hydrated.message
    assert "901" in hydrated.message
    assert "упоминание" in hydrated.message.lower()
    assert "защищена от пересылки" in hydrated.message
    assert "близкие друзья" in hydrated.message
    assert "1080×1920" in hydrated.message
    assert "Band" in hydrated.message and "Theme" in hydrated.message
    assert "https://example.org/story" in hydrated.message
    assert "channel:777#12" in hydrated.message
    assert "Story caption" in hydrated.message
    assert "Outer note" in hydrated.message
    assert _utf16_slices(hydrated) == [
        (types.MessageEntityTextUrl, "Alice Ng"),
        (types.MessageEntityBold, "Story"),
        (types.MessageEntityItalic, "Outer"),
    ]
    assert "пропущена" in sends[1].message and "просмотр" in sends[1].message
    assert "удалена" in sends[2].message and "903" in sends[2].message


def test_cli_paid_media_surfaces_locked_and_unlocked_items_and_caption_entities(
    config_env, monkeypatch, capsys
):
    seed_clone()
    paid = types.MessageMediaPaidMedia(
        stars_amount=150,
        extended_media=[
            types.MessageExtendedMedia(
                media=types.MessageMediaPhoto(photo=_sample_photo(40, 1024, 768))
            ),
            types.MessageExtendedMediaPreview(w=1920, h=1080, video_duration=45),
        ],
    )
    client = CloneReuploadClient(
        [
            message(
                2,
                media=paid,
                message="⭐ VIP caption",
                entities=[types.MessageEntityBold(offset=2, length=3)],
            )
        ],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["snapshots"] == 1
    assert not any(
        "payments" in type(req).__module__.lower() for req in client.requests
    )
    [sent] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    assert "150 ★" in sent.message
    assert "разблокировано" in sent.message and "1024×768" in sent.message
    assert "заблокировано" in sent.message and "1920×1080" in sent.message
    assert "45 сек." in sent.message
    assert "оплата не выполняется" in sent.message
    assert _utf16_slices(sent) == [(types.MessageEntityBold, "VIP")]


def test_cli_giveaway_and_results_preserve_all_metadata(
    config_env, monkeypatch, capsys
):
    seed_clone()
    giveaway = types.MessageMediaGiveaway(
        channels=[101, 202],
        quantity=5,
        until_date=dt.datetime(2026, 8, 10, 18, 0, tzinfo=dt.UTC),
        only_new_subscribers=True,
        winners_are_visible=True,
        countries_iso2=["NL", "FR"],
        prize_description="Bonus mug",
        months=12,
        stars=500,
    )
    results = types.MessageMediaGiveawayResults(
        channel_id=101,
        launch_msg_id=44,
        winners_count=5,
        unclaimed_count=1,
        winners=[9001, 9002],
        until_date=dt.datetime(2026, 8, 10, 18, 0, tzinfo=dt.UTC),
        only_new_subscribers=True,
        refunded=True,
        additional_peers_count=3,
        months=12,
        stars=500,
        prize_description="Bonus mug",
    )
    client = CloneReuploadClient(
        [message(2, media=giveaway), message(3, media=results)],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["snapshots"] == 2
    sends = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    g_text, r_text = sends[0].message, sends[1].message
    assert "channel:101, channel:202" in g_text
    assert "NL, FR" in g_text
    assert "только новые подписчики" in g_text
    assert "открытый" in g_text
    assert "Bonus mug" in g_text
    assert "2026-08-10 18:00 UTC" in g_text

    assert "channel:101" in r_text
    assert "#44" in r_text
    assert "user:9001, user:9002" in r_text
    assert "refunded" in r_text or "возвращ" in r_text
    assert "3" in r_text
    assert "Bonus mug" in r_text
    assert "только новые подписчики" in r_text
    assert "2026-08-10 18:00 UTC" in r_text


def test_cli_game_invoice_and_video_stream_snapshot_without_dropping_or_leaking(
    config_env, monkeypatch, capsys
):
    seed_clone()
    game_media = types.MessageMediaGame(
        game=types.Game(
            id=5,
            access_hash=888777666,
            short_name="tetris",
            title="Block Drop",
            description="Classic puzzle",
            photo=_sample_photo(50, 640, 360),
            document=_sample_doc(51, filename="demo.mp4", mime="video/mp4"),
        )
    )
    invoice_media = types.MessageMediaInvoice(
        title="Pro Plan",
        description="Monthly access",
        currency="XTR",
        total_amount=250,
        start_param="buy_pro",
        shipping_address_requested=True,
        test=True,
        photo=types.WebDocument(
            url="https://example.org/inv.png",
            access_hash=555444333,
            size=1024,
            mime_type="image/png",
            attributes=[],
        ),
        receipt_msg_id=777,
        extended_media=types.MessageExtendedMedia(
            media=types.MessageMediaPhoto(photo=_sample_photo(52, 500, 500))
        ),
    )
    stream_media = types.MessageMediaVideoStream(
        call=types.InputGroupCall(id=606, access_hash=123987654),
        rtmp_stream=True,
    )
    client = CloneReuploadClient(
        [
            message(
                2,
                media=game_media,
                message="Play now",
                entities=[types.MessageEntityBold(offset=0, length=4)],
            ),
            message(
                3,
                media=invoice_media,
                message="Checkout info",
                entities=[types.MessageEntityItalic(offset=0, length=8)],
            ),
            message(
                4,
                media=stream_media,
                message="Watch live",
                entities=[types.MessageEntityUnderline(offset=0, length=5)],
            ),
        ],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 3
    assert sync["snapshots"] == 3
    assert sync["skipped_unsupported"] == []
    assert not any(
        "payments" in type(req).__module__.lower() for req in client.requests
    )
    sends = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    game_send, inv_send, stream_send = sends

    assert "Block Drop" in game_send.message
    assert "tetris" in game_send.message
    assert "Classic puzzle" in game_send.message
    assert "640×360" in game_send.message
    assert "demo.mp4" in game_send.message
    assert "888777666" not in game_send.message
    assert _utf16_slices(game_send) == [(types.MessageEntityBold, "Play")]

    assert "Pro Plan" in inv_send.message
    assert "Monthly access" in inv_send.message
    assert "250 XTR" in inv_send.message
    assert "https://example.org/inv.png" in inv_send.message
    assert "500×500" in inv_send.message
    assert "тестовый" in inv_send.message.lower()
    assert "адрес доставки" in inv_send.message.lower()
    assert "555444333" not in inv_send.message
    assert "777" not in inv_send.message
    assert _utf16_slices(inv_send) == [(types.MessageEntityItalic, "Checkout")]

    assert "606" in stream_send.message
    assert "RTMP" in stream_send.message
    assert "123987654" not in stream_send.message
    assert _utf16_slices(stream_send) == [(types.MessageEntityUnderline, "Watch")]


def test_cli_geolive_downgrades_safely_to_static_geo_and_exposes_dropped_metadata(
    config_env, monkeypatch, capsys
):
    seed_clone()
    live_geo = types.MessageMediaGeoLive(
        geo=types.GeoPoint(long=37.61, lat=55.75, access_hash=1, accuracy_radius=15),
        period=900,
        heading=270,
        proximity_notification_radius=200,
    )
    empty_live_geo = types.MessageMediaGeoLive(geo=types.GeoPointEmpty(), period=60)
    client = CloneReuploadClient(
        [message(2, media=live_geo), message(3, media=empty_live_geo)],
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 1
    assert sync["skipped_unsupported"] == [{"id": 3, "kind": "MessageMediaGeoLive"}]
    media_sends = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMediaRequest)
    ]
    assert len(media_sends) == 1
    assert isinstance(media_sends[0].media, types.InputMediaGeoPoint)
    assert not isinstance(media_sends[0].media, types.InputMediaGeoLive)
    assert media_sends[0].media.geo_point.lat == 55.75
    assert media_sends[0].media.geo_point.long == 37.61
    assert media_sends[0].media.geo_point.accuracy_radius == 15
    assert fidelity.dropped_geolive_metadata(live_geo) == {
        "period": 900,
        "heading": 270,
        "proximity_notification_radius": 200,
    }
    assert (
        fidelity.dropped_geolive_metadata(
            types.MessageMediaGeo(
                geo=types.GeoPoint(long=37.61, lat=55.75, access_hash=1)
            )
        )
        is None
    )


def test_widget_protected_snapshot(config_env, monkeypatch, run_json):
    seed_clone()
    widget = types.MessageMediaWidget(
        340, 180, b"secret", public_data="secret", chat_data="secret"
    )
    client = CloneReuploadClient(
        [message(2, media=widget, message="Caption", noforwards=True)]
    )
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--json"])
    assert report["sync"]["snapshots"] == 1
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "340×180" in sent.message and "Caption" in sent.message
    assert "secret" not in sent.message and "secret" not in str(report)
