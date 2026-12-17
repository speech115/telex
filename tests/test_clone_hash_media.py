import pytest
from telethon.tl import types

from tests.conftest import make_session_fake
from tests.fakes import messages
from tests.fakes.clone import message, seed_clone
from tests.test_cli_clone_verify import VerifyClient
from tgcli.clone import state


@pytest.mark.parametrize("second", [b"abcd", b"abce", b"", b"abc"])
def test_bytes_verified_even_with_identical_file_ids(
    config_env, monkeypatch, run_json, second
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def doc(i):
        return message(
            i,
            message="file",
            media=types.MessageMediaDocument(document=messages.document(id=55, size=4)),
        )

    class Client(VerifyClient):
        reads = 0

        async def download_media(self, media, file):
            self.reads += 1
            data = b"abcd" if self.reads == 1 else second
            file.write(data[:2])
            file.write(data[2:])
            return file

    client = Client([doc(2)], [doc(20)])
    make_session_fake(monkeypatch, client)
    args = ["clone", "verify", "@source", "--json"]
    run_json(args)
    assert not client.reads
    report = run_json([*args, "--hash-media"], code=0 if second == b"abcd" else 2)
    assert client.reads == 2
    stats = report["metadata"]["media_hashes"]
    assert stats["matched"] == int(second == b"abcd")
    assert stats["unchecked"] == int(len(second) != 4)
    assert report["metadata"]["coverage"]["media_bytes_hashed"] == (len(second) == 4)
    if second != b"abcd":
        assert any(row["field"] == "media_sha256" for row in report["mismatches"])


@pytest.mark.parametrize("guard", ["ttl", "protected", "rich", "peer"])
def test_guarded_or_nested_files(config_env, monkeypatch, run_json, guard):
    from tests.test_clone_rich_layout import slideshow

    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def doc(i):
        if guard == "rich":
            return message(i, rich_message=slideshow())
        return message(
            i,
            noforwards=guard == "protected",
            media=types.MessageMediaDocument(
                document=messages.document(id=55, size=100),
                ttl_seconds=10 if guard == "ttl" else None,
            ),
        )

    class Client(VerifyClient):
        reads = 0

        async def download_media(self, media, file):
            self.reads += 1
            file.write((b"x" if self.reads == 4 else b"y") * 100)

    client = Client([doc(2)], [doc(20)])
    if guard == "peer":
        client.source.noforwards = True
    make_session_fake(monkeypatch, client)
    report = run_json(["clone", "verify", "@source", "--json", "--hash-media"], code=2)
    stats = report["metadata"]["media_hashes"]
    if guard == "rich":
        assert client.reads == 6
        assert stats == {
            "matched": 2,
            "different": 1,
            "unchecked": 0,
            "bytes_read": 600,
        }
    else:
        assert client.reads == 0
        assert stats["unchecked"] == 1


@pytest.mark.parametrize(
    "size",
    [
        types.PhotoSize("y", 128, 128, 4),
        types.PhotoSizeProgressive("y", 128, 128, [1, 4]),
    ],
)
def test_live_photo_hash_includes_motion(config_env, monkeypatch, run_json, size):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)
    photo = types.Photo(11, 55, b"ref", None, [size], 2)
    media = types.MessageMediaPhoto(
        photo=photo,
        live_photo=True,
        video=messages.document(size=5, mime_type="video/mp4"),
    )

    class Client(VerifyClient):
        motions = 0

        async def download_media(self, media, file, **kwargs):
            if isinstance(media, types.Photo):
                from telethon.client.downloads import DownloadMethods

                assert DownloadMethods._get_thumb(media.sizes, kwargs["thumb"]) == size
                file.write(b"same")
            else:
                self.motions += 1
                file.write(b"first" if self.motions == 1 else b"other")

    client = Client(
        [message(2, media=media, message="x")], [message(20, media=media, message="x")]
    )
    make_session_fake(monkeypatch, client)
    args = ["clone", "verify", "@source", "--json"]
    report = run_json([*args, "--hash-media"], code=2)
    assert report["metadata"]["media_hashes"] == {
        "matched": 1,
        "different": 1,
        "unchecked": 0,
        "bytes_read": 18,
    }
    assert run_json(args)["metadata"]["unchecked_fields"]["media_bytes"] == 2


