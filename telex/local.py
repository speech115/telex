import asyncio
import atexit
import contextlib
import filecmp
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import statistics
import threading
import time
from contextvars import ContextVar
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import tg
from .tg import WIRE
from .usage import USAGE

HERE: ContextVar[bool] = ContextVar("here", default=False)
WINDOWS = os.name == "nt"
KEEP = 5_000_000
PATIENCE, MEMORY, NAMED_MEMORY = 50, 3600, 86400
MOST = 100  # messages that Telegram gives by number at once
NAMED = "--once="
WORDS = {"about", "button", "emoji", "first_name", "format", "kind", "last_name",
         "link", "question", "text", "title", "until", "username"}  # fmt: skip
STILL = b"""it may have not ended yet: still working after 50 s. Give the same command again to get
its answer; it will not be done twice.
"""
WAIT = {"FloodWaitError", "SlowModeWaitError"}


def _set_nodelay(sock) -> None:
    if sock is not None and sock.family in (socket.AF_INET, socket.AF_INET6):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class DDSketch:
    """Sparse logarithmic-bucket quantile sketch (α = 0.01 -> <=1% relative error)."""

    __slots__ = ("_alpha", "_log_gamma", "_gamma_m1", "_bins", "zeros", "count", "max_val")

    def __init__(self, alpha: float = 0.01):
        self._alpha = alpha
        gamma = (1.0 + alpha) / (1.0 - alpha)
        self._log_gamma = math.log(gamma)
        self._gamma_m1 = 2.0 / (1.0 + gamma)
        self._bins: dict[int, int] = {}
        self.zeros = 0
        self.count = 0
        self.max_val = 0.0

    def add(self, value: float) -> None:
        self.count += 1
        if value > self.max_val:
            self.max_val = value
        if value <= 0.0:
            self.zeros += 1
            return
        idx = math.ceil(math.log(value) / self._log_gamma)
        self._bins[idx] = self._bins.get(idx, 0) + 1

    def merge(self, other: "DDSketch") -> None:
        self.count += other.count
        self.zeros += other.zeros
        if other.max_val > self.max_val:
            self.max_val = other.max_val
        for idx, n in other._bins.items():
            self._bins[idx] = self._bins.get(idx, 0) + n

    def quantile(self, q: float) -> float:
        if not self.count:
            return 0.0
        target = q * (self.count - 1) + 1
        if target <= self.zeros:
            return 0.0
        seen = self.zeros
        for idx in sorted(self._bins):
            seen += self._bins[idx]
            if seen >= target:
                return math.exp(idx * self._log_gamma) * self._gamma_m1
        return self.max_val


class _ToolHour:
    __slots__ = ("sketch", "waits", "errors")

    def __init__(self) -> None:
        self.sketch = DDSketch()
        self.waits = 0
        self.errors: dict[str, int] = {}


class _StateRing:
    def __init__(self) -> None:
        self.hours: dict[int, dict[str, _ToolHour]] = {}
        self.sig: tuple[tuple[int, int], tuple[int, int]] | None = None
        self._cache: tuple[int, int, dict] | None = None

    def record(self, at: float, tool: str, ms: float, error: str, waits: int) -> None:
        self._cache = None
        hr = int(at) // 3600
        bucket = self.hours.setdefault(hr, {}).get(tool)
        if bucket is None:
            bucket = self.hours[hr][tool] = _ToolHour()
        bucket.sketch.add(ms)
        bucket.waits += waits
        if error:
            bucket.errors[error] = bucket.errors.get(error, 0) + 1
        if len(self.hours) > 192:
            cutoff = hr - 170
            for old in [h for h in self.hours if h < cutoff]:
                del self.hours[old]

    def summary(self, days: int = 7) -> dict:
        min_hr = int(time.time() - days * 86400) // 3600
        if self._cache is not None and self._cache[0] == min_hr and self._cache[1] == days:
            return self._cache[2]
        merged: dict[str, _ToolHour] = {}
        for hr, tools in list(self.hours.items()):
            if hr < min_hr:
                continue
            for tool, b in tools.items():
                dst = merged.get(tool)
                if dst is None:
                    dst = merged[tool] = _ToolHour()
                dst.sketch.merge(b.sketch)
                dst.waits += b.waits
                for err, cnt in b.errors.items():
                    dst.errors[err] = dst.errors.get(err, 0) + cnt
        result = {}
        for tool, b in sorted(merged.items(), key=lambda kv: -kv[1].sketch.count):
            result[tool] = {
                "calls": b.sketch.count,
                "p50_ms": round(b.sketch.quantile(0.50)),
                "p95_ms": round(b.sketch.quantile(0.95)),
                "max_ms": round(b.sketch.max_val),
                "told_to_wait": b.waits,
                "errors": dict(sorted(b.errors.items())),
            }
        self._cache = (min_hr, days, result)
        return result


