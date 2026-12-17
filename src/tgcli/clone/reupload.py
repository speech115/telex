"""Reupload media: the still-thumb picker, the upload, and the download cache.

Everything a reuploaded batch needs to turn a source message into
`InputMediaUploaded*` bytes on disk and back, kept out of the command module
so the sync path reads as decisions rather than transfer mechanics.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path

from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl import functions, types

from tgcli import atomic, pace, trace
from tgcli.clone import progress as clone_progress, state
from tgcli.errors import PolicyError
from tgcli.output import note
from tgcli.state_paths import ensure_state_dir
from tgcli.tg_errors import NOT_REFUSALS
from tgcli.transfer import (
    CHUNK_SIZE,
    CLONE_TRANSFER_PARALLEL,
    _photo_with_largest_size_last,
    download_resumable_windowed,
    keep_proven_bytes,
    media_byte_size,
    media_identity,
    upload_parts,
)

STILL_THUMB_SIZES = (
    types.PhotoSize,
    types.PhotoCachedSize,
    types.PhotoStrippedSize,
)


def thumb_weight(thumb) -> int:
    stored = getattr(thumb, "bytes", None)
    return len(stored) if stored is not None else getattr(thumb, "size", 0)


def document_thumb(document):
    """The document's largest still-image thumb size, or None.

    The size *object* is returned, never an index into ``document.thumbs``:
    Telethon sorts the sizes and drops `PhotoPathSize` before it indexes, so an
    index taken from the original list is out of range on an animated sticker.
    """
    stills = [
        thumb
        for thumb in getattr(document, "thumbs", None) or ()
        if isinstance(thumb, STILL_THUMB_SIZES)
    ]
    return max(stills, key=thumb_weight) if stills else None


async def uploaded_thumb(tg, message, document, path: Path, *, target=None):
    """Upload the source document's still preview, or None.

    Telegram will not regenerate a document preview (a PDF page, a sticker
    still) from the bytes alone, so a reupload without it degrades to a bare
    file row. A preview is fidelity and not content: any refusal below a
    FloodWait drops the thumb and lets the reupload finish.
    """
    thumb = document_thumb(document)
    if thumb is None:
        return None
    try:
        if isinstance(thumb, types.PhotoCachedSize) and thumb.bytes:
            cached_path = path.with_suffix(".jpg")
            with cached_path.open("wb") as handle:
                handle.write(thumb.bytes)
            return await tg.upload_file(str(cached_path))
        downloaded = await tg.download_media(
            message if target is None else target, file=path, thumb=thumb
        )
        if downloaded is None:
            return None
        return await tg.upload_file(downloaded)
    except NOT_REFUSALS:
        raise
    except Exception as exc:
        note(f"warning: clone thumb skipped for source message {message.id}: {exc}")
        return None


def _plain_video(attributes) -> bool:
    """A video that is not a GIF: Telegram must keep showing it as a video."""
    return any(
        isinstance(item, types.DocumentAttributeVideo) for item in attributes
    ) and not any(
        isinstance(item, types.DocumentAttributeAnimated) for item in attributes
    )


def reupload_document_attributes(document) -> tuple[list, bool]:
    """Copy document attributes for a fresh upload, clearing foreign sticker sets.

    Telegram cannot bind a newly uploaded document to an existing foreign
    sticker pack; replacing non-empty ``stickerset`` fields with
    ``InputStickerSetEmpty`` preserves sticker emoji and mask metadata without
    sending an invalid pack reference.
    """
    attributes = []
    detached = False
    for attr in getattr(document, "attributes", None) or ():
        if isinstance(attr, types.DocumentAttributeSticker):
            if not isinstance(attr.stickerset, types.InputStickerSetEmpty):
                if attr.stickerset is not None:
                    detached = True
                attributes.append(
                    types.DocumentAttributeSticker(
                        alt=attr.alt,
                        stickerset=types.InputStickerSetEmpty(),
                        mask=attr.mask,
                        mask_coords=attr.mask_coords,
                    )
                )
                continue
        elif isinstance(attr, types.DocumentAttributeCustomEmoji):
            if not isinstance(attr.stickerset, types.InputStickerSetEmpty):
                if attr.stickerset is not None:
                    detached = True
                attributes.append(
                    types.DocumentAttributeCustomEmoji(
                        alt=attr.alt,
                        stickerset=types.InputStickerSetEmpty(),
                        free=attr.free,
                        text_color=attr.text_color,
                    )
                )
                continue
        attributes.append(attr)
    return attributes, detached


PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png")


def _photo_upload_name(path: Path) -> str:
    if path.suffix.lower() not in PHOTO_EXTENSIONS:
        return f"{path.stem}.jpg"
    return path.name


def upload_name(message, path) -> str:
    """The file name the upload declares: the cache file's, except that a photo
    streamed to the extensionless ``src-<id>`` cache name gets ``.jpg``."""
    path = Path(path)
    if isinstance(message.media, types.MessageMediaPhoto):
        return _photo_upload_name(path)
    return path.name


async def uploaded_video_cover(tg, message, path: Path, *, destination=None):
    """Download and register ``message.media.video_cover`` as an ``InputPhoto``.

    A video cover is fidelity rather than payload: any refusal below
    ``NOT_REFUSALS`` drops the cover with a warning so the video still copies.
    """
    cover = getattr(getattr(message, "media", None), "video_cover", None)
    if not isinstance(cover, types.Photo):
        return None
    peer = types.InputPeerSelf() if destination is None else destination
    try:
        cover_target = _photo_with_largest_size_last(cover)
        downloaded = await tg.download_media(cover_target, file=path)
        if downloaded is None:
            return None
        downloaded_path = Path(downloaded)
        cover_file = await upload_parts(
            tg,
            downloaded_path,
            parallel=CLONE_TRANSFER_PARALLEL,
            file_name=_photo_upload_name(downloaded_path),
        )
        stored = await tg(
            functions.messages.UploadMediaRequest(
                peer=peer,
                media=types.InputMediaUploadedPhoto(file=cover_file),
            )
        )
        stored_photo = (
            stored.photo if isinstance(stored, types.MessageMediaPhoto) else None
        )
        if not isinstance(stored_photo, types.Photo):
            note(
                f"warning: clone video cover skipped for source message "
                f"{message.id}: upload returned {type(stored).__name__}"
            )
            return None
        return telethon_utils.get_input_photo(stored_photo)
    except NOT_REFUSALS:
        raise
    except Exception as exc:
        note(
            f"warning: clone video cover skipped for source message {message.id}: {exc}"
        )
        return None


def is_live_photo(media) -> bool:
    """Whether ``media`` carries Live Photo metadata or a paired motion clip."""
    return isinstance(media, types.MessageMediaPhoto) and (
        bool(getattr(media, "live_photo", False))
        or getattr(media, "video", None) is not None
    )


def live_photo_video(media, *, message_id: int | None = None) -> types.Document | None:
    """Return the validated Live Photo motion ``Document``, ``None`` for plain
    media, or raise ``PolicyError`` when Live Photo metadata is incomplete."""
    if not isinstance(media, types.MessageMediaPhoto):
        return None
    live_photo = bool(getattr(media, "live_photo", False))
    video = getattr(media, "video", None)
    if not live_photo and video is None:
        return None
    label = f"source message {message_id}" if message_id is not None else "live photo"
    if not live_photo or not isinstance(video, types.Document):
        raise PolicyError(
            f"clone {label} has incomplete live photo metadata and cannot be "
            "copied losslessly"
        )
    if not isinstance(getattr(media, "photo", None), types.Photo):
        raise PolicyError(
            f"clone {label} live photo has no downloadable photo and cannot be "
            "copied losslessly"
        )
    return video


def ensure_live_photo_allowed(messages, source=None) -> None:
    """Validate Live Photo metadata and refuse protected Live Photos."""
    source_protected = bool(getattr(source, "noforwards", False))
    for message in messages:
        media = getattr(message, "media", None)
        if not is_live_photo(media):
            continue
        if source_protected or getattr(message, "noforwards", False):
            raise PolicyError(
                f"clone source message {message.id} is a protected live photo "
                "and cannot be copied without bypassing content protection"
            )
        live_photo_video(media, message_id=message.id)


def _live_video_upload_name(video: types.Document, path: Path) -> str:
    for attr in getattr(video, "attributes", None) or ():
        if isinstance(attr, types.DocumentAttributeFilename) and attr.file_name:
            return attr.file_name
    if not path.suffix:
        return f"{path.stem}.mp4"
    return path.name


async def _refresh_live_photo_video(
    tg, source, message_id: int, orig_video: types.Document
) -> types.Document:
    refreshed = await tg.get_messages(source, ids=message_id)
    if refreshed is None:
        raise PolicyError(
            f"clone live photo video refresh returned no message for {message_id}"
        )
    if getattr(refreshed, "noforwards", False):
        raise PolicyError(
            f"clone source message {message_id} is a protected live photo "
            "and cannot be copied without bypassing content protection"
        )
    fresh_video = live_photo_video(
        getattr(refreshed, "media", None), message_id=message_id
    )
    if (
        fresh_video is None
        or fresh_video.id != orig_video.id
        or fresh_video.access_hash != orig_video.access_hash
        or not fresh_video.file_reference
    ):
        raise PolicyError(
            f"clone live photo video refresh changed media identity for "
            f"source message {message_id}"
        )
    return fresh_video


def cached_live_photo_video(
    message, video: types.Document, workdir: Path
) -> Path | None:
    """Completed on-disk download matching ``video``'s size, or None."""
    target = workdir / f"live-{message.id}"
    size = getattr(video, "size", None)
    cached = completed_download(target)
    if (
        isinstance(size, int)
        and size > 0
        and cached is not None
        and cached.is_file()
        and cached.stat().st_size == size
    ):
        return cached
    return None


