"""Clone batch send execution: forward, snapshot, and reupload orchestration.

RPC send orchestration for a synced batch lives here so the command module
reads as sync glue rather than transfer mechanics.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl import functions, types

from telex import confirm, pace, safety
from telex.clone import (
    attribution,
    capabilities as capabilities_mod,
    fidelity,
    journal,
    quote_fallback,
    quotes,
    reforward,
    reupload,
    snapshot,
    state,
    topics,
    transport,
)
from telex.clone.legs import AnyLeg
from telex.errors import PolicyError
from telex.output import note
from telex.tg_errors import NOT_REFUSALS
from telex.transfer import media_byte_size


class RunPace:
    """Adaptive per-bucket request spacing shared by one sync run."""

    def __init__(self, account_alias: str | None = None) -> None:
        self.forward = pace.Pace(
            pace.SEND_INTERVAL_S,
            min_interval=pace.SEND_MIN_INTERVAL_S,
            max_interval=pace.SEND_MAX_INTERVAL_S,
            per_item_interval=pace.FORWARD_PER_ITEM_S,
            hourly_budget=pace.FORWARD_HOURLY_BUDGET,
            bucket="forward",
            account_alias=account_alias,
        )
        self.send = pace.Pace(
            pace.SEND_INTERVAL_S,
            min_interval=pace.SEND_MIN_INTERVAL_S,
            max_interval=pace.SEND_MAX_INTERVAL_S,
            bucket="send",
            account_alias=account_alias,
        )
        self.media = pace.Pace(
            pace.MEDIA_INTERVAL_S,
            min_interval=pace.MEDIA_MIN_INTERVAL_S,
            max_interval=pace.MEDIA_MAX_INTERVAL_S,
            bucket="media",
            account_alias=account_alias,
        )


@dataclass
class SendRun:
    """What every send of one sync run shares, so each step takes this
    instead of the same eight values one by one."""

    tg: Any
    clone_state: state.CloneState
    account_alias: str
    me: Any
    paces: RunPace
    progress: Any = None
    author_cache: dict = field(default_factory=dict)
    reforward_cache: dict | None = field(default_factory=dict)
    poll_votes: list = field(default_factory=list)
    mention_cache: dict[int, Any] = field(default_factory=dict)
    _warned_mentions: set[int] = field(default_factory=set)
    prefetcher: reupload.MediaPrefetcher | None = None
    capabilities: capabilities_mod.AccountCapabilities = field(init=False)

    def __post_init__(self) -> None:
        self.capabilities = capabilities_mod.load_or_default(self.me)

    def audit(self, action: str, source_ids, **extra) -> None:
        safety.append_audit(
            action,
            self.account_alias,
            {
                "clone_id": self.clone_state.clone_id,
                "source_message_ids": list(source_ids),
                **extra,
            },
        )


FORWARD_BATCH_MAX = 100
ALBUM_MEDIA_CONCURRENCY = 3


@dataclass(frozen=True)
class CaptionRest:
    """What did not fit a post's caption or text, sent after it."""

    message: Any
    text: str
    entities: list | None
    limit: int


def top_msg_id(topic_dest: int | None) -> int | None:
    """The ``top_msg_id`` a send into ``topic_dest`` names: none for General."""
    return None if topic_dest in (None, topics.GENERAL_TOPIC_ID) else topic_dest


