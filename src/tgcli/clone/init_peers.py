"""Destination peer shape, marker adoption, and profile copy for `clone init`.

`init` creates or re-adopts the destination (and, for a broadcast source with
a readable linked group, its discussion group), then copies the source's
description and avatar onto it. Those mechanics live here so the command
module keeps the commit sequence and its audit boundaries.
"""

from __future__ import annotations

import hashlib
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from telethon import errors as telethon_errors, utils
from telethon.tl import functions, types

from tgcli import pace, safety
from tgcli.clone import (
    attribution,
    discussion,
    fidelity,
    state,
)
from tgcli.clone.state import Comments
from tgcli.errors import PolicyError
from tgcli.output import note
from tgcli.tg_errors import unless_refused


def is_private_owned_broadcast(entity, *, title: str | None = None) -> bool:
    active = any(
        getattr(item, "active", False)
        for item in (getattr(entity, "usernames", None) or ())
    )
    return bool(
        (title is None or getattr(entity, "title", None) == title)
        and getattr(entity, "creator", False)
        and getattr(entity, "broadcast", False)
        and not getattr(entity, "megagroup", False)
        and getattr(entity, "username", None) is None
        and not active
    )


async def marker_candidates(tg, marker: str, shape_ok) -> tuple[list[Any], list[Any]]:
    valid = []
    wrong_shape = []
    async for dialog in pace.paged(tg.iter_dialogs(), pace.DIALOGS_PAGE):
        entity = getattr(dialog, "entity", None)
        if getattr(entity, "title", None) != marker:
            continue
        (valid if shape_ok(entity, title=marker) else wrong_shape).append(entity)
    return valid, wrong_shape


def _avatar_photo(full_peer, source_photo, photo_id):
    if full_peer is None:
        return None
    names = (
        ("chat_photo", "personal_photo", "profile_photo", "fallback_photo")
        if getattr(source_photo, "personal", False)
        else ("chat_photo", "profile_photo", "personal_photo", "fallback_photo")
    )
    for name in names:
        candidate = getattr(full_peer, name, None)
        if isinstance(candidate, types.Photo) and candidate.id == photo_id:
            return candidate
    return None


async def _avatar_video(tg, full_peer, source_photo, photo_id, directory):
    photo = _avatar_photo(full_peer, source_photo, photo_id)
    if photo is None:
        return None, None, None
    variants = [
        v
        for v in photo.video_sizes or ()
        if isinstance(v, types.VideoSize) and v.size > 0
    ]
    if not variants:
        return None, None, None
    clip = max(variants, key=lambda v: v.w * v.h)
    path = Path(directory) / "avatar.mp4"
    downloaded, refusal = await unless_refused(
        tg.download_media(photo, file=path, thumb=clip)
    )
    if refusal is not None:
        return None, None, refusal
    if not downloaded or not path.is_file() or path.stat().st_size != clip.size:
        raise PolicyError("clone video avatar download incomplete")
    uploaded, refusal = await unless_refused(tg.upload_file(str(path)))
    if refusal is not None:
        return None, None, refusal
    return uploaded, clip.video_start_ts, None


