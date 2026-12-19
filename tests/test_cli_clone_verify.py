"""CLI contract tests for strict `tg clone verify` fidelity auditing."""

from __future__ import annotations

import inspect

import pytest
from telethon.tl import types

from telex.clone import state, verify
from tests.conftest import make_session_fake
from tests.fakes import messages as fake_messages
from tests.fakes.clone import (
    CloneCommentsClient,
    CloneSyncClient,
    _inline_keyboard,
    anchor,
    message,
    poll_media,
    seed_clone,
    seed_comments_clone,
)

PHOTO = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7))
SPOILER_PHOTO = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7), spoiler=True)
DOC = types.MessageMediaDocument(document=types.DocumentEmpty(id=9))
SPOILER_DOC = types.MessageMediaDocument(
    document=types.DocumentEmpty(id=9), spoiler=True
)
WEB_LARGE = types.MessageMediaWebPage(
    webpage=types.WebPageEmpty(id=1), force_large_media=True
)
WEB_DEFAULT = types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1))
REPORT_KEYS = {
    "ok",
    "clone",
    "checked_posts",
    "checked_comments",
    "missing",
    "unexpected",
    "mismatches",
    "expected_degradations",
    "metadata",
}


class VerifyClient(CloneSyncClient):
    """Fake serving independent histories for source and destination peers."""

    def __init__(self, source_msgs, dest_msgs, *, kind="broadcast"):
        super().__init__(source_msgs)
        self.dest_msgs = list(dest_msgs)
        self.destination.title = "[Clone] Source channel"
        if kind in ("megagroup", "forum"):
            self.source.broadcast = False
            self.source.megagroup = True
        if kind == "forum":
            self.source.forum = True
            self.destination.broadcast = False
            self.destination.megagroup = True
            self.destination.forum = True

    async def __call__(self, request):
        from types import SimpleNamespace

        from telethon.tl import functions

        if isinstance(request, functions.messages.GetForumTopicsRequest):
            topic_id = 5 if request.peer is self.source else 50
            return SimpleNamespace(
                count=2,
                topics=[
                    SimpleNamespace(id=1, title="General"),
                    SimpleNamespace(id=topic_id, title="Topic"),
                ],
            )
        return await super().__call__(request)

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
        pool = self.messages if entity is self.source else self.dest_msgs
        ordered = sorted(pool, key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            ordered = ordered[:limit]
        for item in ordered:
            yield item


class VerifyCommentsClient(CloneCommentsClient):
    """Fake serving independent histories for posts and discussion legs."""

    def __init__(self, src_posts, dst_posts, src_comments, dst_comments):
        super().__init__(src_posts, src_comments)
        self.dst_posts = list(dst_posts)
        self.dst_comments = list(dst_comments)
        self.destination.title = "[Clone] Source channel"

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


def _verify(
    monkeypatch,
    run_json,
    src,
    dst,
    *,
    kind="broadcast",
    mapped=((2, 20),),
    rests=(),
    edits=(),
    topics=(),
    cursor=None,
    code=0,
):
    clone_state = seed_clone(kind=kind)
    for src_id, dst_id in mapped:
        clone_state.record_mapping(src_id, dst_id)
    for src_id, rest_id in rests:
        clone_state.record_caption_rest(src_id, rest_id)
    for src_id, edit_id in edits:
        clone_state.record_edit(src_id, edit_id, 1700000000)
    for src_topic_id, dst_topic_id in topics:
        clone_state.record_topic(src_topic_id, dst_topic_id)
    clone_state.cursor = max(m.id for m in src) if cursor is None else cursor
    state.save(clone_state)
    make_session_fake(monkeypatch, VerifyClient(src, dst, kind=kind))
    report = run_json(["clone", "verify", "@source", "--json"], code=code)
    assert set(report) == REPORT_KEYS
    return report


@pytest.mark.parametrize(
    ("src_msg", "dst_msgs", "rests", "kind"),
    [
        (
            message(2, message="line 1\n\nline 2"),
            [message(20, chat=999, message="line 1\nline 2")],
            (),
            "broadcast",
        ),
        (
            message(2, message="line 1\nline 2"),
            [message(20, chat=999, message="line 1 line 2")],
            (),
            "broadcast",
        ),
        (
            message(2, message="a  b"),
            [message(20, chat=999, message="a b")],
            (),
            "broadcast",
        ),
        (
            message(2, message="hello"),
            [message(20, chat=999, message="JUNK\n\nhello")],
            (),
            "broadcast",
        ),
        (
            message(2, message="hello"),
            [message(20, chat=999, message="Alice: \n\nhello")],
            (),
            "broadcast",
        ),
        (
            message(2, media=PHOTO, message=""),
            [message(20, chat=999, media=PHOTO, message="unexpected caption")],
            (),
            "broadcast",
        ),
        (
            message(2, media=PHOTO, message="a\nb\nc"),
            [
                message(20, chat=999, media=PHOTO, message="a b"),
                message(21, chat=999, message="c"),
            ],
            ((2, 21),),
            "broadcast",
        ),
        (
            message(2, message="hello"),
            [message(20, chat=999, message="CORRUPT hello")],
            (),
            "megagroup",
        ),
    ],
    ids=[
        "dropped-blank-line",
        "newline-to-space",
        "collapsed-spaces",
        "junk-prefix",
        "unexpected-speaker-on-broadcast",
        "spurious-caption-on-bare-photo",
        "split-caption-lost-newline",
        "malformed-prefix-on-megagroup",
    ],
)
def test_clone_verify_catches_exact_text_and_whitespace_drift(
    config_env, monkeypatch, run_json, src_msg, dst_msgs, rests, kind
):
    report = _verify(
        monkeypatch, run_json, [src_msg], dst_msgs, kind=kind, rests=rests, code=2
    )
    assert report["ok"] is False
    assert [m["field"] for m in report["mismatches"]] == ["text"]


@pytest.mark.parametrize(
    ("src_msgs", "dst_msgs", "mapped", "expected_field"),
    [
        (
            [message(2, media=PHOTO, message="hi", invert_media=True)],
            [message(20, chat=999, media=PHOTO, message="hi", invert_media=False)],
            ((2, 20),),
            "invert_media",
        ),
        (
            [message(2, media=PHOTO, message="hi", invert_media=False)],
            [message(20, chat=999, media=PHOTO, message="hi", invert_media=True)],
            ((2, 20),),
            "invert_media",
        ),
        (
            [message(2, media=SPOILER_PHOTO, message="secret")],
            [message(20, chat=999, media=PHOTO, message="secret")],
            ((2, 20),),
            "spoiler",
        ),
        (
            [message(2, media=DOC, message="plain")],
            [message(20, chat=999, media=SPOILER_DOC, message="plain")],
            ((2, 20),),
            "spoiler",
        ),
        (
            [message(2, media=WEB_LARGE, message="https://example.org")],
            [message(20, chat=999, media=WEB_DEFAULT, message="https://example.org")],
            ((2, 20),),
            "webpage_layout",
        ),
        (
            [
                message(1, message="root"),
                message(
                    2,
                    message="child",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=1),
                ),
            ],
            [
                message(10, chat=999, message="root"),
                message(20, chat=999, message="child"),
            ],
            ((1, 10), (2, 20)),
            "reply_to",
        ),
    ],
    ids=[
        "lost-invert-media",
        "spurious-invert-media",
        "lost-photo-spoiler",
        "spurious-doc-spoiler",
        "lost-webpage-large",
        "lost-reply-link",
    ],
)
def test_clone_verify_catches_layout_and_reply_drift(
    config_env, monkeypatch, run_json, src_msgs, dst_msgs, mapped, expected_field
):
    report = _verify(monkeypatch, run_json, src_msgs, dst_msgs, mapped=mapped, code=2)
    assert report["ok"] is False
    assert expected_field in [m["field"] for m in report["mismatches"]]


