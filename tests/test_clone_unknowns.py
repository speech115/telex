"""Offline TL wire experiments and matrix audit for the 10 unknown scopes."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import sys
import zlib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest
from telethon import errors as telethon_errors
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from telex.clone import (
    fidelity,
    ids,
    legs,
    quote_fallback,
    replies,
    send,
    snapshot,
    state,
    transport,
    verify,
)
from telex.errors import PolicyError

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "clone_fidelity.py"
DOC_PATH = ROOT / "docs" / "clone-unknowns.md"


def _load_matrix_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "clone_fidelity_unknowns", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def matrix_mod() -> ModuleType:
    return _load_matrix_module()


def _wire_roundtrip(obj):
    raw = bytes(obj)
    decoded = BinaryReader(raw).tgread_object()
    assert type(decoded) is type(obj)
    return decoded


def _posts_leg(id_map: dict[int, int] | None = None):
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="source"
    )
    for src_id, dst_id in (id_map or {}).items():
        clone_state.record_mapping(ids.SourcePostId(src_id), ids.DestPostId(dst_id))
    return legs.posts(clone_state)


def test_in_news_wire_roundtrip_and_layer_233_mutator_absence():
    channel = types.Channel(
        id=10,
        title="News",
        photo=types.ChatPhotoEmpty(),
        date=None,
        broadcast=True,
        left=True,
        in_news=True,
    )
    decoded = _wire_roundtrip(channel)
    assert decoded.in_news is True
    assert decoded.left is True
    assert (
        "for_news"
        not in inspect.signature(
            functions.channels.JoinChannelRequest.__init__
        ).parameters
    )
    assert not hasattr(functions.channels, "EditChannelNewsRequest")


def test_communities_wire_roundtrip_and_change_community_action():
    peer = types.InputPeerChannel(channel_id=100, access_hash=200)
    community = types.InputChannel(channel_id=777, access_hash=888)

    channel = _wire_roundtrip(
        types.Channel(
            id=100,
            title="Linked",
            photo=types.ChatPhotoEmpty(),
            date=None,
            broadcast=True,
            linked_community_id=777,
        )
    )
    assert channel.linked_community_id == 777

    create_req = _wire_roundtrip(
        functions.communities.CreateRequest(
            title="Private Community", peer=peer, hidden=True, about="Archive"
        )
    )
    assert create_req.hidden is True
    assert create_req.title == "Private Community"

    link_req = _wire_roundtrip(
        functions.communities.TogglePeerLinkRequest(
            community=community, peer=peer, hidden=True
        )
    )
    assert link_req.hidden is True
    assert link_req.visible is False
    assert link_req.deleted is False

    added = _wire_roundtrip(types.MessageActionChangeCommunity(community_id=777))
    removed = _wire_roundtrip(types.MessageActionChangeCommunity(community_id=None))
    assert added.community_id == 777
    assert removed.community_id is None


def test_welcome_messages_wire_roundtrip_with_empty_receiver():
    peer = types.InputPeerChannel(channel_id=100, access_hash=200)
    full = _wire_roundtrip(
        types.ChannelFull(
            id=100,
            about="",
            read_inbox_max_id=0,
            read_outbox_max_id=0,
            unread_count=0,
            chat_photo=types.PhotoEmpty(id=1),
            notify_settings=types.PeerNotifySettings(),
            bot_info=[],
            pts=1,
            has_welcome_messages=True,
        )
    )
    assert full.has_welcome_messages is True

    get_req = _wire_roundtrip(
        functions.ephemeral.GetWelcomeMessagesRequest(peer=peer, hash=0)
    )
    assert get_req.hash == 0

    send_req = _wire_roundtrip(
        functions.ephemeral.SendMessageRequest(
            receiver_id=types.InputUserEmpty(),
            message="Welcome",
            welcome=True,
            peer=peer,
            random_id=42,
        )
    )
    assert send_req.welcome is True
    assert isinstance(send_req.receiver_id, types.InputUserEmpty)

    rights = _wire_roundtrip(types.ChatAdminRights(manage_welcome_messages=True))
    assert rights.manage_welcome_messages is True


def test_guard_bot_wire_roundtrip_on_layer_233():
    channel = types.InputChannel(channel_id=100, access_hash=200)
    bot_input = types.InputUser(user_id=300, access_hash=400)

    full = _wire_roundtrip(
        types.ChannelFull(
            id=100,
            about="",
            read_inbox_max_id=0,
            read_outbox_max_id=0,
            unread_count=0,
            chat_photo=types.PhotoEmpty(id=1),
            notify_settings=types.PeerNotifySettings(),
            bot_info=[],
            pts=1,
            guard_bot_id=300,
        )
    )
    assert full.guard_bot_id == 300

    req = _wire_roundtrip(
        functions.channels.ToggleJoinRequestRequest(
            channel=channel, enabled=True, apply_to_invites=True, guard_bot=bot_input
        )
    )
    assert req.enabled is True
    assert req.apply_to_invites is True
    assert isinstance(req.guard_bot, types.InputUser)
    assert req.guard_bot.user_id == 300

    guard_user = _wire_roundtrip(
        types.User(id=300, bot=True, bot_info_version=1, bot_guard=True)
    )
    assert guard_user.bot_guard is True


@pytest.mark.parametrize(
    "theme",
    [
        types.ShareThemeDefault(),
        types.ShareThemeEmojiBackdrop(
            backdrop_id=5, emojis=[types.ReactionEmoji(emoticon="🔥")]
        ),
        types.InputShareThemeGift(
            stargift=types.InputSavedStarGiftChat(
                peer=types.InputPeerChannel(channel_id=100, access_hash=200),
                saved_id=9,
            )
        ),
    ],
)
def test_share_theme_wire_roundtrips(theme):
    peer = types.InputPeerChannel(channel_id=100, access_hash=200)
    req = _wire_roundtrip(
        functions.messages.SetShareThemeRequest(peer=peer, theme=theme)
    )
    assert type(req.theme) is type(theme)
    backdrops = _wire_roundtrip(
        functions.messages.GetShareThemeBackdropsRequest(hash=0)
    )
    assert backdrops.hash == 0


def test_reply_to_ephemeral_wire_roundtrip_and_flatten_behavior():
    header = _wire_roundtrip(
        types.MessageReplyHeader(reply_to_ephemeral=True, reply_to_msg_id=5)
    )
    assert header.reply_to_ephemeral is True

    input_reply = _wire_roundtrip(types.InputReplyToEphemeralMessage(id=5))
    assert input_reply.id == 5

    ephemeral = _wire_roundtrip(
        types.EphemeralMessage(
            id=6,
            from_id=types.PeerUser(user_id=300),
            receiver_id=1,
            date=None,
            message="bot reply",
            peer_id=types.PeerChannel(channel_id=100),
            reply_to=header,
        )
    )
    assert ephemeral.reply_to is not None
    assert ephemeral.reply_to.reply_to_ephemeral is True

    classified = replies.target(
        [SimpleNamespace(reply_to=header)], _posts_leg({5: 50}), SimpleNamespace(id=2)
    )
    assert classified is not None
    assert classified.kind == "flatten"


def test_quote_rich_wire_roundtrip_and_telex_handling():
    rich: list[types.TypeRichText] = [types.TextBold(types.TextPlain("excerpt"))]
    header_with_offset = _wire_roundtrip(
        types.MessageReplyHeader(
            reply_to_msg_id=10, quote=True, quote_offset=7, quote_rich=rich
        )
    )
    assert header_with_offset.quote_rich == rich
    assert header_with_offset.quote_offset == 7
    assert header_with_offset.quote_text is None

    input_reply = _wire_roundtrip(
        types.InputReplyToMessage(reply_to_msg_id=100, quote_offset=7, quote_rich=rich)
    )
    assert input_reply.quote_rich == rich
    assert input_reply.quote_offset == 7

    leg = _posts_leg({10: 100})
    source = SimpleNamespace(id=2)
    classified = replies.target(
        [SimpleNamespace(reply_to=header_with_offset)], leg, source
    )
    assert classified is not None
    built = replies.input_reply(classified, leg)
    assert built is not None
    assert built.quote_rich == rich
    assert built.quote_offset == 7
    assert built.quote_text is None

    ambiguous = types.MessageReplyHeader(
        reply_to_msg_id=10, quote=True, quote_text="excerpt", quote_rich=rich
    )
    with pytest.raises(PolicyError, match="ambiguous"):
        replies.target([SimpleNamespace(reply_to=ambiguous)], leg, source)

    plan = transport.TransportPlan(
        mode="reupload",
        reply_to=input_reply,
        reply_flattened=False,
        needs_author=False,
    )
    err = telethon_errors.BadRequestError(request=None, message="QUOTE_TEXT_INVALID")
    stripped = quote_fallback.drop_stale_quote([SimpleNamespace(id=11)], plan, err)
    assert stripped is not None
    assert isinstance(stripped.reply_to, types.InputReplyToMessage)
    assert stripped.reply_to.quote_rich is None
    assert stripped.reply_to.quote_offset is None


def test_message_media_widget_wire_roundtrip_and_telex_policy():
    html = b"<div>widget</div>"
    compressed = zlib.compress(html, 9)
    widget = _wire_roundtrip(
        types.MessageMediaWidget(
            width=320,
            height=200,
            payload=compressed,
            is_copy=True,
            can_query=False,
            background_query=False,
            public_data='{"v":1}',
            public_data_hash=99,
            chat_data='{"c":2}',
            widget_id=888,
        )
    )
    assert zlib.decompress(widget.payload) == html
    assert widget.width == 320 and widget.height == 200
    assert widget.is_copy is True
    assert widget.can_query is False
    assert widget.background_query is False
    assert widget.public_data == '{"v":1}'
    assert widget.public_data_hash == 99
    assert widget.chat_data == '{"c":2}'
    assert widget.widget_id == 888

    in_widget = _wire_roundtrip(
        types.InputMediaWidget(
            width=320,
            height=200,
            html="<div>widget</div>",
            allow_queries=True,
            shared_widget=True,
            public_data='{"v":1}',
            chat_data='{"c":2}',
        )
    )
    assert in_widget.shared_widget is True

    in_shared = _wire_roundtrip(
        types.InputMediaWidgetId(widget_id=888, chat_data='{"c":2}')
    )
    assert in_shared.widget_id == 888

    assert (
        fidelity.MEDIA_POLICY[types.MessageMediaWidget] == fidelity.MediaPolicy.SNAPSHOT
    )
    msg = SimpleNamespace(id=1, media=widget, message="caption", entities=None)
    assert fidelity.unsupported_kind(msg) is None
    rendered_text, _, _ = asyncio.run(snapshot.render(None, msg))
    assert "320" in rendered_text and "200" in rendered_text
    assert "caption" in rendered_text


def test_ton_address_entity_wire_roundtrip_and_prepare_entities_passthrough():
    ton_addr = "EQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAM9c"
    text = f"pay {ton_addr}"
    entity = _wire_roundtrip(
        types.MessageEntityTonAddress(offset=4, length=len(ton_addr))
    )
    assert entity.offset == 4 and entity.length == 48

    req = _wire_roundtrip(
        functions.messages.SendMessageRequest(
            peer=types.InputPeerChannel(channel_id=100, access_hash=200),
            message=text,
            entities=[entity],
            random_id=7,
        )
    )
    assert len(req.entities) == 1
    assert isinstance(req.entities[0], types.MessageEntityTonAddress)

    assert (
        fidelity.ENTITY_POLICY[types.MessageEntityTonAddress]
        == fidelity.EntityPolicy.NATIVE
    )
    assert (
        types.MessageEntityTonAddress.__name__ not in verify._AUTO_DETECTED_ENTITY_NAMES
    )
    run = cast(
        send.SendRun, SimpleNamespace(me=SimpleNamespace(id=1), mention_cache={})
    )
    prepared = asyncio.run(send._prepare_entities(run, [entity]))
    assert prepared == [entity]


def test_ten_unknown_scopes_matrix_entries_and_doc_invariants(matrix_mod):
    assert DOC_PATH.is_file()
    actions = matrix_mod.MESSAGE_ACTION_CONSTRUCTORS
    entries = {
        "Channel.in_news": matrix_mod.CHANNEL_FIELDS["in_news"],
        "Channel.linked_community_id": matrix_mod.CHANNEL_FIELDS["linked_community_id"],
        "ChannelFull.has_welcome_messages": matrix_mod.CHANNEL_FULL_FIELDS[
            "has_welcome_messages"
        ],
        "ChannelFull.guard_bot_id": matrix_mod.CHANNEL_FULL_FIELDS["guard_bot_id"],
        "ChannelFull.share_theme": matrix_mod.CHANNEL_FULL_FIELDS["share_theme"],
        "MessageReplyHeader.reply_to_ephemeral": matrix_mod.MESSAGE_REPLY_HEADER_FIELDS[
            "reply_to_ephemeral"
        ],
        "MessageReplyHeader.quote_rich": matrix_mod.MESSAGE_REPLY_HEADER_FIELDS[
            "quote_rich"
        ],
        "MessageMedia.MessageMediaWidget": matrix_mod.MESSAGE_MEDIA_CONSTRUCTORS[
            "MessageMediaWidget"
        ],
        "MessageEntity.MessageEntityTonAddress": matrix_mod.MESSAGE_ENTITY_CONSTRUCTORS[
            "MessageEntityTonAddress"
        ],
        "MessageAction.MessageActionChangeCommunity": actions[
            "MessageActionChangeCommunity"
        ],
    }
    for field_name, entry in matrix_mod.MESSAGE_MEDIA_FIELDS[
        "MessageMediaWidget"
    ].items():
        entries[f"MessageMediaWidget.{field_name}"] = entry

    errors: list[str] = []
    for scope, entry in entries.items():
        section, key = scope.split(".", 1)
        matrix_mod._check_entry_invariants(section, key, entry, errors)
        for text in (
            entry.mtproto,
            entry.telex_ref,
            entry.evidence_ref,
            entry.notes,
            entry.unknown_question,
        ):
            assert "\u2014" not in text, scope
            assert "\u2013" not in text, scope
            assert ";" not in text, scope
    matrix_mod._check_media_priority_exclusivity(errors)
    matrix_mod._check_cited_telethon_symbols(errors)
    assert errors == []

    expected = {
        "Channel.in_news": ("viewer_state", "not_applicable", "proven", "docs+tl", "-"),
        "Channel.linked_community_id": (
            "conditional",
            "not_implemented",
            "unknown",
            "unverified_live",
            "-",
        ),
        "ChannelFull.has_welcome_messages": (
            "conditional",
            "partial",
            "proven",
            "code+tl",
            "-",
        ),
        "ChannelFull.guard_bot_id": (
            "conditional",
            "not_implemented",
            "proven",
            "docs+tl",
            "-",
        ),
        "ChannelFull.share_theme": (
            "conditional",
            "not_implemented",
            "proven",
            "docs+tl",
            "-",
        ),
        "MessageReplyHeader.reply_to_ephemeral": (
            "protocol_impossible",
            "not_applicable",
            "proven",
            "docs+tl",
            "-",
        ),
        "MessageReplyHeader.quote_rich": (
            "conditional",
            "preserved",
            "proven",
            "code+tl",
            "-",
        ),
        "MessageMedia.MessageMediaWidget": (
            "conditional",
            "partial",
            "proven",
            "docs+tl",
            "-",
        ),
        "MessageEntity.MessageEntityTonAddress": (
            "native",
            "preserved",
            "unknown",
            "unverified_live",
            "-",
        ),
        "MessageAction.MessageActionChangeCommunity": (
            "protocol_impossible",
            "not_applicable",
            "proven",
            "docs+tl",
            "-",
        ),
    }
    for scope, want in expected.items():
        entry = entries[scope]
        got = (
            entry.ceiling.value,
            entry.current.value,
            entry.certainty.value,
            entry.evidence.value,
            entry.priority.value,
        )
        assert got == want, scope

    widget_fields = matrix_mod.MESSAGE_MEDIA_FIELDS["MessageMediaWidget"]
    assert all(
        e.certainty == matrix_mod.Certainty.PROVEN for e in widget_fields.values()
    )
    assert all(e.priority == matrix_mod.Priority.NONE for e in widget_fields.values())

    remaining_unknowns = {item["scope"] for item in matrix_mod._collect_unknowns()}
    assert remaining_unknowns == {
        "Channel.linked_community_id",
        "MessageEntity.MessageEntityTonAddress",
    }
    assert (
        "communities.TogglePeerLinkRequest"
        in matrix_mod.CHANNEL_FIELDS["linked_community_id"].mtproto
    )
    assert (
        "ephemeral.SendMessageRequest"
        in matrix_mod.CHANNEL_FULL_FIELDS["has_welcome_messages"].mtproto
    )