async def copy_profile(
    tg, source, destination, account_alias, clone_state, *, creating=False
):
    """Copies about/avatar onto destination; returns the source's full chat.

    The avatar copy is idempotent: the copied source photo id is recorded in
    clone state, so an init re-run skips the download/upload/EditPhoto chain
    (and its service message) until the source avatar actually changes.
    """
    clone_id = clone_state.clone_id
    if isinstance(source, types.User):
        input_user = utils.get_input_user(source)
        assert input_user is not None
        full = await tg(functions.users.GetFullUserRequest(input_user))
        about = getattr(full.full_user, "about", None) or ""
    elif isinstance(source, types.Chat):
        full = await tg(functions.messages.GetFullChatRequest(chat_id=source.id))
        about = getattr(full.full_chat, "about", None) or ""
    else:
        full = await tg(functions.channels.GetFullChannelRequest(source))
        about = getattr(full.full_chat, "about", None) or ""
    if about:
        safety.append_audit(
            "clone-init-about",
            account_alias,
            {
                "clone_id": clone_id,
                "source_peer_id": source.id,
            },
        )
        try:
            await tg(
                functions.messages.EditChatAboutRequest(peer=destination, about=about)
            )
        except telethon_errors.ChatAboutNotModifiedError:
            pass
    full_chat = getattr(full, "full_chat", None)
    full_peer = full_chat if full_chat is not None else getattr(full, "full_user", None)
    photo = getattr(source, "photo", None)
    if photo is None or isinstance(
        photo, (types.ChatPhotoEmpty, types.UserProfilePhotoEmpty)
    ):
        return full_chat
    photo_id = getattr(photo, "photo_id", None)
    if photo_id is not None and clone_state.avatar_for(source.id) == photo_id:
        return full_chat
    with tempfile.TemporaryDirectory(prefix="tgcli-clone-avatar-") as workdir:
        downloaded = await tg.download_profile_photo(
            source, file=Path(workdir) / "avatar"
        )
        if downloaded is None:
            raise PolicyError("clone source avatar download failed")
        uploaded = await tg.upload_file(downloaded)
        video, start = None, None
        if creating and getattr(photo, "has_video", False):
            video, start, video_refusal = await _avatar_video(
                tg, full_peer, photo, photo_id, workdir
            )
            if video_refusal is not None:
                note(
                    "warning: source video avatar unavailable "
                    f"({video_refusal}), copying still image only"
                )
            elif video is None:
                note(
                    "warning: source video avatar unavailable, copying still image only"
                )
        safety.append_audit(
            "clone-init-avatar",
            account_alias,
            {
                "clone_id": clone_id,
                "source_peer_id": source.id,
            },
        )
        if video is not None:
            _, refusal = await unless_refused(
                tg(
                    functions.channels.EditPhotoRequest(
                        channel=destination,
                        photo=types.InputChatUploadedPhoto(
                            file=uploaded, video=video, video_start_ts=start
                        ),
                    )
                )
            )
            if refusal is not None:
                note(
                    "warning: clone video avatar rejected "
                    f"({refusal}), copying still image only"
                )
                await tg(
                    functions.channels.EditPhotoRequest(
                        channel=destination,
                        photo=types.InputChatUploadedPhoto(file=uploaded),
                    )
                )
        else:
            await tg(
                functions.channels.EditPhotoRequest(
                    channel=destination,
                    photo=types.InputChatUploadedPhoto(file=uploaded),
                )
            )
        if photo_id is not None:
            clone_state.record_avatar(source.id, photo_id)
            state.save(clone_state)
    return full_chat


def _appearance(source, destination, full):
    for name in ("color", "profile_color"):
        value = getattr(source, name, None)
        if isinstance(value, types.PeerColor):
            yield (
                name,
                functions.channels.UpdateColorRequest(
                    channel=destination,
                    for_profile=name == "profile_color",
                    color=value.color,
                    background_emoji_id=value.background_emoji_id,
                ),
            )
        elif value is not None:
            note(f"warning: clone {name} requires a collectible")
    status = getattr(source, "emoji_status", None)
    if isinstance(status, types.EmojiStatus):
        yield (
            "emoji-status",
            functions.channels.UpdateEmojiStatusRequest(destination, status),
        )
    tab = getattr(full, "main_tab", None)
    if tab is not None:
        yield "main-tab", functions.channels.SetMainProfileTabRequest(destination, tab)
    theme = getattr(full, "theme_emoticon", None)
    if theme:
        yield (
            "theme",
            functions.messages.SetChatThemeRequest(
                destination, types.InputChatTheme(theme)
            ),
        )
    wall = getattr(full, "wallpaper", None)
    if isinstance(wall, (types.WallPaper, types.WallPaperNoFile)):
        ref = (
            types.InputWallPaper(wall.id, wall.access_hash)
            if isinstance(wall, types.WallPaper)
            else types.InputWallPaperNoFile(wall.id)
        )
        yield (
            "wallpaper",
            functions.messages.SetChatWallPaperRequest(
                peer=destination, wallpaper=ref, settings=wall.settings
            ),
        )
    pack = getattr(full, "emojiset", None)
    if pack and getattr(destination, "megagroup", False):
        yield (
            "emoji-set",
            functions.channels.SetEmojiStickersRequest(
                destination, types.InputStickerSetID(pack.id, pack.access_hash)
            ),
        )


