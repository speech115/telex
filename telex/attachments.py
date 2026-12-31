"""Attachments of people who write to the owner, saved as they come: once a message is deleted, Telegram gives nothing back.

Off until the settings say so:

  [attachments]
  days = 14          # then a file goes, unless its message was deleted: those stay
  largest_mb = 50

A picture or a recording that may be seen only once is left alone."""

import asyncio
import contextlib
import json
import shutil
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from telethon import errors

from . import tg
from .history import SPARE
from .view import kind

USUAL = {"days": 14, "largest_mb": 50}
WORTH = ("photo", "voice", "video_note", "video", "audio", "document", "gif")
EVERY, TRIES = 3600, 3


def rules(config: dict) -> dict | None:
    mine = config.get("attachments")
    if mine is None or mine is False:
        return None
    if odd := set(mine) - set(USUAL):
        raise SystemExit(f"[attachments] has no {', '.join(sorted(odd))}; it takes {', '.join(USUAL)}")
    return USUAL | mine


def find(alias: str, chat: int, message: int) -> Path | None:
    """The newest one: a message may have got another file later."""
    found = [p for p in (tg.KEPT / alias).glob(f"{chat}_{message}_*") if p.suffix != ".part"]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


class Shelf:
    def __init__(self, account: tg.Account, rules: dict):
        self.a, self.log, self.rules = account, account.log, rules
        self.folder = tg.KEPT / account.alias
        for folder in (tg.KEPT, self.folder):
            folder.mkdir(parents=True, exist_ok=True)
            folder.chmod(0o700)  # the door opens at the same time, with an umask under which no folder can be entered
        for torn in self.folder.glob("*.part"):
            torn.unlink()
        self.works: dict[Path, asyncio.Task] = {}

    def place(self, m) -> Path | None:
        if not m or m.out or not m.is_private or kind(m) not in WORTH or getattr(m.media, "ttl_seconds", None):
            return None
        if self.a.kinds.get(m.chat_id) == "bot" or not m.file or (m.file.size or 0) > self.rules["largest_mb"] << 20:
            return None
        return self.folder / f"{m.chat_id}_{m.id}_{(m.photo or m.document).id}{m.file.ext or ''}"

    def came(self, m) -> asyncio.Task | None:
        path = self.place(m)
        if not path or path.exists() or path in self.works:
            return None
        work = self.works[path] = asyncio.create_task(self.save(m, path))
        work.add_done_callback(lambda _: self.works.pop(path, None))
        return work

    async def save(self, m, path: Path) -> None:
        part = path.with_name(f"{path.name}.part")
        try:
            for wait in range(1, TRIES + 1):
                if shutil.disk_usage(self.folder).free < SPARE + (m.file.size or 0):
                    print(f"{self.a.alias}: attachments: less than 1 GB of disk is free", file=sys.stderr)
                    return
                try:
                    await self.a.fetch(m, part)
                    part.replace(path)
                    return
                except errors.FloodWaitError as e:
                    await asyncio.sleep(e.seconds + 1)
                except (errors.RPCError, ConnectionError, TimeoutError, OSError, ValueError) as e:
                    print(f"{self.a.alias}: attachments: {type(e).__name__}", file=sys.stderr)
                    await asyncio.sleep(wait)
        finally:
            part.unlink(missing_ok=True)

    async def missed(self) -> None:
        """What came while Telex was being started again, or did not load."""
        since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        for chat, message in await self.log.aloof("attached", since, WORTH):
            if not find(self.a.alias, chat, message):
                with contextlib.suppress(errors.BadRequestError, errors.ForbiddenError, ValueError):
                    if work := self.came(await self.a.get_messages(chat, ids=message)):
                        await work

    def _expired(self) -> list[tuple[Path, int, int]]:
        old = time.time() - self.rules["days"] * 86_400
        found = []
        for path in self.folder.iterdir():
            chat, message, *_ = path.name.split("_")
            if path.stat().st_mtime < old:
                found.append((path, int(chat), int(message)))
        return found

    def tidy(self) -> None:
        for path, chat, message in self._expired():
            if not self.log.was_deleted(chat, message):
                path.unlink()

    async def tidy_aside(self) -> None:
        expired = await asyncio.to_thread(self._expired)
        if not expired:
            return
        deleted = await self.log.aloof("deleted_keys", [(c, m) for _, c, m in expired])
        drop = [x for x in expired if x[1:] not in deleted]
        for path, chat, message in drop:
            if not self.log.was_deleted(chat, message):  # it may have been deleted while the others were looked at
                path.unlink(missing_ok=True)
            await asyncio.sleep(0)


async def keep(a: tg.Account, rules: dict | None) -> None:
    if not rules:
        return
    shelf = Shelf(a, rules)
    a.on_came = shelf.came
    while True:
        try:
            await shelf.tidy_aside()
            await shelf.missed()
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds)
        except Exception as e:  # noqa: BLE001
            print(f"{a.alias}: attachments: {type(e).__name__}: {e}", file=sys.stderr)
        await asyncio.sleep(EVERY)


def about(log: tg.Log, chat: int, message: int) -> dict:
    row = log.db.execute("SELECT payload FROM messages WHERE peer_id=? AND message_id=?", (chat, message)).fetchone()
    return (json.loads(row[0]).get("file") if row else None) or {}
