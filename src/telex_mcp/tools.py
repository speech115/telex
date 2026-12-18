"""Telegram tools over tgcli on its own session role, via `tg-serve` when running."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image
from mcp.types import ToolAnnotations
from pydantic import Field

from . import confirm, outbox, scoping, tasks, untrusted

logger = logging.getLogger(__name__)

TG = os.environ.get("TG_MCP_TG", os.path.expanduser("~/.local/bin/tg"))
TG_SERVE = os.environ.get(
    "TG_MCP_TG_SERVE", os.path.expanduser("~/.local/bin/tg-serve")
)
ACCOUNT = os.environ.get("TG_MCP_ACCOUNT", "main")
ROLE = os.environ.get("TG_MCP_ROLE", "mcp")
TIMEOUT_S = 120
DIALOG_CACHE_S = 1800
MEDIA_DIR = Path(
    os.environ.get("TG_MCP_MEDIA", os.path.expanduser("~/.local/state/tg-mcp/media"))
)
MAX_IMAGE_BYTES = 3_500_000
MAX_IMAGE_SIDE = 8000


def image_type(data: bytes) -> str | None:
    """The image format by its bytes, not by the mime type a sender declared."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


COMMIT = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=True
)
ACCOUNT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

AccountParam = Annotated[
    str | None,
    Field(description="Account alias (omit for default)"),
]
Chat = Annotated[
    str,
    Field(description="Chat @user, link, ID, or name"),
]
_UNSET: Any = ...
READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, open_world_hint=True
)
_PHONE_REF = re.compile(r"^\+[\d ()-]{5,}$")
DEFAULT_MAX_RESPONSE_CHARS = 32_000
_PRIMARY_LIST_KEYS = (
    "messages",
    "context",
    "dialogs",
    "members",
    "invites",
    "requests",
    "results",
    "items",
    "participants",
    "clones",
    "accounts",
)
_TRUNCATE_STR_KEYS = frozenset(
    {"text", "about", "caption", "snippet", "output", "bio", "last_message_preview"}
)


def _resolve_account(account: str | None) -> str:
    if account is None or account == "":
        return ACCOUNT
    if not ACCOUNT_NAME.fullmatch(account):
        raise ToolError(f"invalid account alias: {account!r}")
    return account


_READ_SINGLE_COMMANDS = frozenset(
    {
        "contacts",
        "dialogs",
        "doctor",
        "inbox",
        "info",
        "message",
        "read",
        "resolve",
        "search",
        "status",
    }
)
_READ_MULTI_COMMANDS = frozenset(
    {
        ("accounts", "list"),
        ("accounts", "show"),
        ("archive", "list"),
        ("archive", "read"),
        ("archive", "search"),
        ("archive", "status"),
        ("clone", "status"),
        ("clone", "verify"),
        ("invite", "list"),
        ("media", "download"),
        ("media", "manifest"),
        ("members", "list"),
        ("members", "requests"),
    }
)


def _is_read_argv(args: list[str]) -> bool:
    if not args:
        return False
    if args[0] in _READ_SINGLE_COMMANDS:
        return True
    return len(args) >= 2 and (args[0], args[1]) in _READ_MULTI_COMMANDS


class Worker:
    """Multiplexed `tg-serve` holding one account's session role.

    Sends request-id tagged JSON lines over stdin so `tg-serve` executes read-only
    commands concurrently while serializing mutations, and dispatches replies by id.
    """

    def __init__(self, account: str | None = None):
        self.account = account
        self.proc: asyncio.subprocess.Process | None = None
        self.failed_at = 0.0
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._consecutive_timeouts = 0
        self._reader_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0

    @property
    def _account(self) -> str:
        return self.account or ACCOUNT

    async def ensure(self) -> asyncio.subprocess.Process | None:
        if self.proc and self.proc.returncode is None:
            return self.proc
        async with self._start_lock:
            if self.proc and self.proc.returncode is None:
                return self.proc
            if (
                os.environ.get("TG_MCP_WORKER", "1") == "0"
                or time.time() - self.failed_at < 60
            ):
                return None
            self.proc = await asyncio.create_subprocess_exec(
                TG_SERVE,
                "--account",
                self._account,
                "--session-role",
                ROLE,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=sys.stderr,
                limit=64 * 1024 * 1024,
            )
            try:
                stdout = self.proc.stdout
                assert stdout is not None
                ready = json.loads(await asyncio.wait_for(stdout.readline(), 60))
                if ready.get("ready"):
                    self._reader_task = asyncio.create_task(
                        self._read_replies(self.proc)
                    )
                    return self.proc
                logger.warning("tg-serve did not start: %s", ready.get("error"))
            except (TimeoutError, json.JSONDecodeError) as exc:
                logger.warning("tg-serve handshake failed: %s", exc)
            self.stop()
            return None

    async def _read_replies(self, proc: asyncio.subprocess.Process) -> None:
        stdout = proc.stdout
        assert stdout is not None
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                try:
                    reply = json.loads(line)
                except json.JSONDecodeError:
                    continue
                req_id = reply.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(reply)
        finally:
            if self.proc is proc:
                self.stop()

    def stop(self) -> None:
        self._consecutive_timeouts = 0
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
        self._reader_task = None
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
        self.proc, self.failed_at = None, time.time()
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(ConnectionError("tg-serve exited"))

    async def _send_request(self, args: list[str], *, raw: bool = False) -> dict | None:
        proc = await self.ensure()
        if proc is None:
            return None
        loop = asyncio.get_running_loop()
        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        req: dict[str, Any] = {"id": req_id, "argv": args}
        if raw:
            req["raw"] = True
        try:
            stdin = proc.stdin
            assert stdin is not None
            async with self._write_lock:
                stdin.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
                await stdin.drain()
            reply = await asyncio.wait_for(fut, TIMEOUT_S)
            self._consecutive_timeouts = 0
            return reply
        except TimeoutError:
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.cancel()
            if not _is_read_argv(args):
                self.stop()
            else:
                self._consecutive_timeouts += 1
                if self._consecutive_timeouts >= 2:
                    self.stop()
            raise ToolError(f"tg {args[0]} did not finish") from None
        except (json.JSONDecodeError, ConnectionError, OSError):
            self._pending.pop(req_id, None)
            self.stop()
            raise ToolError(f"tg {args[0]} did not finish") from None

    async def call(self, args: list[str]) -> tuple[int, bytes, bytes] | None:
        reply = await self._send_request(args)
        if reply is None:
            return None
        return (
            reply["exit_code"],
            reply.get("stdout", "").encode(),
            reply.get("stderr", "").encode(),
        )

    async def call_json(self, args: list[str]) -> tuple[int, dict | list, bytes] | None:
        reply = await self._send_request(args, raw=True)
        if reply is None:
            return None
        code = reply["exit_code"]
        err = reply.get("stderr", "").encode()
        if "data" in reply:
            return code, reply["data"], err
        out = reply.get("stdout", "").encode()
        try:
            result = json.loads(out) if out.strip() else {}
        except json.JSONDecodeError:
            result = {"output": out.decode(errors="replace")}
        return code, result, err


