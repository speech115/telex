"""OAuth for one owner: connectors register, owner logs in via password + TOTP."""

import hashlib
import hmac
import html
import json
import math
import os
import secrets
import time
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


def _parse_static_scopes(entry: dict[str, Any]) -> list[str] | None:
    from . import scoping

    valid_toolsets = frozenset(scoping.ALL_TOOLSETS) | {"all"}
    scopes: list[str] = []
    raw_scopes = entry.get("scopes")
    if raw_scopes is not None:
        if not isinstance(raw_scopes, list):
            return None
        for item in raw_scopes:
            s = str(item).strip().lower()
            if not s:
                continue
            if s.startswith("toolset:"):
                if s.removeprefix("toolset:") not in valid_toolsets:
                    return None
            elif not scoping._is_telex_scope(s):
                return None
            scopes.append(s)
    raw_toolsets = entry.get("toolsets")
    if raw_toolsets is not None:
        if not isinstance(raw_toolsets, list):
            return None
        for item in raw_toolsets:
            ts = str(item).strip().lower()
            if not ts:
                continue
            if ts not in valid_toolsets:
                return None
            scopes.append(f"toolset:{ts}")
    if entry.get("read_only"):
        scopes.append("read_only")
    return scopes or ["read_only"]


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
        self.db.setdefault("revoked_static", [])
        self.pending: dict[str, tuple[float, str, AuthorizationParams]] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.failures: list[float] = []
        self.last_totp = 0
        self._static_cache: tuple[Path, int, int, dict[str, Any]] | None = None

    def save(self) -> None:
        now = time.time()
        for table in ("access", "refresh"):
            self.db[table] = {
                k: v for k, v in self.db[table].items() if v["expires_at"] > now
            }
        write_private(self.path, self.db)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.db["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.db["clients"][client_info.client_id] = client_info.model_dump(mode="json")
        self.save()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        request_id = secrets.token_urlsafe(24)
        self.pending[request_id] = (now + LOGIN_TTL, client.client_id, params)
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
        from . import scoping

        next_scopes = scopes or refresh_token.scopes
        old_toolsets, old_ro = scoping._parse_token_scopes(refresh_token.scopes)
        new_toolsets, new_ro = scoping._parse_token_scopes(next_scopes)
        if not (new_toolsets <= old_toolsets) or (old_ro and not new_ro):
            raise TokenError(
                "invalid_scope", "refresh token cannot expand effective scopes"
            )
        if self.db["refresh"].pop(digest(refresh_token.token), None) is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return self.issue(client.client_id, next_scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        hashed = digest(token)
        row = self.db["access"].get(hashed)
        if row and row["expires_at"] > time.time():
            return AccessToken(token=token, **row)
        return self._load_static_token(token, hashed)

    def _read_static_tokens(self) -> dict[str, Any]:
        path = CONFIG / "tokens.json"
        try:
            st = path.stat()
        except OSError:
            self._static_cache = None
            return {}
        if (
            self._static_cache is not None
            and self._static_cache[0] == path
            and self._static_cache[1] == st.st_mtime_ns
            and self._static_cache[2] == st.st_size
        ):
            return self._static_cache[3]
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            self._static_cache = (path, st.st_mtime_ns, st.st_size, {})
            return {}
        tokens = data.get("tokens") if isinstance(data, dict) else None
        parsed = tokens if isinstance(tokens, dict) else {}
        self._static_cache = (path, st.st_mtime_ns, st.st_size, parsed)
        return parsed

    def _load_static_token(self, raw_token: str, hashed: str) -> AccessToken | None:
        if hashed in self.db.get("revoked_static", ()):
            return None
        entry = self._read_static_tokens().get(hashed)
        if not isinstance(entry, dict):
            return None
        expires_at = entry.get("expires_at")
        parsed_expiry: int | None = None
        if expires_at is not None:
            if isinstance(expires_at, bool):
                return None
            try:
                exp_float = float(expires_at)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(exp_float) or exp_float <= time.time():
                return None
            parsed_expiry = int(exp_float)

        scopes = _parse_static_scopes(entry)
        if scopes is None:
            return None
        name = str(entry.get("name") or "static")
        return AccessToken(
            token=raw_token,
            client_id=f"static:{name}:{hashed[:16]}",
            scopes=scopes,
            expires_at=parsed_expiry,
            resource=entry.get("resource"),
            subject="owner",
        )

    async def revoke_token(self, token) -> None:
        hashed = digest(token.token)
        removed = self.db["access"].pop(hashed, None) is not None
        removed = (self.db["refresh"].pop(hashed, None) is not None) or removed
        if not removed and hashed in self._read_static_tokens():
            revoked = list(self.db.get("revoked_static", ()))
            if hashed not in revoked:
                revoked.append(hashed)
            self.db["revoked_static"] = revoked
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

    def check_owner(self, password: str, code: str) -> bool:
        now = time.time()
        self.failures = [t for t in self.failures if t > now - 3600]
        if len(self.failures) >= MAX_FAILURES_PER_HOUR:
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
        if matched is not None and check_password(
            password, self.owner["password_scrypt"]
        ):
            self.last_totp = matched
            return True
        self.failures.append(now)
        return False

    async def login(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else {}
        request_id = str(form.get("req") or request.query_params.get("req", ""))
        entry = self.pending.get(request_id)
        if not entry or entry[0] < time.time():
            return HTMLResponse(
                page("Ссылка входа устарела. Начни подключение заново."),
                status_code=400,
            )
        _, client_id, params = entry
        client = await self.get_client(client_id)
        name = html.escape(client.client_name or client_id if client else client_id)
        target = html.escape(params.redirect_uri.host or str(params.redirect_uri))
        error = ""
        if request.method == "POST":
            if self.check_owner(
                str(form.get("password", "")), str(form.get("totp", ""))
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
