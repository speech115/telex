import asyncio
import re
import time

from . import api, tg
from .memory import Memory, now_ms

LONGEST = 45
STEP = 0.2
LEAVING = asyncio.Event()
FULL = 3


def places(after: str, aliases: list[str]) -> dict[str, int]:
    everybody, *own = after.split("/")
    return dict.fromkeys(aliases, number(everybody)) | {alias: number(n) for alias, _, n in (x.rpartition(":") for x in own)}


def cursor(at: dict[str, int]) -> int | str:
    first = min(at.values())
    own = [f"{alias}:{n}" for alias, n in at.items() if n != first]
    return "/".join([str(first), *own]) if own else first


def number(after: str) -> int:
    if after == "now":
        return Memory.tick()
    if re.fullmatch(r"\d+", after):
        n = int(after)
    else:
        n = int(tg.moment(after).timestamp() * 1000) - 1
    if n > max(Memory.clock, now_ms()) + 60_000:
        raise api.Refused("this cursor lies in the future: it is not one of this Telex. Begin with after=now")
    return n


def what(since: int, came: int, edited, heard, deleted) -> str:
    if deleted:
        return "deleted"
    if came > since:
        return "new"
    return "heard" if not edited or heard and tg.millis(heard) >= tg.millis(edited) else "edited"


async def since(accounts: list[tg.Account], at: dict[str, int], wait: float, settle: float, limit: int,
                chat: str = "", sender: str = "", query: str = "") -> tuple[dict[str, int], list, dict]:  # fmt: skip
    if limit < 1:
        raise api.Refused("limit must be at least 1")
    wishes, strangers = [], {}
    for a in accounts:
        try:
            ids = [await a.marked(await a.get_input_entity(x)) if x else 0 for x in (chat, sender)]
        except api.Refused as e:
            strangers[a.alias] = e
            continue
        wishes.append((a, dict(zip(("chat", "sender"), ids, strict=True)) | {
            "me": 0 if sender else await a.marked(tg.types.InputPeerSelf()), "query": query}))  # fmt: skip
    if not wishes:
        raise strangers.popitem()[1]
    more = {"left_out": {alias: str(e) for alias, e in strangers.items()}} if strangers else {}
    if begun := max((a.log.begun for a, _ in wishes if a.log.begun > at[a.alias]), default=0):
        more["note"] = f"news are kept from {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(begun / 1000))} on: what was changed before is not told"
    started, seen, rows, last, spoken = time.monotonic(), -1, [], 0, 0.0

    def reached(n: int) -> dict[str, int]:
        return at | {a.alias: max(n, at[a.alias]) for a, _ in wishes}

    while True:
        gens = [(a.log.changed, a.log.changed.gen) for a, _ in wishes]
        head = max(a.log.head() for a, _ in wishes)
        if head != seen:
            rows, seen = look(wishes, at, limit + 1), head
            if rows and rows[-1][1][0] != last:
                last, spoken = rows[-1][1][0], time.monotonic()
            if not rows:
                at = reached(head)
        waited = time.monotonic() - started
        silent = max(now_ms() - last, 1000 * (time.monotonic() - spoken))
        if rows and (len(rows) > limit or silent >= 1000 * settle
                     or now_ms() - rows[0][1][0] >= 1000 * settle * FULL or waited >= wait + settle * FULL):  # fmt: skip
            break
        if not rows and waited >= wait or LEAVING.is_set():
            return at, [], more
        if getattr(asyncio, "wait", None) is None:
            await asyncio.sleep(STEP)
        else:
            if rows:
                rem = min(
                    settle - silent / 1000,
                    settle * FULL - (now_ms() - rows[0][1][0]) / 1000,
                    wait + settle * FULL - waited,
                )
                rem = max(0.001, rem)
            else:
                rem = max(0.001, wait - waited)
            await _wait_any(gens, rem)
    told = [(a, tg.recall(*row[4:]) | {"what": what(at[a.alias], *row[1:4], row[7])}) for a, row in rows[:limit]]
    if len(rows) > limit:
        return reached(rows[limit - 1][1][0]), told, more | {"more": "ask again at once with `next`"}
    return reached(seen), told, more


async def _wait_any(gens: list[tuple], timeout: float) -> None:
    if LEAVING.is_set() or any(b.gen != g for b, g in gens):
        return
    tasks = [asyncio.create_task(b.wait(g, timeout=timeout)) for b, g in gens]
    tasks.append(asyncio.create_task(LEAVING.wait()))
    try:
        _, pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def look(wishes, at: dict[str, int], limit: int) -> list[tuple]:
    found = []
    for a, wish in wishes:
        said = a.log.match(wish["query"]) if wish["query"].strip() else ""
        skip = [p for p, kind in a.kinds.items() if kind == "channel" and p not in a.log.channels]
        found += [(a, row) for row in a.log.news(at[a.alias], limit, match=said, chat=wish["chat"], sender=wish["sender"],
                                                 me=wish["me"], skip=skip)]  # fmt: skip
    return sorted(found, key=lambda x: x[1][0])[:limit]


def grouped(told: list, lay, several: bool) -> list[dict]:
    chats: dict[tuple, list] = {}
    for a, row in told:
        chats.setdefault((a, row["chat_id"]), []).append(row)
    return [({"account": a.alias} if several else {}) | lay(a, sorted(rows, key=lambda r: r["id"]), chat)
            for (a, chat), rows in chats.items()]  # fmt: skip