worker = Worker()
_workers: dict[str, Worker] = {}
_fallback_locks: dict[str, asyncio.Lock] = {}


def _worker_for(account: str) -> Worker:
    if account == ACCOUNT:
        return worker
    found = _workers.get(account)
    if found is None:
        found = Worker(account)
        _workers[account] = found
    return found


def stop_all_workers() -> None:
    """Stop the default worker and every extra-account worker on shutdown."""
    worker.stop()
    for extra in list(_workers.values()):
        extra.stop()
    _workers.clear()


def _fallback_lock(account: str) -> asyncio.Lock:
    lock = _fallback_locks.get(account)
    if lock is None:
        lock = asyncio.Lock()
        _fallback_locks[account] = lock
    return lock


async def run_process(
    args: list[str], *, account: str | None = None, with_session: bool = True
) -> tuple[int, bytes, bytes]:
    acct = _resolve_account(account)
    prefix = ["--account", acct, "--session-role", ROLE] if with_session else []
    proc = await asyncio.create_subprocess_exec(
        TG,
        *prefix,
        "--json",
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        raise ToolError(f"tg {args[0]} did not finish in {TIMEOUT_S} s") from None
    return proc.returncode if proc.returncode is not None else 0, out, err


async def tg(*argv: str | int | None, account: str | None = None) -> dict | list:
    acct = _resolve_account(account)
    args = [str(a) for a in argv if a is not None]
    w = _worker_for(acct)
    raw_res = await w.call_json(args)
    if raw_res is not None:
        code, result, err = raw_res
    else:
        async with _fallback_lock(acct):
            code, stdout, err = await run_process(args, account=acct)
        try:
            result = json.loads(stdout) if stdout.strip() else {}
        except json.JSONDecodeError:
            result = {"output": stdout.decode(errors="replace")}
    if code:
        error = result.get("error") if isinstance(result, dict) else None
        detail = err.decode(errors="replace").strip()
        if isinstance(error, dict) and error.get("code") == "USAGE" and detail:
            error = {**error, "detail": detail.splitlines()[-1][:300]}
        if error:
            raise ToolError(json.dumps(error, ensure_ascii=False))
        if isinstance(result, dict) and result and set(result) != {"output"}:
            payload = dict(result)
            payload.setdefault("exit_code", code)
            if detail and "detail" not in payload:
                payload["detail"] = detail[-800:]
            raise ToolError(out(payload))
        raise ToolError(detail[-800:] or f"tg exit {code}")
    return result


_DialogIndex = tuple[
    dict[int, dict],
    dict[str, dict],
    list[tuple[dict, str, str, tuple[str, ...]]],
]
_dialogs: tuple[float, list[dict]] = (0.0, [])
_extra_dialogs: dict[str, tuple[float, list[dict]]] = {}
_dialog_indexes: dict[int, tuple[list[dict], _DialogIndex]] = {}
_refresh_locks: dict[str, asyncio.Lock] = {}
_WS_RE = re.compile(r"\s+")
_WORD_SPLIT_RE = re.compile(r"[\W_]+")
SELF = frozenset({"me", "self", "я", "избранное", "saved messages"})
REF = re.compile(r"^(@\w+|https?://\S+|t\.me/\S+|\+?\d[\d ]{4,}|-?\d+)$")
_INT_REF = re.compile(r"^-?\d+$")
_TME_PRIVATE_CHAT = re.compile(r"^(?:https?://)?t\.me/c/(\d+)(?:/.*)?$", re.IGNORECASE)
_TME_PUBLIC_CHAT = re.compile(
    r"^(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,})(?:/.*)?$", re.IGNORECASE
)
_TME_RESERVED = frozenset(
    {
        "c",
        "s",
        "joinchat",
        "addlist",
        "addstickers",
        "addemoji",
        "share",
        "proxy",
        "socks",
    }
)


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text.replace("ё", "е").replace("Ё", "Е")).strip().casefold()


def _index_for(rows: list[dict]) -> _DialogIndex:
    key = id(rows)
    cached = _dialog_indexes.get(key)
    if cached is not None and cached[0] is rows and len(cached[1][2]) == len(rows):
        return cached[1]
    by_id: dict[int, dict] = {}
    by_username: dict[str, dict] = {}
    entries: list[tuple[dict, str, str, tuple[str, ...]]] = []
    for d in rows:
        did = d.get("id")
        if isinstance(did, int) and not isinstance(did, bool):
            by_id.setdefault(did, d)
        raw_user = d.get("username")
        if isinstance(raw_user, str) and raw_user:
            by_username.setdefault(raw_user.casefold(), d)
        name_norm = _norm(d.get("name") or "")
        user_norm = _norm(raw_user or "")
        tokens = tuple(_WORD_SPLIT_RE.split(f"{name_norm} {user_norm}"))
        entries.append((d, name_norm, user_norm, tokens))
    if len(_dialog_indexes) > 32:
        _dialog_indexes.clear()
    built = (by_id, by_username, entries)
    _dialog_indexes[key] = (rows, built)
    return built


def _dialogs_cache(account: str | None = None) -> tuple[float, list[dict]]:
    acct = _resolve_account(account)
    if acct == ACCOUNT:
        return _dialogs
    return _extra_dialogs.get(acct, (0.0, []))