_RINGS_LOCK = threading.Lock()
_RINGS: dict[Path, _StateRing] = {}
_NOTE_Q: queue.SimpleQueue = queue.SimpleQueue()
_NOTE_THREAD: threading.Thread | None = None
_NOTE_LOCK = threading.Lock()
_NOTE_FDS: dict[Path, tuple[int, int]] = {}


def _stat_sig(state: Path) -> tuple[tuple[int, int], tuple[int, int]]:
    out = []
    for name in ("calls.1.jsonl", "calls.jsonl"):
        p = state / name
        try:
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((0, 0))
    return out[0], out[1]


def _write_note_disk(state: Path, encoded: bytes) -> None:
    path = state / "calls.jsonl"
    cached = _NOTE_FDS.get(state)
    if cached is not None:
        fd, size = cached
        if size > KEEP or not path.exists():
            with contextlib.suppress(OSError):
                os.close(fd)
            _NOTE_FDS.pop(state, None)
            if path.exists():
                with contextlib.suppress(OSError):
                    if path.stat().st_size > KEEP:
                        path.replace(state / "calls.1.jsonl")
            cached = None
    if cached is None:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists():
            with contextlib.suppress(OSError):
                if path.stat().st_size > KEEP:
                    path.replace(state / "calls.1.jsonl")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            size = os.fstat(fd).st_size
        except OSError:
            size = 0
    else:
        fd, size = cached
    try:
        written = os.write(fd, encoded)
        _NOTE_FDS[state] = (fd, size + written)
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        _NOTE_FDS.pop(state, None)


def _note_worker() -> None:
    while True:
        item = _NOTE_Q.get()
        if item is None:
            for fd, _ in list(_NOTE_FDS.values()):
                with contextlib.suppress(OSError):
                    os.close(fd)
            _NOTE_FDS.clear()
            return
        if isinstance(item, threading.Event):
            item.set()
            continue
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], asyncio.AbstractEventLoop):
            loop, fut = item
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lambda f=fut: None if f.done() else f.set_result(None))
            continue
        state, encoded = item
        with contextlib.suppress(OSError):
            _write_note_disk(state, encoded)
        with _RINGS_LOCK:
            if ring := _RINGS.get(state):
                ring.sig = _stat_sig(state)


def _ensure_note_worker() -> None:
    global _NOTE_THREAD
    if _NOTE_THREAD is None or not _NOTE_THREAD.is_alive():
        with _NOTE_LOCK:
            if _NOTE_THREAD is None or not _NOTE_THREAD.is_alive():
                _NOTE_THREAD = threading.Thread(target=_note_worker, name="telex-note", daemon=True)
                _NOTE_THREAD.start()


def flush_notes() -> None:
    if _NOTE_THREAD is None or not _NOTE_THREAD.is_alive():
        return
    ev = threading.Event()
    _NOTE_Q.put(ev)
    ev.wait(timeout=5.0)


async def _flush_notes_async() -> None:
    if _NOTE_THREAD is None or not _NOTE_THREAD.is_alive():
        return
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _NOTE_Q.put((loop, fut))
    await fut


atexit.register(flush_notes)


def note(state: Path, tool: str, started: float, error: str, trail: list) -> None:
    at = round(time.time())
    ms = round(1000 * (time.perf_counter() - started))
    wire = [[name, round(t_ms)] for name, t_ms in trail[:20]]
    line = {"at": at, "tool": tool, "via": "local" if HERE.get() else "mcp",
            "ms": ms, "error": error, "wire": wire}  # fmt: skip
    encoded = (json.dumps(line) + "\n").encode()
    waits = sum(1 for name, _ in wire if name == "wait")
    with _RINGS_LOCK:
        ring = _RINGS.get(state)
        if ring is None:
            ring = _RINGS[state] = _StateRing()
        ring.record(at, tool, ms, error, waits)
    _ensure_note_worker()
    _NOTE_Q.put((state, encoded))


def kind(e: BaseException) -> str:
    while isinstance(e, ToolError) and (e.__cause__ or e.__context__):
        e = e.__cause__ or e.__context__
    return type(e).__name__


@contextlib.contextmanager
def noted(state: Path, tool: str):
    started, error, trail = time.perf_counter(), "", []
    turn = WIRE.set(trail)
    try:
        yield
    except BaseException as e:
        error = kind(e)
        raise
    finally:
        WIRE.reset(turn)
        note(state, tool, started, error, trail)


