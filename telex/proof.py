import functools
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from telethon.tl import TLObject, types

# Set by Telegram itself or by other people; no client can write them into a copy.
IMPOSSIBLE = frozenset({
    "id", "peer_id", "date", "out", "mentioned", "media_unread", "post", "from_scheduled",
    "legacy", "edit_hide", "offline", "video_processing_pending",
    "paid_suggested_post_stars", "paid_suggested_post_ton", "from_boosts_applied",
    "from_rank", "saved_peer_id", "via_business_bot_id", "guestchat_via_from", "views",
    "forwards", "replies", "edit_date", "reactions", "restriction_reason", "ttl_period",
    "quick_reply_shortcut_id", "factcheck", "report_delivery_until_date",
    "paid_message_stars", "suggested_post", "schedule_repeat_period",
    "summary_from_language", "noforwards", "reactions_are_possible",
})  # fmt: skip
# Per-session or per-server handles inside media, never content.
HANDLES = frozenset({"access_hash", "file_reference", "dc_id", "results"})
FILES = (types.Document, types.Photo)
_FILE_SKIP = HANDLES | {"id", "date", "thumbs", "video_thumbs"}
_POLL_SKIP = HANDLES | {"id", "hash", "creator"}


@functools.cache
def tl_fields(cls: type) -> tuple[str, ...]:
    code = getattr(cls.__init__, "__code__", None)  # a constructor without fields has none
    return tuple(k for k in code.co_varnames[1 : code.co_argcount + code.co_kwonlyargcount] if k[0] != "_") if code else ()




def field_names(value) -> tuple[str, ...]:
    if not isinstance(value, TLObject):
        return tuple(k for k in value.to_dict() if k != "_")
    known = tl_fields(type(value))
    return (*known, *(k for k in vars(value).keys() - known if k[0] != "_" and k != "named"))


def fields(value, renditions: bool):
    names = {k: getattr(value, k, None) for k in field_names(value)}
    if not renditions and isinstance(value, types.MessageMediaDocument) and isinstance(value.document, types.Document):
        names.pop("alt_documents", None)
    return names


def plain(value, *, renditions: bool = False) -> Any:
    if isinstance(value, types.WebPage):
        return {"_": "WebPage", "url": value.url}
    if isinstance(value, TLObject) or hasattr(value, "to_dict"):
        skip = _FILE_SKIP if isinstance(value, FILES) else _POLL_SKIP if isinstance(value, types.Poll) else HANDLES
        found = {k: plain(v, renditions=renditions) for k, v in fields(value, renditions).items() if k not in skip}
        return {"_": type(value).__name__} | {k: v for k, v in found.items() if v}
    if isinstance(value, list | tuple):
        return [plain(v, renditions=renditions) for v in value]
    return value


def files(value, *, renditions: bool = False) -> list[tuple[str, int]]:
    if isinstance(value, FILES):
        return [(type(value).__name__, value.id)]
    if isinstance(value, types.WebPage):
        return []
    if isinstance(value, TLObject) or hasattr(value, "to_dict"):
        value = list(fields(value, renditions).values())
    return [f for v in value for f in files(v, renditions=renditions)] if isinstance(value, list | tuple) else []


@dataclass
class Report:
    top: int
    waiting: int = 0
    outcomes: dict[int, str] = field(default_factory=dict)
    different: dict[int, list[str]] = field(default_factory=dict)
    impossible: Counter = field(default_factory=Counter)
    explained: dict[int, dict[str, str]] = field(default_factory=dict)
    rehash: set[int] = field(default_factory=set)
    strays: list[int] = field(default_factory=list)
    notes: list[int] = field(default_factory=list)
    doubled: list[int] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        settled = set(self.outcomes) == set(range(1, self.top + 1))
        bad = any(o in ("UNACCOUNTED", "COPY MISSING", "deleted, copy missing", "deleted, copy unverified") or (
            o.startswith("left out") and not o.startswith(("left out: service", "left out: its post was deleted")))
            for o in self.outcomes.values())  # fmt: skip
        return settled and not (
            bad or self.different or self.rehash or self.strays or self.doubled
        )

    def summary(self) -> dict:
        kinds = Counter(self.outcomes.values())
        fields = Counter(f for names in self.different.values() for f in names)
        return {
            "ok": self.ok, "ids": self.top, "waiting": self.waiting, "outcomes": dict(kinds),
            "different_fields": dict(fields), "bytes_to_check": len(self.rehash),
            "extra_in_copy": len(self.strays), "own_notes": len(self.notes), "shared_copies": len(self.doubled),
            "told_in_words": sorted(i for i, r in self.explained.items() if "words" in r)[:50],
            "impossible_to_copy": dict(self.impossible),
            "known_losses": dict(Counter(
                f"{f}: {why}" for r in self.explained.values() for f, why in r.items())),
        }  # fmt: skip


def after_deletion(copy: dict[int, Any], dest: int) -> str:
    if dest in copy and copy[dest] is None:
        return "deleted, copy missing"
    message = copy.get(dest)
    if isinstance(message, types.Message) and message.id == dest:
        return "deleted, copy kept"
    return "deleted, copy unverified"


