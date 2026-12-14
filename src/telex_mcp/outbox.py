"""Files staged for Telegram `send --file` via text or vetted public http(s) URLs.

A remote model cannot hand the server a local file, so a file arrives as text or as
a public http(s) URL downloaded only after owner approval, each in its own folder."""

import http.client
import ipaddress
import os
import shutil
import socket
import ssl
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from tgcli import atomic

OUTBOX = Path(
    os.environ.get("TG_MCP_OUTBOX", os.path.expanduser("~/.local/state/tg-mcp/outbox"))
)
MAX_BYTES = 20 * 1024 * 1024
DEADLINE_S = 90
READ_TIMEOUT_S = 15
KEEP_S = 24 * 3600
MAX_REDIRECTS = 5
NAT64 = ipaddress.ip_network("64:ff9b::/96")


class OutboxError(Exception):
    pass


def safe_name(name: str) -> str:
    """One path component without control, bidi, or separator chars, <= 200 bytes."""
    name = "".join(
        "_" if c in "/\\" or unicodedata.category(c) in ("Cc", "Cf") else c
        for c in name
    ).strip(" .")
    while len(name.encode()) > 200:
        name = name[1:]
    return name or "file"


def _stage(name: str) -> Path:
    for old in OUTBOX.glob("*") if OUTBOX.exists() else []:
        try:
            if time.time() - old.stat().st_mtime > KEEP_S:
                shutil.rmtree(old, ignore_errors=True)
        except FileNotFoundError:
            pass
    folder = OUTBOX / uuid.uuid4().hex
    folder.mkdir(parents=True, mode=0o700)
    return folder / safe_name(name)


def from_text(content: str, name: str) -> Path:
    data = content.encode()
    if len(data) > MAX_BYTES:
        raise OutboxError(f"file_content is larger than {MAX_BYTES} bytes")
    path = _stage(name)
    atomic.replace_text(path, content, mode=0o600, durable=False)
    return path


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise OutboxError("file_url must be an http(s) URL")
    if "%" in parts.hostname:
        raise OutboxError("file_url host may not contain %-escapes")


def public_address(host: str, port: int) -> str:
    """Single resolved public address; fails unless every resolved address is public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise OutboxError(f"cannot resolve {host}: {exc}") from None
    addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    for address in addresses:
        embedded = getattr(address, "ipv4_mapped", None) or getattr(
            address, "sixtofour", None
        )
        if (
            not address.is_global
            or (address.version == 6 and address in NAT64)
            or (embedded is not None and not embedded.is_global)
        ):
            raise OutboxError(
                f"{host} resolves to a non-public address; "
                "only public URLs can be fetched"
            )
    return str(addresses[0])


class _Pinned(http.client.HTTPConnection):
    """Connects to the vetted address rather than re-resolving DNS later."""

    def __init__(self, host, port, address):
        super().__init__(host, port, timeout=READ_TIMEOUT_S)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


class _PinnedTLS(http.client.HTTPSConnection):
    def __init__(self, host, port, address):
        self.tls = ssl.create_default_context()
        super().__init__(host, port, timeout=READ_TIMEOUT_S, context=self.tls)
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self.tls.wrap_socket(raw, server_hostname=self.host)


def from_url(url: str, name: str | None) -> Path:
    deadline = time.monotonic() + DEADLINE_S
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url)
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        address = public_address(parts.hostname or "", port)
        connection = (_PinnedTLS if parts.scheme == "https" else _Pinned)(
            parts.hostname, port, address
        )
        path = None
        try:
            connection.request(
                "GET",
                (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                headers={"User-Agent": "telex-mcp"},
            )
            response = connection.getresponse()
            location = response.getheader("location")
            if response.status in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise OutboxError(f"{url} answered HTTP {response.status}")
            declared = response.getheader("content-length")
            declared = int(declared) if declared and declared.isdigit() else None
            if declared and declared > MAX_BYTES:
                raise OutboxError(
                    f"{url} is {declared} bytes; the limit is {MAX_BYTES}"
                )
            path = _stage(name or unquote(Path(parts.path).name) or "file")
            size = 0
            with path.open("wb") as out:
                while chunk := response.read1(1 << 16):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise OutboxError(f"{url} is larger than {MAX_BYTES} bytes")
                    if time.monotonic() > deadline:
                        raise OutboxError(
                            f"{url} took longer than {DEADLINE_S} s to download"
                        )
                    out.write(chunk)
            if declared is not None and size != declared:
                raise OutboxError(f"{url} ended after {size} of {declared} bytes")
            return path
        except OutboxError:
            if path:
                shutil.rmtree(path.parent, ignore_errors=True)
            raise
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if path:
                shutil.rmtree(path.parent, ignore_errors=True)
            raise OutboxError(f"cannot fetch {url}: {exc}") from None
        finally:
            connection.close()
    raise OutboxError(f"{url} redirected more than {MAX_REDIRECTS} times")
