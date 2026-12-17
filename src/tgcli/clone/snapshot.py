"""Render truthful text snapshots for special Telegram media types."""

from __future__ import annotations

import datetime as dt
from copy import copy
from typing import Any

from telethon.tl import types

from tgcli.errors import PolicyError
from tgcli.rich_message import extract_attachments, render_text
from tgcli.tg_errors import unless_refused

BREAKDOWN_UNAVAILABLE = "распределение по вариантам недоступно"


def _vote_word(value: int) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return "голос"
    if value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14):
        return "голоса"
    return "голосов"


def _bar(percent: int, width: int = 10) -> str:
    eighths = round(percent * width * 8 / 100)
    full, remainder = divmod(eighths, 8)
    partial = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")[remainder]
    empty = width - full - bool(remainder)
    return "█" * full + partial + "░" * empty


def _breakdown_available(results) -> bool:
    return bool(getattr(results, "results", None))


def _answer_option(answer: object) -> bytes | None:
    option = getattr(answer, "option", None)
    return bytes(option) if option is not None else None


def _format_datetime(value: object) -> str:
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.UTC)
            return value.strftime("%Y-%m-%d %H:%M UTC")
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value)


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


def _peer_label(peer: object) -> str:
    if isinstance(peer, types.PeerUser):
        return f"user:{peer.user_id}"
    if isinstance(peer, types.PeerChat):
        return f"chat:{peer.chat_id}"
    if isinstance(peer, types.PeerChannel):
        return f"channel:{peer.channel_id}"
    return type(peer).__name__


def _message_body(message: object) -> types.TextWithEntities | None:
    body = getattr(message, "message", None)
    if not isinstance(body, str) or not body:
        return None
    entities: list[types.TypeMessageEntity] = list(
        getattr(message, "entities", None) or ()
    )
    return types.TextWithEntities(text=body, entities=entities)


def _photo_dimensions(photo: object) -> str | None:
    best_area = -1
    best_dims: str | None = None
    for size in getattr(photo, "sizes", None) or ():
        w = getattr(size, "w", None)
        h = getattr(size, "h", None)
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            if w * h > best_area:
                best_area = w * h
                best_dims = f"{w}×{h}"
    return best_dims


def _describe_photo(
    photo: object,
    *,
    spoiler: bool = False,
    live_photo: bool = False,
    ttl_seconds: int | None = None,
) -> str:
    if photo is None or isinstance(photo, types.PhotoEmpty):
        details: list[str] = ["недоступно"]
    else:
        details = []
        if dims := _photo_dimensions(photo):
            details.append(dims)
    if spoiler:
        details.append("спойлер")
    if live_photo:
        details.append("live photo")
    if ttl_seconds is not None:
        details.append(f"TTL {ttl_seconds} сек.")
    return f"фото ({', '.join(details)})" if details else "фото"


def _document_attr_details(doc: object) -> tuple[str, str | None, list[str]]:
    kind = "документ"
    filename: str | None = None
    details: list[str] = []
    for attr in getattr(doc, "attributes", None) or ():
        if isinstance(attr, types.DocumentAttributeFilename) and attr.file_name:
            filename = attr.file_name
        elif isinstance(attr, types.DocumentAttributeVideo):
            kind = "кружок" if attr.round_message else "видео"
            if attr.w and attr.h:
                details.append(f"{attr.w}×{attr.h}")
            if attr.duration:
                details.append(f"{int(round(attr.duration))} сек.")
            if attr.nosound:
                details.append("без звука")
        elif isinstance(attr, types.DocumentAttributeAudio):
            kind = "голосовое" if attr.voice else "аудио"
            track = " — ".join(p for p in (attr.performer, attr.title) if p)
            if track:
                details.append(track)
            if attr.duration:
                details.append(f"{attr.duration} сек.")
        elif isinstance(attr, types.DocumentAttributeSticker):
            kind = "стикер"
            if attr.alt:
                details.append(attr.alt)
        elif isinstance(attr, types.DocumentAttributeAnimated):
            kind = "GIF"
        elif isinstance(attr, types.DocumentAttributeImageSize):
            dims = f"{attr.w}×{attr.h}"
            if attr.w and attr.h and dims not in details:
                details.append(dims)
    return kind, filename, details


