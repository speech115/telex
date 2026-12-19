"""Unit tests for poll/story snapshot rendering."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import types

from telex.clone import snapshot


def _poll_message(
    *,
    question: str = "Вопрос?",
    counts: list[tuple[str, int]],
    total_voters: int | None = None,
):
    answers = [
        types.PollAnswer(
            text=types.TextWithEntities(text=label, entities=[]),
            option=str(index).encode(),
        )
        for index, (label, _) in enumerate(counts)
    ]
    results = [
        types.PollAnswerVoters(option=str(index).encode(), voters=voters)
        for index, (_, voters) in enumerate(counts)
    ]
    total = (
        sum(voters for _, voters in counts) if total_voters is None else total_voters
    )
    media = types.MessageMediaPoll(
        poll=types.Poll(
            id=1,
            question=types.TextWithEntities(text=question, entities=[]),
            answers=answers,
            hash=7,
            public_voters=False,
            quiz=False,
            closed=False,
        ),
        results=types.PollResults(results=results, total_voters=total),
    )
    return SimpleNamespace(id=1, media=media)


@pytest.mark.asyncio
async def test_render_poll_snapshot_formats_progress_bars_and_percentages():
    full_text, full_entities, full_marker = await snapshot.render(
        None,
        _poll_message(counts=[("Все", 4), ("Никто", 0)]),
    )
    assert "📊 Результаты опроса" in full_text
    assert "Вопрос?" in full_text
    assert f"{'█' * 10} 100% · 4 голоса" in full_text
    assert f"{'░' * 10} 0% · 0 голосов" in full_text
    assert "Проголосовало: 4" in full_text
    assert full_entities == []
    assert full_marker is None

    split_text, split_entities, split_marker = await snapshot.render(
        None,
        _poll_message(counts=[("Да", 2), ("Нет", 2)]),
    )
    assert f"{'█' * 5}{'░' * 5} 50% · 2 голоса" in split_text
    assert split_entities == []
    assert split_marker is None

    skewed_text, skewed_entities, _ = await snapshot.render(
        None,
        _poll_message(counts=[("Да", 3), ("Нет", 1)]),
    )
    assert "75%" in skewed_text and "3 голоса" in skewed_text
    assert "25%" in skewed_text and "1 голос" in skewed_text
    assert skewed_entities == []


@pytest.mark.asyncio
async def test_render_poll_snapshot_formats_russian_vote_plurals():
    text, entities, marker = await snapshot.render(
        None,
        _poll_message(
            counts=[
                ("Один", 1),
                ("Два", 2),
                ("Пять", 5),
                ("Одиннадцать", 11),
                ("Двадцать один", 21),
            ]
        ),
    )
    assert "1 голос\n" in text
    assert "2 голоса\n" in text
    assert "5 голосов\n" in text
    assert "11 голосов\n" in text
    assert "21 голос\n" in text
    assert "Проголосовало: 40" in text
    assert entities == []
    assert marker is None


def test_story_render_treats_private_peer_as_unknown_author():
    """Same refusal shape as attribution._resolve: ChannelPrivateError is an
    RPCError, not a ValueError — a missing author label, never a failed sync."""

    class Client:
        async def get_entity(self, peer):
            raise telethon_errors.ChannelPrivateError(request=None)

    media = types.MessageMediaStory(peer=types.PeerChannel(channel_id=9), id=3)
    message = SimpleNamespace(media=media)
    text, entities, marker = asyncio.run(snapshot.render(Client(), message))
    assert text == "Stories недоступна\nАвтор: неизвестен"
    assert entities == []
    assert marker is None


class VoteClient:
    def __init__(self):
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        raise AssertionError("poll rendering must be offline")


def _anonymous_open_poll_message(*, results=()):
    media = types.MessageMediaPoll(
        poll=types.Poll(
            id=1,
            question=types.TextWithEntities(text="Choose", entities=[]),
            answers=[
                types.PollAnswer(
                    text=types.TextWithEntities(text="First", entities=[]), option=b"0"
                ),
                types.PollAnswer(
                    text=types.TextWithEntities(text="Second", entities=[]), option=b"1"
                ),
            ],
            hash=0,
            public_voters=False,
            quiz=False,
            closed=False,
        ),
        results=types.PollResults(results=list(results), total_voters=10),
    )
    return SimpleNamespace(id=31, media=media)


@pytest.mark.asyncio
async def test_render_skips_vote_for_public_quiz_and_closed_polls():
    client = VoteClient()
    for kwargs in (
        {"public_voters": True},
        {"quiz": True},
        {"closed": True},
    ):
        media = types.MessageMediaPoll(
            poll=types.Poll(
                id=1,
                question=types.TextWithEntities(text="Q", entities=[]),
                answers=[
                    types.PollAnswer(
                        text=types.TextWithEntities(text="A", entities=[]), option=b"0"
                    )
                ],
                hash=0,
                **kwargs,
            ),
            results=types.PollResults(results=[], total_voters=3),
        )
        text, _, marker = await snapshot.render(
            client,
            SimpleNamespace(id=1, media=media),
            peer=object(),
            account_alias="main",
        )
        assert client.requests == []
        assert snapshot.BREAKDOWN_UNAVAILABLE in text
        assert marker == {
            "message_id": 1,
            "status": "skipped",
            "reason": "source_readonly",
        }


@pytest.mark.asyncio
async def test_render_skips_vote_when_sends_blocked(monkeypatch):
    monkeypatch.setenv("TELEX_NO_SEND", "1")
    client = VoteClient()
    message = _anonymous_open_poll_message()
    text, _, marker = await snapshot.render(
        client, message, peer=object(), account_alias="main"
    )
    assert client.requests == []
    assert snapshot.BREAKDOWN_UNAVAILABLE in text
    assert marker["status"] == "skipped"
    assert marker["reason"] == "source_readonly"


@pytest.mark.asyncio
async def test_render_rich_message_snapshot_keeps_body_and_attachment_names():
    from telex.clone import fidelity

    doc = types.Document(
        id=501,
        access_hash=1,
        file_reference=b"r",
        date=None,
        mime_type="application/pdf",
        size=100,
        dc_id=1,
        attributes=[types.DocumentAttributeFilename(file_name="report.pdf")],
        thumbs=[],
        video_thumbs=[],
    )
    rich = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(text=types.TextPlain(text="Summary line")),
            types.PageBlockDocument(
                document_id=501,
                caption=types.PageCaption(
                    text=types.TextEmpty(), credit=types.TextEmpty()
                ),
            ),
        ],
        photos=[],
        documents=[doc],
    )
    message = SimpleNamespace(id=99, media=None, rich_message=rich)
    assert fidelity.supports(message) is True
    text, entities, marker = await snapshot.render(None, message)
    assert "Summary line" in text
    assert "report.pdf" in text
    assert entities == []
    assert marker is None


@pytest.mark.asyncio
async def test_render_invoice_locked_preview_and_non_xtr_currency():
    media = types.MessageMediaInvoice(
        title="Sticker Pack",
        description="Digital goods",
        currency="USD",
        total_amount=1999,
        start_param="pack",
        extended_media=types.MessageExtendedMediaPreview(
            w=512, h=512, video_duration=5
        ),
    )
    text, entities, marker = await snapshot.render(
        None, SimpleNamespace(id=10, media=media, message="", entities=[])
    )
    assert "Sticker Pack" in text
    assert "1999" in text and "USD" in text
    assert "512×512" in text and "5 сек." in text
    assert "оплата не выполняется" in text
    assert entities == []
    assert marker is None


@pytest.mark.asyncio
async def test_render_video_stream_slug_and_invite_message():
    slug_msg = SimpleNamespace(
        id=11,
        media=types.MessageMediaVideoStream(
            call=types.InputGroupCallSlug(slug="stream-xyz"),
            rtmp_stream=False,
        ),
        message="",
        entities=[],
    )
    invite_msg = SimpleNamespace(
        id=12,
        media=types.MessageMediaVideoStream(
            call=types.InputGroupCallInviteMessage(msg_id=88),
            rtmp_stream=False,
        ),
        message="",
        entities=[],
    )
    slug_text, _, _ = await snapshot.render(None, slug_msg)
    invite_text, _, _ = await snapshot.render(None, invite_msg)
    assert "stream-xyz" in slug_text
    assert "#88" in invite_text


@pytest.mark.asyncio
async def test_render_unavailable_story_preserves_mention_and_outer_caption_entities():
    class Client:
        async def get_entity(self, peer):
            return SimpleNamespace(
                id=88, first_name="Bob", last_name="", username="bob"
            )

    msg = SimpleNamespace(
        id=13,
        media=types.MessageMediaStory(
            peer=types.PeerUser(88), id=777, via_mention=True
        ),
        message="Check this",
        entities=[types.MessageEntityBold(offset=0, length=5)],
    )
    text, entities, marker = await snapshot.render(Client(), msg)
    assert text.startswith("Stories недоступна\nАвтор: Bob")
    assert "777" in text
    assert "Check this" in text
    raw = text.encode("utf-16-le")
    slices = [
        (type(e), raw[2 * e.offset : 2 * (e.offset + e.length)].decode("utf-16-le"))
        for e in entities
    ]
    assert slices == [
        (types.MessageEntityTextUrl, "Bob"),
        (types.MessageEntityBold, "Check"),
    ]
    assert marker is None


@pytest.mark.asyncio
async def test_render_poll_surfaces_ttl_nested_media_without_bypass():
    media = types.MessageMediaPoll(
        poll=types.Poll(
            id=2,
            question=types.TextWithEntities(text="TTL poll", entities=[]),
            answers=[
                types.PollAnswer(
                    text=types.TextWithEntities(text="Yes", entities=[]), option=b"0"
                )
            ],
            hash=0,
        ),
        results=types.PollResults(results=[], total_voters=0),
        attached_media=types.MessageMediaPhoto(
            photo=types.PhotoEmpty(id=99), ttl_seconds=10
        ),
    )
    text, entities, marker = await snapshot.render(
        None, SimpleNamespace(id=14, media=media)
    )
    assert "TTL 10 сек." in text
    assert entities == []
    assert marker is None
