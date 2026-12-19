"""CLI seam tests for incremental `tg clone verify` caching and safety invariants."""

from __future__ import annotations

import inspect
import json
import stat

import pytest
from telethon.tl import functions, types

from telex.clone import cdc, state, verify
from tests.conftest import make_session_fake
from tests.fakes import messages
from tests.fakes.clone import (
    anchor,
    message,
    seed_clone,
    seed_comments_clone,
)
from tests.test_cli_clone_verify import (
    REPORT_KEYS,
    VerifyClient,
    VerifyCommentsClient,
)


def _run_incremental(run_json, extra_args=(), *, code=0):
    report = run_json(
        ["clone", "verify", "@source", "--incremental", *extra_args, "--json"],
        code=code,
    )
    assert set(report) == REPORT_KEYS
    return report


def _cache_path(clone_id: str):
    return state.clones_dir() / f"{clone_id}-verify-cache.json"


class _MediaVerifyClient(VerifyClient):
    def __init__(
        self, source_msgs, dest_msgs, *, payloads=None, hashes=None, kind="broadcast"
    ):
        super().__init__(source_msgs, dest_msgs, kind=kind)
        self.payloads = payloads or {}
        self.hashes = hashes or {}
        self.reads = 0
        self.hash_queries = 0

    async def __call__(self, request, *args, **kwargs):
        if isinstance(request, functions.upload.GetFileHashesRequest):
            self.hash_queries += 1
            handler = self.hashes.get(request.location.id)
            if callable(handler):
                return handler(request)
            if handler is not None:
                return handler
            return [types.FileHash(0, 4, b"a" * 32)]
        return await super().__call__(request, *args, **kwargs)

    async def download_media(self, media, file, **kwargs):
        self.reads += 1
        data = self.payloads.get(getattr(media, "id", None), b"abcd")
        if callable(data):
            data = data(media, self.reads)
        file.write(data)
        return file


def test_verify_clone_exposes_incremental_default_and_non_incremental_is_untouched(
    config_env, monkeypatch, run_json
):
    sig = inspect.signature(verify.verify_clone)
    assert "incremental" in sig.parameters
    assert sig.parameters["incremental"].default is False

    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def doc(i):
        return message(
            i,
            message="hello",
            media=types.MessageMediaDocument(document=messages.document(id=55, size=4)),
        )

    client = _MediaVerifyClient([doc(2)], [doc(20)])
    make_session_fake(monkeypatch, client)

    first = run_json(["clone", "verify", "@source", "--hash-media", "--json"])
    second = run_json(["clone", "verify", "@source", "--hash-media", "--json"])
    assert "incremental" not in first["metadata"]
    assert "incremental" not in second["metadata"]
    assert not _cache_path(clone.clone_id).exists()
    assert client.reads == 4