def audit(
    source: dict[int, Any],
    copy: dict[int, Any],
    pairs: dict[int, int],
    *,
    top: int,
    reasons: dict[int, str] | None = None,
    helpers: frozenset[int] = frozenset(),
    mirrored: dict[int, int] | None = None,
    allowed: dict[int, dict[str, str]] | None = None,
    notes: frozenset[int] = frozenset(),
) -> Report:
    report, reasons, mirrored = Report(top), reasons or {}, mirrored or {}
    pairs = pairs | mirrored
    back: dict[int, list[int]] = defaultdict(list)
    for s, d in pairs.items():
        back[d].append(s)
    report.doubled = sorted(d for d, s in back.items() if len(s) > 1)
    report.strays = sorted(
        d for d, m in copy.items()
        if m and d not in back and d not in helpers and d not in notes and not isinstance(m, types.MessageService)
    )  # fmt: skip
    report.notes = sorted(notes)
    albums, copied_albums = members(source), members(copy)
    for i in range(1, top + 1):
        if i not in source:
            report.outcomes[i] = "UNACCOUNTED"
        elif source[i] is None:
            report.outcomes[i] = after_deletion(copy, pairs[i]) if i in pairs else "absent in source"
        elif i not in pairs:
            report.outcomes[i] = f"left out: {reasons[i]}" if i in reasons else "UNACCOUNTED"
        elif not copy.get(pairs[i]):
            report.outcomes[i] = "COPY MISSING"
        elif i in mirrored:
            report.outcomes[i] = "mirrored post"
        else:
            report.outcomes[i] = "copied"
            a, b = source[i], copy[pairs[i]]
            found = differences(a, b, pairs, report.impossible)
            want = [pairs.get(x) for x in albums.get(a.grouped_id, [])]
            got = [d for d in copied_albums.get(b.grouped_id, [])
                   if d not in back or any(source.get(s) for s in back[d])]  # fmt: skip
            if want != got and max(len(want), len(got)) > 1:
                found.append("grouped_id")
            known = (allowed or {}).get(i, {})
            if "reply_to" in found and cut_off(a, b, source, pairs, allowed or {}):
                known = {"reply_to": "a message between it and the start of its thread is gone"} | known
            if losses := {f: known[f] for f in found if f in known}:
                report.explained[i] = losses
            if found := sorted(set(found) - set(known)):
                report.different[i] = found
            left, right = ([*files(m.media), *files(m.rich_message)] for m in (a, b))
            if left != right and "file" in known:
                report.explained.setdefault(i, {})["file"] = known["file"]
            elif left != right:
                report.rehash.add(i)
    return report


def members(messages: dict[int, Any]) -> dict[int, list[int]]:
    albums = defaultdict(list)
    for i, m in sorted(messages.items()):
        if m and m.grouped_id:
            albums[m.grouped_id].append(i)
    return albums


def differences(a, b, pairs: dict[int, int], impossible: Counter) -> list[str]:
    found = [] if type(a) is type(b) else ["type"]
    for name in sorted({*field_names(a), *field_names(b)} - {"grouped_id"}):
        if name == "reply_to":
            x, y = parent(a, pairs), parent(b, None)
        else:
            x, y = (plain(getattr(m, name, None)) or None for m in (a, b))
        if name == "media" and isinstance(a.media, types.MessageMediaWebPage) and x and y:
            # Who asked for the preview, the author or Telegram; the reader sees the same one.
            x, y = ({k: v for k, v in side.items() if k != "manual"} for side in (x, y))
        if x == y:
            continue
        if name in IMPOSSIBLE:
            impossible[name] += x is not None
        else:
            found.append(name)
    return found


def cut_off(a, b, source: dict, pairs: dict[int, int], allowed: dict) -> bool:
    """Same answer, another start of the thread: Telegram counts it from the last whole link."""
    x, y = (dict(parent(*side) or {}) for side in ((a, pairs), (b, None)))
    above, top = getattr(a.reply_to, "reply_to_msg_id", None), x.pop("reply_to_top_id", None)
    if not top or x != {k: v for k, v in y.items() if k != "reply_to_top_id"}:
        return False
    first, seen = a.reply_to.reply_to_top_id, set()
    while above and above != first and above not in seen:
        seen.add(above)
        if source.get(above) is None or "reply_to" in allowed.get(above, {}):
            return True
        above = getattr(source[above].reply_to, "reply_to_msg_id", None)
    return False


def parent(message, pairs: dict[int, int] | None):
    header = message.reply_to
    if header is None:
        return None
    shape = plain(header)
    foreign = getattr(header, "reply_to_peer_id", None)
    for name in ("reply_to_msg_id", "reply_to_top_id"):
        old = shape.get(name)
        if old and pairs is not None and not foreign:
            shape[name] = pairs.get(old, f"uncopied {old}")
            if name == "reply_to_top_id" and old not in pairs:
                del shape[name]
    return shape
