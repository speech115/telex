"""Send new messages and forward existing ones."""

import mimetypes
import time
from datetime import datetime
from pathlib import Path

from telethon import utils as telethon_utils
from telethon.errors import RandomIdDuplicateError
from telethon.tl import functions, types

from tgcli import chatref, confirm, markup, safety, transfer
from tgcli.commands.read import resolve_discussion_target
from tgcli.errors import NotFoundError, PolicyError


def _target_to_dict(entity) -> dict:
    return {"id": entity.id, "name": chatref.display_name(entity)}


async def _entity(tg, chat: str, *, resolve=chatref.resolve):
    try:
        return await resolve(tg, chat)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


def _readable_file(item: str) -> Path:
    resolved = Path(item).expanduser()
    if not resolved.is_file():
        raise NotFoundError(f"file not found: {item}")
    try:
        with resolved.open("rb") as stream:
            stream.read(1)
    except OSError:
        raise PolicyError(f"file is not readable: {item}") from None
    return resolved.resolve()


def _verify_username(entity, expected: str | None) -> None:
    username = getattr(entity, "username", None)
    if expected is not None and (
        not username or username.casefold() != expected.lstrip("@").casefold()
    ):
        raise PolicyError("recipient username does not match --expect-username")


async def _input_peer(
    tg, chat: str, *, expected_peer_id: int | None = None, entity=None
):
    try:
        return await chatref.resolve_input(
            tg, chat, expected_peer_id=expected_peer_id, entity=entity
        )
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


def _boxes(stream, end: int):
    """Yield (type, payload offset, payload end) for ISO media boxes."""
    while stream.tell() + 8 <= end:
        start = stream.tell()
        header = stream.read(8)
        size, kind = int.from_bytes(header[:4], "big"), header[4:]
        if size == 1:
            size = int.from_bytes(stream.read(8), "big")
        elif size == 0:
            size = end - start
        if size < stream.tell() - start or start + size > end:
            return
        yield kind, stream.tell(), start + size
        stream.seek(start + size)


def _video_info(path: Path) -> tuple[float, int, int] | None:
    """Duration in seconds and the first visual track's size, read from the
    `mvhd` and `tkhd` boxes of an MP4/QuickTime file; None when absent."""
    duration, size = None, None
    with path.open("rb") as stream:
        file_end = stream.seek(0, 2)
        stream.seek(0)
        for kind, _start, end in _boxes(stream, file_end):
            if kind != b"moov":
                continue
            for child, child_start, child_end in _boxes(stream, end):
                header = stream.read(min(child_end - child_start, 120))
                if child == b"mvhd" and duration is None:
                    wide = header[:1] == b"\x01"
                    at = 20 if wide else 12
                    timescale = int.from_bytes(header[at : at + 4], "big")
                    length = header[at + 4 : at + (12 if wide else 8)]
                    if timescale:
                        duration = int.from_bytes(length, "big") / timescale
                elif child == b"trak" and size is None:
                    stream.seek(child_start)
                    for leaf, leaf_start, leaf_end in _boxes(stream, child_end):
                        if leaf != b"tkhd":
                            continue
                        tkhd = stream.read(min(leaf_end - leaf_start, 104))
                        at = 88 if tkhd[:1] == b"\x01" else 76
                        w = int.from_bytes(tkhd[at : at + 4], "big") >> 16
                        h = int.from_bytes(tkhd[at + 4 : at + 8], "big") >> 16
                        if int.from_bytes(tkhd[at - 36 : at - 32], "big") == 0:
                            w, h = h, w
                        if w and h:
                            size = (w, h)
                        break
            break
    if duration is None or size is None:
        return None
    return duration, *size


_STREAMABLE_VIDEO = frozenset({"video/mp4", "video/quicktime"})


def _uploaded_media(uploaded, file: str, source: Path):
    mime = mimetypes.guess_type(file)[0] or "application/octet-stream"
    if mime in ("image/jpeg", "image/png"):
        return types.InputMediaUploadedPhoto(file=uploaded)
    attributes: list = [types.DocumentAttributeFilename(Path(file).name)]
    video = mime.startswith("video/")
    if video:
        duration, w, h = _video_info(source) or (0, 1, 1)
        attributes.insert(
            0,
            types.DocumentAttributeVideo(
                duration=duration,
                w=w,
                h=h,
                supports_streaming=mime in _STREAMABLE_VIDEO or None,
            ),
        )
    return types.InputMediaUploadedDocument(
        file=uploaded,
        mime_type=mime,
        attributes=attributes,
        nosound_video=video or None,
    )