async def copy_settings(tg, destination, full, account_alias, clone_state, source):
    settings = list(_appearance(source, destination, full))
    reactions = getattr(full, "available_reactions", None)
    if reactions is not None:
        settings.append(
            (
                "reactions",
                functions.messages.SetChatAvailableReactionsRequest(
                    peer=destination,
                    available_reactions=reactions,
                    reactions_limit=getattr(full, "reactions_limit", None),
                ),
            )
        )
    if clone_state.destination_kind == "forum" and getattr(
        full, "view_forum_as_messages", False
    ):
        settings.append(
            (
                "forum-view",
                functions.channels.ToggleViewForumAsMessagesRequest(
                    channel=destination, enabled=True
                ),
            )
        )
    for name, request in settings:
        safety.append_audit(
            f"clone-init-{name}", account_alias, {"clone_id": clone_state.clone_id}
        )
        _, refusal = await unless_refused(tg(request))
        if refusal is not None:
            note(f"warning: clone {name} settings not applied ({refusal})")
    await _copy_welcome_messages(
        tg, destination, full, account_alias, clone_state, source
    )


def _can_manage_welcome(peer) -> bool:
    if getattr(peer, "creator", False):
        return True
    rights = getattr(peer, "admin_rights", None)
    return bool(getattr(rights, "manage_welcome_messages", False))


def _welcome_entity_key(entity):
    policy = fidelity.ENTITY_POLICY.get(type(entity), fidelity.EntityPolicy.NATIVE)
    if policy == fidelity.EntityPolicy.SERVER_ONLY:
        return None
    if isinstance(entity, types.MessageEntityMentionName):
        return ("mention", entity.offset, entity.length, entity.user_id)
    if isinstance(entity, types.InputMessageEntityMentionName):
        return (
            "mention",
            entity.offset,
            entity.length,
            getattr(entity.user_id, "user_id", None),
        )
    return (type(entity).__name__, bytes(entity))


def _welcome_media(media):
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None, True
    if isinstance(media, types.MessageMediaWebPage):
        return fidelity.inline_input_media(media), True
    if isinstance(
        media,
        (
            types.MessageMediaGeo,
            types.MessageMediaGeoLive,
            types.MessageMediaVenue,
            types.MessageMediaContact,
            types.MessageMediaDice,
        ),
    ):
        inline = fidelity.inline_input_media(media)
        return (inline, True) if inline is not None else (None, False)
    if isinstance(media, types.MessageMediaPhoto):
        if getattr(media, "ttl_seconds", None) or not isinstance(
            media.photo, types.Photo
        ):
            return None, False
        live = bool(getattr(media, "live_photo", False)) and isinstance(
            getattr(media, "video", None), types.Document
        )
        return (
            types.InputMediaPhoto(
                id=utils.get_input_photo(media.photo),
                spoiler=True if getattr(media, "spoiler", False) else None,
                live_photo=True if live else None,
                video=utils.get_input_document(media.video) if live else None,
            ),
            True,
        )
    if isinstance(media, types.MessageMediaDocument):
        if getattr(media, "ttl_seconds", None) or not isinstance(
            media.document, types.Document
        ):
            return None, False
        cover = getattr(media, "video_cover", None)
        return (
            types.InputMediaDocument(
                id=utils.get_input_document(media.document),
                spoiler=True if getattr(media, "spoiler", False) else None,
                video_cover=(
                    utils.get_input_photo(cover)
                    if isinstance(cover, types.Photo)
                    else None
                ),
                video_timestamp=getattr(media, "video_timestamp", None),
            ),
            True,
        )
    return None, False