async def download_live_photo_video(
    tg,
    message,
    video: types.Document,
    workdir: Path,
    progress=None,
    *,
    source=None,
) -> Path:
    """Download a Live Photo's paired motion clip or fail with ``PolicyError``."""
    if getattr(source, "noforwards", False) or getattr(message, "noforwards", False):
        raise PolicyError(
            f"clone source message {message.id} is a protected live photo "
            "and cannot be copied without bypassing content protection"
        )
    if (hit := cached_live_photo_video(message, video, workdir)) is not None:
        return hit
    target = workdir / f"live-{message.id}"
    marker = complete_marker(target)
    size = getattr(video, "size", None)
    cached = completed_download(target)
    if cached is not None:
        cached.unlink(missing_ok=True)
    target.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    if isinstance(size, int) and size > CHUNK_SIZE:
        part = target.with_name(f"{target.name}.part")
        media_id = media_identity(video)
        offset = resume_offset(part, size, media_id)
        refresh_cb = (
            None
            if source is None
            else lambda: _refresh_live_photo_video(tg, source, message.id, video)
        )
        try:
            written = await download_resumable_windowed(
                tg,
                video,
                part,
                offset=offset,
                size=size,
                parallel=CLONE_TRANSFER_PARALLEL,
                checkpoint=lambda current: _write_checkpoint(
                    part, size, media_id, current
                ),
                progress=clone_progress.transfer_of(progress, message, "download"),
                should_stop=pace.exhausted,
                refresh_media=refresh_cb,
            )
        except NOT_REFUSALS:
            raise
        except (PolicyError, pace.CapReached):
            raise
        except Exception as exc:
            raise PolicyError(
                f"clone live photo video download refused for source message "
                f"{message.id}: {exc}"
            ) from exc
        if written != size and pace.exhausted():
            raise pace.CapReached(
                f"clone live photo video download paused at {written}/{size} bytes "
                f"for source message {message.id}"
            )
        if written != size:
            raise PolicyError(
                f"clone live photo video download stopped at {written}/{size} bytes "
                f"for source message {message.id}"
            )
        os.replace(part, target)
        download_checkpoint(part).unlink(missing_ok=True)
        marker.touch()
        return target
    try:
        downloaded = await tg.download_media(video, file=target)
    except telethon_errors.FileReferenceExpiredError as exc:
        if source is None:
            raise PolicyError(
                f"clone live photo video download refused for source message "
                f"{message.id}: {exc}"
            ) from exc
        refreshed_video = await _refresh_live_photo_video(tg, source, message.id, video)
        try:
            downloaded = await tg.download_media(refreshed_video, file=target)
        except NOT_REFUSALS:
            raise
        except Exception as retry_exc:
            raise PolicyError(
                f"clone live photo video download refused for source message "
                f"{message.id}: {retry_exc}"
            ) from retry_exc
    except NOT_REFUSALS:
        raise
    except Exception as exc:
        raise PolicyError(
            f"clone live photo video download refused for source message "
            f"{message.id}: {exc}"
        ) from exc
    if downloaded is None:
        raise PolicyError(
            f"clone live photo video download failed for source message {message.id}"
        )
    path = Path(downloaded)
    if path.parent == target.parent:
        atomic.replace_text(marker, "" if path == target else path.name, durable=False)
    return path


