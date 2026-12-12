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
    monkeypatch.setattr(auth, "GLOBAL_FAILURE_DELAY", 0)
    monkeypatch.delenv("TG_MCP_TRUST_PROXY", raising=False)
    secret = pyotp.random_base32()
    auth.setup_owner(PASS, secret)
    server = telex_mcp.build(URL)
    app = telex_mcp.http_app(server, URL, 8765)
    return app, server._auth_server_provider, secret


def test_login_lockout_loopback_exemption_and_global_password_cap(
    oauth_env, monkeypatch
):
    app, provider, secret = oauth_env
    _, _, attacker_client = _register(app, "127.0.0.2", "attacker")
    _, _, owner_client = _register(app, "127.0.0.3", "owner")

    _, _, req = _start_authorize(app, "127.0.0.1", attacker_client["client_id"])
    assert req is not None
    statuses = [
        _post_login(app, "127.0.0.1", req, "wrong-pass", "000000")[0] for _ in range(4)
    ]
    assert statuses == [200, 200, 400, 400]

    for _ in range(auth.MAX_FAILURES_PER_HOUR - auth.MAX_LOGIN_ATTEMPTS_PER_REQUEST):
        _, _, next_req = _start_authorize(
            app, "127.0.0.1", attacker_client["client_id"]
        )
        assert next_req is not None
        _post_login(app, "127.0.0.1", next_req, "wrong-pass", "000000")

    _, _, owner_req = _start_authorize(app, "127.0.0.1", owner_client["client_id"])
    assert owner_req is not None
    owner_status, owner_headers, _ = _post_login(
        app, "127.0.0.1", owner_req, PASS, pyotp.TOTP(secret).now()
    )
    assert owner_status == 302
    assert "code=" in owner_headers["location"]

    provider.last_totp = 0
    for _ in range(auth.MAX_FAILURES_PER_HOUR):
        provider.check_owner("wrong-pass", "000000", ip="127.0.0.2")
    assert not provider.check_owner(PASS, pyotp.TOTP(secret).now(), ip="127.0.0.2")
    assert provider.check_owner(PASS, pyotp.TOTP(secret).now(), ip="127.0.0.3")

    monkeypatch.setenv("TG_MCP_TRUST_PROXY", "1")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(auth, "GLOBAL_FAILURE_DELAY", 1.0)
    monkeypatch.setattr(auth.asyncio, "sleep", fake_sleep)
    provider.global_failures.clear()
    provider.last_totp = 0
    for i in range(auth.MAX_FAILURES_PER_HOUR + 2):
        _, _, req_i = _start_authorize(app, "127.0.0.1", attacker_client["client_id"])
        assert req_i is not None
        st, hdrs, _ = _asgi(
            app,
            "POST",
            "/login",
            ip="127.0.0.1",
            body=urlencode(
                {"req": req_i, "password": "wrong-pass", "totp": f"{i:06d}"}
            ).encode(),
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "x-forwarded-for": f"2001:db8::{i}",
            },
        )
        assert st == 200 and "location" not in hdrs
    assert len(provider.global_failures) == auth.MAX_FAILURES_PER_HOUR + 2
    assert sleeps == [1.0, 1.0, 1.0]

    _, _, owner_req2 = _start_authorize(app, "127.0.0.1", owner_client["client_id"])
    assert owner_req2 is not None
    owner_st2, owner_hdrs2, _ = _post_login(
        app, "127.0.0.1", owner_req2, PASS, pyotp.TOTP(secret).now()
    )
    assert owner_st2 == 302 and "code=" in owner_hdrs2["location"]
    assert sleeps == [1.0, 1.0, 1.0]

    provider.last_totp = 0
    code = pyotp.TOTP(secret).now()
    for i in range(auth.MAX_FAILURES_PER_HOUR):
        assert not provider.check_owner("wrong-pass", code, ip=f"2001:db8:1::{i}")
    assert not provider.check_owner(PASS, code, ip="2001:db8:1::99")


@pytest.mark.parametrize(
    ("env", "peer", "headers", "expected"),
    [
        (None, "127.0.0.1", {"x-forwarded-for": "203.0.113.5"}, "127.0.0.1"),
        (None, "127.0.0.1", {"cf-connecting-ip": "203.0.113.5"}, "127.0.0.1"),
        ("0", "127.0.0.1", {"x-forwarded-for": "203.0.113.5"}, "127.0.0.1"),
        ("cloudflare", "127.0.0.1", {"cf-connecting-ip": "203.0.113.5"}, "203.0.113.5"),
        ("cloudflare", "::1", {"cf-connecting-ip": "2001:db8::7"}, "2001:db8::7"),
        ("cloudflare", "127.0.0.1", {"x-forwarded-for": "203.0.113.5"}, "127.0.0.1"),
        ("cloudflare", "127.0.0.2", {"cf-connecting-ip": "203.0.113.5"}, "127.0.0.2"),
        ("1", "127.0.0.1", {"x-forwarded-for": "9.9.9.9, 203.0.113.5"}, "203.0.113.5"),
        ("1", "127.0.0.2", {"x-forwarded-for": "203.0.113.5"}, "127.0.0.2"),
        (
            "10.0.0.1",
            "10.0.0.1",
            {"x-forwarded-for": "198.51.100.4, 10.0.0.1"},
            "198.51.100.4",
        ),
    ],
)
def test_client_ip_respects_trusted_proxy_config(
    monkeypatch, env, peer, headers, expected
):
    if env is None:
        monkeypatch.delenv("TG_MCP_TRUST_PROXY", raising=False)
    else:
        monkeypatch.setenv("TG_MCP_TRUST_PROXY", env)
    scope = {
        "client": (peer, 12345),
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
    }
    assert auth.client_ip(scope) == expected


