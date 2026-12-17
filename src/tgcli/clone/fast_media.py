"""Compare Telegram objects and complete, aligned server hash ranges."""

from telethon import errors
from telethon.tl import functions, types

from tgcli import pace
from tgcli.media_extract import best_photo_size, photo_best_byte_size
from tgcli.tg_errors import NOT_REFUSALS


def _location(file):
    if isinstance(file, types.Photo):
        best = best_photo_size(file)
        if not best or not best.type:
            return None
        cls, variant, size = (
            types.InputPhotoFileLocation,
            best.type,
            photo_best_byte_size(file),
        )
    elif isinstance(file, types.Document):
        cls, variant, size = types.InputDocumentFileLocation, "", file.size
    else:
        return None
    if not size or size < 0 or not file.id:
        return None
    return cls(file.id, file.access_hash, file.file_reference, variant), size


async def _blocks(tg, location, size, spacing):
    offset = 0
    blocks = []
    while offset < size:
        await spacing.wait()
        if pace.exhausted():
            return None
        try:
            rows = await tg(functions.upload.GetFileHashesRequest(location, offset))
        except NOT_REFUSALS:
            raise
        except errors.RPCError:
            return None
        if not isinstance(rows, (list, tuple)) or not rows:
            return None
        for row in rows:
            if (
                not isinstance(row, types.FileHash)
                or row.offset != offset
                or not 0 < row.limit <= size - offset
                or not isinstance(row.hash, bytes)
                or len(row.hash) != 32
            ):
                return None
            offset += row.limit
            blocks.append((offset, row.hash))
    return blocks


async def compare_files(tg, x, y, spacing):
    a, b = _location(x), _location(y)
    if not a or not b or a[1] != b[1] or type(x) is not type(y):
        return None
    if x.id == y.id and x.dc_id == y.dc_id and a[0].thumb_size == b[0].thumb_size:
        return "same_object", True
    left = await _blocks(tg, *a, spacing)
    if not left:
        return None
    right = await _blocks(tg, *b, spacing)
    if not right or [i for i, _ in left] != [i for i, _ in right]:
        return None
    return "server_hashes", left == right
