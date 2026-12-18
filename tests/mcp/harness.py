"""A live telex-mcp for SDK-client tests over stateless streamable HTTP with OAuth,
backed by tests/mcp/fake-tg on a free local port."""

import contextlib
import logging
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx2
import pyotp
import uvicorn
from mcp.client.streamable_http import streamable_http_client
from mcp_types import Request
from pydantic import TypeAdapter

import telex_mcp
from mcp import Client
from telex_mcp import auth, outbox, tools

FAKE_TG = str(Path(__file__).resolve().parent / "fake-tg")
TMP = Path(tempfile.mkdtemp())
os.environ["TG_MCP_WORKER"] = "0"
os.environ["TG_FAKE_LOG"] = str(TMP / "tg.log")
os.environ.setdefault("TG_MCP_EVENTS_POLL_S", "3600")
for noisy in ("httpx2", "mcp"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
RAW = TypeAdapter(dict[str, Any])
_live = None


def live():
    """The one server of this test process, started on first use."""
    global _live
    if _live is None:
        _live = Live()
    return _live


def stop_live() -> None:
    """Shut down the background uvicorn server so its loop does not leak."""
    global _live
    if _live is not None:
        _live.close()
        _live = None


class Live:
    def __init__(self):
        auth.CONFIG, auth.STATE = TMP / "config", TMP / "state"
        tools.TG, tools.MEDIA_DIR, outbox.OUTBOX = (
            FAKE_TG,
            TMP / "media",
            TMP / "outbox",
        )
        auth.setup_owner("x" * 20, pyotp.random_base32())
        tools._dialogs = (0.0, [])
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.server = telex_mcp.build(self.url)
        self.uvicorn = uvicorn.Server(
            uvicorn.Config(
                telex_mcp.http_app(self.server, self.url, port),
                host="127.0.0.1",
                port=port,
                log_level="warning",
            )
        )
        self._thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self._thread.start()
        while not self.uvicorn.started:
            time.sleep(0.01)
        while tools._dialogs[0] == 0.0:
            time.sleep(0.01)

    def close(self) -> None:
        self.uvicorn.should_exit = True
        self._thread.join(timeout=5)

    def token(self, client_id: str, scopes: list[str] | None = None) -> str:
        return self.server._auth_server_provider.issue(
            client_id, scopes or [], None
        ).access_token

    @contextlib.asynccontextmanager
    async def client(
        self,
        mode: str,
        client_id: str = "test-client",
        *,
        query: str = "",
        scopes: list[str] | None = None,
        bearer_token: str | None = None,
        **kwargs,
    ):
        """SDK client: `legacy` speaks 2025-11-25, `auto` discovers 2026-07-28."""
        tok = (
            bearer_token if bearer_token is not None else self.token(client_id, scopes)
        )
        headers = {"Authorization": f"Bearer {tok}"}
        endpoint = f"{self.url}/mcp?{query}" if query else f"{self.url}/mcp"
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
            async with Client(
                streamable_http_client(endpoint, http_client=http),
                mode=mode,
                **kwargs,
            ) as c:
                yield c


def tg_calls() -> list[str]:
    """Every fake-tg argv since the last reset, one string each."""
    log = Path(os.environ["TG_FAKE_LOG"])
    return log.read_text().splitlines() if log.exists() else []


def reset_tg_calls() -> None:
    """Clear logged calls and seed dialog cache with 'Anna Smith' (3003)."""
    live()
    Path(os.environ["TG_FAKE_LOG"]).unlink(missing_ok=True)
    tools._dialogs = (time.time(), [{"id": 3003, "name": "Anna Smith", "kind": "user"}])


def request(method: str, name_param: str | None = None, **params) -> Request:
    """Ad-hoc Request for an extension method not wrapped by the SDK client."""
    cls = type(
        "ExtensionRequest", (Request[dict[str, Any], str],), {"name_param": name_param}
    )
    return cls(method=method, params=params)