def _describe_document(
    doc: object,
    *,
    spoiler: bool = False,
    ttl_seconds: int | None = None,
    video_cover: object = None,
    video_timestamp: int | None = None,
) -> str:
    if doc is None or isinstance(doc, types.DocumentEmpty):
        details = ["недоступен"]
        if ttl_seconds is not None:
            details.append(f"TTL {ttl_seconds} сек.")
        return f"документ ({', '.join(details)})"
    kind, filename, details = _document_attr_details(doc)
    if filename:
        details.insert(0, filename)
    if mime := getattr(doc, "mime_type", None):
        details.append(mime)
    size = getattr(doc, "size", None)
    if isinstance(size, int) and size > 0:
        details.append(_format_bytes(size))
    if spoiler:
        details.append("спойлер")
    if video_cover is not None:
        details.append("с обложкой")
    if video_timestamp is not None:
        details.append(f"старт {video_timestamp} сек.")
    if ttl_seconds is not None:
        details.append(f"TTL {ttl_seconds} сек.")
    return f"{kind} ({', '.join(details)})" if details else kind


def _describe_web_document(doc: object) -> str:
    if doc is None:
        return "веб-вложение (недоступно)"
    details: list[str] = []
    if url := getattr(doc, "url", None):
        details.append(url)
    if mime := getattr(doc, "mime_type", None):
        details.append(mime)
    size = getattr(doc, "size", None)
    if isinstance(size, int) and size > 0:
        details.append(_format_bytes(size))
    return f"веб-вложение ({', '.join(details)})" if details else "веб-вложение"


def _describe_extended_preview(preview: types.MessageExtendedMediaPreview) -> str:
    details: list[str] = []
    if preview.w and preview.h:
        details.append(f"{preview.w}×{preview.h}")
    if preview.video_duration:
        details.append(f"видео {preview.video_duration} сек.")
    base = f"платное медиа ({', '.join(details)})" if details else "платное медиа"
    return f"{base} — не разблокировано"


def _describe_media(media: object) -> str:
    if isinstance(media, types.MessageMediaPhoto):
        return _describe_photo(
            getattr(media, "photo", None),
            spoiler=bool(getattr(media, "spoiler", False)),
            live_photo=bool(
                getattr(media, "live_photo", False)
                or getattr(media, "video", None) is not None
            ),
            ttl_seconds=getattr(media, "ttl_seconds", None),
        )
    if isinstance(media, types.MessageMediaDocument):
        return _describe_document(
            getattr(media, "document", None),
            spoiler=bool(getattr(media, "spoiler", False)),
            ttl_seconds=getattr(media, "ttl_seconds", None),
            video_cover=getattr(media, "video_cover", None),
            video_timestamp=getattr(media, "video_timestamp", None),
        )
    if isinstance(media, types.MessageMediaGeo):
        geo = getattr(media, "geo", None)
        if isinstance(geo, types.GeoPoint):
            return f"геолокация ({geo.lat}, {geo.long})"
        return "геолокация (недоступна)"
    if isinstance(media, types.MessageMediaGeoLive):
        geo = getattr(media, "geo", None)
        if isinstance(geo, types.GeoPoint):
            return (
                f"live-геолокация ({geo.lat}, {geo.long}, период {media.period} сек.)"
            )
        return "live-геолокация (недоступна)"
    if isinstance(media, types.MessageMediaVenue):
        label = ", ".join(p for p in (media.title, media.address) if p)
        return f"место ({label})" if label else "место"
    if isinstance(media, types.MessageMediaContact):
        full = " ".join(p for p in (media.first_name, media.last_name) if p)
        details = ", ".join(p for p in (full, media.phone_number) if p)
        return f"контакт ({details})" if details else "контакт"
    if isinstance(media, types.MessageMediaWebPage):
        url = getattr(getattr(media, "webpage", None), "url", None)
        return f"веб-страница ({url})" if url else "веб-страница"
    if isinstance(media, types.MessageMediaDice):
        return f"эмодзи-игра {media.emoticon}"
    return type(media).__name__


