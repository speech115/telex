import asyncio
import contextlib
import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from telethon import errors, events
from telethon.tl import types

from . import clone, dress, locks, lookup, quota, tg

HOUR, DAY = 3600, 86400
ALBUM = 1  # the pictures of one album come one by one
AGAIN = (5, 15, 60, 300, 900)  # after a copy that failed
SETTLE = 15  # Telegram repeats fresh posts among the comments with a delay
ORPHAN = "nobody knows which account runs this clone: start it once from the account that made the copy"


class Unknown(clone.Stop):
    """The copy holds messages that this source does not explain."""


@contextlib.contextmanager
def alone(state: Path, name: str = "clone.lock"):
    with (state / name).open("w") as lock:
        try:
            locks.hold(lock)
        except BlockingIOError:
            raise clone.Stop("another clone is running; try again later") from None
        yield


async def owned(client, ledger: clone.Ledger, sole: bool = False) -> bool:
    if ledger.owner is None:
        try:
            made = sole or (await client.get_entity(types.PeerChannel(ledger.chats.copy))).creator
        except (ValueError, errors.RPCError):
            made = False
        if not made:
            return False
        ledger.owner = (await client.get_me()).id
    return ledger.owner == (await client.get_me()).id


async def begun(client, path: Path, sole: bool) -> clone.Ledger | None:
    if not path.exists():
        return None
    with contextlib.ExitStack() as unwanted:
        ledger = unwanted.enter_context(contextlib.closing(clone.Ledger(path)))
        if not ledger.begun:
            return None
        if not await owned(client, ledger, sole):
            raise clone.Stop("this clone belongs to another account" if ledger.owner else ORPHAN)
        unwanted.pop_all()
    return ledger


async def book(client, path: Path, source: int, copy: int, above: clone.Posts | None = None, sole: bool = False) -> clone.Ledger:
    if ledger := await begun(client, path, sole):
        return ledger
    there = await client.get_input_entity(types.PeerChannel(copy))
    newest = await client.get_messages(there, limit=None if above else clone.BATCH)
    if len(newest) == clone.BATCH and all(isinstance(m, types.MessageService) for m in newest):
        newest = await client.get_messages(there, limit=None)
    held = [m for m in newest if not isinstance(m, types.MessageService)
            and not (above and lookup.repeated({m.id: m}, above.copy))]  # fmt: skip
    if held and not await clone.recognised(client, source, copy, above):
        raise Unknown("the copy already holds messages, there is no record here of how they got there, "
                      "and they are not a copy of this source. Give an empty private channel")  # fmt: skip
    owner = (await client.get_me()).id
    ledger = clone.Ledger(path)
    ledger.begin(source, copy, 0 if held or not newest else newest[0].id)
    ledger.owner = owner
    return ledger


def ledgers(state: Path) -> Iterator[clone.Ledger]:
    """Each one is open only until the next is asked for."""
    for path in sorted(state.glob("clone-*.db")):
        with contextlib.closing(clone.Ledger(path)) as ledger:
            if ledger.begun:
                yield ledger


async def sync(client, state: Path, source: int, copy: int, limit: int | None = None, sole: bool = False,
               comments: bool = False) -> dict:
    if source == copy:
        raise clone.Stop("a channel cannot be its own copy")
    with alone(state), alone(state, f"clone-{source}-{copy}.lock"), contextlib.ExitStack() as used:
        client.quota = quota.Quota(state / f"quota-{(await client.get_me()).id}.json")
        here, there = await clone.group(client, source), await clone.group(client, copy)
        posts = await book(client, state / f"clone-{source}-{copy}.db", source, copy, sole=sole)
        used.callback(posts.close)
        refused = {}
        if not posts.pairs():
            if comments and here and not there:
                there = await dress.group(client, source, copy)
            refused = await dress.look(client, source, copy)
        elif comments and here and not there:
            raise clone.Stop("a group for the comments can only be made before the first post is copied: "
                             "Telegram gives older posts no place for them")  # fmt: skip
        reports, unknown = {"posts": await clone.run(client, posts, limit)}, False
        if here and there:
            await asyncio.sleep(client.pause and SETTLE)
            above = clone.Posts(source, copy, posts.pairs(), frozenset(posts.left_out()))
            try:
                talk = await book(client, state / f"talk-{here}-{there}.db", here, there, above, sole)
            except Unknown:
                unknown = True  # the posts are copied all the same
            else:
                used.callback(talk.close)
                reports["comments"] = await clone.run(client, talk, limit, above)
    result = {leg: r.summary() | {"different": r.different, "check_bytes": sorted(r.rehash),
                                  "ids_by_outcome": lookup.listed(r.outcomes)}
              for leg, r in reports.items()}
    if here and not there:
        result["comments"] = {"ok": False, "missing": "the copy has no group for comments"}
    if unknown:
        result["comments"] = {"ok": False, "missing": "the group of the copy already holds messages, there is no record here "
                              "of how they got there, and they are not a copy of these comments: it is left as it is"}  # fmt: skip
    if refused:
        result["posts"]["look_refused"] = refused
    lookup.save(result, state / f"proof-{source}-{copy}.json")
    return result