@pytest.mark.parametrize(
    "damage", ["none", "answer", "solution", "attached", "ttl", "omitted"]
)
def test_hash_nested_poll_files(config_env, monkeypatch, run_json, damage):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def post(i):
        def media(slot):
            if i == 20 and slot == "answer" and damage == "omitted":
                return None
            return types.MessageMediaDocument(
                document=messages.document(id=55, size=4),
                ttl_seconds=5 if damage == "ttl" and slot == "answer" else None,
            )

        text = types.TextWithEntities("item", [])
        poll = types.Poll(1, text, [types.PollAnswer(text, b"a", media("answer"))], 1)
        return message(
            i,
            message="poll",
            media=types.MessageMediaPoll(
                poll,
                types.PollResults(solution_media=media("solution")),
                media("attached"),
            ),
        )

    class Client(VerifyClient):
        reads = 0

        async def download_media(self, media, file):
            self.reads += 1
            file.write(
                b"bad!"
                if self.reads == {"attached": 2, "answer": 4, "solution": 6}.get(damage)
                else b"abcd"
            )

    client = Client([post(2)], [post(20)])
    make_session_fake(monkeypatch, client)
    report = run_json(
        ["clone", "verify", "@source", "--json", "--hash-media"],
        code=0 if damage == "none" else 2,
    )
    counts = report["metadata"]["media_hashes"]
    assert counts["matched"] == (3 if damage == "none" else 2)
    assert counts["unchecked"] == int(damage in ("ttl", "omitted"))
    assert client.reads == (4 if damage in ("ttl", "omitted") else 6)


def test_foreign_preview_has_no_verified_download_rights(
    config_env, monkeypatch, run_json
):
    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def post(i):
        return message(
            i,
            message="reply",
            reply_to=types.MessageReplyHeader(
                reply_to_msg_id=7,
                reply_to_peer_id=types.PeerChannel(777),
                reply_media=types.MessageMediaDocument(
                    document=messages.document(id=55, size=4)
                ),
            ),
        )

    class Client(VerifyClient):
        async def download_media(self, *args, **kwargs):
            pytest.fail("foreign preview download")

    make_session_fake(monkeypatch, Client([post(2)], [post(20)]))
    report = run_json(["clone", "verify", "@source", "--json", "--hash-media"], code=2)
    assert report["metadata"]["media_hashes"]["unchecked"] == 1
    assert any(m.get("path") == "reply.document" for m in report["mismatches"])


@pytest.mark.parametrize(
    "case,reads",
    [
        ("repeat", 2),
        ("changed", 3),
        ("short", 3),
        ("corrupt", 2),
        ("protected", 2),
        ("photo", 2),
        ("variant", 3),
    ],
)
def test_repeat_media_hashes_are_independent(
    config_env, monkeypatch, capsys, case, reads
):
    clone = seed_clone()
    for i in (2, 3):
        clone.record_mapping(i, i * 10)
    clone.cursor = 3
    state.save(clone)

    def item(i):
        if case in {"photo", "variant"}:
            size = types.PhotoSize(
                "x" if case == "variant" and i == 30 else "y", 128, 128, 4
            )
            media = types.MessageMediaPhoto(
                photo=types.Photo(55, 1, b"ref", None, [size], 2)
            )
        else:
            media = types.MessageMediaDocument(
                document=messages.document(
                    id=55, size=4, access_hash=2 if case == "changed" and i == 30 else 1
                )
            )
        return message(
            i, message="file", media=media, noforwards=case == "protected" and i == 3
        )

    class Client(VerifyClient):
        reads = 0

        async def download_media(self, media, file, **kwargs):
            self.reads += 1
            payload = b"abcd"
            if case == "short" and self.reads == 1:
                payload = b"ab"
            if case == "corrupt" and self.reads == 2:
                payload = b"abce"
            file.write(payload)

    client = Client([item(2), item(3)], [item(20), item(30)])
    make_session_fake(monkeypatch, client)
    import json

    from tgcli.cli import main

    code = main(["clone", "verify", "@source", "--hash-media", "--json"])
    assert code == (2 if case in {"short", "corrupt", "protected"} else 0)
    out = capsys.readouterr()
    report = json.loads(out.out)
    planned = 12 if case in {"changed", "variant"} else 8
    assert f"bytes=0/{planned} " in out.err
    assert f"bytes={planned}/{planned} (100.0%)" in out.err
    stats = report["metadata"]["media_hashes"]
    assert client.reads == reads
    assert stats["different"] == (2 if case == "corrupt" else 0)
    assert stats["unchecked"] == int(case in {"short", "protected"})
    assert stats["bytes_read"] == 4 * reads - 2 * int(case == "short")


