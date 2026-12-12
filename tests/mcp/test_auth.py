"""Stateless login links, stateless DCR with caps, and TOTP-first auth."""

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
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


async def _asgi_async(
    app,
    method: str,
    path: str,
    *,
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
        "client": ("127.0.0.1", 50000),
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

    await app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


def _asgi(app, method: str, path: str, **kwargs):
    return asyncio.run(_asgi_async(app, method, path, **kwargs))


def _register(
    app,
    name: str = "c",
    *,
    redirect_uris: list[str] | None = None,
    scope: str | None = None,
) -> tuple[int, dict]:
    doc: dict = {
        "client_name": name,
        "redirect_uris": redirect_uris if redirect_uris is not None else [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if scope is not None:
        doc["scope"] = scope
    status, _, raw = _asgi(
        app,
        "POST",
        "/register",
        body=json.dumps(doc).encode(),
        headers={"content-type": "application/json"},
    )
    return status, json.loads(raw) if raw.startswith(b"{") else {}


def _start_authorize(app, client_id: str) -> tuple[int, str, str | None]:
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        }
    )
    status, headers, _ = _asgi(app, "GET", f"/authorize?{query}")
    loc = headers.get("location", "")
    req = parse_qs(urlsplit(loc).query).get("req", [None])[0]
    return status, loc, req


def _post_login(app, req: str, password: str, totp: str):
    body = urlencode({"req": req, "password": password, "totp": totp}).encode()
    return _asgi(
        app,
        "POST",
        "/login",
        body=body,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


def _post_token(app, params: dict[str, str]) -> tuple[int, dict]:
    status, _, raw = _asgi(
        app,
        "POST",
        "/token",
        body=urlencode(params).encode(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    return status, json.loads(raw)


@pytest.fixture()
def oauth_env(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "CONFIG", tmp_path / "config")
    monkeypatch.setattr(auth, "STATE", tmp_path / "state")
    secret = pyotp.random_base32()
    auth.setup_owner(PASS, secret)
    server = telex_mcp.build(URL)
    app = telex_mcp.http_app(server, URL, 8765)
    return app, server._auth_server_provider, secret


@pytest.mark.parametrize(
    "bad_req", ["", "no-dot", "abc.🔥", "🔥.abc", "a.b.c"], ids=range(5)
)
def test_malformed_and_non_ascii_req_return_400(oauth_env, bad_req):
    app, _, _ = oauth_env
    assert _asgi(app, "GET", f"/login?{urlencode({'req': bad_req})}")[0] == 400
    assert _post_login(app, bad_req, PASS, "000000")[0] == 400


def test_stateless_login_survives_flood_and_blocks_replay(oauth_env):
    app, _, secret = oauth_env
    _, owner = _register(app, "owner")
    _, _, owner_req = _start_authorize(app, owner["client_id"])
    assert owner_req is not None

    attackers = [_register(app, f"a{i}")[1]["client_id"] for i in range(8)]
    for cid in attackers:
        for _ in range(10):
            assert _start_authorize(app, cid)[0] == 302

    assert _post_login(app, f"{owner_req}x", PASS, pyotp.TOTP(secret).now())[0] == 400
    status, headers, _ = _post_login(app, owner_req, PASS, pyotp.TOTP(secret).now())
    assert status == 302 and "code=" in headers["location"]
    assert _post_login(app, owner_req, PASS, pyotp.TOTP(secret).now())[0] == 400


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"name": "x" * (1024 * 1024)}, 413),
        (
            {
                "redirect_uris": [
                    f"https://c{i}.example/cb"
                    for i in range(auth.MAX_REDIRECT_URIS + 1)
                ]
            },
            400,
        ),
        (
            {"redirect_uris": ["https://c.example/" + "a" * auth.MAX_REDIRECT_URI_LEN]},
            400,
        ),
        ({"scope": "s" * (auth.MAX_SCOPE_LEN + 1)}, 400),
    ],
)
def test_dcr_rejects_oversized_payloads_and_metadata(oauth_env, kwargs, expected):
    app, _, _ = oauth_env
    assert _register(app, **kwargs)[0] == expected


def test_stateless_dcr_persists_on_token_and_refreshes_after_restart(oauth_env):
    app, provider, secret = oauth_env
    status, owner = _register(app, "owner-" + "x" * 200)
    assert status == 201
    assert len(owner["client_name"]) == auth.MAX_CLIENT_NAME_LEN
    assert not provider.path.exists() and not provider.db["clients"]

    junk_ids = [_register(app, f"junk-{i}")[1]["client_id"] for i in range(50)]
    assert not provider.path.exists() and not provider.db["clients"]

    auth_st, _, req = _start_authorize(app, owner["client_id"])
    assert auth_st == 302 and req is not None
    login_st, login_hdrs, _ = _post_login(app, req, PASS, pyotp.TOTP(secret).now())
    assert login_st == 302
    code = parse_qs(urlsplit(login_hdrs["location"]).query)["code"][0]

    tok_st, tok = _post_token(
        app,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": owner["client_id"],
            "client_secret": owner["client_secret"],
            "code_verifier": VERIFIER,
        },
    )
    assert tok_st == 200 and "access_token" in tok and "refresh_token" in tok
    persisted = json.loads(provider.path.read_text())["clients"]
    assert list(persisted) == [owner["client_id"]]

    restarted = telex_mcp.http_app(telex_mcp.build(URL), URL, 8765)
    assert _start_authorize(restarted, junk_ids[0])[0] == 400
    ref_st, ref = _post_token(
        restarted,
        {
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": owner["client_id"],
            "client_secret": owner["client_secret"],
        },
    )
    assert ref_st == 200 and "access_token" in ref


