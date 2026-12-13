"""Real-time Telegram push events over MCP (`io.modelcontextprotocol/events`).

Exposes Telegram updates captured by `tgcli`'s `tg-serve --daemon`
(`events.sock` + `events.db`) to ChatGPT / OpenAI Dots and other MCP Events clients.

Wire methods:
- `events/list`: catalog of supported Telegram event types (`name`, `description`,
  `delivery`, `inputSchema`, `payloadSchema`).
- `events/subscribe`: idempotent webhook subscription creation/refresh with
  deterministic IDs, Standard Webhooks HMAC-SHA256 signing, callback verification
  challenge (`-32015` on failure), and SSRF/no-redirect protection.
- `events/unsubscribe`: idempotent removal by `(name, arguments, delivery.url)` or
  `id`, returning `{}`.
- `events/poll`: optional pull-mode cursor polling for non-webhook clients.
- `events/subscriptions`: list caller's active subscriptions and dead-letter counts.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import http.client
import json
import logging
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx2
from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.server.request_state import authenticated_principal
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, PaginatedRequestParams, RequestParams
from pydantic import BaseModel, ConfigDict, Field

from . import auth, outbox, skill_catalog, untrusted

IDENTIFIER = "io.modelcontextprotocol/events"
CALLBACK_ENDPOINT_ERROR = -32015
SERVICE_PEER_IDS = frozenset({777000})
DEFAULT_TTL_MS = 86_400_000
MIN_TTL_MS = 60_000
MAX_TTL_MS = 7 * 86_400_000
MAX_SUBS_PER_CLIENT = 16
MAX_DEAD_LETTERS = 50
MAX_EVENT_BYTES = 256 * 1024
WEBHOOK_TIMEOUT_S = 10.0
MAX_DELIVERY_ATTEMPTS = 3
VERIFY_CACHE_TTL_S = 900.0
SECRET_ROTATION_WINDOW_S = 300.0

logger = logging.getLogger(__name__)

_BASE_INPUT_PROPS: dict[str, Any] = {
    "account": {
        "type": "string",
        "description": (
            "Telegram account alias to monitor (defaults to all accounts when omitted)."
        ),
    },
    "peer_id": {
        "type": "integer",
        "description": "Optional numeric Telegram peer ID to monitor a single chat.",
    },
    "chat_kind": {
        "type": "string",
        "enum": ["user", "group", "channel"],
        "description": (
            "Optional chat type filter: 'user' (DMs), 'group', or 'channel'."
        ),
    },
}

_MESSAGE_NEW_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **_BASE_INPUT_PROPS,
        "direction": {
            "type": "string",
            "enum": ["in", "out"],
            "description": (
                "Filter by message direction: 'in' for incoming, 'out' for outgoing."
            ),
        },
    },
    "additionalProperties": False,
}

_CHAT_FILTER_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": dict(_BASE_INPUT_PROPS),
    "additionalProperties": False,
}

_MESSAGE_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "account": {"type": "string"},
        "peer_id": {"type": ["integer", "null"]},
        "message_id": {"type": ["integer", "null"]},
        "from_id": {"type": ["integer", "null"]},
        "out": {"type": "boolean"},
        "text": {"type": "string"},
    },
    "required": ["account"],
    "additionalProperties": True,
}

_GENERIC_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "account": {"type": "string"},
        "peer_id": {"type": ["integer", "null"]},
    },
    "required": ["account"],
    "additionalProperties": True,
}

EVENT_CATALOG: list[dict[str, Any]] = [
    {
        "name": "telegram.message_new",
        "description": (
            "A new message arrived in or was sent to a Telegram chat. "
            "Use direction='in' for incoming messages, or pass peer_id for one chat."
        ),
        "delivery": ["webhook"],
        "inputSchema": _MESSAGE_NEW_INPUT_SCHEMA,
        "payloadSchema": _MESSAGE_PAYLOAD_SCHEMA,
    },
    {
        "name": "telegram.message_edit",
        "description": "An existing Telegram message was edited.",
        "delivery": ["webhook"],
        "inputSchema": _CHAT_FILTER_INPUT_SCHEMA,
        "payloadSchema": _MESSAGE_PAYLOAD_SCHEMA,
    },
    {
        "name": "telegram.message_delete",
        "description": "One or more messages were deleted in a Telegram chat.",
        "delivery": ["webhook"],
        "inputSchema": _CHAT_FILTER_INPUT_SCHEMA,
        "payloadSchema": _GENERIC_PAYLOAD_SCHEMA,
    },
    {
        "name": "telegram.read_inbox",
        "description": (
            "Unread count or max read message ID changed in a Telegram chat."
        ),
        "delivery": ["webhook"],
        "inputSchema": _CHAT_FILTER_INPUT_SCHEMA,
        "payloadSchema": _GENERIC_PAYLOAD_SCHEMA,
    },
    {
        "name": "telegram.read_outbox",
        "description": (
            "The recipient read outgoing messages up to max_id in a Telegram chat."
        ),
        "delivery": ["webhook"],
        "inputSchema": _CHAT_FILTER_INPUT_SCHEMA,
        "payloadSchema": _GENERIC_PAYLOAD_SCHEMA,
    },
    {
        "name": "telegram.reactions",
        "description": "Emoji reactions on a Telegram message changed.",
        "delivery": ["webhook"],
        "inputSchema": _CHAT_FILTER_INPUT_SCHEMA,
        "payloadSchema": _GENERIC_PAYLOAD_SCHEMA,
    },
    {
        "name": "telegram.pinned",
        "description": "Pinned messages were updated in a Telegram chat.",
        "delivery": ["webhook"],
        "inputSchema": _CHAT_FILTER_INPUT_SCHEMA,
        "payloadSchema": _GENERIC_PAYLOAD_SCHEMA,
    },
]
EVENT_BY_NAME: dict[str, dict[str, Any]] = {
    entry["name"]: entry for entry in EVENT_CATALOG
}
KNOWN_EVENT_TYPES = frozenset(EVENT_BY_NAME)


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def tgcli_state_dir() -> Path:
    raw = os.environ.get("TGCLI_STATE_DIR") or "~/.local/state/tgcli"
    return Path(raw).expanduser()


def events_db_path() -> Path:
    override = os.environ.get("TG_MCP_EVENTS_DB")
    return Path(override).expanduser() if override else tgcli_state_dir() / "events.db"


def events_socket_path() -> Path:
    override = os.environ.get("TG_MCP_EVENTS_SOCK")
    return (
        Path(override).expanduser()
        if override
        else tgcli_state_dir() / "keep" / "events.sock"
    )


def subscriptions_path() -> Path:
    return auth.STATE / "event_subscriptions.json"


def canonical_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize filter args into canonical keys (`peer_id`, `account`, `direction`)."""
    if not arguments:
        return {}
    out: dict[str, Any] = {}
    for key, val in arguments.items():
        if val is None:
            continue
        norm = "peer_id" if key == "peerId" else key
        out[norm] = val
    return out


