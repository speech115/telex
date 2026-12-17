"""clone sync: plain copy, author headers, replies and quote fallback."""

import json

from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneReuploadClient,
    CloneSyncClient,
    legacy_group,
    message,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import state


def test_clone_sync_keeps_native_forward_header_for_reforwarded_broadcast_post(
    config_env, monkeypatch, capsys
):
    """A broadcast source's own post drops its author (clone looks native), but a
    post that is itself a forward keeps drop_author=False so Telegram restores
    the original forward header instead of erasing the re-forward's origin."""
    seed_clone()
    own = message(2)
    reforward = message(
        3, fwd_from=types.MessageFwdHeader(date=None, from_name="Original Author")
    )
    client = CloneSyncClient([own, reforward])
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    by_id = {
        tuple(request.id): request.drop_author
        for request in client.requests
        if isinstance(request, functions.messages.ForwardMessagesRequest)
    }
    assert by_id == {(2,): True, (3,): False}


def test_clone_sync_coalesces_consecutive_forwards_up_to_batch_cap(
    config_env, monkeypatch, run_json
):
    """Consecutive compatible broadcast posts travel in vectorized chunks."""
    from tgcli.clone import send as clone_send

    seed_clone()
    total = clone_send.FORWARD_BATCH_MAX * 2 + 7
    client = CloneSyncClient([message(i) for i in range(1, total + 1)])
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--json"])

    forwards = [
        list(request.id)
        for request in client.requests
        if isinstance(request, functions.messages.ForwardMessagesRequest)
    ]
    assert [len(batch) for batch in forwards] == [
        clone_send.FORWARD_BATCH_MAX,
        clone_send.FORWARD_BATCH_MAX,
        7,
    ]
    assert payload["sync"]["copied"] == total
    assert payload["sync"]["forwarded"] == total


def test_clone_sync_flushes_forward_buffer_before_reply_to_buffered_post(
    config_env, monkeypatch, run_json
):
    """A reply to an earlier buffered post must flush first so its parent is mapped."""
    seed_clone()
    client = CloneReuploadClient(
        [
            message(2, message="first"),
            message(3, message="second"),
            message(
                4,
                message="reply to second",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=3),
            ),
            message(5, message="after"),
        ],
        protected=False,
    )
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--json"])

    assert payload["sync"]["reply_flattened"] == 0
    assert payload["sync"]["forwarded"] == 3
    assert payload["sync"]["reuploaded"] == 1
    forwards = [
        list(request.id)
        for request in client.requests
        if isinstance(request, functions.messages.ForwardMessagesRequest)
    ]
    assert forwards == [[2, 3], [5]]


def test_clone_sync_coalesced_forward_falls_back_per_batch_on_rpc_refusal(
    config_env, monkeypatch, run_json
):
    """A non-transient RPCError on a coalesced multi-batch retries each batch alone."""
    from telethon import errors as telethon_errors

    seed_clone()

    class RejectMultiForward(CloneSyncClient):
        async def __call__(self, request):
            if (
                isinstance(request, functions.messages.ForwardMessagesRequest)
                and len(request.id) > 1
            ):
                raise telethon_errors.BadRequestError(
                    request=request, message="MESSAGE_ID_INVALID", code=400
                )
            return await super().__call__(request)

    client = RejectMultiForward([message(2), message(3), message(4)])
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--json"])

    assert payload["sync"]["copied"] == 3
    assert payload["sync"]["forwarded"] == 3
    forwards = [
        list(request.id)
        for request in client.requests
        if isinstance(request, functions.messages.ForwardMessagesRequest)
    ]
    assert forwards == [[2], [3], [4]]


def test_clone_sync_limit_counts_logical_batches_even_with_forward_coalescing(
    config_env, monkeypatch, run_json
):
    seed_clone()
    client = CloneSyncClient([message(i) for i in range(1, 10)])
    make_session_fake(monkeypatch, client)

    payload = run_json(["clone", "sync", "@source", "--limit", "3", "--json"])

    assert payload["sync"]["copied"] == 3
    assert payload["sync"]["more"] is True
    forwards = [
        list(request.id)
        for request in client.requests
        if isinstance(request, functions.messages.ForwardMessagesRequest)
    ]
    assert forwards == [[1, 2, 3]]


def test_clone_sync_reuploads_protected_forwarded_album_prefixes_leading_item_only(
    config_env, monkeypatch, capsys
):
    seed_clone()
    header = types.MessageFwdHeader(date=None, from_id=types.PeerUser(user_id=77))
    photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7))
    client = CloneReuploadClient(
        [
            message(2, grouped_id=77, message="cap", media=photo, fwd_from=header),
            message(3, grouped_id=77, message="", media=photo, fwd_from=header),
        ],
        protected=True,
    )

    async def get_entity(ref):
        if isinstance(ref, types.PeerUser):
            return types.User(id=77, first_name="Alex", username=None)
        return await CloneSyncClient.get_entity(client, ref)

    client.get_entity = get_entity
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    [request] = [
        item
        for item in client.requests
        if isinstance(item, functions.messages.SendMultiMediaRequest)
    ]
    assert request.multi_media[0].message == "Переслано от Alex\n\ncap"
    assert request.multi_media[1].message == ""