async def chat_ref(
    chat: str, strict: bool = False, *, account: str | None = None
) -> tuple[str, dict | None]:
    """Turn a name into a dialog id via cached dialogs; pass tgcli refs through.

    Returns the ref and, when the name matched several dialogs, a note. Reads take
    the most recent match; strict callers (sending) get an error listing candidates."""
    acct = _resolve_account(account)
    stripped = chat.strip()
    if not stripped or not stripped.lstrip("@"):
        raise ToolError("chat reference cannot be empty")
    if stripped.casefold() in SELF:
        return "me", None
    if REF.match(stripped):
        return stripped, None
    cached_at, _ = _dialogs_cache(acct)
    if time.time() - cached_at > DIALOG_CACHE_S:
        await refresh_dialogs(account=acct, min_age=DIALOG_CACHE_S)
    matches = match_dialogs(chat, account=acct)
    cached_at, _ = _dialogs_cache(acct)
    if not matches and time.time() - cached_at >= 60:
        await refresh_dialogs(account=acct, min_age=60)
        matches = match_dialogs(chat, account=acct)
    if not matches:
        raise ToolError(
            f"No dialog named {chat!r} among the latest 300; "
            "use search_messages or get_chat to find it"
        )
    if len(matches) == 1:
        return str(matches[0]["id"]), None
    options = [
        {k: d.get(k) for k in ("id", "name", "username", "kind")} for d in matches[:10]
    ]
    if strict:
        raise ToolError(
            f"Several dialogs match {chat!r}: "
            f"{json.dumps(options, ensure_ascii=False)}. "
            "Ask the user which one, then call again with its id."
        )
    return str(matches[0]["id"]), {
        "used": options[0],
        "also_matching": options[1:],
        "note": "several dialogs share this name; the most recently active was used",
    }


def _set_dialogs_cache(acct: str, rows: list[dict]) -> None:
    global _dialogs
    entry = (time.time(), rows)
    if acct == ACCOUNT:
        _dialogs = entry
    else:
        _extra_dialogs[acct] = entry


def _refresh_lock(acct: str) -> asyncio.Lock:
    lock = _refresh_locks.get(acct)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[acct] = lock
    return lock


async def refresh_dialogs(*, account: str | None = None, min_age: float = 0.0) -> None:
    acct = _resolve_account(account)
    async with _refresh_lock(acct):
        cached_at, _ = _dialogs_cache(acct)
        if min_age > 0 and time.time() - cached_at < min_age:
            return
        listed = await tg("dialogs", "--limit", 300, account=acct)
        rows = listed.get("dialogs", []) if isinstance(listed, dict) else listed
        _set_dialogs_cache(acct, rows)


async def warm_up() -> None:
    """Start the worker and fill the dialog cache before the first request."""
    try:
        await refresh_dialogs()
    except ToolError as exc:
        logger.warning("warm-up failed: %s", exc)


def match_dialogs(chat: str, *, account: str | None = None) -> list[dict]:
    """Match dialogs by exact name/username, then word prefix, else substring."""
    wanted = _norm(chat).lstrip("@")
    if not wanted:
        return []
    _, rows = _dialogs_cache(account)
    _, _, entries = _index_for(rows)
    exact = [d for d, name, user, _ in entries if wanted in (name, user)]
    if exact:
        return exact
    words = wanted.split()
    starts = [
        d
        for d, _, _, tokens in entries
        if all(any(part.startswith(w) for part in tokens) for w in words)
    ]
    return starts or [
        d for d, name, user, _ in entries if all(w in f"{name} {user}" for w in words)
    ]


def _cached_dialog_by_ref(stripped: str, *, account: str | None = None) -> dict | None:
    """Find a dialog in the local cache by numeric id, t.me link, or @username."""
    cached_at, rows = _dialogs_cache(account)
    if not rows:
        return None
    by_id, by_username, _ = _index_for(rows)
    if _INT_REF.fullmatch(stripped):
        return by_id.get(int(stripped))
    priv = _TME_PRIVATE_CHAT.fullmatch(stripped)
    if priv:
        return by_id.get(int(f"-100{priv.group(1)}"))
    username: str | None = None
    if stripped.startswith("@"):
        username = stripped[1:]
    else:
        pub = _TME_PUBLIC_CHAT.fullmatch(stripped)
        if pub and pub.group(1).casefold() not in _TME_RESERVED:
            username = pub.group(1)
    if username:
        if time.time() - cached_at > DIALOG_CACHE_S:
            return None
        return by_username.get(username.casefold())
    return None


async def describe_chat(
    chat: str,
    *,
    strict: bool = False,
    account: str | None = None,
    resolve_remote: bool = True,
) -> tuple[str, str | None]:
    """Resolve a chat reference to display name and tgcli ref for confirmation."""
    acct = _resolve_account(account)
    stripped = chat.strip()
    if not stripped or not stripped.lstrip("@"):
        return stripped, None
    if stripped.casefold() in SELF:
        return "Избранное", "me"
    if REF.match(stripped):
        hit = _cached_dialog_by_ref(stripped, account=acct)
        if hit and (hit.get("name") or hit.get("username")):
            label = str(hit.get("name") or f"@{hit['username']}")
            return label, str(hit["id"])
        priv = _TME_PRIVATE_CHAT.fullmatch(stripped)
        pub = _TME_PUBLIC_CHAT.fullmatch(stripped) if not priv else None
        if priv:
            lookup_ref = f"-100{priv.group(1)}"
        elif pub and pub.group(1).casefold() not in _TME_RESERVED:
            lookup_ref = f"@{pub.group(1)}"
        else:
            lookup_ref = stripped
        if not resolve_remote:
            return stripped, lookup_ref
        try:
            resolved = await tg("resolve", "--", lookup_ref, account=acct)
        except ToolError:
            return stripped, lookup_ref
        peer = resolved.get("peer") if isinstance(resolved, dict) else None
        if isinstance(peer, dict):
            label = peer.get("display_name") or (
                f"@{peer['username']}" if peer.get("username") else None
            )
            if label:
                return str(label), lookup_ref
        return stripped, lookup_ref
    cached_at, _ = _dialogs_cache(acct)
    if time.time() - cached_at > DIALOG_CACHE_S:
        try:
            await refresh_dialogs(account=acct, min_age=DIALOG_CACHE_S)
        except ToolError:
            pass
    matches = match_dialogs(chat, account=acct)
    cached_at, _ = _dialogs_cache(acct)
    if not matches and time.time() - cached_at >= 60:
        try:
            await refresh_dialogs(account=acct, min_age=60)
        except ToolError:
            pass
        matches = match_dialogs(chat, account=acct)
    if len(matches) == 1:
        hit = matches[0]
        return str(hit.get("name") or stripped), str(hit["id"])
    if len(matches) > 1:
        if strict:
            options = [
                {k: d.get(k) for k in ("id", "name", "username", "kind")}
                for d in matches[:10]
            ]
            raise ToolError(
                f"Several dialogs match {chat!r}: "
                f"{json.dumps(options, ensure_ascii=False)}. "
                "Ask the user which one, then call again with its id."
            )
        hit = matches[0]
        return str(hit.get("name") or stripped), str(hit["id"])
    return stripped, None


