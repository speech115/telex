"""`telex setup`: the login, on a page in the owner's own browser or, without one, in the terminal.

`Flow` is the login as the steps that the page shows; `setup_web.py` serves the page."""

import asyncio
import contextlib
import json
import os
import re
import sys
import time
import tomllib
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import segno
from telethon import errors, functions, utils

from . import api, locks, sealed, server, service, setup_web, skill, tg

ENDED = {"done", "cancelled"}
LINGER = 10
AWAY = 900
type Step = Literal["keys", "connected", "qr", "phone", "code", "password", "done", "cancelled",
                    "starting", "refused", "full", "failed"]  # the last four only at `telex host`
type Outcome = Literal["ok", "invalid", "conflict", "unknown", "failed"]
ALIAS = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class Wrong(Exception):
    """Something the owner can put right on the page."""

    def __init__(self, code: str, **more):
        super().__init__(code)
        self.said = {"code": code, **more}


@contextlib.contextmanager
def telegram():
    try:
        yield
    except (errors.FloodWaitError, errors.FloodPremiumWaitError) as e:
        raise Wrong("flood", retry_after=e.seconds) from e
    except errors.ApiIdInvalidError as e:
        raise Wrong("bad_keys") from e
    except errors.RPCError as e:
        raise Wrong("telegram", detail=e.message) from e
    except OSError as e:
        raise Wrong("network") from e


def config() -> dict:
    return tomllib.loads(server.CONFIG.read_text()) if server.CONFIG.exists() else {}


def write(text: str) -> None:
    server.CONFIG.parent.mkdir(parents=True, exist_ok=True)
    fresh = server.CONFIG.with_suffix(".new")
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    fresh.replace(server.CONFIG)


def put(name: str, value) -> None:
    """One setting at the top of the file; what the owner wrote there himself stays."""
    old = server.CONFIG.read_text() if server.CONFIG.exists() else ""
    line = f"{name} = {json.dumps(value)}\n"
    old += "\n" * (old[-1:] not in ("", "\n"))
    [(top, table, rest)] = re.findall(r"\A(.*?)(^\[|\Z)(.*)", old, re.DOTALL | re.MULTILINE)
    top, n = re.subn(rf"^{name}\s*=\s*(\[[^\]]*\]|.*)\n?", lambda _: line, top, count=1, flags=re.MULTILINE)
    text = (top if n else top + line) + table + rest
    if tomllib.loads(text).get(name) != value:
        raise SystemExit(f"{server.CONFIG} could not be changed: put `{line.strip()}` there by hand")
    write(text)


def remember(alias: str, keys: tuple[int, str]) -> None:
    known = config()
    for name, value in zip(("api_id", "api_hash"), keys, strict=True):
        if known.get(name) != value:
            put(name, value)
    if alias not in known.get("accounts", []):
        put("accounts", [*known.get("accounts", []), alias])


def session(alias: str) -> Path:
    return server.STATE / f"{alias}.session"


def drop(path: Path) -> None:
    for end in ("", "-journal", "-wal", "-shm"):
        path.with_name(path.name + end).unlink(missing_ok=True)


def client(path: Path, keys: tuple[int, str], updates: bool = False) -> tg.Client:
    return tg.Client(sealed.at(path), *keys, receive_updates=updates, flood_sleep_threshold=0, **tg.DEVICE)


def claim(alias: str, me: int) -> None:
    for other in config().get("accounts", []):
        path = server.STATE / f"{other}.db"
        if other != alias and path.exists() and tg.owner_in(path) == me:
            raise api.Refused(f"this Telegram account is connected already, as {other}")
    tg.Log(server.STATE / f"{alias}.db").own(me)


def shown(path: Path) -> str:
    return str(path).replace(str(Path.home()), "~", 1)