def test_hash_progress(config_env, monkeypatch, capsys):
    import json

    from tgcli.cli import main
    from tgcli.clone import media_hash

    clone = seed_clone()
    for i in (2, 3):
        clone.record_mapping(i, i * 10)
    clone.cursor = 3
    state.save(clone)
    now = 0
    monkeypatch.setattr(media_hash, "monotonic", lambda: now, raising=False)

    def post(i):
        return message(
            i,
            message="private",
            media=types.MessageMediaDocument(
                document=messages.document(id=i, size=4 if i in (3, 30) else 8)
            ),
        )

    class Client(VerifyClient):
        async def download_media(self, media, file):
            nonlocal now
            now += 12 if media.id == 2 else 6
            file.write(b"abcd" if media.id != 20 else b"ab")

    make_session_fake(monkeypatch, Client([post(2), post(3)], [post(20), post(30)]))
    args = ["clone", "verify", "@source", "--json"]
    assert main(args) == 0
    assert "[hash-media]" not in capsys.readouterr().err
    assert main([*args, "--hash-media"]) == 2
    out = capsys.readouterr()
    assert json.loads(out.out)["metadata"]["media_hashes"] == {
        "matched": 1,
        "different": 0,
        "unchecked": 1,
        "bytes_read": 14,
    }
    assert "private" not in out.err
    lines = [line for line in out.err.splitlines() if line.startswith("[hash-media]")]
    assert "0/2" in lines[0]
    assert any(
        "1/2 (50.0%)" in line
        and "bytes=8/24 (33.3%)" in line
        and "ETA ~24s" in line
        and "MiB/s" in line
        for line in lines
    )
    assert "2/2 (100.0%)" in lines[-1] and "verified=1 unchecked=1" in lines[-1]
    assert "source=12 destination=12" in lines[0]
    assert any("bytes=12/24 (50.0%)" in line for line in lines)
    assert "bytes=14/24 (58.3%)" in lines[-1] and "ETA ~" not in lines[-1]


@pytest.mark.parametrize(
    "case",
    [
        "same",
        "blocks",
        "gap",
        "different",
        "protected",
        "short",
        "overlap",
        "flood",
        "unaligned",
        "bad_hash",
    ],
)
def test_fast_media(config_env, monkeypatch, run_json, case):
    from telethon.tl import functions

    clone = seed_clone()
    clone.record_mapping(2, 20)
    clone.cursor = 2
    state.save(clone)

    def doc(i):
        return message(
            i,
            message="file",
            noforwards=case == "protected",
            media=types.MessageMediaDocument(
                document=messages.document(id=55 if case == "same" else i, size=4)
            ),
        )

    class Client(VerifyClient):
        reads = queries = 0

        async def __call__(self, request, *args, **kwargs):
            if not isinstance(request, functions.upload.GetFileHashesRequest):
                return await super().__call__(request, *args, **kwargs)
            self.queries += 1
            if case == "flood":
                from telethon.errors import FloodWaitError

                raise FloodWaitError(request, capture=816)
            if case == "unaligned" and request.location.id == 20:
                return [types.FileHash(0, 4, b"a" * 32)]
            if case == "bad_hash":
                return [types.FileHash(0, 4, b"")]
            if case == "short":
                return []
            pos = request.offset
            value = (
                b"b"
                if case == "different" and request.location.id == 20 and pos
                else b"a"
            )
            return [
                types.FileHash(
                    pos + int(case == "gap") - int(case == "overlap"), 2, value * 32
                )
            ]

        async def download_media(self, media, file):
            self.reads += 1
            file.write(b"abcd")

    client = Client([doc(2)], [doc(20)])
    make_session_fake(monkeypatch, client)
    args = ["clone", "verify", "@source", "--fast-media", "--json"]
    if case == "flood":
        run_json(args, code=5)
        assert client.queries == 1 and not client.reads
        return
    report = run_json(
        args,
        code=2 if case in ("different", "protected") else 0,
    )
    stats = report["metadata"]["media_hashes"]
    assert stats["same_object"] == int(case == "same")
    assert stats["server_hashes"] == int(case in ("blocks", "different"))
    assert stats["different"] == int(case == "different")
    assert stats["downloaded"] == int(
        case in ("gap", "short", "overlap", "unaligned", "bad_hash")
    )
    assert client.reads == stats["downloaded"] * 2
    if case in ("same", "protected"):
        assert client.queries == 0
        assert not report["metadata"]["coverage"]["media_bytes_hashed"]