def _describe_extended_media(item: object) -> str:
    if isinstance(item, types.MessageExtendedMedia):
        return f"[разблокировано] {_describe_media(item.media)}"
    if isinstance(item, types.MessageExtendedMediaPreview):
        return f"[заблокировано] {_describe_extended_preview(item)}"
    return type(item).__name__


def _describe_media_area(area: object) -> str:
    if isinstance(area, types.MediaAreaUrl):
        return f"ссылка ({area.url})"
    if isinstance(area, types.MediaAreaChannelPost):
        return f"пост channel:{area.channel_id}#{area.msg_id}"
    if isinstance(area, types.MediaAreaVenue):
        label = ", ".join(p for p in (area.title, area.address) if p)
        return f"место ({label})" if label else "место"
    if isinstance(area, types.MediaAreaGeoPoint):
        geo = getattr(area, "geo", None)
        if isinstance(geo, types.GeoPoint):
            return f"геолокация ({geo.lat}, {geo.long})"
        return "геолокация"
    if isinstance(area, types.MediaAreaWeather):
        return f"погода ({area.emoji} {area.temperature_c:g}°C)"
    if isinstance(area, types.MediaAreaStarGift):
        return f"подарок ({area.slug})"
    if isinstance(area, types.MediaAreaSuggestedReaction):
        emoticon = getattr(area.reaction, "emoticon", None)
        return f"реакция ({emoticon})" if emoticon else "реакция"
    return type(area).__name__


def _poll_flags(poll: types.Poll) -> list[str]:
    flags: list[str] = []
    flag_labels = (
        ("quiz", "викторина"),
        ("closed", "закрыт"),
        ("public_voters", "публичный"),
        ("multiple_choice", "несколько вариантов"),
        ("open_answers", "свободные варианты"),
        ("revoting_disabled", "без переголосования"),
        ("shuffle_answers", "перемешивание вариантов"),
        ("hide_results_until_close", "результаты скрыты до закрытия"),
        ("subscribers_only", "только для подписчиков"),
    )
    for attr, label in flag_labels:
        if getattr(poll, attr, False):
            flags.append(label)
    if close_period := getattr(poll, "close_period", None):
        flags.append(f"таймер: {close_period} сек.")
    if (close_date := getattr(poll, "close_date", None)) is not None:
        flags.append(f"закрытие: {_format_datetime(close_date)}")
    if countries := getattr(poll, "countries_iso2", None):
        flags.append(f"страны: {', '.join(countries)}")
    return flags


def _poll_snapshot(media: types.MessageMediaPoll) -> tuple[str, list]:
    total = media.results.total_voters or 0
    raw_counts = {
        result.option: result.voters or 0 for result in (media.results.results or ())
    }
    correct_options = {
        result.option
        for result in (media.results.results or ())
        if getattr(result, "correct", False)
    }
    parts: list[tuple[Any, ...]] = [("📊 Результаты опроса", None)]
    if flags := _poll_flags(media.poll):
        parts.append((f"Параметры: {', '.join(flags)}", None))
    if (attached := getattr(media, "attached_media", None)) is not None:
        parts.append(
            (
                f"📎 Вложение опроса: {_describe_media(attached)} "
                "(медиафайл не перенесён в текстовый снимок)",
                None,
            )
        )
    parts.append(("", media.poll.question))
    hidden = total > 0 and not raw_counts
    for answer in media.poll.answers:
        option = _answer_option(answer)
        answer_prefix = "✓ " if option is not None and option in correct_options else ""
        answer_meta: list[str] = []
        if (added_by := getattr(answer, "added_by", None)) is not None:
            answer_meta.append(f"добавил: {_peer_label(added_by)}")
        if (added_date := getattr(answer, "date", None)) is not None:
            answer_meta.append(_format_datetime(added_date))
        suffix = f" ({', '.join(answer_meta)})" if answer_meta else ""
        parts.append((answer_prefix, answer.text, suffix))
        if (answer_media := getattr(answer, "media", None)) is not None:
            parts.append(
                (
                    f"\n📎 Вложение варианта: {_describe_media(answer_media)} "
                    "(не перенесено в текстовый снимок)",
                    None,
                )
            )
        if hidden:
            continue
        voters = raw_counts.get(option, 0) if option is not None else 0
        percent = round(voters * 100 / total) if total else 0
        bar = f"{_bar(percent)} {percent}% · {voters} {_vote_word(voters)}"
        parts.append(("\n" + bar, None))
    if hidden:
        parts.append((BREAKDOWN_UNAVAILABLE, None))
    parts.append((f"Проголосовало: {total}", None))
    if media.results.solution:
        parts.append(
            (
                "",
                types.TextWithEntities(
                    media.results.solution, media.results.solution_entities or []
                ),
            )
        )
    if (solution_media := getattr(media.results, "solution_media", None)) is not None:
        parts.append(
            (
                f"📎 Медиа пояснения: {_describe_media(solution_media)} "
                "(не перенесено в текстовый снимок)",
                None,
            )
        )
    return _formatted_parts(parts, "\n\n")


