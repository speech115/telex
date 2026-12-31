"""`telex host`: one address where several people connect their Telegram by scanning a QR code.

A person never shares a process, a folder or a file with another: each has a Telex of their own (`server.behind_a_host`),
and only this program can reach it, through a socket in that person's folder. The host itself knows three things: which
apps were let in, whose Telegram each of them may see, and who is invited. A public host (`public = true`) lets in whoever
comes, by QR code alone, and gives them the few tools of `server.PUBLIC`."""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx2 as httpx
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationParams,
    AuthorizeError,
    ProviderTokenVerifier,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import build_resource_metadata_url, create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from telethon import errors, functions

from . import auth, limits, locks, sealed, server, setup, setup_web

APPS = {"chatgpt.com": "ChatGPT", "claude.ai": "Claude", "claude.com": "Claude"}
GOOGLE = "oauth-redirect.googleusercontent.com"  # any project of anybody at Google has a path here; this is Gemini's own
GEMINI = re.compile(r"/[ra]/user_bound_custom-mcp-[\w.~-]+", re.ASCII)
HERE = {"localhost", "127.0.0.1", "[::1]"}
MOST = 20
MOST_MB = 1500
DAILY = {"most_messages": limits.MESSAGES, "most_strangers": limits.STRANGERS}  # of one person, in 24 hours
MOST_WAITING = 400  # logins that no invited person has opened yet
MOST_PAGES = 3  # of one invitation at a time
MOST_STRANGERS = 100  # login pages of a public host that are open at a time, all visitors together
MOST_CODES = 5  # that Telegram sends to phones for one invitation in an hour
MOST_CLIENTS, CLIENT = 1000, 4096
KNOWN = 90 * auth.DAY  # a browser that logged in connects the next app without a QR code
MOST_BROWSERS = 10
LOGIN = 900  # seconds from the request of an app to the last step of the page
AWAY = 300  # without a word from the page; a browser asks once a minute from a tab nobody looks at
TWICE = 120  # an app that did not get the answer to a refresh asks again with the same token
READY = 120
LOOK = 60
GONE = {"AuthKeyUnregisteredError", "SessionRevokedError"}  # the person ended Telex in Telegram, Settings > Devices
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "trailers",
       "transfer-encoding", "upgrade"}  # fmt: skip
PROGRAM = [sys.executable, "-P", "-m", "telex.call", "serve"]  # -P: nothing in a person's folder is ever imported
log = logging.getLogger("telex.host")


def door(state: Path) -> socket.socket:
    path = state / "web.sock"
    path.unlink(missing_ok=True)
    here = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        here.bind(str(path))
    finally:
        os.umask(old)
    return here


def write(path: Path, text: str) -> None:
    fresh = path.with_name(path.name + ".new")
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    fresh.replace(path)


class Guest:
    """The host, as one person's Telex sees it: the host has checked the token and says whose it is."""

    def __init__(self, state: Path):
        self.path = state / "apps.json"

    @property
    def db(self) -> dict:
        rows = json.loads(self.path.read_text()) if self.path.exists() else []
        return {"access": {}, "refresh": dict(enumerate(rows))}

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return AccessToken.model_validate_json(base64.urlsafe_b64decode(token))
        except ValueError:
            return None


class Person:
    """One person's folder and the Telex that runs in it."""

    def __init__(self, folder: Path):
        self.folder, self.id, self.state = folder, folder.name, folder / "state"
        self.about = json.loads((folder / "person.json").read_text())
        self.process: asyncio.subprocess.Process | None = None
        self.keeper: asyncio.Task | None = None
        self.still_open = False  # in Telegram, and nobody here has the key to end it
        self.web = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.state / "web.sock"), limits=httpx.Limits(max_connections=50)),
            base_url="http://telex", timeout=httpx.Timeout(None, connect=5))  # fmt: skip

    async def keep(self) -> None:
        pause = 1
        while True:
            began = time.monotonic()
            env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ") if k in os.environ}
            env |= {"TELEX_STATE": str(self.state), "TELEX_CONFIG": str(self.folder / "telex.toml"), "TELEX_HOST": str(os.getpid()),
                    sealed.ENV: sealed.KEY.hex()}
            try:
                with (self.state / "service.log").open("wb") as out:
                    self.process = await asyncio.create_subprocess_exec(
                        *PROGRAM, env=env, cwd=self.state,
                        stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out)  # fmt: skip
                code = await self.process.wait()
            except OSError as e:
                code = e
            pause = 1 if time.monotonic() - began > 60 else min(pause * 2, 60)
            log.warning("%s: its Telex ended with %s; again in %s s", self.id, code, pause)
            await asyncio.sleep(pause)

    def start(self) -> None:
        if self.keeper is None:
            self.keeper = asyncio.create_task(self.keep())

    async def stop(self) -> None:
        keeper, self.keeper = self.keeper, None
        if keeper:
            keeper.cancel()
            await asyncio.wait({keeper})
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 15)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()

    async def ended(self) -> str | None:
        """Why Telegram ended the login; "" if it did not; None while this Telex does not answer."""
        try:
            return (await self.web.get("/health", timeout=15)).json()["ended"]
        except (httpx.HTTPError, ValueError, KeyError):
            return None

    def leaves(self) -> bool:
        return (self.folder / "leave").exists()

    async def log_out(self) -> bool:
        """Whether nothing is left to do about this login. Their Telex is stopped if it could not close it itself."""
        with contextlib.suppress(httpx.HTTPError, ValueError, KeyError):
            if (await self.web.post("/log_out", timeout=15)).json()["done"]:
                return True
        await self.stop()
        if not (path := self.state / "main.session").exists():
            return True
        config = setup.config()
        try:
            client = setup.client(path, (config["api_id"], config["api_hash"]))
        except sealed.WrongKey:
            log.warning("%s: nobody can open this login any more; it stays in their Telegram until they end it", self.id)
            self.still_open = True
            return True
        try:
            async with asyncio.timeout(20):
                await client.connect()
                return await closed(client)
        except (OSError, TimeoutError):
            return False
        finally:
            await client.disconnect()

    async def ready(self, patience: float = READY) -> bool:
        until = time.monotonic() + patience
        while time.monotonic() < until:
            if await self.ended() == "":
                return True
            await asyncio.sleep(0.3)
        return False


