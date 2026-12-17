"""CLI tests for preserving reply media previews on foreign misses and refusals."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions as f, types as t

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneCommentsClient,
    anchor,
    message,
    seed_clone,
    seed_comments_clone,
)
from tests.test_cli_clone_verify import _real_doc, _real_photo
from tests.test_clone_interactive_forward import (
    InteractiveClient,
    InteractiveForumClient,
)
from tgcli.clone import state

FOREIGN_PEER = t.PeerChannel(777)
FOREIGN_INPUT = t.InputPeerChannel(channel_id=777, access_hash=99)


def _bad_request(msg: str) -> telethon_errors.BadRequestError:
    err = telethon_errors.BadRequestError(request=None, message=msg)
    err.message = msg
    return err


def _preview_header(
    *,
    msg_id: int = 88,
    kind: str = "photo",
    top_id: int | None = None,
    forum_topic: bool = False,
) -> t.MessageReplyHeader:
    return t.MessageReplyHeader(
        reply_to_peer_id=FOREIGN_PEER,
        reply_to_msg_id=msg_id,
        reply_to_top_id=top_id,
        forum_topic=forum_topic,
        reply_from=t.MessageFwdHeader(date=None, from_name="Foreign"),
        quote_text="excerpt",
        reply_media=_real_doc(66) if kind == "document" else _real_photo(44, 320, 240),
    )


def _copy_preview(
    headers: t.MessageReplyHeader | dict[str, t.MessageReplyHeader],
    *,
    damaged: bool = False,
):
    def readback(item):
        header = headers[item.message] if isinstance(headers, dict) else headers
        copied = deepcopy(header)
        media = copied.reply_media
        if isinstance(media, t.MessageMediaPhoto) and isinstance(media.photo, t.Photo):
            media.photo.file_reference = b"renewed"
        elif isinstance(media, t.MessageMediaDocument) and isinstance(
            media.document, t.Document
        ):
            media.document.file_reference = b"renewed"
        if damaged:
            copied.reply_media = None
        item.reply_to = copied
        return item

    return readback


class ForeignPreviewClient(InteractiveClient):
    def __init__(
        self,
        messages,
        *,
        protected: bool = False,
        foreign_protected: bool = False,
        targets: dict[int, object] | None = None,
        target_errors: dict[int, Exception] | None = None,
        native_send_error: Exception | None = None,
        native_error_for_ids: set[int] | None = None,
        forward_error: Exception | None = None,
        mutate_readback=None,
    ):
        super().__init__(
            messages,
            protected=protected,
            forward_error=forward_error,
            mutate_readback=mutate_readback,
        )
        self.foreign = SimpleNamespace(
            id=777, title="Foreign Channel", noforwards=foreign_protected
        )
        self.targets = {} if targets is None else dict(targets)
        self.target_errors = {} if target_errors is None else dict(target_errors)
        self.native_send_error = native_send_error
        self.native_error_for_ids = native_error_for_ids
        self.target_probes: list[int] = []

    async def get_entity(self, ref):
        if ref == FOREIGN_PEER:
            return self.foreign
        return await super().get_entity(ref)

    async def get_input_entity(self, ref):
        if ref == FOREIGN_PEER or ref is self.foreign:
            return FOREIGN_INPUT
        return await super().get_input_entity(ref)

    async def get_messages(self, entity, limit=None, ids=None):
        if entity is self.foreign:
            if ids is None:
                return [message(1, chat=777)]
            self.target_probes.append(ids)
            if ids in self.target_errors:
                raise self.target_errors[ids]
            return self.targets.get(ids)
        return await super().get_messages(entity, limit=limit, ids=ids)

    async def __call__(self, request):
        if (
            isinstance(
                request, (f.messages.SendMessageRequest, f.messages.SendMediaRequest)
            )
            and self.native_send_error is not None
            and isinstance(request.reply_to, t.InputReplyToMessage)
            and request.reply_to.reply_to_peer_id is not None
            and (
                self.native_error_for_ids is None
                or request.reply_to.reply_to_msg_id in self.native_error_for_ids
            )
        ):
            self.requests.append(request)
            raise self.native_send_error
        return await super().__call__(request)


@pytest.mark.parametrize(
    ("case", "kind"),
    [
        ("none", "photo"),
        ("empty", "photo"),
        ("rpc_invalid", "photo"),
        ("none", "document"),
        ("preview_refused", "photo"),
        ("damaged_readback", "photo"),
    ],
)
def test_missing_message_in_reachable_foreign_chat_preserves_preview(
    config_env, monkeypatch, run_json, case, kind
):
    clone = seed_clone()
    missing_header = _preview_header(msg_id=88, kind=kind)
    present_header = _preview_header(msg_id=89, kind="photo")
    targets: dict[int, object] = {89: message(89, chat=777, message="alive")}
    target_errors: dict[int, Exception] = {}
    if case == "empty":
        targets[88] = t.MessageEmpty(id=88, peer_id=FOREIGN_PEER)
    elif case == "rpc_invalid":
        target_errors[88] = telethon_errors.MessageIdInvalidError(None)
    client = ForeignPreviewClient(
        [
            message(2, message="first", reply_to=missing_header),
            message(3, message="second", reply_to=present_header),
        ],
        targets=targets,
        target_errors=target_errors,
        forward_error=(
            telethon_errors.MessageIdInvalidError(None)
            if case == "preview_refused"
            else None
        ),
        mutate_readback=_copy_preview(
            missing_header, damaged=case == "damaged_readback"
        ),
    )
    make_session_fake(monkeypatch, client)

    code = 2 if case in {"preview_refused", "damaged_readback"} else 0
    report = run_json(["clone", "sync", "@source", "--json"], code=code)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    assert len(forwards) == 1
    assert forwards[0].id == [2]
    assert not client.downloads
    if case == "damaged_readback":
        assert "reply preview" in report["error"]["message"]
        saved = state.load(clone.clone_id)
        assert saved is not None and not saved.id_map and saved.send_intents
    elif case == "preview_refused":
        assert report["sync"]["quote_flattened"][0]["reason"] == "preview_refused"
        assert any("Foreign Channel" in r.message for r in sends)
        assert any(
            r.reply_to is not None and r.reply_to.reply_to_msg_id == 89 for r in sends
        )
    else:
        assert report["sync"]["forwarded"] == 1
        assert report["sync"]["reuploaded"] == 1
        assert not report["sync"]["quote_flattened"]
        assert len(sends) == 1
        assert sends[0].reply_to is not None
        assert sends[0].reply_to.reply_to_peer_id == FOREIGN_INPUT
        assert sends[0].reply_to.reply_to_msg_id == 89


@pytest.mark.parametrize(
    ("error_factory", "kind", "peer_poisoned"),
    [
        (lambda: telethon_errors.ChannelPrivateError(None), "photo", True),
        (lambda: telethon_errors.ChatAdminRequiredError(None), "photo", True),
        (lambda: telethon_errors.ChannelInvalidError(None), "document", True),
        (lambda: telethon_errors.ChatForbiddenError(None), "photo", True),
        (lambda: telethon_errors.MessageIdInvalidError(None), "photo", False),
        (lambda: telethon_errors.MsgIdInvalidError(None), "document", False),
        (lambda: _bad_request("REPLY_MESSAGE_ID_INVALID"), "photo", False),
        (lambda: _bad_request("REPLY_TO_INVALID"), "document", False),
    ],
)
def test_native_foreign_reply_refusal_retries_with_verified_preview_forward(
    config_env, monkeypatch, run_json, error_factory, kind, peer_poisoned
):
    seed_clone()
    first_header = _preview_header(msg_id=88, kind=kind)
    second_header = _preview_header(msg_id=89, kind="photo")
    client = ForeignPreviewClient(
        [
            message(2, message="first", reply_to=first_header),
            message(3, message="second", reply_to=second_header),
        ],
        targets={
            88: message(88, chat=777, message="quoted"),
            89: message(89, chat=777, message="alive"),
        },
        native_send_error=error_factory(),
        native_error_for_ids={88},
        mutate_readback=_copy_preview({"first": first_header, "second": second_header}),
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "sync", "@source", "--json"], code=0)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    assert len(forwards) == (2 if peer_poisoned else 1)
    assert forwards[0].id == [2]
    assert report["sync"]["forwarded"] == (2 if peer_poisoned else 1)
    assert not report["sync"]["quote_flattened"]
    assert any(
        r.reply_to is not None
        and r.reply_to.reply_to_peer_id == FOREIGN_INPUT
        and r.reply_to.reply_to_msg_id == 88
        for r in sends
    )
    if not peer_poisoned:
        assert any(
            r.reply_to is not None
            and r.reply_to.reply_to_peer_id == FOREIGN_INPUT
            and r.reply_to.reply_to_msg_id == 89
            for r in sends
        )


@pytest.mark.parametrize(
    "mode", ["preview_refused", "damaged_readback", "invalid_channel"]
)
def test_native_refusal_preview_retry_handles_refusal_and_readback_mismatch(
    config_env, monkeypatch, run_json, mode
):
    clone = seed_clone()
    header = _preview_header(msg_id=88, kind="photo")
    client = ForeignPreviewClient(
        [message(2, message="body", reply_to=header)],
        targets={88: message(88, chat=777, message="quoted")},
        native_send_error=telethon_errors.MessageIdInvalidError(None),
        forward_error=(
            telethon_errors.MessageIdInvalidError(None)
            if mode == "preview_refused"
            else telethon_errors.ChannelInvalidError(None)
            if mode == "invalid_channel"
            else None
        ),
        mutate_readback=_copy_preview(header, damaged=mode == "damaged_readback"),
    )
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "sync", "@source", "--json"], code=2)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    if mode in ("preview_refused", "invalid_channel"):
        assert report["sync"]["quote_flattened"][0]["reason"] == "preview_refused"
    else:
        assert "reply preview" in report["error"]["message"]
        saved = state.load(clone.clone_id)
        assert saved is not None and not saved.id_map and saved.send_intents


@pytest.mark.parametrize("trigger", ["missing_target", "native_refused"])
def test_discussion_thread_never_uses_preview_forward_and_keeps_anchor(
    config_env, monkeypatch, run_json, trigger
):
    clone_state = seed_comments_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    state.save(clone_state)
    foreign = SimpleNamespace(id=777, title="Foreign Channel", noforwards=False)
    header = _preview_header(msg_id=88, kind="photo", top_id=10)

    class DiscussionForeignClient(CloneCommentsClient):
        async def get_entity(self, ref):
            if ref == FOREIGN_PEER:
                return foreign
            return await super().get_entity(ref)

        async def get_input_entity(self, ref):
            if ref == FOREIGN_PEER or ref is foreign:
                return FOREIGN_INPUT
            return await super().get_input_entity(ref)

        async def get_messages(self, entity, limit=None, ids=None, **kwargs):
            if entity is foreign:
                if ids is None:
                    return [message(1, chat=777)]
                if trigger == "missing_target":
                    return None
                return message(88, chat=777, message="quoted")
            return await super().get_messages(entity, limit=limit, ids=ids, **kwargs)

        async def __call__(self, request):
            if (
                trigger == "native_refused"
                and isinstance(request, f.messages.SendMessageRequest)
                and isinstance(request.reply_to, t.InputReplyToMessage)
                and request.reply_to.reply_to_peer_id is not None
            ):
                self.requests.append(request)
                raise telethon_errors.MessageIdInvalidError(None)
            return await super().__call__(request)

    client = DiscussionForeignClient(
        [message(2)],
        [anchor(10, 2), message(12, chat=55, message="comment", reply_to=header)],
    )
    client.destination_last_id = 20
    client.anchor_ids = {20: 500}
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "sync", "@source", "--json"], code=2)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    assert not forwards
    assert sends[-1].reply_to is not None
    assert sends[-1].reply_to.reply_to_msg_id == 500
    assert sends[-1].reply_to.reply_to_peer_id is None
    assert "Foreign Channel" in sends[-1].message
    assert report["sync"]["quote_flattened"][0]["reason"] == (
        "unreachable" if trigger == "missing_target" else "rejected"
    )


@pytest.mark.parametrize("trigger", ["missing_target", "native_refused"])
def test_forum_topic_foreign_preview_keeps_topic_without_preview_forward(
    config_env, monkeypatch, run_json, trigger
):
    clone = seed_clone(kind="forum", title="Forum chat")
    clone.record_topic(2, 1002)
    clone.cursor = 2
    state.save(clone)
    foreign = SimpleNamespace(id=777, title="Foreign Channel", noforwards=False)
    header = _preview_header(msg_id=88, kind="photo", top_id=2, forum_topic=True)

    class ForumForeignClient(InteractiveForumClient):
        async def get_entity(self, ref):
            if ref == FOREIGN_PEER:
                return foreign
            return await super().get_entity(ref)

        async def get_input_entity(self, ref):
            if ref == FOREIGN_PEER or ref is foreign:
                return FOREIGN_INPUT
            return await super().get_input_entity(ref)

        async def get_messages(self, entity, limit=None, ids=None):
            if entity is foreign:
                if ids is None:
                    return [message(1, chat=777)]
                if trigger == "missing_target":
                    return None
                return message(88, chat=777, message="quoted")
            return await super().get_messages(entity, limit=limit, ids=ids)

        async def __call__(self, request):
            if (
                trigger == "native_refused"
                and isinstance(request, f.messages.SendMessageRequest)
                and isinstance(request.reply_to, t.InputReplyToMessage)
                and request.reply_to.reply_to_peer_id is not None
            ):
                self.requests.append(request)
                raise telethon_errors.MessageIdInvalidError(None)
            return await super().__call__(request)

    client = ForumForeignClient([message(3, message="body", reply_to=header)])
    client.destination_last_id = 1002
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "sync", "@source", "--json"], code=2)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    assert not forwards
    assert sends[-1].reply_to is not None
    assert sends[-1].reply_to.reply_to_msg_id == 1002
    assert report["sync"]["quote_flattened"][0]["reason"] == (
        "unreachable" if trigger == "missing_target" else "rejected"
    )


@pytest.mark.parametrize(
    "case",
    [
        "source_protected_missing",
        "item_protected_missing",
        "foreign_peer_protected_missing",
        "foreign_peer_protected_refused",
        "foreign_target_protected_refused",
        "foreign_target_protected_msg_invalid",
        "native_forwards_restricted",
        "preview_forwards_restricted",
    ],
)
def test_preview_retry_never_bypasses_protection(
    config_env, monkeypatch, run_json, case
):
    seed_clone()
    header = _preview_header(msg_id=88, kind="photo")
    item = message(
        2,
        message="body",
        reply_to=header,
        noforwards=case == "item_protected_missing",
    )
    targets: dict[int, object] = {}
    if case in {
        "foreign_peer_protected_refused",
        "foreign_target_protected_refused",
        "foreign_target_protected_msg_invalid",
        "native_forwards_restricted",
    }:
        targets[88] = message(
            88,
            chat=777,
            message="quoted",
            noforwards=case
            in {
                "foreign_target_protected_refused",
                "foreign_target_protected_msg_invalid",
            },
        )
    native_error = None
    if case in {"foreign_peer_protected_refused", "foreign_target_protected_refused"}:
        native_error = telethon_errors.ChannelPrivateError(None)
    elif case == "foreign_target_protected_msg_invalid":
        native_error = telethon_errors.MessageIdInvalidError(None)
    elif case == "native_forwards_restricted":
        native_error = telethon_errors.ChatForwardsRestrictedError(None)
    client = ForeignPreviewClient(
        [item],
        protected=case == "source_protected_missing",
        foreign_protected=case
        in {"foreign_peer_protected_missing", "foreign_peer_protected_refused"},
        targets=targets,
        native_send_error=native_error,
        forward_error=(
            telethon_errors.ChatForwardsRestrictedError(None)
            if case == "preview_forwards_restricted"
            else None
        ),
        mutate_readback=_copy_preview(header),
    )
    make_session_fake(monkeypatch, client)

    expected_code = (
        1
        if case in {"native_forwards_restricted", "preview_forwards_restricted"}
        else 2
    )
    report = run_json(["clone", "sync", "@source", "--json"], code=expected_code)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    if case == "preview_forwards_restricted":
        assert len(forwards) == 1
        assert not sends
    elif case == "native_forwards_restricted":
        assert not forwards
        assert all(
            r.reply_to is not None and r.reply_to.reply_to_peer_id is not None
            for r in sends
        )
    else:
        assert not forwards
        assert any("Foreign Channel" in r.message for r in sends)
        assert (
            report["sync"]["quote_flattened"][0]["reply_media"] == "MessageMediaPhoto"
        )


@pytest.mark.parametrize(
    ("stage", "error_factory", "expected_code"),
    [
        ("probe", lambda: telethon_errors.FloodWaitError(None, capture=61), 5),
        ("probe", lambda: telethon_errors.FloodPremiumWaitError(None, capture=61), 5),
        (
            "probe",
            lambda: telethon_errors.UnauthorizedError(None, "AUTH_KEY_UNREGISTERED"),
            1,
        ),
        ("probe", lambda: telethon_errors.TimedOutError(None, "TIMEOUT"), 1),
        ("native", lambda: telethon_errors.FloodWaitError(None, capture=61), 5),
        ("native", lambda: telethon_errors.FloodPremiumWaitError(None, capture=61), 5),
        (
            "native",
            lambda: telethon_errors.UnauthorizedError(None, "AUTH_KEY_UNREGISTERED"),
            1,
        ),
        ("native", lambda: telethon_errors.TimedOutError(None, "TIMEOUT"), 1),
        ("preview", lambda: telethon_errors.FloodWaitError(None, capture=61), 5),
        ("preview", lambda: telethon_errors.FloodPremiumWaitError(None, capture=61), 5),
        (
            "preview",
            lambda: telethon_errors.UnauthorizedError(None, "AUTH_KEY_UNREGISTERED"),
            1,
        ),
        ("preview", lambda: telethon_errors.TimedOutError(None, "TIMEOUT"), 1),
    ],
)
def test_no_retry_on_flood_auth_or_timeout(
    config_env, monkeypatch, run_json, stage, error_factory, expected_code
):
    seed_clone()
    header = _preview_header(msg_id=88, kind="photo")
    err = error_factory()
    client = ForeignPreviewClient(
        [message(2, message="body", reply_to=header)],
        targets={} if stage != "native" else {88: message(88, chat=777, message="q")},
        target_errors={88: err} if stage == "probe" else {},
        native_send_error=err if stage == "native" else None,
        forward_error=err if stage == "preview" else None,
        mutate_readback=_copy_preview(header),
    )
    make_session_fake(monkeypatch, client)

    run_json(["clone", "sync", "@source", "--json"], code=expected_code)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    if stage == "probe":
        assert not forwards and not sends
    elif stage == "native":
        assert not forwards
        assert len(sends) == 1
    else:
        assert len(forwards) == 1
        assert not sends


@pytest.mark.parametrize("trigger", ["missing_target", "native_refused"])
def test_megagroup_thread_foreign_preview_keeps_thread_without_preview_forward(
    config_env, monkeypatch, run_json, trigger
):
    clone = seed_clone(kind="megagroup")
    clone.record_mapping(1, 1001)
    clone.cursor = 1
    state.save(clone)
    header = _preview_header(msg_id=88, kind="photo", top_id=1)
    client = ForeignPreviewClient(
        [message(2, message="reply", reply_to=header)],
        targets={}
        if trigger == "missing_target"
        else {88: message(88, chat=777, message="quoted")},
        native_send_error=(
            telethon_errors.MessageIdInvalidError(None)
            if trigger == "native_refused"
            else None
        ),
        mutate_readback=_copy_preview(header),
    )
    client.source.broadcast = False
    client.source.megagroup = True
    client.destination_last_id = 1001
    make_session_fake(monkeypatch, client)

    report = run_json(["clone", "sync", "@source", "--json"], code=2)

    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    sends = [r for r in client.requests if isinstance(r, f.messages.SendMessageRequest)]
    assert not forwards
    assert sends[-1].reply_to is not None
    assert sends[-1].reply_to.reply_to_msg_id == 1001
    assert sends[-1].reply_to.reply_to_peer_id is None
    assert report["sync"]["quote_flattened"][0]["reason"] == (
        "unreachable" if trigger == "missing_target" else "rejected"
    )


@pytest.mark.parametrize("damaged", [False, True])
def test_journal_tail_recovery_after_native_refusal_preview_forward_readback_error(
    config_env, monkeypatch, run_json, damaged
):
    clone = seed_clone()
    header = _preview_header(msg_id=88, kind="photo")
    fail_readback = True

    class ResumeClient(ForeignPreviewClient):
        async def get_messages(self, entity, limit=None, ids=None):
            nonlocal fail_readback
            if ids is not None and entity is self.destination and fail_readback:
                fail_readback = False
                raise telethon_errors.MessageIdInvalidError(None)
            return await super().get_messages(entity, limit=limit, ids=ids)

    client = ResumeClient(
        [message(2, message="body", reply_to=header)],
        targets={88: message(88, chat=777, message="quoted")},
        native_send_error=telethon_errors.MessageIdInvalidError(None),
        mutate_readback=_copy_preview(header, damaged=damaged),
    )
    make_session_fake(monkeypatch, client)

    run_json(["clone", "sync", "@source", "--json"], code=1)
    saved = state.load(clone.clone_id)
    assert saved is not None and not saved.id_map
    assert saved.send_intents["posts"].get("media_digest")

    run_json(["clone", "sync", "@source", "--json"], code=2 if damaged else 0)
    resumed = state.load(clone.clone_id)
    assert resumed is not None
    if damaged:
        assert not resumed.id_map and resumed.send_intents
    else:
        assert resumed.id_map == {2: 2} and not resumed.send_intents
    forwards = [
        r for r in client.requests if isinstance(r, f.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1


@pytest.mark.parametrize("outer", [None, "photo", "document"])
def test_preview_refusal_does_not_retry_the_same_reply(
    config_env, monkeypatch, run_json, outer
):
    seed_clone()
    header = _preview_header()
    media = {"photo": _real_photo(4, 320, 240), "document": _real_doc(34)}.get(outer)
    client = ForeignPreviewClient(
        [message(2, message="body", media=media, reply_to=header)],
        targets={88: message(88, chat=777, message="quoted")},
        native_send_error=_bad_request("REPLY_MESSAGE_ID_INVALID"),
        mutate_readback=_copy_preview(header),
    )
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "sync", "@source", "--json"])
    assert report["sync"]["forwarded"] == 1
    assert not client.downloads
    assert (
        sum(
            isinstance(r, (f.messages.SendMessageRequest, f.messages.SendMediaRequest))
            for r in client.requests
        )
        == 1
    )