def validate_event_arguments(
    event_name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Validate subscription arguments against the event definition's `inputSchema`."""
    schema = EVENT_BY_NAME[event_name]["inputSchema"]
    allowed = set(schema["properties"])
    canon = canonical_arguments(arguments)
    unknown = sorted(set(canon) - allowed)
    if unknown:
        raise MCPError(
            code=INVALID_PARAMS,
            message=f"Unknown argument(s) for {event_name}: {', '.join(unknown)}",
        )
    if "account" in canon:
        if not isinstance(canon["account"], str) or not canon["account"].strip():
            raise MCPError(
                code=INVALID_PARAMS, message="account must be a non-empty string"
            )
        canon["account"] = canon["account"].strip()
    if "peer_id" in canon:
        if isinstance(canon["peer_id"], bool) or not isinstance(canon["peer_id"], int):
            raise MCPError(code=INVALID_PARAMS, message="peer_id must be an integer")
    if "chat_kind" in canon:
        if canon["chat_kind"] not in ("user", "group", "channel"):
            raise MCPError(
                code=INVALID_PARAMS,
                message="chat_kind must be 'user', 'group', or 'channel'",
            )
    if "direction" in canon:
        if canon["direction"] not in ("in", "out"):
            raise MCPError(
                code=INVALID_PARAMS, message="direction must be 'in' or 'out'"
            )
    return canon


def derive_subscription_id(
    principal: str | None,
    delivery_url: str | None,
    event_name: str,
    arguments: dict[str, Any],
) -> str:
    """Deterministic subscription ID scoped to principal, URL, event name, and args."""
    payload = json.dumps(
        {
            "principal": principal or "",
            "url": delivery_url or "",
            "name": event_name,
            "arguments": arguments,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sub_" + hashlib.sha256(payload).hexdigest()[:24]


def _decode_webhook_secret(secret: str, *, strict_length: bool = True) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise MCPError(
            code=INVALID_PARAMS,
            message="delivery.secret must start with 'whsec_'",
        )
    raw = secret.removeprefix("whsec_")
    pad = "=" * ((4 - len(raw) % 4) % 4)
    try:
        key = base64.b64decode(raw + pad, validate=True)
    except (ValueError, binascii.Error):
        raise MCPError(
            code=INVALID_PARAMS,
            message="delivery.secret must be valid base64 after 'whsec_'",
        ) from None
    if strict_length and not (24 <= len(key) <= 64):
        raise MCPError(
            code=INVALID_PARAMS,
            message="delivery.secret decoded length must be 24 to 64 bytes",
        )
    if not key:
        raise MCPError(code=INVALID_PARAMS, message="delivery.secret must not be empty")
    return key


def generate_webhook_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def sign_standard_webhook(
    secret: str,
    msg_id: str,
    timestamp: int,
    body: bytes,
    *,
    extra_secrets: list[str] | None = None,
) -> dict[str, str]:
    """Build Standard Webhooks v1 headers (`webhook-id`, `-timestamp`, `-signature`)."""
    signed = f"{msg_id}.{timestamp}.".encode("ascii") + body
    sigs: list[str] = []
    for sec in [secret, *(extra_secrets or [])]:
        key = _decode_webhook_secret(sec, strict_length=False)
        sig = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode(
            "ascii"
        )
        sigs.append(f"v1,{sig}")
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": " ".join(sigs),
    }


def validate_webhook_url(url: str) -> tuple[str, str, int, str]:
    """Validate callback URL and resolve pinned public address unless local allowed."""
    parts = urlsplit(url)
    allow_local = os.environ.get("TG_MCP_ALLOW_LOCAL_WEBHOOKS") == "1"
    if not parts.hostname:
        raise MCPError(
            code=INVALID_PARAMS, message="delivery.url must include a hostname"
        )
    if "%" in parts.hostname:
        raise MCPError(
            code=INVALID_PARAMS, message="delivery.url host may not contain %-escapes"
        )
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise MCPError(
            code=INVALID_PARAMS,
            message="delivery.url must not contain credentials or a fragment",
        )
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    if allow_local:
        if parts.scheme not in ("http", "https"):
            raise MCPError(code=INVALID_PARAMS, message="delivery.url must use http(s)")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return parts.scheme, parts.hostname, port, path
    if parts.scheme != "https":
        raise MCPError(code=INVALID_PARAMS, message="delivery.url must use https")
    port = parts.port or 443
    try:
        pinned = outbox.public_address(parts.hostname, port)
    except outbox.OutboxError as exc:
        raise MCPError(code=INVALID_PARAMS, message=str(exc)) from None
    return parts.scheme, parts.hostname, port, f"{pinned}|{path}"


def _post_pinned_sync(
    url: str, body: bytes, headers: dict[str, str], timeout_s: float
) -> tuple[int, bytes]:
    """POST to validated public IP (preserving TLS SNI), refusing redirects."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    allow_local = os.environ.get("TG_MCP_ALLOW_LOCAL_WEBHOOKS") == "1"
    address = host if allow_local else outbox.public_address(host, port)
    if parts.scheme == "https":
        conn: http.client.HTTPConnection = outbox._PinnedTLS(host, port, address)
    else:
        conn = outbox._Pinned(host, port, address)
    conn.timeout = timeout_s
    req_headers = {**headers, "Host": parts.netloc}
    try:
        conn.request("POST", path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read(65536)
        return resp.status, data
    finally:
        conn.close()


async def post_webhook(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    http_client: httpx2.AsyncClient | None = None,
) -> tuple[int, bytes]:
    allow_local = os.environ.get("TG_MCP_ALLOW_LOCAL_WEBHOOKS") == "1"
    if allow_local and http_client is not None:
        resp = await http_client.post(
            url, content=body, headers=headers, follow_redirects=False
        )
        return resp.status_code, resp.content
    return await asyncio.to_thread(
        _post_pinned_sync, url, body, headers, WEBHOOK_TIMEOUT_S
    )


def _event_name(event: dict[str, Any]) -> str:
    return str(event.get("name") or event.get("event_type") or "")


def _event_data_dict(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("data")
    if isinstance(raw, dict):
        return raw
    raw = event.get("payload")
    if isinstance(raw, dict):
        inner = raw.get("data")
        return inner if isinstance(inner, dict) else raw
    return {}


def _event_outgoing(event: dict[str, Any]) -> bool | None:
    data = _event_data_dict(event)
    msg = data.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("outgoing"), bool):
        return msg["outgoing"]
    if isinstance(data.get("outgoing"), bool):
        return data["outgoing"]
    if isinstance(data.get("out"), bool):
        return data["out"]
    return None


def build_event_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Build OpenAI MCP Events body (`eventId`, `name`, `timestamp`, `data`)."""
    raw_data = _event_data_dict(event)
    msg = raw_data.get("message")
    if isinstance(msg, dict):
        sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        flat: dict[str, Any] = {
            "account": event.get("account") or "main",
            "peer_id": event.get("peer_id"),
            "chat_kind": event.get("chat_kind"),
            "message_id": msg.get("id"),
            "from_id": sender.get("id"),
            "from_name": sender.get("name"),
            "from_username": sender.get("username"),
            "out": bool(msg.get("outgoing", False)),
            "text": msg.get("text") or "",
            "media_kind": msg.get("media_kind"),
            "reply_to": msg.get("reply_to"),
        }
    else:
        flat = {
            "account": event.get("account") or "main",
            "peer_id": event.get("peer_id"),
            "chat_kind": event.get("chat_kind"),
            **raw_data,
        }
    wrapped_data, report = untrusted.wrap(
        {k: v for k, v in flat.items() if v is not None}
    )
    if report.signals:
        wrapped_data["untrusted_signals"] = report.as_dict()["signals"]
    seq = event.get("seq")
    return {
        "eventId": str(event.get("event_id") or f"evt_{seq or 0}"),
        "name": _event_name(event),
        "timestamp": str(
            event.get("ts") or event.get("created_at") or _iso(time.time())
        ),
        "data": wrapped_data,
        "cursor": str(seq) if seq is not None else None,
    }


def _seq_bounds(db_path: Path | None = None) -> tuple[int, int]:
    path = db_path or events_db_path()
    if not path.is_file():
        return 0, 0
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        ) as conn:
            row = conn.execute(
                "SELECT COALESCE((SELECT MIN(seq) FROM events), 0), "
                "COALESCE((SELECT MAX(seq) FROM events), 0)"
            ).fetchone()
            return (int(row[0]), int(row[1])) if row else (0, 0)
    except sqlite3.Error:
        return 0, 0


def latest_event_seq(db_path: Path | None = None) -> int:
    return _seq_bounds(db_path)[1]


def _decode_event_rows(
    rows: list[tuple[Any, ...]], *, include_service: bool
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for seq, event_id, name, ts, account, peer_id, chat_kind, payload_json in rows:
        if not include_service and peer_id in SERVICE_PEER_IDS:
            continue
        try:
            parsed = json.loads(payload_json)
        except ValueError:
            parsed = {}
        data = (
            parsed.get("data")
            if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict)
            else (parsed if isinstance(parsed, dict) else {})
        )
        out.append(
            {
                "seq": int(seq),
                "event_id": str(event_id),
                "name": str(name),
                "ts": str(ts),
                "account": str(account),
                "peer_id": int(peer_id) if peer_id is not None else None,
                "chat_kind": str(chat_kind),
                "data": data,
            }
        )
    return out


def read_events_after(
    cursor: int,
    *,
    limit: int = 100,
    db_path: Path | None = None,
    include_service: bool = False,
) -> list[dict[str, Any]]:
    """Read stored events with `seq > cursor` from tgcli's SQLite WAL event log."""
    path = db_path or events_db_path()
    if not path.is_file():
        return []
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        ) as conn:
            rows = conn.execute(
                "SELECT seq, event_id, name, ts, account, peer_id, chat_kind, payload "
                "FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (cursor, limit),
            ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("Failed reading tgcli events.db at %s: %s", path, exc)
        return []
    return _decode_event_rows(rows, include_service=include_service)


def _read_matching_for_sub(
    conn: sqlite3.Connection,
    sub: Subscription,
    cursor: int,
    through: int,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["seq > ?", "seq <= ?"]
    params: list[Any] = [cursor, through]
    if SERVICE_PEER_IDS:
        marks = ",".join("?" for _ in SERVICE_PEER_IDS)
        clauses.append(f"(peer_id IS NULL OR peer_id NOT IN ({marks}))")
        params.extend(sorted(SERVICE_PEER_IDS))
    if sub.name:
        clauses.append("name = ?")
        params.append(sub.name)
    args = sub.arguments or {}
    if (acc := args.get("account")) is not None:
        clauses.append("account = ?")
        params.append(acc)
    if (wanted_peer := args.get("peer_id")) is not None:
        clauses.append("peer_id = ?")
        params.append(int(wanted_peer))
    if (kind := args.get("chat_kind")) is not None:
        clauses.append("chat_kind = ?")
        params.append(kind)
    rows = conn.execute(
        "SELECT seq, event_id, name, ts, account, peer_id, chat_kind, payload "
        f"FROM events WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?",
        [*params, limit],
    ).fetchall()
    return _decode_event_rows(rows, include_service=True)


@dataclass
class Subscription:
    id: str
    principal: str | None
    name: str
    delivery_mode: Literal["webhook", "poll"]
    webhook_url: str | None
    secret: str | None
    arguments: dict[str, Any]
    cursor_seq: int
    created_at: float
    expires_at: float
    previous_secret: str | None = None
    previous_secret_until: float = 0.0
    dead_letters: list[dict[str, Any]] = field(default_factory=list)

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) >= self.expires_at

    def matches(self, event: dict[str, Any]) -> bool:
        peer_id = event.get("peer_id")
        if peer_id is not None and int(peer_id) in SERVICE_PEER_IDS:
            return False
        if self.name and _event_name(event) != self.name:
            return False
        if not self.arguments:
            return True
        if (acc := self.arguments.get("account")) is not None and event.get(
            "account"
        ) != acc:
            return False
        wanted_peer = self.arguments.get("peer_id")
        if wanted_peer is not None and event.get("peer_id") != int(wanted_peer):
            return False
        if (kind := self.arguments.get("chat_kind")) is not None and event.get(
            "chat_kind"
        ) != kind:
            return False
        if (direction := self.arguments.get("direction")) is not None:
            out_flag = _event_outgoing(event)
            if direction == "in" and out_flag is True:
                return False
            if direction == "out" and out_flag is not True:
                return False
        return True

    def active_extra_secrets(self, now: float | None = None) -> list[str]:
        t = time.time() if now is None else now
        if self.previous_secret and t < self.previous_secret_until:
            return [self.previous_secret]
        return []

    def to_disk(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "principal": self.principal,
            "name": self.name,
            "delivery_mode": self.delivery_mode,
            "webhook_url": self.webhook_url,
            "secret": self.secret,
            "arguments": self.arguments,
            "cursor_seq": self.cursor_seq,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "previous_secret": self.previous_secret,
            "previous_secret_until": self.previous_secret_until,
            "dead_letters": self.dead_letters[-MAX_DEAD_LETTERS:],
        }

    @classmethod
    def from_disk(cls, raw: dict[str, Any]) -> Subscription:
        name = (
            raw.get("name") or (raw.get("event_types") or ["telegram.message_new"])[0]
        )
        args = canonical_arguments(raw.get("arguments") or raw.get("filters") or {})
        return cls(
            id=str(raw["id"]),
            principal=raw.get("principal"),
            name=str(name),
            delivery_mode=raw.get("delivery_mode", "webhook"),
            webhook_url=raw.get("webhook_url"),
            secret=raw.get("secret"),
            arguments=args,
            cursor_seq=int(raw.get("cursor_seq", 0)),
            created_at=float(raw.get("created_at", 0.0)),
            expires_at=float(raw.get("expires_at", 0.0)),
            previous_secret=raw.get("previous_secret"),
            previous_secret_until=float(raw.get("previous_secret_until", 0.0)),
            dead_letters=list(raw.get("dead_letters") or []),
        )

    def subscribe_response(self, *, truncated: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "refreshBefore": _iso(self.expires_at),
            "cursor": str(self.cursor_seq),
            "truncated": truncated,
        }

    def wire_summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "deliveryMode": self.delivery_mode,
            "cursor": str(self.cursor_seq),
            "refreshBefore": _iso(self.expires_at),
            "deadLetterCount": len(self.dead_letters),
        }
        if self.webhook_url:
            summary["url"] = self.webhook_url
        if self.arguments:
            summary["arguments"] = self.arguments
        return summary