async def closed(client) -> bool:
    try:
        await client(functions.auth.LogOutRequest())
    except (errors.UnauthorizedError, errors.AuthKeyError):
        pass
    except (errors.RPCError, ConnectionError):
        return False
    return True


class Flow(setup.Flow):
    """The login of `telex setup`, for a person who is not at this computer."""

    def __init__(self, house: "House", login: "Login"):
        super().__init__("main", house.logins / f"{secrets.token_hex(12)}.session")
        self.house, self.login, self.next, self.moving = house, login, None, None

    async def start(self) -> None:
        try:
            await self.begin_qr()
        except setup.Wrong as e:
            self.error = e.said

    def is_final(self) -> bool:
        return self.step in setup.ENDED | {"refused", "full", "failed"}

    def view(self) -> dict:
        about = self.house.about(self.login) | {"next": self.next}
        return {k: v for k, v in super().view().items() if k not in ("paths", "alias")} | {"hosted": about}

    async def arrived(self) -> None:
        with setup.telegram():
            me = await self.client.get_me()
        if not self.house.welcomes(me, self.login.invite):
            await self.client.log_out()
            self.client = None
            return self.end("refused" if self.login.invite else "full")
        self.user, self.step = me, "starting"
        self.moving = asyncio.create_task(self.move_in())

    async def move_in(self) -> None:
        try:
            person = await self.house.move_in(self.user, self)
            self.next = self.house.let_in(self.login.client, self.login.params, person.id)
            self.end("done")
        except Exception:
            log.exception("a login did not end well")
            self.end("failed")

    async def use_phone(self, _) -> None:
        self.only_invited()
        await super().use_phone(_)

    def only_invited(self) -> None:
        """A stranger could have Telegram send codes to anybody's phone."""
        if not self.login.invite:
            raise setup.Wrong("only_qr")

    async def take_phone(self, form: dict) -> None:
        self.only_invited()
        self.house.count_code(self.login.invite)
        await super().take_phone(form)

    async def close(self) -> None:
        if self.client and self.client.is_connected():  # scanned, but the rest went wrong: leave no login behind
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(10):
                    await closed(self.client)
        await super().close()

    def end(self, step: setup.Step) -> None:
        if step == "cancelled":
            self.next = construct_redirect_uri(str(self.login.params.redirect_uri), error="access_denied",
                                               state=self.login.params.state)  # fmt: skip
        super().end(step)

    def fail(self, e: Exception) -> None:
        log.error("a login failed", exc_info=e)
        self.end("failed")


@dataclass
class Login:
    """An app that asks to be let in, and the browser that answers for it."""

    client: str
    app: str
    params: AuthorizationParams
    until: float = field(default_factory=lambda: time.monotonic() + LOGIN)
    asked: float = field(default_factory=time.monotonic)
    browser: str = ""
    invite: str = ""
    visitor: str = ""
    person: "Person | None" = None  # whom this browser logged in before
    next: str | None = None
    flow: Flow | None = None


