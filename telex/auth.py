import hashlib
import hmac
import html
import json
import os
import secrets
import time
from pathlib import Path

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pyotp import random_base32
from pyotp.totp import TOTP
from starlette.responses import HTMLResponse, RedirectResponse

DAY = 86400
PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Telex</title><style>body{{font:17px system-ui;max-width:400px;margin:40px auto;
padding:0 16px}}input,button{{font:inherit;width:100%;padding:10px;margin:6px 0;
box-sizing:border-box}}</style><h1>Telex</h1><p>{}</p>"""
FORM = """<form method=post><input type=hidden name=req value="{}">
<input name=password type=password placeholder=Password autocomplete=current-password required>
<input name=totp inputmode=numeric placeholder="6-digit code" autocomplete=one-time-code required>
<button>Allow</button></form>"""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def scrambled(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26).hex()


def enrol(state: Path, password: str) -> str:
    """Writes down who may open the door from outside; gives the address for an authenticator app."""
    secret, salt = random_base32(), secrets.token_bytes(16)
    path = state / "owner.json"
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump({"totp_secret": secret, "password_scrypt": f"{salt.hex()}${scrambled(password, salt)}"}, f)
    return TOTP(secret).provisioning_uri("Telegram", issuer_name="Telex")


def plain(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "pair"}


class Door:
    """The apps that were let in, and their tokens. Who may let them in is decided by what is built on it."""

    def __init__(self, url: str, state: Path):
        self.url, self.path = url, state / "oauth.json"
        self.db = json.loads(self.path.read_text()) if self.path.exists() else {}
        for table in ("clients", "access", "refresh"):
            self.db.setdefault(table, {})
        self.pending, self.codes = {}, {}

    def save(self) -> None:
        for table in ("access", "refresh"):
            rows = self.db[table].items()
            self.db[table] = {k: v for k, v in rows if v["expires_at"] > time.time()}
        tmp = self.path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.db, f)
        tmp.replace(self.path)

    async def get_client(self, client_id):
        raw = self.db["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info) -> None:
        self.db["clients"][client_info.client_id] = client_info.model_dump(mode="json")
        self.save()

    async def authorize(self, client, params) -> str:
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        request = secrets.token_urlsafe(24)
        self.pending[request] = (now + 600, client.client_id, params)
        return f"{self.url}/login?req={request}"

    def issue(self, client_id, scopes, resource, subject="owner") -> OAuthToken:
        access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), int(time.time())
        grant = {"client_id": client_id, "scopes": scopes, "resource": resource, "subject": subject,
                 "pair": secrets.token_hex(8)}  # fmt: skip
        self.db["access"][digest(access)] = {**grant, "expires_at": now + DAY}
        self.db["refresh"][digest(refresh)] = {**grant, "expires_at": now + 90 * DAY}
        self.save()
        return OAuthToken(access_token=access, expires_in=DAY, refresh_token=refresh,
                          scope=" ".join(scopes) or None)  # fmt: skip

    async def load_authorization_code(self, client, authorization_code):
        code = self.codes.get(authorization_code)
        good = code and code.client_id == client.client_id and code.expires_at > time.time()
        return code if good else None

    async def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "code already used")
        c = authorization_code
        return self.issue(client.client_id, c.scopes, c.resource, c.subject)

    async def load_refresh_token(self, client, refresh_token):
        row = self.db["refresh"].get(digest(refresh_token))
        good = row and row["client_id"] == client.client_id and row["expires_at"] > time.time()
        return RefreshToken(token=refresh_token, **plain(row)) if good else None

    async def exchange_refresh_token(self, client, refresh_token, scopes) -> OAuthToken:
        if not set(scopes) <= set(refresh_token.scopes) or (
            "read_only" in refresh_token.scopes and scopes and "read_only" not in scopes
        ):
            raise TokenError("invalid_scope", "a refresh cannot widen access")
        if self.db["refresh"].pop(digest(refresh_token.token), None) is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return self.issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource,
                          refresh_token.subject)  # fmt: skip

    async def load_access_token(self, token):
        row = self.db["access"].get(digest(token))
        return AccessToken(token=token, **plain(row)) if row and row["expires_at"] > time.time() else None

    async def revoke_token(self, token) -> None:
        rows = [self.db[table].pop(digest(token.token), {}) for table in ("access", "refresh")]
        if pair := next((r["pair"] for r in rows if r.get("pair")), None):
            for table in ("access", "refresh"):
                self.db[table] = {k: r for k, r in self.db[table].items() if r.get("pair") != pair}
        self.save()

    async def exchange_identity_assertion(self, client, params):
        raise TokenError("unsupported_grant_type", "not supported")

    def let_in(self, client_id: str, params, subject: str) -> str:
        """The address that takes the browser back to the app, with a code for it."""
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=params.scopes or [], expires_at=time.time() + 300,
            client_id=client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri, resource=params.resource, subject=subject,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        )  # fmt: skip
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)


class Owner(Door):
    def __init__(self, url: str, state: Path):
        super().__init__(url, state)
        if not (state / "owner.json").exists():
            raise SystemExit("nobody may come in from outside yet: telex remote " + url)
        self.owner = json.loads((state / "owner.json").read_text())
        self.failures, self.last = [], 0

    def check(self, password: str, code: str) -> bool:
        now = time.time()
        self.failures = [t for t in self.failures if t > now - 3600]
        if len(self.failures) >= 8:
            return False
        totp, step = TOTP(self.owner["totp_secret"]), int(now // 30)
        hit = [c for c in (step - 1, step, step + 1)
               if c > self.last and hmac.compare_digest(totp.generate_otp(c), code)]  # fmt: skip
        salt, want = self.owner["password_scrypt"].split("$")
        got = scrambled(password, bytes.fromhex(salt))
        if hit and hmac.compare_digest(got, want):
            self.last = hit[0]
            return True
        self.failures.append(now)
        return False

    async def login(self, request):
        form = await request.form() if request.method == "POST" else request.query_params
        req = str(form.get("req", ""))
        until, client_id, params = self.pending.get(req, (0, "", None))
        if until < time.time():
            return HTMLResponse(PAGE.format("This link has expired: connect again"), 400)
        client, note = await self.get_client(client_id), ""
        if request.method == "POST":
            if self.check(str(form.get("password", "")), str(form.get("totp", "")).strip()):
                del self.pending[req]
                return RedirectResponse(self.let_in(client_id, params, "owner"), 302)
            note = "Wrong password or code. "
        who = html.escape(client.client_name or client_id if client else client_id)
        where = html.escape(params.redirect_uri.host or "")
        text = f"{note}<b>{who}</b> asks for access to your Telegram. The answer goes to {where}."
        headers = {"Cache-Control": "no-store", "X-Frame-Options": "DENY"}
        return HTMLResponse(PAGE.format(text) + FORM.format(html.escape(req)), headers=headers)