class SubscriptionStore:
    """In-memory + private JSON-file registry of MCP event subscriptions."""

    def __init__(self) -> None:
        self._subs: dict[str, Subscription] = {}
        self._loaded_path: Path | None = None
        self._verified: dict[tuple[str | None, str], float] = {}

    def _ensure_loaded(self) -> None:
        path = subscriptions_path()
        if self._loaded_path == path:
            return
        self._subs = {}
        self._loaded_path = path
        if path.is_file():
            try:
                raw = json.loads(path.read_text())
                for item in raw.get("subscriptions", []):
                    sub = Subscription.from_disk(item)
                    if not sub.expired():
                        self._subs[sub.id] = sub
            except (OSError, ValueError, KeyError):
                logger.warning("Ignoring corrupt event subscriptions file at %s", path)

    def save(self) -> None:
        self._ensure_loaded()
        self.prune()
        auth.write_private(
            subscriptions_path(),
            {"subscriptions": [s.to_disk() for s in self._subs.values()]},
        )

    def prune(self) -> None:
        now = time.time()
        expired = [sid for sid, sub in self._subs.items() if sub.expired(now)]
        for sid in expired:
            del self._subs[sid]

    def list_all(self) -> list[Subscription]:
        self._ensure_loaded()
        self.prune()
        return list(self._subs.values())

    def list_for(self, principal: str | None) -> list[Subscription]:
        return [s for s in self.list_all() if s.principal == principal]

    def is_active(self, sub: Subscription) -> bool:
        return self._subs.get(sub.id) is sub and not sub.expired()

    def get_optional(
        self, subscription_id: str, principal: str | None
    ) -> Subscription | None:
        self._ensure_loaded()
        self.prune()
        sub = self._subs.get(subscription_id)
        if sub is None or sub.principal != principal:
            return None
        return sub

    def get_owned(self, subscription_id: str, principal: str | None) -> Subscription:
        sub = self.get_optional(subscription_id, principal)
        if sub is None:
            raise MCPError(
                code=INVALID_PARAMS,
                message=(
                    f"No active subscription {subscription_id!r} "
                    "(unknown, expired or not yours)"
                ),
            )
        return sub

    def put(self, sub: Subscription) -> None:
        self._ensure_loaded()
        self._subs[sub.id] = sub
        self.save()

    def remove_if_exists(self, subscription_id: str, principal: str | None) -> bool:
        self._ensure_loaded()
        self.prune()
        sub = self._subs.get(subscription_id)
        if sub is None or sub.principal != principal:
            return False
        del self._subs[subscription_id]
        self.save()
        return True

    def is_verified_recently(self, principal: str | None, url: str) -> bool:
        exp = self._verified.get((principal, url), 0.0)
        return time.time() < exp

    def mark_verified(self, principal: str | None, url: str) -> None:
        self._verified[(principal, url)] = time.time() + VERIFY_CACHE_TTL_S

    def reset_for_tests(self) -> None:
        self._subs = {}
        self._loaded_path = None
        self._verified = {}