def test_clone_sync_forwards_private_dialog_nonreply_with_author_header(
    config_env, monkeypatch, capsys
):
    seed_clone(kind="dialog", title="Alex Smith")
    client = CloneSyncClient([message(2)])
    client.source = types.User(id=123, first_name="Alex", last_name="Smith")
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert client.requests[0].drop_author is False
    assert sync["forwarded"] == 1


def test_clone_sync_reuploads_private_dialog_reply_with_explicit_source_peer(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone(kind="dialog", title="Alex Smith")
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    reply = types.MessageReplyHeader(
        reply_to_msg_id=1, reply_to_peer_id=types.PeerUser(123)
    )
    client = CloneReuploadClient(
        [
            message(
                2,
                message="answer",
                from_id=types.PeerUser(123),
                reply_to=reply,
            )
        ]
    )
    client.source = types.User(id=123, first_name="Alex", last_name="Smith")
    client.destination_last_id = 1001

    async def get_entity(ref):
        if isinstance(ref, types.PeerUser):
            return client.source
        return await CloneSyncClient.get_entity(client, ref)

    client.get_entity = get_entity
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    capsys.readouterr()
    [request] = client.requests
    assert isinstance(request, functions.messages.SendMessageRequest)
    assert request.message == "Alex Smith: \n\nanswer"
    assert request.reply_to.reply_to_msg_id == 1001


def test_clone_sync_reuploads_basic_group_reply_with_explicit_source_peer(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone(kind="basic", title="Legacy group")
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    reply = types.MessageReplyHeader(
        reply_to_msg_id=1, reply_to_peer_id=types.PeerChat(123)
    )
    client = CloneReuploadClient([message(2, message="answer", reply_to=reply)])
    client.source = legacy_group()
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["sync"]["copied"] == 1
    [request] = client.requests
    assert isinstance(request, functions.messages.SendMessageRequest)
    assert request.reply_to.reply_to_msg_id == 1001


def test_clone_sync_copies_basic_group_foreign_peer_reply_without_wedging(
    config_env, monkeypatch, capsys
):
    """Different-source-peer reply: unreachable probe → fallback + PartialFailure."""
    clone_state = seed_clone(kind="basic", title="Legacy group")
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    reply = types.MessageReplyHeader(
        reply_to_msg_id=1, reply_to_peer_id=types.PeerChat(456)
    )
    client = CloneReuploadClient([message(2, reply_to=reply)])
    client.source = legacy_group()
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 1
    assert sync["reuploaded"] == 1
    assert sync["quote_flattened"] == [{"id": 2, "peer": 456, "reason": "unreachable"}]
    assert [request.peer for request in client.history_requests] == [
        types.PeerChat(chat_id=123)
    ]
    assert state.load(clone_state.clone_id).dest_for(2) is not None


def test_clone_sync_reuploads_reply_to_mapped_parent_with_quote(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)
    quote_entities = [types.MessageEntityBold(offset=0, length=5)]
    reply = types.MessageReplyHeader(
        reply_to_msg_id=1,
        quote_text="quote",
        quote_entities=quote_entities,
        quote_offset=2,
    )
    client = CloneReuploadClient([message(2, message="child", reply_to=reply)])
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["sync"]["copied"] == 1
    [request] = client.requests
    assert isinstance(request, functions.messages.SendMessageRequest)
    assert request.reply_to.reply_to_msg_id == 1001
    assert request.reply_to.quote_text == "quote"
    assert request.reply_to.quote_entities == quote_entities
    assert request.reply_to.quote_offset == 2
    assert state.load(clone_state.clone_id).dest_for(2) == 1002


def test_clone_sync_reuploads_nested_reply_with_mapped_root(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.record_mapping(2, 1002)
    clone_state.cursor = 2
    state.save(clone_state)
    reply = types.MessageReplyHeader(reply_to_msg_id=2, reply_to_top_id=1)
    client = CloneReuploadClient([message(3, message="nested", reply_to=reply)])
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["sync"]["copied"] == 1
    [request] = client.requests
    assert request.reply_to.reply_to_msg_id == 1002
    assert request.reply_to.top_msg_id == 1001


def test_refused_forward_cap_leaves_no_intent(config_env, monkeypatch, run_json):
    from telethon import errors

    from tgcli import pace
    from tgcli.clone import state

    clone = seed_clone()

    class Client(CloneSyncClient):
        async def __call__(self, request):
            if isinstance(request, functions.messages.ForwardMessagesRequest):
                pace.reset(0)
                raise errors.BadRequestError(request, "MESSAGE_ID_INVALID", 400)
            return await super().__call__(request)

    make_session_fake(monkeypatch, Client([message(2), message(3)]))
    assert run_json(["clone", "sync", "@source", "--json"])["remaining"]
    saved = state.load(clone.clone_id)
    assert not saved.send_intents and not saved.id_map


def test_structured_replies_keep_mapped_parent(config_env, monkeypatch, run_json):
    clone = seed_clone()
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)
    rich = [types.TextBold(types.TextPlain("excerpt"))]
    headers = [
        types.MessageReplyHeader(reply_to_msg_id=1, **fields)
        for fields in (
            {"todo_item_id": 9},
            {"poll_option": b"a"},
            {"quote_rich": rich, "quote_offset": 0},
        )
    ]
    client = CloneReuploadClient(
        [message(i, reply_to=h) for i, h in enumerate(headers, 2)]
    )
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)
    run_json(["clone", "sync", "@source", "--json"])
    sent = [
        r.reply_to
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert [r.reply_to_msg_id for r in sent] == [1001] * 3
    assert sent[0].todo_item_id is None and sent[1].poll_option is None
    assert sent[2].quote_rich == rich and sent[2].quote_offset == 0
    assert bytes(sent[2])


def test_foreign_quote_fallback_keeps_entities_and_reports_media(
    config_env, monkeypatch, run_json
):
    clone = seed_clone(kind="basic", title="Legacy group")
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)
    reply = types.MessageReplyHeader(
        reply_to_msg_id=1,
        reply_to_peer_id=types.PeerChat(456),
        quote_text="😀 note",
        quote_entities=[types.MessageEntityItalic(3, 4)],
        reply_from=types.MessageFwdHeader(date=None, from_name="Original"),
        reply_media=types.MessageMediaPhoto(photo=types.PhotoEmpty(3)),
    )
    client = CloneReuploadClient([message(2, reply_to=reply)])
    client.source = legacy_group()
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--json"], code=2)
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "Original" in sent.message
    [italic] = [e for e in sent.entities if isinstance(e, types.MessageEntityItalic)]
    assert (
        sent.message.encode("utf-16-le")[
            italic.offset * 2 : 2 * (italic.offset + italic.length)
        ].decode("utf-16-le")
        == "note"
    )
    assert report["sync"]["quote_flattened"][0]["reply_media"] == "MessageMediaPhoto"


def test_rich_foreign_quote_keeps_styles_on_fallback(config_env, monkeypatch, run_json):
    seed_clone(kind="basic", title="Legacy group")
    header = types.MessageReplyHeader(
        reply_to_msg_id=7,
        reply_to_peer_id=types.PeerChat(456),
        quote_rich=[types.TextPlain("😀 "), types.TextBold(types.TextPlain("word"))],
    )
    client = CloneReuploadClient([message(2, reply_to=header)])
    client.source = legacy_group()
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--json"], code=2)
    assert report["sync"]["quote_flattened"][0]["quote_rich"]
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "😀 word" in sent.message
    assert any(
        isinstance(e, types.MessageEntityBold)
        and sent.message.encode("utf-16-le")[
            2 * e.offset : 2 * (e.offset + e.length)
        ].decode("utf-16-le")
        == "word"
        for e in sent.entities
    )


def test_detached_quote_keeps_embedded_attribution(config_env, monkeypatch, run_json):
    seed_clone()
    reply = types.MessageReplyHeader(
        reply_from=types.MessageFwdHeader(date=None, from_name="Original"),
        quote_text="excerpt",
        reply_media=types.MessageMediaPhoto(photo=types.PhotoEmpty(3)),
    )
    client = CloneReuploadClient([message(2, reply_to=reply, message="body")])
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--json"], code=2)
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "Original\nexcerpt\n\nbody" in sent.message
    assert sent.reply_to is None
    assert report["sync"]["quote_flattened"] == [
        {
            "id": 2,
            "peer": None,
            "reason": "missing_parent",
            "reply_media": "MessageMediaPhoto",
        }
    ]
    assert not client.downloads


def test_story_reply_warns_without_contacting_story_owner(
    config_env, monkeypatch, capsys
):
    seed_clone()
    header = types.MessageReplyStoryHeader(peer=types.PeerUser(456), story_id=97)
    client = CloneSyncClient([message(2, message="reply", reply_to=header)])
    make_session_fake(monkeypatch, client)
    assert main(["clone", "sync", "@source", "--json"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["sync"]["reply_flattened"] == 1
    assert "message 2 cannot retain reply to story 97" in captured.err
    assert all(not type(req).__module__.endswith(".stories") for req in client.requests)
    [req] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert req.to_peer is client.destination
