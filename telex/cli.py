"""Managing Telex:

  telex setup [NAME] [--terminal]   connect a Telegram account; NAME for a second one, such as `work`
  telex start | stop                the background service
  telex skill                       tell the AI agents on this computer about Telex again
  telex uninstall                   take away the service and the skills; the login and the messages stay
  telex serve                       the service itself, in this terminal
  telex check                       ask Telegram a few things (stop the service first)
  telex remote https://ADDRESS      let ChatGPT or claude.ai in from outside: docs/remote.md
  telex launcher                    a faster `telex` for programs that call it all the time"""

from __future__ import annotations

import asyncio
import getpass
import sqlite3
import sys
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import tg


def named(alias: str) -> tg.Account:
    from . import server

    for account in server.load(alias)[1]:
        return account
    raise SystemExit(f"{alias} is not in {server.CONFIG}")


def _ro_owner(path: Path) -> int | None:
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT id FROM owner").fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


async def login(alias: str) -> None:
    import segno
    from telethon import errors

    from . import api, server, tg

    account = named(alias)
    await account.connect()
    fresh = not await account.is_user_authorized()
    if fresh:
        print(f"\nLogin for `{alias}`: open that account in Telegram on your phone")
    try:
        while not await account.is_user_authorized():
            try:
                qr = await account.qr_login()
                segno.make(qr.url, error="l").terminal(compact=True)
                print("Telegram > Settings > Devices > Link Desktop Device")
                await qr.wait(30)
            except TimeoutError:
                continue
            except errors.SessionPasswordNeededError:
                await cloud_password(account)
        me = await account.get_me()
        try:
            for other in tomllib.loads(server.CONFIG.read_text())["accounts"]:
                path = server.STATE / f"{other}.db"
                if other != alias and path.exists() and _ro_owner(path) == me.id:
                    raise api.Refused(f"it is connected already, as {other}")
            account.log.own(me.id)
        except api.Refused as e:
            if fresh:
                await account.log_out()
            raise SystemExit(f"{alias}: this is {tg.utils.get_display_name(me)}, not the right account ({e}). "
                             f"The login was undone. Open `{alias}` on your phone and run the command again") from None  # fmt: skip
        print(f"Connected: {alias} = {tg.utils.get_display_name(me)}")
    finally:
        await account.disconnect()


async def cloud_password(account: tg.Account) -> None:
    from telethon import errors

    print("The QR code was accepted. Now your Telegram cloud password; it stays hidden as you type.")
    for _ in range(3):
        try:
            await account.sign_in(password=await asyncio.to_thread(getpass.getpass, "Cloud password: "))
            return
        except errors.PasswordHashInvalidError:
            print("Wrong password.")
        except errors.FloodWaitError as e:
            raise SystemExit(f"Telegram asks to wait {e.seconds} s") from None
    raise SystemExit("Three wrong passwords. Run the command again: the QR code will not be needed.")


def apart(account: tg.Account) -> tg.Account:
    from telethon.sessions import SQLiteSession, StringSession

    from . import tg

    if not isinstance(account.session, SQLiteSession):
        return account
    copy = StringSession(StringSession.save(account.session))
    return tg.Account(account.alias, copy, account.api_id, account.api_hash, tg.Log(":memory:"))


async def check() -> None:
    from mcp.server.mcpserver import MCPServer

    from . import server, tg

    accounts = [apart(a) for a in server.load()[1]]
    await tg.start(accounts)
    if not accounts:
        raise SystemExit("no account is logged in: telex setup")
    mcp = MCPServer("check")
    server.register(mcp, server.Telex(accounts, "http://check"))
    probes = [("chats", {}), ("chats", {"unread": True}), ("read", {"chat": "me"}),
              ("search", {"query": "привет"}), ("schema", {"query": "folder"}),
              ("get", {"method": "messages.getDialogFilters"}),
              ("get", {"method": "users.getFullUser", "args": {"id": "me"}}),
              ("get", {"method": "messages.getDialogs", "args": {"offset_peer": "me"}})]  # fmt: skip
    failed = 0
    for name, args in probes:
        started = time.perf_counter()
        try:
            result = await mcp.call_tool(name, args)
            state = f"ok, {len(str(result))} chars"
        except Exception as e:  # noqa: BLE001
            state, failed = f"FAILED {type(e).__name__}: {str(e)[:200]}", failed + 1
        print(f"{name:7} {args.get('method', ''):28} "
              f"{1000 * (time.perf_counter() - started):6.0f} ms  {state}")  # fmt: skip
    await asyncio.gather(*(a.disconnect() for a in accounts))
    raise SystemExit(failed)


def launcher() -> None:
    package, goal = Path(__file__).resolve().parents[1], Path("~/.local/bin/telex").expanduser()
    fresh = goal.with_suffix(".new")
    fresh.write_text(f"""#!{sys.executable} -IS
import sys
sys.path.insert(0, {str(package)!r})
from telex.call import main
sys.exit(main())
""")
    fresh.chmod(0o755)
    fresh.replace(goal)
    print(goal)


def uninstall() -> None:
    from . import server, service, skill

    service.stop()
    skill.remove()
    print(f"""The skills are gone too. What is left:
  the program              uv tool uninstall telex
  the login and messages   delete {server.STATE} and {server.CONFIG}
In Telegram, Settings > Devices, end the device Telex.""")


def remote(url: str) -> None:
    import segno

    from . import auth, server, setup

    if not url.startswith("https://") or url.count("/") != 2 + url.endswith("/"):
        raise SystemExit("an address looks like this: https://telex.example.com")
    if not setup.config().get("accounts"):
        raise SystemExit("connect an account first: telex setup")
    password = getpass.getpass("A new password for this door, 12 characters or more: ")
    if len(password) < 12 or getpass.getpass("Once more: ") != password:
        raise SystemExit("too short, or not the same twice: nothing was changed")
    secret = auth.enrol(server.STATE, password)
    setup.put("public_url", url.rstrip("/"))
    segno.make(secret, error="l").terminal(compact=True)
    print(f"Scan this with an authenticator app. Then run `telex start` and give your AI app this address: {url.rstrip('/')}/mcp")


def main() -> None:
    match sys.argv[1:]:
        case [_, "--help" | "-h"]:
            print(__doc__)
        case ["serve"]:
            from . import server

            server.serve()
        case ["serve", "--tended"]:
            from . import service

            service.tended()
        case ["setup", *rest] if len(names := [w for w in rest if w != "--terminal"]) < 2:
            from . import setup

            setup.setup(*names, in_terminal="--terminal" in rest)
        case ["start"]:
            from . import service, setup

            if not setup.config().get("accounts"):
                raise SystemExit("connect an account first: telex setup")
            service.start()
        case ["stop"]:
            from . import service

            service.stop()
        case ["skill"]:
            from . import skill

            skill.install()
        case ["uninstall"]:
            uninstall()
        case ["remote", url]:
            remote(url)
        case ["login", *aliases] if aliases:
            for alias in aliases:
                asyncio.run(login(alias))
        case ["launcher"]:
            launcher()
        case ["check"]:
            asyncio.run(check())
        case _:
            raise SystemExit(__doc__)