class Server(MCPServer):
    state: Path

    async def call_tool(self, name, arguments, context=None):
        tools = self._tool_manager._tools
        cached = getattr(self, "_takes", None)
        if cached is None or len(cached) != len(tools):
            cached = self._takes = {t.name: dict.fromkeys(t.parameters["properties"]) for t in tools.values()}
        with noted(self.state, name if name in cached else "unknown"):
            takes = cached.get(name)
            if takes is not None and (odd := [k for k in arguments if k not in takes]):  # else it is dropped in silence
                raise ToolError(f"nothing was done: {name} has no {', '.join(odd)}; it takes {', '.join(takes)}")
            return await super().call_tool(name, arguments, context)


def call_log(state: Path) -> list[str]:
    """Not for a thread: `note` may put another file in the place of this one meanwhile."""
    flush_notes()
    return [path.read_text() for path in (state / "calls.1.jsonl", state / "calls.jsonl") if path.exists()]


def summary(notes: list[str], days: int = 7) -> dict:
    since, tools = time.time() - days * 86400, {}
    for text in notes:
        for line in text.splitlines():
            row = json.loads(line)
            if row["at"] > since:
                tools.setdefault(row["tool"], []).append(row)
    result = {}
    for tool, rows in sorted(tools.items(), key=lambda t: -len(t[1])):
        took = sorted(r["ms"] for r in rows)
        errors = [r["error"] for r in rows if r["error"]]
        result[tool] = {"calls": len(rows), "p50_ms": round(statistics.median(took)),
                        "p95_ms": took[int(len(took) * 0.95)], "max_ms": took[-1],
                        "told_to_wait": sum(w[0] == "wait" for r in rows for w in r.get("wire", ())),
                        "errors": {e: errors.count(e) for e in sorted(set(errors))}}  # fmt: skip
    return result


def fast_summary(state: Path, days: int = 7) -> dict:
    sig = _stat_sig(state)
    with _RINGS_LOCK:
        ring = _RINGS.get(state)
        if ring is not None and (ring.sig == sig or sig == ((0, 0), (0, 0))):
            return ring.summary(days=days)
    notes = call_log(state)
    new_ring = _StateRing()
    for text in notes:
        for line in text.splitlines():
            row = json.loads(line)
            waits = sum(1 for w in row.get("wire", ()) if w[0] == "wait")
            new_ring.record(row["at"], row["tool"], row["ms"], row.get("error", ""), waits)
    new_ring.sig = _stat_sig(state)
    with _RINGS_LOCK:
        _RINGS[state] = new_ring
    return new_ring.summary(days=days)


def meaning(words: list[str], folder: Path) -> tuple[str, dict, str]:
    tool, *rest = words
    action = rest.pop(0) if tool == "act" and rest and "=" not in rest[0] else ""
    args = {}
    for word in rest:
        key, eq, value = word.partition("=")
        if not eq or not key.isidentifier():
            raise ToolError(f"expected key=value, got {word!r}; see telex help")
        if key in args:
            raise ToolError(f"{key}= is given twice: nothing was done")
        args[key] = value
    to = args.pop("to", "") if tool == "file" else ""
    if tool == "send" and args.get("files", "[")[:1] != "[":
        args["files"] = [folder / Path(p).expanduser() for p in args["files"].split(",")]
    if action:
        account = {"account": args.pop("account")} if "account" in args else {}
        args = {"action": action, "args": {k: v if k in WORDS else value_of(v) for k, v in args.items()}} | account
    return tool, args, to


def value_of(text: str):
    if re.fullmatch(r"-?\d{1,18}|true|false|\[.*\]", text, re.DOTALL):
        with contextlib.suppress(ValueError):
            return json.loads(text)
    return text


def upload(path: Path) -> dict:
    token = secrets.token_urlsafe(32)
    tg.FILES.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with contextlib.suppress(OSError):
            os.link(path.resolve(), tg.FILES / token)
            return {"name": path.name, "token": token}
        shutil.copyfile(path, tg.FILES / token)
    except OSError as e:
        (tg.FILES / token).unlink(missing_ok=True)
        raise ToolError(f"cannot read {path}: {e.strerror}") from None
    return {"name": path.name, "token": token}


@contextlib.contextmanager
def lent(args: dict):
    paths, there = args.get("files"), []
    try:
        if isinstance(paths, list):
            for path in paths:
                there.append(upload(path))
            args = args | {"files": there}
        yield args
    finally:
        for file in there:
            (tg.FILES / file["token"]).unlink(missing_ok=True)