def _formatted_parts(parts, separator):
    chunks = []
    entities = []
    offset = 0
    for item in parts:
        if len(item) == 2:
            prefix, rich = item
            suffix = ""
        else:
            prefix, rich, suffix = item
        if chunks and not prefix.startswith("\n"):
            prefix = separator + prefix
        chunks.append(prefix)
        offset += _utf16_length(prefix)
        if rich is not None:
            text = rich.text or ""
            for entity in rich.entities or ():
                shifted = copy(entity)
                shifted.offset += offset
                entities.append(shifted)
            chunks.append(text)
            offset += _utf16_length(text)
        if suffix:
            chunks.append(suffix)
            offset += _utf16_length(suffix)
    return "".join(chunks), entities


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


async def _resolve_story_author(tg, peer) -> tuple[str, str | None]:
    peer_entity = None
    if tg is not None:
        try:
            peer_entity, _ = await unless_refused(tg.get_entity(peer))
        except PolicyError:
            peer_entity = None
    title = getattr(peer_entity, "title", None)
    name = " ".join(
        item
        for item in (
            getattr(peer_entity, "first_name", None),
            getattr(peer_entity, "last_name", None),
        )
        if item
    )
    username = getattr(peer_entity, "username", None)
    label = title or name or (f"@{username}" if username else "неизвестен")
    return label, username


def _story_skipped_parts(story: types.StoryItemSkipped) -> list[tuple[Any, ...]]:
    parts: list[tuple[Any, ...]] = []
    if story.date is not None:
        parts.append((f"Опубликована: {_format_datetime(story.date)}", None))
    if story.expire_date is not None:
        parts.append((f"Истекает: {_format_datetime(story.expire_date)}", None))
    skip_flags = [
        label
        for attr, label in (
            ("close_friends", "близкие друзья"),
            ("live", "прямой эфир"),
        )
        if getattr(story, attr, False)
    ]
    if skip_flags:
        parts.append((f"Ограничения: {', '.join(skip_flags)}", None))
    parts.append(
        (
            "Потеря: содержимое истории не загружалось (чтобы не отмечать просмотр).",
            None,
        )
    )
    return parts