async def fetch_message_snapshot(
    ref: str | None,
    message_id: int,
    *,
    account: str | None = None,
) -> tuple[dict | None, str | None]:
    """Best-effort read of one message for human-readable confirmation cards."""
    if not ref:
        return None, None
    acct = _resolve_account(account)
    try:
        found = await tg("message", "--", ref, message_id, account=acct)
    except ToolError:
        return None, None
    if not isinstance(found, dict):
        return None, None
    message = found.get("message")
    dialog = found.get("dialog")
    dialog_title = (
        dialog.get("name") if isinstance(dialog, dict) and dialog.get("name") else None
    )
    return (message if isinstance(message, dict) else None), (
        str(dialog_title) if dialog_title else None
    )


def flag(name: str, value: bool) -> str | None:
    return name if value else None


def opt(name: str, value) -> list[str]:
    return [name, str(value)] if value not in (None, "") else []


def opts(name: str, values: Sequence[Any] | None) -> list[str]:
    return [arg for value in values or () for arg in opt(name, value)]


EMPTY = (None, "", [], {}, False)
ZERO_COUNTS = frozenset({"unread", "mentions", "slowmode_seconds"})
KEEP_EMPTY_LISTS = frozenset(
    {
        "accounts",
        "clones",
        "dialogs",
        "invites",
        "items",
        "members",
        "messages",
        "participants",
        "requests",
        "results",
    }
)
KEEP_FALSE_KEYS = frozenset({"read", "last_message_out"})
REDUNDANT_MEDIA_TYPES = frozenset({"MessageMediaPhoto", "MessageMediaDocument"})
ISO_DATE_KEYS = frozenset(
    {
        "date",
        "last_message_at",
        "edited_at",
        "until_date",
        "created_at",
        "expires_at",
        "timestamp",
        "read_at",
    }
)


def _compact_utc(key: str, value: Any) -> Any:
    if (
        key in ISO_DATE_KEYS
        and isinstance(value, str)
        and value.endswith("+00:00")
        and len(value) >= 25
        and value[10] == "T"
    ):
        return f"{value[:-6]}Z"
    return value


def prune(value):
    """Drop empty fields (nulls, false, zeros), keeping lists and `read: false`."""
    if isinstance(value, dict):
        drop_media = (
            bool(value.get("media_kind"))
            and value.get("media") in REDUNDANT_MEDIA_TYPES
        )
        result: dict[str, Any] = {}
        for k, raw in value.items():
            if drop_media and k == "media":
                continue
            v = _compact_utc(k, prune(raw))
            if v is None or v == "":
                continue
            if v is False:
                if k in KEEP_FALSE_KEYS:
                    result[k] = v
                continue
            if isinstance(v, list):
                if v or k in KEEP_EMPTY_LISTS:
                    result[k] = v
                continue
            if isinstance(v, dict):
                if v:
                    result[k] = v
                continue
            if v == 0 and type(v) is int and k in ZERO_COUNTS:
                continue
            result[k] = v
        return result
    if isinstance(value, list):
        return [prune(v) for v in value]
    return value


def _extract_permalink_base(items: list[dict]) -> str | None:
    if not items:
        return None
    base: str | None = None
    for msg in items:
        link = msg.get("permalink")
        msg_id = msg.get("id")
        if (
            not isinstance(link, str)
            or not isinstance(msg_id, int)
            or isinstance(msg_id, bool)
        ):
            return None
        suffix = f"/{msg_id}"
        if not link.endswith(suffix):
            return None
        candidate = link[: -len(suffix) + 1]
        if base is None:
            base = candidate
        elif base != candidate:
            return None
    return base


def _hoist_senders(
    items: list[dict], *, strip_permalink: bool
) -> tuple[list[dict], dict[str, dict]]:
    senders: dict[str, dict] = {}
    compacted: list[dict] = []
    for msg in items:
        entry: dict[str, Any] = {}
        for k, v in msg.items():
            if strip_permalink and k == "permalink":
                continue
            if k == "from" and isinstance(v, dict) and v.get("id") is not None:
                sender_id = v["id"]
                sid = str(sender_id)
                existing = senders.get(sid)
                if existing is None:
                    info = {sk: sv for sk, sv in v.items() if sk != "id"}
                    if info:
                        senders[sid] = info
                else:
                    for sk, sv in v.items():
                        if sk != "id" and sk not in existing:
                            existing[sk] = sv
                entry["from_id"] = sender_id
            else:
                entry[k] = v
        compacted.append(entry)
    return compacted, senders


def _hoist_chats(items: list[dict]) -> tuple[list[dict], dict[str, dict]]:
    by_chat: dict[str, list[dict]] = {}
    chats: dict[str, dict] = {}
    for msg in items:
        dialog = msg.get("dialog")
        if isinstance(dialog, dict) and dialog.get("id") is not None:
            cid = str(dialog["id"])
            by_chat.setdefault(cid, []).append(msg)
            info = {k: v for k, v in dialog.items() if k != "id"}
            if info:
                existing = chats.get(cid)
                chats[cid] = info if existing is None else {**info, **existing}
    if not by_chat:
        return items, {}
    strip_permalinks: set[str] = set()
    for cid, chat_msgs in by_chat.items():
        base = _extract_permalink_base(chat_msgs)
        if base is not None:
            chats[cid] = {**chats.get(cid, {}), "permalink_base": base}
            strip_permalinks.add(cid)
    compacted: list[dict] = []
    for msg in items:
        dialog = msg.get("dialog")
        dialog_id = (
            dialog["id"]
            if isinstance(dialog, dict) and dialog.get("id") is not None
            else None
        )
        drop_link = dialog_id is not None and str(dialog_id) in strip_permalinks
        entry: dict[str, Any] = {}
        for k, v in msg.items():
            if drop_link and k == "permalink":
                continue
            if k == "dialog" and dialog_id is not None:
                entry["dialog_id"] = dialog_id
            else:
                entry[k] = v
        compacted.append(entry)
    return compacted, chats


def _rebuild_with_hoisted(
    document: dict,
    *,
    dialog_base: str | None,
    senders: dict[str, dict],
    target_key: str,
    replacements: dict[str, Any],
    chats: dict[str, dict] | None = None,
) -> dict:
    out_doc: dict[str, Any] = {}
    for k, v in document.items():
        if k == "dialog" and dialog_base is not None and isinstance(v, dict):
            out_doc[k] = {**v, "permalink_base": dialog_base}
        elif k == target_key:
            if chats:
                out_doc["chats"] = chats
            if senders:
                out_doc["senders"] = senders
            out_doc[k] = replacements[k]
        elif k in replacements:
            out_doc[k] = replacements[k]
        else:
            out_doc[k] = v
    return out_doc