class Flow:
    def __init__(self, alias: str, staged: Path | None = None):
        known = config()
        self.alias, self.error, self.hint = alias, None, None
        self.user: Any = None
        self.step: Step = "keys"
        self.keys: tuple[int, str] | None = (known["api_id"], known["api_hash"]) if "api_id" in known else None
        self.finished, self.turn = asyncio.Event(), asyncio.Lock()
        self.staged = staged or server.STATE / f"{alias}.setup.session"
        self.client: Any = None  # a `tg.Client` from `opened` to the end
        self.watcher, self.failure = None, None
        self.qr: Any = None
        self.number, self.until = 0, 0.0
        self.phone, self.sent = "", ""

    async def start(self) -> None:
        if not self.keys:
            return
        if self.alias in config().get("accounts", []) and session(self.alias).exists():
            old = client(session(self.alias), self.keys)
            try:
                with telegram():
                    await old.connect()
                    self.user = await old.get_me()
            except Wrong as e:
                self.error = e.said
            finally:
                await old.disconnect()
        if self.user:
            self.step = "connected"
            return
        try:
            await self.begin_qr()
        except Wrong as e:
            self.error = e.said

    def is_final(self) -> bool:
        return self.step in ENDED

    def view(self) -> dict[str, Any]:
        seen = {"step": self.step, "alias": self.alias, "error": self.error,
                "paths": {"config": shown(server.CONFIG), "session": shown(session(self.alias))}}  # fmt: skip
        if self.step == "qr" and self.qr:
            svg = segno.make_qr(self.qr.url, error="m").svg_inline(
                omitsize=True, border=4, dark="#0b1520", svgclass="qr-code", lineclass=None)  # fmt: skip
            seen["qr"] = {"id": self.number, "svg": svg, "expires_in": max(0, round(self.until - time.monotonic()))}
        if self.step == "code":
            seen["phone"] = f"{self.phone[:2]}…{self.phone[-2:]}"
        if self.step == "password":
            seen["hint"] = self.hint
        if self.user:
            seen["user"] = {"first_name": utils.get_display_name(self.user), "username": self.user.username}
        return seen

    async def act(self, action: str, form: dict[str, Any]) -> Outcome:
        if action not in ACTIONS:
            return "unknown"
        steps, do = ACTIONS[action]
        async with self.turn:
            if self.step not in steps:
                return "conflict"
            self.error = None
            try:
                await getattr(self, do.__name__)(form)  # telex host has some of its own
            except Wrong as e:
                self.error = e.said
                return "invalid"
            except Exception as e:  # noqa: BLE001
                self.fail(e)
                return "failed"
        return "ok"

    def fail(self, e: Exception) -> None:
        self.failure = e
        self.finished.set()

    def end(self, step: Step) -> None:
        self.step = step
        self.finished.set()

    async def close(self) -> None:
        await self.unwatch()
        if self.client:
            await self.client.disconnect()
            self.client = None
        drop(self.staged)

    async def unwatch(self) -> None:
        task, self.watcher = self.watcher, None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def opened(self) -> tg.Client:
        if self.client is None:
            assert self.keys
            drop(self.staged)
            self.client = client(self.staged, self.keys, updates=True)  # a scan of the QR code is an update
        if not self.client.is_connected():
            with telegram():
                await self.client.connect()
        return self.client

    async def begin_qr(self, _=None) -> None:
        await self.unwatch()
        self.step, self.qr = "qr", None
        telex = await self.opened()
        with telegram():
            try:
                self.renewed(await telex.qr_login())
            except errors.SessionPasswordNeededError:
                return await self.need_password()
        self.watcher = asyncio.create_task(self.watch())

    def renewed(self, qr) -> None:
        self.qr, self.number = qr, self.number + 1
        ahead = self.client._sender._state.time_offset  # `expires` is by Telegram's clock, and the one here may be wrong
        self.until = time.monotonic() + (qr.expires - datetime.now(UTC)).total_seconds() - ahead

    async def watch(self) -> None:
        try:
            with telegram():
                locked = await self.scanned()
            async with self.turn:
                if self.step == "qr":
                    await (self.need_password() if locked else self.arrived())
        except Wrong as e:
            self.qr, self.error = None, e.said
        except Exception as e:  # noqa: BLE001
            self.fail(e)

    async def scanned(self) -> bool:
        while True:
            try:
                await self.qr.wait(max(self.until - time.monotonic(), 5))
                return False
            except TimeoutError:
                await self.qr.recreate()
                self.renewed(self.qr)
            except errors.SessionPasswordNeededError:
                return True

    async def need_password(self) -> None:
        self.hint = None
        with contextlib.suppress(errors.RPCError, ConnectionError):
            self.hint = (await self.client(functions.account.GetPasswordRequest())).hint
        self.step = "password"

    async def arrived(self) -> None:
        with telegram():
            me = await self.client.get_me()
        try:
            claim(self.alias, me.id)
        except api.Refused as e:
            await self.client.log_out()
            self.client, self.qr = None, None
            self.step = "qr"
            raise Wrong("telegram", detail=str(e)) from None
        await self.client.disconnect()
        self.client = None
        assert self.keys
        drop(session(self.alias))
        self.staged.replace(session(self.alias))
        remember(self.alias, self.keys)
        self.user = me
        self.end("done")

    async def take_keys(self, form: dict) -> None:
        number, word = str(form.get("api_id") or "").strip(), str(form.get("api_hash") or "").strip().lower()
        if not number.isdecimal() or not 0 < int(number) < 2**31:
            raise Wrong("api_id")
        if not re.fullmatch(r"[0-9a-f]{32}", word):
            raise Wrong("api_hash")
        self.keys = int(number), word
        try:
            await self.begin_qr()
        except Wrong:
            await self.close()
            self.keys, self.step = None, "keys"
            raise

    async def use_phone(self, _) -> None:
        await self.unwatch()
        self.qr, self.step = None, "phone"

    async def take_phone(self, form: dict) -> None:
        phone = re.sub(r"[\s().-]", "", str(form.get("phone") or ""))
        if not re.fullmatch(r"\+?[0-9]{6,15}", phone):
            raise Wrong("phone")
        telex = await self.opened()
        with telegram():
            try:
                self.sent = (await telex.send_code_request(phone)).phone_code_hash
            except errors.PhoneNumberInvalidError as e:
                raise Wrong("bad_phone") from e
            except errors.PhoneNumberBannedError as e:
                raise Wrong("banned") from e
        self.phone, self.step = phone if phone[0] == "+" else f"+{phone}", "code"

    async def take_code(self, form: dict) -> None:
        code = re.sub(r"\D", "", str(form.get("code") or ""))
        if not code:
            raise Wrong("code")
        with telegram():
            try:
                await self.client.sign_in(self.phone, code, phone_code_hash=self.sent)
            except errors.SessionPasswordNeededError:
                return await self.need_password()
            except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError) as e:
                raise Wrong("bad_code") from e
            except errors.PhoneCodeExpiredError as e:
                self.step = "phone"
                raise Wrong("code_expired") from e
        await self.arrived()

    async def take_password(self, form: dict) -> None:
        if not (password := form.get("password")) or not isinstance(password, str):
            raise Wrong("password")
        with telegram():
            try:
                await self.client.sign_in(password=password)
            except errors.PasswordHashInvalidError as e:
                raise Wrong("bad_password") from e
        await self.arrived()

    async def keep(self, _) -> None:
        self.end("done")

    async def cancel(self, _) -> None:
        await self.unwatch()
        self.end("cancelled")