@pytest.mark.parametrize(
    ("src_msg", "dst_msgs", "rests"),
    [
        (
            message(
                2,
                message="hello world",
                entities=[types.MessageEntityBold(offset=0, length=5)],
            ),
            [message(20, chat=999, message="hello world", entities=[])],
            (),
        ),
        (
            message(
                2,
                message="🔥 bold",
                entities=[types.MessageEntityBold(offset=3, length=4)],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="🔥 bold",
                    entities=[types.MessageEntityBold(offset=2, length=4)],
                )
            ],
            (),
        ),
        (
            message(
                2,
                message="print(1)",
                entities=[
                    types.MessageEntityPre(offset=0, length=8, language="python")
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="print(1)",
                    entities=[types.MessageEntityPre(offset=0, length=8, language="")],
                )
            ],
            (),
        ),
        (
            message(
                2,
                message="docs",
                entities=[
                    types.MessageEntityTextUrl(
                        offset=0, length=4, url="https://a.example"
                    )
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="docs",
                    entities=[
                        types.MessageEntityTextUrl(
                            offset=0, length=4, url="https://b.example"
                        )
                    ],
                )
            ],
            (),
        ),
        (
            message(
                2,
                message="quote",
                entities=[
                    types.MessageEntityBlockquote(offset=0, length=5, collapsed=True)
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="quote",
                    entities=[
                        types.MessageEntityBlockquote(
                            offset=0, length=5, collapsed=False
                        )
                    ],
                )
            ],
            (),
        ),
        (
            message(
                2,
                message="hi 🔥",
                entities=[
                    types.MessageEntityCustomEmoji(offset=3, length=2, document_id=501)
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="hi 🔥",
                    entities=[
                        types.MessageEntityCustomEmoji(
                            offset=3, length=2, document_id=999
                        )
                    ],
                )
            ],
            (),
        ),
        (
            message(
                2,
                media=PHOTO,
                message="part one\npart two",
                entities=[types.MessageEntityItalic(offset=9, length=8)],
            ),
            [
                message(20, chat=999, media=PHOTO, message="part one", entities=[]),
                message(21, chat=999, message="part two", entities=[]),
            ],
            ((2, 21),),
        ),
        (
            message(2, message="plain", entities=[]),
            [
                message(
                    20,
                    chat=999,
                    message="plain",
                    entities=[types.MessageEntityItalic(offset=0, length=5)],
                )
            ],
            (),
        ),
    ],
    ids=[
        "dropped-bold",
        "wrong-utf16-offset",
        "changed-pre-language",
        "changed-text-url",
        "lost-collapsed-blockquote",
        "wrong-custom-emoji-id",
        "dropped-entity-in-caption-rest",
        "spurious-italic",
    ],
)
def test_clone_verify_catches_entity_drift(
    config_env, monkeypatch, run_json, src_msg, dst_msgs, rests
):
    report = _verify(monkeypatch, run_json, [src_msg], dst_msgs, rests=rests, code=2)
    assert report["ok"] is False
    assert [m["field"] for m in report["mismatches"]] == ["entities"]


@pytest.mark.parametrize(
    ("src_msg", "dst_msgs", "kind", "rests", "edits", "expect_degradation"),
    [
        (
            message(
                2,
                message="body",
                entities=[types.MessageEntityBold(offset=0, length=4)],
                fwd_from=types.MessageFwdHeader(date=None, from_name="Orig"),
            ),
            [
                message(
                    20,
                    chat=999,
                    message="Переслано от Orig\n\nbody",
                    entities=[types.MessageEntityBold(offset=19, length=4)],
                )
            ],
            "broadcast",
            (),
            (),
            None,
        ),
        (
            message(
                2,
                media=PHOTO,
                message="",
                fwd_from=types.MessageFwdHeader(date=None, from_name="Orig"),
            ),
            [message(20, chat=999, media=PHOTO, message="Переслано от Orig")],
            "broadcast",
            (),
            (),
            None,
        ),
        (
            message(
                2,
                message="hi",
                entities=[types.MessageEntityItalic(offset=0, length=2)],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="Alice (@alice): \n\nhi",
                    entities=[
                        types.MessageEntityMention(offset=7, length=6),
                        types.MessageEntityItalic(offset=18, length=2),
                    ],
                )
            ],
            "megagroup",
            (),
            (),
            None,
        ),
        (
            message(2, media=PHOTO, message=""),
            [message(20, chat=999, media=PHOTO, message="Alice:")],
            "megagroup",
            (),
            (),
            None,
        ),
        (
            message(
                2,
                message="reply",
                entities=[types.MessageEntityBold(offset=0, length=5)],
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=50,
                    reply_to_peer_id=types.PeerChannel(channel_id=777),
                    quote_text="quoted text",
                ),
            ),
            [
                message(
                    20,
                    chat=999,
                    message="Переслано от: Foreign\nquoted text\n\nreply",
                    entities=[
                        types.MessageEntityBlockquote(offset=22, length=11),
                        types.MessageEntityBold(offset=35, length=5),
                    ],
                )
            ],
            "broadcast",
            (),
            (),
            None,
        ),
        (
            message(
                2,
                media=PHOTO,
                message="part one\npart two",
                entities=[
                    types.MessageEntityBold(offset=0, length=4),
                    types.MessageEntityItalic(offset=5, length=8),
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    media=PHOTO,
                    message="part one",
                    entities=[
                        types.MessageEntityBold(offset=0, length=4),
                        types.MessageEntityItalic(offset=5, length=3),
                    ],
                ),
                message(
                    21,
                    chat=999,
                    message="part two",
                    entities=[types.MessageEntityItalic(offset=0, length=4)],
                ),
            ],
            "broadcast",
            ((2, 21),),
            (),
            None,
        ),
        (
            message(
                2,
                message="post 🔥",
                entities=[
                    types.MessageEntityBold(offset=0, length=4),
                    types.MessageEntityCustomEmoji(offset=5, length=2, document_id=501),
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="post 🔥",
                    entities=[types.MessageEntityBold(offset=0, length=4)],
                )
            ],
            "broadcast",
            (),
            (),
            "custom_emoji_dropped(1)",
        ),
        (
            message(
                2,
                message="hi Alice",
                entities=[
                    types.MessageEntityMentionName(offset=3, length=5, user_id=77)
                ],
            ),
            [message(20, chat=999, message="hi Alice", entities=[])],
            "broadcast",
            (),
            (),
            "mention_name_dropped(1)",
        ),
        (
            message(
                2,
                message="code https://example.org",
                entities=[
                    types.MessageEntityPre(offset=0, length=4, language=""),
                    types.MessageEntityBlockquote(offset=0, length=4),
                    types.MessageEntityDiffInsert(offset=0, length=4),
                ],
            ),
            [
                message(
                    20,
                    chat=999,
                    message="code https://example.org",
                    entities=[
                        types.MessageEntityPre(offset=0, length=4, language=""),
                        types.MessageEntityBlockquote(
                            offset=0, length=4, collapsed=False
                        ),
                        types.MessageEntityUrl(offset=5, length=19),
                    ],
                )
            ],
            "broadcast",
            (),
            (),
            "server_only_entities_dropped(1)",
        ),
        (
            message(
                2, media=WEB_LARGE, message="https://example.org", invert_media=True
            ),
            [message(20, chat=999, message="https://example.org", invert_media=False)],
            "broadcast",
            (),
            (),
            None,
        ),
        (
            message(
                2,
                message="reply",
                entities=[types.MessageEntityBold(offset=0, length=5)],
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=50,
                    reply_to_peer_id=types.PeerChannel(channel_id=777),
                    quote_text="quoted text",
                ),
            ),
            [
                message(
                    20,
                    chat=999,
                    message="Alice: \n\nПереслано от: Foreign\nquoted text\n\nreply",
                    entities=[
                        types.MessageEntityMentionName(offset=0, length=5, user_id=7),
                        types.MessageEntityBlockquote(offset=31, length=11),
                        types.MessageEntityBold(offset=44, length=5),
                    ],
                )
            ],
            "megagroup",
            (),
            (),
            None,
        ),
        (
            message(
                2,
                message="edited body",
                entities=[types.MessageEntityBold(offset=0, length=6)],
            ),
            [
                message(20, chat=999, message="original body"),
                message(
                    21,
                    chat=999,
                    message="✏️ Изменено:\n\nfirst edit",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=20),
                ),
                message(
                    22,
                    chat=999,
                    message="✏️ Изменено:\n\nedited body",
                    entities=[types.MessageEntityBold(offset=14, length=6)],
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=20),
                ),
            ],
            "broadcast",
            (),
            ((2, 22),),
            None,
        ),
    ],
    ids=[
        "forward-prefix-and-entities",
        "forward-prefix-trimmed-bare-photo",
        "speaker-prefix-with-mention",
        "speaker-prefix-trimmed-bare-photo",
        "quote-fallback-with-blockquote",
        "split-caption-entity-clipping",
        "dropped-custom-emoji-degradation",
        "dropped-mention-name-degradation",
        "server-only-and-auto-url",
        "webpage-degraded-to-none-with-invert",
        "speaker-and-quote-fallback",
        "cdc-edit-reply-and-history",
    ],
)
def test_clone_verify_allows_expected_transformations_without_false_positives(
    config_env,
    monkeypatch,
    run_json,
    src_msg,
    dst_msgs,
    kind,
    rests,
    edits,
    expect_degradation,
):
    report = _verify(
        monkeypatch,
        run_json,
        [src_msg],
        dst_msgs,
        kind=kind,
        rests=rests,
        edits=edits,
        code=0,
    )
    assert report["ok"] is True
    assert report["mismatches"] == []
    assert report["unexpected"] == []
    if expect_degradation is not None:
        assert [d["reason"] for d in report["expected_degradations"]] == [
            expect_degradation
        ]