def _normalize_files(file: str | list[str] | None) -> list[str]:
    if file is None:
        return []
    if isinstance(file, str):
        return [file]
    return list(file)


def _build_poll_media(
    question: str,
    options: list[str],
    *,
    multiple: bool = False,
    quiz: bool = False,
    correct: int | None = None,
    public: bool = False,
):
    poll = types.Poll(
        id=0,
        question=types.TextWithEntities(text=question, entities=[]),
        answers=[
            types.PollAnswer(
                text=types.TextWithEntities(text=opt, entities=[]),
                option=str(idx).encode("ascii"),
            )
            for idx, opt in enumerate(options)
        ],
        hash=0,
        public_voters=public or None,
        multiple_choice=multiple or None,
        quiz=quiz or None,
    )
    return types.InputMediaPoll(
        poll=poll,
        correct_answers=[correct] if quiz and correct is not None else None,
    )


async def send_message(
    tg,
    chat: str,
    text: str | None = None,
    *,
    account: str,
    dry_run: bool = False,
    timings: bool = False,
    expect_username: str | None = None,
    reply_to: int | None = None,
    file: str | list[str] | None = None,
    caption: str | None = None,
    topic: int | None = None,
    silent: bool = False,
    fmt: str = "md",
    schedule: datetime | None = None,
    comments_of: int | None = None,
    poll: str | None = None,
    poll_options: list[str] | None = None,
    poll_multiple: bool = False,
    poll_quiz: bool = False,
    poll_correct: int | None = None,
    poll_public: bool = False,
) -> dict:
    started = time.monotonic()
    raw_files = _normalize_files(file)
    paths: list[Path] = []
    if poll is not None:
        if text is not None or raw_files or caption is not None:
            raise PolicyError(
                "send --poll cannot combine with TEXT, --file, or --caption"
            )
        body = ""
    elif raw_files:
        if text is not None:
            raise PolicyError("send --file takes --caption, not positional text")
        if len(raw_files) > 10:
            raise PolicyError("send accepts at most 10 --file paths per album")
        paths = [_readable_file(item) for item in raw_files]
        body = caption or ""
    else:
        if caption is not None:
            raise PolicyError("send --caption requires --file")
        if text is None:
            raise PolicyError("send requires TEXT, --file, or --poll")
        body = text

    message, entities = markup.render(body, fmt)
    entity = await _entity(tg, chat, resolve=chatref.resolve_send)
    _verify_username(entity, expect_username)
    peer = await _input_peer(
        tg, chat, expected_peer_id=chatref.marked_peer_id(entity), entity=entity
    )
    if comments_of is not None:
        entity, peer, discussion_root = await resolve_discussion_target(
            tg, peer, comments_of
        )
        reply_to = discussion_root
        topic = None

    if dry_run:
        result = {
            "dry_run": True,
            "to": {
                **_target_to_dict(entity),
                "username": getattr(entity, "username", None),
            },
            "files": [
                {"path": str(path), "size_bytes": path.stat().st_size} for path in paths
            ],
        }
        if timings:
            result["timings_ms"] = {
                "prepare": round((time.monotonic() - started) * 1000, 3)
            }
        return result

    reply_header = confirm.reply_header(reply_to, topic)
    silent_flag = silent or None

    if len(paths) > 1:
        random_ids = [confirm.random_id() for _ in paths]
        safety.append_audit(
            "send",
            account,
            {
                "chat": chat,
                "to": _target_to_dict(entity),
                "random_ids": random_ids,
                "album_size": len(paths),
            },
        )
        multi_media = []
        for idx, item_path in enumerate(paths):
            uploaded = await transfer.upload_parts(
                tg,
                item_path,
                parallel=transfer.CLONE_TRANSFER_PARALLEL,
                file_name=item_path.name,
            )
            stored = await tg(
                functions.messages.UploadMediaRequest(
                    peer=peer,
                    media=_uploaded_media(uploaded, str(item_path), item_path),
                )
            )
            media_obj = telethon_utils.get_input_media(stored)
            multi_media.append(
                types.InputSingleMedia(
                    media=media_obj,
                    random_id=random_ids[idx],
                    message=message if idx == 0 else "",
                    entities=entities if idx == 0 else None,
                )
            )
        album_request = functions.messages.SendMultiMediaRequest(
            peer=peer,
            multi_media=multi_media,
            silent=silent_flag,
            reply_to=reply_header,
            schedule_date=schedule,
        )
        try:
            response = await tg(album_request)
            ids = confirm.confirmed_ids(response, random_ids, what="the album send")
            sent = {"message_id": ids[0], "message_ids": ids, "already_sent": False}
        except RandomIdDuplicateError:
            sent = {"message_id": None, "message_ids": [], "already_sent": True}
        safety.append_audit(
            "send-result",
            account,
            {
                "message_id": sent.get("message_id"),
                "message_ids": sent.get("message_ids"),
                "already_sent": sent.get("already_sent"),
            },
        )
        result = {
            "to": _target_to_dict(entity),
            **sent,
            "file_names": [p.name for p in paths],
        }
        if schedule is not None:
            result["scheduled"] = True
            result["schedule_date"] = schedule.isoformat()
        return result

    random_id = confirm.random_id()
    safety.append_audit(
        "send",
        account,
        {"chat": chat, "to": _target_to_dict(entity), "random_id": random_id},
    )
    if poll is not None:
        poll_media = _build_poll_media(
            poll,
            poll_options or [],
            multiple=poll_multiple,
            quiz=poll_quiz,
            correct=poll_correct,
            public=poll_public,
        )
        request = functions.messages.SendMediaRequest(
            peer=peer,
            media=poll_media,
            message="",
            random_id=random_id,
            silent=silent_flag,
            reply_to=reply_header,
            schedule_date=schedule,
        )
    elif paths:
        path = paths[0]
        uploaded = await transfer.upload_parts(
            tg,
            path,
            parallel=transfer.CLONE_TRANSFER_PARALLEL,
            file_name=path.name,
        )
        request = functions.messages.SendMediaRequest(
            peer=peer,
            media=_uploaded_media(uploaded, str(path), path),
            message=message,
            entities=entities,
            random_id=random_id,
            silent=silent_flag,
            reply_to=reply_header,
            schedule_date=schedule,
        )
    else:
        request = functions.messages.SendMessageRequest(
            peer=peer,
            message=message,
            entities=entities,
            random_id=random_id,
            silent=silent_flag,
            reply_to=reply_header,
            schedule_date=schedule,
        )
    sent = await confirm.send_confirmed(tg, request, random_id)
    safety.append_audit(
        "send-result",
        account,
        {
            "message_id": sent.get("message_id"),
            "already_sent": sent.get("already_sent"),
        },
    )
    result = {"to": _target_to_dict(entity), **sent}
    if paths:
        result["file_name"] = paths[0].name
    if schedule is not None:
        result["scheduled"] = True
        result["schedule_date"] = schedule.isoformat()
    if poll is not None:
        result["poll"] = poll
    return result