async def _all[T](coros: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run ``coros`` concurrently; the first failure is raised as itself."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(coro) for coro in coros]
    except ExceptionGroup as eg:
        for exc in eg.exceptions:
            if isinstance(exc, NOT_REFUSALS):
                raise exc from eg
        raise eg.exceptions[0] from eg
    return [task.result() for task in tasks]


def drops_author(leg: AnyLeg, messages) -> bool:
    """A broadcast clone hides the source-forward header on the channel's own
    posts, but a post that is itself a forward (or carries a widget) keeps
    drop_author=False so Telegram preserves its origin and widget payload.
    """
    return leg.source_kind == "broadcast" and not any(
        getattr(message, "fwd_from", None) is not None
        or isinstance(getattr(message, "media", None), types.MessageMediaWidget)
        for message in messages
    )


def is_silent(messages) -> bool:
    """Whether this batch carries Telegram's silent-delivery flag."""
    return any(bool(getattr(message, "silent", False)) for message in messages)


_REF_MEDIA_ATTRS = {
    types.MessageMediaPhoto: ("photo", types.Photo),
    types.MessageMediaDocument: ("document", types.Document),
}


def _refreshed_object(orig_obj, fresh_obj, obj_cls) -> tuple[Any, bool] | None:
    if (
        not isinstance(orig_obj, obj_cls)
        or not isinstance(fresh_obj, obj_cls)
        or orig_obj.id != fresh_obj.id
        or orig_obj.access_hash != fresh_obj.access_hash
        or not fresh_obj.file_reference
    ):
        return None
    return fresh_obj, fresh_obj.file_reference != orig_obj.file_reference


def _refresh_reference_media(orig_media, fresh_media) -> tuple[Any, bool] | None:
    spec = _REF_MEDIA_ATTRS.get(type(orig_media))
    if spec is None or type(fresh_media) is not type(orig_media):
        return None
    attr, obj_cls = spec
    updated = _refreshed_object(
        getattr(orig_media, attr, None), getattr(fresh_media, attr, None), obj_cls
    )
    if updated is None:
        return None
    fresh_obj, changed = updated
    cloned_media = copy.copy(orig_media)
    setattr(cloned_media, attr, fresh_obj)
    if isinstance(orig_media, types.MessageMediaPhoto):
        orig_video = reupload.live_photo_video(orig_media)
        if orig_video is not None:
            if not bool(getattr(fresh_media, "live_photo", False)):
                return None
            video_updated = _refreshed_object(
                orig_video, getattr(fresh_media, "video", None), types.Document
            )
            if video_updated is None:
                return None
            fresh_video, video_changed = video_updated
            changed = changed or video_changed
            cloned_media.video = fresh_video
            cloned_media.live_photo = True
        elif reupload.is_live_photo(fresh_media):
            return None
    if isinstance(orig_media, types.MessageMediaDocument):
        orig_cover = getattr(orig_media, "video_cover", None)
        if isinstance(orig_cover, types.Photo):
            cover_updated = _refreshed_object(
                orig_cover, getattr(fresh_media, "video_cover", None), types.Photo
            )
            if cover_updated is None:
                return None
            fresh_cover, cover_changed = cover_updated
            changed = changed or cover_changed
            cloned_media.video_cover = fresh_cover
    return _input_media_from(cloned_media), changed


def _stored_album_media(stored, uploaded_media):
    input_media = _input_media_from(stored)
    if (
        isinstance(uploaded_media, types.InputMediaUploadedPhoto)
        and uploaded_media.live_photo
    ):
        if not isinstance(input_media, types.InputMediaPhoto) or not isinstance(
            input_media.id, types.InputPhoto
        ):
            raise PolicyError(
                "clone live photo album upload returned no reusable stored photo"
            )
        if input_media.video is None:
            if not isinstance(uploaded_media.video, types.InputDocument):
                raise PolicyError(
                    "clone live photo album upload lost its motion video reference"
                )
            input_media.live_photo = True
            input_media.video = uploaded_media.video
    input_media.spoiler = uploaded_media.spoiler
    if isinstance(uploaded_media, types.InputMediaUploadedDocument) and isinstance(
        input_media, types.InputMediaDocument
    ):
        if input_media.video_cover is None:
            input_media.video_cover = uploaded_media.video_cover
        if input_media.video_timestamp is None:
            input_media.video_timestamp = uploaded_media.video_timestamp
    return input_media


async def _refresh_batch_media(tg, source, messages) -> dict[int, Any] | None:
    transfer_messages = [m for m in messages if _needs_transfer(m)]
    if source is None or not transfer_messages:
        return None
    try:
        raw = await tg.get_messages(source, ids=[m.id for m in transfer_messages])
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError:
        return None
    fetched = raw if isinstance(raw, (list, tuple)) else (raw,)
    by_id = {item.id: item for item in fetched if getattr(item, "id", None) is not None}
    refreshed: dict[int, Any] = {}
    changed = False
    for original in transfer_messages:
        fresh = by_id.get(original.id)
        if fresh is None:
            return None
        if getattr(fresh, "noforwards", False):
            if reupload.is_live_photo(getattr(original, "media", None)):
                raise PolicyError(
                    f"clone source message {original.id} is a protected live "
                    "photo and cannot be copied without bypassing content "
                    "protection"
                )
            return None
        updated = _refresh_reference_media(
            getattr(original, "media", None), getattr(fresh, "media", None)
        )
        if updated is None:
            return None
        input_media, item_changed = updated
        changed = changed or item_changed
        refreshed[original.id] = input_media
    return refreshed if changed else None


def _skip_media_retry(exc, reply_to, messages):
    if isinstance(exc, telethon_errors.ChatForwardsRestrictedError):
        return True
    if reply_to is not None and (
        isinstance(exc, quotes.FOREIGN_PEER_SEND_ERRORS)
        or quotes.is_foreign_message_refusal(exc)
        or str(getattr(exc, "message", "")).startswith("QUOTE_")
    ):
        return True
    return not any(
        _needs_transfer(m) or isinstance(m.media, types.MessageMediaWebPage)
        for m in messages
    )


async def reupload_batch(
    run: SendRun,
    destination,
    messages,
    random_ids,
    reply_to,
    author,
    plan,
    *,
    source=None,
    by_reference=False,
    overflow,
    leg: AnyLeg | None = None,
):
    tg = run.tg
    source_ids = [m.id for m in messages]
    reupload.ensure_live_photo_allowed(messages, source=source)
    has_live_photo = any(
        reupload.is_live_photo(getattr(m, "media", None)) for m in messages
    )
    if by_reference:
        file_ref_errors = (
            telethon_errors.FileReferenceExpiredError,
            telethon_errors.FileReferenceInvalidError,
        )
        run.audit("clone-sync-reupload", source_ids)
        refreshed_inputs: dict[int, Any] = {}

        async def referenced_media(message, album):
            return refreshed_inputs.get(message.id) or await _referenced(message)

        refusal: telethon_errors.RPCError | None = None
        for attempt in range(2):
            try:
                return await _send(
                    run,
                    destination,
                    messages,
                    random_ids,
                    reply_to,
                    author,
                    plan,
                    referenced_media,
                    overflow,
                    leg=leg,
                )
            except NOT_REFUSALS:
                raise
            except telethon_errors.RPCError as exc:
                if has_live_photo and isinstance(
                    exc, telethon_errors.ChatForwardsRestrictedError
                ):
                    raise PolicyError(
                        f"clone source message(s) {source_ids} contain a protected "
                        "live photo and cannot be copied without bypassing content "
                        "protection"
                    ) from exc
                if _skip_media_retry(exc, reply_to, messages):
                    raise
                refusal = exc
                if attempt > 0 or not isinstance(exc, file_ref_errors):
                    break
                updated = await _refresh_batch_media(tg, source, messages)
                if not updated:
                    break
                refreshed_inputs = updated
        expired = await reupload.expired_preview(tg, source, messages, refusal)
        if expired is not None:
            return await _send(
                run,
                destination,
                [expired],
                random_ids,
                reply_to,
                author,
                plan,
                referenced_media,
                overflow,
                leg=leg,
            )
        note(
            f"warning: clone media by reference refused ({refusal}); reuploading "
            f"source message(s) {source_ids}"
        )
    downloads, live_videos = await _download_pending(run, messages, source, leg)
    if not by_reference:
        run.audit("clone-sync-reupload", source_ids)

    async def uploaded(message, album):
        inline = fidelity.inline_input_media(getattr(message, "media", None))
        if inline is not None:
            return inline
        media = await reupload.uploaded_media(
            tg,
            message,
            downloads[message.id],
            run.progress,
            destination=destination,
            source=source,
            live_video_path=live_videos.get(message.id),
        )
        if not album:
            return media
        stored = await tg(
            functions.messages.UploadMediaRequest(peer=destination, media=media)
        )
        return _stored_album_media(stored, media)

    return await _send(
        run,
        destination,
        messages,
        random_ids,
        reply_to,
        author,
        plan,
        uploaded,
        overflow,
        parallel_album=True,
        leg=leg,
    )


async def _download_pending(run, messages, source, leg):
    try:
        return await _download(run, messages, source)
    except pace.CapReached:
        if leg is not None:
            journal.settle(run.clone_state, leg)
            state.save(run.clone_state)
        raise


async def _download(
    run: SendRun, messages, source
) -> tuple[dict[int, Any], dict[int, Any]]:
    """Each message's media file (and any Live Photo motion clip) for a
    reupload, by message id: prefetched, cached or downloaded, at most
    ``ALBUM_MEDIA_CONCURRENCY`` at a time. Refused before any download if one
    exceeds the account's upload limit."""
    transfer_messages = [message for message in messages if _needs_transfer(message)]
    live_video_docs: dict[int, types.Document] = {}
    for message in transfer_messages:
        size = media_byte_size(message)
        if size is not None and size > run.capabilities.max_file_bytes:
            raise PolicyError(
                f"clone source message {message.id} media ({size} bytes) exceeds "
                f"account upload limit ({run.capabilities.max_file_bytes} bytes)"
            )
        video = reupload.live_photo_video(
            getattr(message, "media", None), message_id=message.id
        )
        if video is not None:
            video_size = getattr(video, "size", None)
            if (
                isinstance(video_size, int)
                and video_size > run.capabilities.max_file_bytes
            ):
                raise PolicyError(
                    f"clone source message {message.id} live photo video "
                    f"({video_size} bytes) exceeds account upload limit "
                    f"({run.capabilities.max_file_bytes} bytes)"
                )
            live_video_docs[message.id] = video
    if not transfer_messages:
        return {}, {}
    cache = reupload.ensure_cache_dir(run.clone_state)
    semaphore = asyncio.Semaphore(ALBUM_MEDIA_CONCURRENCY)

    async def fetch(message):
        if run.prefetcher is not None:
            prefetched = await run.prefetcher.wait_for(message.id)
            if prefetched is not None:
                return prefetched
        if (cached := reupload.cached_download(message, cache)) is not None:
            return cached
        async with semaphore:
            await run.paces.media.wait()
            return await reupload.download_for_reupload(
                run.tg, message, cache, run.progress, source=source
            )

    async def fetch_live_video(message, video: types.Document):
        cached = reupload.cached_live_photo_video(message, video, cache)
        if cached is not None:
            return cached
        async with semaphore:
            await run.paces.media.wait()
            return await reupload.download_live_photo_video(
                run.tg, message, video, cache, run.progress, source=source
            )

    live_messages = [
        message for message in transfer_messages if message.id in live_video_docs
    ]
    fetches = [fetch(message) for message in transfer_messages] + [
        fetch_live_video(message, live_video_docs[message.id])
        for message in live_messages
    ]
    results = [await fetches[0]] if len(fetches) == 1 else await _all(fetches)
    split = len(transfer_messages)
    primary = {
        message.id: file
        for message, file in zip(transfer_messages, results[:split], strict=True)
    }
    videos = {
        message.id: file
        for message, file in zip(live_messages, results[split:], strict=True)
    }
    return primary, videos


def _needs_transfer(message) -> bool:
    media = getattr(message, "media", None)
    return fidelity.media_policy(media) == fidelity.MediaPolicy.NATIVE_UPLOAD


def _has_media(message) -> bool:
    media = getattr(message, "media", None)
    return _needs_transfer(message) or fidelity.inline_input_media(media) is not None


def _input_media_from(media, *, message_id: int | None = None):
    """Build ``InputMedia`` from ``media``, preserving Live Photo metadata on
    ``MessageMediaPhoto`` and video cover/timestamp on ``MessageMediaDocument``
    that Telethon's ``get_input_media`` omits."""
    input_media = telethon_utils.get_input_media(media)
    if isinstance(media, types.MessageMediaPhoto) and isinstance(
        input_media, types.InputMediaPhoto
    ):
        video = reupload.live_photo_video(media, message_id=message_id)
        if video is not None:
            input_video = telethon_utils.get_input_document(video)
            if not isinstance(input_video, types.InputDocument):
                raise PolicyError(
                    f"clone source message {message_id} live photo video is not "
                    "a reusable document"
                )
            input_media.live_photo = True
            input_media.video = input_video
    if isinstance(media, types.MessageMediaDocument) and isinstance(
        input_media, types.InputMediaDocument
    ):
        cover = getattr(media, "video_cover", None)
        if isinstance(cover, types.Photo):
            input_media.video_cover = telethon_utils.get_input_photo(cover)
        elif isinstance(cover, types.InputPhoto):
            input_media.video_cover = cover
        timestamp = getattr(media, "video_timestamp", None)
        if timestamp is not None:
            input_media.video_timestamp = timestamp
    return input_media


async def _referenced(message):
    inline = fidelity.inline_input_media(getattr(message, "media", None))
    if inline is not None:
        return inline
    return _input_media_from(message.media, message_id=message.id)


async def _resolve_mention_user(run: SendRun, user_id: int):
    if user_id in run.mention_cache:
        return run.mention_cache[user_id]
    if getattr(run.me, "id", None) == user_id:
        resolved = types.InputUserSelf()
        run.mention_cache[user_id] = resolved
        return resolved
    try:
        peer = await run.tg.get_input_entity(types.PeerUser(user_id))
    except NOT_REFUSALS:
        raise
    except Exception:
        peer = None
    if isinstance(peer, types.InputPeerSelf):
        resolved = types.InputUserSelf()
    elif isinstance(peer, types.InputPeerUser):
        resolved = types.InputUser(user_id=peer.user_id, access_hash=peer.access_hash)
    elif isinstance(peer, (types.InputUser, types.InputUserSelf)):
        resolved = peer
    else:
        resolved = None
    run.mention_cache[user_id] = resolved
    return resolved


def _warn_unresolved_mentions(
    run: SendRun, message_id: int | None, user_ids: list[int]
) -> None:
    if message_id is not None:
        if message_id in run._warned_mentions:
            return
        run._warned_mentions.add(message_id)
    unique_ids = sorted(set(user_ids))
    count = len(user_ids)
    prefix = (
        f"warning: clone source message {message_id}"
        if message_id is not None
        else "warning: clone"
    )
    note(
        f"{prefix}: {count} user mention(s) for unresolved user(s) "
        f"{unique_ids} sent as plain text"
    )


async def _prepare_entities(run: SendRun, entities, *, message_id: int | None = None):
    """Convert mention entities to InputMessageEntityMentionName; drop server-only."""
    if not entities:
        return entities
    prepared = []
    unresolved_mentions: list[int] = []
    for entity in entities:
        policy = fidelity.ENTITY_POLICY.get(type(entity), fidelity.EntityPolicy.NATIVE)
        if policy == fidelity.EntityPolicy.SERVER_ONLY:
            continue
        if isinstance(entity, types.MessageEntityMentionName):
            input_user = await _resolve_mention_user(run, entity.user_id)
            if input_user is not None:
                prepared.append(
                    types.InputMessageEntityMentionName(
                        offset=entity.offset,
                        length=entity.length,
                        user_id=input_user,
                    )
                )
            else:
                unresolved_mentions.append(entity.user_id)
            continue
        prepared.append(entity)
    if unresolved_mentions:
        _warn_unresolved_mentions(run, message_id, unresolved_mentions)
    return prepared or None


async def _send(
    run: SendRun,
    destination,
    messages,
    random_ids,
    reply_to,
    author,
    plan,
    media_for,
    overflow,
    *,
    parallel_album: bool = False,
    leg: AnyLeg | None = None,
):
    """One SendMessage/SendMedia/SendMultiMedia for the batch; ``media_for``
    turns a source message into the InputMedia this send carries."""
    if len(messages) == 1:
        message = messages[0]
        media = getattr(message, "media", None)
        text, entities = quote_fallback.apply_body(message, author, plan)
        entities = await _prepare_entities(run, entities, message_id=message.id)
        invert_media = True if getattr(message, "invert_media", False) else None
        silent = True if getattr(message, "silent", False) else None
        effect = getattr(message, "effect", None)
        if not _has_media(message):
            rich_users = None
            mention_ids = fidelity.rich_mention_user_ids(message)
            if mention_ids:
                rich_users = []
                for user_id in mention_ids:
                    resolved_user = await _resolve_mention_user(run, user_id)
                    if resolved_user is None:
                        raise PolicyError(
                            f"cannot resolve RichMessage mention user {user_id} "
                            f"for source message {message.id}"
                        )
                    rich_users.append(resolved_user)
            request = functions.messages.SendMessageRequest(
                rich_message=fidelity.input_rich(message, users=rich_users),
                peer=destination,
                message=text,
                random_id=random_ids[0],
                reply_to=reply_to,
                entities=entities,
                no_webpage=not isinstance(media, types.MessageMediaWebPage)
                or isinstance(media.webpage, types.WebPageEmpty),
                silent=silent,
                invert_media=invert_media,
                effect=effect,
            )
            return await _send_fitting_text(run, request, message, overflow, leg=leg)
        request = functions.messages.SendMediaRequest(
            peer=destination,
            message=text,
            random_id=random_ids[0],
            reply_to=reply_to,
            entities=entities,
            media=await media_for(message, False),
            silent=silent,
            invert_media=invert_media,
            effect=effect,
        )
        return await _send_fitting_captions(run, request, messages, overflow, leg=leg)
    for message in messages:
        if not _has_media(message):
            raise PolicyError(f"clone album item is not reconstructable: {message.id}")
    semaphore = asyncio.Semaphore(ALBUM_MEDIA_CONCURRENCY)

    async def item(index: int) -> types.InputSingleMedia:
        message = messages[index]
        text, entities = quote_fallback.apply_body(
            message, author if index == 0 else None, plan
        )
        entities = await _prepare_entities(run, entities, message_id=message.id)
        async with semaphore:
            media = await media_for(message, True)
        return types.InputSingleMedia(
            media=media, random_id=random_ids[index], message=text, entities=entities
        )

    indexes = range(len(messages))
    if parallel_album:
        multi_media = await _all(item(index) for index in indexes)
    else:
        multi_media = [await item(index) for index in indexes]
    invert_media = (
        True if any(getattr(m, "invert_media", False) for m in messages) else None
    )
    silent = True if is_silent(messages) else None
    effect = getattr(messages[0], "effect", None)
    request = functions.messages.SendMultiMediaRequest(
        peer=destination,
        multi_media=multi_media,
        reply_to=reply_to,
        silent=silent,
        invert_media=invert_media,
        effect=effect,
    )
    return await _send_fitting_captions(run, request, messages, overflow, leg=leg)


CAPTION_LIMIT = capabilities_mod.DEFAULT_CAPTION_LIMIT
MESSAGE_LIMIT = capabilities_mod.DEFAULT_MESSAGE_LIMIT


async def _send_fitting_text(
    run: SendRun,
    request: functions.messages.SendMessageRequest,
    message,
    overflow,
    *,
    leg: AnyLeg | None = None,
):
    """Send text ``request``; on MESSAGE_TOO_LONG split at account text limit."""
    limit = run.capabilities.message_limit
    try:
        return await _send_without_unavailable_emoji(run, request, [message])
    except telethon_errors.MessageTooLongError:
        if request.rich_message is not None:
            raise
        body_len = attribution.utf16_len(request.message or "")
        if body_len <= limit and limit > MESSAGE_LIMIT:
            limit = MESSAGE_LIMIT
        if body_len <= limit:
            raise
    run.audit("clone-sync-text-fallback", [message.id])
    orig_text, orig_entities = request.message, request.entities
    request.message, request.entities, rest, rest_entities = split_caption(
        orig_text, orig_entities, limit=limit
    )
    if rest and leg is not None:
        journal.mark_rest_pending(run.clone_state, leg, {message.id: limit})
    try:
        response = await _send_without_unavailable_emoji(run, request, [message])
    except telethon_errors.MessageTooLongError:
        if limit <= MESSAGE_LIMIT:
            raise
        limit = MESSAGE_LIMIT
        request.message, request.entities, rest, rest_entities = split_caption(
            orig_text, orig_entities, limit=limit
        )
        if rest and leg is not None:
            journal.mark_rest_pending(run.clone_state, leg, {message.id: limit})
        response = await _send_without_unavailable_emoji(run, request, [message])
    if rest:
        overflow.append(CaptionRest(message, rest, rest_entities, limit))
    return response


async def _send_fitting_captions(
    run: SendRun, request, messages, overflow, *, leg: AnyLeg | None = None
):
    """Send ``request``; on MEDIA_CAPTION_TOO_LONG split every caption past
    the account's caption limit, keep the head as the caption, retry once, and
    append a ``CaptionRest`` for each to ``overflow``."""
    bodies = getattr(request, "multi_media", None) or [request]
    limit = run.capabilities.caption_limit
    try:
        return await _send_without_unavailable_emoji(run, request, messages)
    except telethon_errors.MediaCaptionTooLongError:
        long_ones = [
            (message, body)
            for message, body in zip(messages, bodies, strict=True)
            if attribution.utf16_len(body.message or "") > limit
        ]
        if not long_ones and limit > CAPTION_LIMIT:
            limit = CAPTION_LIMIT
            long_ones = [
                (message, body)
                for message, body in zip(messages, bodies, strict=True)
                if attribution.utf16_len(body.message or "") > limit
            ]
        if not long_ones:
            raise
    run.audit("clone-sync-caption-fallback", [message.id for message, _ in long_ones])
    rests = []
    for message, body in long_ones:
        body.message, body.entities, rest, rest_entities = split_caption(
            body.message, body.entities, limit=limit
        )
        if rest:
            rests.append(CaptionRest(message, rest, rest_entities, limit))
    if rests and leg is not None:
        journal.mark_rest_pending(
            run.clone_state, leg, {item.message.id: item.limit for item in rests}
        )
    response = await _send_without_unavailable_emoji(run, request, messages)
    overflow.extend(rests)
    return response


def split_caption(
    text: str, entities, *, limit: int = CAPTION_LIMIT
) -> tuple[str, list | None, str, list | None]:
    """``text``, longer than ``limit``, split into a head that fits it
    and the rest, each with the entities inside it, offsets rebased.

    The head ends at the last line break in its second half, else the last
    space there, else at the limit; whitespace at the seam is dropped. Counted
    in UTF-16 units, as Telegram counts; a surrogate pair is never split.
    """
    end = 0
    units = 0
    for char in text:
        width = attribution.utf16_len(char)
        if units + width > limit:
            break
        units += width
        end += 1
    window = text[:end]
    floor = end // 2
    for separator in ("\n", " "):
        at = window.rfind(separator)
        if at > floor and window[:at].strip():
            end = at
            break
    head = text[:end].rstrip() or text[:end]
    rest = text[end:].lstrip()
    head_end = attribution.utf16_len(head)
    rest_start = attribution.utf16_len(text) - attribution.utf16_len(rest)
    if entities is None:
        return head, None, rest, None
    head_entities, rest_entities = [], []
    for entity in entities:
        stop = entity.offset + entity.length
        if entity.offset < head_end:
            clipped = copy.copy(entity)
            clipped.length = min(stop, head_end) - entity.offset
            head_entities.append(clipped)
        if stop > rest_start:
            moved = copy.copy(entity)
            moved.offset = max(entity.offset, rest_start) - rest_start
            moved.length = stop - rest_start - moved.offset
            rest_entities.append(moved)
    return head, head_entities, rest, rest_entities


def slice_rest_tail(text: str, entities, offset: int) -> tuple[str, list | None]:
    """Return ``text[offset:]`` with UTF-16 entities rebased to the tail."""
    if offset <= 0:
        return text, entities
    tail = text[offset:]
    if not tail:
        return "", None
    if entities is None:
        return tail, None
    tail_start = attribution.utf16_len(text) - attribution.utf16_len(tail)
    tail_entities = []
    for entity in entities:
        stop = entity.offset + entity.length
        if stop > tail_start:
            moved = copy.copy(entity)
            moved.offset = max(entity.offset, tail_start) - tail_start
            moved.length = stop - tail_start - moved.offset
            tail_entities.append(moved)
    return tail, tail_entities


async def send_caption_rests(
    run: SendRun,
    destination,
    leg: AnyLeg,
    overflow: list[CaptionRest],
    destination_of,
    threaded,
    *,
    topic_dest: int | None = None,
    edit_ts: int | None = None,
    start_offset: int = 0,
):
    """Send each overflow continuation right after its post, splitting further
    if a continuation still exceeds the account's message text limit."""
    if not overflow:
        return
    run.audit("clone-sync-caption-rest", [item.message.id for item in overflow])
    text_limit = run.capabilities.message_limit
    for item in overflow:
        message, full_text, full_entities = item.message, item.text, item.entities
        origin_limit = item.limit
        destination_id = destination_of[message.id]
        rest_reply = None
        if threaded or topic_dest is not None:
            rest_reply = types.InputReplyToMessage(reply_to_msg_id=destination_id)
            if topic_dest is not None:
                rest_reply = topics.place(rest_reply, topic_dest)
        current_offset = start_offset if len(overflow) == 1 else 0
        remaining, remaining_entities = slice_rest_tail(
            full_text, full_entities, current_offset
        )
        while remaining:
            chunk = remaining
            chunk_entities = remaining_entities
            next_remaining = ""
            next_entities = None
            if attribution.utf16_len(chunk) > text_limit:
                chunk, chunk_entities, next_remaining, next_entities = split_caption(
                    chunk, chunk_entities, limit=text_limit
                )
            next_offset = (
                len(full_text) - len(next_remaining) if next_remaining else None
            )
            random_id = confirm.random_id()
            silent = True if getattr(message, "silent", False) else None
            request = functions.messages.SendMessageRequest(
                peer=destination,
                message=chunk,
                random_id=random_id,
                reply_to=rest_reply,
                no_webpage=True,
                silent=silent,
                entities=chunk_entities,
            )
            journal.begin(
                run.clone_state,
                leg,
                "rest",
                [message.id],
                random_ids=[random_id],
                rest_limits={message.id: origin_limit},
                edit_ts=edit_ts,
                rest_offset=current_offset if current_offset > 0 else None,
                next_rest_offset=next_offset,
            )
            try:
                response = await _send_without_unavailable_emoji(
                    run, request, [message]
                )
            except telethon_errors.MessageTooLongError:
                if attribution.utf16_len(chunk) <= MESSAGE_LIMIT:
                    note(
                        f"warning: clone source message {message.id}: caption past "
                        f"{origin_limit} characters was split and its rest was not "
                        f"sent; the post is message {destination_id}"
                    )
                    raise
                text_limit = MESSAGE_LIMIT
                chunk, chunk_entities, next_remaining, next_entities = split_caption(
                    remaining, remaining_entities, limit=MESSAGE_LIMIT
                )
                next_offset = (
                    len(full_text) - len(next_remaining) if next_remaining else None
                )
                journal.update_rest_next_offset(run.clone_state, leg, next_offset)
                request.message = chunk
                request.entities = chunk_entities
                response = await _send_without_unavailable_emoji(
                    run, request, [message]
                )
            except Exception:
                note(
                    f"warning: clone source message {message.id}: caption past "
                    f"{origin_limit} characters was split and its rest was not sent; "
                    f"the post is message {destination_id}"
                )
                raise
            [rest_id] = confirm.confirmed_ids(
                response, [random_id], what="the caption rest"
            )
            leg.record_raw_caption_rest(message.id, rest_id)
            if next_offset is not None:
                journal.set_pending_rests(
                    run.clone_state,
                    leg,
                    {message.id: origin_limit},
                    edit_ts=edit_ts,
                    rest_offset=next_offset,
                )
            else:
                journal.settle(run.clone_state, leg)
            state.save(run.clone_state)
            note(
                f"warning: clone source message {message.id}: caption past "
                f"{origin_limit} characters (longer needs Premium) continues in "
                f"message {rest_id}"
            )
            remaining = next_remaining
            remaining_entities = next_entities
            current_offset = next_offset or 0


def _is_effect_chat_invalid(exc: telethon_errors.RPCError) -> bool:
    return str(getattr(exc, "message", "") or "").upper() == "EFFECT_CHAT_INVALID"


async def _send_request(run: SendRun, request, messages):
    """Send ``request``; on EFFECT_CHAT_INVALID drop ``effect`` and retry once
    with the same random_id(s), letting floods and other errors propagate."""
    try:
        return await run.paces.send.call(lambda: run.tg(request))
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as exc:
        effect = getattr(request, "effect", None)
        if effect is None or not _is_effect_chat_invalid(exc):
            raise
    source_ids = [message.id for message in messages]
    retry = copy.copy(request)
    retry.effect = None
    run.audit("clone-sync-effect-fallback", source_ids, effect=effect)
    response = await run.paces.send.call(lambda: run.tg(retry))
    note(
        f"warning: clone source message(s) {source_ids}: message effect {effect} "
        "not supported in destination chat; sent without effect"
    )
    return response


def _warn_non_premium_custom_emoji(run: SendRun, request, messages) -> None:
    if run.capabilities.custom_emoji_allowed:
        return
    bodies = getattr(request, "multi_media", None) or [request]
    affected: list[int] = []
    total = 0
    for message, body in zip(messages, bodies, strict=True):
        count = sum(
            1
            for entity in body.entities or ()
            if isinstance(entity, types.MessageEntityCustomEmoji)
        )
        if count:
            affected.append(message.id)
            total += count
    if total:
        note(
            f"warning: clone source message(s) {affected}: {total} custom emoji "
            "sent by non-Premium account; non-free custom emoji render as plain text"
        )


async def _send_without_unavailable_emoji(run: SendRun, request, messages):
    """Send ``request``; on DOCUMENT_INVALID drop the custom emoji Telegram can
    no longer resolve and retry once. Their Unicode text stays, so the copy
    loses only the custom look. If none proves unavailable, the error stands."""
    tg = run.tg
    bodies = getattr(request, "multi_media", None) or [request]
    try:
        response = await _send_request(run, request, messages)
    except telethon_errors.DocumentInvalidError:
        wanted = {
            entity.document_id
            for body in bodies
            for entity in body.entities or ()
            if isinstance(entity, types.MessageEntityCustomEmoji)
        }
        unavailable = await _unavailable_emoji(tg, wanted) if wanted else set()
        if not unavailable:
            raise
    else:
        _warn_non_premium_custom_emoji(run, request, messages)
        return response
    dropped = {}
    for message, body in zip(messages, bodies, strict=True):
        kept = [
            entity
            for entity in body.entities or ()
            if not isinstance(entity, types.MessageEntityCustomEmoji)
            or entity.document_id not in unavailable
        ]
        if len(kept) != len(body.entities or ()):
            dropped[message.id] = len(body.entities) - len(kept)
        body.entities = kept
    run.audit("clone-sync-emoji-fallback", dropped, document_ids=sorted(unavailable))
    response = await _send_request(run, request, messages)
    for message_id, count in dropped.items():
        note(
            f"warning: clone source message {message_id}: {count} unavailable "
            "custom emoji sent as plain text"
        )
    _warn_non_premium_custom_emoji(run, request, messages)
    return response


async def _unavailable_emoji(tg, document_ids) -> set[int]:
    """Emoji whose document is gone or whose set answers STICKERSET_INVALID."""
    documents = await tg(
        functions.messages.GetCustomEmojiDocumentsRequest(
            document_id=sorted(document_ids)
        )
    )
    unavailable = set(document_ids) - {
        document.id for document in documents if isinstance(document, types.Document)
    }
    sets = {}
    for document in documents:
        for attribute in getattr(document, "attributes", ()):
            if not isinstance(attribute, types.DocumentAttributeCustomEmoji):
                continue
            stickerset = attribute.stickerset
            if isinstance(stickerset, types.InputStickerSetID):
                _, members = sets.setdefault(stickerset.id, (stickerset, []))
                members.append(document.id)
    for stickerset, members in sets.values():
        try:
            await tg(functions.messages.GetStickerSetRequest(stickerset, hash=0))
        except telethon_errors.StickersetInvalidError:
            unavailable.update(members)
    return unavailable


def _settle(run: SendRun, leg: AnyLeg, response, random_ids, what, record):
    """The one tail of every send: confirm what Telegram made, record it,
    clear the send intent and save, in that order (a crash before the save
    leaves the intent for ``journal.guard_tail`` to adopt)."""
    destination_ids = confirm.confirmed_ids(response, random_ids, what=what)
    record(destination_ids)
    journal.settle(run.clone_state, leg)
    state.save(run.clone_state)
    return destination_ids


async def _author_of(run: SendRun, source, leg: AnyLeg, message):
    forwarded = getattr(message, "fwd_from", None) is not None
    if leg.source_kind == "broadcast" and forwarded:
        return await attribution.forwarded_author_of(run.tg, message, run.author_cache)
    return await attribution.author_of(
        run.tg, source, message, run.me, run.author_cache
    )


async def _recover_pending_rests(
    run: SendRun,
    source,
    destination,
    leg: AnyLeg,
    messages,
    plan,
    existing_dests,
    *,
    threaded: bool,
    topic_dest: int | None,
    final_cursor: int,
) -> None:
    clone_state = run.clone_state
    pending = clone_state.send_intents.get(leg.kind)
    recorded_limits = (
        pending.get("rest_limits")
        if pending is not None and pending.get("kind") == "pending_rest"
        else None
    )
    rest_offset = (
        int(pending.get("rest_offset") or 0)
        if pending is not None and pending.get("kind") == "pending_rest"
        else 0
    )
    author = (
        await _author_of(run, source, leg, messages[0])
        if plan.needs_author and recorded_limits
        else None
    )
    recovered: list[CaptionRest] = []
    if recorded_limits:
        for idx, message in enumerate(messages):
            raw_limit = recorded_limits.get(str(message.id))
            if raw_limit is None or (
                rest_offset == 0 and leg.caption_rest_for_raw(message.id) is not None
            ):
                continue
            body_text, body_entities = quote_fallback.apply_body(
                message, author if idx == 0 else None, plan
            )
            body_entities = await _prepare_entities(
                run, body_entities, message_id=message.id
            )
            limit = int(raw_limit)
            if attribution.utf16_len(body_text or "") > limit:
                _, _, rest, rest_entities = split_caption(
                    body_text, body_entities, limit=limit
                )
                if rest:
                    recovered.append(CaptionRest(message, rest, rest_entities, limit))
    await send_caption_rests(
        run,
        destination,
        leg,
        recovered,
        existing_dests,
        threaded=threaded,
        topic_dest=topic_dest,
        start_offset=rest_offset,
    )
    journal.settle(clone_state, leg)
    leg.cursor = max(leg.cursor, final_cursor)
    state.save(clone_state)


def _forward_refusal_reason(exc: telethon_errors.RPCError) -> str:
    raw = str(getattr(exc, "message", "") or "").strip()
    if raw and raw.upper() not in {"BAD_REQUEST", "FORBIDDEN", "RPC_ERROR"}:
        return raw
    return type(exc).__name__


async def _send_snapshot(
    run: SendRun,
    source,
    destination,
    leg: AnyLeg,
    message,
    random_id: int,
    reply_to,
    author,
    plan,
    overflow: list[CaptionRest],
    *,
    silent: bool | None,
    refusal_reason: str | None = None,
):
    rendered_text, rendered_entities, poll_marker = await snapshot.render(
        run.tg,
        message,
        peer=source,
        account_alias=run.account_alias,
    )
    if refusal_reason is not None:
        rendered_text = (
            f"{rendered_text}\nПересылка отклонена Telegram ({refusal_reason})."
        )
    if poll_marker is not None:
        run.poll_votes.append(poll_marker)
    text, entities = quote_fallback.apply_to_text(
        rendered_text, rendered_entities, author, plan
    )
    entities = await _prepare_entities(run, entities, message_id=message.id)
    journal.begin(
        run.clone_state,
        leg,
        "batch",
        [message.id],
        random_ids=[random_id],
    )
    run.audit("clone-sync-snapshot", [message.id])
    return await _send_fitting_text(
        run,
        functions.messages.SendMessageRequest(
            peer=destination,
            message=text,
            random_id=random_id,
            reply_to=reply_to,
            no_webpage=True,
            silent=silent,
            entities=entities,
        ),
        message,
        overflow,
        leg=leg,
    )


async def check_interactive_delivery(
    tg, destination, response, random_ids, digest, source_message, leg
):
    if digest is None:
        return
    [dest_id] = confirm.confirmed_ids(response, random_ids)
    copied = await tg.get_messages(destination, ids=[dest_id])
    if (
        not isinstance(copied, (list, tuple))
        or len(copied) != 1
        or getattr(copied[0], "id", None) != dest_id
        or not journal.matches_delivery(
            copied[0], leg.clone_state.send_intents[leg.kind], leg.source_peer_id
        )
    ):
        media_kind = (
            "reply preview"
            if getattr(getattr(source_message, "reply_to", None), "reply_media", None)
            else type(getattr(source_message, "media", None)).__name__
        )
        raise PolicyError(
            f"forwarded {media_kind} {source_message.id} does not match "
            f"destination {dest_id}"
        )


async def check_rich_delivery(
    tg, destination, response, random_ids, digest, source_ids
):
    if digest is None:
        return
    ids = [source_ids] if isinstance(source_ids, int) else list(source_ids)
    label = f"RichMessage {ids[0]}" if len(ids) == 1 else f"RichMessage album {ids}"
    dest_ids = confirm.confirmed_ids(response, random_ids)
    dest_label = str(dest_ids[0]) if len(dest_ids) == 1 else str(dest_ids)
    if len(dest_ids) != len(ids) or any(
        left >= right for left, right in pairwise(dest_ids)
    ):
        raise PolicyError(f"{label} does not match destination {dest_ids}")
    copied = await tg.get_messages(destination, ids=dest_ids)
    if (
        not isinstance(copied, (list, tuple))
        or len(copied) != len(dest_ids)
        or any(
            getattr(item, "id", None) != dest_id
            for item, dest_id in zip(copied, dest_ids, strict=True)
        )
    ):
        raise PolicyError(f"{label} does not match destination {dest_label}")
    actual = fidelity.rich_batch_delivery_digest(
        copied,
        [getattr(item, "reply_to", None) for item in copied],
        strict=False,
    )
    if actual != digest:
        raise PolicyError(f"{label} does not match destination {dest_label}")


def _check_rich_parent(messages, plan):
    if not fidelity.has_rich_message(messages):
        return
    if len(messages) > 1:
        if (
            plan.mode != "forwarded"
            or plan.reply_to is not None
            or plan.reply_flattened
            or plan.body_prefix is not None
            or plan.quote_flattened is not None
            or plan.snapshot_fallback
        ):
            first_rich = next(
                m for m in messages if getattr(m, "rich_message", None) is not None
            )
            raise PolicyError(
                f"cannot preserve RichMessage {first_rich.id} by forwarding"
            )
        return
    if plan.mode == "reuploaded" and (
        plan.reply_to is None
        or plan.reply_flattened
        or plan.body_prefix is not None
        or plan.quote_flattened is not None
    ):
        raise PolicyError(f"cannot resolve RichMessage parent for {messages[0].id}")
    if plan.mode == "snapshots":
        raise PolicyError(f"cannot preserve RichMessage {messages[0].id} by forwarding")


async def _prepare_reply_quote(run: SendRun, reply_to, message):
    if reply_to is None or not getattr(reply_to, "quote_entities", None):
        return reply_to
    raw_entities = reply_to.quote_entities
    prepared = copy.copy(reply_to)
    prepared.quote_entities = (
        await _prepare_entities(run, raw_entities, message_id=message.id) or None
    )
    if getattr(message, "rich_message", None) is not None and sum(
        1 for e in raw_entities if isinstance(e, types.MessageEntityMentionName)
    ) != sum(
        1
        for e in (prepared.quote_entities or ())
        if isinstance(e, types.InputMessageEntityMentionName)
    ):
        raise PolicyError(f"cannot resolve RichMessage quote mention for {message.id}")
    return prepared


def _check_preview_refusal(plan, refusal, clone_state, leg):
    if getattr(plan, "preview_forward", False) and isinstance(
        refusal, (*quotes.FOREIGN_MESSAGE_SEND_ERRORS, *quotes.FOREIGN_PEER_SEND_ERRORS)
    ):
        journal.settle(clone_state, leg)
        state.save(clone_state)
        raise transport.PreviewRefused() from refusal


def _retry_story_author(message, exc):
    media = getattr(message, "media", None)
    if not isinstance(media, types.MessageMediaStory) or not isinstance(
        exc, telethon_errors.BadRequestError
    ):
        return False
    return _forward_refusal_reason(exc) in {
        "MEDIA_INVALID",
        "MediaInvalidError",
        "DROP_AUTHOR_INVALID",
        "FORWARD_AS_COPY_INVALID",
        "MEDIA_EMPTY",
        "MediaEmptyError",
    }


async def _forward_with_author_retry(run, forward, source_ids, story, leg):
    try:
        return await run.paces.forward.call(forward, weight=len(source_ids))
    except NOT_REFUSALS:
        raise
    except telethon_errors.RPCError as exc:
        if story is None or not _retry_story_author(story, exc):
            raise
    journal.settle(run.clone_state, leg)
    state.save(run.clone_state)
    return await run.paces.forward.call(
        lambda: forward(retry_author=True), weight=len(source_ids)
    )


async def forward_batch(
    run: SendRun,
    source,
    destination,
    leg: AnyLeg,
    messages,
    plan,
    *,
    topic_dest=None,
    cursor_end: int = 0,
):
    """Copy one batch, by the transport ``plan`` chose, and record it."""
    tg = run.tg
    clone_state = run.clone_state
    source_ids = [message.id for message in messages]
    reply_to = copy.copy(plan.reply_to) if plan.reply_to is not None else None
    if topic_dest is not None:
        reply_to = topics.place(reply_to, topic_dest)
    _check_rich_parent(messages, plan)
    final_cursor = max(source_ids[-1], cursor_end)

    existing_dests = {sid: leg.dest_for_raw(sid) for sid in source_ids}
    if all(dest_id is not None for dest_id in existing_dests.values()):
        await _recover_pending_rests(
            run,
            source,
            destination,
            leg,
            messages,
            plan,
            existing_dests,
            threaded=reply_to is not None,
            topic_dest=topic_dest,
            final_cursor=final_cursor,
        )
        return 0, plan.mode, False, False

    raw_reply_to = reply_to
    reply_to = await _prepare_reply_quote(run, reply_to, messages[0])
    random_ids = [confirm.random_id() for _ in messages]

    proven = None
    if run.reforward_cache is not None and reforward.eligible(leg, messages, plan):
        proven = await reforward.locate(
            tg, clone_state, messages[0], run.reforward_cache
        )
    author = None
    if plan.needs_author and proven is None:
        author = await _author_of(run, source, leg, messages[0])
    mode = plan.mode
    overflow: list[CaptionRest] = []

    digest = fidelity.rich_batch_delivery_digest(
        messages, raw_reply_to, self_id=getattr(run.me, "id", None)
    )
    interactive_digest, story_ref = (
        journal.delivery_fingerprints(messages[0], top_msg_id(topic_dest))
        if (
            getattr(plan, "snapshot_fallback", False)
            or getattr(plan, "preview_forward", False)
        )
        and proven is None
        and digest is None
        else (None, None)
    )

    def begin(*, retry_author=False):
        journal.begin(
            clone_state,
            leg,
            "batch",
            source_ids,
            random_ids=random_ids,
            rich_digest=digest,
            media_digest=interactive_digest,
            story_ref=story_ref,
            story_author=retry_author,
        )

    silent = True if is_silent(messages) else None
    if proven is not None or plan.mode == "forwarded":
        mode = "forwarded"

        async def forward(*, retry_author=False):
            begin(retry_author=retry_author)
            if retry_author:
                run.audit("clone-sync-story-retain-author", source_ids)
            if proven is not None:
                peer, group_message_id = proven
                ids = [group_message_id]
                run.audit("clone-sync-reforward", source_ids, group_message_ids=ids)
            else:
                peer, ids = source, source_ids
                run.audit("clone-sync-forward", source_ids)
            return await tg(
                functions.messages.ForwardMessagesRequest(
                    from_peer=peer,
                    id=ids,
                    random_id=random_ids,
                    to_peer=destination,
                    silent=silent,
                    drop_author=not retry_author
                    and proven is None
                    and drops_author(leg, messages),
                    top_msg_id=top_msg_id(topic_dest),
                )
            )

        story = messages[0] if story_ref and drops_author(leg, messages) else None
        try:
            response = await _forward_with_author_retry(
                run, forward, source_ids, story, leg
            )
        except NOT_REFUSALS:
            raise
        except telethon_errors.RPCError as refusal:
            _check_preview_refusal(plan, refusal, clone_state, leg)
            if not getattr(plan, "snapshot_fallback", False):
                raise
            reason = _forward_refusal_reason(refusal)
            journal.settle(clone_state, leg)
            state.save(clone_state)
            run.audit("clone-sync-snapshot-fallback", source_ids, reason=reason)
            note(
                f"warning: clone forward refused for source message "
                f"{source_ids[0]} ({reason}); falling back to text snapshot"
            )
            mode = "snapshots"
            interactive_digest = None
            random_ids = [confirm.random_id()]
            fallback_needs_author = (
                leg.source_kind != "broadcast"
                or getattr(messages[0], "fwd_from", None) is not None
            )
            fallback_author = (
                await _author_of(run, source, leg, messages[0])
                if fallback_needs_author
                else None
            )
            response = await _send_snapshot(
                run,
                source,
                destination,
                leg,
                messages[0],
                random_ids[0],
                reply_to,
                fallback_author,
                plan,
                overflow,
                silent=silent,
                refusal_reason=reason,
            )
    elif plan.mode == "snapshots":
        response = await _send_snapshot(
            run,
            source,
            destination,
            leg,
            messages[0],
            random_ids[0],
            reply_to,
            author,
            plan,
            overflow,
            silent=silent,
        )
    else:
        reupload.ensure_live_photo_allowed(messages, source=source)
        begin()
        response = await reupload_batch(
            run,
            destination,
            messages,
            random_ids,
            reply_to,
            author,
            plan,
            source=source,
            by_reference=digest is None
            and not getattr(source, "noforwards", False)
            and not any(getattr(m, "noforwards", False) for m in messages),
            overflow=overflow,
            leg=leg,
        )

    await check_rich_delivery(tg, destination, response, random_ids, digest, source_ids)
    await check_interactive_delivery(
        tg, destination, response, random_ids, interactive_digest, messages[0], leg
    )

    def record(destination_ids):
        for source_id, destination_id in zip(source_ids, destination_ids, strict=True):
            leg.record_raw_mapping(source_id, destination_id)
        if not overflow:
            leg.cursor = max(leg.cursor, final_cursor)
        else:
            first_rest = min(item.message.id for item in overflow)
            advance_to = max((sid for sid in source_ids if sid < first_rest), default=0)
            if advance_to:
                leg.cursor = max(leg.cursor, advance_to)

    destination_ids = _settle(
        run, leg, response, random_ids, "the complete cloned batch", record
    )
    if overflow:
        journal.record_pending_rests(
            clone_state, leg, {item.message.id: item.limit for item in overflow}
        )
        await send_caption_rests(
            run,
            destination,
            leg,
            overflow,
            dict(zip(source_ids, destination_ids, strict=True)),
            threaded=reply_to is not None,
            topic_dest=topic_dest,
        )
        journal.settle(clone_state, leg)
        leg.cursor = max(leg.cursor, final_cursor)
        state.save(clone_state)
    if mode == "reuploaded":
        reupload.clear_batch_cache(clone_state, source_ids)
    return len(source_ids), mode, plan.reply_flattened, plan.quote_flattened
