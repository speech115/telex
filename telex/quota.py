"""How much one account may send in an hour, as read from its own refusals in 2026:

- forwards and everything else that is sent are counted apart, 2000 messages each: six refusals of forwards came
  at 1999 to 2001, four of the rest at 1990 to 1994;
- messages are counted, not requests, and all copies of the account together;
- the hour begins with the first message and ends all at once: a refusal names the seconds left of it.

Two days do not fit. On 2026-09-11 some 20 000 messages passed in 3.4 hours as forwards of 100 at a time, and on
2026-12-06 forwards of 50 were refused near 1550. So a refusal is always believed over this count.

A copy stops short of both, so that the owner can still write and forward from the same account.
"""

import asyncio
import json
import time
from pathlib import Path

HOUR = 3600
MOST = 1900
KINDS = ("forward", "send")


class Quota:
    def __init__(self, path: Path | None = None, now=time.time, sleep=asyncio.sleep):
        self.path, self.now, self.sleep = path, now, sleep
        self.until: float | None = None
        self.own: dict[str, list] = {kind: [0, 0] for kind in KINDS}

    @property
    def hours(self) -> dict[str, list]:
        """Two copies of one account may run at a time, and the count is one."""
        if self.path and self.path.exists():
            self.own |= json.loads(self.path.read_text())
        return self.own

    def opens(self, kind: str) -> float:
        return self.hours[kind][0] + HOUR + 1

    def left(self, kind: str) -> int:
        return MOST if self.now() >= self.opens(kind) else max(0, MOST - self.hours[kind][1])

    def spend(self, kind: str, messages: int) -> None:
        began, spent = self.hours[kind]
        fresh = self.now() >= self.opens(kind)
        self.keep(kind, self.now() if fresh else began, messages if fresh else spent + messages)

    def refused(self, kind: str, seconds: int) -> None:
        self.keep(kind, self.now() + seconds - HOUR, MOST)

    def keep(self, kind: str, began: float, spent: int) -> None:
        hours = self.hours
        hours[kind] = [began, spent]
        if self.path:
            fresh = self.path.with_suffix(".new")
            fresh.write_text(json.dumps(hours))
            fresh.replace(self.path)

    def choose(self, messages: int, ahead: dict[str, int]) -> str:
        """For what may go either way. `ahead` is what can go only one way and has to find room too."""
        for kind in KINDS:
            if self.left(kind) >= messages + ahead[kind]:
                return kind
        return max(KINDS, key=lambda kind: (self.left(kind) >= messages, -self.opens(kind)))

    async def room(self, kind: str, messages: int) -> None:
        try:
            while self.left(kind) < messages:
                self.until = self.opens(kind)
                await self.sleep(max(1, min(60, self.until - self.now())))
        finally:
            self.until = None