def test_wrong_login_flood_never_delays_owner_or_runs_scrypt(oauth_env, monkeypatch):
    app, _, secret = oauth_env
    _, client = _register(app, "owner")
    _, _, req = _start_authorize(app, client["client_id"])
    assert req is not None

    scrypt_calls = 0
    real_check = auth.check_password

    def counting_check(password: str, stored: str) -> bool:
        nonlocal scrypt_calls
        scrypt_calls += 1
        return real_check(password, stored)

    monkeypatch.setattr(auth, "check_password", counting_check)
    hdrs = {"content-type": "application/x-www-form-urlencoded"}
    bad_body = urlencode({"req": req, "password": "wrong", "totp": "000000"}).encode()
    unicode_body = urlencode({"req": req, "password": "wrong", "totp": "🔥"}).encode()
    good_body = urlencode(
        {"req": req, "password": PASS, "totp": pyotp.TOTP(secret).now()}
    ).encode()

    async def flood_with_owner() -> tuple[float, list[int], int]:
        t0 = time.monotonic()
        tasks = [
            _asgi_async(app, "POST", "/login", body=bad_body, headers=hdrs)
            for _ in range(50)
        ]
        tasks.append(
            _asgi_async(app, "POST", "/login", body=unicode_body, headers=hdrs)
        )
        tasks.append(_asgi_async(app, "POST", "/login", body=good_body, headers=hdrs))
        res = await asyncio.gather(*tasks)
        return time.monotonic() - t0, [r[0] for r in res[:-1]], res[-1][0]

    elapsed, bad_statuses, owner_status = asyncio.run(flood_with_owner())
    assert bad_statuses == [400] * 51
    assert owner_status == 302
    assert scrypt_calls == 1
    assert elapsed < 2.0


def test_totp_advances_on_wrong_password_and_never_locks_owner(oauth_env, monkeypatch):
    app, provider, secret = oauth_env
    _, client = _register(app, "owner")
    _, _, req = _start_authorize(app, client["client_id"])
    assert req is not None

    t0 = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: t0)
    totp = pyotp.TOTP(secret)
    code_now = totp.at(int(t0))
    assert _post_login(app, req, "wrong-pass", code_now)[0] == 400
    assert provider.last_totp == int(t0 // totp.interval)
    assert _post_login(app, req, PASS, code_now)[0] == 400

    monkeypatch.setattr(auth.time, "time", lambda: t0 + 30)
    owner_st, owner_hdrs, _ = _post_login(app, req, PASS, totp.at(int(t0 + 30)))
    assert owner_st == 302 and "code=" in owner_hdrs["location"]


def test_prune_preserves_legacy_active_and_recent_clients(oauth_env):
    app, provider, _ = oauth_env
    now = int(time.time())
    old_ts = now - auth.CLIENT_IDLE_TTL - 60
    ids = []
    for i in range(4):
        _, info = _register(app, f"c{i}")
        cid = info["client_id"]
        ids.append(cid)
        decoded = provider._decode_client(cid)
        assert decoded is not None
        provider.db["clients"][cid] = decoded.model_dump(mode="json")
    for cid in ids[:3]:
        provider.db["clients"][cid]["last_used_at"] = old_ts
    provider.db["access"]["tok-a"] = {
        "client_id": ids[0],
        "scopes": [],
        "resource": None,
        "subject": "owner",
        "expires_at": now + 3600,
    }
    provider.db["refresh"]["tok-r"] = {
        "client_id": ids[1],
        "scopes": [],
        "resource": None,
        "subject": "owner",
        "expires_at": now + 3600,
    }
    provider.db["access"]["tok-expired"] = {
        "client_id": ids[3],
        "scopes": [],
        "resource": None,
        "subject": "owner",
        "expires_at": now - 60,
    }
    auth.write_private(provider.path, provider.db)

    reloaded = telex_mcp.build(URL)
    reloaded_app = telex_mcp.http_app(reloaded, URL, 8765)
    reloaded._auth_server_provider.save()
    persisted = json.loads(provider.path.read_text())["clients"]
    assert ids[0] in persisted
    assert ids[1] in persisted
    assert ids[2] not in persisted
    assert ids[3] in persisted
    assert _start_authorize(reloaded_app, ids[3])[0] == 302
