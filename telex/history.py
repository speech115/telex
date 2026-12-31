import asyncio
import itertools
import json
import shutil
import sys
import time
from pathlib import Path

from telethon import errors, utils
from telethon.tl import functions, types

from . import api, tg

USUAL = {"keep": ["people", "groups"], "skip": [], "pace": 1.0, "most_mb": 0}
KINDS = {"people": "person", "bots": "bot", "groups": "group", "crowds": "crowd", "channels": "channel"}
QUIET = 0.5
SPARE = 1 << 30
AGAIN = 600
PIECE = 25
CALM = 20
CLOSED = (errors.BadRequestError, errors.ForbiddenError, ValueError)


def rules(config, alias: str) -> dict | None:
    mine = config.get("history", {})
    if mine is False or mine and mine.get(alias) is False:
        return None
    found = USUAL | {k: v for k, v in mine.items() if not isinstance(v, dict | bool)} | mine.get(alias, {})
    if odd := set(found) - set(USUAL):
        raise SystemExit(f"[history] has no {', '.join(sorted(odd))}; it takes {', '.join(USUAL)}")
    return found


class Lane:
    def __init__(self, account: tg.Account, rules: dict | None):
        self.a, self.log, self.rules = account, account.log, rules
        self.chosen: set[int] = set()
        self.reached: dict[int, str] = {}
        self.closed: dict[int, str] = {}
        self.unknown: list[str] = []
        self.next_at = 0.0
        self.file = Path(self.log.db.execute("PRAGMA database_list").fetchone()[2] or "/")
        self.disk = self.file.parent
        self.state = "off" if rules is None else "starting"
        self.pace = max(rules["pace"], self.log.fact("pace") or 0) if rules else 0
        self.calm = 0

    async def named(self, rule: str) -> set[int]:
        a, there = self.a, set(self.a.latest) - {api.SERVICE_PEER}
        kind = lambda p: "crowd" if p in a.crowds and a.kinds.get(p) == "group" else a.kinds.get(p)
        if rule in KINDS:
            return {p for p in there if kind(p) == KINDS[rule]}
        if rule.startswith("folder "):
            title = tg.norm(rule.removeprefix("folder "))
            for f in (await a(functions.messages.GetDialogFiltersRequest())).filters:
                name = getattr(f, "title", "")
                if tg.norm(getattr(name, "text", name)) == title:
                    flags = {"contacts": "person", "non_contacts": "person", "groups": "group", "broadcasts": "channel", "bots": "bot"}
                    kinds = {k for flag, k in flags.items() if getattr(f, flag, False)}
                    peers = lambda key, f=f: {whose(a, p) for p in getattr(f, key, None) or ()}
                    chosen = {p for p in there if a.kinds.get(p) in kinds} | peers("include_peers") | peers("pinned_peers")
                    return (chosen & there) - peers("exclude_peers")
            return set()
        if rule.lstrip("-").isdigit():
            return {int(rule)} & there
        if rule.startswith("@"):
            return {p for p, name in a.usernames.items() if name == rule[1:].lower()} & there
        return {p for p in there if a.names.get(p, ("",))[0] == tg.norm(rule)}

    async def choose(self) -> None:
        found = {rule: await self.named(rule) for rule in (*self.rules["keep"], *self.rules["skip"])}
        self.unknown = [r for r, chats in found.items() if not chats and r not in KINDS]
        self.chosen = set().union(*(found[r] for r in self.rules["keep"])) - set().union(*(found[r] for r in self.rules["skip"]))
        self.follow_chosen()

    def follow_chosen(self) -> None:
        a, log = self.a, self.log
        log.channels = {p for p in self.chosen if a.kinds.get(p) == "channel"}
        heard = {p for p in a.latest if p != api.SERVICE_PEER and (a.kinds.get(p) != "channel" or p in log.channels)}
        self.closed.clear()
        if a.torn or a.mending.locked():
            return
        with log.db:
            skipped = log.news_were_skipped_in()
            for p in heard & self.chosen:
                if p in skipped or p > -1000000000000 and tg.ALL_CHATS in skipped:
                    log.db.execute("DELETE FROM spans WHERE peer_id=?", (p,))
                    log.follow.discard(p)
            log.db.execute("DELETE FROM facts WHERE name GLOB 'skipped *'")
            for p in heard - log.follow:
                log.news_begin_after(p, a.latest[p][1])
            log.db.executemany("INSERT OR REPLACE INTO chats VALUES(?,?,?,?)",
                               [(p, a.names.get(p, ("", None))[1], a.kinds.get(p), a.usernames.get(p)) for p in a.latest
                                if p != api.SERVICE_PEER])  # fmt: skip
        log.follow = heard
        self.reached = self.edges()

    def edges(self) -> dict[int, str]:
        gaps = {p: hole.below for p, hole in self.log.holes().items()}
        if not gaps:
            return {}
        dates = dict(self.log.db.execute(
            "SELECT CAST(gap.key AS INTEGER), CASE WHEN m.id IS NULL THEN '9999' ELSE m.date END "
            "FROM json_each(?) gap LEFT JOIN messages m ON m.id=("
            "SELECT id FROM messages WHERE peer_id=gap.key AND message_id>=gap.value "
            "ORDER BY message_id LIMIT 1)", (json.dumps(gaps),)
        ))
        return {p: dates[p] for p in gaps}

    def hole(self) -> tuple[int, int, int] | None:
        holes = {p: h for p, h in self.log.holes().items() if (h.between_known or p in self.chosen) and p not in self.closed}
        if not holes:
            return None
        chat = max(holes, key=lambda p: (holes[p].between_known, self.reached.get(p, "9999"), self.a.latest.get(p, (tg.EPOCH,))[0]))
        return chat, *holes[chat]

    async def turn(self) -> None:
        activity = getattr(self.a, "_activity", None)
        real_loop = getattr(asyncio, "wait", None) is not None
        while True:
            now = time.monotonic()
            wait = max(self.next_at - now, QUIET - (now - self.a.quiet))
            if wait <= 0 and not self.a.busy and self.a.online:
                break
            if real_loop and activity is not None and (self.a.busy or not self.a.online):
                await activity.wait(activity.gen, timeout=max(wait, 0.25))
            elif real_loop:
                await asyncio.sleep(max(wait, 0.05))
            else:
                await asyncio.sleep(0.05)
        self.next_at = time.monotonic() + self.pace

    def _ease(self) -> None:
        base = self.rules["pace"] if self.rules else 0
        if self.pace <= base:
            self.calm = 0
            return
        self.calm += 1
        if self.calm >= CALM:
            self.calm = 0
            eased = self.pace / 2
            self.pace = self.log.remember("pace", base if eased <= max(base, 0.01) else eased)

    async def ask(self, request):
        while True:
            await self.turn()
            try:
                async with asyncio.timeout(60):
                    answer = await self.a(request)
            except tg.WAITS as e:
                self.calm = 0
                self.pace = self.log.remember("pace", min(max(self.pace, 0.5) * 2, 60))
                self.next_at = time.monotonic() + e.seconds + 1
                self.state = f"Telegram asked to wait {e.seconds} s"
                print(f"{self.a.alias}: history: wait {e.seconds} s, now a page in {self.pace:g} s", file=sys.stderr)
            else:
                self._ease()
                return answer

    async def page(self, chat: int, below: int, above: int) -> None:
        peer = await self.a.get_input_entity(chat)
        r = await self.ask(functions.messages.GetHistoryRequest(peer, below, None, 0, 100, 0, above, 0))
        ids = sorted((m.id for m in r.messages), reverse=True)
        if ids and ids[0] >= below:
            raise ValueError("Telegram gave another page than it was asked for")
        # Few on a page mean nothing: Telegram leaves deleted ones out. But "Messages" is the name of a full list
        # (https://core.telegram.org/type/messages.Messages), and a count of all may equal what is here.
        whole = not ids or len(ids) < 100 and isinstance(r, types.messages.Messages) or getattr(r, "count", 0) == len(ids)
        end = above + 1 if whole else max(ids[-1], above + 1)
        gone = set(self.log.within(chat, end, below - 1)) - set(ids)
        if gone:
            await self.turn()
            await self.a.confirm([{"chat_id": chat, "id": i} for i in gone], quiet=True)
        entities = {utils.get_peer_id(e): e for e in (*r.users, *r.chats)}
        messages, high = [m for m in r.messages if not isinstance(m, types.MessageEmpty)], below - 1
        messages.sort(key=lambda m: -m.id)
        for part in itertools.batched(messages, PIECE):
            while self.a.busy:
                await asyncio.sleep(0.01)
            if self.log.top_span(chat) is None:
                return
            for m in part:
                m._finish_init(self.a, entities, None)
            rows = [tg.brief(m) for m in part]
            self.log.page(chat, rows, part[-1].id, high)
            self.reached[chat], high = rows[-1]["date"], part[-1].id - 1
            await asyncio.sleep(0)
        if self.log.top_span(chat) is not None:
            self.log.page(chat, [], end, below - 1)

    async def step(self) -> bool:
        if self.a.torn or self.log.news_were_skipped_in():
            await self.turn()
            await self.a.mend()
            await self.choose()
        found = self.hole()
        if not found:
            self.state = "whole"
            return False
        if shutil.disk_usage(self.disk).free < SPARE:
            self.state = "stopped: less than 1 GB of disk is free"
            return False
        if 0 < self.rules["most_mb"] <= self.file.stat().st_size >> 20:
            self.state = f"stopped: the file of messages has reached {self.rules['most_mb']} MB"
            return False
        self.state = "reading"
        try:
            await self.page(*found)
        except CLOSED as e:
            self.closed[found[0]] = type(e).__name__
        return True

    async def run(self) -> None:
        if self.rules is None:
            return
        tg.ERRAND.set(tg.Errand.BACKGROUND)
        looked, wait = 0.0, 60 * self.rules["pace"]
        while True:
            try:
                if time.monotonic() - looked > AGAIN or not looked:
                    await self.choose()
                    looked = time.monotonic()
                await asyncio.sleep(wait)
                wait = 0 if await self.step() else min(5, 5 * self.rules["pace"])
            except tg.WAITS as e:
                self.state, wait = f"Telegram asked to wait {e.seconds} s", e.seconds + 1
            except (ConnectionError, TimeoutError, errors.RPCError) as e:
                self.state, wait = f"trying again after {type(e).__name__}", 5
            except Exception as e:  # noqa: BLE001
                print(f"{self.a.alias}: history: {type(e).__name__}: {e}", file=sys.stderr)
                self.state, wait = f"trying again after {type(e).__name__}", 60

    def whole(self) -> set[int]:
        return (self.chosen & self.log.follow) - self.log.holes().keys() - self.closed.keys()

    def whole_chat(self, chat: int | None) -> bool:
        if chat is None or chat not in self.chosen or chat not in self.log.follow or chat in self.closed:
            return False
        top = self.log.top_span(chat)
        return top is None or top[0] <= 1

    def report(self) -> dict:
        if self.rules is None:
            return {"state": "off"}
        holes = self.log.holes()
        open_ = {p for p in self.chosen if (p in holes or p not in self.log.follow) and p not in self.closed}
        since = max((self.reached.get(p, "9999") for p in open_), default="")
        left = [p for p in self.a.latest if p not in self.chosen and p != api.SERVICE_PEER]
        found = {"state": "reading" if open_ and self.state == "whole" else self.state, "chats": len(self.chosen), "whole": len(self.chosen - open_ - self.closed.keys()),
                 "whole_since": None if since == "9999" else since or "the beginning", "seconds_a_page": self.pace,
                 "left_out": len(left), "closed": {str(p): why for p, why in self.closed.items()}, "rules_without_a_chat": self.unknown}  # fmt: skip
        return {k: v for k, v in found.items() if v not in (None, {}, [])}

    async def recount(self, chat: int) -> tuple[int, int]:
        r = await self.ask(functions.messages.GetHistoryRequest(await self.a.get_input_entity(chat), 0, None, 0, 1, 0, 0, 0))
        return getattr(r, "count", len(r.messages)), self.log.count_within(chat, 0, 1 << 60)

    async def check(self, chats: set[int] | None = None) -> dict:
        tg.ERRAND.set(tg.Errand.BACKGROUND)
        same, repaired = set(), {}
        whole = self.whole()
        for chat in sorted(whole & chats if chats else whole):
            theirs, ours = await self.recount(chat)
            if theirs != ours:
                await asyncio.sleep(2)
                if chat not in self.log.follow or not self.log.is_whole(chat, 0):
                    continue
                theirs, ours = await self.recount(chat)
            span = self.log.top_span(chat)
            if chat not in self.log.follow or not span or span[0] > 1:
                continue
            if theirs == ours:
                same.add(chat)
                continue
            with self.log.db:
                self.log.db.execute("DELETE FROM spans WHERE peer_id=?", (chat,))
                self.log.news_begin_after(chat, span[1])
            while hole := self.log.holes().get(chat):
                await self.page(chat, *hole)
            if chat in self.log.follow and self.log.is_whole(chat, 0):
                theirs, now = await self.recount(chat)
                repaired[chat] = theirs, now, ours

        whole = self.whole()
        mended, different = {}, {}
        for chat in sorted(repaired.keys() & whole):
            theirs, now, before = repaired[chat]
            group = mended if theirs == now else different
            group[str(chat)] = {"telegram": theirs, "log": now, "log_had": before}
        same_count = len(same & whole)
        return {"counted": same_count + len(mended) + len(different), "same": same_count,
                "mended": mended, "different": different, "not_whole_yet": len(self.chosen - self.closed.keys() - whole)}


def whose(a: tg.Account, peer) -> int:
    return a._self_id if isinstance(peer, types.InputPeerSelf) else utils.get_peer_id(peer)