def test_incremental_reuses_unchanged_pairs_across_volatile_metadata_and_file_ref(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.record_mapping(3, 30)
    clone.cursor = 3
    state.save(clone)

    def make_pair(file_ref: bytes, views: int, forwards: int):
        photo = types.MessageMediaPhoto(
            photo=types.Photo(
                11,
                55,
                file_ref,
                None,
                [types.PhotoSize("y", 128, 128, 4)],
                2,
            )
        )
        src = [
            message(2, message="alpha", media=photo, views=views, forwards=forwards),
            message(3, message="beta", views=views),
        ]
        dst = [
            message(20, chat=999, message="alpha", media=photo),
            message(30, chat=999, message="beta"),
        ]
        return src, dst

    src1, dst1 = make_pair(b"ref-1", views=10, forwards=1)
    client = _MediaVerifyClient(src1, dst1)
    make_session_fake(monkeypatch, client)
    first = _run_incremental(run_json, ("--hash-media",))
    assert first["metadata"]["incremental"]["fallback_reason"] == "missing_cache"
    assert first["metadata"]["incremental"]["pairs_checked"] == 2
    assert first["metadata"]["incremental"]["pairs_cached"] == 0
    assert first["metadata"]["incremental"]["media_pairs_checked"] == 1
    assert first["metadata"]["incremental"]["media_pairs_cached"] == 0
    assert first["metadata"]["media_hashes"]["matched"] == 1
    assert first["metadata"]["coverage"]["media_bytes_hashed"] is True
    assert client.reads == 2

    src2, dst2 = make_pair(b"ref-rotated-2", views=999, forwards=42)
    client2 = _MediaVerifyClient(src2, dst2)
    make_session_fake(monkeypatch, client2)
    second = _run_incremental(run_json, ("--hash-media",))
    inc = second["metadata"]["incremental"]
    assert inc["fallback_reason"] is None
    assert inc["pairs_cached"] == 2
    assert inc["pairs_checked"] == 0
    assert inc["media_pairs_cached"] == 1
    assert inc["media_pairs_checked"] == 0
    assert second["metadata"]["media_hashes"] == {
        "matched": 1,
        "different": 0,
        "unchecked": 0,
        "bytes_read": 0,
    }
    assert second["metadata"]["coverage"]["media_bytes_hashed"] is True
    assert (
        second["metadata"]["unchecked_fields"] == first["metadata"]["unchecked_fields"]
    )
    assert client2.reads == 0


@pytest.mark.parametrize("fast_case", ["same_object", "server_hashes", "mixed"])
def test_incremental_fast_media_preserves_method_semantics_and_handles_ambiguity(
    config_env, monkeypatch, run_json, fast_case
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.record_mapping(3, 30)
    clone.cursor = 3
    state.save(clone)

    if fast_case == "same_object":
        src = [
            message(
                2,
                message="a",
                media=types.MessageMediaDocument(
                    document=messages.document(id=55, size=4)
                ),
            ),
            message(3, message="b"),
        ]
        dst = [
            message(
                20,
                chat=999,
                message="a",
                media=types.MessageMediaDocument(
                    document=messages.document(id=55, size=4)
                ),
            ),
            message(30, chat=999, message="b"),
        ]
        hashes = {}
    elif fast_case == "server_hashes":
        src = [
            message(
                2,
                message="a",
                media=types.MessageMediaDocument(
                    document=messages.document(id=2, size=4)
                ),
            ),
            message(3, message="b"),
        ]
        dst = [
            message(
                20,
                chat=999,
                message="a",
                media=types.MessageMediaDocument(
                    document=messages.document(id=20, size=4)
                ),
            ),
            message(30, chat=999, message="b"),
        ]
        hashes = {
            2: [types.FileHash(0, 4, b"a" * 32)],
            20: [types.FileHash(0, 4, b"a" * 32)],
        }
    else:
        src = [
            message(
                2,
                message="a",
                media=types.MessageMediaDocument(
                    document=messages.document(id=2, size=4)
                ),
            ),
            message(
                3,
                message="b",
                media=types.MessageMediaDocument(
                    document=messages.document(id=3, size=4)
                ),
            ),
        ]
        dst = [
            message(
                20,
                chat=999,
                message="a",
                media=types.MessageMediaDocument(
                    document=messages.document(id=20, size=4)
                ),
            ),
            message(
                30,
                chat=999,
                message="b",
                media=types.MessageMediaDocument(
                    document=messages.document(id=30, size=4)
                ),
            ),
        ]
        hashes = {
            2: [types.FileHash(0, 4, b"a" * 32)],
            20: [types.FileHash(0, 4, b"a" * 32)],
            3: [],
            30: [],
        }

    client1 = _MediaVerifyClient(src, dst, hashes=hashes)
    make_session_fake(monkeypatch, client1)
    first = _run_incremental(run_json, ("--fast-media",))

    client2 = _MediaVerifyClient(src, dst, hashes=hashes)
    make_session_fake(monkeypatch, client2)
    second = _run_incremental(run_json, ("--fast-media",))

    if fast_case == "same_object":
        assert first["metadata"]["coverage"]["media_bytes_hashed"] is False
        assert second["metadata"]["coverage"]["media_bytes_hashed"] is False
        assert second["metadata"]["media_hashes"]["same_object"] == 1
        assert second["metadata"]["incremental"]["media_pairs_cached"] == 1
        assert client2.hash_queries == 0 and client2.reads == 0
    elif fast_case == "server_hashes":
        assert first["metadata"]["coverage"]["media_bytes_hashed"] is True
        assert second["metadata"]["coverage"]["media_bytes_hashed"] is True
        assert second["metadata"]["media_hashes"]["server_hashes"] == 1
        assert second["metadata"]["incremental"]["media_pairs_cached"] == 1
        assert client1.hash_queries == 2
        assert client2.hash_queries == 0 and client2.reads == 0
    else:
        assert second["metadata"]["media_hashes"]["server_hashes"] == 1
        assert second["metadata"]["media_hashes"]["downloaded"] == 1
        assert second["metadata"]["incremental"]["media_pairs_cached"] == 0
        assert second["metadata"]["incremental"]["media_pairs_checked"] == 2
        assert client2.reads == 2


@pytest.mark.parametrize(
    ("mutation", "expected_bucket", "expected_field"),
    [
        ("dest_text_edited", "mismatches", "text"),
        ("dest_deleted", "missing", "missing_in_destination"),
        ("dest_unexpected_added", "unexpected", None),
        ("dest_media_swapped", "mismatches", "media_sha256"),
        ("dest_caption_rest_deleted", "missing", "missing_caption_rest"),
        ("dest_edit_reply_deleted", "missing", "missing_edit_reply"),
        ("dest_pin_changed", "mismatches", "pinned"),
        ("dest_title_changed", "mismatches", "title"),
        ("dest_album_ungrouped", "mismatches", "album"),
    ],
)
def test_incremental_never_misses_destination_changes_or_deletions(
    config_env, monkeypatch, run_json, mutation, expected_bucket, expected_field
):
    clone = seed_clone()
    photo = types.MessageMediaPhoto(
        photo=types.Photo(11, 55, b"ref", None, [types.PhotoSize("y", 128, 128, 4)], 2)
    )
    if mutation == "dest_caption_rest_deleted":
        clone.record_mapping(2, 20)
        clone.record_caption_rest(2, 21)
        clone.cursor = 2
        src = [message(2, media=photo, message="head\ntail")]
        dst = [
            message(20, chat=999, media=photo, message="head"),
            message(21, chat=999, message="tail"),
        ]
    elif mutation == "dest_edit_reply_deleted":
        clone.record_mapping(2, 20)
        clone.record_edit(2, 25, 1700000000)
        clone.cursor = 2
        src = [message(2, message="edited body")]
        dst = [
            message(20, chat=999, message="original"),
            message(
                25,
                chat=999,
                message=f"{cdc.EDIT_PREFIX}edited body",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=20),
            ),
        ]
    elif mutation == "dest_album_ungrouped":
        clone.record_mapping(2, 20)
        clone.record_mapping(3, 21)
        clone.cursor = 3
        src = [
            message(2, media=photo, message="cap", grouped_id=700),
            message(3, media=photo, message="", grouped_id=700),
        ]
        dst = [
            message(20, chat=999, media=photo, message="cap", grouped_id=800),
            message(21, chat=999, media=photo, message="", grouped_id=800),
        ]
    else:
        clone.record_mapping(2, 20)
        clone.cursor = 2
        doc = types.MessageMediaDocument(document=messages.document(id=2, size=4))
        src = [
            message(
                2, message="clean", media=doc, pinned=(mutation == "dest_pin_changed")
            )
        ]
        dst = [
            message(
                20,
                chat=999,
                message="clean",
                media=doc,
                pinned=(mutation == "dest_pin_changed"),
            )
        ]
    state.save(clone)

    use_hash = mutation == "dest_media_swapped"
    extra = ("--hash-media",) if use_hash else ()

    client1 = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client1)
    _run_incremental(run_json, extra, code=0)

    dst2 = list(dst)
    payloads = {}
    if mutation == "dest_text_edited":
        dst2[0] = message(20, chat=999, message="tampered", media=dst[0].media)
    elif mutation == "dest_deleted":
        dst2 = []
    elif mutation == "dest_unexpected_added":
        dst2.append(message(99, chat=999, message="stray"))
    elif mutation == "dest_media_swapped":
        bad_doc = types.MessageMediaDocument(document=messages.document(id=999, size=4))
        dst2[0] = message(20, chat=999, message="clean", media=bad_doc)
        payloads = {2: b"abcd", 999: b"XXXX"}
    elif mutation == "dest_caption_rest_deleted":
        dst2 = [dst[0]]
    elif mutation == "dest_edit_reply_deleted":
        dst2 = [dst[0]]
    elif mutation == "dest_pin_changed":
        dst2[0] = message(
            20, chat=999, message="clean", media=dst[0].media, pinned=False
        )
    elif mutation == "dest_album_ungrouped":
        dst2[1] = message(21, chat=999, media=photo, message="", grouped_id=None)

    client2 = _MediaVerifyClient(src, dst2, payloads=payloads)
    if mutation == "dest_title_changed":
        client2.destination.title = "Hijacked Title"
    make_session_fake(monkeypatch, client2)
    report = _run_incremental(run_json, extra, code=2)
    assert report["ok"] is False
    items = report[expected_bucket]
    assert items
    if expected_bucket == "mismatches":
        assert expected_field in {row["field"] for row in items}
    elif expected_bucket == "missing":
        assert expected_field in {row["reason"] for row in items}


