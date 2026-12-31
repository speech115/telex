"""News of large groups as they come.

Telegram sends little by itself about a large group that nobody looks at, and Telethon asks only every 15 minutes: what was
deleted in between is never seen. A group about which a client asks every half a minute counts as open, and all of its news
comes at once. Telegram allows ten of them:
https://core.telegram.org/api/updates#subscribing-to-updates-of-channels-supergroups"""

import asyncio
import sys
import time
from datetime import UTC, datetime

from telethon import errors, utils
from telethon.tl import functions, types

from . import tg
from .history import CLOSED

MOST, AGAIN, SOONEST, LATEST = 10, 600, 10, 30


async def chosen(a: tg.Account) -> list[int]:
    """Those where the owner speaks, then the busiest."""
    return [p for p in await a.log.aloof("busiest", a._self_id) if a.kinds.get(p) != "channel"][:MOST]


async def look(a: tg.Account, chat: int) -> int:
    """How soon Telegram wants to be asked again."""
    box, (channel, _) = a._message_box, utils.resolve_id(chat)
    state, known = box.map.get(channel), a._mb_entity_cache.get(channel)
    if not state or not known or channel in box.getting_diff_for:
        return LATEST
    news = await a(functions.updates.GetChannelDifferenceRequest(
        types.InputChannel(known.id, known.hash), types.ChannelMessagesFilterEmpty(), state.pts, limit=10))
    place = getattr(news.dialog, "pts", 0) if isinstance(news, types.updates.ChannelDifferenceTooLong) else news.pts
    if channel in box.map and box.map[channel].pts < place:  # it did not come by itself: Telethon fetches it in its own order
        late = types.UpdateChannelTooLong(channel, place)
        await a._updates_queue.put(types.Updates([late], [], [], datetime.now(UTC), 0))
    return news.timeout or LATEST


async def keep(a: tg.Account) -> None:
    tg.ERRAND.set(tg.Errand.BACKGROUND)
    open_, looked = [], 0.0
    while True:
        wait = LATEST
        try:
            if a.online and not a.returning:
                if not looked or time.monotonic() - looked > AGAIN:
                    open_, looked = await chosen(a), time.monotonic()
                for chat in list(open_):
                    try:
                        wait = min(wait, await look(a, chat))
                    except CLOSED:
                        open_.remove(chat)
                    except errors.FloodWaitError:
                        raise
                    except errors.RPCError as e:  # the others are asked all the same
                        print(f"{a.alias}: groups: {type(e).__name__}", file=sys.stderr)
        except errors.FloodWaitError as e:
            wait = e.seconds + 1
        except (ConnectionError, TimeoutError):
            pass
        except Exception as e:  # noqa: BLE001
            print(f"{a.alias}: groups: {type(e).__name__}: {e}", file=sys.stderr)
        await asyncio.sleep(max(wait, SOONEST))