def _welcome_media_key(media):
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None
    if isinstance(media, types.MessageMediaWebPage):
        media = fidelity.inline_input_media(media)
        if media is None:
            return None
    if isinstance(media, types.InputMediaWebPage):
        return (
            "webpage",
            media.url,
            bool(media.force_large_media),
            bool(media.force_small_media),
        )
    if isinstance(media, types.MessageMediaPhoto):
        return (
            "photo",
            getattr(getattr(media, "photo", None), "id", None),
            bool(getattr(media, "spoiler", False)),
        )
    if isinstance(media, types.InputMediaPhoto):
        return (
            "photo",
            getattr(getattr(media, "id", None), "id", None),
            bool(getattr(media, "spoiler", False)),
        )
    if isinstance(media, types.MessageMediaDocument):
        return (
            "document",
            getattr(getattr(media, "document", None), "id", None),
            bool(getattr(media, "spoiler", False)),
        )
    if isinstance(media, types.InputMediaDocument):
        return (
            "document",
            getattr(getattr(media, "id", None), "id", None),
            bool(getattr(media, "spoiler", False)),
        )
    if isinstance(
        media,
        (types.MessageMediaGeo, types.MessageMediaGeoLive, types.InputMediaGeoPoint),
    ):
        geo = getattr(media, "geo", None) or getattr(media, "geo_point", None)
        return (
            ("geo", round(geo.lat, 5), round(geo.long, 5))
            if hasattr(geo, "lat") and hasattr(geo, "long")
            else ("geo", None)
        )
    if isinstance(media, (types.MessageMediaVenue, types.InputMediaVenue)):
        geo = getattr(media, "geo", None) or getattr(media, "geo_point", None)
        coords = (
            (round(geo.lat, 5), round(geo.long, 5))
            if hasattr(geo, "lat") and hasattr(geo, "long")
            else (None, None)
        )
        return (
            "venue",
            *coords,
            media.title or "",
            media.address or "",
            media.provider or "",
            media.venue_id or "",
        )
    if isinstance(media, (types.MessageMediaContact, types.InputMediaContact)):
        return (
            "contact",
            media.phone_number or "",
            media.first_name or "",
            media.last_name or "",
            media.vcard or "",
        )
    if isinstance(media, (types.MessageMediaDice, types.InputMediaDice)):
        return ("dice", media.emoticon or "")
    return (type(media).__name__,)


def _welcome_rich_key_from_input(
    normalized: types.InputRichMessage | None,
) -> str | None:
    if normalized is None:
        return None
    photos = [p for p in (normalized.photos or ()) if isinstance(p, types.InputPhoto)]
    documents = [
        d for d in (normalized.documents or ()) if isinstance(d, types.InputDocument)
    ]
    layout = types.RichMessage(
        blocks=normalized.blocks,
        rtl=normalized.rtl,
        photos=[types.PhotoEmpty(p.id) for p in sorted(photos, key=lambda x: x.id)],
        documents=[
            types.DocumentEmpty(d.id) for d in sorted(documents, key=lambda x: x.id)
        ],
    )
    return hashlib.sha256(bytes(layout)).hexdigest()


def _welcome_rich_key(item) -> str | None:
    if getattr(item, "rich_message", None) is None:
        return None
    try:
        normalized = fidelity.input_rich(item)
    except PolicyError:
        return None
    return _welcome_rich_key_from_input(normalized)


def _welcome_payload_key(
    *, message: str, entities, media, invert_media: bool, noforwards: bool, rich_key
):
    entity_keys = tuple(
        key
        for entity in (entities or ())
        if (key := _welcome_entity_key(entity)) is not None
    )
    return (
        message,
        entity_keys,
        _welcome_media_key(media),
        bool(invert_media),
        bool(noforwards),
        rich_key,
    )


def _welcome_item_key(item):
    return _welcome_payload_key(
        message=getattr(item, "message", None) or "",
        entities=getattr(item, "entities", None),
        media=getattr(item, "media", None),
        invert_media=bool(getattr(item, "invert_media", False)),
        noforwards=bool(getattr(item, "noforwards", False)),
        rich_key=_welcome_rich_key(item),
    )


