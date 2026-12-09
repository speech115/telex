import datetime as dt
import json

import pytest
from telethon.tl import types

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli.cli import main

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))


def _doc(doc_id: int, filename: str, mime: str, size: int) -> types.Document:
    return types.Document(
        id=doc_id,
        access_hash=doc_id + 1,
        file_reference=b"ref",
        date=dt.datetime(2026, 12, 9, 5, 43, tzinfo=dt.UTC),
        mime_type=mime,
        size=size,
        dc_id=1,
        attributes=[types.DocumentAttributeFilename(file_name=filename)],
        thumbs=[],
        video_thumbs=[],
    )


def _rich_multi_message(message_id: int = 344766) -> types.Message:
    pdf = _doc(101, "Spark-to-HDD-stop-gate-2026-12-09.pdf", "application/pdf", 5)
    md = _doc(102, "MANIFEST-2026-12-07.md", "text/markdown", 4)
    rich = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(
                text=types.TextConcat(
                    texts=[
                        types.TextBold(text=types.TextPlain(text="Stop-gate")),
                        types.TextPlain(text=" report "),
                        types.TextFixed(text=types.TextPlain(text="phase 1")),
                    ]
                )
            ),
            types.PageBlockParagraph(
                text=types.TextPlain(text="Full report and manifest attached.")
            ),
            types.PageBlockDocument(
                document_id=101,
                caption=types.PageCaption(
                    text=types.TextEmpty(), credit=types.TextEmpty()
                ),
            ),
            types.PageBlockDocument(
                document_id=102,
                caption=types.PageCaption(
                    text=types.TextEmpty(), credit=types.TextEmpty()
                ),
            ),
        ],
        photos=[],
        documents=[pdf, md],
    )
    return types.Message(
        id=message_id,
        peer_id=types.PeerUser(63807516),
        date=dt.datetime(2026, 12, 9, 5, 45, tzinfo=dt.UTC),
        message="",
        rich_message=rich,
    )


def _rich_single_message(message_id: int = 344633) -> types.Message:
    md = _doc(201, "audit.md", "text/markdown", 6)
    rich = types.RichMessage(
        blocks=[
            types.PageBlockHeader(text=types.TextPlain(text="Audit")),
            types.PageBlockList(
                items=[
                    types.PageListItemText(
                        text=types.TextUrl(
                            text=types.TextPlain(text="Docs"),
                            url="https://example.com",
                            webpage_id=0,
                        )
                    )
                ]
            ),
            types.PageBlockPreformatted(
                text=types.TextPlain(text="df -h"), language="bash"
            ),
            types.PageBlockDocument(
                document_id=201,
                caption=types.PageCaption(
                    text=types.TextEmpty(), credit=types.TextEmpty()
                ),
            ),
        ],
        photos=[],
        documents=[md],
    )
    return types.Message(
        id=message_id,
        peer_id=types.PeerUser(63807516),
        date=dt.datetime(2026, 12, 7, 17, 11, tzinfo=dt.UTC),
        message="",
        rich_message=rich,
    )


class _DocStreamClient(FakeClient):
    def __init__(self, payloads: dict[int, bytes], **kwargs):
        super().__init__(**kwargs)
        self._payloads = payloads

    async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
        doc_id = getattr(media, "id", None)
        data = self._payloads[doc_id]
        yield data[offset:]


def test_read_and_message_render_rich_message_text_and_attachments(
    config_env, monkeypatch, capsys
):
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = FakeClient(
        messages=[_rich_multi_message(), _rich_single_message()],
        entities={63807516: entity},
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "read", "63807516", "--limit", "5"]) == 0
    data = json.loads(capsys.readouterr().out)
    multi, single = data["messages"]

    assert multi["text"] == (
        "**Stop-gate** report `phase 1`\n\nFull report and manifest attached."
    )
    assert multi["media"] == "RichMessage"
    assert multi["media_kind"] == "document"
    assert multi["media_info"]["name"] == "Spark-to-HDD-stop-gate-2026-12-09.pdf"
    assert [item["name"] for item in multi["media_items"]] == [
        "Spark-to-HDD-stop-gate-2026-12-09.pdf",
        "MANIFEST-2026-12-07.md",
    ]

    assert "Audit" in single["text"]
    assert "- [Docs](https://example.com)" in single["text"]
    assert "```bash\ndf -h\n```" in single["text"]
    assert single["media"] == "RichMessage"
    assert single["media_kind"] == "document"
    assert single["media_info"]["name"] == "audit.md"
    assert "media_items" not in single


