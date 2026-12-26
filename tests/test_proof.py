import inspect
from collections import Counter
from datetime import UTC, datetime
from itertools import product

import pytest
from telethon.tl import types as t

from telex import proof

NOW = datetime(2026, 12, 22, tzinfo=UTC)
FIELDS = [
    n for c in (t.Message, t.MessageService)
    for n in inspect.signature(c.__init__).parameters if n not in ("self", "args", "kwargs")
]  # fmt: skip


def photo(id):
    return t.MessageMediaPhoto(photo=t.Photo(
        id=id, access_hash=id, file_reference=b"r", date=NOW, dc_id=2,
        sizes=[t.PhotoSize("y", 800, 600, 1000)]))


def post(id, text="", peer=1, **extra):
    return t.Message(id=id, peer_id=t.PeerChannel(peer), date=NOW, message=text, **extra)


def world():
    bold = lambda: [t.MessageEntityBold(0, 3)]
    reply = lambda to: t.MessageReplyHeader(reply_to_msg_id=to, quote=True, quote_text="при")
    source = {
        1: t.MessageService(id=1, peer_id=t.PeerChannel(1), date=NOW,
                            action=t.MessageActionChannelCreate("x")),
        2: post(2, "привет", entities=bold(), views=900), 3: None,
        4: post(4, "ответ", reply_to=reply(2)),
        5: post(5, "альбом", media=photo(50), grouped_id=7),
        6: post(6, media=photo(60), grouped_id=7),
    }  # fmt: skip
    copy = {
        1: t.MessageService(id=1, peer_id=t.PeerChannel(2), date=NOW,
                            action=t.MessageActionChannelCreate("y")),
        2: post(2, "привет", peer=2, entities=bold()), 3: post(3, "ответ", peer=2, reply_to=reply(2)),
        4: post(4, "альбом", peer=2, media=photo(50), grouped_id=8),
        5: post(5, peer=2, media=photo(60), grouped_id=8),
    }  # fmt: skip
    return source, copy, {2: 2, 4: 3, 5: 4, 6: 5}


def run(source, copy, pairs, **extra):
    return proof.audit(source, copy, pairs, top=6, reasons={1: "service"}, **extra)


def test_a_faithful_copy_passes_and_every_id_has_one_outcome():
    report = run(*world())
    assert report.ok, report
    assert report.outcomes == {1: "left out: service", 2: "copied", 3: "absent in source",
                               4: "copied", 5: "copied", 6: "copied"}
    assert report.impossible["views"] == 1


IMPOSSIBLE = ["date", "edit_date", "edit_hide", "factcheck", "forwards", "from_boosts_applied", "from_rank", "from_scheduled", "guestchat_via_from", "id", "legacy", "media_unread", "mentioned", "noforwards", "offline", "out", "paid_message_stars", "paid_suggested_post_stars", "paid_suggested_post_ton", "peer_id", "post", "quick_reply_shortcut_id", "reactions", "reactions_are_possible", "replies", "report_delivery_until_date", "restriction_reason", "saved_peer_id", "schedule_repeat_period", "suggested_post", "summary_from_language", "ttl_period", "via_business_bot_id", "video_processing_pending", "views"]


COMPARED = {"action", "effect", "entities", "from_id", "fwd_from", "grouped_id", "invert_media", "media", "message", "pinned", "post_author", "reply_markup", "reply_to", "rich_message", "silent", "via_bot_id"}


def test_every_telegram_field_has_a_rule():
    assert set(FIELDS) - proof.IMPOSSIBLE <= COMPARED


def test_what_is_called_impossible_is_written_down():
    assert sorted(proof.IMPOSSIBLE) == IMPOSSIBLE


VALUES = {
    "message": "другой", "entities": [t.MessageEntityItalic(0, 2)], "media": photo(99), "grouped_id": None,
    "reply_to": t.MessageReplyHeader(reply_to_msg_id=1), "from_id": t.PeerUser(5),
    "fwd_from": t.MessageFwdHeader(date=NOW, from_name="x"), "post_author": "x",
    "reply_markup": t.ReplyKeyboardHide(), "via_bot_id": 5, "effect": 5,
    "action": t.MessageActionPinMessage(), "rich_message": "x",
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(set(FIELDS) - proof.IMPOSSIBLE) + ["from_the_future"])
def test_damage_to_any_field_is_seen(name, monkeypatch):
    source, copy, pairs = world()
    setattr(copy[4], name, VALUES.get(name, True))
    whole = type(copy[4]).to_dict
    monkeypatch.setattr(type(copy[4]), "to_dict", lambda m: whole(m) | {name: 1})
    assert not run(source, copy, pairs).ok


@pytest.mark.parametrize("harm", [
    lambda s, c, p: p.pop(4), lambda s, c, p: s.pop(3),
    lambda s, c, p: p.update({4: 2}), lambda s, c, p: c.update({9: post(9, "дубль")}),
    lambda s, c, p: c[5].media.photo.sizes.clear(), lambda s, c, p: setattr(c[5], "grouped_id", 9),
    lambda s, c, p: setattr(c[3].reply_to, "quote_text", "x"),
    lambda s, c, p: setattr(c[3].reply_to, "reply_to_msg_id", 4),
    lambda s, c, p: p.update({5: 5, 6: 4}),
    lambda s, c, p: setattr(c[2].entities[0], "length", 2),
])  # fmt: skip
def test_damage_to_the_structure_is_seen(harm):
    parts = world()
    harm(*parts)
    assert not run(*parts).ok


