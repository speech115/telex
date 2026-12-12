"""OAuth for one owner: connectors register, owner logs in via password + TOTP."""

import asyncio
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    IdentityAssertionParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

CONFIG = Path(os.environ.get("TG_MCP_CONFIG", "~/.config/tg-mcp")).expanduser()
STATE = Path(os.environ.get("TG_MCP_STATE", "~/.local/state/tg-mcp")).expanduser()
ACCESS_TTL = 24 * 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
LOGIN_TTL = 600
MAX_FAILURES_PER_HOUR = 8
GLOBAL_FAILURE_DELAY = 1.0
MAX_LOGIN_ATTEMPTS_PER_REQUEST = 3
MAX_PENDING_LOGINS = 64
MAX_PENDING_PER_CLIENT = 8
MAX_TRACKED_IPS = 1024
MAX_REGISTRATIONS_PER_HOUR = 10
MAX_CLIENTS = 32
CLIENT_IDLE_TTL = 30 * 24 * 3600
_LOOPBACK = frozenset({"127.0.0.1", "::1"})


def client_ip(scope: Mapping[str, Any]) -> str:
    """Verified client IP; trusts proxy headers only when TG_MCP_TRUST_PROXY allows."""
    client = scope.get("client")
    peer = client[0] if client else "unknown"
    raw = os.environ.get("TG_MCP_TRUST_PROXY", "").strip()
    if not raw or raw.lower() in {"0", "false", "no", "off"}:
        return peer
    if raw.lower() == "cloudflare":
        if peer not in _LOOPBACK:
            return peer
        for key, value in scope.get("headers", ()):
            if key.lower() == b"cf-connecting-ip":
                ip = value.decode("latin1").strip()
                if ip:
                    return ip
        return peer
    trusted = (
        _LOOPBACK
        if raw.lower() in {"1", "true", "yes", "on"}
        else {p.strip() for p in raw.split(",") if p.strip()}
    )
    if peer not in trusted:
        return peer
    xff = [
        p.strip()
        for key, value in scope.get("headers", ())
        if key.lower() == b"x-forwarded-for"
        for p in value.decode("latin1").split(",")
        if p.strip()
    ]
    for ip in reversed(xff):
        if ip not in trusted:
            return ip
    return xff[0] if xff else peer


def _recent_hits(
    buckets: dict[str, list[float]], ip: str, cutoff: float
) -> list[float]:
    recent = [t for t in buckets.get(ip, ()) if t > cutoff]
    if recent:
        buckets[ip] = recent
    else:
        buckets.pop(ip, None)
    return recent


def _record_hit(
    buckets: dict[str, list[float]], ip: str, now: float, recent: list[float]
) -> None:
    buckets.pop(ip, None)
    recent.append(now)
    buckets[ip] = recent
    while len(buckets) > MAX_TRACKED_IPS:
        buckets.pop(next(iter(buckets)))


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return (
        salt.hex()
        + "$"
        + hashlib.scrypt(
            password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26
        ).hex()
    )


def check_password(password: str, stored: str) -> bool:
    salt, expected = stored.split("$")
    actual = hashlib.scrypt(
        password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=1, maxmem=2**26
    ).hex()
    return hmac.compare_digest(actual, expected)


def write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    tmp.replace(path)


def setup_owner(password: str, totp: str) -> None:
    """Store the owner's password hash and TOTP secret (base32 or otpauth:// URI)."""
    import pyotp

    secret = (
        pyotp.parse_uri(totp).secret
        if totp.startswith("otpauth://")
        else totp.replace(" ", "").upper()
    )
    pyotp.TOTP(secret).now()
    if len(password) < 16:
        raise SystemExit("password too short")
    write_private(
        CONFIG / "owner.json",
        {"password_scrypt": hash_password(password), "totp_secret": secret},
    )