def compact_messages(document: dict) -> dict:
    """Hoist repeated senders, chats, and permalink_base out of message lists."""
    if not isinstance(document, dict):
        return document
    raw_messages = document.get("messages")
    if (
        isinstance(raw_messages, list)
        and raw_messages
        and all(isinstance(m, dict) for m in raw_messages)
    ):
        dialog = document.get("dialog")
        base = (
            _extract_permalink_base(raw_messages) if isinstance(dialog, dict) else None
        )
        compacted, senders = _hoist_senders(
            raw_messages, strip_permalink=base is not None
        )
        chats: dict[str, dict] = {}
        if dialog is None:
            compacted, chats = _hoist_chats(compacted)
        return _rebuild_with_hoisted(
            document,
            dialog_base=base,
            senders=senders,
            chats=chats,
            target_key="messages",
            replacements={"messages": compacted},
        )
    raw_context = document.get("context")
    raw_message = document.get("message")
    if (
        isinstance(raw_context, list)
        and raw_context
        and isinstance(raw_message, dict)
        and all(isinstance(m, dict) for m in raw_context)
    ):
        combined = [raw_message, *raw_context]
        dialog = document.get("dialog")
        base = _extract_permalink_base(combined) if isinstance(dialog, dict) else None
        compacted, senders = _hoist_senders(combined, strip_permalink=base is not None)
        return _rebuild_with_hoisted(
            document,
            dialog_base=base,
            senders=senders,
            target_key="message",
            replacements={"message": compacted[0], "context": compacted[1:]},
        )
    return document


def _max_response_chars() -> int:
    raw = os.environ.get("TG_MCP_MAX_RESPONSE_CHARS")
    if raw:
        try:
            val = int(raw)
            if val >= 512:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_RESPONSE_CHARS


