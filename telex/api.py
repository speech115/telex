import base64
import functools
import importlib
import inspect
import pkgutil
import re
from datetime import UTC, datetime
from typing import Any, ForwardRef, Union, get_args, get_origin

from telethon import utils
from telethon.tl import TLObject, TLRequest, functions, types

SERVICE_PEER = 777000
MAX_SAFE_INT = 2**53
READ_VERBS = ("get", "search", "check", "resolve")
SIDE_EFFECT_READS = {
    "contacts.getLocated",
    "ephemeral.getCallbackAnswer",
    "messages.getBotWidgetQueryAnswer",
    "messages.getBotCallbackAnswer",
    "messages.getInlineBotResults",
    "messages.getMessagesViews",
}
SECRETS = {"autologin_token", "future_auth_token"}
WRITE_ARGUMENTS = {"decline", "password", "revoke", "tmp_password"}
DENIED = re.compile(
    r"^(functions|auth|payments|wallet|smsjobs)\."
    r"|^account\..*(password|authoriz|passkey|email|phone|securevalue|deleteaccount"
    r"|accountttl|takeout)"
    r"|^channels\.editcreator|^messages\.editchatcreator|password",
    re.IGNORECASE,
)
WIPES = {
    "channels.deleteChannel",
    "channels.deleteHistory",
    "messages.deleteChat",
    "messages.deleteHistory",
    "messages.deletePhoneCallHistory",
    "messages.deleteSavedHistory",
    "messages.deleteTopicHistory",
}
HARMLESS = re.compile(
    r"^(payments\.(get|check)"
    r"|account\.get(authorizations|webauthorizations|accountttl)$"
    r"|payments\.(display|save)stargift$|payments\.togglestargiftspinnedtotop$"
    r"|payments\.(create|update|reorder|delete)stargiftcollections?$"
    r"|payments\.togglechatstargiftnotifications$)",
    re.IGNORECASE,
)


class Refused(ValueError):
    def __init__(self, text: str, untrusted: dict | list | None = None):
        super().__init__(text)
        self.untrusted = untrusted