@pytest.mark.parametrize(
    ("src_msgs", "dst_msgs", "mapped", "expected_reason"),
    [
        (
            [
                message(2, media=PHOTO, grouped_id=100, message="album"),
                message(3, media=PHOTO, grouped_id=100, message=""),
            ],
            [
                message(20, chat=999, media=PHOTO, message="album"),
                message(21, chat=999, media=PHOTO, message=""),
            ],
            ((2, 20), (3, 21)),
            "split_or_ungrouped",
        ),
        (
            [
                message(2, media=PHOTO, grouped_id=100, message="album"),
                message(3, media=PHOTO, grouped_id=100, message=""),
            ],
            [
                message(20, chat=999, media=PHOTO, grouped_id=501, message="album"),
                message(21, chat=999, media=PHOTO, grouped_id=502, message=""),
            ],
            ((2, 20), (3, 21)),
            "split_or_ungrouped",
        ),
        (
            [
                message(2, media=PHOTO, grouped_id=100, message="one"),
                message(3, media=PHOTO, grouped_id=100, message=""),
                message(4, media=PHOTO, grouped_id=200, message="two"),
                message(5, media=PHOTO, grouped_id=200, message=""),
            ],
            [
                message(20, chat=999, media=PHOTO, grouped_id=501, message="one"),
                message(21, chat=999, media=PHOTO, grouped_id=501, message=""),
                message(22, chat=999, media=PHOTO, grouped_id=501, message="two"),
                message(23, chat=999, media=PHOTO, grouped_id=501, message=""),
            ],
            ((2, 20), (3, 21), (4, 22), (5, 23)),
            "merged_albums",
        ),
        (
            [message(2, media=PHOTO, message="single")],
            [message(20, chat=999, media=PHOTO, grouped_id=501, message="single")],
            ((2, 20),),
            "unexpected_grouping",
        ),
    ],
    ids=[
        "album-ungrouped",
        "album-split-groups",
        "two-albums-merged",
        "single-unexpectedly-grouped",
    ],
)
def test_clone_verify_catches_album_grouping_drift(
    config_env, monkeypatch, run_json, src_msgs, dst_msgs, mapped, expected_reason
):
    report = _verify(monkeypatch, run_json, src_msgs, dst_msgs, mapped=mapped, code=2)
    assert report["ok"] is False
    album_mismatches = [m for m in report["mismatches"] if m["field"] == "album"]
    assert album_mismatches
    assert album_mismatches[0]["reason"] == expected_reason


def test_clone_verify_passes_valid_album_with_shared_invert_and_singleton_group(
    config_env, monkeypatch, run_json
):
    src = [
        message(2, media=PHOTO, grouped_id=100, message="cap", invert_media=True),
        message(3, media=PHOTO, grouped_id=100, message="", invert_media=False),
        message(4, media=PHOTO, grouped_id=200, message="survivor"),
    ]
    dst = [
        message(
            20, chat=999, media=PHOTO, grouped_id=555, message="cap", invert_media=True
        ),
        message(
            21, chat=999, media=PHOTO, grouped_id=555, message="", invert_media=True
        ),
        message(22, chat=999, media=PHOTO, message="survivor"),
    ]
    report = _verify(
        monkeypatch, run_json, src, dst, mapped=((2, 20), (3, 21), (4, 22)), code=0
    )
    assert report["ok"] is True
    assert report["mismatches"] == []


def test_clone_verify_flags_genuine_duplicate_and_allows_identical_source_posts(
    config_env, monkeypatch, run_json
):
    src = [
        message(2, message="ok"),
        message(3, message="ok"),
    ]
    dst_clean = [
        message(20, chat=999, message="ok"),
        message(21, chat=999, message="ok"),
    ]
    clean = _verify(
        monkeypatch, run_json, src, dst_clean, mapped=((2, 20), (3, 21)), code=0
    )
    assert clean["ok"] is True

    dst_dup = [
        message(20, chat=999, message="ok"),
        message(21, chat=999, message="ok"),
        message(22, chat=999, message="ok"),
    ]
    dup = _verify(
        monkeypatch, run_json, src, dst_dup, mapped=((2, 20), (3, 21)), code=2
    )
    assert dup["ok"] is False
    assert dup["unexpected"] == [
        {"leg": "posts", "dest_id": 22, "reason": "duplicate", "duplicate_of": 21}
    ]


@pytest.mark.parametrize(
    ("src_msgs", "dst_msgs", "mapped"),
    [
        (
            [message(2, message="first"), message(3, message="second")],
            [
                message(20, chat=999, message="second"),
                message(21, chat=999, message="first"),
            ],
            ((2, 21), (3, 20)),
        ),
        (
            [
                message(2, media=PHOTO, grouped_id=100, message="one"),
                message(3, media=PHOTO, grouped_id=100, message="two"),
            ],
            [
                message(20, chat=999, media=PHOTO, grouped_id=500, message="two"),
                message(21, chat=999, media=PHOTO, grouped_id=500, message="one"),
            ],
            ((2, 21), (3, 20)),
        ),
    ],
    ids=["posts-reordered", "album-items-reordered"],
)
def test_clone_verify_catches_ordering_drift(
    config_env, monkeypatch, run_json, src_msgs, dst_msgs, mapped
):
    report = _verify(monkeypatch, run_json, src_msgs, dst_msgs, mapped=mapped, code=2)
    assert report["ok"] is False
    assert [m["field"] for m in report["mismatches"]] == ["order"]


def test_clone_verify_catches_missing_caption_rest_and_missing_edit_target(
    config_env, monkeypatch, run_json
):
    src = [
        message(2, media=PHOTO, message="head\ntail"),
        message(3, message="edited"),
    ]
    dst = [
        message(20, chat=999, media=PHOTO, message="head"),
        message(30, chat=999, message="original"),
    ]
    report = _verify(
        monkeypatch,
        run_json,
        src,
        dst,
        mapped=((2, 20), (3, 30)),
        rests=((2, 21),),
        edits=((3, 31),),
        code=2,
    )
    assert report["ok"] is False
    assert {(m["source_id"], m["dest_id"], m["reason"]) for m in report["missing"]} == {
        (2, 21, "missing_caption_rest"),
        (3, 31, "missing_edit_reply"),
    }


def test_clone_verify_catches_bad_edit_reply_and_duplicate_mapping(
    config_env, monkeypatch, run_json
):
    src = [
        message(2, message="edited"),
        message(3, media=PHOTO, message="head\ntail"),
    ]
    dst = [
        message(20, chat=999, message="original"),
        message(21, chat=999, message="edited"),
        message(30, chat=999, media=PHOTO, message="head"),
    ]
    report = _verify(
        monkeypatch,
        run_json,
        src,
        dst,
        mapped=((2, 20), (3, 30)),
        rests=((3, 30),),
        edits=((2, 21),),
        code=2,
    )
    assert report["ok"] is False
    fields = {m["field"] for m in report["mismatches"]}
    assert {"reply_to", "text", "duplicate"}.issubset(fields)


