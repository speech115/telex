"""The file of a Telegram login whose key is encrypted, for `telex host`.

Whoever copies such a file, or a backup of it, cannot log in with it. The key that opens it is not in the same folder
(`host.key_of_house`). A program that runs as the same user can read both: this is no protection from the owner of the server."""

import os
from pathlib import Path
from types import SimpleNamespace

from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession

ENV = "TELEX_SESSION_KEY"
KEY = bytes.fromhex(os.environ.pop(ENV, ""))  # popped: programs that Telex starts do not get it
NONCE = 12


class WrongKey(Exception):
    pass


class Sealed(SQLiteSession):
    def __init__(self, path: str | None = None, key: bytes = b""):
        self._box = None
        if key:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # slow to load, and most have no use for it

            self._box = AESGCM(key)
        super().__init__(path)
        self._open()

    def _open(self) -> None:
        if self._box and self._auth_key and (kept := self._auth_key.key):
            from cryptography.exceptions import InvalidTag

            try:
                self._auth_key = AuthKey(data=self._box.decrypt(kept[:NONCE], kept[NONCE:], None))
            except InvalidTag:
                raise WrongKey(f"{self.filename} was encrypted with another key") from None

    def set_dc(self, dc_id, server_address, port) -> None:
        super().set_dc(dc_id, server_address, port)  # reads the key from the file again
        self._open()

    def _update_session_table(self) -> None:
        plain = self._auth_key
        if self._box and plain and plain.key:
            nonce = os.urandom(NONCE)
            self._auth_key = SimpleNamespace(key=nonce + self._box.encrypt(nonce, plain.key, None))
        try:
            super()._update_session_table()
        finally:
            self._auth_key = plain


def at(path: Path | str) -> Sealed | str:
    """What Telethon takes as a session: a plain file, unless this process was given a key."""
    return Sealed(str(path), KEY) if KEY else str(path)
