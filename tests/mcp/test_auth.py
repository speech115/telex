"""Per-IP login throttling, pending caps, and bounded Dynamic Client Registration."""

import asyncio
import json
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pyotp
import pytest

import telex_mcp
from telex_mcp import auth

URL = "http://127.0.0.1:8765"
REDIRECT = "https://client.example/cb"
PASS = "correct-horse-battery-staple"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def _asgi(
    app,
    method: str,
    path: str,
    *,
    ip: str = "127.0.0.2",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(path)
    req_headers = {"host": "127.0.0.1:8765", **(headers or {})}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode(),
        "query_string": parsed.query.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in req_headers.items()],
        "client": (ip, 50000),
        "server": ("127.0.0.1", 8765),
    }
    sent = False
    status = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
            for k, v in msg.get("headers", ()):
                resp_headers[k.decode("latin1").lower()] = v.decode("latin1")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    asyncio.run(app(scope, receive, send))
    return status, resp_headers, b"".join(chunks)


def _register(app, ip: str, name: str = "c") -> tuple[int, dict[str, str], dict]:
    payload = json.dumps(
        {
            "client_name": name,
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }
    ).encode()
    status, headers, raw = _asgi(
        app,
        "POST",
        "/register",
        ip=ip,
        body=payload,
        headers={"content-type": "application/json"},
    )
    return status, headers, json.loads(raw)


def _start_authorize(app, ip: str, client_id: str) -> tuple[int, str, str | None]:
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        }
    )
    status, headers, _ = _asgi(app, "GET", f"/authorize?{query}", ip=ip)
    loc = headers.get("location", "")
    req = parse_qs(urlsplit(loc).query).get("req", [None])[0]
    return status, loc, req


