"""Extract readable text and media attachments from Telegram ``RichMessage`` objects."""

from __future__ import annotations

from dataclasses import dataclass

from telethon.tl import types
from telethon.tl.tlobject import TLObject

from telex.media_extract import best_photo_size, photo_best_byte_size


@dataclass(frozen=True)
class RichAttachment:
    """One downloadable photo or document embedded in a ``RichMessage``."""

    media: object
    kind: str
    name: str | None
    mime: str | None
    size: int | None
    duration: float | None = None
    width: int | None = None
    height: int | None = None

    def to_info(self) -> dict[str, object]:
        return {
            "name": self.name,
            "mime": self.mime,
            "size": self.size,
            "duration": self.duration,
            "width": self.width,
            "height": self.height,
        }


def _render_rich_text(node) -> str:
    if node is None or isinstance(node, types.TextEmpty):
        return ""
    if isinstance(node, types.TextPlain):
        return node.text or ""
    if isinstance(node, types.TextConcat):
        return "".join(_render_rich_text(child) for child in node.texts or ())
    if isinstance(node, types.TextBold):
        inner = _render_rich_text(node.text)
        return f"**{inner}**" if inner else ""
    if isinstance(node, types.TextItalic):
        inner = _render_rich_text(node.text)
        return f"*{inner}*" if inner else ""
    if isinstance(node, types.TextFixed):
        inner = _render_rich_text(node.text)
        return f"`{inner}`" if inner else ""
    if isinstance(node, types.TextStrike):
        inner = _render_rich_text(node.text)
        return f"~~{inner}~~" if inner else ""
    if isinstance(node, types.TextUrl):
        inner = _render_rich_text(node.text)
        url = node.url or ""
        if not inner:
            return url
        return inner if not url or inner == url else f"[{inner}]({url})"
    if isinstance(node, types.TextCustomEmoji):
        return node.alt or ""
    if isinstance(node, types.TextMath):
        return node.source or ""
    if isinstance(node, types.TextEmail):
        return _render_rich_text(node.text) or (node.email or "")
    if isinstance(node, types.TextPhone):
        return _render_rich_text(node.text) or (node.phone or "")
    inner = getattr(node, "text", None)
    return _render_rich_text(inner) if inner is not None else ""


def _render_caption(caption) -> str:
    if caption is None:
        return ""
    parts = [
        _render_rich_text(getattr(caption, "text", None)).strip(),
        _render_rich_text(getattr(caption, "credit", None)).strip(),
    ]
    return "\n".join(part for part in parts if part)


def _render_list_items(items, *, ordered: bool, start: int = 1) -> str:
    lines: list[str] = []
    for index, item in enumerate(items or (), start=start):
        prefix = f"{index}. " if ordered else "- "
        if hasattr(item, "blocks"):
            body = _render_blocks(item.blocks)
        else:
            body = _render_rich_text(getattr(item, "text", None))
        body = body.strip()
        if body:
            lines.append(f"{prefix}{body}")
    return "\n".join(lines)


