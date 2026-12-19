import pytest
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import CloneSyncClient, message, seed_clone


@pytest.mark.parametrize("rich", [True, False])
def test_posts_first_repairs_late_targets_and_keeps_formatting(
    config_env, monkeypatch, run_json, rich
):
    seed_clone()
    url = "t.me/source/3"
    text = f"😀 {url} end"
    entities = [
        types.MessageEntityUrl(3, len(url)),
        types.MessageEntityBold(3, len(url) + 4),
        types.MessageEntityTextUrl(4 + len(url), 3, "https://t.me/c/123/2"),
    ]
    preview = types.MessageMediaWebPage(
        webpage=types.WebPage(id=7, url=url, display_url=url, hash=0),
        force_small_media=True,
    )
    dest = message(2, message=text, entities=entities, media=preview)

    if rich:
        from tests.test_clone_rich_layout import slideshow

        dest.rich_message = slideshow()

    class LinksClient(CloneSyncClient):
        async def iter_messages(self, entity, **kwargs):
            if entity is self.destination and isinstance(
                kwargs.get("filter"), types.InputMessagesFilterUrl
            ):
                yield dest
                return
            async for row in super().iter_messages(entity, **kwargs):
                yield row

        async def __call__(self, request):
            if isinstance(request, functions.messages.EditMessageRequest):
                self.requests.append(request)
                dest.message = request.message
                dest.entities = request.entities
                return
            return await super().__call__(request)

    client = LinksClient([message(2, message=text, entities=entities), message(3)])
    client.source.username = "source"
    make_session_fake(monkeypatch, client)
    args = ["clone", "sync", "@source", "--posts-first", "--json"]
    run_json(args)
    if rich:
        assert not any(
            isinstance(r, functions.messages.EditMessageRequest)
            for r in client.requests
        )
        return
    new = f"https://t.me/c/{client.destination.id}/3"
    assert dest.message == f"😀 {new} end"
    assert dest.entities[1].length == len(new) + 4
    assert dest.entities[2].offset == len(new) + 4
    edit = next(
        r
        for r in client.requests
        if isinstance(r, functions.messages.EditMessageRequest)
    )
    assert edit.media.force_small_media and edit.media.url == new
    assert dest.entities[2].url == f"https://t.me/c/{client.destination.id}/2"
    run_json(args)
    assert (
        len(
            [
                r
                for r in client.requests
                if isinstance(r, functions.messages.EditMessageRequest)
            ]
        )
        == 1
    )


def test_verify_accepts_only_correctly_mapped_targets(
    config_env, monkeypatch, run_json
):
    from telex.clone import state
    from tests.test_clone_contracts import VerifyClient

    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def link(i, url):
        return message(i, message=url, entities=[types.MessageEntityUrl(0, len(url))])

    client = VerifyClient(
        [link(2, "https://t.me/c/123/2")], [link(20, "https://t.me/c/999/20")]
    )
    make_session_fake(monkeypatch, client)
    args = ["clone", "verify", "@source", "--json"]
    assert run_json(args)["ok"]
    client.dest_msgs = [link(20, "https://t.me/c/123/2")]
    assert not run_json(args, code=2)["ok"]
    client.dest_msgs = [link(20, "https://t.me/c/999/21")]
    assert not run_json(args, code=2)["ok"]


def test_verify_distinguishes_a_valid_prefix_from_completed_history(
    config_env, monkeypatch, run_json
):
    from telex.clone import state
    from tests.test_clone_contracts import VerifyClient

    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)
    client = VerifyClient(
        [message(2, message="ok"), message(3), message(4)], [message(20, message="ok")]
    )
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "verify", "@source", "--json"])
    assert report["metadata"]["pending_posts"] == 2
    assert report["checked_posts"] == 1


def test_description_repairs_only_standalone_mapped_links(
    config_env, monkeypatch, run_json
):
    seed_clone()
    untouched = (
        "https://example.org/#https://t.me/source/2 t.me/other/2 "
        "t.me/source/90 t.me/source/2?comment=99 t.me/source/2?thread=5"
    )

    class Client(CloneSyncClient):
        about = f"(https://t.me/SOURCE/2?t=7) {untouched}"
        edits = 0

        async def __call__(self, request):
            if isinstance(request, functions.messages.EditChatAboutRequest):
                self.about = request.about
                self.edits += 1
                return True
            result = await super().__call__(request)
            if isinstance(request, functions.channels.GetFullChannelRequest):
                result.full_chat.about = self.about
            return result

    client = Client([message(2)])
    client.source.username = "source"
    make_session_fake(monkeypatch, client)
    for _ in range(2):
        run_json(["clone", "sync", "@source", "--posts-first", "--json"])
    assert client.about == f"(https://t.me/c/999/2?t=7) {untouched}"
    assert client.edits == 1


def test_link_to_later_comment_is_fixed_in_same_run(config_env, monkeypatch, run_json):
    from telex.clone import state
    from tests.fakes.clone import CloneCommentsClient, anchor, seed_comments_clone

    clone = seed_comments_clone()
    url = "https://t.me/source/2?single&comment=12"
    dest = message(2, message=url, entities=[types.MessageEntityUrl(0, len(url))])

    class Client(CloneCommentsClient):
        async def iter_messages(self, entity, **kwargs):
            if entity is self.destination and isinstance(
                kwargs.get("filter"), types.InputMessagesFilterUrl
            ):
                yield dest
                return
            async for row in super().iter_messages(entity, **kwargs):
                yield row

        async def __call__(self, request):
            if isinstance(request, functions.messages.EditMessageRequest):
                dest.message = request.message
                dest.entities = request.entities
                return True
            return await super().__call__(request)

    client = Client([message(2, message=url)], [anchor(10, 2), message(12)])
    client.source.username = "source"
    client.anchor_ids = {2: 500}
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--posts-first", "--json"])
    mapped = state.load(clone.clone_id).discussion_id_map[12]
    assert dest.message == f"https://t.me/c/999/2?single&comment={mapped}"


def test_cap_during_link_scan_reports_remaining(config_env, monkeypatch, run_json):
    from telex import pace

    class Client(CloneSyncClient):
        async def iter_messages(self, entity, **kwargs):
            if isinstance(kwargs.get("filter"), types.InputMessagesFilterUrl):
                pace.reset(0)
                return
            async for row in super().iter_messages(entity, **kwargs):
                yield row

    seed_clone()
    make_session_fake(monkeypatch, Client([message(2)]))
    result = run_json(["clone", "sync", "@source", "--posts-first", "--json"])
    assert result["remaining"] and result["stop_reason"] == "wall_clock_cap"


def test_link_edits_are_spaced_from_first_pair(
    config_env, monkeypatch, run_json, pace_clock
):
    seed_clone()
    url = "https://t.me/c/123/2"

    class Client(CloneSyncClient):
        edits = []

        async def iter_messages(self, entity, **kwargs):
            if isinstance(kwargs.get("filter"), types.InputMessagesFilterUrl):
                for i in (3, 2):
                    yield message(
                        i, message=url, entities=[types.MessageEntityUrl(0, len(url))]
                    )
                return
            async for row in super().iter_messages(entity, **kwargs):
                yield row

        async def __call__(self, request):
            if isinstance(request, functions.messages.EditMessageRequest):
                from telex import pace

                self.edits.append(pace_clock.now)
                pace.record_flood(9, bucket="send")
                return True
            return await super().__call__(request)

    client = Client([message(2), message(3)])
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--posts-first", "--json"])
    first, second = client.edits
    assert second - first >= 9
