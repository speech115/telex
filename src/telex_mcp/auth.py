"""OAuth for one owner: connectors register, owner logs in via password + TOTP."""

import base64
import hashlib
import hmac
import html
import json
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
    RegistrationError,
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
EPHEMERAL_CLIENT_TTL = 900
CLIENT_IDLE_TTL = 30 * 24 * 3600
MAX_REGISTER_BODY_BYTES = 8192
MAX_CLIENT_NAME_LEN = 100
MAX_REDIRECT_URIS = 5
MAX_REDIRECT_URI_LEN = 512
MAX_SCOPE_LEN = 256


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
    """State: authorized clients and hashed tokens persist in STATE/oauth.json.

    Fresh registrations and login links are stateless HMAC-signed tokens; only
    used login nonces and post-login auth codes live in memory."""

    def __init__(self, issuer: str):
        self.issuer = issuer.rstrip("/")
        self.owner = json.loads((CONFIG / "owner.json").read_text())
        self.path = STATE / "oauth.json"
        self.db = json.loads(self.path.read_text()) if self.path.exists() else {}
        for table in ("clients", "access", "refresh"):
            self.db.setdefault(table, {})
        now = int(time.time())
        for row in self.db["clients"].values():
            row.setdefault("last_used_at", now)
        self.codes: dict[str, AuthorizationCode] = {}
        self.last_totp = 0
        self._req_key = secrets.token_bytes(32)
        self._used_nonces: dict[str, float] = {}

    def _prune(self, now: float) -> None:
        for table in ("access", "refresh"):
            self.db[table] = {
                k: v for k, v in self.db[table].items() if v["expires_at"] > now
            }
        active = {
            v["client_id"]
            for table in ("access", "refresh")
            for v in self.db[table].values()
        }
        cutoff = now - CLIENT_IDLE_TTL
        self.db["clients"] = {
            cid: row
            for cid, row in self.db["clients"].items()
            if cid in active or row.get("last_used_at", now) > cutoff
        }

    def save(self) -> None:
        self._prune(time.time())
        write_private(self.path, self.db)

    def _sign(self, purpose: str, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        mac = hmac.new(
            self._req_key, f"{purpose}:{body}".encode("ascii"), hashlib.sha256
        ).digest()
        sig = base64.urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")
        return f"{body}.{sig}"

    def _unsign(self, purpose: str, token: str) -> dict[str, Any] | None:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        body, sig = parts
        try:
            signed_input = f"{purpose}:{body}".encode("ascii")
            sig_bytes = sig.encode("ascii")
        except UnicodeEncodeError:
            return None
        expected = base64.urlsafe_b64encode(
            hmac.new(self._req_key, signed_input, hashlib.sha256).digest()
        ).rstrip(b"=")
        if not hmac.compare_digest(sig_bytes, expected):
            return None
        try:
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            data = json.loads(raw.decode("utf-8"))
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _derive_secret(self, client_id: str) -> str:
        return hmac.new(
            self._req_key, f"secret:{client_id}".encode("ascii"), hashlib.sha256
        ).hexdigest()

    def _encode_req(self, client_id: str, params: AuthorizationParams) -> str:
        return self._sign(
            "req",
            {
                "exp": int(time.time()) + LOGIN_TTL,
                "nonce": secrets.token_urlsafe(12),
                "client_id": client_id,
                "params": params.model_dump(mode="json"),
            },
        )

    def _decode_req(
        self, token: str
    ) -> tuple[float, str, str, AuthorizationParams] | None:
        data = self._unsign("req", token)
        if data is None:
            return None
        try:
            exp = float(data["exp"])
            nonce = str(data["nonce"])
            client_id = str(data["client_id"])
            params = AuthorizationParams.model_validate(data["params"])
        except (KeyError, TypeError, ValueError):
            return None
        now = time.time()
        self._used_nonces = {k: v for k, v in self._used_nonces.items() if v > now}
        if exp <= now or nonce in self._used_nonces:
            return None
        return exp, nonce, client_id, params

    def _decode_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self._unsign("client", client_id)
        if data is None:
            return None
        try:
            iat = int(data["iat"])
            if iat + EPHEMERAL_CLIENT_TTL <= time.time():
                return None
            method = str(data["m"])
            secret = self._derive_secret(client_id) if method != "none" else None
            return OAuthClientInformationFull.model_validate(
                {
                    "client_id": client_id,
                    "client_id_issued_at": iat,
                    "client_secret": secret,
                    "client_secret_expires_at": 0 if secret is not None else None,
                    "redirect_uris": data["r"],
                    "grant_types": data["g"],
                    "response_types": data["rt"],
                    "token_endpoint_auth_method": method,
                    "client_name": data.get("n"),
                    "scope": data.get("s"),
                }
            )
        except (KeyError, TypeError, ValueError):
            return None

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.db["clients"].get(client_id)
        if raw is not None:
            return OAuthClientInformationFull.model_validate(raw)
        return self._decode_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = client_info.redirect_uris or []
        if not uris or len(uris) > MAX_REDIRECT_URIS:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"redirect_uris must contain 1 to {MAX_REDIRECT_URIS} URIs",
            )
        if any(len(str(u)) > MAX_REDIRECT_URI_LEN for u in uris):
            raise RegistrationError(
                "invalid_redirect_uri",
                f"redirect_uri exceeds {MAX_REDIRECT_URI_LEN} characters",
            )
        if client_info.scope and len(client_info.scope) > MAX_SCOPE_LEN:
            raise RegistrationError(
                "invalid_client_metadata",
                f"scope exceeds {MAX_SCOPE_LEN} characters",
            )
        iat = client_info.client_id_issued_at or int(time.time())
        name = (
            client_info.client_name[:MAX_CLIENT_NAME_LEN]
            if client_info.client_name
            else None
        )
        method = client_info.token_endpoint_auth_method or "client_secret_post"
        signed_id = self._sign(
            "client",
            {
                "iat": iat,
                "j": secrets.token_urlsafe(6),
                "r": [str(u) for u in uris],
                "g": list(client_info.grant_types),
                "rt": list(client_info.response_types),
                "m": method,
                "n": name,
                "s": client_info.scope,
            },
        )
        client_info.client_id = signed_id
        client_info.client_id_issued_at = iat
        client_info.client_name = name
        if method != "none":
            client_info.client_secret = self._derive_secret(signed_id)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        req = self._encode_req(client.client_id, params)
        return f"{self.issuer}/login?req={req}"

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
        if client_id not in self.db["clients"]:
            client = self._decode_client(client_id)
            if client is not None:
                row = client.model_dump(mode="json")
                row["last_used_at"] = now
                self.db["clients"][client_id] = row
        else:
            self.db["clients"][client_id]["last_used_at"] = now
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

    def check_owner(self, password: str, code: str) -> bool:
        import pyotp

        totp = pyotp.TOTP(self.owner["totp_secret"])
        counter = int(time.time() // totp.interval)
        code_bytes = code.strip().encode("utf-8")
        matched = next(
            (
                c
                for c in (counter - 1, counter, counter + 1)
                if c > self.last_totp
                and hmac.compare_digest(
                    totp.generate_otp(c).encode("ascii"), code_bytes
                )
            ),
            None,
        )
        if matched is None:
            return False
        self.last_totp = matched
        return check_password(password, self.owner["password_scrypt"])

    async def login(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else {}
        request_id = str(form.get("req") or request.query_params.get("req", ""))
        decoded = self._decode_req(request_id)
        if not decoded:
            return HTMLResponse(
                page("Ссылка входа устарела. Начни подключение заново."),
                status_code=400,
            )
        exp, nonce, client_id, params = decoded
        client = await self.get_client(client_id)
        if client is None:
            return HTMLResponse(
                page("Ссылка входа устарела. Начни подключение заново."),
                status_code=400,
            )
        name = html.escape(client.client_name or client_id)
        target = html.escape(params.redirect_uri.host or str(params.redirect_uri))
        error = ""
        if request.method == "POST":
            if self.check_owner(
                str(form.get("password", "")), str(form.get("totp", ""))
            ):
                self._used_nonces[nonce] = exp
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
            status_code=400 if error else 200,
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