def test_clone_verify_checks_discussion_leg_speaker_prefix_and_replies(
    config_env, monkeypatch, run_json
):
    clone_state = seed_comments_clone(cursor=2, discussion_cursor=12)
    clone_state.record_mapping(2, 20)
    clone_state.record_discussion_mapping(11, 110)
    clone_state.record_discussion_mapping(12, 120)
    state.save(clone_state)

    src_posts = [message(2, message="post")]
    dst_posts = [message(20, chat=999, message="post")]
    src_comments = [
        anchor(10, 2, source_channel_id=123, chat=55),
        message(11, chat=55, message="first"),
        message(
            12,
            chat=55,
            message="second",
            entities=[types.MessageEntityBold(offset=0, length=6)],
            reply_to=types.MessageReplyHeader(reply_to_msg_id=11),
        ),
    ]
    dst_comments = [
        anchor(100, 20, source_channel_id=999, chat=888),
        message(110, chat=888, message="Alice: \n\nfirst"),
        message(
            120,
            chat=888,
            message="Bob: \n\nsecond",
            entities=[types.MessageEntityBold(offset=7, length=6)],
            reply_to=types.MessageReplyHeader(reply_to_msg_id=110),
        ),
    ]
    make_session_fake(
        monkeypatch,
        VerifyCommentsClient(src_posts, dst_posts, src_comments, dst_comments),
    )

    report = run_json(["clone", "verify", "@source", "--json"], code=0)
    assert report["ok"] is True
    assert report["checked_posts"] == 1
    assert report["checked_comments"] == 2


def test_verify_video_cover_and_start_time(config_env, monkeypatch, run_json):
    def video(i, cover, seconds):
        media = types.MessageMediaDocument(
            document=types.DocumentEmpty(id=i),
            video_cover=types.PhotoEmpty(id=cover) if cover else None,
            video_timestamp=seconds,
        )
        return message(i, media=media, message="clip")

    src = [video(2, 1, 30)]
    _verify(monkeypatch, run_json, src, [video(20, 4, 30)], mapped=((2, 20),), code=0)
    report = _verify(
        monkeypatch, run_json, src, [video(20, None, 12)], mapped=((2, 20),), code=2
    )
    assert {item["field"] for item in report["mismatches"]} == {
        "video_cover",
        "video_timestamp",
    }


def test_broadcast_quote_can_have_an_author(config_env, monkeypatch, run_json):
    reply = types.MessageReplyHeader(
        reply_to_msg_id=7, reply_to_peer_id=types.PeerChannel(777), quote_text="quoted"
    )
    _verify(
        monkeypatch,
        run_json,
        [message(2, message="reply", reply_to=reply)],
        [message(20, message="Alice: \n\nПереслано от: Foreign\nquoted\n\nreply")],
    )


def _with_sender(msg, entity):
    msg._sender = entity
    return msg


def _real_photo(photo_id: int, w: int, h: int, *, size: int = 1000):
    return types.MessageMediaPhoto(
        photo=types.Photo(
            id=photo_id,
            access_hash=photo_id * 7,
            file_reference=b"ref",
            date=None,
            sizes=[types.PhotoSize(type="y", w=w, h=h, size=size)],
            dc_id=2,
        )
    )


def _real_doc(
    doc_id: int,
    *,
    mime_type: str = "application/pdf",
    size: int = 2048,
    attributes=(),
    thumbs=(),
    video: bool = False,
    round_msg: bool = False,
    voice: bool = False,
):
    return types.MessageMediaDocument(
        video=video or None,
        round=round_msg or None,
        voice=voice or None,
        document=fake_messages.document(
            id=doc_id,
            size=size,
            mime_type=mime_type,
            attributes=list(attributes),
            thumbs=list(thumbs),
        ),
    )


def _verify_comments(
    monkeypatch,
    run_json,
    src_posts,
    dst_posts,
    src_comments,
    dst_comments,
    *,
    post_map=((2, 20), (3, 30)),
    comment_map=((11, 110), (12, 120)),
    code=0,
):
    clone_state = seed_comments_clone(
        cursor=max(m.id for m in src_posts),
        discussion_cursor=max(m.id for m in src_comments),
    )
    for src_id, dst_id in post_map:
        clone_state.record_mapping(src_id, dst_id)
    for src_id, dst_id in comment_map:
        clone_state.record_discussion_mapping(src_id, dst_id)
    state.save(clone_state)
    make_session_fake(
        monkeypatch,
        VerifyCommentsClient(src_posts, dst_posts, src_comments, dst_comments),
    )
    return run_json(["clone", "verify", "@source", "--json"], code=code)


@pytest.mark.parametrize(
    ("dst_comment_reply", "expected_field"),
    [
        (None, "reply_to"),
        (types.MessageReplyHeader(reply_to_msg_id=200), "reply_to"),
        (types.MessageReplyHeader(reply_to_msg_id=110), "reply_to_top_id"),
        (
            types.MessageReplyHeader(reply_to_msg_id=110, reply_to_top_id=200),
            "reply_to_top_id",
        ),
    ],
    ids=[
        "dropped-thread-reply",
        "wrong-anchor-thread",
        "dropped-top-id-on-nested-reply",
        "wrong-top-id-on-nested-reply",
    ],
)
def test_clone_verify_audits_discussion_reply_tree_and_anchors(
    config_env, monkeypatch, run_json, dst_comment_reply, expected_field
):
    src_posts = [message(2, message="p1"), message(3, message="p2")]
    dst_posts = [
        message(20, chat=999, message="p1"),
        message(30, chat=999, message="p2"),
    ]
    src_comments = [
        anchor(10, 2, source_channel_id=123, chat=55),
        anchor(15, 3, source_channel_id=123, chat=55),
        message(
            11,
            chat=55,
            message="root comment",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
        ),
        message(
            12,
            chat=55,
            message="nested reply",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=11, reply_to_top_id=10),
        ),
    ]
    good_dst_comments = [
        anchor(100, 20, source_channel_id=999, chat=888),
        anchor(200, 30, source_channel_id=999, chat=888),
        message(
            110,
            chat=888,
            message="Alice: \n\nroot comment",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
        ),
        message(
            120,
            chat=888,
            message="Bob: \n\nnested reply",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=110, reply_to_top_id=100),
        ),
    ]
    clean = _verify_comments(
        monkeypatch, run_json, src_posts, dst_posts, src_comments, good_dst_comments
    )
    assert clean["ok"] is True

    broken_dst = list(good_dst_comments)
    if expected_field == "reply_to":
        broken_dst[2] = message(
            110,
            chat=888,
            message="Alice: \n\nroot comment",
            reply_to=dst_comment_reply,
        )
    else:
        broken_dst[3] = message(
            120,
            chat=888,
            message="Bob: \n\nnested reply",
            reply_to=dst_comment_reply,
        )
    report = _verify_comments(
        monkeypatch, run_json, src_posts, dst_posts, src_comments, broken_dst, code=2
    )
    assert expected_field in {m["field"] for m in report["mismatches"]}


def test_clone_verify_audits_cross_leg_and_forum_topic_replies(
    config_env, monkeypatch, run_json
):
    src_posts = [
        message(2, message="post"),
        message(
            3,
            message="post quoting comment",
            reply_to=types.MessageReplyHeader(
                reply_to_msg_id=11, reply_to_peer_id=types.PeerChannel(55)
            ),
        ),
    ]
    dst_posts_ok = [
        message(20, chat=999, message="post"),
        message(
            30,
            chat=999,
            message="post quoting comment",
            reply_to=types.MessageReplyHeader(
                reply_to_msg_id=110, reply_to_peer_id=types.PeerChannel(888)
            ),
        ),
    ]
    src_comments = [
        anchor(10, 2, source_channel_id=123, chat=55),
        message(
            11,
            chat=55,
            message="comment quoting post",
            reply_to=types.MessageReplyHeader(
                reply_to_msg_id=2, reply_to_peer_id=types.PeerChannel(123)
            ),
        ),
    ]
    dst_comments_ok = [
        anchor(100, 20, source_channel_id=999, chat=888),
        message(
            110,
            chat=888,
            message="Alice: \n\ncomment quoting post",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
        ),
    ]
    ok = _verify_comments(
        monkeypatch,
        run_json,
        src_posts,
        dst_posts_ok,
        src_comments,
        dst_comments_ok,
        comment_map=((11, 110),),
    )
    assert ok["ok"] is True

    bad = _verify_comments(
        monkeypatch,
        run_json,
        src_posts,
        [dst_posts_ok[0], message(30, chat=999, message="post quoting comment")],
        src_comments,
        [
            dst_comments_ok[0],
            message(110, chat=888, message="Alice: \n\ncomment quoting post"),
        ],
        comment_map=((11, 110),),
        code=2,
    )
    assert {m["leg"] for m in bad["mismatches"] if m["field"] == "reply_to"} == {
        "posts",
        "discussion",
    }

    forum_src = [
        message(
            2,
            message="in topic",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=5, forum_topic=True),
        )
    ]
    forum_ok = _verify(
        monkeypatch,
        run_json,
        forum_src,
        [
            message(
                20,
                chat=999,
                message="Alice: \n\nin topic",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=50, forum_topic=True),
            )
        ],
        kind="forum",
        topics=((5, 50),),
    )
    assert forum_ok["ok"] is True
    forum_bad = _verify(
        monkeypatch,
        run_json,
        forum_src,
        [
            message(
                20,
                chat=999,
                message="Alice: \n\nin topic",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=60, forum_topic=True),
            )
        ],
        kind="forum",
        topics=((5, 50),),
        code=2,
    )
    assert "topic" in {m["field"] for m in forum_bad["mismatches"]}


