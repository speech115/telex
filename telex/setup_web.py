"""The loopback HTTP side of `telex setup`: one page, its state and its actions.

Only the person's own browser tab can drive it. The server listens on
127.0.0.1 alone, every path starts with a random token, the Host header must
name this server (a DNS-rebinding site cannot), and an action is a POST with
a JSON body from the page's own origin. Responses are never cached and never
send a Referer, so the token does not leave the tab.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import re
import secrets
import socket
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from importlib import resources
from typing import TYPE_CHECKING, Any, cast

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.types import Receive, Scope, Send

if TYPE_CHECKING:
    from .setup import Flow, Outcome

LOOPBACK = "127.0.0.1"
MOST_BYTES = 16 * 1024
OUTCOMES: dict[Outcome, int] = {"ok": 200, "invalid": 400, "conflict": 409, "unknown": 404, "failed": 500}
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}


@functools.cache
def _template() -> str:
    return resources.files("telex").joinpath("setup_page.html").read_text("utf-8")


def choose_language(accept_language: str | None) -> str:
    """Russian if the browser puts it first, English otherwise."""
    if not accept_language:
        return "en"
    ranked: list[tuple[float, int, str]] = []
    for index, part in enumerate(accept_language.split(",")):
        tag, _, params = part.strip().partition(";")
        weight = re.search(r"q=([0-9.]+)", params)
        try:
            quality = float(weight.group(1)) if weight else 1.0
        except ValueError:
            quality = 0.0
        if tag and quality > 0:
            ranked.append((-quality, index, tag.strip().lower()))
    if not ranked:
        return "en"
    return "ru" if min(ranked)[2].startswith("ru") else "en"


def page(view: dict[str, Any], accept_language: str | None) -> tuple[str, str]:
    """The login page that shows `view`, and the Content-Security-Policy to send with it."""
    nonce = secrets.token_urlsafe(16)
    values = {
        "nonce": nonce,
        "lang": choose_language(accept_language),
        "state": json.dumps(view, ensure_ascii=False).replace("<", "\\u003c"),
    }
    csp = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; "
        f"style-src 'nonce-{nonce}'; img-src data:; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return PLACEHOLDER.sub(lambda match: values[match[1]], _template()), csp


@dataclass
class Site:
    flow: Flow
    token: str
    port: int
    asked: float = field(default_factory=time.monotonic)
    final_delivered: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def origin(self) -> str:
        return f"http://{LOOPBACK}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.origin}/{self.token}/"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = await self.respond(Request(scope, receive))
        response.headers.update(HEADERS)
        final = self.flow.is_final() and isinstance(response, HTMLResponse | JSONResponse)
        await response(scope, receive, send)
        if final:
            self.final_delivered.set()

    async def respond(self, request: Request) -> Response:
        token, slash, route = request.url.path.removeprefix("/").partition("/")
        if (request.client is None or request.client.host != LOOPBACK or request.headers.get("host") != f"{LOOPBACK}:{self.port}"
                or not slash or not secrets.compare_digest(token.encode(), self.token.encode())):  # fmt: skip
            return Response(status_code=403)
        self.asked = time.monotonic()
        if request.method != ("GET" if route in ("", "state") else "POST"):
            return Response(status_code=405)
        if route == "":
            return self._page(request)
        if route == "state":
            return JSONResponse(self.flow.view())
        if request.headers.get("origin", self.origin) != self.origin:
            return Response(status_code=403)
        if not request.headers.get("content-type", "").startswith("application/json"):
            return Response(status_code=415)
        body = b""
        async for part in request.stream():
            body += part
            if len(body) > MOST_BYTES:
                return Response(status_code=413)
        try:
            form = json.loads(body or b"{}")
        except ValueError:
            form = None
        if not isinstance(form, dict):
            return Response(status_code=400)
        outcome = await self.flow.act(route, cast("dict[str, Any]", form))
        return JSONResponse(self.flow.view(), OUTCOMES[outcome])

    def _page(self, request: Request) -> Response:
        html, csp = page(self.flow.view(), request.headers.get("accept-language"))
        return HTMLResponse(html, headers={"Content-Security-Policy": csp})


@contextlib.asynccontextmanager
async def serve(flow: Flow) -> AsyncGenerator[Site]:
    """Serve `flow` on a free loopback port until the block exits."""
    import uvicorn

    with socket.create_server((LOOPBACK, 0)) as door:
        site = Site(flow, secrets.token_urlsafe(24), door.getsockname()[1])
        web = uvicorn.Server(uvicorn.Config(
            site, http="h11", ws="none", lifespan="off", log_config=None, access_log=False, server_header=False,
            h11_max_incomplete_event_size=MOST_BYTES, timeout_graceful_shutdown=2,
        ))  # fmt: skip
        serving = asyncio.create_task(web.serve([door]))
        try:
            yield site
        finally:
            web.should_exit = True
            await serving
