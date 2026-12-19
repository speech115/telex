"""Render quote degradations as prefixed body text.

Synchronous and client-free: ``quotes`` decides when a quote cannot stay
native; this module shapes the plan, the body prefix, and the recorded loss.
"""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from typing import cast

from telethon.tl import types

from telex.clone import attribution, replies, transport
from telex.errors import PolicyError

FALLBACK_SOURCE_LABEL = "Переслано от:"


def peer_label(peer, entity, title: str | None = None) -> str:
    if entity is not None:
        return attribution.display_name(entity)
    if title:
        return title
    peer_id = attribution.peer_key(peer)[1]
    return "id unknown" if peer_id is None else f"id {peer_id}"


def fallback_prefix(
    title: str, quote_text: str | None, quote_entities=()
) -> tuple[str, tuple]:
    """Labelled peer line, the quote as a blockquote, then a blank line."""
    quote = quote_text or ""
    head = f"{FALLBACK_SOURCE_LABEL} {title}\n"
    prefix = f"{head}{quote}\n\n"
    entities: tuple = ()
    if quote:
        entities = (
            types.MessageEntityBlockquote(
                offset=attribution.utf16_len(head),
                length=attribution.utf16_len(quote),
            ),
        )
        nested = [
            e
            for e in quote_entities
            if not isinstance(e, types.MessageEntityBlockquote)
            and e.offset >= 0
            and e.length > 0
            and e.offset + e.length <= attribution.utf16_len(quote)
        ]
        _, shifted = attribution.with_prefix(quote, nested, head, entities)
        entities = tuple(shifted or ())
    return prefix, entities


def rich_excerpt(nodes):
    styles = {
        types.TextBold: types.MessageEntityBold,
        types.TextItalic: types.MessageEntityItalic,
        types.TextUnderline: types.MessageEntityUnderline,
        types.TextStrike: types.MessageEntityStrike,
        types.TextFixed: types.MessageEntityCode,
        types.TextSpoiler: types.MessageEntitySpoiler,
    }
    parts = []
    entities = []
    offset = 0

    def append(node):
        nonlocal offset
        if isinstance(node, types.TextConcat):
            for child in node.texts:
                append(child)
            return
        if isinstance(node, types.TextEmpty):
            return
        start = offset
        if isinstance(node, types.TextCustomEmoji):
            value = node.alt
        elif isinstance(node, types.TextMath):
            value = node.source
        else:
            value = getattr(node, "text", None)
        if isinstance(value, str):
            parts.append(value)
            offset += attribution.utf16_len(value)
        elif value is not None:
            append(value)
        else:
            raise PolicyError(f"unsupported rich quote node {type(node).__name__}")
        if offset == start:
            return
        span = (start, offset - start)
        if type(node) in styles:
            entities.append(styles[type(node)](*span))
        elif isinstance(node, types.TextUrl):
            entities.append(types.MessageEntityTextUrl(*span, url=node.url))
        elif isinstance(node, types.TextCustomEmoji):
            entities.append(
                types.MessageEntityCustomEmoji(*span, document_id=node.document_id)
            )
        elif isinstance(node, types.TextMentionName):
            entities.append(types.MessageEntityMentionName(*span, user_id=node.user_id))

    for node in nodes:
        append(node)
    return "".join(parts), sorted(entities, key=lambda e: (e.offset, -e.length))


def fallback_plan(
    messages,
    plan: transport.TransportPlan,
    classified: replies.Classification,
    *,
    reason: str,
    entity=None,
    peer_title: str | None = None,
    placement: int | None = None,
) -> transport.TransportPlan:
    """Rendered fallback body; ``placement`` is the destination thread anchor."""
    header = getattr(messages[0], "reply_to", None)
    forwarded = getattr(header, "reply_from", None)
    name = getattr(forwarded, "from_name", None) or getattr(
        forwarded, "post_author", None
    )
    if name:
        name = " ".join(name.splitlines()).strip()
    title = peer_label(classified.peer, entity, peer_title or name)
    text, entities = (
        rich_excerpt(classified.quote_rich)
        if classified.quote_rich
        else (classified.quote_text, classified.quote_entities)
    )
    prefix, prefix_entities = fallback_prefix(title, text, entities)
    quote_flattened = {
        "id": messages[0].id,
        "peer": attribution.peer_key(classified.peer)[1],
        "reason": reason,
    }
    if classified.quote_rich:
        quote_flattened["quote_rich"] = True
    preview = getattr(header, "reply_media", None)
    if preview is not None:
        quote_flattened["reply_media"] = type(preview).__name__
    return transport.as_reuploaded(
        replace(
            plan,
            reply_to=(
                None
                if placement is None
                else types.InputReplyToMessage(reply_to_msg_id=placement)
            ),
            body_prefix=prefix,
            body_prefix_entities=prefix_entities,
            quote_flattened=quote_flattened,
        )
    )


def apply_body(message, author, plan) -> tuple[str, list | None]:
    return apply_to_text(
        getattr(message, "message", None) or "",
        getattr(message, "entities", None),
        author,
        plan,
    )


def apply_to_text(text, entities, author, plan) -> tuple[str, list | None]:
    """Quote fallback prefix (if any), then author attribution — one UTF-16 path."""
    text, entities = attribution.with_prefix(
        text, entities, plan.body_prefix or "", plan.body_prefix_entities
    )
    return attribution.prefixed(text, entities, author)


def _stale_quote_peer(messages):
    header = getattr(messages[0], "reply_to", None)
    peer = getattr(header, "reply_to_peer_id", None) if header is not None else None
    return None if peer is None else attribution.peer_key(peer)[1]


def drop_stale_quote(messages, plan, error) -> transport.TransportPlan | None:
    """Strip a quote Telegram refuses, keeping the reply link intact.

    A quote carries the parent's text as it read when the quote was made. Edit
    the parent afterwards and the stored fragment no longer matches, so
    re-sending it is rejected with ``QUOTE_TEXT_INVALID`` even though the
    reply target itself is perfectly valid. Dropping the stale fragment keeps
    the reply — and the thread — and reports the loss; keeping it would fail
    the whole batch over one edited word.
    """
    if not str(getattr(error, "message", "") or "").startswith("QUOTE_"):
        return None
    reply_to = plan.reply_to
    if not isinstance(reply_to, types.InputReplyToMessage):
        return None
    if reply_to.quote_text is None and not reply_to.quote_rich:
        return None
    stripped = cast(types.InputReplyToMessage, copy(reply_to))
    stripped.quote_rich = None
    stripped.quote_text = None
    stripped.quote_entities = None
    stripped.quote_offset = None
    return replace(
        plan,
        reply_to=stripped,
        quote_flattened={
            "id": messages[0].id,
            "peer": _stale_quote_peer(messages),
            "reason": "quote-rejected",
        },
    )
