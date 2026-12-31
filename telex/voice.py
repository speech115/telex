"""Words of voice messages, from a speech service of the owner's choice. Off until the settings name one:

[voice]
url = "http://127.0.0.1:8767/v1/audio/transcriptions"   # answers {"text": ...}, like Whisper servers do
token = ""                    # if it wants one
old_ones_between = [0, 9]     # hours for recordings older than a day; without this line, at any time
"""

import asyncio
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx2 as httpx
from telethon import errors

from . import attachments, tg

MAX_BYTES = 24 * 2**20
EVERY = 60
MEDIA_TIMEOUT = 120
POST_TIMEOUT = 600
RETRY = 300
FRESH = timedelta(days=1)
LANES = 3
FLOODS = (errors.FloodWaitError, errors.FloodPremiumWaitError)


def speech_server(settings: dict) -> httpx.AsyncClient:
    token = settings.get("token")
    return httpx.AsyncClient(
        base_url=httpx.URL(settings["url"]), headers={"Authorization": f"Bearer {token}"} if token else {},
        timeout=POST_TIMEOUT, limits=httpx.Limits(keepalive_expiry=55.0),
    )


async def awake(http: httpx.AsyncClient) -> bool:
    try:
        answer = await http.get(http.base_url.copy_with(path="/healthz"), timeout=3)
        return answer.status_code == 404 or answer.status_code == 200 and answer.json().get("ok") is True
    except (httpx.HTTPError, ValueError):
        return False


class Progress:
    def __init__(self, slot: int):
        self.slot = slot
        self.last_done: int | None = None
        self.stage = "start"
        self.since = time.monotonic()
        self.counts = Counter()

    def mark(self, event: str, detail: str = "") -> None:
        now = time.monotonic()
        self.counts[event] += 1
        if event == "done":
            self.last_done = int(time.time())
        print(f"voice slot={self.slot} event={event} count={self.counts[event]} "
              f"stage={self.stage} ms={int((now - self.since) * 1000)} last_done={self.last_done} {detail}",
              file=sys.stderr)
        self.stage, self.since = event, now


async def recording_parts(parts, log: tg.Log, progress: Progress):
    stream = aiter(parts)
    retried = False
    try:
        while True:
            try:
                piece = await anext(stream)
            except StopAsyncIteration:
                return
            except FLOODS as e:
                if retried or e.seconds > tg.PATIENCE:
                    raise
                retried = True
                log.remember("voice_wait", time.time() + e.seconds + 1)
                progress.mark("pause", f"seconds={e.seconds}")
                await asyncio.sleep(e.seconds + 1)
                progress.mark("download")
            else:
                retried = False
                yield piece
    finally:
        if getattr(stream, "_sender", None):
            await stream.close()


async def transcribe(account: tg.Account, key: tuple[int, int], http: httpx.AsyncClient, progress: Progress) -> bool:
    log = account.log
    try:
        async with asyncio.timeout(MEDIA_TIMEOUT):
            progress.mark("message")
            message = await account.get_messages(key[0], ids=key[1])
            kept = None if message and message.file else attachments.find(account.alias, *key)
            if not kept and (not message or not message.file):
                log.misheard(key, "the recording is gone", final=True)
                progress.mark("missing")
                return False
            if (kept.stat().st_size if kept else message.file.size) > MAX_BYTES:
                log.misheard(key, "too large", final=True)
                progress.mark("large")
                return False
            progress.mark("download")
            token = tg.VOICE_PARTS.set(lambda parts: recording_parts(parts, log, progress))
            try:
                sound = kept.read_bytes() if kept else await account.download_media(message, bytes)
            finally:
                tg.VOICE_PARTS.reset(token)
    except (ConnectionError, TimeoutError, *FLOODS):
        raise
    except (errors.RPCError, ValueError, OSError) as e:
        log.misheard(key, type(e).__name__, final=False)
        progress.mark("failed", type(e).__name__)
        return False

    progress.mark("post")
    name = f"voice{(kept.suffix if kept else message.file.ext) or '.ogg'}"
    async with asyncio.timeout(POST_TIMEOUT):
        answer = await http.post(str(http.base_url).rstrip("/"), files={"file": (name, sound, "application/octet-stream")})
    progress.mark("response", f"status={answer.status_code}")
    if answer.status_code == 200:
        result = answer.json()
        text, model = result.get("text") or "", result.get("model") or ""
        if not isinstance(text, str) or not isinstance(model, str):
            raise ValueError("invalid transcription")
        progress.mark("save")
        log.heard(key, text, model)
        progress.mark("done")
        return True
    if answer.status_code in (401, 404, 429, 503):
        raise httpx.HTTPError("speech unavailable")
    log.misheard(key, f"HTTP {answer.status_code}", final=answer.status_code in (400, 413))
    progress.mark("failed")
    return False