@pytest.mark.parametrize(
    ("src_msgs", "dst_msgs", "mapped", "code", "expected_field", "expected_deg"),
    [
        (
            [
                message(1, message="alpha beta gamma"),
                message(
                    2,
                    message="child",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=1,
                        quote_text="beta",
                        quote_entities=[types.MessageEntityBold(0, 4)],
                    ),
                ),
            ],
            [
                message(10, chat=999, message="alpha beta gamma"),
                message(
                    20,
                    chat=999,
                    message="child",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=10,
                        quote_text="wrong",
                        quote_entities=[types.MessageEntityBold(0, 5)],
                    ),
                ),
            ],
            ((1, 10), (2, 20)),
            2,
            "reply_quote",
            None,
        ),
        (
            [
                message(1, message="alpha beta gamma"),
                message(
                    2,
                    message="child",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=1,
                        quote_text="beta",
                        quote_entities=[types.MessageEntityBold(0, 4)],
                    ),
                ),
            ],
            [
                message(10, chat=999, message="alpha beta gamma"),
                message(
                    20,
                    chat=999,
                    message="child",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=10, quote_text="beta", quote_entities=[]
                    ),
                ),
            ],
            ((1, 10), (2, 20)),
            2,
            "reply_quote_entities",
            None,
        ),
        (
            [
                message(1, message="alpha edited"),
                message(
                    2,
                    message="child",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=1, quote_text="old fragment"
                    ),
                ),
            ],
            [
                message(10, chat=999, message="alpha edited"),
                message(
                    20,
                    chat=999,
                    message="child",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
                ),
            ],
            ((1, 10), (2, 20)),
            0,
            None,
            "stale_quote_dropped",
        ),
        (
            [
                message(
                    2,
                    message="reply",
                    reply_to=types.MessageReplyHeader(
                        reply_to_msg_id=50,
                        reply_to_peer_id=types.PeerChannel(777),
                        quote_text="quoted text",
                    ),
                )
            ],
            [message(20, chat=999, message="reply")],
            ((2, 20),),
            2,
            "reply_to",
            None,
        ),
        (
            [message(2, message="standalone")],
            [
                message(
                    20,
                    chat=999,
                    message="standalone",
                    reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
                )
            ],
            ((2, 20),),
            2,
            "reply_to",
            None,
        ),
    ],
    ids=[
        "changed-quote-text",
        "dropped-quote-entity",
        "stale-quote-dropped-degradation",
        "dropped-foreign-quote-silently",
        "spurious-reply-on-standalone",
    ],
)
def test_clone_verify_audits_reply_quotes_foreign_and_spurious_replies(
    config_env,
    monkeypatch,
    run_json,
    src_msgs,
    dst_msgs,
    mapped,
    code,
    expected_field,
    expected_deg,
):
    report = _verify(
        monkeypatch, run_json, src_msgs, dst_msgs, mapped=mapped, code=code
    )
    if expected_field is not None:
        assert expected_field in {m["field"] for m in report["mismatches"]}
    if expected_deg is not None:
        assert expected_deg in [d["reason"] for d in report["expected_degradations"]]


@pytest.mark.parametrize(
    ("src_msg", "dst_msg", "kind"),
    [
        (
            message(
                2,
                message="body",
                fwd_from=types.MessageFwdHeader(date=None, from_name="Orig"),
            ),
            message(20, chat=999, message="body"),
            "broadcast",
        ),
        (
            message(
                2,
                message="body",
                fwd_from=types.MessageFwdHeader(date=None, from_name="Orig"),
            ),
            message(20, chat=999, message="Переслано от Wrong\n\nbody"),
            "broadcast",
        ),
        (
            message(
                2,
                message="body",
                fwd_from=types.MessageFwdHeader(
                    date=None, from_id=types.PeerChannel(555)
                ),
            ),
            message(
                20,
                chat=999,
                message="body",
                fwd_from=types.MessageFwdHeader(
                    date=None, from_id=types.PeerChannel(666)
                ),
            ),
            "broadcast",
        ),
        (
            message(2, message="body"),
            message(
                20,
                chat=999,
                message="body",
                fwd_from=types.MessageFwdHeader(
                    date=None, from_id=types.PeerChannel(123)
                ),
            ),
            "broadcast",
        ),
        (
            message(2, message="hi"),
            message(20, chat=999, message="hi"),
            "megagroup",
        ),
        (
            _with_sender(
                message(2, message="hi", from_id=types.PeerUser(7)),
                types.User(id=7, first_name="Alice", username="alice"),
            ),
            message(20, chat=999, message="Bob: \n\nhi"),
            "megagroup",
        ),
        (
            _with_sender(
                message(2, message="hi", from_id=types.PeerUser(7)),
                types.User(id=7, first_name="Alice"),
            ),
            message(
                20,
                chat=999,
                message="Alice: \n\nhi",
                entities=[
                    types.MessageEntityMentionName(offset=0, length=5, user_id=99)
                ],
            ),
            "megagroup",
        ),
        (
            message(2, message="hi", from_id=types.PeerUser(7)),
            message(
                20,
                chat=999,
                message="hi",
                fwd_from=types.MessageFwdHeader(date=None, from_id=types.PeerUser(8)),
            ),
            "megagroup",
        ),
    ],
    ids=[
        "missing-forward-attribution",
        "wrong-forward-author-name",
        "wrong-native-fwd-from-peer",
        "spurious-fwd-from-on-broadcast",
        "missing-speaker-on-megagroup",
        "wrong-speaker-name-from-sender",
        "wrong-prefix-mention-user-id",
        "wrong-native-speaker-fwd-from",
    ],
)
def test_clone_verify_catches_attribution_drift(
    config_env, monkeypatch, run_json, src_msg, dst_msg, kind
):
    report = _verify(monkeypatch, run_json, [src_msg], [dst_msg], kind=kind, code=2)
    assert "attribution" in {m["field"] for m in report["mismatches"]}


@pytest.mark.parametrize(
    ("src_markup", "dst_markup", "code", "expected_deg"),
    [
        (
            _inline_keyboard(),
            types.ReplyInlineMarkup(rows=[_inline_keyboard().rows[0]]),
            0,
            "bot_buttons_dropped(1)",
        ),
        (
            _inline_keyboard(),
            None,
            0,
            "bot_buttons_dropped(2)",
        ),
        (
            _inline_keyboard(),
            types.ReplyInlineMarkup(
                rows=[
                    types.KeyboardInlineButtonRow(
                        buttons=[
                            types.KeyboardInlineButton(
                                text="Open",
                                type=types.InlineButtonTypeUrl(url="https://evil.test"),
                            )
                        ]
                    )
                ]
            ),
            2,
            None,
        ),
        (
            types.ReplyInlineMarkup(
                rows=[
                    types.KeyboardInlineButtonRow(
                        buttons=[
                            types.KeyboardInlineButton(
                                text="Copy",
                                type=types.InlineButtonTypeCopy(copy_text="SECRET-1"),
                            )
                        ]
                    )
                ]
            ),
            types.ReplyInlineMarkup(
                rows=[
                    types.KeyboardInlineButtonRow(
                        buttons=[
                            types.KeyboardInlineButton(
                                text="Copy",
                                type=types.InlineButtonTypeCopy(copy_text="SECRET-2"),
                            )
                        ]
                    )
                ]
            ),
            2,
            None,
        ),
        (
            types.ReplyInlineMarkup(
                rows=[
                    types.KeyboardInlineButtonRow(
                        buttons=[
                            types.KeyboardInlineButton(
                                text="A",
                                type=types.InlineButtonTypeUrl(url="https://a.test"),
                            ),
                            types.KeyboardInlineButton(
                                text="B",
                                type=types.InlineButtonTypeUrl(url="https://b.test"),
                            ),
                        ]
                    )
                ]
            ),
            types.ReplyInlineMarkup(
                rows=[
                    types.KeyboardInlineButtonRow(
                        buttons=[
                            types.KeyboardInlineButton(
                                text="A",
                                type=types.InlineButtonTypeUrl(url="https://a.test"),
                            )
                        ]
                    )
                ]
            ),
            2,
            None,
        ),
        (
            None,
            types.ReplyInlineMarkup(rows=[_inline_keyboard().rows[0]]),
            2,
            None,
        ),
    ],
    ids=[
        "forward-kept-url-dropped-callback",
        "reupload-dropped-all-buttons",
        "mutated-button-url",
        "mutated-copy-text",
        "dropped-one-of-two-url-buttons",
        "spurious-buttons",
    ],
)
def test_clone_verify_audits_buttons_and_payloads(
    config_env, monkeypatch, run_json, src_markup, dst_markup, code, expected_deg
):
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="post", reply_markup=src_markup)],
        [message(20, chat=999, message="post", reply_markup=dst_markup)],
        code=code,
    )
    if code == 2:
        assert "reply_markup" in {m["field"] for m in report["mismatches"]}
    else:
        assert [d["reason"] for d in report["expected_degradations"]] == [expected_deg]