def when(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise Refused("a time needs a UTC offset, like 2026-01-31T18:00:00+04:00")
    return moment


def _classes(package, kind) -> dict[str, type]:
    modules = [package, *(importlib.import_module(f"{package.__name__}.{m.name}") for m in pkgutil.iter_modules(package.__path__))]
    return {
        name_of(c): c
        for m in modules
        for c in vars(m).values()
        if inspect.isclass(c) and issubclass(c, kind) and "CONSTRUCTOR_ID" in vars(c)
    }


def name_of(cls: type) -> str:
    space = cls.__module__.rsplit(".", 1)[-1]
    if not cls.__name__.endswith("Request"):
        return cls.__name__ if space == "types" else f"{space}.{cls.__name__}"
    stem = cls.__name__.removesuffix("Request")
    return f"{space}.{stem[0].lower()}{stem[1:]}"


METHODS = _classes(functions, TLRequest)
TYPES = _classes(types, TLObject)
FAMILIES: dict[int, list[str]] = {}
for _name, _cls in TYPES.items():
    FAMILIES.setdefault(_cls.SUBCLASS_OF_ID, []).append(_name)
ALIASES = {
    alias.removeprefix("Type"): [name_of(c) for c in (get_args(value) or (value,))]
    for m in (types, *(v for v in vars(types).values() if inspect.ismodule(v)))
    for alias, value in vars(m).items()
    if alias.startswith("Type") and (get_origin(value) is Union or inspect.isclass(value))
}


@functools.cache
def is_read(name: str) -> bool:
    if name in SIDE_EFFECT_READS or WRITE_ARGUMENTS & set(fields(METHODS[name])):
        return False
    return name.split(".")[1].startswith(READ_VERBS)


def allowed(name: str, *, write: bool) -> type[TLRequest]:
    cls = METHODS.get(name)
    if cls is None:
        raise Refused(f"unknown method {name}; look it up with `schema`")
    if DENIED.search(name) and not HARMLESS.match(name):
        raise Refused(f"{name} is closed: login, password, sessions, ownership, money")
    if name in WIPES:
        raise Refused(f"{name} is closed: it deletes a whole chat or its history. The owner can do that in Telegram")
    if not write and not is_read(name):
        raise Refused(f"{name} changes Telegram; call it with `do`")
    return cls


@functools.cache
def fields(cls: type) -> dict[str, inspect.Parameter]:
    parameters = inspect.signature(cls.__init__).parameters.items()
    return {k: p for k, p in parameters if k not in ("self", "args", "kwargs")}


def _kind(annotation: Any) -> tuple[str, bool]:
    many = False
    while (args := get_args(annotation)) or isinstance(annotation, ForwardRef):
        if isinstance(annotation, ForwardRef):
            annotation = annotation.__forward_arg__
            break
        many = many or get_origin(annotation) is list
        annotation = args[0]
    name = annotation if isinstance(annotation, str) else annotation.__name__
    return name.removeprefix("Type"), many


def signature(name: str) -> str:
    cls = METHODS.get(name) or TYPES[name]
    parts = []
    for key, p in fields(cls).items():
        kind, many = _kind(p.annotation)
        optional = "?" if p.default is not inspect.Parameter.empty else ""
        parts.append(f"{key}{optional}: {kind}{'[]' if many else ''}")
    return f"{name}({', '.join(parts)})"


def schema(query: str, limit: int = 25) -> dict:
    if query in METHODS or query in TYPES:
        cls = METHODS.get(query) or TYPES[query]
        kinds = {_kind(p.annotation)[0] for p in fields(cls).values()}
        needs = {
            k: [signature(n) for n in ALIASES[k][:20]]
            for k in sorted(kinds & ALIASES.keys())
            if k not in PEERS and k != "MessageEntity"
        }
        result = {"signature": signature(query), "types": needs}
        if query in METHODS:
            closed = DENIED.search(query) and not HARMLESS.match(query)
            result["use"] = "closed" if closed else "get" if is_read(query) else "do"
        return result
    if query in ALIASES:
        return {"constructors": [signature(n) for n in ALIASES[query]]}
    words = query.lower().split()
    hits = [n for n in METHODS if all(w in n.lower() for w in words)]
    return {"methods": [signature(n) for n in sorted(hits, key=len)[:limit]]}


async def _peer(client, ref, kind: str):
    entity = await client.get_input_entity(ref)
    if kind == "InputUser":
        return utils.get_input_user(entity)
    if kind == "InputChannel":
        return utils.get_input_channel(entity)
    peer = utils.get_input_peer(entity)
    if kind == "InputDialogPeer":
        return types.InputDialogPeer(peer)
    return types.InputNotifyPeer(peer) if kind == "InputNotifyPeer" else peer


PEERS = {"InputPeer", "InputUser", "InputChannel", "InputDialogPeer", "InputNotifyPeer"}


async def build(client, cls: type, args: dict) -> TLObject:
    known = fields(cls)
    if unknown := set(args) - set(known) - {"_"}:
        raise Refused(f"unknown {sorted(unknown)}; {signature(name_of(cls))}")
    missing = [k for k, p in known.items() if p.default is inspect.Parameter.empty and args.get(k) is None]
    # Telegram's paging fields: a hash, offset or limit left out means "from the start".
    zero = {k for k in missing if re.search(r"hash|offset|limit|(max|min|add)_(id|date)", k)}
    if hard := [k for k in missing if k not in zero]:
        raise Refused(f"missing {hard}; {signature(name_of(cls))}")
    if args.get("allow_paid_stars"):
        raise Refused("allow_paid_stars spends money; the owner does that in Telegram")
    values = {}
    for key, value in args.items():
        if key != "_":
            values[key] = await _value(client, known[key].annotation, value, key)
    for key in zero:
        kind = _kind(known[key].annotation)[0]
        empty = {"InputPeer": types.InputPeerEmpty(), "str": "", "bytes": b""}
        values[key] = 100 if key == "limit" else empty.get(kind, 0)
    return cls(**values)


async def _value(client, annotation, value, key):
    kind, many = _kind(annotation)
    if value is None:
        return None
    if many:
        if not isinstance(value, list):
            raise Refused(f"{key} is a list of {kind}")
        return [await _value(client, kind, v, key) for v in value]
    if isinstance(value, dict):
        if kind in ("str", "int", "bool", "bytes", "float", "datetime"):
            raise Refused(f"{key} must be {kind}")
        if "_" not in value and "upload" in value:
            return await client.uploaded(value["upload"], kind)
        cls = TYPES.get(value.get("_", ""))
        if cls is None or (kind in ALIASES and name_of(cls) not in ALIASES[kind]):
            raise Refused(f'{key} needs {{"_": one of {ALIASES.get(kind, [])[:20]}}}')
        return await build(client, cls, value)
    if kind in PEERS:
        return await _peer(client, value, kind)
    if kind == "int":
        return int(value)
    if kind == "datetime":
        return when(str(value))
    if kind == "bytes":
        return base64.b64decode(value, validate=True)
    if kind in ALIASES:
        raise Refused(f'{key} needs {{"_": one of {ALIASES[kind][:20]}}}')
    if kind in ("str", "bool") and type(value).__name__ != kind:
        raise Refused(f"{key} must be {kind}")
    return value


def touches_service(obj: Any) -> bool:
    if isinstance(obj, (list, tuple)):
        return any(touches_service(x) for x in obj)
    if not isinstance(obj, TLObject):
        return False
    if getattr(obj, "user_id", None) == SERVICE_PEER:
        return True
    return any(touches_service(v) for v in vars(obj).values())


def dump(obj: Any) -> Any:
    if isinstance(obj, (list, tuple)):
        return [dump(x) for x in obj if not (_about_service(x))]
    if isinstance(obj, TLObject):
        if _about_service(obj):
            return None
        body = {"_": name_of(type(obj))}
        for key, value in vars(obj).items():
            if key.startswith("_") or value is None or value is False or value == []:
                continue
            if key in SECRETS or key == "access_hash" and isinstance(obj, (types.User, types.Channel)):
                continue
            body[key] = dump(value)
        return body
    if isinstance(obj, datetime):
        return obj.astimezone(UTC).isoformat(timespec="seconds")
    if isinstance(obj, bytes):
        return base64.b64encode(obj).decode()
    if type(obj) is int and abs(obj) >= MAX_SAFE_INT:
        return str(obj)
    return obj


def _about_service(obj: Any) -> bool:
    if isinstance(obj, types.User):
        return obj.id == SERVICE_PEER
    if isinstance(obj, types.UpdateShortMessage):
        return obj.user_id == SERVICE_PEER
    message = getattr(obj, "message", None)
    if isinstance(message, TLObject) and _about_service(message):
        return True
    peers = (getattr(obj, k, None) for k in ("peer_id", "from_id", "peer", "saved_from_peer", "reply_to_peer_id"))
    forward = getattr(obj, "fwd_from", None)
    return any(getattr(p, "user_id", None) == SERVICE_PEER for p in peers) or (
        forward is not None and _about_service(forward)
    )