def listed(state: Path, *owners: int | None) -> list[dict]:
    rows = []
    for ledger in ledgers(state):
        if owners and ledger.owner not in owners:
            continue
        source, copy, _ = ledger.chats
        row = {"source": -1000000000000 - source, "copy": -1000000000000 - copy,
               "copied_posts": len(ledger.pairs()), "auto": ledger.auto}  # fmt: skip
        verdict = state / f"proof-{source}-{copy}.json"
        if verdict.exists():
            row["checked"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(verdict.stat().st_mtime))
            row |= {leg: {k: v for k, v in found.items() if k not in lookup.DETAIL}
                    for leg, found in json.loads(verdict.read_text()).items()
                    if isinstance(found, dict)}  # fmt: skip
        rows.append(row)
    return rows


async def catch_up(client, state: Path, source: int, copy: int, sole: bool) -> bool:
    """Does not wait for the whole runs of other channels, which take minutes."""
    with alone(state, f"clone-{source}-{copy}.lock"):
        client.quota = quota.Quota(state / f"quota-{(await client.get_me()).id}.json")
        ledger = await begun(client, state / f"clone-{source}-{copy}.db", sole)
        if not ledger:
            return False
        with contextlib.closing(ledger):
            return await clone.catch_up(client, ledger)


async def due(client, state: Path, source: int, copy: int) -> bool:
    verdict = state / f"proof-{source}-{copy}.json"
    if not verdict.exists() or time.time() - verdict.stat().st_mtime > DAY:
        return True
    checked = json.loads(verdict.read_text())
    chats = {"posts": source, "comments": await clone.group(client, source)}
    for leg, chat in chats.items():
        if chat and "ids" in checked.get(leg, {}):
            peer = await client.get_input_entity(types.PeerChannel(chat))
            newest = await client.get_messages(peer, limit=1)
            if newest and newest[0].id > checked[leg]["ids"]:
                return True
    return False


async def keep(jobs) -> None:
    jobs.account.add_event_handler(jobs.heard, events.NewMessage())
    jobs.account.on_lost = jobs.lost
    jobs.account.on_own = jobs.posted
    while True:
        await fresh(jobs)
        await asyncio.sleep(HOUR)


async def fresh(jobs) -> None:
    for ledger in ledgers(jobs.state):
        try:
            if ledger.auto and await owned(jobs.account, ledger, jobs.sole):
                source, copy, _ = ledger.chats
                before = (source, copy) in jobs.failed
                await jobs.run(source, copy, only_if_due=True)
                if (source, copy) in jobs.failed and not before:
                    jobs.wake(source)
        except Exception as e:  # noqa: BLE001
            print(f"clones: {type(e).__name__}", file=sys.stderr)


