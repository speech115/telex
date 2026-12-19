"""CLI regression tests for discussion verify oracle."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from telethon.tl import functions, types

from telex.clone import state
from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneCommentsClient,
    anchor,
    message,
    seed_comments_clone,
)


class _OracleClient(CloneCommentsClient):
    def __init__(
        self,
        src_posts,
        dst_posts,
        src_comments,
        dst_comments,
        *,
        src_group_full: dict[str, Any] | None = None,
        dst_group_full: dict[str, Any] | None = None,
    ):
        super().__init__(src_posts, src_comments)
        self.dst_posts = list(dst_posts)
        self.dst_comments = list(dst_comments)
        self.destination.title = "[Clone] Source channel"
        self.destination_group.title = "[Clone] Source chat"
        self.full_by_id = {
            self.source_group.id: dict(src_group_full or {}),
            self.destination_group.id: dict(dst_group_full or {}),
        }

    async def iter_messages(
        self,
        entity,
        *,
        min_id=0,
        limit=None,
        reverse=False,
        wait_time=None,
        filter=None,
    ):
        pools = {
            id(self.source): self.messages,
            id(self.destination): self.dst_posts,
            id(self.source_group): self.comments,
            id(self.destination_group): self.dst_comments,
        }
        ordered = sorted(pools[id(entity)], key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            ordered = ordered[:limit]
        for item in ordered:
            yield item

    async def __call__(self, request):
        if isinstance(request, functions.channels.GetFullChannelRequest):
            cid = getattr(request.channel, "id", None)
            payload = {"pinned_msg_id": None}
            payload.update(self.full_by_id.get(cid, {}))
            return SimpleNamespace(full_chat=SimpleNamespace(**payload))
        return await super().__call__(request)


def _autoforward(
    msg_id: int,
    post_id: int,
    *,
    channel_id: int,
    chat: int,
    pinned: bool = False,
    grouped_id: int | None = None,
    text: str = "post",
):
    return message(
        msg_id,
        chat=chat,
        message=text,
        pinned=pinned,
        grouped_id=grouped_id,
        fwd_from=types.MessageFwdHeader(
            date=None,
            channel_post=post_id,
            saved_from_peer=types.PeerChannel(channel_id=channel_id),
            saved_from_msg_id=post_id,
        ),
    )


def _run_verify(
    monkeypatch,
    run_json,
    src_posts,
    dst_posts,
    src_comments,
    dst_comments,
    *,
    post_map=((2, 20),),
    comment_map=(),
    anchor_map=(),
    src_group_full=None,
    dst_group_full=None,
    code=0,
):
    clone_state = seed_comments_clone(
        cursor=max((m.id for m in src_posts), default=0),
        discussion_cursor=max((m.id for m in src_comments), default=0),
    )
    for src_id, dst_id in post_map:
        clone_state.record_mapping(src_id, dst_id)
    for src_id, dst_id in comment_map:
        clone_state.record_discussion_mapping(src_id, dst_id)
    for src_a, dst_a in anchor_map:
        clone_state.record_anchor(src_a, dst_a)
    state.save(clone_state)
    client = _OracleClient(
        src_posts,
        dst_posts,
        src_comments,
        dst_comments,
        src_group_full=src_group_full,
        dst_group_full=dst_group_full,
    )
    make_session_fake(monkeypatch, client)
    return run_json(["clone", "verify", "@source", "--json"], code=code)


@pytest.mark.parametrize(
    (
        "src_comments",
        "dst_comments",
        "comment_map",
        "anchor_map",
        "src_group_full",
        "dst_group_full",
        "code",
        "expected_mismatch_src",
    ),
    [
        (
            [_autoforward(10, 2, channel_id=123, chat=55, pinned=False)],
            [_autoforward(100, 20, channel_id=999, chat=888, pinned=True)],
            (),
            (),
            {"pinned_msg_id": None},
            {"pinned_msg_id": 100},
            2,
            10,
        ),
        (
            [],
            [],
            (),
            ((10, 100),),
            {"pinned_msg_id": None},
            {"pinned_msg_id": 100},
            2,
            10,
        ),
        (
            [_autoforward(10, 2, channel_id=123, chat=55, pinned=True)],
            [_autoforward(100, 20, channel_id=999, chat=888, pinned=False)],
            (),
            (),
            {},
            {},
            2,
            10,
        ),
        (
            [
                anchor(10, 2, source_channel_id=123, chat=55),
                message(11, chat=55, message="comment", pinned=False),
            ],
            [
                anchor(100, 20, source_channel_id=999, chat=888),
                message(110, chat=888, message="Alice: \n\ncomment", pinned=True),
            ],
            ((11, 110),),
            (),
            {},
            {},
            2,
            11,
        ),
    ],
    ids=[
        "autoforward-auto-pinned-in-dest",
        "autoforward-auto-pinned-top-pin-empty-history",
        "autoforward-lost-pin-still-mismatch",
        "regular-comment-spurious-pin-still-mismatch",
    ],
)
def test_discussion_pin_drift_in_both_directions(
    config_env,
    monkeypatch,
    run_json,
    src_comments,
    dst_comments,
    comment_map,
    anchor_map,
    src_group_full,
    dst_group_full,
    code,
    expected_mismatch_src,
):
    report = _run_verify(
        monkeypatch,
        run_json,
        [message(2, message="post")],
        [message(20, chat=999, message="post")],
        src_comments,
        dst_comments,
        comment_map=comment_map,
        anchor_map=anchor_map,
        src_group_full=src_group_full,
        dst_group_full=dst_group_full,
        code=code,
    )
    assert (
        sum(
            m["leg"] == "discussion"
            and m["field"] == "pinned"
            and m["source_id"] == expected_mismatch_src
            for m in report["mismatches"]
        )
        == 1
    )


def _album_fixture():
    src_posts = [
        message(2, message="a", grouped_id=1),
        message(3, message="b", grouped_id=1),
        message(4, message="other"),
    ]
    dst_posts = [
        message(20, chat=999, message="a", grouped_id=2),
        message(21, chat=999, message="b", grouped_id=2),
        message(40, chat=999, message="other"),
    ]
    base_src_comments = [
        _autoforward(10, 2, channel_id=123, chat=55, grouped_id=500, text="a"),
        _autoforward(11, 3, channel_id=123, chat=55, grouped_id=500, text="b"),
        _autoforward(15, 4, channel_id=123, chat=55, text="other"),
    ]
    base_dst_comments = [
        _autoforward(100, 20, channel_id=999, chat=888, grouped_id=600, text="a"),
        _autoforward(101, 21, channel_id=999, chat=888, grouped_id=600, text="b"),
        _autoforward(200, 40, channel_id=999, chat=888, text="other"),
    ]
    return src_posts, dst_posts, base_src_comments, base_dst_comments


@pytest.mark.parametrize(
    ("extra_src", "extra_dst", "comment_map", "code", "expected_field"),
    [
        (
            [
                message(
                    12,
                    chat=55,
                    message="direct",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
                )
            ],
            [
                message(
                    120,
                    chat=888,
                    message="Alice: \n\ndirect",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=101),
                )
            ],
            ((12, 120),),
            2,
            "reply_to",
        ),
        (
            [
                message(
                    12,
                    chat=55,
                    message="direct",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=11),
                ),
                message(
                    13,
                    chat=55,
                    message="nested",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=12, reply_to_top_id=11
                    ),
                ),
                message(
                    14,
                    chat=55,
                    message="orphan",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=9, reply_to_top_id=11
                    ),
                ),
                message(
                    16,
                    chat=55,
                    message="cross",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=3, reply_to_peer_id=types.PeerChannel(123)
                    ),
                ),
            ],
            [
                message(
                    120,
                    chat=888,
                    message="Alice: \n\ndirect",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
                ),
                message(
                    130,
                    chat=888,
                    message="Bob: \n\nnested",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=120, reply_to_top_id=100
                    ),
                ),
                message(
                    140,
                    chat=888,
                    message="Carol: \n\norphan",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
                ),
                message(
                    160,
                    chat=888,
                    message="Dave: \n\ncross",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
                ),
            ],
            ((12, 120), (13, 130), (14, 140), (16, 160)),
            0,
            None,
        ),
        (
            [
                message(
                    12,
                    chat=55,
                    message="direct",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=11),
                )
            ],
            [
                message(
                    120,
                    chat=888,
                    message="Alice: \n\ndirect",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=200),
                )
            ],
            ((12, 120),),
            2,
            "reply_to",
        ),
        (
            [
                message(
                    12,
                    chat=55,
                    message="direct",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=11),
                ),
                message(
                    13,
                    chat=55,
                    message="nested",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=12, reply_to_top_id=11
                    ),
                ),
            ],
            [
                message(
                    120,
                    chat=888,
                    message="Alice: \n\ndirect",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
                ),
                message(
                    130,
                    chat=888,
                    message="Bob: \n\nnested",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=120, reply_to_top_id=200
                    ),
                ),
            ],
            ((12, 120), (13, 130)),
            2,
            "reply_to_top_id",
        ),
    ],
    ids=[
        "album-wrong-nonleading-member",
        "album-anchor-lead-accepted",
        "different-post-anchor-rejected-on-direct-reply",
        "different-post-anchor-rejected-on-top-id",
    ],
)
def test_discussion_album_anchor_replies_and_wrong_thread_rejection(
    config_env,
    monkeypatch,
    run_json,
    extra_src,
    extra_dst,
    comment_map,
    code,
    expected_field,
):
    src_posts, dst_posts, base_src, base_dst = _album_fixture()
    report = _run_verify(
        monkeypatch,
        run_json,
        src_posts,
        dst_posts,
        [*base_src, *extra_src],
        [*base_dst, *extra_dst],
        post_map=((2, 20), (3, 21), (4, 40)),
        comment_map=comment_map,
        anchor_map=((11, 100),),
        code=code,
    )
    if expected_field is not None:
        assert expected_field in {m["field"] for m in report["mismatches"]}


@pytest.mark.parametrize(
    ("dst_reply", "code"),
    [
        (None, 0),
        (types.MessageReplyHeader(reply_to_msg_id=100), 2),
    ],
    ids=["flat-orphan-non-anchor-top-ok", "wrong-parent-on-non-anchor-orphan-rejected"],
)
def test_discussion_orphan_reply_with_non_anchor_top_id(
    config_env, monkeypatch, run_json, dst_reply, code
):
    src_comments = [
        anchor(10, 2, source_channel_id=123, chat=55),
        message(11, chat=55, message="root chat msg"),
        message(
            13,
            chat=55,
            message="orphan",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=12, reply_to_top_id=11),
        ),
    ]
    dst_comments = [
        anchor(100, 20, source_channel_id=999, chat=888),
        message(110, chat=888, message="Alice: \n\nroot chat msg"),
        message(130, chat=888, message="Bob: \n\norphan", reply_to=dst_reply),
    ]
    report = _run_verify(
        monkeypatch,
        run_json,
        [message(2, message="post")],
        [message(20, chat=999, message="post")],
        src_comments,
        dst_comments,
        comment_map=((11, 110), (13, 130)),
        code=code,
    )
    if code == 0:
        assert "reply_parent_unavailable" in [
            d["reason"] for d in report["expected_degradations"]
        ]
    else:
        assert "reply_to" in {m["field"] for m in report["mismatches"]}


@pytest.mark.parametrize(
    ("src_reply", "dst_text", "dst_reply", "code", "expected_field", "expected_deg"),
    [
        (
            types.MessageReplyHeader(
                reply_to_msg_id=3,
                reply_to_peer_id=types.PeerChannel(123),
                reply_to_top_id=10,
            ),
            "Alice: \n\nquoted",
            types.MessageReplyHeader(reply_to_msg_id=200),
            0,
            None,
            "cross_thread_top_id_dropped",
        ),
        (
            types.MessageReplyHeader(
                reply_to_msg_id=3,
                reply_to_peer_id=types.PeerChannel(123),
                reply_to_top_id=10,
            ),
            "Alice: \n\nquoted",
            types.MessageReplyHeader(reply_to_msg_id=200, reply_to_top_id=999),
            2,
            "reply_to_top_id",
            None,
        ),
        (
            types.MessageReplyHeader(
                reply_to_msg_id=None,
                reply_to_peer_id=types.PeerChannel(123),
                reply_to_top_id=10,
                quote_text="excerpt",
            ),
            "Alice: \n\nПереслано от: Source\nexcerpt\n\nquoted",
            types.MessageReplyHeader(reply_to_msg_id=100),
            0,
            None,
            "foreign_quote_fallback",
        ),
    ],
    ids=[
        "cross-leg-anchor-drops-cross-thread-top-id",
        "cross-leg-anchor-wrong-top-id-rejected",
        "detached-cross-leg-reply-uses-fallback-and-thread",
    ],
)
def test_discussion_cross_leg_reply_edge_cases(
    config_env,
    monkeypatch,
    run_json,
    src_reply,
    dst_text,
    dst_reply,
    code,
    expected_field,
    expected_deg,
):
    report = _run_verify(
        monkeypatch,
        run_json,
        [message(2, message="p1"), message(3, message="p2")],
        [message(20, chat=999, message="p1"), message(30, chat=999, message="p2")],
        [
            anchor(10, 2, source_channel_id=123, chat=55),
            anchor(15, 3, source_channel_id=123, chat=55),
            message(11, chat=55, message="quoted", reply_to=src_reply),
        ],
        [
            anchor(100, 20, source_channel_id=999, chat=888),
            anchor(200, 30, source_channel_id=999, chat=888),
            message(110, chat=888, message=dst_text, reply_to=dst_reply),
        ],
        post_map=((2, 20), (3, 30)),
        comment_map=((11, 110),),
        code=code,
    )
    if expected_field is not None:
        assert expected_field in {m["field"] for m in report["mismatches"]}
    if expected_deg is not None:
        assert expected_deg in [d["reason"] for d in report["expected_degradations"]]


@pytest.mark.parametrize(
    ("second_dst_reply", "code"),
    [
        (types.MessageReplyHeader(reply_to_msg_id=100), 0),
        (types.MessageReplyHeader(reply_to_msg_id=200), 2),
    ],
    ids=["album-second-item-repeats-parent-without-quote", "album-second-wrong-parent"],
)
def test_discussion_album_comment_repeated_parent_without_quote(
    config_env, monkeypatch, run_json, second_dst_reply, code
):
    report = _run_verify(
        monkeypatch,
        run_json,
        [message(2, message="post"), message(3, message="other")],
        [message(20, chat=999, message="post"), message(30, chat=999, message="other")],
        [
            _autoforward(10, 2, channel_id=123, chat=55, text="post"),
            _autoforward(15, 3, channel_id=123, chat=55, text="other"),
            message(
                11,
                chat=55,
                message="cap",
                grouped_id=700,
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=10, quote=True, quote_text="post"
                ),
            ),
            message(12, chat=55, message="", grouped_id=700),
        ],
        [
            _autoforward(100, 20, channel_id=999, chat=888, text="post"),
            _autoforward(200, 30, channel_id=999, chat=888, text="other"),
            message(
                110,
                chat=888,
                message="Alice: \n\ncap",
                grouped_id=800,
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=100, quote=True, quote_text="post"
                ),
            ),
            message(
                120,
                chat=888,
                message="",
                grouped_id=800,
                reply_to=second_dst_reply,
            ),
        ],
        post_map=((2, 20), (3, 30)),
        comment_map=((11, 110), (12, 120)),
        code=code,
    )
    if code == 2:
        assert "reply_to" in {m["field"] for m in report["mismatches"]}


@pytest.mark.parametrize(
    "case", ["same", "other_photo", "wrong_parent", "size", "empty", "missing"]
)
def test_quote_photo_on_discussion_parent(config_env, monkeypatch, run_json, case):
    from tests.test_cli_clone_verify import _real_photo

    parent = anchor(100, 20, source_channel_id=999, chat=888)
    parent.media = _real_photo(
        5 if case == "other_photo" else 4,
        320,
        240,
        size=1010 if case == "size" else 1000,
    )
    if case == "empty":
        parent.media.photo = types.PhotoEmpty(4)
    if case == "missing":
        parent.media = None
    other = anchor(200, 30, source_channel_id=999, chat=888)
    other.media = _real_photo(4, 320, 240)
    preview = _real_photo(4, 320, 240)
    preview.photo.file_reference = b"renewed"
    src = types.MessageReplyHeader(
        reply_to_msg_id=2, reply_to_peer_id=types.PeerChannel(123), reply_media=preview
    )
    dst = types.MessageReplyHeader(
        reply_to_msg_id=200 if case == "wrong_parent" else 100
    )
    report = _run_verify(
        monkeypatch,
        run_json,
        [message(2, message="p"), message(3, message="q")],
        [message(20, chat=999, message="p"), message(30, chat=999, message="q")],
        [
            anchor(10, 2),
            anchor(15, 3),
            message(11, chat=55, message="quoted", reply_to=src),
        ],
        [
            parent,
            other,
            message(110, chat=888, message="Alice: \n\nquoted", reply_to=dst),
        ],
        post_map=((2, 20), (3, 30)),
        comment_map=((11, 110),),
        code=2 if case == "wrong_parent" else 0,
    )
    (warning,) = [
        d
        for d in report["expected_degradations"]
        if d["reason"] == "reply_media_dropped"
    ]
    if case == "same":
        assert warning["parent_photo"] == {"match": "same_object", "dest_id": 100}
    else:
        assert "parent_photo" not in warning
    assert not report["metadata"]["coverage"]["media_bytes_hashed"]