def test_dcr_rate_limit_ignores_invalid_posts_and_evicts_unauth_clients(
    oauth_env, monkeypatch
):
    app, provider, _ = oauth_env
    for _ in range(auth.MAX_REGISTRATIONS_PER_HOUR):
        bad_status, _, _ = _asgi(
            app,
            "POST",
            "/register",
            ip="127.0.0.1",
            body=b"{}",
            headers={"content-type": "application/json"},
        )
        assert bad_status == 400
    for i in range(auth.MAX_REGISTRATIONS_PER_HOUR + 2):
        assert _register(app, "127.0.0.1", f"loopback-{i}")[0] == 201

    monkeypatch.setenv("TG_MCP_TRUST_PROXY", "cloudflare")
    cf_payload = json.dumps(
        {
            "client_name": "cf",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }
    ).encode()
    cf_statuses = [
        _asgi(
            app,
            "POST",
            "/register",
            ip="127.0.0.1",
            body=cf_payload,
            headers={
                "content-type": "application/json",
                "cf-connecting-ip": "203.0.113.10",
            },
        )[0]
        for _ in range(auth.MAX_REGISTRATIONS_PER_HOUR + 2)
    ]
    assert cf_statuses.count(201) == auth.MAX_REGISTRATIONS_PER_HOUR
    assert cf_statuses.count(429) == 2
    assert (
        _asgi(
            app,
            "POST",
            "/register",
            ip="127.0.0.1",
            body=cf_payload,
            headers={
                "content-type": "application/json",
                "cf-connecting-ip": "203.0.113.11",
            },
        )[0]
        == 201
    )
    monkeypatch.delenv("TG_MCP_TRUST_PROXY", raising=False)

    opt_status, _, _ = _asgi(
        app,
        "OPTIONS",
        "/register",
        ip="127.0.0.1",
        headers={
            "origin": "https://client.example",
            "access-control-request-method": "POST",
        },
    )
    assert opt_status == 200

    for i in range(auth.MAX_CLIENTS - len(provider.db["clients"])):
        assert _register(app, "127.0.0.1", f"ok{i}")[0] == 201
    assert _register(app, "127.0.0.1", "evicts-unauth")[0] == 201
    assert len(json.loads(provider.path.read_text())["clients"]) == auth.MAX_CLIENTS

    now = int(time.time())
    for row in provider.db["clients"].values():
        row["authorized_at"] = now
    assert _register(app, "10.0.1.2", "legit-over-cap")[0] == 201
    assert _register(app, "10.0.1.3", "evicts-latest-unauth")[0] == 201
    assert len(json.loads(provider.path.read_text())["clients"]) == auth.MAX_CLIENTS + 1


def test_legacy_and_active_clients_preserved_across_prune(oauth_env):
    app, provider, _ = oauth_env
    ids = [_register(app, f"10.1.0.{i}", f"c{i}")[2]["client_id"] for i in range(4)]
    old_ts = int(time.time()) - auth.CLIENT_IDLE_TTL - 60
    for cid in ids[:3]:
        provider.db["clients"][cid]["last_used_at"] = old_ts
    provider.db["clients"][ids[3]].pop("last_used_at", None)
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
    provider.db["access"]["tok-expired"] = {
        "client_id": ids[3],
        "scopes": [],
        "resource": None,
        "subject": "owner",
        "expires_at": int(time.time()) - 60,
    }
    auth.write_private(provider.path, provider.db)

    reloaded = telex_mcp.build(URL)
    reloaded_app = telex_mcp.http_app(reloaded, URL, 8765)
    assert _register(reloaded_app, "10.1.1.1", "trigger-save")[0] == 201
    persisted = json.loads(provider.path.read_text())["clients"]
    assert ids[0] in persisted
    assert ids[1] in persisted
    assert ids[2] not in persisted
    assert ids[3] in persisted

    auth_status, loc, req = _start_authorize(reloaded_app, "127.0.0.1", ids[3])
    assert auth_status == 302
    assert "/login?req=" in loc and req is not None


def test_pending_logins_evict_oldest_and_ip_buckets_bounded(oauth_env):
    app, provider, _ = oauth_env
    _, _, attacker = _register(app, "127.0.0.2", "attacker")
    _, _, owner = _register(app, "127.0.0.3", "owner")
    _, _, owner_req = _start_authorize(app, "127.0.0.3", owner["client_id"])
    assert owner_req is not None

    for _ in range(auth.MAX_PENDING_LOGINS):
        status, _, req = _start_authorize(app, "127.0.0.2", attacker["client_id"])
        assert status == 302 and req is not None
    assert owner_req in provider.pending
    assert len(provider.pending) <= auth.MAX_PENDING_LOGINS

    status, loc, next_owner_req = _start_authorize(app, "127.0.0.3", owner["client_id"])
    assert status == 302
    assert "/login?req=" in loc and next_owner_req is not None

    for i in range(auth.MAX_TRACKED_IPS + 20):
        provider.check_owner("wrong", "000000", ip=f"10.2.{i // 256}.{i % 256}")
    assert len(provider.failures) == auth.MAX_TRACKED_IPS