class House(auth.Door):
    def __init__(self, url: str, state: Path):
        super().__init__(url, state)
        self.hostname = urlsplit(url).hostname or ""
        self.people_at, self.logins, self.invites = state / "people", state / "logins", state / "invites"
        for folder in (self.people_at, self.logins, self.invites):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for left in self.logins.iterdir():
            left.unlink()
        self.people = {f.name: Person(f) for f in self.people_at.iterdir() if (f / "person.json").exists()}
        self.locks: dict[str, asyncio.Lock] = {}
        self.codes_sent: dict[str, list[float]] = {}

    # Who may come in

    def invitation(self, code: str) -> dict | None:
        return invitation(self.invites, code)

    @property
    def public(self) -> bool:
        return setup.config().get("public", False)

    def welcomes(self, user, code: str) -> bool:
        """An invitation belongs to the first Telegram account that comes with it. A public host asks for none."""
        invite = self.invitation(code)
        if not self.public and (invite is None or invite["id"] not in (None, user.id)):
            return False
        person = self.people.get(str(user.id))
        return not person.leaves() if person else len(self.people) < setup.config().get("most_people", MOST)

    def known(self, request: Request) -> Person | None:
        id, _, secret = request.cookies.get("me", "").partition(".")
        person = self.people.get(id)
        good = person and not person.leaves() and person.about.get("browsers", {}).get(auth.digest(secret), 0) > time.time()
        return person if good else None

    def know(self, answer: Response, person: Person) -> None:
        secret, now = secrets.token_urlsafe(32), int(time.time())
        rows = [(k, until) for k, until in person.about.get("browsers", {}).items() if until > now]
        person.about["browsers"] = dict(rows[1 - MOST_BROWSERS :]) | {auth.digest(secret): now + KNOWN}
        write(person.folder / "person.json", json.dumps(person.about))
        answer.set_cookie("me", f"{person.id}.{secret}", max_age=KNOWN, httponly=True, samesite="lax",
                          secure=self.url.startswith("https://"))  # fmt: skip

    def count_code(self, code: str) -> None:
        now = time.monotonic()
        sent = self.codes_sent[code] = [t for t in self.codes_sent.get(code, []) if t > now - 3600]
        if len(sent) >= MOST_CODES:
            raise setup.Wrong("flood", retry_after=int(sent[0] + 3600 - now) + 1)
        sent.append(now)

    # What the sign-in of an app needs; the tokens themselves are in auth.Door

    async def register_client(self, client_info) -> None:
        if len(client_info.model_dump_json()) > CLIENT:
            raise RegistrationError("invalid_client_metadata", "too long")
        for uri in client_info.redirect_uris or []:
            if not self.app_at(str(uri)):
                raise RegistrationError("invalid_redirect_uri", f"{urlsplit(str(uri)).hostname} is not an app that this Telex knows")
        clients = self.db["clients"]
        if len(clients) >= MOST_CLIENTS:
            busy = {row["client_id"] for table in ("access", "refresh") for row in self.db[table].values()}
            busy |= {login.client for login in self.pending.values()}
            idle = [id for id in clients if id not in busy]
            for id in idle[: max(1, len(idle) // 10)]:
                del clients[id]
        await super().register_client(client_info)

    @staticmethod
    def app_at(uri: str) -> str:
        """The name of the app behind an address. A code goes nowhere else, whatever a stranger registers."""
        parts = urlsplit(uri)
        if parts.scheme == "https" and parts.hostname in APPS:
            return APPS[parts.hostname]
        if parts.scheme == "https" and parts.netloc == GOOGLE and GEMINI.fullmatch(parts.path):
            return "Gemini"
        if parts.scheme == "https" and parts.hostname in setup.config().get("apps", []):
            return parts.hostname or ""
        return "localhost" if parts.scheme == "http" and parts.netloc.rsplit(":", 1)[0] in HERE else ""

    async def authorize(self, client, params) -> str:
        app = self.app_at(str(params.redirect_uri))
        if not app:
            raise AuthorizeError("unauthorized_client", "this app is not known here")
        unopened = [r for r, login in self.pending.items() if not login.flow]
        for old in unopened[: max(0, len(unopened) + 1 - MOST_WAITING)]:
            del self.pending[old]
        request = secrets.token_urlsafe(24)
        self.pending[request] = Login(client.client_id, app, params)
        return f"{self.url}/login/{request}/"

    def issue(self, client_id, scopes, resource, subject=""):
        if subject not in self.people:
            raise TokenError("invalid_grant", "this person has left")
        token = super().issue(client_id, scopes, resource, subject)
        self.tell(subject)
        return token

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        key = auth.digest(refresh_token.token)
        row = self.db["refresh"].get(key)
        token = await super().exchange_refresh_token(client, refresh_token, scopes)
        if not row.get("used"):
            self.db["refresh"][key] = row | {"used": True, "expires_at": int(time.time()) + TWICE}
        elif row["expires_at"] > time.time():
            self.db["refresh"][key] = row
        self.save()
        return token

    async def revoke_token(self, token) -> None:
        """An app that gives its access back cannot repeat a used refresh token, and is not woken any more."""
        id = token.subject
        self.db["refresh"] = {k: r for k, r in self.db["refresh"].items()
                              if not (r.get("used") and r["client_id"] == token.client_id and r["subject"] == id)}  # fmt: skip
        await super().revoke_token(token)
        if id in self.people:
            self.tell(id)

    def tell(self, id: str) -> None:
        """A person's Telex wakes an app by itself only while that app is let in."""
        rows = [{"client_id": r["client_id"], "expires_at": r["expires_at"]} for r in self.db["refresh"].values() if r["subject"] == id]
        write(self.people[id].state / "apps.json", json.dumps(rows))

    # People

    def lock(self, id: str) -> asyncio.Lock:
        return self.locks.setdefault(id, asyncio.Lock())

    async def move_in(self, user, flow: Flow) -> Person:
        id = str(user.id)
        invited = self.lock(flow.login.invite) if flow.login.invite else contextlib.nullcontext()
        async with invited, self.lock(id):  # two accounts may come with one invitation at once
            if not self.welcomes(user, flow.login.invite):
                raise RuntimeError(f"{id} was removed while they logged in")
            person = self.people.get(id)
            if person and (await person.ended() == "" or person.keeper and await person.ready(20)):
                await flow.client.log_out()  # their Telex works: this login only showed who they are
                flow.client = None
                self.bind(user, flow.login.invite)
                return person
            if person:
                await person.log_out()
                await person.stop()
                setup.drop(person.state / "main.session")
            person = person or self.settle(id, user)
            try:
                await flow.client.disconnect()
                flow.staged.replace(person.state / "main.session")
                flow.client = None
                self.furnish(person)
                self.bind(user, flow.login.invite)
                person.start()
                if not await person.ready():
                    raise RuntimeError(f"the Telex of {id} does not answer")
            except BaseException:
                if not person.about.get("settled"):
                    (person.folder / "leave").touch()  # `look` logs them out and takes everything away
                raise
            person.about["settled"] = True
            write(person.folder / "person.json", json.dumps(person.about))
            return person

    def bind(self, user, code: str) -> None:
        if (invite := self.invitation(code)) and invite["id"] is None:
            write(self.invites / f"{code}.json", json.dumps(invite | {"id": user.id}))

    def settle(self, id: str, user) -> Person:
        folder = self.people_at / id
        for place in (folder, folder / "state"):
            place.mkdir(exist_ok=True, mode=0o700)
        name = f"@{user.username}" if user.username else user.first_name or ""
        write(folder / "person.json", json.dumps({"name": name, "slug": secrets.token_urlsafe(16), "since": int(time.time())}))
        self.people[id] = Person(folder)
        return self.people[id]

    def furnish(self, person: Person) -> None:
        config = setup.config()
        lines = [f"api_id = {json.dumps(config['api_id'])}", f"api_hash = {json.dumps(config['api_hash'])}", 'accounts = ["main"]',
                 f"behind = {json.dumps(f'{self.url}/p/{person.about['slug']}')}"]  # fmt: skip
        lines += [f"{name} = {int(config.get(name, most))}" for name, most in DAILY.items()]
        if self.public:
            lines += ["public = true", "history = false"]  # the past of strangers stays in Telegram
        else:
            lines += ["[history]", f"most_mb = {int(config.get('most_mb', MOST_MB))}"]
        write(person.folder / "telex.toml", "\n".join(lines) + "\n")

    def shut_out(self, id: str) -> None:
        """The apps of this person get 401 and show the QR code again."""
        for table in ("access", "refresh"):
            self.db[table] = {k: r for k, r in self.db[table].items() if r["subject"] != id}
        self.codes = {k: c for k, c in self.codes.items() if c.subject != id}
        self.save()

    async def remove(self, id: str, *, log_out: bool) -> None:
        async with self.lock(id):
            person = self.people.get(id)
            if person is None:
                return
            self.shut_out(id)
            if log_out and not await person.log_out():
                log.warning("%s: Telegram did not close the login yet; the folder stays until it does", id)
                return
            await person.stop()
            await person.web.aclose()
            del self.people[id]
            if person.still_open:
                still_open(id).touch(mode=0o600)  # `telex host remove` waits for the folder to go, and reads this
            shutil.rmtree(person.folder)
            log.warning("%s: left; the login and the messages are deleted here", id)

    async def look(self, id: str) -> None:
        person = self.people[id]
        if person.leaves():
            return await self.remove(id, log_out=True)
        async with self.lock(id):
            why = await person.ended() if person.keeper else ""
            if why and why not in GONE:
                log.warning("%s: Telegram ended the login: %s", id, why)
                self.shut_out(id)
                await person.stop()
        if why in GONE:
            await self.remove(id, log_out=False)

    async def tidy(self) -> None:
        now = time.monotonic()
        for request, login in list(self.pending.items()):
            moving = login.flow and login.flow.moving and not login.flow.moving.done()
            if not moving and (login.until < now or login.flow and now - login.asked > AWAY):
                del self.pending[request]
                if login.flow:
                    await login.flow.close()
        self.codes = {k: c for k, c in self.codes.items() if c.expires_at > time.time()}

    async def wake(self) -> None:
        for person in list(self.people.values()):
            if person.leaves():
                continue
            try:
                self.furnish(person)
                person.start()
                await person.ready(15)  # one after another: all at once they would fight for the processor
            except Exception:
                log.exception("%s: their Telex could not be started", person.id)

    async def run(self) -> None:
        waking = asyncio.create_task(self.wake())
        looked, leaving = 0.0, set()
        try:
            while True:
                every = time.monotonic() - looked > LOOK
                looked = time.monotonic() if every else looked
                now = {id for id, p in self.people.items() if p.leaves()}
                ids = list(self.people) if every else list(now - leaving)
                leaving = now
                for e in await asyncio.gather(self.tidy(), *map(self.look, ids), return_exceptions=True):
                    if isinstance(e, Exception):
                        log.error("a look at the house failed", exc_info=e)
                await asyncio.sleep(2)
        finally:
            waking.cancel()

    async def close(self) -> None:
        for login in self.pending.values():
            if login.flow:
                with contextlib.suppress(Exception):
                    await login.flow.close()
        await asyncio.gather(*(p.stop() for p in self.people.values()))

    # What the browser and the apps ask

    async def login_page(self, request: Request) -> Response:
        id, route = request.path_params["request"], request.path_params["route"]
        login = self.pending.get(id)
        if login is None or login.until < time.monotonic() and not (login.flow and login.flow.moving):
            return self.expired(route)
        cookie = request.cookies.get("telex", "")
        if not login.browser and route == "" and request.method == "GET":
            login.browser = cookie = secrets.token_urlsafe(24)
        if not login.browser or not hmac.compare_digest(cookie.encode(), login.browser.encode()):
            return self.expired(route)
        login.asked = time.monotonic()
        if login.flow is None and login.person is None and route == "":
            if (person := self.known(request)) and await person.ended() == "":
                login.person = person
            else:
                await self.welcome(request, login, request.cookies.get("invite", ""))
        if request.method == "POST":
            return await self.posted(request, login, route)
        if route == "state":
            return self.stands(login)
        if route:
            return Response(status_code=405)
        html, csp = setup_web.page(self.view(login), request.headers.get("accept-language"))
        answer = HTMLResponse(html, headers=CLOSED | {"Content-Security-Policy": csp})
        answer.set_cookie("telex", login.browser, path=f"/login/{id}/", httponly=True, samesite="lax",
                          secure=self.url.startswith("https://"))  # fmt: skip
        return answer

    async def posted(self, request: Request, login: Login, route: str) -> Response:
        if request.headers.get("origin") != self.url or not request.headers.get("content-type", "").startswith("application/json"):
            return Response(status_code=403)
        form = await body_of(request)
        if form is None or not route:
            return Response(status_code=400)
        if login.person and not login.next and route in ("allow", "forget"):
            return await self.answered(request, login, route)
        if login.flow:
            return self.stands(login, setup_web.OUTCOMES[await login.flow.act(route, form)])
        code = str(form.get("invite") or "").strip().rstrip("/").rpartition("/")[2]
        if route != "invite" or login.person or not self.invitation(code):
            return JSONResponse(self.view(login) | {"error": {"code": "invite"}}, 400, headers=CLOSED)
        await self.begin(login, code)
        answer = self.stands(login)
        self.remember(answer, code)
        return answer

    def stands(self, login: Login, status: int = 200) -> Response:
        """How far the login is. The browser that ends it is known from then on."""
        answer = JSONResponse(self.view(login), status, headers=CLOSED)
        if login.flow and login.flow.step == "done" and not login.next and (person := self.people.get(str(login.flow.user.id))):
            login.next = login.flow.next
            self.know(answer, person)
        return answer

    async def welcome(self, request: Request, login: Login, code: str) -> None:
        """Begins the login if this browser has an invitation or needs none."""
        login.visitor = visitor_of(request)
        if self.invitation(code):
            await self.begin(login, code)
        elif self.public:
            open_ = sum(1 for x in self.pending.values() if x.flow and not x.invite and not x.flow.is_final())
            if open_ < MOST_STRANGERS:
                await self.begin(login, "")

    async def answered(self, request: Request, login: Login, route: str) -> Response:
        """The next app of somebody who logged in from this browser before: one press, and no QR code."""
        person = self.known(request)
        if route == "allow" and person and person is login.person:
            login.next = self.let_in(login.client, login.params, person.id)
            return JSONResponse(self.view(login), headers=CLOSED)
        login.person = None
        await self.welcome(request, login, "")
        answer = JSONResponse(self.view(login), headers=CLOSED)
        if person:
            del person.about["browsers"][auth.digest(request.cookies["me"].partition(".")[2])]
            write(person.folder / "person.json", json.dumps(person.about))
        for name in ("me", "invite"):
            answer.delete_cookie(name)
        return answer

    def view(self, login: Login) -> dict:
        if login.flow:
            return login.flow.view()
        about = {"error": None, "hosted": self.about(login) | {"next": login.next}}
        if login.person:
            return about | {"step": "done" if login.next else "allow", "user": {"first_name": login.person.about["name"]}}
        return about | {"step": "crowded" if self.public else "invite"}

    def about(self, login: Login) -> dict:
        return {"host": self.hostname, "app": login.app, "public": self.public, "invited": bool(login.invite)}

    async def begin(self, login: Login, code: str) -> None:
        """Nothing is asked of Telegram before somebody shows an invitation, unless this host is public."""
        login.invite = code
        whose = lambda x: x.invite or x.visitor
        mine = sorted((x for x in self.pending.values() if x.flow and whose(x) == whose(login) and not x.flow.moving),
                      key=lambda x: x.asked)  # fmt: skip
        login.flow = Flow(self, login)
        for old in mine[: max(0, len(mine) + 1 - MOST_PAGES)]:
            old.until = 0
        await login.flow.start()

    def remember(self, answer: Response, code: str) -> None:
        answer.set_cookie("invite", code, max_age=365 * auth.DAY, httponly=True, samesite="lax",
                          secure=self.url.startswith("https://"))  # fmt: skip

    @staticmethod
    def expired(route: str) -> Response:
        if route:
            return JSONResponse({"error": "expired"}, 404, headers=CLOSED)
        return HTMLResponse(auth.PAGE.format("This link has expired: connect Telex again in your app.<br>"
                                             "Ссылка устарела: подключите Telex в приложении ещё раз."), 400, headers=CLOSED)  # fmt: skip

    async def front(self, request: Request) -> Response:
        code = request.path_params.get("code", "")
        if code and not self.invitation(code):
            return HTMLResponse(auth.PAGE.format("This invitation is not valid any more.<br>Это приглашение больше не действует."), 404,
                                headers=CLOSED)  # fmt: skip
        accept, here = request.headers.get("accept", ""), f"{self.url}/i/{code}" if code else self.url
        if "text/markdown" in accept or "text/html" not in accept:
            return self.for_agents(here if code else "")
        nonce = secrets.token_urlsafe(16)
        lang = setup_web.choose_language(request.headers.get("accept-language"))
        text = (Path(__file__).parent / "host_page.html").read_text("utf-8").replace("{{lang}}", lang).replace("{{kind}}", "public" if self.public else "invited")
        csp = f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'"
        text = text.replace("{{nonce}}", nonce).replace("{{address}}", f"{self.url}/mcp").replace("{{here}}", here)
        text = text.replace("{{quoted}}", quote(f"{self.url}/mcp", safe=""))
        answer = HTMLResponse(text, headers=CLOSED | {"Content-Security-Policy": csp})
        if code:
            self.remember(answer, code)
        return answer

    def for_agents(self, invitation: str) -> Response:
        """The same page for a program: a browser always asks for HTML."""
        text = (Path(__file__).parent / "host_agent.md").read_text("utf-8")
        first = (f"- Open {invitation} in the user's own browser (`open`, `xdg-open` or `start`). It remembers the invitation, which the\n"
                 "  login needs. The link is personal: give it to nobody.\n")  # fmt: skip
        if not invitation:
            first = "" if self.public else ("- This server lets in only invited people. Ask the user for their invitation link and open it in their own\n"
                                            "  browser first; without it the login page asks for the link.\n")  # fmt: skip
        text = text.replace("{{invited}}", first).replace("{{address}}", f"{self.url}/mcp")
        text = text.replace("{{host}}", self.hostname)
        return Response(text, media_type="text/markdown", headers=CLOSED | {"Vary": "Accept"})

    async def words(self, request: Request) -> Response:
        """The pages that a directory asks for: help, privacy and terms."""
        config, name = setup.config(), request.url.path.strip("/")
        if not self.public:
            return Response(status_code=404)
        lang = request.query_params.get("lang")
        lang = lang if lang in ("ru", "en") else setup_web.choose_language(request.headers.get("accept-language"))
        text = (Path(__file__).parent / "host_words.html").read_text("utf-8")
        head, *parts = re.split(r"<!-- (\w+ \w+) -->\n", text)
        body = dict(zip(parts[::2], parts[1::2], strict=True))[f"{name} {lang}"]
        nonce = secrets.token_urlsafe(16)
        known = {"nonce": nonce, "lang": lang, "other": "en" if lang == "ru" else "ru", "page": name, "address": f"{self.url}/mcp",
                 "operator": config["operator"], "contact": config["contact"],
                 "messages": str(config.get("most_messages", limits.MESSAGES)),
                 "strangers": str(config.get("most_strangers", limits.STRANGERS))} | TO[lang]  # fmt: skip
        text = re.sub(r"\{\{(\w+)\}\}", lambda m: html.escape(known[m[1]]), head.replace("{{body}}", body))
        csp = f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'"
        return HTMLResponse(text, headers={**CLOSED, "Cache-Control": "public, max-age=300", "Content-Security-Policy": csp})

    async def mcp(self, request: Request) -> Response:
        token = request.user.access_token
        person = self.people.get(token.subject)
        if person is None:
            return JSONResponse({"error": "this person has left"}, 401)
        grant = token.model_copy(update={"token": hashlib.sha256(token.token.encode()).hexdigest()})
        said = base64.urlsafe_b64encode(grant.model_dump_json().encode()).decode()
        return await passed(person, request, "/mcp", {"authorization": f"Bearer {said}"})

    async def file(self, request: Request) -> Response:
        slug, token = request.path_params["slug"], request.path_params["token"]
        for person in list(self.people.values()):
            if hmac.compare_digest(person.about["slug"].encode(), slug.encode()) and re.fullmatch(r"[\w-]{43}", token, re.ASCII):
                return await passed(person, request, f"/f/{token}", {})
        return JSONResponse({"error": "expired"}, 404)


def visitor_of(request: Request) -> str:
    """The address of a browser as the proxy before this program tells it. One home has a whole /64 of IPv6."""
    try:
        at = ipaddress.ip_address(request.client.host if request.client else "")
    except ValueError:
        return "?"
    return str(at if at.version == 4 else ipaddress.ip_network((at, 64), strict=False))


def invitation(folder: Path, code: str) -> dict | None:
    path = folder / f"{code}.json"
    return json.loads(path.read_text()) if re.fullmatch(r"[\w-]{22}", code, re.ASCII) and path.exists() else None


TO = {"en": {"to_help": "Help", "to_privacy": "Privacy", "to_terms": "Terms", "to_other": "Русский"},
      "ru": {"to_help": "Помощь", "to_privacy": "Конфиденциальность", "to_terms": "Условия", "to_other": "English"}}  # fmt: skip
CLOSED = setup_web.HEADERS


async def body_of(request: Request) -> dict | None:
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > setup_web.MOST_BYTES:
            return None
    try:
        form = json.loads(body or b"{}")
    except ValueError:
        return None
    return form if isinstance(form, dict) else None


async def passed(person: Person, request: Request, path: str, more: dict[str, str]) -> Response:
    """The request goes on to this person's Telex, and its answer comes back as it is written."""
    head = {k: v for k, v in request.headers.items() if k not in HOP | {"authorization", "cookie"}} | more
    body = request.stream() if request.method in ("POST", "PUT") else None
    if not await listens(person):
        return JSONResponse({"error": "Telex is starting: try again in a minute"}, 503, {"Retry-After": "30"})
    ask = person.web.build_request(request.method, path, headers=head, content=body)
    try:
        answer = await person.web.send(ask, stream=True)
    except httpx.HTTPError as e:
        log.warning("%s: no answer: %s", person.id, type(e).__name__)
        return JSONResponse({"error": "Telex went away: it may have done what was asked, so look before you repeat"}, 502)
    except ClientDisconnect:
        return Response(status_code=499)  # nobody reads it

    async def parts():
        try:
            async for part in answer.aiter_raw():
                yield part
        finally:
            await answer.aclose()

    back = StreamingResponse(parts(), answer.status_code)
    back.raw_headers = [(k.lower(), v) for k, v in answer.headers.raw if k.lower().decode() not in HOP]
    return back


async def listens(person: Person, patience: float = 30) -> bool:
    """A Telex that is being started again opens its socket after some seconds."""
    until = time.monotonic() + patience
    while True:
        with contextlib.suppress(OSError):
            _, writer = await asyncio.open_unix_connection(str(person.state / "web.sock"))
            writer.close()
            return True
        if time.monotonic() > until:
            return False
        await asyncio.sleep(0.3)


def app_of(house: House) -> Starlette:
    url, resource = AnyHttpUrl(house.url), AnyHttpUrl(f"{house.url}/mcp")
    guarded = RequireAuthMiddleware(Route("/mcp", house.mcp, methods=["GET", "POST", "DELETE"]).app, [],
                                    build_resource_metadata_url(resource))  # fmt: skip

    @contextlib.asynccontextmanager
    async def lifespan(_):
        work = asyncio.create_task(house.run())
        yield
        work.cancel()
        await asyncio.wait({work})
        await house.close()

    return Starlette(
        routes=[
            *create_auth_routes(house, url, client_registration_options=ClientRegistrationOptions(enabled=True)),
            *create_protected_resource_routes(resource, [url], resource_name="Telex"),
            Route("/mcp", guarded, methods=["GET", "POST", "DELETE"]),
            Route("/login/{request}/{route:path}", house.login_page, methods=["GET", "POST"]),
            Route("/p/{slug}/f/{token}", house.file, methods=["GET", "PUT"]),
            Route("/", house.front, methods=["GET"]),
            Route("/i/{code}", house.front, methods=["GET"]),
            *(Route(f"/{name}", house.words, methods=["GET"]) for name in ("help", "privacy", "terms")),
        ],
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=[house.hostname]),
            Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(ProviderTokenVerifier(house))),
        ],
        lifespan=lifespan,
    )