def _render_wrapped(document: dict[str, Any]) -> str:
    wrapped, report = untrusted.wrap(document)
    if report.wrapped == 0:
        return json.dumps(wrapped, ensure_ascii=False, separators=(",", ":"))
    body = {
        "untrusted_notice": untrusted.notice(report.nonce),
        **wrapped,
        "untrusted_content": report.as_dict(),
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def _update_page_after_trim(
    document: dict[str, Any], list_key: str, kept: list[Any], omitted: int
) -> dict[str, Any]:
    if list_key != "messages":
        return document
    out_doc = dict(document)
    if omitted > 0 or bool(out_doc.get("more")):
        out_doc["more"] = True
    else:
        out_doc.pop("more", None)
    raw_page = out_doc.get("page")
    if isinstance(raw_page, dict):
        ids = [
            item["id"]
            for item in kept
            if isinstance(item, dict)
            and isinstance(item.get("id"), int)
            and not isinstance(item.get("id"), bool)
        ]
        page = dict(raw_page)
        if ids:
            page["oldest_id"] = min(ids)
            page["newest_id"] = max(ids)
            page["count"] = len(kept)
        else:
            page.pop("oldest_id", None)
            page.pop("newest_id", None)
            page["count"] = 0
        out_doc["page"] = page
    return out_doc


def _prune_hoisted_refs(document: dict[str, Any], kept: list[Any]) -> dict[str, Any]:
    out_doc = dict(document)
    extra_items: list[Any] = list(kept)
    single_msg = out_doc.get("message")
    if isinstance(single_msg, dict):
        extra_items.append(single_msg)
    if isinstance(out_doc.get("senders"), dict):
        used_senders = {
            str(item["from_id"])
            for item in extra_items
            if isinstance(item, dict) and item.get("from_id") is not None
        }
        out_doc["senders"] = {
            k: v for k, v in out_doc["senders"].items() if k in used_senders
        }
        if not out_doc["senders"]:
            del out_doc["senders"]
    if isinstance(out_doc.get("chats"), dict):
        used_chats = {
            str(item["dialog_id"])
            for item in extra_items
            if isinstance(item, dict) and item.get("dialog_id") is not None
        }
        out_doc["chats"] = {
            k: v for k, v in out_doc["chats"].items() if k in used_chats
        }
        if not out_doc["chats"]:
            del out_doc["chats"]
    return out_doc


def _truncate_strings(
    value: Any, max_len: int, *, all_strings: bool = False
) -> tuple[Any, bool]:
    if isinstance(value, dict):
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in value.items():
            if (
                isinstance(v, str)
                and (all_strings or k in _TRUNCATE_STR_KEYS)
                and len(v) > max_len
            ):
                out_dict[k] = v[:max_len] + "…"
                changed = True
            else:
                child, sub = _truncate_strings(v, max_len, all_strings=all_strings)
                out_dict[k] = child
                changed = changed or sub
        return out_dict, changed
    if isinstance(value, list):
        changed = False
        items: list[Any] = []
        for item in value:
            child, sub = _truncate_strings(item, max_len, all_strings=all_strings)
            items.append(child)
            changed = changed or sub
        return items, changed
    return value, False


def _fit_trimmed_document(
    document: dict[str, Any],
    max_chars: int,
    *,
    list_key: str | None = None,
    original_total: int = 0,
) -> str:
    current = dict(document)
    best_rendered = _render_wrapped({**current, "truncated": True})
    for all_strings in (False, True):
        str_limit = max(64, max_chars // 4)
        while str_limit >= 16:
            shrunk, changed = _truncate_strings(
                current, str_limit, all_strings=all_strings
            )
            candidate_doc = {**shrunk, "truncated": True}
            cand_rendered = _render_wrapped(candidate_doc)
            if len(cand_rendered) < len(best_rendered):
                best_rendered = cand_rendered
            if len(cand_rendered) <= max_chars:
                return cand_rendered
            if changed:
                current = shrunk
            str_limit //= 2
    if len(best_rendered) <= max_chars:
        return best_rendered

    if (
        list_key is not None
        and isinstance(current.get(list_key), list)
        and current[list_key]
    ):
        first = current[list_key][0]
        if isinstance(first, dict) and first.get("id") is not None:
            compact_item: dict[str, Any] = {"id": first["id"]}
            if first.get("date") is not None:
                compact_item["date"] = first["date"]
            omitted = max(0, original_total - 1)
            minimal_with_item: dict[str, Any] = {
                list_key: [compact_item],
                "truncated": True,
            }
            if omitted > 0:
                minimal_with_item["omitted_items"] = omitted
            if isinstance(current.get("page"), dict):
                minimal_with_item["page"] = current["page"]
            if current.get("more"):
                minimal_with_item["more"] = True
            minimal_with_item = _update_page_after_trim(
                minimal_with_item, list_key, [compact_item], omitted
            )
            cand = _render_wrapped(minimal_with_item)
            if len(cand) <= max_chars:
                return cand

    empty_doc: dict[str, Any] = {"truncated": True}
    if list_key is not None:
        empty_doc[list_key] = []
        if original_total > 0:
            empty_doc["omitted_items"] = original_total
        if isinstance(current.get("page"), dict):
            empty_doc["page"] = current["page"]
        if current.get("more"):
            empty_doc["more"] = True
        empty_doc = _update_page_after_trim(empty_doc, list_key, [], original_total)
    cand = _render_wrapped(empty_doc)
    if len(cand) <= max_chars:
        return cand
    return _render_wrapped({"truncated": True})


def _cap_payload(document: dict[str, Any], max_chars: int) -> str:
    rendered = _render_wrapped(document)
    if len(rendered) <= max_chars:
        return rendered

    list_key = next(
        (
            key
            for key in _PRIMARY_LIST_KEYS
            if isinstance(document.get(key), list) and document[key]
        ),
        None,
    )
    if list_key is not None:
        items = document[list_key]
        total = len(items)
        lo, hi = 1, total
        best_rendered: str | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            kept = items[:mid]
            omitted = total - mid
            candidate: dict[str, Any] = {
                **document,
                list_key: kept,
                "truncated": True,
            }
            if omitted > 0:
                candidate["omitted_items"] = omitted
            candidate = _update_page_after_trim(
                _prune_hoisted_refs(candidate, kept),
                list_key,
                kept,
                omitted,
            )
            cand_rendered = _render_wrapped(candidate)
            if len(cand_rendered) <= max_chars:
                best_rendered = cand_rendered
                lo = mid + 1
            else:
                hi = mid - 1
        if best_rendered is not None:
            return best_rendered
        kept = items[:1]
        omitted = total - 1
        single_doc: dict[str, Any] = {
            **document,
            list_key: kept,
            "truncated": True,
        }
        if omitted > 0:
            single_doc["omitted_items"] = omitted
        single_doc = _update_page_after_trim(
            _prune_hoisted_refs(single_doc, kept),
            list_key,
            kept,
            omitted,
        )
        return _fit_trimmed_document(
            single_doc, max_chars, list_key=list_key, original_total=total
        )

    return _fit_trimmed_document(document, max_chars)


def out(result: dict | list, note: dict | None = None) -> str:
    """Compact JSON for the model with empty fields dropped, fenced, and size-capped."""
    document = prune(result if isinstance(result, dict) else {"result": result})
    document = compact_messages(document)
    if note:
        document = {"chat_match": note, **document}
    return _cap_payload(document, _max_response_chars())


def register(server: MCPServer) -> None:
    """Register read/write Telegram tools with strict schemas and metadata."""
    from . import extended_tools

    _register_read_tools(server)
    _register_media_tool(server)
    _register_inbox_tool(server)
    _register_write_tools(server)
    extended_tools.register(server)
    scoping.enforce_strict_tools(server)


async def _download_first_image_from_dir(
    target: Path, ref: str, message_id: int, acct: str
) -> tuple[bytes, str] | None:
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        downloaded = await tg(
            "media",
            "download",
            "--output",
            str(target),
            "--",
            ref,
            message_id,
            account=acct,
        )
        raw_items = downloaded.get("items") if isinstance(downloaded, dict) else None
        paths = [
            Path(item["path"])
            for item in (raw_items or [])
            if isinstance(item, dict) and item.get("path")
        ]
        for path in paths:
            if not path.is_file():
                continue
            data = path.read_bytes()
            image_format = image_type(data)
            if image_format and len(data) <= MAX_IMAGE_BYTES:
                return data, image_format
        return None
    finally:
        shutil.rmtree(target, ignore_errors=True)


def _maybe_cache_dialogs(
    listed: dict | list,
    *,
    limit: int,
    unread_only: bool,
    unanswered_only: bool = False,
    kind: str | None,
    exclude_kinds: Sequence[str] | None = None,
    account: str | None,
) -> None:
    if (
        unread_only
        or unanswered_only
        or kind is not None
        or bool(exclude_kinds)
        or not isinstance(listed, dict)
    ):
        return
    rows = listed.get("dialogs")
    if isinstance(rows, list) and (limit >= 300 or not listed.get("more")):
        _set_dialogs_cache(_resolve_account(account), rows)


def _register_inbox_tool(server: MCPServer) -> None:
    @server.tool(
        annotations=scoping.register_meta(
            "read_inbox", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def read_inbox(
        unread_only: bool = True,
        unanswered_only: bool = False,
        kind: Literal["user", "group", "channel"] | None = None,
        exclude_kinds: list[Literal["user", "group", "channel"]] | None = None,
        since: str | None = None,
        max_dialogs: int = 10,
        per_dialog_limit: int = 10,
        account: AccountParam = None,
    ) -> str:
        """Batch-read recent messages across matching chats (default unread_only=true).
        Pick over read_messages for multi-chat catch-up; caps at 25 dialogs x 30 msgs.
        """
        return out(
            await tg(
                "inbox",
                flag("--no-unread-only", not unread_only),
                flag("--unanswered-only", unanswered_only),
                *opt("--kind", kind),
                *opts("--exclude-kind", exclude_kinds),
                *opt("--since", since),
                *opt("--max-dialogs", max_dialogs),
                *opt("--per-dialog-limit", per_dialog_limit),
                account=account,
            )
        )


def _register_read_tools(server: MCPServer) -> None:
    @server.tool(
        annotations=scoping.register_meta(
            "get_status", toolset="core", read_only=True, open_world=False
        ),
        structured_output=False,
    )
    async def get_status(account: AccountParam = None) -> str:
        """Show offline status of configured Telegram accounts, daemons, local archives,
        and clones with zero Telegram RPCs.
        """
        if account is None or account == "":
            code, stdout, stderr = await run_process(["status"], with_session=False)
            if code:
                raise ToolError(
                    stderr.decode(errors="replace").strip()[-800:] or f"tg exit {code}"
                )
            try:
                parsed = json.loads(stdout) if stdout.strip() else {}
            except json.JSONDecodeError:
                parsed = {"output": stdout.decode(errors="replace")}
            return out(parsed)
        return out(await tg("status", account=account))

    @server.tool(
        annotations=scoping.register_meta(
            "list_dialogs", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def list_dialogs(
        limit: int = 50,
        unread_only: bool = False,
        unanswered_only: bool = False,
        kind: Literal["user", "group", "channel"] | None = None,
        exclude_kinds: list[Literal["user", "group", "channel"]] | None = None,
        account: AccountParam = None,
    ) -> str:
        """List Telegram chats most recent first with previews and read watermarks. Pick
        over read_inbox when you only need chat IDs, unread counts, or unanswered
        triage.
        """
        listed = await tg(
            "dialogs",
            *opt("--limit", limit),
            flag("--unread-only", unread_only),
            flag("--unanswered-only", unanswered_only),
            *opt("--kind", kind),
            *opts("--exclude-kind", exclude_kinds),
            account=account,
        )
        _maybe_cache_dialogs(
            listed,
            limit=limit,
            unread_only=unread_only,
            unanswered_only=unanswered_only,
            kind=kind,
            exclude_kinds=exclude_kinds,
            account=account,
        )
        return out(listed)

    @server.tool(
        annotations=scoping.register_meta(
            "read_messages", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def read_messages(
        chat: Chat,
        limit: int = 30,
        before_id: int | None = None,
        after_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        topic: int | None = None,
        comments_of: int | None = None,
        account: AccountParam = None,
    ) -> str:
        """Read live message history of one chat, forum topic, or channel post comments
        (default limit=30). Page via before_id/after_id; pick get_message for one ID.
        """
        ref, note = await chat_ref(chat, account=account)
        return out(
            await tg(
                "read",
                *opt("--limit", limit),
                *opt("--before-id", before_id),
                *opt("--after-id", after_id),
                *opt("--since", since),
                *opt("--until", until),
                *opt("--topic", topic),
                *opt("--comments-of", comments_of),
                "--",
                ref,
                account=account,
            ),
            note,
        )

    @server.tool(
        annotations=scoping.register_meta(
            "search_messages", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def search_messages(
        query: str,
        chat: Chat | None = None,
        limit: int = 20,
        from_user: str | None = None,
        since: str | None = None,
        account: AccountParam = None,
    ) -> str:
        """Search live Telegram messages in one chat, or across all chats when chat is
        omitted (default limit=20; from_user and since require chat).
        """
        if not chat:
            if from_user or since:
                raise ToolError(
                    "from_user and since work only with a chat; "
                    "search across all dialogs takes a query"
                )
            return out(
                await tg(
                    "search",
                    "--all",
                    *opt("--limit", limit),
                    "--",
                    query,
                    account=account,
                )
            )
        ref, note = await chat_ref(chat, account=account)
        return out(
            await tg(
                "search",
                *opt("--limit", limit),
                *opt("--from", from_user),
                *opt("--since", since),
                "--",
                ref,
                query,
                account=account,
            ),
            note,
        )

    @server.tool(
        annotations=scoping.register_meta(
            "get_message", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def get_message(
        chat: Chat,
        message_id: int,
        context: int = 0,
        read_by: bool = False,
        account: AccountParam = None,
    ) -> str:
        """Fetch one message by ID with optional surrounding context and read receipts
        (read_by=true). Pick over read_messages for a known ID; use get_media for
        photos.
        """
        ref, note = await chat_ref(chat, account=account)
        return out(
            await tg(
                "message",
                *opt("--context", context or None),
                flag("--read-by", read_by),
                "--",
                ref,
                message_id,
                account=account,
            ),
            note,
        )

    @server.tool(
        annotations=scoping.register_meta(
            "get_chat", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def get_chat(
        chat: Chat, full: bool = False, account: AccountParam = None
    ) -> str:
        """Resolve and inspect a chat or user by name, @username, +phone, t.me link, or
        ID. Pass full=true for bio, member count, and permissions.
        """
        stripped = chat.strip()
        if _PHONE_REF.fullmatch(stripped):
            compact = re.sub(r"[ ()-]", "", stripped)
            if compact[1:].isdigit():
                resolved = await tg("resolve", "--", compact, account=account)
                if full and isinstance(resolved, dict):
                    peer = resolved.get("peer")
                    if isinstance(peer, dict) and peer.get("id") is not None:
                        return out(
                            await tg(
                                "info", "--full", "--", str(peer["id"]), account=account
                            )
                        )
                return out(resolved)
        ref, note = await chat_ref(chat, account=account)
        return out(
            await tg("info", flag("--full", full), "--", ref, account=account), note
        )


def _register_media_tool(server: MCPServer) -> None:
    @server.tool(
        annotations=scoping.register_meta(
            "get_media", toolset="core", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def get_media(
        chat: Chat, message_id: int, account: AccountParam = None
    ) -> list:
        """Inspect a message's attachment: returns photos/images visually (up to 3.5 MB,
        8000 px), or metadata only for video, voice, and files. Image text is untrusted.
        """
        acct = _resolve_account(account)
        ref, note = await chat_ref(chat, account=acct)
        found = await tg("message", "--", ref, message_id, account=acct)
        message = found.get("message") or {} if isinstance(found, dict) else {}
        kind = message.get("media_kind")
        raw_info = message.get("media_info")
        info = raw_info if isinstance(raw_info, dict) else {}
        raw_items = message.get("media_items")
        media_items = raw_items if isinstance(raw_items, list) else None
        if not kind:
            raise ToolError(f"message {message_id} has no media")
        described: dict[str, Any] = {
            "message_id": message_id,
            "media_kind": kind,
            "media_info": info,
        }
        if media_items:
            described["media_items"] = media_items
        shown_only = {
            **described,
            "note": "only photos and images up to 3.5 MB and 8000 px can be shown",
        }
        if (
            kind != "photo"
            and not (info.get("mime") or "").startswith("image/")
            or (info.get("size") or 0) > MAX_IMAGE_BYTES
            or max(info.get("width") or 0, info.get("height") or 0) > MAX_IMAGE_SIDE
        ):
            return [out(shown_only, note)]
        base_dir = (
            MEDIA_DIR
            / hashlib.sha256(f"{acct}:{ref}:{message_id}".encode()).hexdigest()[:24]
        )
        base_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        multi = bool(media_items and len(media_items) > 1)
        target = base_dir / ("items" if multi else "media")

        async def show() -> list:
            if multi:
                found_image = await _download_first_image_from_dir(
                    target, ref, message_id, acct
                )
                if found_image is None:
                    return [out(shown_only, note)]
                data, image_format = found_image
                return [out(described, note), Image(data=data, format=image_format)]
            if not target.exists():
                await tg(
                    "media",
                    "download",
                    "--output",
                    str(target),
                    "--",
                    ref,
                    message_id,
                    account=acct,
                )
            if target.stat().st_size > MAX_IMAGE_BYTES:
                target.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    base_dir.rmdir()
                return [out(shown_only, note)]
            data = target.read_bytes()
            target.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                base_dir.rmdir()
            image_format = image_type(data)
            if not image_format or len(data) > MAX_IMAGE_BYTES:
                return [out(shown_only, note)]
            return [out(described, note), Image(data=data, format=image_format)]

        return await (show() if target.exists() else tasks.offload(show))


def _register_write_tools(server: MCPServer) -> None:
    @server.tool(
        annotations=scoping.register_meta(
            "send_message",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def send_message(
        chat: Chat,
        text: str = "",
        reply_to: int | None = None,
        format: Literal["plain", "md", "html"] = "plain",
        silent: bool = False,
        topic: int | None = None,
        schedule: str | None = None,
        comments_of: int | None = None,
        file_url: str | None = None,
        file_content: str | None = None,
        file_name: str | None = None,
        account: AccountParam = None,
        approval: confirm.SendApproval = _UNSET,
    ) -> str:
        """Send text or a file (public file_url <=20 MB, or text file_content +
        file_name; text becomes caption). Default format=plain; pick send_poll for
        polls.
        """
        if file_url and file_content is not None:
            raise ToolError("give file_url or file_content, not both")
        if file_content is not None and not file_name:
            raise ToolError("file_content needs file_name, such as notes.md")
        if not file_url and file_content is None and not text:
            raise ToolError("give text or a file through file_url or file_content")
        confirm.check(approval, "send")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.send_key(
                acct,
                chat,
                text,
                reply_to,
                topic,
                silent,
                file_url,
                file_content,
                file_name,
                schedule=schedule,
                comments_of=comments_of,
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        common = [
            *opt("--reply-to", reply_to),
            *opt("--topic", topic),
            *opt("--schedule", schedule),
            *opt("--comments-of", comments_of),
            "--format",
            format,
            flag("--silent", silent),
        ]
        caption = [f"--caption={text}"] if text else []
        if file_url:
            try:
                outbox.check_url(file_url)
            except outbox.OutboxError as exc:
                raise ToolError(str(exc)) from None

            async def download_and_send() -> str:
                try:
                    path = await asyncio.to_thread(outbox.from_url, file_url, file_name)
                except outbox.OutboxError as exc:
                    raise ToolError(f"could not download the file: {exc}") from None
                tasks.checkpoint()
                sent = await tg(
                    "send",
                    *common,
                    "--file",
                    str(path),
                    *caption,
                    "--",
                    ref,
                    account=acct,
                )
                if not isinstance(sent, dict):
                    sent = {"result": sent}
                return out({**sent, "file_name": path.name})

            return await tasks.offload(download_and_send)
        if file_content is not None:
            assert file_name is not None
            try:
                path = await asyncio.to_thread(
                    outbox.from_text, file_content, file_name
                )
            except outbox.OutboxError as exc:
                raise ToolError(str(exc)) from None
            sent = await tg(
                "send", *common, "--file", str(path), *caption, "--", ref, account=acct
            )
            if not isinstance(sent, dict):
                sent = {"result": sent}
            return out({**sent, "file_name": path.name})
        return out(await tg("send", *common, "--", ref, text, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "send_poll",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def send_poll(
        chat: Chat,
        question: str,
        options: list[str],
        multiple: bool = False,
        quiz: bool = False,
        correct_option: int | None = None,
        public: bool = False,
        reply_to: int | None = None,
        topic: int | None = None,
        silent: bool = False,
        schedule: str | None = None,
        account: AccountParam = None,
        approval: confirm.PollApproval = _UNSET,
    ) -> str:
        """Send a poll or quiz (quiz=true with 0-based correct_option) to a chat. Pick
        over send_message for polls; anonymous and single-choice by default.
        """
        if len(options) < 2:
            raise ToolError("send_poll requires at least 2 options")
        confirm.check(approval, "send poll")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.send_key(
                acct,
                chat,
                "",
                reply_to,
                topic,
                silent,
                None,
                None,
                None,
                schedule=schedule,
                poll=question,
                poll_options=options,
                poll_multiple=multiple,
                poll_quiz=quiz,
                poll_correct=correct_option,
                poll_public=public,
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        poll_args = [f"--poll={question}"] + [f"--option={item}" for item in options]
        return out(
            await tg(
                "send",
                *opt("--reply-to", reply_to),
                *opt("--topic", topic),
                *opt("--schedule", schedule),
                flag("--silent", silent),
                *poll_args,
                flag("--multiple", multiple),
                flag("--quiz", quiz),
                *opt("--correct", correct_option),
                flag("--public", public),
                "--",
                ref,
                account=acct,
            )
        )

    @server.tool(
        annotations=scoping.register_meta(
            "edit_message",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def edit_message(
        chat: Chat,
        message_id: int,
        text: str,
        format: Literal["plain", "md", "html"] = "plain",
        account: AccountParam = None,
        approval: confirm.EditApproval = _UNSET,
    ) -> str:
        """Edit text or caption of one of the owner's own messages (default
        format=plain). Requires an unambiguous chat ref and explicit owner request.
        """
        confirm.check(approval, "edit")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.edit_key(acct, chat, message_id, text)
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        return out(
            await tg(
                "edit", "--format", format, "--", ref, message_id, text, account=acct
            )
        )

    @server.tool(
        annotations=scoping.register_meta(
            "delete_message",
            toolset="messaging",
            read_only=False,
            destructive=True,
            open_world=True,
        ),
        structured_output=False,
    )
    async def delete_message(
        chat: Chat,
        message_id: int,
        account: AccountParam = None,
        approval: confirm.DeleteApproval = _UNSET,
    ) -> str:
        """Permanently delete one message for everyone in the chat; cannot be undone.
        Call only on explicit owner request.
        """
        confirm.check(approval, "delete")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(confirm.delete_key(acct, chat, message_id))
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        return out(await tg("delete", "--", ref, message_id, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "forward_message",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def forward_message(
        from_chat: Chat,
        message_id: int,
        to_chat: Chat,
        copy: bool = False,
        silent: bool = False,
        account: AccountParam = None,
        approval: confirm.ForwardApproval = _UNSET,
    ) -> str:
        """Forward a message or file to another chat (copy=true omits 'Forwarded from').
        Pick over send_message to relay existing Telegram media.
        """
        confirm.check(approval, "forward")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.forward_key(acct, from_chat, message_id, to_chat, copy, silent)
        )
        if bound and len(bound) == 2:
            source, target = bound
        else:
            source, _ = await chat_ref(from_chat, account=acct)
            target, _ = await chat_ref(to_chat, strict=True, account=acct)
        return out(
            await tg(
                "forward",
                flag("--copy", copy),
                flag("--silent", silent),
                "--",
                source,
                message_id,
                target,
                account=acct,
            )
        )
