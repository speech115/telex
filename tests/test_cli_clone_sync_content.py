"""clone sync: skipped, replaced and grouped content, lost keyboards."""

import json
from types import SimpleNamespace

import pytest
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneReuploadClient,
    CloneSyncClient,
    message,
    poll_media,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import state


@pytest.mark.parametrize(
    "media",
    [
        types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7), ttl_seconds=5),
        types.MessageMediaDocument(document=types.DocumentEmpty(id=8), ttl_seconds=5),
    ],
)
def test_clone_sync_skips_view_once_media(media, config_env, monkeypatch, capsys):
    clone_state = seed_clone()
    client = CloneSyncClient([message(2, media=media)])
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 0
    assert sync["skipped_unsupported"] == [
        {
            "id": 2,
            "kind": f"{type(media).__name__}TTL",
        }
    ]
    assert client.requests == []
    assert state.load(clone_state.clone_id).cursor == 2


def test_clone_sync_poll_without_breakdown_never_votes(
    config_env, monkeypatch, run_json
):
    seed_clone()
    media = poll_media(results=[], total_voters=10, public_voters=False, quiz=False)
    client = CloneReuploadClient([message(2, media=media)], protected=True)
    make_session_fake(monkeypatch, client)

    out = run_json(["clone", "sync", "@source", "--json"])
    votes = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendVoteRequest)
    ]
    assert not votes
    [send] = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.SendMessageRequest)
    ]
    assert "First" in send.message and "Second" in send.message
    assert "%" not in send.message
    assert "Проголосовало: 10" in send.message
    assert out["sync"]["poll_votes"] == [
        {"message_id": 2, "status": "skipped", "reason": "source_readonly"}
    ]


def test_clone_sync_replaces_unavailable_story_with_named_placeholder(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    story = types.MessageMediaStory(peer=types.PeerUser(88), id=5558)

    class StoryClient(CloneReuploadClient):
        async def get_entity(self, ref):
            if isinstance(ref, types.PeerUser):
                return SimpleNamespace(
                    id=88,
                    first_name="Andrey",
                    last_name="Kozlov",
                    username="targetdaddy",
                )
            return await super().get_entity(ref)

    client = StoryClient(
        [message(2, media=story, message="Plain caption")], protected=True
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 1
    assert sync["skipped_unsupported"] == []
    [request] = client.requests
    assert isinstance(request, functions.messages.SendMessageRequest)
    assert (
        request.message
        == "Stories недоступна\nАвтор: Andrey Kozlov\nID истории: 5558\nPlain caption"
    )
    [entity] = request.entities
    prefix = "Stories недоступна\nАвтор: "
    assert isinstance(entity, types.MessageEntityTextUrl)
    assert entity.offset == len(prefix.encode("utf-16-le")) // 2
    assert entity.length == len("Andrey Kozlov".encode("utf-16-le")) // 2
    assert entity.url == "https://t.me/targetdaddy"
    assert state.load(clone_state.clone_id).dest_for(2) == 2


def test_poll_snapshot_preserves_visible_formatting(config_env, monkeypatch, run_json):
    seed_clone()
    media = poll_media(quiz=True)
    media.poll.question = types.TextWithEntities(
        "😀 Choose", [types.MessageEntityBold(3, 6)]
    )
    media.poll.answers[1].text.entities = [types.MessageEntityItalic(0, 6)]
    media.results.solution = "Why"
    media.results.solution_entities = [types.MessageEntityUnderline(0, 3)]
    client = CloneReuploadClient([message(2, media=media)], protected=True)
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"])
    [send] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    raw = send.message.encode("utf-16-le")
    assert [
        (type(e), raw[2 * e.offset : 2 * (e.offset + e.length)].decode("utf-16-le"))
        for e in send.entities or []
    ] == [
        (types.MessageEntityBold, "Choose"),
        (types.MessageEntityItalic, "Second"),
        (types.MessageEntityUnderline, "Why"),
    ]