async def uploaded_live_photo_video(
    tg,
    message,
    video: types.Document,
    workdir: Path,
    progress=None,
    *,
    video_path: Path | None = None,
    destination=None,
    source=None,
) -> types.InputDocument:
    """Upload and register a Live Photo's paired motion clip as ``InputDocument``."""
    if getattr(source, "noforwards", False) or getattr(message, "noforwards", False):
        raise PolicyError(
            f"clone source message {message.id} is a protected live photo "
            "and cannot be copied without bypassing content protection"
        )
    downloaded_path = (
        video_path
        if video_path is not None
        else await download_live_photo_video(
            tg, message, video, workdir, progress, source=source
        )
    )
    attributes: list = list(getattr(video, "attributes", None) or ())
    has_thumb = document_thumb(video) is not None
    if not has_thumb:
        video_file = await upload_parts(
            tg,
            downloaded_path,
            parallel=CLONE_TRANSFER_PARALLEL,
            file_name=_live_video_upload_name(video, downloaded_path),
            progress=clone_progress.transfer_of(progress, message, "upload"),
        )
        video_thumb = None
    else:
        thumb_path = workdir / f"live-thumb-{message.id}"
        try:
            async with asyncio.TaskGroup() as group:
                file_task = group.create_task(
                    upload_parts(
                        tg,
                        downloaded_path,
                        parallel=CLONE_TRANSFER_PARALLEL,
                        file_name=_live_video_upload_name(video, downloaded_path),
                        progress=clone_progress.transfer_of(
                            progress, message, "upload"
                        ),
                    )
                )
                thumb_task = group.create_task(
                    uploaded_thumb(tg, message, video, thumb_path, target=video)
                )
        except ExceptionGroup as eg:
            raise _first_group_exception(eg) from eg
        video_file = file_task.result()
        video_thumb = thumb_task.result()
    peer = types.InputPeerSelf() if destination is None else destination
    try:
        stored = await tg(
            functions.messages.UploadMediaRequest(
                peer=peer,
                media=types.InputMediaUploadedDocument(
                    file=video_file,
                    mime_type=getattr(video, "mime_type", None) or "video/mp4",
                    attributes=attributes,
                    nosound_video=_plain_video(attributes) or None,
                    thumb=video_thumb,
                ),
            )
        )
    except NOT_REFUSALS:
        raise
    except Exception as exc:
        raise PolicyError(
            f"clone live photo video upload refused for source message "
            f"{message.id}: {exc}"
        ) from exc
    stored_doc = (
        stored.document if isinstance(stored, types.MessageMediaDocument) else None
    )
    if not isinstance(stored_doc, types.Document):
        raise PolicyError(
            f"clone live photo video upload returned {type(stored).__name__} "
            f"without a Document for source message {message.id}"
        )
    input_video = telethon_utils.get_input_document(stored_doc)
    if not isinstance(input_video, types.InputDocument):
        raise PolicyError(
            f"clone live photo video upload returned non-reusable document "
            f"for source message {message.id}"
        )
    return input_video