def _story_item_parts(story: types.StoryItem) -> list[tuple[Any, ...]]:
    parts: list[tuple[Any, ...]] = []
    if story.date is not None:
        parts.append((f"Опубликована: {_format_datetime(story.date)}", None))
    if story.expire_date is not None:
        parts.append((f"Истекает: {_format_datetime(story.expire_date)}", None))
    story_flags = [
        label
        for attr, label in (
            ("noforwards", "защищена от пересылки"),
            ("close_friends", "близкие друзья"),
            ("contacts", "контакты"),
            ("selected_contacts", "выбранные контакты"),
            ("pinned", "закреплена"),
            ("edited", "редактировалась"),
        )
        if getattr(story, attr, False)
    ]
    if story_flags:
        parts.append((f"Статус: {', '.join(story_flags)}", None))
    if (fwd := getattr(story, "fwd_from", None)) is not None:
        origin = getattr(fwd, "from_name", None) or (
            _peer_label(fwd.from_) if getattr(fwd, "from_", None) else None
        )
        if origin:
            parts.append((f"Репост истории от: {origin}", None))
    if getattr(story, "media", None) is not None:
        parts.append(
            (
                f"📎 Медиа истории: {_describe_media(story.media)} "
                "(медиафайл не перенесён в текстовый снимок)",
                None,
            )
        )
    if getattr(story, "music", None) is not None:
        parts.append(
            (
                f"🎵 Музыка: {_describe_document(story.music)} "
                "(не перенесена в текстовый снимок)",
                None,
            )
        )
    if areas := (getattr(story, "media_areas", None) or ()):
        described = ", ".join(_describe_media_area(area) for area in areas)
        parts.append((f"Интерактивные области: {described} (не переносятся)", None))
    if story.caption:
        parts.append(
            (
                "",
                types.TextWithEntities(
                    text=story.caption,
                    entities=list(story.entities or ()),
                ),
            )
        )
    parts.append(
        (
            "Потеря: история сохранена текстовым снимком "
            "без загрузки и отметки просмотра.",
            None,
        )
    )
    return parts


async def _story_snapshot(
    tg, media: types.MessageMediaStory, message: object
) -> tuple[str, list]:
    """Render a story strictly from fields already present on ``message``.

    Never calls ``stories.*`` RPCs because fetching a story can record a view
    or expose restricted/protected audience state.
    """
    label, username = await _resolve_story_author(tg, media.peer)
    author_entities: list[types.TypeMessageEntity] = (
        [
            types.MessageEntityTextUrl(
                offset=0,
                length=_utf16_length(label),
                url=f"https://t.me/{username}",
            )
        ]
        if username
        else []
    )
    author_rich = types.TextWithEntities(text=label, entities=author_entities)
    story = getattr(media, "story", None)
    via_mention = bool(getattr(media, "via_mention", False))
    body = _message_body(message)

    if story is None and not via_mention and not body:
        return _formatted_parts([("Stories недоступна\nАвтор: ", author_rich)], "\n")

    if isinstance(story, types.StoryItemDeleted):
        header = "Stories удалена\nАвтор: "
    elif isinstance(story, types.StoryItemSkipped):
        header = "Stories недоступна (пропущена сервером)\nАвтор: "
    elif isinstance(story, types.StoryItem):
        header = "Stories (снимок)\nАвтор: "
    else:
        header = "Stories недоступна\nАвтор: "

    parts: list[tuple[Any, ...]] = [(header, author_rich)]
    parts.append((f"ID истории: {media.id}", None))
    if via_mention:
        parts.append(("Источник: через упоминание", None))
    if isinstance(story, types.StoryItemSkipped):
        parts.extend(_story_skipped_parts(story))
    elif isinstance(story, types.StoryItem):
        parts.extend(_story_item_parts(story))
    if body is not None:
        parts.append(("", body))
    return _formatted_parts(parts, "\n")