class Jobs:
    def __init__(self, account, state: Path, turn: asyncio.Lock | None = None, sole: bool = True):
        self.account, self.state, self.sole = account, state, sole
        self.turn, self.running, self.failed, self.looked = turn or asyncio.Lock(), {}, {}, {}
        self.clients: dict[tuple[int, int], object] = {}
        self.tasks: set[asyncio.Task] = set()
        self.news: dict[int, float] = {}

    async def start(self, source: int, copy: int, limit: int | None = None, auto=None, comments: bool = False) -> str:
        ledger = await begun(self.account, self.state / f"clone-{source}-{copy}.db", self.sole)
        if ledger:
            with contextlib.closing(ledger):
                if auto is False:
                    ledger.auto = False
        if (source, copy) in self.running:
            return "already running"
        self.running[source, copy] = "waiting"
        task = asyncio.create_task(self.run(source, copy, limit, auto=auto, comments=comments))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return "started"

    async def run(self, source: int, copy: int, limit=None, *, only_if_due=False, auto=None, comments=False, at_once=False) -> None:
        key = source, copy
        self.running[key] = "waiting"
        try:
            if at_once and await self.hurry(*key):
                self.failed.pop(key, None)
                return
            async with self.turn:
                self.running[key] = "running"
                async with lookup.reader(self.account) as client:
                    self.clients[key] = client
                    await lookup.reach(client, source, copy)
                    if not only_if_due or await due(client, self.state, source, copy):
                        for again in (True, True, False):
                            try:
                                await sync(client, self.state, source, copy, limit, self.sole, comments)
                                break
                            except (ConnectionError, TimeoutError, errors.ServerError):
                                if not again:
                                    raise
                                await asyncio.sleep(client.pause and SETTLE)
            if auto is not None:
                with contextlib.closing(clone.Ledger(self.state / f"clone-{source}-{copy}.db")) as ledger:
                    ledger.auto = auto
            self.failed.pop(key, None)
            self.looked[key] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        except Exception as e:  # noqa: BLE001
            self.failed[key] = f"{type(e).__name__}: {e}"[:300]
            print(f"clone {source}: {type(e).__name__}", file=sys.stderr)
        finally:
            self.clients.pop(key, None)
            self.running.pop(key, None)

    async def hurry(self, source: int, copy: int) -> bool:
        self.running[source, copy] = "running"
        async with lookup.reader(self.account) as client:
            self.clients[source, copy] = client
            await lookup.reach(client, source, copy)
            return await catch_up(client, self.state, source, copy, self.sole)

    async def heard(self, event) -> None:
        self.posted(event.chat_id, event.message)

    def posted(self, chat: int, message) -> None:
        if message.post:
            self.wake(-chat - 1000000000000, message.date.timestamp())

    def lost(self, chat: int) -> None:
        """Telegram says that it left out news of this chat, or of all: they have to be asked for."""
        found = {ledger.chats.source for ledger in ledgers(self.state)}
        for source in found if chat == tg.ALL_CHATS else found & {-chat - 1000000000000}:
            self.wake(source)

    def wake(self, source: int, posted: float | None = None) -> None:
        if source <= 0 or not any(self.state.glob(f"clone-{source}-*.db")):
            return
        waiting, self.news[source] = source in self.news, time.monotonic()
        if not waiting:
            task = asyncio.create_task(self.follow(source, posted))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def follow(self, source: int, posted: float | None) -> None:
        try:
            while (left := self.news[source] + ALBUM - time.monotonic()) > 0:
                await asyncio.sleep(left)
        finally:
            del self.news[source]
        for ledger in ledgers(self.state):
            if ledger.chats.source == source and ledger.auto and await owned(self.account, ledger, self.sole):
                key = source, ledger.chats.copy
                for pause in (0, *AGAIN):
                    await asyncio.sleep(pause)
                    while key in self.running:
                        await asyncio.sleep(ALBUM)
                    await self.run(*key, at_once=True)
                    if key not in self.failed:
                        break
                if posted and key not in self.failed:
                    print(f"clone {source}: up to date {time.time() - posted:.0f} s after a post", file=sys.stderr)

    def rows(self, *owners: int | None) -> list[dict]:
        def key_of(row):
            return -row["source"] - 1000000000000, -row["copy"] - 1000000000000

        rows = listed(self.state, *owners)
        begun = {key_of(row) for row in rows}
        rows += [{"source": -1000000000000 - s, "copy": -1000000000000 - c}
                 for s, c in {**self.running, **self.failed} if (s, c) not in begun]  # fmt: skip
        for row in rows:
            key = key_of(row)
            for name, found in (("now", self.running), ("failed", self.failed),
                                ("looked_at", self.looked)):  # fmt: skip
                if key in found:
                    row[name] = found[key]
            if until := getattr(getattr(self.clients.get(key), "quota", None), "until", None):
                row["now"] = time.strftime("waiting for Telegram until %Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
        return rows