def _render_table(block) -> str:
    lines: list[str] = []
    title = _render_rich_text(getattr(block, "title", None)).strip()
    if title:
        lines.append(title)
    for row in getattr(block, "rows", None) or ():
        cells = [
            _render_rich_text(getattr(cell, "text", None)).strip()
            for cell in getattr(row, "cells", None) or ()
        ]
        if any(cells):
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def _quote_lines(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _render_block(block) -> str:
    if isinstance(block, types.PageBlockDivider):
        return "---"
    if isinstance(block, types.PageBlockMath):
        return (block.source or "").strip()
    if isinstance(block, types.PageBlockPreformatted):
        code = _render_rich_text(block.text)
        lang = block.language or ""
        return f"```{lang}\n{code}\n```" if code else ""
    if isinstance(block, types.PageBlockList):
        return _render_list_items(block.items, ordered=False)
    if isinstance(block, types.PageBlockOrderedList):
        start = block.start if isinstance(block.start, int) else 1
        return _render_list_items(block.items, ordered=True, start=start)
    if isinstance(block, types.PageBlockTable):
        return _render_table(block)
    if isinstance(block, types.PageBlockBlockquote | types.PageBlockPullquote):
        body = _render_rich_text(block.text).strip()
        caption = _render_rich_text(block.caption).strip()
        quoted = _quote_lines(body) if body else ""
        return "\n".join(part for part in (quoted, caption) if part)
    if isinstance(block, types.PageBlockBlockquoteBlocks):
        body = _render_blocks(block.blocks)
        caption = _render_rich_text(block.caption).strip()
        quoted = _quote_lines(body) if body else ""
        return "\n".join(part for part in (quoted, caption) if part)
    if isinstance(block, types.PageBlockDetails):
        title = _render_rich_text(block.title).strip()
        body = _render_blocks(block.blocks)
        return "\n\n".join(part for part in (title, body) if part)
    if isinstance(block, types.PageBlockCover):
        return _render_block(block.cover)
    if isinstance(block, types.PageBlockCollage | types.PageBlockSlideshow):
        parts = [_render_blocks(block.items), _render_caption(block.caption)]
        return "\n\n".join(part for part in parts if part)
    if isinstance(block, types.PageBlockEmbedPost):
        parts = [_render_blocks(block.blocks), _render_caption(block.caption)]
        return "\n\n".join(part for part in parts if part)
    if hasattr(block, "text"):
        return _render_rich_text(block.text).strip()
    if hasattr(block, "caption"):
        return _render_caption(block.caption)
    return ""


def _render_blocks(blocks) -> str:
    parts = [_render_block(block) for block in blocks or ()]
    return "\n\n".join(part for part in parts if part)


def render_text(rich_message) -> str:
    """Render a Telegram ``RichMessage`` into readable Markdown-flavoured text."""
    if rich_message is None:
        return ""
    return _render_blocks(getattr(rich_message, "blocks", None))


def _document_attachment(document) -> RichAttachment:
    kind = "document"
    name: str | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    for attribute in getattr(document, "attributes", None) or ():
        if isinstance(attribute, types.DocumentAttributeFilename):
            name = attribute.file_name
        elif isinstance(attribute, types.DocumentAttributeVideo):
            kind = (
                "video_note" if getattr(attribute, "round_message", False) else "video"
            )
            duration = getattr(attribute, "duration", None)
            width = getattr(attribute, "w", None)
            height = getattr(attribute, "h", None)
        elif isinstance(attribute, types.DocumentAttributeAudio):
            kind = "voice" if getattr(attribute, "voice", False) else "audio"
            duration = getattr(attribute, "duration", None)
        elif isinstance(attribute, types.DocumentAttributeImageSize):
            width = width or getattr(attribute, "w", None)
            height = height or getattr(attribute, "h", None)
    return RichAttachment(
        media=document,
        kind=kind,
        name=name,
        mime=getattr(document, "mime_type", None),
        size=getattr(document, "size", None),
        duration=duration,
        width=width,
        height=height,
    )


def _photo_attachment(photo) -> RichAttachment:
    best = best_photo_size(photo)
    return RichAttachment(
        media=photo,
        kind="photo",
        name=None,
        mime="image/jpeg",
        size=photo_best_byte_size(photo),
        width=getattr(best, "w", None) if best is not None else None,
        height=getattr(best, "h", None) if best is not None else None,
    )


_ATTACHMENT_FIELDS = {
    types.PageBlockDocument: ("doc", "document_id"),
    types.PageBlockVideo: ("doc", "video_id"),
    types.PageBlockAudio: ("doc", "audio_id"),
    types.PageBlockPhoto: ("photo", "photo_id"),
    types.PageBlockEmbed: ("photo", "poster_photo_id"),
    types.PageBlockEmbedPost: ("photo", "author_photo_id"),
    types.PageRelatedArticle: ("photo", "photo_id"),
    types.TextImage: ("doc", "document_id"),
}


def _collect_block_refs(blocks, refs: list[tuple[str, int]]) -> None:
    for node in blocks or ():
        if isinstance(node, list):
            _collect_block_refs(node, refs)
        elif isinstance(node, TLObject):
            if spec := _ATTACHMENT_FIELDS.get(type(node)):
                kind, key = spec
                value = getattr(node, key)
                optional = isinstance(
                    node,
                    (
                        types.PageBlockEmbed,
                        types.PageBlockEmbedPost,
                        types.PageRelatedArticle,
                    ),
                )
                if value or not optional:
                    refs.append((kind, value))
            _collect_block_refs(vars(node).values(), refs)


def complete_layout(rich) -> bool:
    if rich is None:
        return True
    if rich.part or not rich.blocks:
        return False
    photos = {p.id for p in rich.photos if isinstance(p, types.Photo)}
    docs = {d.id for d in rich.documents if isinstance(d, types.Document)}
    if len(photos) != len(rich.photos) or len(docs) != len(rich.documents):
        return False
    refs: list[tuple[str, int]] = []
    _collect_block_refs(rich.blocks, refs)
    return all(item_id in (docs if kind == "doc" else photos) for kind, item_id in refs)


def extract_attachments(rich_message) -> list[RichAttachment]:
    """Return every photo and document embedded in ``rich_message`` in block order."""
    if rich_message is None:
        return []
    docs = {
        doc.id: doc
        for doc in getattr(rich_message, "documents", None) or ()
        if isinstance(getattr(doc, "id", None), int)
    }
    photos = {
        photo.id: photo
        for photo in getattr(rich_message, "photos", None) or ()
        if isinstance(getattr(photo, "id", None), int)
    }
    if not docs and not photos:
        return []

    refs: list[tuple[str, int]] = []
    _collect_block_refs(getattr(rich_message, "blocks", None), refs)

    seen_docs: set[int] = set()
    seen_photos: set[int] = set()
    ordered: list[RichAttachment] = []
    for ref_kind, ref_id in refs:
        if ref_kind == "doc" and ref_id in docs and ref_id not in seen_docs:
            seen_docs.add(ref_id)
            ordered.append(_document_attachment(docs[ref_id]))
        elif ref_kind == "photo" and ref_id in photos and ref_id not in seen_photos:
            seen_photos.add(ref_id)
            ordered.append(_photo_attachment(photos[ref_id]))

    for doc_id, doc in docs.items():
        if doc_id not in seen_docs:
            ordered.append(_document_attachment(doc))
    for photo_id, photo in photos.items():
        if photo_id not in seen_photos:
            ordered.append(_photo_attachment(photo))
    return ordered