def _first_group_exception(eg: ExceptionGroup) -> BaseException:
    for exc in eg.exceptions:
        if isinstance(exc, NOT_REFUSALS):
            return exc
    return eg.exceptions[0]


@trace.timed_clone_stage("upload")
async def uploaded_media(
    tg,
    message,
    path,
    progress=None,
    *,
    destination=None,
    source=None,
    live_video_path: Path | None = None,
):
    spoiler = getattr(message.media, "spoiler", None) or None
    if isinstance(message.media, types.MessageMediaPhoto):
        video = live_photo_video(message.media, message_id=message.id)
        if video is None:
            input_file = await upload_parts(
                tg,
                path,
                parallel=CLONE_TRANSFER_PARALLEL,
                file_name=upload_name(message, path),
                progress=clone_progress.transfer_of(progress, message, "upload"),
            )
            return types.InputMediaUploadedPhoto(file=input_file, spoiler=spoiler)
        if getattr(source, "noforwards", False) or getattr(
            message, "noforwards", False
        ):
            raise PolicyError(
                f"clone source message {message.id} is a protected live photo "
                "and cannot be copied without bypassing content protection"
            )
        workdir = Path(path).parent
        try:
            async with asyncio.TaskGroup() as group:
                file_task = group.create_task(
                    upload_parts(
                        tg,
                        path,
                        parallel=CLONE_TRANSFER_PARALLEL,
                        file_name=upload_name(message, path),
                        progress=clone_progress.transfer_of(
                            progress, message, "upload"
                        ),
                    )
                )
                video_task = group.create_task(
                    uploaded_live_photo_video(
                        tg,
                        message,
                        video,
                        workdir,
                        progress,
                        video_path=live_video_path,
                        destination=destination,
                        source=source,
                    )
                )
        except ExceptionGroup as eg:
            raise _first_group_exception(eg) from eg
        return types.InputMediaUploadedPhoto(
            file=file_task.result(),
            spoiler=spoiler,
            live_photo=True,
            video=video_task.result(),
        )
    document = message.media.document
    attributes, detached_stickerset = reupload_document_attributes(document)
    if detached_stickerset:
        note(
            f"warning: clone source message {message.id}: reuploaded sticker "
            "detached from source sticker set"
        )
    video_timestamp = getattr(message.media, "video_timestamp", None)
    has_thumb = document_thumb(document) is not None
    has_cover = isinstance(getattr(message.media, "video_cover", None), types.Photo)
    if not has_thumb and not has_cover:
        input_file = await upload_parts(
            tg,
            path,
            parallel=CLONE_TRANSFER_PARALLEL,
            file_name=upload_name(message, path),
            progress=clone_progress.transfer_of(progress, message, "upload"),
        )
        thumb = None
        video_cover = None
    else:
        thumb_path = Path(path).with_name(f"thumb-{message.id}")
        cover_path = Path(path).with_name(f"cover-{message.id}")
        try:
            async with asyncio.TaskGroup() as group:
                file_task = group.create_task(
                    upload_parts(
                        tg,
                        path,
                        parallel=CLONE_TRANSFER_PARALLEL,
                        file_name=upload_name(message, path),
                        progress=clone_progress.transfer_of(
                            progress, message, "upload"
                        ),
                    )
                )
                thumb_task = (
                    group.create_task(uploaded_thumb(tg, message, document, thumb_path))
                    if has_thumb
                    else None
                )
                cover_task = (
                    group.create_task(
                        uploaded_video_cover(
                            tg, message, cover_path, destination=destination
                        )
                    )
                    if has_cover
                    else None
                )
        except ExceptionGroup as eg:
            raise eg.exceptions[0] from eg
        input_file = file_task.result()
        thumb = thumb_task.result() if thumb_task is not None else None
        video_cover = cover_task.result() if cover_task is not None else None
    return types.InputMediaUploadedDocument(
        file=input_file,
        mime_type=getattr(document, "mime_type", None) or "application/octet-stream",
        attributes=attributes,
        nosound_video=_plain_video(attributes) or None,
        spoiler=spoiler,
        thumb=thumb,
        video_cover=video_cover,
        video_timestamp=video_timestamp,
    )


