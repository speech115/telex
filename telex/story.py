"""Stories: https://core.telegram.org/api/stories. Looking here never tells the author that they were seen:
only stories.readStories and stories.incrementStoryViews do, and neither is called."""

from telethon import errors, utils
from telethon.tl import functions as f
from telethon.tl import types as t

from . import api
from .view import brief, essence

MOST = 100


async def named(a, peer, ids: list[int]) -> list:
    found = []
    for i in range(0, len(ids), MOST):
        try:
            found += (await a(f.stories.GetStoriesByIDRequest(peer, ids[i : i + MOST]))).stories
        except errors.BadRequestError as e:
            if "STORIES_NEVER_CREATED" not in str(e):
                raise
    return [s for s in found if isinstance(s, t.StoryItem)]


def as_message(a, chat: int, s):
    number, kind = utils.resolve_id(chat)
    m = t.Message(s.id, kind(number), s.date, s.caption or "", media=s.media, entities=s.entities)
    m._finish_init(a, {}, None)  # pyright: ignore[reportAttributeAccessIssue] - Telethon adds it as it runs
    return m


async def one(a, peer, id: int):
    if not (found := await named(a, peer, [id])):
        raise api.Refused(f"story {id} cannot be seen: it has expired, was deleted, or is not open to this account")
    return as_message(a, await a.marked(peer), found[0])


def row(a, chat: int, s) -> dict:
    said = brief(as_message(a, chat, s))
    about = {"story_id": s.id, "expires": s.expire_date.isoformat(timespec="seconds"), "on_profile": s.pinned, "protected": s.noforwards,
             "out": s.out, "views": s.views and s.views.views_count, "forwarded": essence(s.fwd_from),
             "areas": [{k: v for k, v in essence(x).items() if k != "coordinates"} for x in s.media_areas or ()]}  # fmt: skip
    return {k: v for k, v in (about | {k: said.get(k) for k in ("date", "text", "media", "file")}).items() if v}


async def listed(a, peer, which: str, before: int, limit: int) -> dict:
    if which == "now":
        r = (await a(f.stories.GetPeerStoriesRequest(peer))).stories
        whole = [s for s in r.stories if isinstance(s, t.StoryItem) and not s.min]
        whole += await named(a, peer, [s.id for s in r.stories if isinstance(s, t.StoryItemSkipped) or getattr(s, "min", False)])
        rows = sorted((s for s in whole if not before or s.id < before), key=lambda s: s.id, reverse=True)
        rows, more = rows[:limit], len(rows) > limit
    elif which in ("pinned", "archive"):
        ask = f.stories.GetPinnedStoriesRequest if which == "pinned" else f.stories.GetStoriesArchiveRequest
        try:
            r = await a(ask(peer, before, min(limit, MOST)))
        except (errors.ChatAdminRequiredError, errors.PeerIdInvalidError):
            raise api.Refused("the archive of stories is open only to the one who posted them") from None
        rows = [s for s in r.stories if isinstance(s, t.StoryItem)]
        more = len(r.stories) >= min(limit, MOST) and r.count > len(r.stories)
    else:
        raise api.Refused("stories is now, pinned or archive")
    more = {"older": "there are more: go on with `before_id`"} if more else {}
    return more | {"stories": [row(a, await a.marked(peer), s) for s in rows]}
