"""Telegram neither forwards nor repeats by reference what a protected channel holds; reading it is allowed.
https://core.telegram.org/api/files
"""

import asyncio
import copy as copying
import secrets
import time

from telethon import errors, utils
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from . import instead, match, proof
from .tg import BIG, LANES, PIECE, weight

KEPT = 3600  # loose pieces live "between several minutes and several hours": the same page
STALE = (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError, errors.FileReferenceEmptyError)
MISSING = (errors.FilePartMissingError, errors.FilePart0MissingError)


class Unfit(Exception):
    pass


def swapped(value, new: dict[int, object]):
    if isinstance(value, list | tuple):
        return [swapped(v, new) for v in value]
    if isinstance(value, types.Photo | types.Document):
        return new.get(value.id, value)
    if isinstance(value, types.WebPage) or not (isinstance(value, types.TLObject) or hasattr(value, "to_dict")):
        return value
    value = copying.copy(value)
    for name in proof.field_names(value):
        old = getattr(value, name, None)
        if name.endswith("_id") and isinstance(old, int) and old in new:
            setattr(value, name, new[old].id)
        else:
            setattr(value, name, swapped(old, new))
    return value


class Carrier:
    def __init__(self, client, ledger, source, copy, room):
        self.client, self.ledger, self.source, self.copy, self.room = client, ledger, source, copy, room

    async def message(self, message):
        new = {x.id: await self.ready(message, x) for x in match.things((message.media, message.rich_message))}
        message = copying.copy(message)
        message.media, message.rich_message = swapped(message.media, new), swapped(message.rich_message, new)
        return message

    async def ready(self, message, thing):
        if row := self.ledger.file(thing.id):
            handle, at = row
            with BinaryReader(handle) as reader:
                kept = reader.tgread_object()
            if not at:
                return kept
            [there] = await self.client.get_messages(self.copy, ids=[at])
            held = match.things((there.media, there.rich_message)) if there else []
            if found := next((x for x in held if x.id == kept.id), None):
                return found
        new = await self.sent_up(message, thing)
        self.ledger.keep_file(thing.id, new)
        return new

    async def sent_up(self, message, thing):
        for last in (False, False, True):
            media, places = await self.media(message, thing)
            try:
                made = await self.client(functions.messages.UploadMediaRequest(self.copy, media))
                break
            except (*MISSING, errors.FilePartsInvalidError):
                self.ledger.forget_pieces(places)
                if last:
                    raise
        self.ledger.forget_pieces(places)
        new = getattr(made, "photo", None) or getattr(made, "document", None)
        if type(new) is not type(thing):
            raise Unfit(f"Telegram made {type(made).__name__} of {type(thing).__name__}")
        return new

    async def media(self, message, thing) -> tuple[object, list[str]]:
        name = str(thing.id)
        if isinstance(thing, types.Photo):
            size = max(thing.sizes, key=weight)
            return types.InputMediaUploadedPhoto(await self.file(message, thing, name, size, "photo.jpg")), [name]
        file, small = await self.file(message, thing, name, None, "file"), None
        if sizes := [s for s in thing.thumbs or [] if isinstance(s, types.PhotoSize | types.PhotoSizeProgressive)]:
            small = await self.file(message, thing, f"{name} small", max(sizes, key=weight), "thumb.jpg")
        kinds = {type(a) for a in thing.attributes}
        shown = kinds & {types.DocumentAttributeVideo, types.DocumentAttributeAudio, types.DocumentAttributeAnimated,
                         types.DocumentAttributeSticker}  # fmt: skip
        return types.InputMediaUploadedDocument(
            file, thing.mime_type, [instead.loose(a) for a in thing.attributes], thumb=small, force_file=not shown or None,
            nosound_video=types.DocumentAttributeVideo in kinds and types.DocumentAttributeAnimated not in kinds or None,
        ), [name, f"{name} small"]  # fmt: skip

    async def file(self, message, thing, name: str, size, title: str):
        total = weight(size) if size else thing.size
        parts = -(-total // PIECE)
        if parts > self.room.parts:
            raise Unfit("the file is larger than this account may send")
        number, done = self.ledger.pieces(name, time.time() - KEPT, time.time(), secrets.randbits(63))
        shared = [thing]
        refresh_lock = asyncio.Lock()

        async def refresh(stale_ref: bytes):
            async with refresh_lock:
                if getattr(shared[0], "file_reference", None) != stale_ref:
                    return shared[0]
                [fresh] = await self.client.get_messages(self.source, ids=[message.id])
                held = match.things((fresh.media, fresh.rich_message)) if fresh else []
                found = next((x for x in held if x.id == thing.id), None)
                if found is None:
                    raise Unfit("the file is not in the post any more") from None
                shared[0] = found
                return found

        lanes = [asyncio.create_task(self.lane(message, shared, refresh, size, name, number, parts, total, n, done.get(n, n)))
                 for n in range(min(LANES, parts))]  # fmt: skip
        try:
            await asyncio.gather(*lanes)
        finally:
            for lane in lanes:
                lane.cancel()
            await asyncio.gather(*lanes, return_exceptions=True)
            self.ledger.flush_pieces()
        return types.InputFileBig(number, parts, title) if total > BIG else types.InputFile(number, parts, title, "")

    async def lane(self, message, shared, refresh, size, name, number, parts, total, lane: int, at: int) -> None:
        stuck = 0
        acked = at
        while acked < parts:
            cur = shared[0]
            stale_ref = getattr(cur, "file_reference", b"")
            q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=2)
            dl_at = acked

            async def producer(cur=cur, dl_at=dl_at, q=q) -> None:
                pieces = self.client.iter_download(place(cur, size), offset=dl_at * PIECE, stride=LANES * PIECE,
                                                   request_size=PIECE, file_size=total, dc_id=cur.dc_id)  # fmt: skip
                try:
                    async for piece in pieces:
                        if len(piece) != min(PIECE, total - dl_at * PIECE):
                            raise Unfit("Telegram gave less of the file than it has")
                        await q.put((dl_at, bytes(piece)))
                        dl_at += LANES
                        if dl_at >= parts:
                            break
                    else:
                        raise Unfit("Telegram gave less of the file than it has")
                    await q.put(None)
                finally:
                    await pieces.close()

            async def consumer(q=q) -> None:
                nonlocal acked, stuck
                while True:
                    item = await q.get()
                    if item is None:
                        return
                    idx, data = item
                    await self.client(
                        functions.upload.SaveBigFilePartRequest(number, idx, parts, data) if total > BIG
                        else functions.upload.SaveFilePartRequest(number, idx, data))  # fmt: skip
                    acked, stuck = idx + LANES, 0
                    self.ledger.piece(name, lane, acked)

            prod = asyncio.create_task(producer())
            cons = asyncio.create_task(consumer())
            try:
                await asyncio.gather(prod, cons)
            except STALE:  # https://core.telegram.org/api/file-references
                for task in (prod, cons):
                    task.cancel()
                await asyncio.gather(prod, cons, return_exceptions=True)
                if (stuck := stuck + 1) > 2:
                    raise
                await refresh(stale_ref)
            except BaseException:
                for task in (prod, cons):
                    task.cancel()
                await asyncio.gather(prod, cons, return_exceptions=True)
                raise


def place(thing, size):
    if size is None:
        return utils.get_input_location(thing)[1]
    kind = types.InputPhotoFileLocation if isinstance(thing, types.Photo) else types.InputDocumentFileLocation
    return kind(thing.id, thing.access_hash, thing.file_reference, size.type)
