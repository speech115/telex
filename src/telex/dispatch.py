"""Network dispatch: one open session, one command, one result document.

The command's handler comes from `telex.registry`. Telethon rate-limit
errors are translated into the CLI's own error contract at this boundary.
"""

from __future__ import annotations

from asyncio import sleep as _pause

from telethon import errors as telethon_errors

from telex import pace, registry, session, tg_errors, trace
from telex.errors import PartialFailure, PolicyError, RateLimitError
from telex.output import note


async def run_network(args, account) -> dict:
    if not getattr(args, "resume_on_flood", False):
        return await _once(args, account)
    if getattr(args, "all", False) or getattr(args, "limit", None) is not None:
        raise PolicyError("--resume-on-flood requires one source without --limit")
    from telex.clone import sync as clone_sync

    with clone_sync.flood_carry() as carry:
        waited = False
        while True:
            carry.attempt_progress = False
            try:
                result = await _once(args, account)
            except PartialFailure as exc:
                if carry.has_work:
                    clone_sync.merge_flood_carry(carry, exc.data)
                    sync_doc = exc.data.get("sync")
                    if isinstance(sync_doc, dict) and sync_doc.get("quote_flattened"):
                        raise PartialFailure(
                            "clone sync finished with "
                            f"{len(sync_doc['quote_flattened'])} quote fallback(s)",
                            exc.data,
                            cause=exc.cause,
                        ) from exc
                raise
            except RateLimitError as exc:
                seconds = exc.details.get("retry_after")
                remaining = pace.remaining()
                if (
                    isinstance(seconds, bool)
                    or not isinstance(seconds, int)
                    or seconds <= 0
                    or (waited and not carry.attempt_progress)
                    or (remaining is not None and seconds + 1 >= remaining)
                ):
                    raise
                note(f"clone waiting {seconds + 1}s before resuming after FloodWait")
                await _pause(seconds + 1)
                waited = True
                if pace.exhausted():
                    raise
            else:
                return clone_sync.finalize_flood_carry(carry, result)


async def _once(args, account):
    spec = registry.lookup(args)
    role = getattr(args, "session_role", None)
    try:
        async with session.client(
            account, mutation_safe=spec.mutation_safe(args), role=role
        ) as tg:
            with trace.handler_span():
                return await spec.run(tg, args, account)
    except telethon_errors.TakeoutInitDelayError as exc:
        raise RateLimitError(
            f"takeout is unavailable for {exc.seconds}s; retry after {exc.seconds}s",
            retry_after=exc.seconds,
        ) from exc
    except tg_errors.FLOOD_ERRORS as exc:
        raise RateLimitError(
            f"rate limited for {exc.seconds}s", retry_after=exc.seconds
        ) from exc