async def render(
    tg,
    message,
    *,
    peer=None,
    account_alias: str | None = None,
) -> tuple[str, list, dict[str, Any] | None]:
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPoll):
        marker: dict[str, Any] | None = None
        if (media.results.total_voters or 0) > 0 and not _breakdown_available(
            media.results
        ):
            marker = {
                "message_id": message.id,
                "status": "skipped",
                "reason": "source_readonly",
            }
        text, entities = _poll_snapshot(media)
        return text, entities, marker
    if isinstance(media, types.MessageMediaToDo):
        return *_todo_snapshot(media), None
    if isinstance(media, types.MessageMediaGiveaway):
        return *_giveaway_snapshot(media), None
    if isinstance(media, types.MessageMediaGiveawayResults):
        return *_giveaway_results_snapshot(media), None
    if isinstance(media, types.MessageMediaPaidMedia):
        return *_paid_media_snapshot(media, message), None
    if isinstance(media, types.MessageMediaGame):
        return *_game_snapshot(media, message), None
    if isinstance(media, types.MessageMediaInvoice):
        return *_invoice_snapshot(media, message), None
    if isinstance(media, types.MessageMediaWidget):
        parts = [
            (
                f"Снимок виджета {media.width}×{media.height}. "
                "Интерактивность недоступна.",
                None,
            )
        ]
        if (body := _message_body(message)) is not None:
            parts.append(("", body))
        text, entities = _formatted_parts(parts, "\n")
        return text, entities, None
    if isinstance(media, types.MessageMediaVideoStream):
        return *_video_stream_snapshot(media, message), None
    if media is None and getattr(message, "rich_message", None) is not None:
        return _rich_message_snapshot(message.rich_message), [], None
    assert isinstance(media, types.MessageMediaStory), (
        "render() requires fidelity.supports()"
    )
    text, entities = await _story_snapshot(tg, media, message)
    return text, entities, None


def _todo_snapshot(media: types.MessageMediaToDo) -> tuple[str, list]:
    todo = getattr(media, "todo", None)
    title = getattr(getattr(todo, "title", None), "text", None) or "Чеклист"
    completions = {
        getattr(item, "id", None): item
        for item in (getattr(media, "completions", None) or ())
    }
    lines: list[tuple[Any, ...]] = [
        (
            "☑️ ",
            types.TextWithEntities(
                title, getattr(getattr(todo, "title", None), "entities", None) or []
            ),
        )
    ]
    for item in getattr(todo, "list", None) or ():
        item_id = getattr(item, "id", None)
        comp = completions.get(item_id)
        mark = "[x]" if comp is not None else "[ ]"
        meta: list[str] = []
        if comp is not None:
            completed_by = getattr(comp, "completed_by", None)
            if completed_by is not None:
                meta.append(f"отметил: {_peer_label(completed_by)}")
            comp_date = getattr(comp, "date", None)
            if comp_date is not None:
                meta.append(_format_datetime(comp_date))
        suffix = f" ({', '.join(meta)})" if meta else ""
        lines.append((mark + " ", item.title, suffix))
    perms: list[str] = []
    if getattr(todo, "others_can_append", False):
        perms.append("добавление другими")
    if getattr(todo, "others_can_complete", False):
        perms.append("отметка выполнения другими")
    if perms:
        lines.append((f"Права: {', '.join(perms)}", None))
    lines.append(
        (
            "Потеря: текстовый снимок чеклиста (интерактивные отметки не сохраняются).",
            None,
        )
    )
    return _formatted_parts(lines, "\n")


def _giveaway_snapshot(media: types.MessageMediaGiveaway) -> tuple[str, list]:
    quantity = getattr(media, "quantity", 0) or 0
    months = getattr(media, "months", None)
    stars = getattr(media, "stars", None)
    until = getattr(media, "until_date", None)
    prize_desc = getattr(media, "prize_description", None)
    channels = getattr(media, "channels", None) or ()
    countries = getattr(media, "countries_iso2", None) or ()
    parts: list[tuple[Any, ...]] = [("🎁 Розыгрыш", None)]
    if channels:
        parts.append(
            (f"Каналы: {', '.join(f'channel:{cid}' for cid in channels)}", None)
        )
    if quantity:
        parts.append((f"Победителей: {quantity}", None))
    if months:
        parts.append((f"Telegram Premium: {months} мес.", None))
    if stars:
        parts.append((f"Звёзд: {stars}", None))
    if prize_desc:
        parts.append((f"Приз: {prize_desc}", None))
    if until is not None:
        parts.append((f"До: {_format_datetime(until)}", None))
    if getattr(media, "only_new_subscribers", False):
        parts.append(("Условие: только новые подписчики", None))
    if getattr(media, "winners_are_visible", False):
        parts.append(("Список победителей: открытый", None))
    if countries:
        parts.append((f"Страны: {', '.join(countries)}", None))
    parts.append(
        (
            "Потеря: интерактивный розыгрыш Telegram не имеет конструктора отправки.",
            None,
        )
    )
    return _formatted_parts(parts, "\n")


