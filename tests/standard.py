"""The other side of Standard Webhooks, written from its text and not from ours."""

import base64
import hashlib
import hmac


def verify(secret: str, headers: dict, body: bytes) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    words = b".".join([headers["webhook-id"].encode(), headers["webhook-timestamp"].encode(), body])
    want = "v1," + base64.b64encode(hmac.new(key, words, hashlib.sha256).digest()).decode()
    return want in headers["webhook-signature"].split(" ")