@pytest.mark.parametrize(
    "dependency",
    [
        "reply_parent_remapped",
        "reply_parent_dest_edited",
        "link_rewrite_target_mapped",
        "webpage_rewrite_target_mapped",
        "album_lead_invert_changed",
        "me_name_changed",
        "unchecked_field_populated",
    ],
)
def test_incremental_invalidates_when_pair_dependencies_change(
    config_env, monkeypatch, run_json, dependency
):
    kind = "megagroup" if dependency == "me_name_changed" else "broadcast"
    clone = seed_clone(kind=kind)
    photo = types.MessageMediaPhoto(
        photo=types.Photo(11, 55, b"ref", None, [types.PhotoSize("y", 128, 128, 4)], 2)
    )
    if dependency == "reply_parent_remapped":
        clone.record_mapping(1, 10)
        clone.record_mapping(2, 20)
        clone.cursor = 2
        src = [
            message(1, message="parent"),
            message(
                2, message="child", reply_to=types.MessageReplyHeader(reply_to_msg_id=1)
            ),
        ]
        dst = [
            message(10, chat=999, message="parent"),
            message(
                20,
                chat=999,
                message="child",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
            ),
        ]
    elif dependency == "reply_parent_dest_edited":
        clone.record_mapping(1, 10)
        clone.record_mapping(2, 20)
        clone.cursor = 2
        src = [
            message(1, message="hello world"),
            message(
                2,
                message="child",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=1, quote_text="hello"
                ),
            ),
        ]
        dst = [
            message(10, chat=999, message="hello world"),
            message(
                20,
                chat=999,
                message="child",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=10, quote_text="hello"
                ),
            ),
        ]
    elif dependency == "link_rewrite_target_mapped":
        clone.record_mapping(2, 20)
        clone.cursor = 2
        url = "https://t.me/source/5"
        ent = [types.MessageEntityTextUrl(0, 4, url)]
        src = [message(2, message="link", entities=ent)]
        dst = [message(20, chat=999, message="link", entities=ent)]
    elif dependency == "webpage_rewrite_target_mapped":
        clone.record_mapping(2, 20)
        clone.cursor = 2
        url = "https://t.me/source/5"
        wp = types.MessageMediaWebPage(
            webpage=types.WebPage(id=1, url=url, display_url=url, hash=0, title="Post")
        )
        src = [message(2, message="see preview", media=wp)]
        dst = [message(20, chat=999, message="see preview", media=wp)]
    elif dependency == "album_lead_invert_changed":
        clone.record_mapping(2, 20)
        clone.record_mapping(3, 21)
        clone.cursor = 3
        src = [
            message(2, media=photo, message="cap", grouped_id=700, invert_media=True),
            message(3, media=photo, message="", grouped_id=700, invert_media=False),
        ]
        dst = [
            message(
                20,
                chat=999,
                media=photo,
                message="cap",
                grouped_id=800,
                invert_media=True,
            ),
            message(
                21, chat=999, media=photo, message="", grouped_id=800, invert_media=True
            ),
        ]
    elif dependency == "me_name_changed":
        clone.record_mapping(2, 20)
        clone.cursor = 2
        src = [message(2, message="hi", from_id=types.PeerUser(42))]
        dst = [message(20, chat=999, message="Tester: \n\nhi")]
    else:
        clone.record_mapping(2, 20)
        clone.cursor = 2
        src = [message(2, message="hi", views=None)]
        dst = [message(20, chat=999, message="hi")]
    state.save(clone)

    client1 = _MediaVerifyClient(src, dst, kind=kind)
    if dependency in ("link_rewrite_target_mapped", "webpage_rewrite_target_mapped"):
        client1.source.username = "source"
    make_session_fake(monkeypatch, client1)
    first = _run_incremental(run_json, code=0)

    expected_code = 2
    if dependency == "reply_parent_remapped":
        clone.record_mapping(1, 11)
        state.save(clone)
        dst = [message(11, chat=999, message="parent"), dst[1]]
    elif dependency == "reply_parent_dest_edited":
        src = [message(1, message="hello world 2"), src[1]]
        dst = [message(10, chat=999, message="hello world 2"), dst[1]]
        expected_code = 0
    elif dependency in ("link_rewrite_target_mapped", "webpage_rewrite_target_mapped"):
        clone.record_mapping(5, 50)
        state.save(clone)
    elif dependency == "album_lead_invert_changed":
        src[0] = message(
            2, media=photo, message="cap", grouped_id=700, invert_media=False
        )
        dst[0] = message(
            20, chat=999, media=photo, message="cap", grouped_id=800, invert_media=False
        )
    elif dependency == "me_name_changed":
        pass
    else:
        src = [message(2, message="hi", views=5)]
        expected_code = 0

    client2 = _MediaVerifyClient(src, dst, kind=kind)
    if dependency in ("link_rewrite_target_mapped", "webpage_rewrite_target_mapped"):
        client2.source.username = "source"
    if dependency == "me_name_changed":

        async def renamed_me(input_peer=False):
            return types.User(
                id=42, first_name="Renamed", last_name=None, username="renamed"
            )

        monkeypatch.setattr(client2, "get_me", renamed_me)

    make_session_fake(monkeypatch, client2)
    second = _run_incremental(run_json, code=expected_code)
    if dependency == "unchecked_field_populated":
        assert "views" not in first["metadata"]["unchecked_fields"]
        assert second["metadata"]["unchecked_fields"]["views"] == 1
        assert second["metadata"]["incremental"]["pairs_checked"] == 1
    elif dependency == "reply_parent_dest_edited":
        assert second["metadata"]["incremental"]["pairs_checked"] == 2
        assert second["metadata"]["incremental"]["pairs_cached"] == 0
    else:
        assert second["ok"] is False
        assert second["mismatches"]