def _post_login(app, ip: str, req: str, password: str, totp: str):
    body = urlencode({"req": req, "password": password, "totp": totp}).encode()
    return _asgi(
        app,
        "POST",
        "/login",
        ip=ip,
        body=body,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


@pytest.fixture()
def oauth_env(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "CONFIG", tmp_path / "config")
    monkeypatch.setattr(auth, "STATE", tmp_path / "state")
    monkeypatch.delenv("TG_MCP_TRUST_PROXY", raising=False)
    secret = pyotp.random_base32()
    auth.setup_owner(PASS, secret)
    server = telex_mcp.build(URL)
    app = telex_mcp.http_app(server, URL, 8765)
    return app, server._auth_server_provider, secret


def test_per_ip_lockout_isolation_and_request_invalidation(oauth_env):
    app, _, secret = oauth_env
    _, _, attacker_client = _register(app, "127.0.0.2", "attacker")
    _, _, owner_client = _register(app, "127.0.0.3", "owner")

    _, _, req = _start_authorize(app, "127.0.0.2", attacker_client["client_id"])
    assert req is not None
    statuses = [
        _post_login(app, "127.0.0.2", req, "wrong-pass", "000000")[0] for _ in range(4)
    ]
    assert statuses == [200, 200, 400, 400]

    for _ in range(auth.MAX_FAILURES_PER_HOUR - auth.MAX_LOGIN_ATTEMPTS_PER_REQUEST):
        _, _, next_req = _start_authorize(
            app, "127.0.0.2", attacker_client["client_id"]
        )
        assert next_req is not None
        _post_login(app, "127.0.0.2", next_req, "wrong-pass", "000000")

    _, _, locked_req = _start_authorize(app, "127.0.0.2", attacker_client["client_id"])
    assert locked_req is not None
    locked_status, _, _ = _post_login(
        app, "127.0.0.2", locked_req, PASS, pyotp.TOTP(secret).now()
    )
    assert locked_status == 200

    _, _, owner_req = _start_authorize(app, "127.0.0.3", owner_client["client_id"])
    assert owner_req is not None
    owner_status, owner_headers, _ = _post_login(
        app, "127.0.0.3", owner_req, PASS, pyotp.TOTP(secret).now()
    )
    assert owner_status == 302
    assert "code=" in owner_headers["location"]


@pytest.mark.parametrize(
    ("env", "peer", "xff", "expected"),
    [
        (None, "127.0.0.1", "203.0.113.5", "127.0.0.1"),
        ("0", "127.0.0.1", "203.0.113.5", "127.0.0.1"),
        ("1", "127.0.0.1", "9.9.9.9, 203.0.113.5", "203.0.113.5"),
        ("1", "127.0.0.2", "203.0.113.5", "127.0.0.2"),
        ("10.0.0.1", "10.0.0.1", "198.51.100.4, 10.0.0.1", "198.51.100.4"),
    ],
)
def test_client_ip_respects_trusted_proxy_config(monkeypatch, env, peer, xff, expected):
    if env is None:
        monkeypatch.delenv("TG_MCP_TRUST_PROXY", raising=False)
    else:
        monkeypatch.setenv("TG_MCP_TRUST_PROXY", env)
    scope = {"client": (peer, 12345), "headers": [(b"x-forwarded-for", xff.encode())]}
    assert auth.client_ip(scope) == expected


def test_dcr_rate_limit_and_max_clients_cap(oauth_env):
    app, provider, _ = oauth_env
    results = [_register(app, "127.0.0.2", f"c{i}") for i in range(25)]
    accepted = [s for s, _, _ in results if s == 201]
    limited = [s for s, _, _ in results if s == 429]
    assert len(accepted) == auth.MAX_REGISTRATIONS_PER_HOUR
    assert len(limited) == 25 - auth.MAX_REGISTRATIONS_PER_HOUR

    opt_status, _, _ = _asgi(
        app,
        "OPTIONS",
        "/register",
        ip="127.0.0.2",
        headers={
            "origin": "https://client.example",
            "access-control-request-method": "POST",
        },
    )
    assert opt_status == 200

    for i in range(auth.MAX_CLIENTS - auth.MAX_REGISTRATIONS_PER_HOUR):
        status, _, _ = _register(app, f"10.0.0.{i + 1}", f"ok{i}")
        assert status == 201

    cap_status, _, cap_body = _register(app, "10.0.1.1", "overflow")
    assert cap_status == 400
    assert cap_body["error"] == "invalid_client_metadata"
    persisted = json.loads(provider.path.read_text())
    assert len(persisted["clients"]) == auth.MAX_CLIENTS


def test_stale_client_pruning_preserves_active_tokens(oauth_env):
    app, provider, _ = oauth_env
    ids = [_register(app, f"10.1.0.{i}", f"c{i}")[2]["client_id"] for i in range(4)]
    old_ts = int(time.time()) - auth.CLIENT_IDLE_TTL - 60
    for cid in ids[:3]:
        provider.db["clients"][cid]["last_used_at"] = old_ts
    provider.db["access"]["tok-a"] = {
        "client_id": ids[0],
        "scopes": [],
        "resource": None,
        "subject": "owner",
        "expires_at": int(time.time()) + 3600,
    }
    provider.db["refresh"]["tok-r"] = {
        "client_id": ids[1],
        "scopes": [],
        "resource": None,
        "subject": "owner",
        "expires_at": int(time.time()) + 3600,
    }
    provider.save()
    persisted = json.loads(provider.path.read_text())["clients"]
    assert set(persisted) == {ids[0], ids[1], ids[3]}


def test_pending_logins_and_ip_buckets_are_bounded(oauth_env):
    app, provider, _ = oauth_env
    _, _, client = _register(app, "127.0.0.2", "c")
    for _ in range(auth.MAX_PENDING_LOGINS):
        status, _, req = _start_authorize(app, "127.0.0.2", client["client_id"])
        assert status == 302 and req is not None
    status, loc, _ = _start_authorize(app, "127.0.0.2", client["client_id"])
    assert status == 302
    assert "error=temporarily_unavailable" in loc

    for i in range(auth.MAX_TRACKED_IPS + 20):
        provider.check_owner("wrong", "000000", ip=f"10.2.{i // 256}.{i % 256}")
    assert len(provider.failures) == auth.MAX_TRACKED_IPS