async def forward_message(
    tg,
    from_chat: str,
    message_id: int,
    chat: str,
    *,
    account: str,
    copy: bool = False,
    silent: bool = False,
) -> dict:
    source = await _entity(tg, from_chat)
    message = await tg.get_messages(source, ids=message_id)
    if message is None:
        raise NotFoundError(f"message not found: {message_id}")
    if getattr(source, "noforwards", False) or getattr(message, "noforwards", False):
        raise PolicyError(
            f"{from_chat!r} is protected: Telegram refuses to forward its messages"
        )
    destination = await _entity(tg, chat)
    source_peer = await _input_peer(
        tg, from_chat, expected_peer_id=chatref.marked_peer_id(source), entity=source
    )
    destination_peer = await _input_peer(
        tg,
        chat,
        expected_peer_id=chatref.marked_peer_id(destination),
        entity=destination,
    )
    random_id = confirm.random_id()
    safety.append_audit(
        "forward",
        account,
        {
            "from_chat": from_chat,
            "message_id": message_id,
            "chat": chat,
            "random_id": random_id,
        },
    )
    request = functions.messages.ForwardMessagesRequest(
        from_peer=source_peer,
        id=[message_id],
        to_peer=destination_peer,
        random_id=[random_id],
        silent=silent or None,
        drop_author=copy or None,
    )
    sent = await confirm.send_confirmed(tg, request, random_id)
    safety.append_audit(
        "forward-result",
        account,
        {
            "message_id": sent.get("message_id"),
            "already_sent": sent.get("already_sent"),
        },
    )
    return {
        "from": _target_to_dict(source),
        "to": _target_to_dict(destination),
        **sent,
    }