def cache_dir(clone_state: state.CloneState) -> Path:
    """Per-clone reupload download cache. Survives a failed batch."""
    return state.clones_dir() / f"{clone_state.clone_id}-media"


def ensure_cache_dir(clone_state: state.CloneState) -> Path:
    """`cache_dir`, created with every level under the state root 0700."""
    return ensure_state_dir("clones", cache_dir(clone_state).name)


def clear_batch_cache(clone_state: state.CloneState, source_ids) -> None:
    """Remove cached download files for settled ``source_ids`` only, leaving any
    concurrently prefetched batches untouched; drop the directory when empty."""
    directory = cache_dir(clone_state)
    if not directory.is_dir():
        return
    prefixes = (
        tuple(f"src-{sid}" for sid in source_ids)
        + tuple(f"thumb-{sid}" for sid in source_ids)
        + tuple(f"cover-{sid}" for sid in source_ids)
        + tuple(f"live-{sid}" for sid in source_ids)
        + tuple(f"live-thumb-{sid}" for sid in source_ids)
    )
    for entry in list(directory.iterdir()):
        name = entry.name
        if any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes):
            entry.unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError:
        pass


class MediaPrefetcher:
    """Bounded background downloader overlapping batch N+1 fetch with batch N send."""

    def __init__(self, tg, clone_state: state.CloneState, source, paces, progress):
        self._tg = tg
        self._clone_state = clone_state
        self._source = source
        self._paces = paces
        self._progress = progress
        self._tasks: dict[int, asyncio.Task[Path | None]] = {}
        self._sem = asyncio.Semaphore(2)

    def schedule(self, messages) -> None:
        if pace.exhausted():
            return
        cache = ensure_cache_dir(self._clone_state)
        for message in messages:
            media = getattr(message, "media", None)
            if not isinstance(
                media, (types.MessageMediaPhoto, types.MessageMediaDocument)
            ):
                continue
            if is_live_photo(media):
                continue
            if message.id in self._tasks or cached_download(message, cache) is not None:
                continue
            self._tasks[message.id] = asyncio.create_task(self._fetch(message, cache))

    async def _fetch(self, message, cache: Path) -> Path | None:
        async with self._sem:
            if pace.exhausted():
                return None
            if (hit := cached_download(message, cache)) is not None:
                return hit
            await self._paces.media.wait()
            return await download_for_reupload(
                self._tg, message, cache, self._progress, source=self._source
            )

    async def wait_for(self, message_id: int) -> Path | None:
        task = self._tasks.pop(message_id, None)
        if task is None:
            return None
        path = await task
        return path if path is not None and path.is_file() else None

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def complete_marker(target: Path) -> Path:
    """Sibling file that means "this cached download finished".

    Size alone cannot prove it: a pre-fix binary killed mid-stripe left a
    full-size sparse file at the final name, which the reuse check would
    upload as if it were the real media.
    """
    return target.with_name(f"{target.name}.done")


