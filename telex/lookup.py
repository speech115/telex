import asyncio
import json
from pathlib import Path

from telethon.sessions import SQLiteSession, StringSession
from telethon.tl import types

from . import tg

DETAIL = ("ids_by_outcome", "different", "check_bytes", "extra")


async def every_id(client, channel: int, top: int | None = None, at_least: int = 0) -> dict[int, object]:
    peer = await client.get_input_entity(types.PeerChannel(channel))
    seen, last, total = {}, 0, None
    while page := await client.get_messages(peer, limit=100, offset_id=last):
        total = page.total if total is None else total
        ids = [m.id for m in page]
        if ids != sorted(set(ids), reverse=True) or (last and ids[0] >= last):
            raise RuntimeError("history pages overlap")
        seen |= {m.id: m for m in page}
        last = ids[-1]
        await asyncio.sleep(client.pause)
    top = max([at_least, *seen]) if top is None else top
    gaps = [i for i in range(1, top + 1) if i not in seen]
    answers = {i: seen.get(i) for i in range(1, top + 1)}
    if len(seen) == (total or 0):
        return answers
    for first in range(0, len(gaps), 100):
        ids = gaps[first : first + 100]
        got = await client.get_messages(peer, ids=ids)
        if len(got) != len(ids) or any(m and m.id != i for i, m in zip(ids, got, strict=True)):
            raise RuntimeError("answers do not match the ids asked for")
        answers |= dict(zip(ids, got, strict=True))
        await asyncio.sleep(client.pause)
    return answers


class Reader(tg.TelegramClient):
    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        """Waits as long as an hour, except to send: a copy has two ways, and may take the other."""
        while True:
            try:
                return await super()._call(sender, request, ordered, flood_sleep_threshold)
            except (tg.errors.FloodWaitError, tg.errors.FloodPremiumWaitError) as e:
                if type(request).__name__.startswith(("Send", "ForwardMessages")) or e.seconds > 3600:
                    raise
                await asyncio.sleep(e.seconds)


def reader(account: tg.Account) -> tg.TelegramClient:
    key = StringSession(StringSession.save(account.session))
    client = Reader(
        key, account.api_id, account.api_hash, receive_updates=False, flood_sleep_threshold=60,
        raise_last_call_error=True, connection=tg.Line.of_one(), **tg.DEVICE,
    )
    client.pause = 1
    if isinstance(account.session, SQLiteSession):
        rows = account.session._cursor().execute("SELECT id, hash, username, phone, name FROM entities")
        key._entities.update(rows)
    return client


async def reach(client, *channels: int) -> None:
    try:
        for channel in channels:
            await client.get_input_entity(tg.types.PeerChannel(channel))
    except ValueError:
        await client.get_dialogs()


def repeated(messages: dict[int, object], channel: int) -> dict[int, int]:
    found = {}
    for i, m in messages.items():
        origin = m and m.fwd_from
        home = getattr(getattr(origin, "saved_from_peer", None), "channel_id", None)
        # A person can forward a post by hand too; the first one is Telegram's own.
        if home == channel and origin.saved_from_msg_id:
            found.setdefault(origin.saved_from_msg_id, i)
    return found


def listed(outcomes: dict[int, str]) -> dict[str, list[int]]:
    by = {}
    for i, name in outcomes.items():
        if name not in ("copied", "absent in source", "mirrored post"):
            by.setdefault(name, []).append(i)
    return by


def save(result: dict, target: Path) -> str:
    target.write_text(json.dumps(result))
    return json.dumps(
        {leg: {k: v for k, v in r.items() if k not in DETAIL} for leg, r in result.items()}
    )