store = SubscriptionStore()


async def _verify_webhook(
    url: str, subscription_id: str, secret: str, principal: str | None
) -> None:
    """Perform OpenAI MCP Events / SEP-3415 callback verification handshake."""
    if store.is_verified_recently(principal, url):
        return
    challenge = secrets.token_urlsafe(24)
    body = json.dumps(
        {"type": "verification", "challenge": challenge},
        separators=(",", ":"),
    ).encode("utf-8")
    msg_id = f"msg_verification_{secrets.token_hex(12)}"
    headers = {
        "Content-Type": "application/json",
        "X-MCP-Subscription-Id": subscription_id,
        **sign_standard_webhook(secret, msg_id, int(time.time()), body),
    }
    try:
        status, raw = await post_webhook(url, body, headers)
    except outbox.OutboxError as exc:
        raise MCPError(
            code=CALLBACK_ENDPOINT_ERROR,
            message=f"webhook verification blocked: {exc}",
            data={"reason": "blocked_destination"},
        ) from None
    except TimeoutError:
        raise MCPError(
            code=CALLBACK_ENDPOINT_ERROR,
            message="webhook verification timed out",
            data={"reason": "timeout"},
        ) from None
    except Exception as exc:
        raise MCPError(
            code=CALLBACK_ENDPOINT_ERROR,
            message=f"webhook verification failed: {exc}",
            data={"reason": "connection_error"},
        ) from None
    if 300 <= status < 400:
        raise MCPError(
            code=CALLBACK_ENDPOINT_ERROR,
            message="webhook verification redirects are not allowed",
            data={"reason": "redirect_blocked"},
        )
    if not (200 <= status < 300):
        raise MCPError(
            code=CALLBACK_ENDPOINT_ERROR,
            message=f"webhook verification returned HTTP {status}",
            data={"reason": "challenge_failed", "status": status},
        )
    echoed: str | None = None
    try:
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict) and isinstance(parsed.get("challenge"), str):
            echoed = parsed["challenge"]
    except (ValueError, UnicodeDecodeError):
        echoed = raw.decode("utf-8", errors="ignore").strip()
    if not echoed or not hmac.compare_digest(echoed, challenge):
        raise MCPError(
            code=CALLBACK_ENDPOINT_ERROR,
            message="webhook verification did not echo the expected challenge",
            data={"reason": "challenge_failed"},
        )
    store.mark_verified(principal, url)