class OwnerProvider:
    """State: registered clients and hashed tokens persist in STATE/oauth.json.

    Pending logins and codes live in memory, so a restart only forces an unfinished
    sign-in to start over."""

    def __init__(self, issuer: str):
        self.issuer = issuer.rstrip("/")
        self.owner = json.loads((CONFIG / "owner.json").read_text())
        self.path = STATE / "oauth.json"
        self.db = json.loads(self.path.read_text()) if self.path.exists() else {}
        for table in ("clients", "access", "refresh"):
            self.db.setdefault(table, {})
        now = int(time.time())
        for row in self.db["clients"].values():
            if "last_used_at" not in row:
                row["last_used_at"] = now
                row.setdefault("authorized_at", now)
        self.pending: dict[str, tuple[float, str, AuthorizationParams, int]] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.failures: dict[str, list[float]] = {}
        self.totp_failures: list[float] = []
        self.global_failures: list[float] = []
        self.registrations: dict[str, list[float]] = {}
        self.last_totp = 0

    def _active_client_ids(self) -> set[str]:
        return {
            v["client_id"]
            for table in ("access", "refresh")
            for v in self.db[table].values()
        }

    def _prune(self, now: float) -> None:
        for table in ("access", "refresh"):
            self.db[table] = {
                k: v for k, v in self.db[table].items() if v["expires_at"] > now
            }
        active = self._active_client_ids()
        cutoff = now - CLIENT_IDLE_TTL
        self.db["clients"] = {
            cid: row
            for cid, row in self.db["clients"].items()
            if cid in active or row.get("last_used_at", now) > cutoff
        }

    def save(self) -> None:
        self._prune(time.time())
        write_private(self.path, self.db)

    def can_register(self, ip: str) -> bool:
        if ip in _LOOPBACK or ip == "unknown":
            return True
        recent = _recent_hits(self.registrations, ip, time.time() - 3600)
        return len(recent) < MAX_REGISTRATIONS_PER_HOUR

    def record_registration(self, ip: str) -> None:
        if ip in _LOOPBACK or ip == "unknown":
            return
        now = time.time()
        recent = _recent_hits(self.registrations, ip, now - 3600)
        _record_hit(self.registrations, ip, now, recent)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.db["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        now = time.time()
        self._prune(now)
        if (
            client_info.client_id not in self.db["clients"]
            and len(self.db["clients"]) >= MAX_CLIENTS
        ):
            active = self._active_client_ids()
            victim = min(
                (
                    cid
                    for cid, row in self.db["clients"].items()
                    if cid not in active and "authorized_at" not in row
                ),
                key=lambda cid: self.db["clients"][cid].get("last_used_at", 0),
                default=None,
            )
            if victim is not None:
                del self.db["clients"][victim]
        row = client_info.model_dump(mode="json")
        row["last_used_at"] = int(now)
        self.db["clients"][client_info.client_id] = row
        self.save()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        same_client = [k for k, v in self.pending.items() if v[1] == client.client_id]
        while len(same_client) >= MAX_PENDING_PER_CLIENT:
            self.pending.pop(same_client.pop(0), None)
        while len(self.pending) >= MAX_PENDING_LOGINS:
            self.pending.pop(next(iter(self.pending)))
        request_id = secrets.token_urlsafe(24)
        self.pending[request_id] = (now + LOGIN_TTL, client.client_id, params, 0)
        return f"{self.issuer}/login?req={request_id}"

    async def load_authorization_code(
        self, client, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self.codes.get(authorization_code)
        if (
            code
            and code.client_id == client.client_id
            and code.expires_at > time.time()
        ):
            return code
        return None

    def issue(
        self, client_id: str, scopes: list[str], resource: str | None
    ) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        grant = {
            "client_id": client_id,
            "scopes": scopes,
            "resource": resource,
            "subject": "owner",
        }
        self.db["access"][digest(access)] = {**grant, "expires_at": now + ACCESS_TTL}
        self.db["refresh"][digest(refresh)] = {**grant, "expires_at": now + REFRESH_TTL}
        if client_id in self.db["clients"]:
            self.db["clients"][client_id]["last_used_at"] = now
            self.db["clients"][client_id]["authorized_at"] = now
        self.save()
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes) or None,
        )

    async def exchange_authorization_code(
        self, client, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self.issue(
            client.client_id, authorization_code.scopes, authorization_code.resource
        )

    async def load_refresh_token(
        self, client, refresh_token: str
    ) -> RefreshToken | None:
        row = self.db["refresh"].get(digest(refresh_token))
        if (
            row
            and row["client_id"] == client.client_id
            and row["expires_at"] > time.time()
        ):
            return RefreshToken(token=refresh_token, **row)
        return None

    async def exchange_refresh_token(
        self, client, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if self.db["refresh"].pop(digest(refresh_token.token), None) is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return self.issue(
            client.client_id, scopes or refresh_token.scopes, refresh_token.resource
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.db["access"].get(digest(token))
        now = time.time()
        if row and row["expires_at"] > now:
            client = self.db["clients"].get(row["client_id"])
            if client is not None:
                client["last_used_at"] = int(now)
            return AccessToken(token=token, **row)
        return None

    async def revoke_token(self, token) -> None:
        self.db["access"].pop(digest(token.token), None)
        self.db["refresh"].pop(digest(token.token), None)
        self.save()

    async def exchange_identity_assertion(
        self,
        client: OAuthClientInformationFull,
        params: IdentityAssertionParams,
    ) -> OAuthToken:
        raise TokenError(
            "unsupported_grant_type",
            "The JWT bearer grant is not supported by this authorization server",
        )

    def check_owner(self, password: str, code: str, ip: str = "unknown") -> bool:
        now = time.time()
        cutoff = now - 3600
        self.totp_failures = [t for t in self.totp_failures if t > cutoff]
        self.global_failures = [t for t in self.global_failures if t > cutoff]
        if len(self.totp_failures) >= MAX_FAILURES_PER_HOUR:
            self.global_failures.append(now)
            return False
        recent = _recent_hits(self.failures, ip, cutoff)
        if (
            ip not in _LOOPBACK
            and ip != "unknown"
            and len(recent) >= MAX_FAILURES_PER_HOUR
        ):
            self.global_failures.append(now)
            return False
        import pyotp

        totp = pyotp.TOTP(self.owner["totp_secret"])
        counter = int(now // totp.interval)
        matched = next(
            (
                c
                for c in (counter - 1, counter, counter + 1)
                if c > self.last_totp
                and hmac.compare_digest(totp.generate_otp(c), code.strip())
            ),
            None,
        )
        if matched is not None:
            if check_password(password, self.owner["password_scrypt"]):
                self.last_totp = matched
                return True
            self.totp_failures.append(now)
        self.global_failures.append(now)
        if ip not in _LOOPBACK and ip != "unknown":
            _record_hit(self.failures, ip, now, recent)
        return False

    async def login(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else {}
        request_id = str(form.get("req") or request.query_params.get("req", ""))
        entry = self.pending.get(request_id)
        if not entry or entry[0] < time.time():
            self.pending.pop(request_id, None)
            return HTMLResponse(
                page("Ссылка входа устарела. Начни подключение заново."),
                status_code=400,
            )
        expires_at, client_id, params, attempts = entry
        client = await self.get_client(client_id)
        name = html.escape(client.client_name or client_id if client else client_id)
        target = html.escape(params.redirect_uri.host or str(params.redirect_uri))
        error = ""
        if request.method == "POST":
            if self.check_owner(
                str(form.get("password", "")),
                str(form.get("totp", "")),
                client_ip(request.scope),
            ):
                del self.pending[request_id]
                code = secrets.token_urlsafe(32)
                self.codes[code] = AuthorizationCode(
                    code=code,
                    scopes=params.scopes or [],
                    expires_at=time.time() + CODE_TTL,
                    client_id=client_id,
                    code_challenge=params.code_challenge,
                    redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=(
                        params.redirect_uri_provided_explicitly
                    ),
                    resource=params.resource,
                    subject="owner",
                )
                return RedirectResponse(
                    construct_redirect_uri(
                        str(params.redirect_uri), code=code, state=params.state
                    ),
                    status_code=302,
                )
            if (
                len(self.global_failures) >= MAX_FAILURES_PER_HOUR
                and GLOBAL_FAILURE_DELAY > 0
            ):
                await asyncio.sleep(GLOBAL_FAILURE_DELAY)
            attempts += 1
            if attempts >= MAX_LOGIN_ATTEMPTS_PER_REQUEST:
                self.pending.pop(request_id, None)
                return HTMLResponse(
                    page("Слишком много попыток. Начни подключение заново."),
                    status_code=400,
                )
            self.pending[request_id] = (expires_at, client_id, params, attempts)
            error = "<p class=err>Неверный пароль или код.</p>"
        return HTMLResponse(
            page(
                f"""
<h1>Telex — доступ к Telegram</h1>
<p><b>{name}</b> просит доступ к твоему Telegram через Telex. """
                f"""После входа ответ уйдёт на <b>{target}</b>.</p>
{error}
<form method=post action="/login">
<input type=hidden name=req value="{html.escape(request_id)}">
<label>Логин<input name=username autocomplete=username value=owner readonly></label>
<label>Пароль<input name=password type=password autocomplete=current-password"""
                """ required></label>
<label>Код<input name=totp inputmode=numeric autocomplete=one-time-code """
                """pattern="[0-9]{{6}}" required></label>
<button>Разрешить</button>
</form>"""
            ),
            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
        )


def page(body: str) -> str:
    return (
        """<!doctype html><html lang=ru><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Telex</title>
<style>body{font:16px -apple-system,system-ui,sans-serif;max-width:420px;"""
        """margin:40px auto;padding:0 16px}
label{display:block;margin:12px 0}input{display:block;width:100%;font-size:17px;"""
        """padding:10px;box-sizing:border-box}
button{font-size:17px;padding:12px;width:100%}.err{color:#b00}</style>"""
        f"{body}</html>"
    )