def serve() -> None:
    import uvicorn

    if os.name == "nt":
        raise SystemExit("`telex host` needs Linux or macOS")
    config = setup.config()
    if "host_url" not in config:
        raise SystemExit("say at which address first: telex host https://ADDRESS")
    if config.get("public") and not (config.get("operator") and config.get("contact")):
        raise SystemExit(f"a public host says who runs it: put operator and contact into {server.CONFIG}")
    os.umask(0o077)
    server.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (server.STATE / "host.lock").open("w") as lock:
        try:
            locks.hold(lock)
        except BlockingIOError:
            raise SystemExit("`telex host serve` runs already") from None
        sealed.KEY = key_of_house(server.STATE)
        house = House(config["host_url"], server.STATE)
        uvicorn.run(app_of(house), host="127.0.0.1", port=config.get("port", 8766), access_log=False,
                    timeout_graceful_shutdown=20)  # fmt: skip


def key_of_house(state: Path) -> bytes:
    """Kept apart from the logins it opens. Made once: a new one would log everybody out."""
    path = Path(setup.config().get("key_file") or server.CONFIG.with_name("telex-host.key")).expanduser()
    if path.exists():
        key = path.read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise SystemExit(f"{path} is not a key of `telex host`")
        return bytes.fromhex(key)
    if any((state / "people").glob("*/state/main.session")):
        raise SystemExit(f"{path} is gone, and without it nobody's login opens: put it back from your copy")
    path.parent.mkdir(parents=True, exist_ok=True)
    write(path, secrets.token_hex(32) + "\n")
    return bytes.fromhex(path.read_text().strip())