def _encode_event_body(event: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Serialize an event body, keeping untrusted fences intact on truncation."""
    payload = build_event_payload(event)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(body) > MAX_EVENT_BYTES:
        raw_data = _event_data_dict(event)
        msg = raw_data.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("text"), str):
            trimmed = {
                **event,
                "data": {
                    **raw_data,
                    "message": {**msg, "text": msg["text"][:4000] + "…"},
                },
            }
            payload = build_event_payload(trimmed)
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        elif isinstance(raw_data.get("text"), str):
            trimmed = {
                **event,
                "data": {**raw_data, "text": raw_data["text"][:4000] + "…"},
            }
            payload = build_event_payload(trimmed)
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
    return payload, body


async def _deliver_matching_event(
    sub: Subscription,
    event: dict[str, Any],
    http_client: httpx2.AsyncClient | None = None,
) -> bool:
    """Persist the outcome of one matching event before delivering the next."""
    assert sub.webhook_url and sub.secret
    seq = int(event["seq"])
    payload, body = _encode_event_body(event)
    msg_id = str(payload["eventId"])
    extra_secrets = sub.active_extra_secrets()

    last_error = "unknown delivery error"
    for attempt in range(MAX_DELIVERY_ATTEMPTS):
        headers = {
            "Content-Type": "application/json",
            "X-MCP-Subscription-Id": sub.id,
            **sign_standard_webhook(
                sub.secret,
                msg_id,
                int(time.time()),
                body,
                extra_secrets=extra_secrets,
            ),
        }
        try:
            status, _ = await post_webhook(
                sub.webhook_url, body, headers, http_client=http_client
            )
            if 200 <= status < 300:
                sub.cursor_seq = seq
                store.save()
                return True
            if 300 <= status < 400:
                last_error = f"redirect HTTP {status} blocked"
                break
            last_error = f"HTTP {status}"
            if status in (410, 413):
                break
        except Exception as exc:
            last_error = str(exc)
        if attempt + 1 < MAX_DELIVERY_ATTEMPTS:
            await asyncio.sleep(0.25 * (2**attempt))

    sub.dead_letters.append(
        {
            "seq": seq,
            "eventId": msg_id,
            "name": _event_name(event),
            "error": last_error[:300],
            "failedAt": _iso(time.time()),
        }
    )
    sub.dead_letters = sub.dead_letters[-MAX_DEAD_LETTERS:]
    sub.cursor_seq = seq
    store.save()
    return False


async def sweep_once(http_client: httpx2.AsyncClient | None = None) -> int:
    """Deliver a bounded snapshot of the journal in subscriber cursor order."""
    delivered = 0
    subs = [
        s
        for s in store.list_all()
        if s.delivery_mode == "webhook" and s.webhook_url and s.secret
    ]
    if not subs:
        return 0

    path = events_db_path()
    if not path.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return 0
    with contextlib.closing(conn):
        row = conn.execute(
            "SELECT COALESCE((SELECT MIN(seq) FROM events), 0), "
            "COALESCE((SELECT MAX(seq) FROM events), 0)"
        ).fetchone()
        min_seq, through = (int(row[0]), int(row[1])) if row else (0, 0)
        for sub in subs:
            if sub.cursor_seq >= through or not store.is_active(sub):
                continue
            if sub.cursor_seq > 0 and min_seq > sub.cursor_seq + 1:
                logger.warning(
                    "MCP event journal gap for %s: expected %d, found %d",
                    sub.id,
                    sub.cursor_seq + 1,
                    min_seq,
                )
            checkpoint = sub.cursor_seq
            while sub.cursor_seq < through and store.is_active(sub):
                batch = _read_matching_for_sub(conn, sub, sub.cursor_seq, through)
                if not batch:
                    sub.cursor_seq = through
                    break
                for event in batch:
                    if not store.is_active(sub):
                        break
                    seq = event["seq"]
                    if sub.matches(event):
                        delivered += await _deliver_matching_event(
                            sub, event, http_client
                        )
                        checkpoint = sub.cursor_seq
                    else:
                        sub.cursor_seq = seq
                if len(batch) < 100 and store.is_active(sub):
                    sub.cursor_seq = max(sub.cursor_seq, through)
                    break
            if store.is_active(sub) and sub.cursor_seq != checkpoint:
                store.save()
    return delivered


class EventPump:
    """Background task that tails `tgcli`'s `events.sock` and sweeps `events.db`."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="tg-mcp-event-pump")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        poll_s = float(os.environ.get("TG_MCP_EVENTS_POLL_S", "2.0"))
        async with httpx2.AsyncClient(timeout=WEBHOOK_TIMEOUT_S) as client:
            while not self._stop.is_set():
                try:
                    await sweep_once(http_client=client)
                    sock_path = events_socket_path()
                    if sock_path.exists():
                        await self._tail_socket(sock_path, client, poll_s)
                    else:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self._stop.wait(), timeout=poll_s)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("tg-mcp event pump iteration failed")
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._stop.wait(), timeout=poll_s)

    async def _tail_socket(
        self, sock_path: Path, client: httpx2.AsyncClient, poll_s: float
    ) -> None:
        try:
            reader, writer = await asyncio.open_unix_connection(str(sock_path))
        except OSError:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=poll_s)
            return
        try:
            writer.write(b'{"since_seq":-1}\n')
            await writer.drain()
            while not self._stop.is_set():
                await sweep_once(http_client=client)
                try:
                    if not await asyncio.wait_for(reader.read(65536), timeout=poll_s):
                        break
                except TimeoutError:
                    continue
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