def _giveaway_results_snapshot(
    media: types.MessageMediaGiveawayResults,
) -> tuple[str, list]:
    channel_id = getattr(media, "channel_id", None)
    launch_msg_id = getattr(media, "launch_msg_id", None)
    winners_count = getattr(media, "winners_count", 0) or 0
    unclaimed = getattr(media, "unclaimed_count", 0) or 0
    winners = getattr(media, "winners", None) or ()
    until = getattr(media, "until_date", None)
    additional_peers = getattr(media, "additional_peers_count", None)
    months = getattr(media, "months", None)
    stars = getattr(media, "stars", None)
    prize_desc = getattr(media, "prize_description", None)
    parts: list[tuple[Any, ...]] = [("🏆 Итоги розыгрыша", None)]
    if channel_id is not None:
        parts.append((f"Канал: channel:{channel_id}", None))
    if launch_msg_id is not None:
        parts.append((f"Пост розыгрыша: #{launch_msg_id}", None))
    parts.append((f"Победителей: {winners_count}", None))
    if unclaimed:
        parts.append((f"Невостребовано: {unclaimed}", None))
    if winners:
        parts.append(
            (f"Победители: {', '.join(f'user:{uid}' for uid in winners)}", None)
        )
    if months:
        parts.append((f"Telegram Premium: {months} мес.", None))
    if stars:
        parts.append((f"Звёзд: {stars}", None))
    if prize_desc:
        parts.append((f"Приз: {prize_desc}", None))
    if until is not None:
        parts.append((f"Завершён: {_format_datetime(until)}", None))
    if additional_peers:
        parts.append((f"Дополнительных каналов: {additional_peers}", None))
    if getattr(media, "only_new_subscribers", False):
        parts.append(("Условие: только новые подписчики", None))
    if getattr(media, "refunded", False):
        parts.append(("Статус: возвращён (refunded)", None))
    parts.append(
        (
            "Потеря: карточка итогов розыгрыша Telegram "
            "не имеет конструктора отправки.",
            None,
        )
    )
    return _formatted_parts(parts, "\n")


def _rich_message_snapshot(rich_message) -> str:
    body = render_text(rich_message).strip()
    attachments = extract_attachments(rich_message)
    labels = [
        item.name or item.kind for item in attachments if (item.name or item.kind)
    ]
    parts = [part for part in (body,) if part]
    if labels:
        parts.append(f"Вложения: {', '.join(labels)}")
    return "\n\n".join(parts) or "RichMessage"


def _paid_media_snapshot(
    media: types.MessageMediaPaidMedia, message: object
) -> tuple[str, list]:
    stars = getattr(media, "stars_amount", 0) or 0
    extended = list(getattr(media, "extended_media", None) or ())
    parts: list[tuple[Any, ...]] = [
        (f"⭐ Платный контент ({stars} ★, медиа: {len(extended)})", None)
    ]
    has_locked = False
    has_unlocked = False
    for index, item in enumerate(extended, start=1):
        if isinstance(item, types.MessageExtendedMedia):
            has_unlocked = True
        elif isinstance(item, types.MessageExtendedMediaPreview):
            has_locked = True
        parts.append((f"• #{index}: {_describe_extended_media(item)}", None))
    losses: list[str] = []
    if has_locked:
        losses.append(
            "заблокированное платное медиа недоступно без оплаты "
            "(оплата не выполняется)"
        )
    if has_unlocked:
        losses.append(
            "разблокированные вложения не перенесены файлами в текстовый снимок"
        )
    if not losses:
        losses.append("платное медиа недоступно для отправки на приватном клоне")
    parts.append((f"Потеря: {'; '.join(losses)}.", None))
    if (body := _message_body(message)) is not None:
        parts.append(("", body))
    return _formatted_parts(parts, "\n\n")