def stopped() -> bool:
    """The task itself is told to end, and not only something that it waited for."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def trouble(e: BaseException) -> tuple[str, str]:
    """What the diary says of a recording that is tried again later."""
    match e:
        case errors.FloodWaitError() | errors.FloodPremiumWaitError():
            return "wait", f"seconds={e.seconds}"
        case TimeoutError() | httpx.TimeoutException():
            return "timeout", ""
        case httpx.HTTPError() | ConnectionError():
            return "offline", type(e).__name__
        case asyncio.CancelledError():
            return "interrupted", ""
        case _:
            return "error", type(e).__name__


def quiet_hour(now: datetime, hours: list[int] | None) -> bool:
    """The old recordings may wait for the hours when nobody works on this computer."""
    if not hours:
        return True
    begin, end = hours
    here = now.astimezone().hour
    return begin <= here < end if begin < end else here >= begin or here < end


async def catch_up(account: tg.Account, http: httpx.AsyncClient, limit: int = 20, *, progress: Progress | None = None,
                   lanes: int = 1, since: str = "") -> int:  # fmt: skip
    log = account.log
    progress = progress or Progress(0)
    if progress.last_done is None:
        progress.last_done = await log.aloof("last_heard")
    if (log.fact("voice_wait") or 0) > time.time():
        return 0
    waiting = await log.aloof("unheard", limit, for_worker=True, since=since)
    if not waiting:
        return 0
    progress.mark("health")
    async with asyncio.timeout(5):
        if not await awake(http):
            progress.mark("offline")
            return 0
    queue = iter(waiting)
    done, stop = 0, False

    async def lane(progress: Progress) -> None:
        nonlocal done, stop
        for key in queue:
            try:
                heard = await transcribe(account, key, http, progress)
            except (*FLOODS, TimeoutError, httpx.HTTPError, ConnectionError, asyncio.CancelledError,
                    ValueError, AttributeError, TypeError, RuntimeError) as e:  # fmt: skip
                if isinstance(e, asyncio.CancelledError) and stopped():
                    raise
                log.defer_voice(key, RETRY, e.seconds + 1 if isinstance(e, FLOODS) else 0)
                progress.mark(*trouble(e))
                stop = True
            else:
                done += heard  # not in one step with the await: the other lanes count too
            if stop:
                return

    others = [Progress(progress.slot) for _ in range(lanes - 1)]
    for other in others:
        other.last_done = progress.last_done
    token = tg.ERRAND.set(tg.Errand.BACKGROUND)
    try:
        async with asyncio.TaskGroup() as group:
            for one in (progress, *others):
                group.create_task(lane(one))
    finally:
        tg.ERRAND.reset(token)
    progress.last_done = max((p.last_done for p in (progress, *others) if p.last_done), default=None)
    return done


async def worker(slot: int, account: tg.Account, http: httpx.AsyncClient, hours: list[int] | None = None) -> None:
    progress = Progress(slot)
    try:
        while True:
            now, done = datetime.now(UTC), 0
            quiet = quiet_hour(now, hours)
            try:
                done = await catch_up(account, http, progress=progress, lanes=LANES if quiet else 1,
                                      since="" if quiet else (now - FRESH).isoformat())  # fmt: skip
            except asyncio.CancelledError:
                if stopped():
                    raise
                progress.mark("interrupted")
            except Exception as e:  # noqa: BLE001
                progress.mark("error", type(e).__name__)
            if quiet and done:
                continue
            progress.mark("idle")
            await asyncio.sleep(EVERY)
    except asyncio.CancelledError:
        progress.mark("cancel")
        raise
    finally:
        progress.mark("stop")


async def listen(accounts: list[tg.Account], settings: dict | None) -> None:
    if not settings:
        return
    async with speech_server(settings) as http, asyncio.TaskGroup() as group:
        for slot, account in enumerate(accounts, 1):
            group.create_task(worker(slot, account, http, settings.get("old_ones_between")))