def completed_download(target: Path) -> Path | None:
    """The finished download for ``target``, or None.

    The marker names the file when Telethon chose it (a one-chunk download
    gets an extension); an empty marker means ``target`` itself.
    """
    try:
        name = complete_marker(target).read_text().strip()
    except OSError:
        return None
    if not name or Path(name).name != name:
        return target
    return target.with_name(name)


def download_checkpoint(part: Path) -> Path:
    """Sidecar recording how much of ``part`` is proven media bytes."""
    return part.with_name(f"{part.name}.offset")


def _write_checkpoint(part: Path, size: int, media_id: int | None, offset: int) -> None:
    atomic.replace_text(
        download_checkpoint(part),
        json.dumps({"size": size, "media_id": media_id, "offset": offset}),
    )


def resume_offset(part: Path, size: int, media_id: int | None) -> int:
    """Bytes of ``part`` that may be kept, truncating it to that point.

    Without a checkpoint no byte is proven — a killed pre-resume run left a
    full-size *sparse* `.part` behind, and reusing it would upload zeroes as
    media. A checkpoint whose recorded size or media id differs describes
    another file. Either way the partial is dropped and the download restarts.
    """
    record_path = download_checkpoint(part)
    try:
        record = json.loads(record_path.read_text())
        offset = record["offset"]
        recorded = (record["size"], record["media_id"])
    except (OSError, ValueError, KeyError, TypeError):
        offset, recorded = None, None
    kept = keep_proven_bytes(part, offset) if recorded == (size, media_id) else None
    if kept is None:
        part.unlink(missing_ok=True)
        record_path.unlink(missing_ok=True)
        return 0
    return kept