# The commands of the owner of the house


def invitations() -> dict[str, dict]:
    folder = server.STATE / "invites"
    return {f.stem: json.loads(f.read_text()) for f in sorted(folder.glob("*.json"))} if folder.exists() else {}


def show() -> None:
    for code, invite in invitations().items():
        folder = server.STATE / "people" / str(invite["id"])
        if (folder / "person.json").exists():
            about = json.loads((folder / "person.json").read_text())
            size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) >> 20
            state = f"{about['name']} ({invite['id']})  since {time.strftime('%Y-%m-%d', time.localtime(about['since']))}  {size} MB"
        else:
            state = "not here now"
        print(f"{invite['name']}: {state}  {setup.config().get('host_url', '')}/i/{code}")
    invited = {str(i["id"]) for i in invitations().values()}
    for path in sorted((server.STATE / "people").glob("*/person.json")):
        if path.parent.name not in invited:
            about = json.loads(path.read_text())
            size = sum(f.stat().st_size for f in path.parent.rglob("*") if f.is_file()) >> 20
            print(f"{path.parent.name}: {about['name']}  since {time.strftime('%Y-%m-%d', time.localtime(about['since']))}  {size} MB")


def invite(name: str) -> None:
    if "host_url" not in setup.config():
        raise SystemExit("say at which address first: telex host https://ADDRESS")
    if name in (i["name"] for i in invitations().values()):
        raise SystemExit(f"{name} is invited already: telex host people")
    folder, code = server.STATE / "invites", secrets.token_urlsafe(16)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    write(folder / f"{code}.json", json.dumps({"name": name, "id": None}, ensure_ascii=False))
    print(f"Send this link to {name} and to nobody else: it lets in the first Telegram account that comes with it.\n"
          f"{setup.config()['host_url']}/i/{code}")  # fmt: skip


