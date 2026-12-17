"""Turn mapped Telegram post links into private links within a broadcast clone."""

from __future__ import annotations

import copy
import re

from telethon import errors, helpers
from telethon.tl import functions, types

from tgcli import pace, trace
from tgcli.clone import fidelity, progress, send
from tgcli.output import note
from tgcli.tg_errors import NOT_REFUSALS

EDIT_INTERVAL_S = 4.0

_POST = re.compile(
    r"(?<![^\s(\[«])(?:https?://)?t\.me/(?P<peer>c/[0-9]+|[a-z0-9_]+)/(?P<id>[0-9]+)"
    r"(?P<query>\?[a-z0-9_=&%+-]+)?(?=$|[\s,;!\)\]]|\.(?:\s|$))",
    re.I,
)


def rewrite_url(url, source, state, pending=None):
    match = _POST.fullmatch(url)
    if not match:
        return url
    peer = match["peer"].lower()
    aliases = {f"c/{source.id}", (getattr(source, "username", None) or "").lower()}
    aliases.update(
        u.username.lower() for u in getattr(source, "usernames", None) or () if u.active
    )
    if peer not in aliases:
        return url
    if len(match["id"]) > 10:
        return url
    mapped = state.id_map.get(int(match["id"]))
    if not mapped:
        return url
    query = []
    for pair in match["query"][1:].split("&") if match["query"] else ():
        key, _, value = pair.partition("=")
        if key == "comment" and re.fullmatch("[0-9]{1,10}", value):
            comment = state.discussion_id_map.get(int(value))
            if not comment:
                if pending is not None:
                    pending.add(int(value))
                return url
            pair = f"comment={comment}"
        elif key not in ("single", "t"):
            return url
        query.append(pair)
    suffix = "?" + "&".join(query) if query else ""
    return f"https://t.me/c/{state.destination_peer_id}/{mapped}{suffix}"


def rewrite(message, source, state, pending=None):
    if not getattr(message, "entities", None):
        return message
    text = helpers.add_surrogate(message.message or "")
    entities = [copy.copy(e) for e in message.entities or ()]
    changed = False
    for entity in sorted(entities, key=lambda e: e.offset, reverse=True):
        if isinstance(entity, types.MessageEntityTextUrl):
            target = rewrite_url(entity.url, source, state, pending)
            if target != entity.url:
                entity.url = target
                changed = True
        elif isinstance(entity, types.MessageEntityUrl):
            start = entity.offset
            end = start + entity.length
            old = text[start:end]
            new = rewrite_url(old, source, state, pending)
            if new == old:
                continue
            if any(
                start < e.offset < end or start < e.offset + e.length < end
                for e in entities
            ):
                continue
            delta = len(new) - len(old)
            for e in entities:
                if e.offset >= end:
                    e.offset += delta
                elif e.offset <= start and e.offset + e.length >= end:
                    e.length += delta
            text = text[:start] + new + text[end:]
            changed = True
    if not changed:
        return message
    result = copy.copy(message)
    result.message = helpers.del_surrogate(text)
    result.entities = entities
    return result


@trace.timed_clone_stage("links")
async def sync(run, source, destination) -> set[int]:
    state = run.clone_state
    owned = {
        dst: src
        for table in (state.id_map, state.caption_rest_map, state.edit_map)
        for src, dst in table.items()
    }
    if not owned or pace.exhausted():
        return set()
    full = await run.tg(functions.channels.GetFullChannelRequest(destination))
    about = getattr(full.full_chat, "about", None) or ""
    pending: set[int] = set()
    updated = _POST.sub(lambda m: rewrite_url(m[0], source, state, pending), about)
    if updated != about:
        run.audit("clone-sync-about-links", [])
        try:
            await run.paces.send.call(
                lambda: run.tg(
                    functions.messages.EditChatAboutRequest(
                        peer=destination, about=updated
                    )
                )
            )
            progress.confirmed("about", destination.id)
        except errors.ChatAboutNotModifiedError:
            pass
        except NOT_REFUSALS:
            raise
        except errors.RPCError as exc:
            note(f"warning: clone description links unchanged ({exc})")
    edits = pace.Pace(
        EDIT_INTERVAL_S,
        free=0,
        min_interval=EDIT_INTERVAL_S,
        max_interval=pace.SEND_MAX_INTERVAL_S,
        bucket="send",
        account_alias=run.account_alias,
    )
    async for item in run.tg.iter_messages(
        destination, filter=types.InputMessagesFilterUrl(), wait_time=pace.PAGE_WAIT_S
    ):
        if pace.exhausted():
            break
        if item.id not in owned:
            continue
        updated_item = rewrite(item, source, state, pending)
        if updated_item is item:
            continue
        if getattr(item, "rich_message", None) is not None:
            note(
                f"warning: clone not editing links on {item.id} to preserve RichMessage"
            )
            continue
        entities = await send._prepare_entities(run, updated_item.entities)
        if len(entities or ()) != len(updated_item.entities):
            note(
                f"warning: clone not editing links on {item.id} to preserve formatting"
            )
            continue
        preview = None
        if isinstance(item.media, types.MessageMediaWebPage):
            preview = fidelity.inline_input_media(item.media)
            if preview is not None:
                preview.url = rewrite_url(preview.url, source, state)
        request = functions.messages.EditMessageRequest(
            media=preview,
            peer=destination,
            id=item.id,
            message=updated_item.message,
            entities=entities,
            no_webpage=not isinstance(item.media, types.MessageMediaWebPage),
            invert_media=getattr(item, "invert_media", None),
        )

        async def edit(request=request, source_id=owned[item.id]):
            if pace.exhausted():
                return
            run.audit("clone-sync-links", [source_id], dest_id=request.id)
            await run.tg(request)
            progress.confirmed("link", request.id)

        try:
            await edits.call(edit)
        except errors.MessageNotModifiedError:
            pass
        except NOT_REFUSALS:
            raise
        except errors.RPCError as exc:
            note(f"warning: clone links unchanged on {item.id} ({exc})")
    return pending