def cached_download(message, workdir: Path) -> Path | None:
    """Completed on-disk download matching ``message``'s size, or None."""
    target = workdir / f"src-{message.id}"
    size = media_byte_size(message)
    cached = completed_download(target)
    if (
        size is not None
        and cached is not None
        and cached.is_file()
        and cached.stat().st_size == size
    ):
        return cached
    return None


async def _refresh_source_media(tg, source, message_id: int):
    refreshed = await tg.get_messages(source, ids=message_id)
    if refreshed is None or getattr(refreshed, "media", None) is None:
        raise PolicyError(
            f"clone media file reference refresh returned no media for "
            f"message {message_id}"
        )
    if getattr(refreshed, "noforwards", False) and is_live_photo(refreshed.media):
        raise PolicyError(
            f"clone source message {message_id} is a protected live photo "
            "and cannot be copied without bypassing content protection"
        )
    return refreshed.media


@trace.timed_clone_stage("download")
async def download_for_reupload(
    tg, message, workdir: Path, progress=None, *, source=None
) -> Path:
    if (hit := cached_download(message, workdir)) is not None:
        return hit
    target = workdir / f"src-{message.id}"
    marker = complete_marker(target)
    size = media_byte_size(message)
    cached = completed_download(target)
    if cached is not None:
        cached.unlink(missing_ok=True)
    target.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    if size is not None and size > CHUNK_SIZE:
        part = target.with_name(f"{target.name}.part")
        media_id = media_identity(message.media)
        offset = resume_offset(part, size, media_id)
        refresh_cb = (
            None
            if source is None
            else lambda: _refresh_source_media(tg, source, message.id)
        )
        written = await download_resumable_windowed(
            tg,
            message.media,
            part,
            offset=offset,
            size=size,
            parallel=CLONE_TRANSFER_PARALLEL,
            checkpoint=lambda current: _write_checkpoint(part, size, media_id, current),
            progress=clone_progress.transfer_of(progress, message, "download"),
            should_stop=pace.exhausted,
            refresh_media=refresh_cb,
        )
        if written != size and pace.exhausted():
            raise pace.CapReached(
                f"clone media download paused at {written}/{size} bytes for "
                f"source message {message.id}"
            )
        if written != size:
            raise PolicyError(
                f"clone media download stopped at {written}/{size} bytes "
                f"for source message {message.id}"
            )
        os.replace(part, target)
        download_checkpoint(part).unlink(missing_ok=True)
        marker.touch()
        return target
    download_target = message
    if isinstance(getattr(message, "media", None), types.MessageMediaPhoto):
        reordered = _photo_with_largest_size_last(message.media)
        if reordered is not message.media:
            download_target = copy.copy(message)
            download_target.media = reordered
    downloaded = await tg.download_media(download_target, file=target)
    if downloaded is None:
        raise PolicyError(f"clone media download failed at source message {message.id}")
    path = Path(downloaded)
    if path.parent == target.parent:
        atomic.replace_text(marker, "" if path == target else path.name, durable=False)
    return path


async def expired_preview(tg, source, messages, error):
    if len(messages) != 1 or getattr(error, "message", None) != "WEBPAGE_NOT_FOUND":
        return None
    item = messages[0]
    if not isinstance(item.media, types.MessageMediaWebPage) or source is None:
        return None
    rows = await tg.get_messages(source, ids=[item.id])
    fresh = rows[0] if rows else None
    media = getattr(fresh, "media", None)
    original_url = getattr(item.media.webpage, "url", None)
    if not (
        isinstance(media, types.MessageMediaWebPage)
        and isinstance(media.webpage, types.WebPageEmpty)
        and original_url
        and media.webpage.url == original_url
        and not getattr(fresh, "noforwards", False)
        and not getattr(media, "ttl_seconds", None)
        and all(
            getattr(item, k, None) == getattr(fresh, k, None)
            for k in (
                "id",
                "message",
                "entities",
                "reply_to",
                "rich_message",
                "edit_date",
                "peer_id",
            )
        )
    ):
        raise PolicyError(
            f"cannot confirm expired preview for message {item.id}"
        ) from error
    result = copy.copy(item)
    result.media = media
    note(f"warning: preview expired on message {item.id}, preserving text and links")
    return result