def test_uploaded_again_needs_equal_bytes():
    source, copy, pairs = world()
    copy[4].media.photo.id = 51
    report = run(source, copy, pairs)
    assert not report.ok and report.rehash == {5}


@pytest.mark.parametrize(("copy", "outcome"), [
    ({2: post(2, "saved", peer=2)}, "deleted, copy kept"),
    ({2: None}, "deleted, copy missing"),
    ({}, "deleted, copy unverified"),
    ({2: t.MessageEmpty(2, None)}, "deleted, copy unverified"),
    ({2: t.MessageService(2, t.PeerChannel(2), action=t.MessageActionPinMessage())}, "deleted, copy unverified"),
    ({2: post(3, peer=2)}, "deleted, copy unverified"),
])
def test_deleted_source_needs_evidence_at_the_mapped_id(copy, outcome):
    report = proof.audit({1: None, 2: None}, copy, {1: 2}, top=2)
    assert report.outcomes == {1: outcome, 2: "absent in source"}
    assert report.summary()["ok"] is (outcome == "deleted, copy kept")
    assert not report.different and not report.rehash and not report.strays


@pytest.mark.parametrize("nested", [False, True])
def test_video_renditions_are_not_a_replacement_of_the_main_document(nested):
    def video(i, extra=None):
        return t.MessageMediaDocument(document=t.Document(i, 0, b"", NOW, "video/mp4", 900, 4, []),
                                      video=True, alt_documents=extra)

    def wrap(media):
        return t.MessageMediaPaidMedia(1, [t.MessageExtendedMedia(media)]) if nested else media

    left, right = video(5, [video(6).document]), video(5)
    source = post(1, media=wrap(left))
    copy = post(2, peer=2, media=wrap(right))
    report = proof.audit({1: source}, {2: copy}, {1: 2}, top=1)
    assert report.ok and not report.different and not report.rehash
    assert left.alt_documents[0].id == 6
    right.document.id = 7
    assert proof.audit({1: source}, {2: copy}, {1: 2}, top=1).rehash == {1}
    right.document.id = 5
    right.spoiler = True
    assert proof.audit({1: source}, {2: copy}, {1: 2}, top=1).different == {1: ["media"]}


@pytest.mark.parametrize(("there", "rehash"), [(1, set()), (2, {2})])
def test_a_changed_file_inside_a_rich_message_is_seen(there, rehash):
    source, copy, pairs = world()
    source[2].rich_message, copy[2].rich_message = (
        t.RichMessage([], [], [t.Document(i, 0, b"", NOW, "video/mp4", 900, 4, [])]) for i in (1, there))
    assert run(source, copy, pairs).rehash == rehash


def test_an_interrupted_copy_never_passes():
    for losses in product((None, "copy", "both"), repeat=4):
        if not any(losses):
            continue
        source, copy, pairs = world()
        for s, loss in zip(list(pairs), losses, strict=True):
            if loss:
                copy.pop(pairs[s])
            if loss == "both":
                pairs.pop(s)
        assert not run(source, copy, pairs).ok, losses


def test_a_copied_poll_is_a_new_poll_with_the_same_question():
    def poll(id, first):
        text = lambda s: t.TextWithEntities(s, [])
        return t.MessageMediaPoll(
            poll=t.Poll(id=id, question=text("Что дальше?"), hash=id,
                        answers=[t.PollAnswer(text(first), b"0"), t.PollAnswer(text("нет"), b"1")]),
            results=t.PollResults())
    source, copy, pairs = world()
    source[2].media, copy[2].media = poll(1, "да"), poll(2, "да")
    assert run(source, copy, pairs).ok
    copy[2].media = poll(2, "ага")
    assert run(source, copy, pairs).different == {2: ["media"]}


def test_who_asked_for_a_preview_is_not_content():
    def said(url, **how):
        page = t.MessageMediaWebPage(t.WebPage(1, url, "a", 0), **how)
        return t.Message(id=1, peer_id=t.PeerChannel(1), date=NOW, message="x", media=page)
    a = said("https://a", manual=True)
    assert not proof.differences(a, said("https://a"), {}, Counter())
    assert proof.differences(a, said("https://b"), {}, Counter()) == ["media"]
    assert proof.differences(a, said("https://a", force_large_media=True), {}, Counter()) == ["media"]


@pytest.mark.parametrize(("source", "copy", "same"), [
    ({1: 7}, {11: None}, True), ({1: 7, 2: 7}, {11: 9, 12: None}, False),
    ({1: 7, 2: None}, {11: 9, 12: 9}, True), ({1: 7, 2: 7}, {11: 9, 12: 9}, True)])
def test_what_is_left_of_an_album(source, copy, same):
    def said(i, album):
        return t.Message(id=i, peer_id=t.PeerChannel(1), date=NOW, message="x", grouped_id=album)
    here = {i: said(i, a) if a else None for i, a in source.items()}
    there = {i: said(i, a) for i, a in copy.items()}
    pairs = dict(zip(source, copy, strict=False))
    pairs |= {2: 12} if 12 in copy else {}
    assert proof.audit(here, there, pairs, top=len(source)).ok == same