pump = EventPump()


def start_pump() -> None:
    pump.start()


async def shutdown() -> None:
    await pump.stop()


class DeliveryConfig(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    mode: Literal["webhook", "poll"] = "webhook"
    url: str | None = Field(default=None)
    callback_url: str | None = Field(default=None, alias="callbackUrl")
    secret: str | None = None

    def resolved_url(self) -> str | None:
        return self.url or self.callback_url


class SubscribeParams(RequestParams):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    delivery: DeliveryConfig = Field(default_factory=DeliveryConfig)
    cursor: str | int | None = None
    ttl_ms: int | None = Field(default=None, alias="ttlMs")


class UnsubscribeParams(RequestParams):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    delivery: DeliveryConfig | None = None
    id: str | None = None
    subscription_id: str | None = Field(default=None, alias="subscriptionId")


class PollParams(RequestParams):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str | None = None
    subscription_id: str | None = Field(default=None, alias="subscriptionId")
    cursor: str | int | None = None
    limit: int = Field(default=50, ge=1, le=200)
    ack: bool = True


def _parse_cursor(raw: str | int | None) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise MCPError(
            code=INVALID_PARAMS, message=f"Invalid cursor: {raw!r}"
        ) from None
    if val < 0:
        raise MCPError(code=INVALID_PARAMS, message="cursor must be non-negative")
    return val


class Events(Extension):
    """OpenAI MCP Events & SEP-3415 `io.modelcontextprotocol/events` extension."""

    identifier = IDENTIFIER

    def settings(self) -> dict[str, Any]:
        return {
            "listChanged": False,
        }

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding("events/list", PaginatedRequestParams, self.list_events),
            MethodBinding("events/subscribe", SubscribeParams, self.subscribe),
            MethodBinding("events/unsubscribe", UnsubscribeParams, self.unsubscribe),
            MethodBinding("events/poll", PollParams, self.poll),
            MethodBinding(
                "events/subscriptions", PaginatedRequestParams, self.list_subscriptions
            ),
        ]

    async def list_events(
        self, ctx: ServerRequestContext, params: PaginatedRequestParams
    ) -> dict[str, Any]:
        return skill_catalog.cacheable(ctx, {"events": EVENT_CATALOG})

    async def subscribe(
        self, ctx: ServerRequestContext, params: SubscribeParams
    ) -> dict[str, Any]:
        principal = authenticated_principal(ctx)
        if params.name not in KNOWN_EVENT_TYPES:
            raise MCPError(
                code=INVALID_PARAMS,
                message=f"Unknown event type: {params.name!r}",
            )
        canon_args = validate_event_arguments(params.name, params.arguments)
        delivery_mode = params.delivery.mode
        callback_url = (
            params.delivery.resolved_url() if delivery_mode == "webhook" else None
        )

        if delivery_mode == "webhook":
            if not callback_url:
                raise MCPError(
                    code=INVALID_PARAMS,
                    message="delivery.url is required when delivery.mode is 'webhook'",
                )
            validate_webhook_url(callback_url)
            if not params.delivery.secret:
                raise MCPError(
                    code=INVALID_PARAMS,
                    message=(
                        "delivery.secret (whsec_...) is required when "
                        "delivery.mode is 'webhook'"
                    ),
                )
            _decode_webhook_secret(params.delivery.secret, strict_length=True)

        sub_id = derive_subscription_id(
            principal, callback_url, params.name, canon_args
        )
        existing = store.get_optional(sub_id, principal)
        if existing is None and len(store.list_for(principal)) >= MAX_SUBS_PER_CLIENT:
            raise MCPError(
                code=INVALID_PARAMS,
                message=(
                    f"At most {MAX_SUBS_PER_CLIENT} active subscriptions per client"
                ),
            )

        requested_cursor = _parse_cursor(params.cursor)
        min_seq, max_seq = _seq_bounds()
        truncated = False
        if requested_cursor is not None:
            if min_seq > 0 and requested_cursor < min_seq - 1:
                truncated = True
                cursor_seq = min_seq - 1
            else:
                cursor_seq = requested_cursor
        elif existing is not None:
            cursor_seq = existing.cursor_seq
        else:
            cursor_seq = max_seq

        ttl_ms = (
            DEFAULT_TTL_MS
            if params.ttl_ms is None
            else max(MIN_TTL_MS, min(int(params.ttl_ms), MAX_TTL_MS))
        )
        now = time.time()

        secret = params.delivery.secret if delivery_mode == "webhook" else None
        prev_secret: str | None = None
        prev_until = 0.0
        if delivery_mode == "webhook" and callback_url and secret:
            await _verify_webhook(callback_url, sub_id, secret, principal)

        current = store.get_optional(sub_id, principal)
        if requested_cursor is None:
            if current is not None:
                cursor_seq = max(cursor_seq, current.cursor_seq)
            elif existing is not None:
                cursor_seq = max(cursor_seq, latest_event_seq())
        if (
            delivery_mode == "webhook"
            and secret
            and current is not None
            and current.secret
            and current.secret != secret
        ):
            prev_secret = current.secret
            prev_until = now + SECRET_ROTATION_WINDOW_S

        sub = Subscription(
            id=sub_id,
            principal=principal,
            name=params.name,
            delivery_mode=delivery_mode,
            webhook_url=callback_url,
            secret=secret,
            arguments=canon_args,
            cursor_seq=cursor_seq,
            created_at=current.created_at if current is not None else now,
            expires_at=now + ttl_ms / 1000.0,
            previous_secret=prev_secret,
            previous_secret_until=prev_until,
            dead_letters=list(current.dead_letters) if current is not None else [],
        )
        store.put(sub)
        return sub.subscribe_response(truncated=truncated)

    async def unsubscribe(
        self, ctx: ServerRequestContext, params: UnsubscribeParams
    ) -> dict[str, Any]:
        principal = authenticated_principal(ctx)
        sub_id = params.id or params.subscription_id
        if sub_id is None and params.name:
            if params.name in KNOWN_EVENT_TYPES:
                canon_args = validate_event_arguments(params.name, params.arguments)
            else:
                canon_args = canonical_arguments(params.arguments)
            url = params.delivery.resolved_url() if params.delivery else None
            sub_id = derive_subscription_id(principal, url, params.name, canon_args)
        if sub_id:
            store.remove_if_exists(sub_id, principal)
        return {}

    async def poll(
        self, ctx: ServerRequestContext, params: PollParams
    ) -> dict[str, Any]:
        sub_id = params.id or params.subscription_id
        if not sub_id:
            raise MCPError(code=INVALID_PARAMS, message="id is required")
        sub = store.get_owned(sub_id, authenticated_principal(ctx))
        parsed_cursor = _parse_cursor(params.cursor)
        cursor = sub.cursor_seq if parsed_cursor is None else parsed_cursor
        raw_events = read_events_after(cursor, limit=params.limit + 1)
        has_more = len(raw_events) > params.limit
        batch = raw_events[: params.limit]
        matched = [build_event_payload(ev) for ev in batch if sub.matches(ev)]
        next_cursor = batch[-1]["seq"] if batch else cursor
        if params.ack and next_cursor > sub.cursor_seq:
            sub.cursor_seq = next_cursor
            store.save()
        return {
            "id": sub.id,
            "events": matched,
            "cursor": str(next_cursor),
            "hasMore": has_more,
        }

    async def list_subscriptions(
        self, ctx: ServerRequestContext, params: PaginatedRequestParams
    ) -> dict[str, Any]:
        subs = store.list_for(authenticated_principal(ctx))
        return {"subscriptions": [s.wire_summary() for s in subs]}