ACTIONS = {
    "keys": ({"keys"}, Flow.take_keys),
    "qr": ({"qr", "phone", "code"}, Flow.begin_qr),
    "use-phone": ({"qr", "code"}, Flow.use_phone),
    "phone": ({"phone"}, Flow.take_phone),
    "code": ({"code"}, Flow.take_code),
    "password": ({"password"}, Flow.take_password),
    "keep": ({"connected"}, Flow.keep),
    "relogin": ({"connected"}, Flow.begin_qr),
    "cancel": ({"keys", "connected", "qr", "phone", "code", "password"}, Flow.cancel),
}


async def browser(alias: str) -> bool:
    flow = Flow(alias)
    try:
        await flow.start()
        async with setup_web.serve(flow) as site:
            print(f"Finish on this page: {site.url}", flush=True)
            with contextlib.suppress(webbrowser.Error):
                webbrowser.open(site.url)
            while not flow.finished.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(flow.finished.wait(), AWAY / 60)
                if time.monotonic() - site.asked > AWAY:
                    await flow.act("cancel", {})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(site.final_delivered.wait(), LINGER)
    finally:
        await flow.close()
    if flow.failure:
        raise flow.failure
    if flow.step == "done":
        print(f"Connected: {alias} = {utils.get_display_name(flow.user)}")
    return flow.step == "done"


def no_browser_here() -> bool:
    if sys.platform in ("darwin", "win32"):
        return "SSH_CONNECTION" in os.environ
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def terminal(alias: str) -> None:
    from .cli import login

    if not sys.stdin.isatty():
        raise SystemExit("No browser here. Open a terminal on this machine and run: telex setup")
    before = config()
    if "api_id" not in before:
        print("Telegram gives every owner keys of their own: https://my.telegram.org > API development tools.")
        try:
            keys = int(input("api_id: ")), input("api_hash: ").strip().lower()
        except ValueError:
            raise SystemExit("api_id is a number: nothing was saved") from None
        if not re.fullmatch(r"[0-9a-f]{32}", keys[1]):
            raise SystemExit("api_hash is 32 characters, 0-9 and a-f: nothing was saved")
    else:
        keys = before["api_id"], before["api_hash"]
    old = server.CONFIG.read_text() if server.CONFIG.exists() else None
    remember(alias, keys)
    try:
        asyncio.run(login(alias))
    except BaseException:
        if alias not in before.get("accounts", []):
            drop(session(alias))
            write(old) if old is not None else server.CONFIG.unlink()
        raise


def setup(alias: str = "main", in_terminal: bool = False) -> None:
    if not ALIAS.fullmatch(alias):
        raise SystemExit("a name for an account is short: small letters, digits, - and _")
    os.umask(0o077)
    server.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (server.STATE / "setup.lock").open("w") as lock:
        try:
            locks.hold(lock)
        except BlockingIOError:
            raise SystemExit("`telex setup` is open already: finish it there") from None
        service.halt()
        done = False
        try:
            if in_terminal or no_browser_here():
                terminal(alias)
                done = True
            else:
                done = asyncio.run(browser(alias))
            if done:
                skill.install()
        finally:
            if config().get("accounts"):
                service.start()
        if not done:
            print("Cancelled: nothing was changed.", file=sys.stderr)
            raise SystemExit(2)