def keep(path: Path, place: Path, *, free: bool) -> Path:
    wanted, n, can_link = place, 1, True
    while True:
        try:
            if can_link:
                try:
                    os.link(path, place)
                    return place
                except FileExistsError:
                    raise
                except OSError:
                    can_link = False
            with place.open("xb") as new, path.open("rb") as old:
                shutil.copyfileobj(old, new)
            return place
        except FileExistsError:
            if place.is_file() and filecmp.cmp(path, place, shallow=False):
                return place
            if not free:
                raise ToolError(f"{place} already exists and is another file; choose a free name") from None
            place, n = wanted.with_stem(f"{wanted.stem}-{n + 1}"), n + 1


def numbers(args: dict, to: str) -> int | list[int]:
    """One message, or several that are saved in one call."""
    text = args.get("message_id") or "0"
    if not re.fullmatch(r"\d+(,\d+)*", text):
        raise ToolError(f"message_id is a number, or several with commas between them, not {text!r}")
    ids = list(dict.fromkeys(map(int, text.split(","))))
    if "," not in text:
        return ids[0]
    if to in ("", "-"):
        raise ToolError("files of several messages need a folder: to=FOLDER")
    if args.get("album") == "true" or args.get("story_id"):
        raise ToolError("an album or a story goes alone: leave it out, or give one message_id")
    if len(ids) > MOST:
        raise ToolError(f"at most {MOST} messages in one call, not {len(ids)}")
    return ids


async def saved(server, app, args: dict, to: str, folder: Path) -> bytes:
    with noted(server.state, "file"):
        which = numbers(args, to)
        files = await app.fetched(args["chat"], which, args.get("account"),
                                  args.get("album") == "true", int(args.get("story_id") or 0))  # fmt: skip
    goal, said = folder / Path(to).expanduser(), b""
    try:
        if isinstance(which, list) or to.endswith(("/", os.sep)) or (len(files) > 1 and to != "-"):
            goal.mkdir(parents=True, exist_ok=True)
        for path, name, _ in files:
            if to == "-":
                said += path.read_bytes()
                continue
            place = goal / Path(name).name if goal.is_dir() else goal
            place = keep(path, place, free=place != goal)
            said += f"{place}\n".encode()
    except OSError as e:
        raise ToolError(f"cannot save to {goal}: {e.strerror}") from None
    finally:
        for path, *_ in files:
            path.unlink(missing_ok=True)
    return said


def without_marks(words: list[str]) -> list[str]:
    return [w for w in words if w != "--plain" and not w.startswith(NAMED)]


async def answer(server: Server, app, words: list[str], folder: Path) -> bytes:
    plain = "--plain" in words
    if NAMED in words:
        raise ToolError("--once= needs a key: nothing was done")
    words = without_marks(words)
    match words:
        case [] | ["help"]:
            return USAGE.encode()
        case ["help", name]:
            tools = {t.name: t for t in await server.list_tools()}
            if name not in tools:
                raise ToolError(f"tools: {', '.join(tools)}")
            shape = tools[name].input_schema["properties"]
            return f"{tools[name].description}\n{json.dumps(shape, ensure_ascii=False)}\n".encode()
        case ["status"]:
            return f"{json.dumps(await status(server.state, app), ensure_ascii=False)}\n".encode()
        case ["run", lines]:
            return await many(server, lines)
        case ["history"]:
            return f"{json.dumps(past(app), ensure_ascii=False)}\n".encode()
        case ["history", "check", *ids] if all(re.fullmatch(r"-?\d+", i) for i in ids):
            asked = {a: await lane.check(set(map(int, ids))) for a, lane in app.lanes.items() if lane.rules}
            return f"{json.dumps(asked, ensure_ascii=False)}\n".encode()
    tool, args, to = meaning(words, folder)
    if to or (tool == "file" and "," in args.get("message_id", "")):
        return await saved(server, app, args, to, folder)
    with lent(args) as args:
        text = said(await server.call_tool(tool, args))
    return f"{bare(text) if plain else text}\n".encode()


class Joint:
    def __init__(self):
        self.begun: dict = {}
        self.later: dict = {}

    def join(self, key, work, memory: int = MEMORY) -> asyncio.Task:
        task = self.begun.get(key)
        if task is None:
            task = self.begun[key] = asyncio.create_task(work(), name=secrets.token_hex(8))
            task.add_done_callback(lambda t: self.ended(key, t, memory))
        return task

    def ended(self, key, task: asyncio.Task, memory: int) -> None:
        if self.begun.get(key) is task:
            self.later[key] = asyncio.get_running_loop().call_later(memory, self.taken, key, task)

    def taken(self, key, task: asyncio.Task) -> None:
        if self.begun.get(key) is task:
            del self.begun[key]
            if timer := self.later.pop(key, None):  # it holds the whole answer
                timer.cancel()

    def receipted(self, receipt: str) -> None:
        for key, task in list(self.begun.items()):
            if task.get_name() == receipt:
                self.taken(key, task)