def test_incremental_never_confuses_modes_or_sample_limits(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.record_mapping(3, 30)
    clone.cursor = 3
    state.save(clone)

    def doc(msg_id: int, label: str):
        return message(
            msg_id,
            message=label,
            media=types.MessageMediaDocument(document=messages.document(id=55, size=4)),
        )

    src = [doc(2, "post two"), doc(3, "post three")]
    dst = [doc(20, "post two"), doc(30, "post three")]

    client_plain = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client_plain)
    _run_incremental(run_json)
    assert client_plain.reads == 0

    client_fast = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client_fast)
    fast_rep = _run_incremental(run_json, ("--fast-media",))
    assert fast_rep["metadata"]["incremental"]["fallback_reason"] == "mode_mismatch"
    assert fast_rep["metadata"]["media_hashes"]["same_object"] == 2
    assert fast_rep["metadata"]["coverage"]["media_bytes_hashed"] is False

    client_hash = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client_hash)
    hash_rep = _run_incremental(run_json, ("--hash-media",))
    assert hash_rep["metadata"]["incremental"]["fallback_reason"] == "mode_mismatch"
    assert hash_rep["metadata"]["incremental"]["media_pairs_checked"] == 2
    assert client_hash.reads == 2
    assert hash_rep["metadata"]["coverage"]["media_bytes_hashed"] is True

    client_sampled = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client_sampled)
    sampled = _run_incremental(run_json, ("--hash-media", "--limit", "1"))
    assert sampled["metadata"]["incremental"]["fallback_reason"] == "mode_mismatch"
    assert client_sampled.reads == 2

    client_hash_again = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client_hash_again)
    full_again = _run_incremental(run_json, ("--hash-media",))
    assert full_again["metadata"]["incremental"]["fallback_reason"] is None
    assert full_again["metadata"]["incremental"]["media_pairs_cached"] == 2
    assert client_hash_again.reads == 0