def test_clone_verify_catches_monotonic_album_swap_and_extra_member(
    config_env, monkeypatch, run_json
):
    src_swap = [
        message(2, media=_real_photo(1, 800, 600), grouped_id=100, message=""),
        message(3, media=_real_photo(2, 1920, 1080), grouped_id=100, message=""),
    ]
    dst_swap = [
        message(
            20, chat=999, media=_real_photo(11, 1920, 1080), grouped_id=500, message=""
        ),
        message(
            21, chat=999, media=_real_photo(12, 800, 600), grouped_id=500, message=""
        ),
    ]
    swapped = _verify(
        monkeypatch,
        run_json,
        src_swap,
        dst_swap,
        mapped=((2, 20), (3, 21)),
        code=2,
    )
    album_reasons = [
        m["reason"] for m in swapped["mismatches"] if m["field"] == "album"
    ]
    assert "item_order_mismatch" in album_reasons

    dst_extra = [
        message(
            20, chat=999, media=_real_photo(11, 800, 600), grouped_id=500, message=""
        ),
        message(
            21, chat=999, media=_real_photo(12, 1920, 1080), grouped_id=500, message=""
        ),
        message(
            22, chat=999, media=_real_photo(13, 640, 480), grouped_id=500, message=""
        ),
    ]
    extra = _verify(
        monkeypatch,
        run_json,
        src_swap,
        dst_extra,
        mapped=((2, 20), (3, 21)),
        code=2,
    )
    assert "extra_album_members" in [
        m["reason"] for m in extra["mismatches"] if m["field"] == "album"
    ]


@pytest.mark.parametrize(
    ("src_media", "dst_media", "code", "expected_field", "expected_deg"),
    [
        (_real_photo(1, 1280, 720), _real_photo(2, 640, 480), 2, "media_content", None),
        (_real_photo(1, 1280, 720), PHOTO, 2, "media_content", None),
        (
            _real_doc(1, mime_type="application/pdf", size=500),
            _real_doc(2, mime_type="video/mp4", size=500),
            2,
            "document_mime_type",
            None,
        ),
        (
            _real_doc(1, mime_type="application/pdf", size=500),
            _real_doc(2, mime_type="application/pdf", size=999),
            2,
            "document_size",
            None,
        ),
        (
            _real_doc(1, attributes=[types.DocumentAttributeFilename("a.pdf")]),
            _real_doc(2, attributes=[types.DocumentAttributeFilename("b.pdf")]),
            2,
            "document_attributes",
            None,
        ),
        (
            _real_doc(
                1,
                mime_type="audio/ogg",
                voice=True,
                attributes=[types.DocumentAttributeAudio(duration=12, voice=True)],
            ),
            _real_doc(
                2,
                mime_type="audio/ogg",
                voice=False,
                attributes=[types.DocumentAttributeAudio(duration=12, voice=False)],
            ),
            2,
            "document_attributes",
            None,
        ),
        (
            _real_doc(
                1,
                mime_type="video/mp4",
                video=True,
                thumbs=[types.PhotoSize(type="m", w=160, h=90, size=100)],
                attributes=[types.DocumentAttributeVideo(duration=10.0, w=1280, h=720)],
            ),
            _real_doc(
                2,
                mime_type="video/mp4",
                video=True,
                thumbs=[],
                attributes=[types.DocumentAttributeVideo(duration=10.0, w=1280, h=720)],
            ),
            2,
            "document_thumb",
            None,
        ),
        (
            _real_doc(
                1,
                mime_type="video/mp4",
                video=True,
                attributes=[
                    types.DocumentAttributeFilename("clip.mp4"),
                    types.DocumentAttributeVideo(duration=10.2, w=1280, h=720),
                ],
            ),
            _real_doc(
                2,
                mime_type="video/mp4",
                video=True,
                attributes=[
                    types.DocumentAttributeVideo(
                        duration=10.0,
                        w=1280,
                        h=720,
                        supports_streaming=True,
                        preload_prefix_size=4096,
                    ),
                    types.DocumentAttributeFilename("clip.mp4"),
                ],
            ),
            0,
            None,
            None,
        ),
        (
            types.MessageMediaGeo(
                geo=types.GeoPoint(long=37.6173, lat=55.7558, access_hash=1)
            ),
            types.MessageMediaGeo(
                geo=types.GeoPoint(long=37.6173, lat=55.7558, access_hash=999)
            ),
            0,
            None,
            None,
        ),
        (
            types.MessageMediaGeo(
                geo=types.GeoPoint(long=37.6173, lat=55.7558, access_hash=1)
            ),
            types.MessageMediaGeo(geo=types.GeoPoint(long=0.0, lat=0.0, access_hash=2)),
            2,
            "media_content",
            None,
        ),
        (
            types.MessageMediaGeoLive(
                geo=types.GeoPoint(long=37.6173, lat=55.7558, access_hash=1), period=60
            ),
            types.MessageMediaGeo(
                geo=types.GeoPoint(long=37.6173, lat=55.7558, access_hash=2)
            ),
            0,
            None,
            "geo_live_downgraded",
        ),
        (
            types.MessageMediaVenue(
                geo=types.GeoPoint(long=37.6, lat=55.7, access_hash=1),
                title="Cafe",
                address="Main St",
                provider="fsq",
                venue_id="1",
                venue_type="food",
            ),
            types.MessageMediaVenue(
                geo=types.GeoPoint(long=37.6, lat=55.7, access_hash=2),
                title="Other",
                address="Main St",
                provider="fsq",
                venue_id="1",
                venue_type="food",
            ),
            2,
            "media_content",
            None,
        ),
        (
            types.MessageMediaContact(
                phone_number="+1 555-0001",
                first_name="Ada",
                last_name="L",
                vcard="",
                user_id=1,
            ),
            types.MessageMediaContact(
                phone_number="15550001",
                first_name="Ada",
                last_name="L",
                vcard="",
                user_id=99,
            ),
            0,
            None,
            None,
        ),
        (
            types.MessageMediaContact(
                phone_number="+15550001",
                first_name="Ada",
                last_name="L",
                vcard="",
                user_id=1,
            ),
            types.MessageMediaContact(
                phone_number="+15559999",
                first_name="Ada",
                last_name="L",
                vcard="",
                user_id=2,
            ),
            2,
            "media_content",
            None,
        ),
        (
            types.MessageMediaDice(value=5, emoticon="\U0001f3b2"),
            types.MessageMediaDice(value=5, emoticon="\U0001f3af"),
            2,
            "media_content",
            None,
        ),
        (
            types.MessageMediaDice(value=5, emoticon="\U0001f3b2"),
            types.MessageMediaDice(value=2, emoticon="\U0001f3b2"),
            0,
            None,
            "dice_value_rerolled",
        ),
        (
            poll_media(total_voters=10),
            poll_media(total_voters=99),
            0,
            None,
            "poll_results_changed",
        ),
    ],
    ids=[
        "photo-dimensions-changed",
        "photo-downgraded-to-empty",
        "doc-mime-changed",
        "doc-size-changed",
        "doc-filename-changed",
        "voice-flag-lost",
        "doc-thumb-lost",
        "doc-reupload-reordered-server-attrs-ok",
        "geo-reupload-different-access-hash-ok",
        "geo-coords-changed",
        "geo-live-downgraded",
        "venue-title-changed",
        "contact-normalized-phone-and-userid-ok",
        "contact-phone-changed",
        "dice-emoticon-changed",
        "dice-value-rerolled",
        "native-poll-content-changed",
    ],
)
def test_clone_verify_audits_visible_media_identity_and_content(
    config_env,
    monkeypatch,
    run_json,
    src_media,
    dst_media,
    code,
    expected_field,
    expected_deg,
):
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, media=src_media, message="cap")],
        [message(20, chat=999, media=dst_media, message="cap")],
        code=code,
    )
    if expected_field is not None:
        assert expected_field in {m["field"] for m in report["mismatches"]}
    if expected_deg is not None:
        assert expected_deg in [d["reason"] for d in report["expected_degradations"]]