def _game_snapshot(media: types.MessageMediaGame, message: object) -> tuple[str, list]:
    game = getattr(media, "game", None)
    title = getattr(game, "title", None) or ""
    short_name = getattr(game, "short_name", None) or ""
    description = getattr(game, "description", None) or ""
    head = f"🎮 Игра: {title}" if title else "🎮 Игра"
    parts: list[tuple[Any, ...]] = [(head, None)]
    if short_name:
        parts.append((f"Короткое имя: {short_name}", None))
    if description:
        parts.append((description, None))
    photo = getattr(game, "photo", None)
    if photo is not None:
        parts.append((f"📎 Обложка: {_describe_photo(photo)}", None))
    doc = getattr(game, "document", None)
    if doc is not None:
        parts.append((f"📎 Анимация/медиа: {_describe_document(doc)}", None))
    parts.append(
        (
            "Потеря: интерактивная игра недоступна для отправки пользователем "
            "(InputMediaGame только для ботов); медиавложения не перенесены файлами.",
            None,
        )
    )
    if (body := _message_body(message)) is not None:
        parts.append(("", body))
    return _formatted_parts(parts, "\n")


def _format_invoice_amount(currency: str, total_amount: int) -> str:
    if currency == "XTR":
        return f"{total_amount} XTR"
    return f"{total_amount} {currency} (в минимальных единицах)"


def _invoice_snapshot(
    media: types.MessageMediaInvoice, message: object
) -> tuple[str, list]:
    title = getattr(media, "title", None) or ""
    description = getattr(media, "description", None) or ""
    currency = getattr(media, "currency", None) or ""
    total_amount = getattr(media, "total_amount", None)
    head = f"💳 Счёт: {title}" if title else "💳 Счёт"
    parts: list[tuple[Any, ...]] = [(head, None)]
    if total_amount is not None and currency:
        parts.append((f"Сумма: {_format_invoice_amount(currency, total_amount)}", None))
    if description:
        parts.append((description, None))
    flags: list[str] = []
    if getattr(media, "test", False):
        flags.append("тестовый счёт")
    if getattr(media, "shipping_address_requested", False):
        flags.append("требуется адрес доставки")
    if flags:
        parts.append((f"Параметры: {', '.join(flags)}", None))
    photo = getattr(media, "photo", None)
    if photo is not None:
        parts.append((f"📎 Превью счёта: {_describe_web_document(photo)}", None))
    extended = getattr(media, "extended_media", None)
    if extended is not None:
        parts.append((f"📎 Вложение счёта: {_describe_extended_media(extended)}", None))
    parts.append(
        (
            "Потеря: платёжный счёт Telegram доступен только ботам "
            "(InputMediaInvoice); оплата не выполняется, "
            "вложения не перенесены файлами.",
            None,
        )
    )
    if (body := _message_body(message)) is not None:
        parts.append(("", body))
    return _formatted_parts(parts, "\n")


def _video_stream_snapshot(
    media: types.MessageMediaVideoStream, message: object
) -> tuple[str, list]:
    rtmp = bool(getattr(media, "rtmp_stream", False))
    head = "📺 Видеотрансляция (RTMP)" if rtmp else "📺 Видеотрансляция"
    parts: list[tuple[Any, ...]] = [(head, None)]
    call = getattr(media, "call", None)
    if isinstance(call, types.InputGroupCall):
        parts.append((f"ID трансляции: {call.id}", None))
    elif isinstance(call, types.InputGroupCallSlug):
        parts.append((f"Slug трансляции: {call.slug}", None))
    elif isinstance(call, types.InputGroupCallInviteMessage):
        parts.append((f"Сообщение приглашения: #{call.msg_id}", None))
    parts.append(
        (
            "Потеря: видеотрансляция эфемерна и не имеет конструктора отправки "
            "в Telegram.",
            None,
        )
    )
    if (body := _message_body(message)) is not None:
        parts.append(("", body))
    return _formatted_parts(parts, "\n")