@pytest.mark.parametrize(
    ("corruption", "expected_reason"),
    [
        ("invalid_json", "corrupt_cache"),
        ("bad_version", "version_mismatch"),
        ("bad_verifier", "version_mismatch"),
        ("bad_identity", "identity_mismatch"),
        ("bad_math", "corrupt_cache"),
        ("bad_unchecked_key", "corrupt_cache"),
    ],
)
def test_incremental_falls_back_to_full_check_on_corrupt_or_mismatched_cache(
    config_env, monkeypatch, run_json, corruption, expected_reason
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def doc(i):
        return message(
            i,
            message="ok",
            media=types.MessageMediaDocument(document=messages.document(id=55, size=4)),
        )

    src, dst = [doc(2)], [doc(20)]

    client1 = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client1)
    _run_incremental(run_json, ("--hash-media",))
    cache_file = _cache_path(clone.clone_id)
    raw = json.loads(cache_file.read_text())

    if corruption == "invalid_json":
        cache_file.write_text("{broken json")
    else:
        if corruption == "bad_version":
            raw["version"] = 999
        elif corruption == "bad_verifier":
            raw["verifier_digest"] = "0" * 64
        elif corruption == "bad_identity":
            raw["clone_identity_digest"] = "f" * 64
        elif corruption == "bad_math":
            raw["modes"]["complete:hash_media"]["media"]["posts"]["2"][
                "same_object"
            ] = 1
        elif corruption == "bad_unchecked_key":
            raw["modes"]["complete:hash_media"]["diff"]["posts"]["2"]["unchecked"] = {
                "secret_field": 1
            }
        cache_file.write_text(json.dumps(raw))

    client2 = _MediaVerifyClient(src, dst)
    make_session_fake(monkeypatch, client2)
    second = _run_incremental(run_json, ("--hash-media",))
    assert second["metadata"]["incremental"]["fallback_reason"] == expected_reason
    assert second["metadata"]["incremental"]["pairs_checked"] == 1
    assert second["metadata"]["incremental"]["media_pairs_checked"] == 1
    assert client2.reads == 2