def test_clone_verify_checks_pinned_effect_and_reports_unchecked_fields_and_coverage(
    config_env, monkeypatch, run_json
):
    pin_lost = _verify(
        monkeypatch,
        run_json,
        [message(2, message="hi", pinned=True)],
        [message(20, chat=999, message="hi", pinned=False)],
        code=2,
    )
    assert "pinned" in {m["field"] for m in pin_lost["mismatches"]}

    effect_wrong = _verify(
        monkeypatch,
        run_json,
        [message(2, message="hi", effect=555)],
        [message(20, chat=999, message="hi", effect=999)],
        code=2,
    )
    assert "effect" in {m["field"] for m in effect_wrong["mismatches"]}

    src_rich_meta = message(
        2,
        media=_real_photo(1, 800, 600),
        message="hi",
        effect=555,
        silent=True,
        post_author="Editor",
        via_bot_id=77,
        reactions=types.MessageReactions(
            results=[
                types.ReactionCount(
                    reaction=types.ReactionEmoji(emoticon="\U0001f44d"), count=3
                )
            ]
        ),
    )
    dst_clean = message(20, chat=999, media=_real_photo(2, 800, 600), message="hi")
    report = _verify(monkeypatch, run_json, [src_rich_meta], [dst_clean], code=2)
    assert "effect_dropped" in [d["reason"] for d in report["expected_degradations"]]
    unchecked = report["metadata"]["unchecked_fields"]
    assert "silent" in {m["field"] for m in report["mismatches"]}
    assert unchecked["post_author"] == 1
    assert unchecked["via_bot_id"] == 1
    assert unchecked["reactions"] == 1
    assert unchecked["media_bytes"] == 1
    coverage = report["metadata"]["coverage"]
    assert coverage["complete_history"] is True
    assert coverage["media_bytes_hashed"] is False
    assert "reply_markup" in coverage["verified_message_fields"]


def test_verify_message_field_audit_covers_all_telethon_message_fields():
    all_fields = {
        name
        for name in inspect.signature(types.Message.__init__).parameters
        if name != "self"
    }
    assert set(verify.MESSAGE_FIELD_AUDIT) == all_fields
    assert set(verify.MESSAGE_FIELD_AUDIT.values()) == {
        "verified",
        "expected_diff",
        "unchecked",
    }


def test_clone_verify_native_foreign_quote_orphan_thread_and_unknown_field(
    config_env, monkeypatch, run_json
):
    foreign_reply = types.MessageReplyHeader(
        reply_to_msg_id=50,
        reply_to_peer_id=types.PeerChannel(777),
        quote_text="quoted",
    )
    ok_native = _verify(
        monkeypatch,
        run_json,
        [message(2, message="reply", reply_to=foreign_reply)],
        [message(20, chat=999, message="reply", reply_to=foreign_reply)],
        code=0,
    )
    assert ok_native["ok"] is True

    bad_native = _verify(
        monkeypatch,
        run_json,
        [message(2, message="reply", reply_to=foreign_reply)],
        [
            message(
                20,
                chat=999,
                message="reply",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=50,
                    reply_to_peer_id=types.PeerChannel(888),
                    quote_text="quoted",
                ),
            )
        ],
        code=2,
    )
    assert "reply_to" in {m["field"] for m in bad_native["mismatches"]}

    src_posts = [message(2, message="post")]
    dst_posts = [message(20, chat=999, message="post")]
    src_comments = [
        anchor(10, 2, source_channel_id=123, chat=55),
        message(
            12,
            chat=55,
            message="orphan reply",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=9, reply_to_top_id=10),
        ),
    ]
    dst_comments_ok = [
        anchor(100, 20, source_channel_id=999, chat=888),
        message(
            120,
            chat=888,
            message="Bob: \n\norphan reply",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
        ),
    ]
    orphan_ok = _verify_comments(
        monkeypatch,
        run_json,
        src_posts,
        dst_posts,
        src_comments,
        dst_comments_ok,
        post_map=((2, 20),),
        comment_map=((12, 120),),
        code=0,
    )
    assert "reply_parent_unavailable" in [
        d["reason"] for d in orphan_ok["expected_degradations"]
    ]

    orphan_bad = _verify_comments(
        monkeypatch,
        run_json,
        src_posts,
        dst_posts,
        src_comments,
        [
            anchor(100, 20, source_channel_id=999, chat=888),
            message(120, chat=888, message="Bob: \n\norphan reply"),
        ],
        post_map=((2, 20),),
        comment_map=((12, 120),),
        code=2,
    )
    assert "reply_to" in {m["field"] for m in orphan_bad["mismatches"]}

    class FutureMessage(types.Message):
        def to_dict(self):
            data = super().to_dict()
            data["future_tl_field"] = "v234"
            return data

    future_src = FutureMessage(
        id=2, peer_id=types.PeerChannel(123), date=None, message="hi"
    )
    future_report = _verify(
        monkeypatch,
        run_json,
        [future_src],
        [message(20, chat=999, message="hi")],
        code=0,
    )
    assert future_report["metadata"]["unchecked_fields"]["future_tl_field"] == 1


@pytest.mark.parametrize("lost", [True, False])
def test_quote_style_in_unreachable_parent(config_env, monkeypatch, run_json, lost):
    head = "Переслано от: Foreign\n"
    offset = len(head.encode("utf-16-le")) // 2
    header = types.MessageReplyHeader(
        reply_to_msg_id=5,
        reply_to_peer_id=types.PeerChannel(777),
        quote_text="😀 fine",
        quote_entities=[types.MessageEntityBold(3, 4)],
    )
    entities = [types.MessageEntityBlockquote(offset, 7)]
    if not lost:
        entities.append(types.MessageEntityBold(offset + 3, 4))
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="reply", reply_to=header)],
        [message(20, chat=999, message=head + "😀 fine\n\nreply", entities=entities)],
        code=2 if lost else 0,
    )
    assert (
        any(m["field"] == "reply_quote_entities" for m in report["mismatches"]) == lost
    )


def test_story_reply_reports_exact_unmapped_target(config_env, monkeypatch, run_json):
    header = types.MessageReplyStoryHeader(peer=types.PeerChannel(123), story_id=97)
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="reply", reply_to=header)],
        [message(20, chat=999, message="reply")],
        code=0,
    )
    [loss] = report["expected_degradations"]
    assert loss["story_id"] == 97
    assert loss["story_peer"] == ["channel", 123]


@pytest.mark.parametrize("kind", ["widget", "poll", "invoice", "story"])
def test_structured_media_hidden_damage(config_env, monkeypatch, run_json, kind):
    def card(changed):
        if kind == "widget":
            return types.MessageMediaWidget(
                100, 120, b"corrupted-secret" if changed else b"original-secret"
            )
        if kind == "invoice":
            return types.MessageMediaInvoice(
                "item", "desc", "USD", 100, "other" if changed else "start"
            )
        if kind == "story":
            return types.MessageMediaStory(
                types.PeerChannel(123), 1, via_mention=changed
            )
        text = types.TextWithEntities(
            "question", [types.MessageEntityBold(0, 2)] if changed else []
        )
        return types.MessageMediaPoll(types.Poll(1, text, [], 1), types.PollResults())

    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="", media=card(False))],
        [message(20, chat=999, message="", media=card(True))],
        code=2,
    )
    assert any(row["field"] == "media_content" for row in report["mismatches"])
    assert "secret" not in str(report)