async def _welcome_entities(tg, entities):
    if not entities:
        return None, []
    prepared = []
    unresolved = []
    for entity in entities:
        policy = fidelity.ENTITY_POLICY.get(type(entity), fidelity.EntityPolicy.NATIVE)
        if policy == fidelity.EntityPolicy.SERVER_ONLY:
            continue
        if isinstance(entity, types.MessageEntityMentionName):
            peer, refusal = await unless_refused(
                tg.get_input_entity(types.PeerUser(entity.user_id))
            )
            input_user = (
                utils.get_input_user(peer)
                if refusal is None and peer is not None
                else None
            )
            if input_user is not None:
                prepared.append(
                    types.InputMessageEntityMentionName(
                        offset=entity.offset,
                        length=entity.length,
                        user_id=input_user,
                    )
                )
            else:
                unresolved.append(entity.user_id)
            continue
        prepared.append(entity)
    return prepared or None, unresolved


async def _copy_welcome_messages(
    tg, destination, full, account_alias, clone_state, source
):
    """Copy source welcome templates onto a newly created destination peer.

    Uses only `GetWelcomeMessagesRequest` and `SendMessageRequest(welcome=True,
    receiver_id=InputUserEmpty())` targeting `destination` so no member or
    source peer is ever messaged and no existing templates are cleared. Reads
    existing destination templates first so a resumed init never duplicates
    already-copied templates.
    """
    if not getattr(full, "has_welcome_messages", False):
        return
    if source is destination or getattr(source, "id", None) == getattr(
        destination, "id", None
    ):
        note("warning: clone welcome messages skipped (source matches destination)")
        return
    if not _can_manage_welcome(source):
        note(
            "warning: clone welcome messages skipped "
            "(missing manage_welcome_messages right on source)"
        )
        return
    if not _can_manage_welcome(destination):
        note(
            "warning: clone welcome messages skipped "
            "(missing manage_welcome_messages right on destination)"
        )
        return
    source_res, refusal = await unless_refused(
        tg(functions.ephemeral.GetWelcomeMessagesRequest(peer=source, hash=0))
    )
    if refusal is not None:
        note(
            f"warning: clone welcome messages could not be read from source ({refusal})"
        )
        return
    raw_source = getattr(source_res, "messages", None) or ()
    templates = [
        item for item in raw_source if getattr(item, "welcome_template", False)
    ]
    skipped_non_templates = len(raw_source) - len(templates)
    if skipped_non_templates:
        note(
            f"warning: clone skipped {skipped_non_templates} "
            "non-template welcome item(s) from source"
        )
    if not templates:
        if not skipped_non_templates:
            note("warning: clone welcome messages unavailable on source")
        return
    dest_res, refusal = await unless_refused(
        tg(functions.ephemeral.GetWelcomeMessagesRequest(peer=destination, hash=0))
    )
    if refusal is not None:
        note(f"warning: clone welcome messages not applied ({refusal})")
        return
    existing = Counter(
        _welcome_item_key(item)
        for item in (getattr(dest_res, "messages", None) or ())
        if getattr(item, "welcome_template", False)
    )
    for item in templates:
        item_id = getattr(item, "id", None)
        media, supported = _welcome_media(getattr(item, "media", None))
        if not supported:
            note(
                f"warning: clone welcome template {item_id} skipped "
                f"(unsupported media {type(getattr(item, 'media', None)).__name__})"
            )
            continue
        rich_message = None
        rich_key = None
        if getattr(item, "rich_message", None) is not None:
            try:
                rich_message = fidelity.input_rich(item)
            except PolicyError as exc:
                note(f"warning: clone welcome template {item_id} skipped ({exc})")
                continue
            rich_key = _welcome_rich_key_from_input(rich_message)
        text = getattr(item, "message", None) or ""
        if not text and media is None and rich_message is None:
            note(f"warning: clone welcome template {item_id} skipped (empty payload)")
            continue
        entities, unresolved = await _welcome_entities(
            tg, getattr(item, "entities", None)
        )
        invert_media = bool(getattr(item, "invert_media", False))
        noforwards = bool(getattr(item, "noforwards", False))
        key = _welcome_payload_key(
            message=text,
            entities=entities,
            media=media,
            invert_media=invert_media,
            noforwards=noforwards,
            rich_key=rich_key,
        )
        if existing[key] > 0:
            existing[key] -= 1
            continue
        if unresolved:
            note(
                f"warning: clone welcome template {item_id} dropped "
                f"{len(unresolved)} unresolved user mention(s)"
            )
        if getattr(item, "reply_markup", None) is not None:
            note(
                f"warning: clone welcome template {item_id} reply_markup not copied "
                "(user account restriction)"
            )
        safety.append_audit(
            "clone-init-welcome-message",
            account_alias,
            {
                "clone_id": clone_state.clone_id,
                "source_peer_id": source.id,
                "source_message_id": item_id,
            },
        )
        _, refusal = await unless_refused(
            tg(
                functions.ephemeral.SendMessageRequest(
                    receiver_id=types.InputUserEmpty(),
                    message=text,
                    invert_media=True if invert_media else None,
                    welcome=True,
                    noforwards=True if noforwards else None,
                    peer=destination,
                    entities=entities,
                    media=media,
                    rich_message=rich_message,
                )
            )
        )
        if refusal is not None:
            note(f"warning: clone welcome template {item_id} not applied ({refusal})")