def test_incremental_invalidates_after_clone_replace(config_env, monkeypatch, run_json):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    client1 = _MediaVerifyClient(
        [message(2, message="hi")], [message(20, chat=999, message="hi")]
    )
    make_session_fake(monkeypatch, client1)
    _run_incremental(run_json)

    clone.destination_peer_id = 1000
    state.save(clone)
    client2 = _MediaVerifyClient(
        [message(2, message="hi")], [message(20, chat=1000, message="hi")]
    )
    client2.destination.id = 1000
    make_session_fake(monkeypatch, client2)
    second = _run_incremental(run_json)
    assert second["metadata"]["incremental"]["fallback_reason"] == "identity_mismatch"
    assert second["metadata"]["incremental"]["pairs_checked"] == 1


def test_incremental_preserves_degradations_and_caches_clean_peers_on_partial_failure(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.record_mapping(3, 30)
    clone.cursor = 3
    state.save(clone)

    doc2 = types.MessageMediaDocument(document=messages.document(id=2, size=4))
    doc3 = types.MessageMediaDocument(document=messages.document(id=3, size=4))
    src = [
        message(
            2,
            message="hi",
            media=doc2,
            entities=[types.MessageEntityCustomEmoji(0, 2, document_id=777)],
        ),
        message(3, message="good", media=doc3),
    ]
    dst_bad = [
        message(20, chat=999, message="hi", media=doc2, entities=[]),
        message(30, chat=999, message="WRONG", media=doc3),
    ]

    client1 = _MediaVerifyClient(src, dst_bad)
    make_session_fake(monkeypatch, client1)
    rep1 = _run_incremental(run_json, ("--hash-media",), code=2)
    assert any(
        d["reason"] == "custom_emoji_dropped(1)" for d in rep1["expected_degradations"]
    )
    assert client1.reads == 4

    dst_fixed = [
        dst_bad[0],
        message(30, chat=999, message="good", media=doc3),
    ]
    client2 = _MediaVerifyClient(src, dst_fixed)
    make_session_fake(monkeypatch, client2)
    rep2 = _run_incremental(run_json, ("--hash-media",), code=0)
    assert any(
        d["reason"] == "custom_emoji_dropped(1)" for d in rep2["expected_degradations"]
    )
    assert rep2["metadata"]["incremental"]["media_pairs_cached"] == 1
    assert rep2["metadata"]["incremental"]["media_pairs_checked"] == 1
    assert client2.reads == 2


def test_incremental_discussion_leg_and_privacy_on_disk(
    config_env, monkeypatch, run_json
):
    clone = seed_comments_clone()
    clone.record_mapping(2, 20)
    clone.record_anchor(10, 100)
    clone.record_discussion_mapping(11, 101)
    clone.cursor = 2
    clone.discussion_cursor = 11
    state.save(clone)

    secret_text = "TOP_SECRET_MESSAGE_BODY_99182"
    secret_comment = "PRIVATE_COMMENT_WHISPER_7731"
    secret_btn = "SECRET_BUTTON_LABEL_4421"
    secret_url = "https://secret.example.invalid/private-token-881"
    markup = types.ReplyInlineMarkup(
        [
            types.KeyboardInlineButtonRow(
                [
                    types.KeyboardInlineButton(
                        secret_btn, types.InlineButtonTypeUrl(secret_url)
                    )
                ]
            )
        ]
    )
    doc = types.MessageMediaDocument(
        document=messages.document(
            id=55,
            size=4,
            attributes=[types.DocumentAttributeFilename("confidential-report.pdf")],
        )
    )
    src_posts = [message(2, message=secret_text, media=doc, reply_markup=markup)]
    dst_posts = [
        message(20, chat=999, message=secret_text, media=doc, reply_markup=markup)
    ]
    src_comments = [
        anchor(10, 2, chat=456),
        message(
            11,
            chat=456,
            message=secret_comment,
            from_id=types.PeerUser(42),
            reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
        ),
    ]
    dst_comments = [
        anchor(100, 20, source_channel_id=999, chat=888),
        message(
            101,
            chat=888,
            message=f"Tester: \n\n{secret_comment}",
            reply_to=types.MessageReplyHeader(reply_to_msg_id=100),
        ),
    ]

    client1 = VerifyCommentsClient(src_posts, dst_posts, src_comments, dst_comments)
    make_session_fake(monkeypatch, client1)
    first = _run_incremental(run_json)
    assert first["checked_posts"] == 1
    assert first["checked_comments"] == 1
    assert first["metadata"]["incremental"]["pairs_checked"] == 2

    cache_file = _cache_path(clone.clone_id)
    assert cache_file.exists()
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    raw_text = cache_file.read_text()
    for sentinel in (
        secret_text,
        secret_comment,
        secret_btn,
        secret_url,
        "confidential-report.pdf",
        "Source channel",
        "Tester",
    ):
        assert sentinel not in raw_text

    client2 = VerifyCommentsClient(src_posts, dst_posts, src_comments, dst_comments)
    make_session_fake(monkeypatch, client2)
    second = _run_incremental(run_json)
    assert second["metadata"]["incremental"]["fallback_reason"] is None
    assert second["metadata"]["incremental"]["pairs_cached"] == 2
    assert second["metadata"]["incremental"]["pairs_checked"] == 0