def test_media_manifest_lists_every_rich_message_attachment(
    config_env, monkeypatch, capsys
):
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = FakeClient(
        messages=[_rich_multi_message()],
        entities={63807516: entity},
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "media", "manifest", "63807516"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 2
    assert payload["items"] == [
        {
            "message_id": 344766,
            "type": "document",
            "size": 5,
            "mime": "application/pdf",
            "filename": "Spark-to-HDD-stop-gate-2026-12-09.pdf",
        },
        {
            "message_id": 344766,
            "type": "document",
            "size": 4,
            "mime": "text/markdown",
            "filename": "MANIFEST-2026-12-07.md",
        },
    ]


def test_media_download_single_rich_message_attachment(
    config_env, monkeypatch, capsys, tmp_path
):
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = _DocStreamClient(
        {201: b"hello!"},
        messages=[_rich_single_message()],
        entities={63807516: entity},
    )
    make_session_fake(monkeypatch, client)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert (
        main(
            [
                "--json",
                "media",
                "download",
                "63807516",
                "344633",
                "--output",
                str(out_dir),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    target = out_dir / "audit.md"
    assert result["path"] == str(target)
    assert result["bytes"] == 6
    assert target.read_bytes() == b"hello!"


def test_media_download_multi_rich_message_attachments_into_directory(
    config_env, monkeypatch, capsys, tmp_path
):
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = _DocStreamClient(
        {101: b"%PDF1", 102: b"# MD"},
        messages=[_rich_multi_message()],
        entities={63807516: entity},
    )
    make_session_fake(monkeypatch, client)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert (
        main(
            [
                "--json",
                "media",
                "download",
                "63807516",
                "344766",
                "--output",
                str(out_dir),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["count"] == 2
    assert (out_dir / "Spark-to-HDD-stop-gate-2026-12-09.pdf").read_bytes() == b"%PDF1"
    assert (out_dir / "MANIFEST-2026-12-07.md").read_bytes() == b"# MD"


def test_media_download_multi_rich_message_rejects_file_output_path(
    config_env, monkeypatch, capsys, tmp_path
):
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = _DocStreamClient(
        {101: b"%PDF1", 102: b"# MD"},
        messages=[_rich_multi_message()],
        entities={63807516: entity},
    )
    make_session_fake(monkeypatch, client)

    out_file = tmp_path / "single.pdf"
    assert (
        main(
            [
                "--json",
                "media",
                "download",
                "63807516",
                "344766",
                "--output",
                str(out_file),
            ]
        )
        == 2
    )


def test_media_download_bulk_downloads_all_rich_message_attachments(
    config_env, monkeypatch, capsys, tmp_path
):
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = _DocStreamClient(
        {101: b"%PDF1", 102: b"# MD"},
        messages=[_rich_multi_message()],
        entities={63807516: entity},
    )
    make_session_fake(monkeypatch, client)

    out_dir = tmp_path / "bulk"
    assert (
        main(
            [
                "--json",
                "media",
                "download",
                "63807516",
                "--message-ids",
                "344766",
                "--output",
                str(out_dir),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["count"] == 2
    assert (
        out_dir / "344766-Spark-to-HDD-stop-gate-2026-12-09.pdf"
    ).read_bytes() == b"%PDF1"
    assert (out_dir / "344766-MANIFEST-2026-12-07.md").read_bytes() == b"# MD"


def test_message_command_renders_rich_message_with_photo(
    config_env, monkeypatch, capsys
):
    photo = types.Photo(
        id=901,
        access_hash=2,
        file_reference=b"ref",
        date=dt.datetime(2026, 12, 9, 5, 43, tzinfo=dt.UTC),
        sizes=[types.PhotoSize(type="y", w=800, h=600, size=12345)],
        dc_id=1,
    )
    rich = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(text=types.TextPlain(text="Screenshot below")),
            types.PageBlockPhoto(
                photo_id=901,
                caption=types.PageCaption(
                    text=types.TextPlain(text="Figure 1"), credit=types.TextEmpty()
                ),
            ),
        ],
        photos=[photo],
        documents=[],
    )
    msg = types.Message(
        id=700,
        peer_id=types.PeerUser(63807516),
        date=dt.datetime(2026, 12, 9, 5, 45, tzinfo=dt.UTC),
        message="",
        rich_message=rich,
    )
    entity = ns(id=63807516, first_name="Steve", username="steveyun")
    client = FakeClient(messages=[msg], entities={63807516: entity})
    make_session_fake(monkeypatch, client)

    assert main(["--json", "message", "63807516", "700"]) == 0
    payload = json.loads(capsys.readouterr().out)["message"]
    assert payload["text"] == "Screenshot below\n\nFigure 1"
    assert payload["media"] == "RichMessage"
    assert payload["media_kind"] == "photo"
    assert payload["media_info"] == {
        "name": None,
        "mime": "image/jpeg",
        "size": 12345,
        "duration": None,
        "width": 800,
        "height": 600,
    }
