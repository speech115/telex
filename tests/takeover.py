"""A record of a copy made elsewhere, for the tests that go on from one."""

import json
import sqlite3
from collections import Counter
from pathlib import Path

from telethon.tl import types

from telex import clone, lookup, proof

LEGS = {
    "posts": ("source_peer_id", "destination_peer_id", "cursor", ""),
    "comments": ("discussion_source_peer_id", "discussion_destination_peer_id",
                 "discussion_cursor", "discussion_"),
}  # fmt: skip


TABLES = ("id_map", "anchor_map", "caption_rest_map", "edit_map", "discussion_id_map",
          "discussion_caption_rest_map", "discussion_edit_map")


def state(path, pairs, helpers=None, comments=False, top=6):
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE meta(version, account_user_id, source_peer_id, destination_peer_id, cursor,"
        " discussion_source_peer_id, discussion_destination_peer_id, discussion_cursor);"
        + "".join(f"CREATE TABLE {n}(source, dest);" for n in TABLES) + "PRAGMA user_version=6;")
    tail = (11, 12, 2) if comments else (None, None, 0)
    db.execute("INSERT INTO meta VALUES(6,7,1,2,?,?,?,?)", (top, *tail))
    db.executemany("INSERT INTO id_map VALUES(?,?)", pairs.items())
    db.executemany("INSERT INTO caption_rest_map VALUES(?,?)", (helpers or {}).items())
    if comments:
        db.execute("INSERT INTO discussion_id_map VALUES(2,2)")
    db.commit()
    return path


def legs(path: Path) -> tuple[int, dict[str, dict]]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        meta = db.execute("SELECT * FROM meta").fetchone()
        if meta["version"] is None or db.execute("PRAGMA user_version").fetchone()[0] != 6:
            raise SystemExit(f"{path.name}: unknown clone version")

        def table(name: str) -> dict[int, int]:
            return dict(tuple(r) for r in db.execute(f"SELECT source, dest FROM {name}"))

        found = {}
        for leg, (source, copy, cursor, prefix) in LEGS.items():
            if meta[source] and meta[copy]:
                # Telegram itself repeats a post in the comments; the proof pairs those anew.
                anchors = set(table("anchor_map").values()) if prefix else set()
                extra = [table(f"{prefix}{t}") for t in ("caption_rest_map", "edit_map")]
                found[leg] = {
                    "source": meta[source], "copy": meta[copy], "top": meta[cursor],
                    "pairs": table(f"{prefix}id_map"),
                    "helpers": frozenset(d for t in extra for d in t.values()) | anchors,
                }  # fmt: skip
        return meta["account_user_id"], found
    finally:
        db.close()


async def adopt(client, state: Path, old: Path) -> dict:
    owner, found = legs(old)
    if (await client.get_me()).id != owner:
        raise clone.Stop("this clone belongs to another account")
    if "posts" not in found:
        raise clone.Stop("this clone has no posts")
    top, result, ready = found["posts"], {}, []
    for leg, part in found.items():
        name = f"{'talk' if leg == 'comments' else 'clone'}-{part['source']}-{part['copy']}.db"
        if (state / name).exists():
            if (here := clone.Ledger(state / name)).owner is None:
                here.owner = owner
                result[leg] = {"here_already": True, "owner": "written down now"}
                continue
            if leg == "posts" or "here_already" in result["posts"]:  # comments alone: a takeover was cut off
                raise clone.Stop("this clone is here already")
            here.db.close()
        above = top["source"] if leg == "comments" else None
        source = await lookup.every_id(client, part["source"], at_least=max(part["pairs"], default=0))
        copy = await lookup.every_id(client, part["copy"])
        twins = {}
        if leg == "comments":
            posts = clone.Posts(top["source"], top["copy"], top["pairs"])
            twins = clone.mirrored(lookup.repeated(source, top["source"]), copy, posts)
        fresh = state / f"{name}.new"
        fresh.unlink(missing_ok=True)
        voices = above or await clone.group_chat(client, part["source"])
        shown = clone.signed(source, above or part["source"], copy, part["pairs"]) if voices else source
        marks = {i: clone.mark(m) for i, m in source.items()
                 if m and not isinstance(m, types.MessageService)}  # fmt: skip
        result[leg] = take(taken := clone.Ledger(fresh), part, shown, copy, twins, marks)
        taken.owner = owner
        taken.db.close()
        ready.append((fresh, state / name))
    for fresh, final in reversed(ready):  # the posts last: their ledger says that all of it is here
        fresh.replace(final)
    return result


def take(ledger: clone.Ledger, part: dict, source: dict, copy: dict, twins: dict,
         marks: dict) -> dict:  # fmt: skip
    pairs = {s: d for s, d in part["pairs"].items() if s not in twins}
    report = proof.audit(source, copy, pairs, top=max([part["top"], *pairs]), mirrored=twins)
    why, kept, left, seen = "the other program lost it", {}, {}, set()
    for i, outcome in report.outcomes.items():
        if outcome == "COPY MISSING":
            left[i] = "its copy was deleted"
        elif outcome == "UNACCOUNTED" and isinstance(source.get(i), types.MessageService):
            left[i] = f"service: {type(source[i].action).__name__}"
        elif outcome == "UNACCOUNTED":
            left[i] = "the other program did not copy it"
        elif i in pairs and pairs[i] in seen:
            left[i] = "it shares its copy with another message"
        elif i in pairs:
            kept[i] = pairs[i]
            seen.add(pairs[i])
    losses = {i: dict.fromkeys(names, why) for i, names in report.different.items() if i in kept}
    for i in report.rehash & set(kept):
        losses.setdefault(i, {})["file"] = "the other program uploaded it anew; bytes not compared"
    ledger.begin(part["source"], part["copy"], max(copy, default=0))
    write(ledger, kept, left, losses, {i: marks[i] for i in kept if i in marks})
    if set(pairs) - set(kept) - set(left):
        raise clone.Stop("an old pair would be forgotten")
    return {"old_pairs": len(part["pairs"]), "taken": len(kept), "posts_repeated": len(twins),
            "left_out": dict(Counter(left.values())), "with_losses": len(losses)}  # fmt: skip


def write(self, pairs: dict, left: dict, losses: dict, marks: dict[int, str]) -> None:
    with self.db:
        self.db.executemany("INSERT INTO ledger(id, left_out) VALUES(?,?)", left.items())
        self.db.executemany("INSERT INTO ledger(id, copy, losses) VALUES(?,?,?)",
                            [(i, copy, json.dumps(losses.get(i, {}))) for i, copy in pairs.items()])  # fmt: skip
        self.db.executemany("INSERT INTO marks VALUES(?,?)", marks.items())
