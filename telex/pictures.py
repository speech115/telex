"""The words inside pictures, found by a program of the owner's choice.

Off until the settings name one. It gets the file's path in place of {file} and prints what it has read:

  [pictures]
  command = ["tesseract", "{file}", "-", "-l", "rus+eng"]   # brew install tesseract tesseract-lang; apt install tesseract-ocr-rus
  history = false                                           # true: old pictures too, not only those that come

What was read is kept by the hash of the file, so a picture that goes from chat to chat is read once."""

import asyncio
import contextlib
import hashlib
import os
import secrets
import shutil
import sys

from telethon import errors

from . import tg
from .memory import NEVER_NEWS

EVERY, LIMIT, LONGEST, MOST = 60, 20, 60, 20_000


def _sha256(path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


async def recognise(command: list[str], path) -> tuple[str, str]:
    words = [w.replace("{file}", str(path)) for w in command]
    env = os.environ | {"OMP_THREAD_LIMIT": "1", "OMP_WAIT_POLICY": "passive"}
    p = await asyncio.create_subprocess_exec(*words, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.DEVNULL, env=env)  # fmt: skip
    try:
        async with asyncio.timeout(LONGEST):
            said, _ = await p.communicate()
    except TimeoutError:
        return "", f"{command[0]}: too slow"
    finally:
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
            await p.wait()
    if p.returncode:
        return "", f"{command[0]}: exit {p.returncode}"
    return said.decode("utf-8", "replace").strip()[:MOST], command[0]


async def look(lane, command: list[str], *, history: bool) -> int:
    a, log = lane.a, lane.a.log
    waiting = log.db.execute(
        "SELECT peer_id, message_id, edited_at FROM messages m WHERE payload->>'$.media'='photo' AND deleted_at IS NULL "
        f"AND {'TRUE' if history else f'NOT {NEVER_NEWS}'} AND NOT EXISTS(SELECT 1 FROM pictures p "
        "WHERE p.peer_id=m.peer_id AND p.message_id=m.message_id) ORDER BY date DESC LIMIT ?", (LIMIT,)
    ).fetchall()  # fmt: skip
    tg.FILES.mkdir(parents=True, exist_ok=True, mode=0o700)
    program = asyncio.Lock()  # it takes a whole processor: one at a time, while the next picture comes
    ahead = asyncio.Semaphore(3)  # keep at most 3 downloaded pictures waiting on disk

    async def words(version, path) -> None:
        try:
            async with program:
                name = await asyncio.to_thread(_sha256, path)
                log.pictured(version, name, None if log.known_picture(name) else await recognise(command, path))
        finally:
            path.unlink(missing_ok=True)
            ahead.release()

    works = []
    try:
        for version in waiting:
            await ahead.acquire()
            path = tg.FILES / f"{secrets.token_urlsafe(32)}.jpg"
            try:
                await lane.turn()
                m = await a.get_messages(version[0], ids=version[1])
                if m and m.photo:
                    await a.fetch(m, path)
            except (errors.BadRequestError, errors.ForbiddenError, ValueError):
                m = None
            except BaseException:
                path.unlink(missing_ok=True)
                ahead.release()
                raise
            if m and m.photo:
                works.append(asyncio.create_task(words(version, path)))
            else:
                path.unlink(missing_ok=True)
                ahead.release()
                log.pictured(version, "")
    except asyncio.CancelledError:
        for work in works:
            work.cancel()
        raise
    finally:
        done = await asyncio.gather(*works, return_exceptions=True)
    for e in done:
        if isinstance(e, BaseException):
            raise e
    return len(waiting)


async def keep(lane, settings: dict | None) -> None:
    if not settings or not settings.get("command"):
        return
    tg.ERRAND.set(tg.Errand.BACKGROUND)
    while True:
        try:
            if not shutil.which(settings["command"][0]):  # before any picture is fetched
                raise FileNotFoundError(settings["command"][0])
            if await look(lane, settings["command"], history=bool(settings.get("history"))) == LIMIT:
                continue
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds)
        except Exception as e:  # noqa: BLE001
            print(f"{lane.a.alias}: pictures: {type(e).__name__}: {e}", file=sys.stderr)
        await asyncio.sleep(EVERY)