async def many(server: Server, lines: str) -> bytes:
    done = []
    for line in filter(str.strip, lines.splitlines()):
        try:
            ask = json.loads(line)
            done.append(bare(said(await server.call_tool(ask["tool"], ask.get("args") or {}))))
        except Exception as e:  # noqa: BLE001
            done.append(json.dumps({"error": str(e), "kind": kind(e)}, ensure_ascii=False))
    return "".join(f"{x}\n" for x in done).encode()


def said(result) -> str:
    text = "\n".join(c.text for c in result.content if c.type == "text")
    return text or "a picture: say where to save it, to=PATH"


def bare(text: str) -> str:
    return re.sub(r"⟦/?\w+⟧", "", text)


def past(app) -> dict:
    return {alias: lane.report() for alias, lane in app.lanes.items()}


async def status(state: Path, app) -> dict:
    there = await asyncio.gather(*(a.answers() for a in app.accounts))
    files = {p.name: p.stat().st_size >> 20 for p in state.glob("*.db")}
    held = await asyncio.gather(*(a.log.aloof("held") for a in app.accounts))
    return {"accounts": {a.alias: "connected" if up else "OFFLINE"
                         for a, up in zip(app.accounts, there, strict=True)},
            "messages": {a.alias: n for a, n in zip(app.accounts, held, strict=True)},
            "history": past(app), "files_mb": files, "calls_7_days": fast_summary(state)}  # fmt: skip


async def listen(server: Server, app) -> asyncio.Server:
    joint, password = Joint(), secrets.token_urlsafe(32) if WINDOWS else ""
    changes = {t.name for t in await server.list_tools() if not t.annotations.read_only_hint}

    async def work(folder: str, words: list[str]) -> tuple[int, bytes]:
        try:
            reply = await answer(server, app, words, Path(folder))
            return int(words[:1] == ["run"] and b'\n{"error": ' in b"\n" + reply), reply
        except Exception as e:  # noqa: BLE001
            return 5 if kind(e) in WAIT else 1, f"{e or kind(e)}\n".encode()

    async def talk(reader, writer):
        _set_nodelay(writer.get_extra_info("socket"))
        HERE.set(True)
        said = (await reader.read(-1)).decode("utf-8", "replace").split("\0")
        if password and not secrets.compare_digest(said.pop(0).encode(), password.encode()):
            writer.close()
            return
        folder, *words = key = tuple(said)
        if words == ["--leave"]:
            writer.close()
            app.leave()
            return
        if words[:1] == ["--taken"]:
            joint.receipted(words[-1])
            writer.close()
            return
        named = any(w.startswith(NAMED) for w in words)
        first = next(iter(without_marks(words)), "")
        script = first == "run"
        change = first in changes or (script and any(re.search(rf'"tool"\s*:\s*"{x}"', words[-1]) for x in changes))
        memory = NAMED_MEMORY if named else MEMORY
        task = joint.join(key, lambda: work(folder, words), memory) if change else asyncio.create_task(work(folder, words))
        done, _ = await asyncio.wait({task}, timeout=PATIENCE if change and not script else None)
        code, reply = task.result() if done else (1, STILL)
        receipt = f" {task.get_name()}" if change and done and (code or not named) else ""
        await _flush_notes_async()
        with contextlib.suppress(ConnectionError):
            writer.write(f"{code}{receipt}\n".encode() + reply)
            await writer.drain()
        writer.close()

    if WINDOWS:
        return await behind_a_password(talk, server.state / "telex.door", password)
    path = server.state / "telex.sock"
    path.unlink(missing_ok=True)
    old = os.umask(0o177)
    try:
        return await asyncio.start_unix_server(talk, path)
    finally:
        os.umask(old)


async def behind_a_password(talk, path: Path, password: str) -> asyncio.Server:
    """Python has no Unix sockets on Windows. Every program there can reach a port of this computer,
    so the first word must be the password from a file that only the owner can read."""
    door = await asyncio.start_server(talk, "127.0.0.1", 0)
    fresh = path.with_suffix(".new")
    fresh.write_text(f"{door.sockets[0].getsockname()[1]} {password}")
    fresh.replace(path)
    return door