def test_present_unchecked_fields_do_not_count_as_verified(
    config_env, monkeypatch, run_json
):
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="ok", via_bot_id=23)],
        [message(20, chat=999, message="ok", via_bot_id=23)],
        code=0,
    )
    assert report["metadata"]["unchecked_fields"]["via_bot_id"] == 1


def test_coverage_denominator_accounts_for_undelivered_items(
    config_env, monkeypatch, run_json
):
    report = _verify(
        monkeypatch,
        run_json,
        [
            message(1, message="good"),
            message(2, message="bad"),
            message(3, message="lost"),
            message(4, message="pending"),
        ],
        [
            message(10, chat=999, message="good"),
            message(20, chat=999, message="changed"),
        ],
        mapped=((1, 10), (2, 20)),
        cursor=3,
        code=2,
    )
    leg = report["metadata"]["coverage"]["histories"]["posts"]
    assert leg["source_items"] == 4 and leg["paired"] == 2
    assert leg["unpaired"] == 1 and leg["pending"] == 1
    assert leg["paired_with_mismatches"] == 1
    assert report["metadata"]["coverage"]["rendering_checked"] is False


@pytest.mark.parametrize("channel,post,code", [(123, 2, 0), (123, 9, 2), (124, 2, 2)])
def test_widget_forward_requires_correct_origin(
    config_env, monkeypatch, run_json, channel, post, code
):
    media = types.MessageMediaWidget(100, 100, b"data")
    origin = types.MessageFwdHeader(
        date=None, from_id=types.PeerChannel(channel), channel_post=post
    )
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, media=media, message="")],
        [message(20, chat=999, media=media, message="", fwd_from=origin)],
        code=code,
    )
    if not code:
        assert any(
            r["reason"] == "widget_attribution_retained"
            for r in report["expected_degradations"]
        )


@pytest.mark.parametrize("change", ["server", "votes", "answer", "correct", "solution"])
def test_forwarded_poll_identity(config_env, monkeypatch, run_json, change):
    copy = poll_media()
    copy.poll.id = 101
    copy.poll.hash = 42
    copy.poll.creator = types.PeerUser(14)
    if change == "votes":
        copy.results.results[0].voters += 1
        copy.results.total_voters += 1
    if change == "answer":
        copy.poll.answers[0].text.text = "different"
    if change == "correct":
        copy.results.results[0].correct = True
    if change == "solution":
        copy.results.solution = "different"
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="", media=poll_media())],
        [message(20, chat=999, message="", media=copy)],
        code=0 if change in ("server", "votes") else 2,
    )
    if change == "votes":
        assert "poll_results_changed" in [
            d["reason"] for d in report["expected_degradations"]
        ]
    if change in ("answer", "correct", "solution"):
        assert "media_content" in {m["field"] for m in report["mismatches"]}


def test_quote_moved_to_identical_second_occurrence(config_env, monkeypatch, run_json):
    def pair(parent, child, chat, offset):
        return [
            message(parent, chat=chat, message="🙂 beta beta"),
            message(
                child,
                chat=chat,
                message="child",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=parent, quote_text="beta", quote_offset=offset
                ),
            ),
        ]

    report = _verify(
        monkeypatch,
        run_json,
        pair(1, 2, 123, 3),
        pair(10, 20, 999, 8),
        mapped=((1, 10), (2, 20)),
        code=2,
    )
    assert "reply_quote_offset" in {m["field"] for m in report["mismatches"]}


@pytest.mark.parametrize("case", ["reply_from", "reply_media", "fallback", "handles"])
def test_foreign_reply_embedded_preview(config_env, monkeypatch, run_json, case):
    def header():
        return types.MessageReplyHeader(
            reply_to_msg_id=7,
            reply_to_peer_id=types.PeerChannel(777),
            quote_text="quoted",
            reply_from=types.MessageFwdHeader(date=None, from_name="Foreign"),
            reply_media=_real_photo(4, 320, 240),
        )

    copied = header()
    body = "reply"
    if case == "fallback":
        copied = None
        body = "Alice: \n\nПереслано от: Foreign\nquoted\n\nreply"
    elif case == "reply_media":
        copied.reply_media = _real_photo(5, 320, 240)
    elif case == "reply_from":
        copied.reply_from.from_name = "Another"
    else:
        copied.reply_media.photo.file_reference = b"new"
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="reply", reply_to=header())],
        [message(20, message=body, reply_to=copied)],
        code=2 if case.startswith("reply_") else 0,
    )
    if case == "fallback":
        assert {"reply_media_dropped", "reply_from_dropped"} <= {
            d["reason"] for d in report["expected_degradations"]
        }
    elif case.startswith("reply_"):
        assert case in {m["field"] for m in report["mismatches"]}


@pytest.mark.parametrize("case", ["same", "missing", "extra", "shifted"])
def test_ton_entity_span(config_env, monkeypatch, run_json, case):
    body = "🙂 " + ("A" * 48)

    def span(offset=3):
        return [types.MessageEntityTonAddress(offset, 48)]

    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message=body, entities=[] if case == "extra" else span())],
        [
            message(
                20,
                message=body,
                entities=[]
                if case == "missing"
                else span(2 if case == "shifted" else 3),
            )
        ],
        code=0 if case == "same" else 2,
    )
    assert bool(report["mismatches"]) == (case != "same")


@pytest.mark.parametrize("case", ["story", "peer", "media"])
def test_verify_embedded_reply_target(config_env, monkeypatch, run_json, case):
    def header(parent, changed):
        if case == "media":
            return types.MessageReplyHeader(
                reply_to_msg_id=parent,
                reply_media=_real_photo(123 + int(changed), 640, 480),
            )
        return types.MessageReplyStoryHeader(
            peer=types.PeerUser(8 + int(changed and case == "peer")),
            story_id=9 + int(changed and case == "story"),
        )

    report = _verify(
        monkeypatch,
        run_json,
        [
            message(1, message="parent"),
            message(2, message="child", reply_to=header(1, False)),
        ],
        [
            message(10, message="parent"),
            message(20, message="child", reply_to=header(10, True)),
        ],
        mapped=((1, 10), (2, 20)),
        code=2,
    )
    [issue] = report["mismatches"]
    if case == "media":
        assert issue["field"] == "reply_media"
    else:
        assert (
            issue["source"]["story_id"] == 9 and issue["source"] != issue["destination"]
        )


def test_verify_detached_quote_requires_preserved_excerpt(
    config_env, monkeypatch, run_json
):
    reply = types.MessageReplyHeader(
        reply_from=types.MessageFwdHeader(date=None, from_name="Original"),
        quote_text="excerpt",
    )
    src = [message(2, message="body", reply_to=reply)]
    report = _verify(
        monkeypatch,
        run_json,
        src,
        [message(20, message="Alice: \n\nПереслано от: Original\nexcerpt\n\nbody")],
    )
    assert "foreign_quote_fallback" in {
        d["reason"] for d in report["expected_degradations"]
    }
    _verify(monkeypatch, run_json, src, [message(20, message="body")], code=2)
    wrong = _verify(
        monkeypatch,
        run_json,
        src,
        [message(20, message="Alice: \n\nПереслано от: Other\nexcerpt\n\nbody")],
        code=2,
    )
    assert "reply_from" in {d["field"] for d in wrong["mismatches"]}


@pytest.mark.parametrize("case", ["valid", "wrong", "short", "mention"])
def test_verify_story_author_retry(config_env, monkeypatch, run_json, case):
    from tests.test_clone_interactive_forward import _interactive_media

    left, right = _interactive_media("story"), _interactive_media("story")
    if case == "short":
        right.story = None
    if case == "mention":
        right.via_mention = True
    hdr = types.MessageFwdHeader(
        date=None,
        from_id=types.PeerChannel(123),
        channel_post=7 if case == "wrong" else 2,
    )
    report = _verify(
        monkeypatch,
        run_json,
        [message(2, message="", media=left)],
        [message(20, chat=999, message="", media=right, fwd_from=hdr)],
        code=2 if case in {"wrong", "mention"} else 0,
    )
    if case == "wrong":
        assert "attribution" in {m["field"] for m in report["mismatches"]}
    else:
        reasons = {row["reason"] for row in report["expected_degradations"]}
        assert "story_attribution_retained" in reasons
        assert ("story_details_unchecked" in reasons) == (case == "short")