async def init_discussion(
    tg,
    destination,
    clone_state,
    full_chat,
    account_alias,
    clone_id,
    *,
    fresh_marker: bool = False,
) -> None:
    """Create/adopt and link the destination discussion group before any post.
    An unreadable source group is not an error: the clone stays posts-only and
    honestly records comments == "unavailable". A posts-only clone that has
    already copied posts keeps its marker."""
    if clone_state.source_kind != "broadcast":
        return
    linked = discussion.linked_chat_id(full_chat)
    if linked is None:
        if clone_state.comments != Comments.UNAVAILABLE:
            clone_state.comments = Comments.NONE
        return state.save(clone_state)
    relinking = (
        clone_state.comments == Comments.NONE
        and clone_state.discussion_linked
        and clone_state.discussion_source_peer_id == linked
    )
    if (
        clone_state.comments != Comments.ENABLED
        and clone_state.id_map
        and not relinking
    ):
        note(
            f"note: clone comments stay {clone_state.comments}: posts were "
            "copied without a linked discussion; re-run clone init --replace "
            "for a fresh clone with comments"
        )
        return None
    if clone_state.discussion_source_peer_id != linked:
        clone_state.require_empty_discussion()
    clone_state.discussion_source_peer_id = linked

    source_group, refusal = await unless_refused(
        tg.get_entity(types.PeerChannel(linked))
    )
    if refusal is None:
        _, refusal = await unless_refused(tg.get_messages(source_group, limit=1))
    if refusal is not None:
        clone_state.require_empty_discussion()
        clone_state.comments = Comments.UNAVAILABLE
        return state.save(clone_state)
    clone_state.comments = Comments.ENABLED
    state.save(clone_state)
    group = await discussion.adopt(
        tg,
        tg,
        lambda marker, shape_ok: marker_candidates(tg, marker, shape_ok),
        f"{clone_state.creation_marker}-discussion",
        clone_state.discussion_destination_peer_id,
        lambda: safety.append_audit(
            "clone-init-discussion-create", account_alias, {"clone_id": clone_id}
        ),
        fresh_marker=fresh_marker,
    )
    if not discussion.is_discussion_destination(group):
        raise PolicyError("clone discussion group is not a private owned megagroup")
    clone_state.discussion_destination_peer_id = group.id
    state.save(clone_state)
    creating = bool(
        clone_state.creation_marker
        and group.title == f"{clone_state.creation_marker}-discussion"
        and not clone_state.discussion_linked
        and not clone_state.discussion_cursor
        and not clone_state.discussion_id_map
    )
    details = await copy_profile(
        tg, source_group, group, account_alias, clone_state, creating=creating
    )
    if creating and details is not None:
        await copy_settings(
            tg, group, details, account_alias, clone_state, source_group
        )
    title = attribution.destination_title(attribution.display_name(source_group))
    if getattr(group, "title", None) != title:
        safety.append_audit(
            "clone-init-discussion-title", account_alias, {"clone_id": clone_id}
        )
        await tg(functions.channels.EditTitleRequest(channel=group, title=title))
        group.title = title
    safety.append_audit(
        "clone-init-discussion-link", account_alias, {"clone_id": clone_id}
    )
    await discussion.ensure_linked(tg, destination, group)
    clone_state.discussion_linked = True
    state.save(clone_state)
