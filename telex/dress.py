"""What a new copy looks like: the picture and the words of its source, and, when asked for, a group for the comments.

Only what is empty is filled, so nothing the owner has chosen is written over. A moving picture becomes a still one.
"""

import contextlib

from telethon import errors
from telethon.tl import functions, types


async def full(client, channel: int):
    peer = await client.get_input_entity(types.PeerChannel(channel))
    return peer, await client(functions.channels.GetFullChannelRequest(peer))


async def look(client, source: int, copy: int) -> dict[str, str]:
    """Returns what Telegram refused, and why: a copy without its picture is still a copy."""
    (_, a), (there, b) = await full(client, source), await full(client, copy)
    a, b, refused = a.full_chat, b.full_chat, {}
    if a.about and not b.about:
        try:
            await client(functions.messages.EditChatAboutRequest(there, a.about))
        except errors.RPCError as e:
            refused["about"] = type(e).__name__
    if isinstance(a.chat_photo, types.Photo) and not isinstance(b.chat_photo, types.Photo):
        try:
            still = types.Photo(**{k: getattr(a.chat_photo, k) for k in ("id", "access_hash", "file_reference", "date", "sizes", "dc_id")})
            picture = await client.upload_file(await client.download_media(still, bytes), file_name="photo.jpg")
            await client(functions.channels.EditPhotoRequest(there, types.InputChatUploadedPhoto(file=picture)))
        except errors.RPCError as e:
            refused["photo"] = type(e).__name__
    return refused


async def group(client, source: int, copy: int) -> int | None:
    """Telegram repeats in the group only what is posted after the two are linked, so this comes before the first post."""
    _, whole = await full(client, source)
    if not (talk := whole.full_chat.linked_chat_id):
        return None
    title = next((c.title for c in whole.chats if c.id == talk), "comments")
    made = (await client(functions.channels.CreateChannelRequest(f"[Clone] {title}"[:128], "", megagroup=True))).chats[0]
    new, there = [await client.get_input_entity(types.PeerChannel(c)) for c in (made.id, copy)]
    with contextlib.suppress(errors.ChatNotModifiedError):
        await client(functions.channels.TogglePreHistoryHiddenRequest(new, enabled=False))
    await client(functions.channels.SetDiscussionGroupRequest(there, new))
    await look(client, talk, made.id)
    return made.id