def remove(name: str) -> None:
    found = {code: i for code, i in invitations().items() if i["name"] == name}
    if not found and name.isdigit() and (server.STATE / "people" / name / "person.json").exists():
        return take_away(name, name)  # came to a public host without an invitation
    if not found:
        raise SystemExit(f"nobody here is called {name}: telex host people")
    [(code, invite)] = found.items()
    folder = server.STATE / "people" / str(invite["id"])
    others = [c for c, i in invitations().items() if invite["id"] and i["id"] == invite["id"]]
    for c in {code, *others}:
        (server.STATE / "invites" / f"{c}.json").unlink()
    if invite["id"] and folder.exists():
        return take_away(name, folder.name)
    print(f"{name} is not invited any more")


def still_open(id: str) -> Path:
    return server.STATE / f"still_open_{id}"


def take_away(name: str, id: str) -> None:
    folder = server.STATE / "people" / id
    still_open(id).unlink(missing_ok=True)
    (folder / "leave").touch(mode=0o600)
    for _ in range(60):
        if not folder.exists():
            if still_open(id).exists():
                still_open(id).unlink()
                raise SystemExit(f"{name}: everything of theirs is deleted here, but they are NOT logged out of Telegram: the key of "
                                 "this login is lost. Ask them to end the session Telex in Telegram, Settings > Devices")  # fmt: skip
            print(f"{name}: logged out of Telegram, and everything of theirs is deleted")
            return
        time.sleep(1)
    raise SystemExit(f"{name} has no access any more, but is not logged out of Telegram yet: "
                     "`telex host serve` does that as soon as it runs and reaches Telegram")  # fmt: skip


def address(url: str) -> None:
    if not re.fullmatch(r"https://[\w.-]+(:\d+)?/?", url, re.ASCII):
        raise SystemExit("an address looks like this: https://telex.example.com")
    if "api_id" not in setup.config():
        raise SystemExit(f"put api_id and api_hash of the app into {server.CONFIG} first: https://my.telegram.org")
    setup.put("host_url", url.rstrip("/"))
    print("Next: telex host serve, and telex host invite NAME for each person")


def main(words: list[str]) -> None:
    match words:
        case ["serve"]:
            serve()
        case ["people"]:
            show()
        case ["invite", name]:
            invite(name)
        case ["remove", name]:
            remove(name)
        case [url] if "://" in url:
            address(url)
        case _:
            raise SystemExit("telex host https://ADDRESS | serve | people | invite NAME | remove NAME")
