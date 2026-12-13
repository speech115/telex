"""Send intents: adopt what a crashed run sent but never recorded.

Before a batch or a caption rest goes out, its leg's intent (the source ids
and idempotency `random_ids` it copies) is saved; the save that maps the
confirmed copies clears it. A run killed between Telegram's send and that save
leaves the intent behind, and the next run's tail guard would otherwise refuse
the unrecorded copies.

``guard_tail`` settles a leftover intent first. Past the recorded tail it
finds either nothing (the send never landed, so the intent is dropped and the
batch is sent again) or exactly the copies the intent names, which it maps in
id order. Anything else stays unexplained and the tail guard refuses it, as
before: manual repair.
"""

from __future__ import annotations

from telethon.tl import types

from tgcli.clone import discussion, state
from tgcli.clone.legs import AnyLeg
from tgcli.errors import PolicyError
from tgcli.output import note


def _leg_key(leg: AnyLeg | str) -> str:
    return leg if isinstance(leg, str) else leg.kind


def begin(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    kind: str,
    sources,
    *,
    random_ids=None,
    edit_ts: int | None = None,
    rest_sources=None,
    rest_limits: dict[int, int] | None = None,
    title: str | None = None,
) -> None:
    """Save the intent and its idempotency random_ids before the send it names."""
    record: dict = {"kind": kind, "sources": list(sources)}
    if random_ids is not None:
        record["random_ids"] = [int(rid) for rid in random_ids]
    if edit_ts is not None:
        record["edit_ts"] = int(edit_ts)
    if rest_sources:
        record["rest_sources"] = [int(sid) for sid in rest_sources]
    if rest_limits:
        record["rest_limits"] = {str(int(k)): int(v) for k, v in rest_limits.items()}
    if title is not None:
        record["title"] = title
    clone_state.send_intents[_leg_key(leg)] = record
    state.save(clone_state)


def mark_rest_pending(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    rest_limits: dict[int, int],
) -> None:
    """Record that the active send intent has split caption/text rests to follow."""
    key = _leg_key(leg)
    intent = clone_state.send_intents.get(key)
    if intent is None or not rest_limits:
        return
    intent["rest_sources"] = [int(sid) for sid in rest_limits]
    intent["rest_limits"] = {str(int(k)): int(v) for k, v in rest_limits.items()}
    state.save(clone_state)


def record_pending_rests(
    clone_state: state.CloneState,
    leg: AnyLeg | str,
    rest_limits: dict[int, int],
) -> None:
    """Persist exact split limits for already-landed posts awaiting caption rests."""
    if not rest_limits:
        return
    clone_state.send_intents[_leg_key(leg)] = {
        "kind": "pending_rest",
        "sources": [int(sid) for sid in rest_limits],
        "rest_limits": {str(int(k)): int(v) for k, v in rest_limits.items()},
    }
    state.save(clone_state)


def settle(clone_state: state.CloneState, leg: AnyLeg | str) -> None:
    """Drop the intent; the caller's next save makes that durable together
    with the mapping it recorded."""
    clone_state.send_intents.pop(_leg_key(leg), None)


def _matches_topic_create(item, expected_title: str | None) -> bool:
    action = getattr(item, "action", None)
    if not isinstance(action, types.MessageActionTopicCreate):
        return False
    return expected_title is None or action.title == expected_title


async def guard_tail(
    tg, destination, leg: AnyLeg, recorded_last_id, label, expected
) -> list:
    """The tail guard, after adopting what a leftover intent explains.

    Returns the full destination tail read during the guard check so callers
    can reuse it (e.g. indexing discussion auto-forward anchors) with zero
    extra RPCs.
    """
    clone_state = leg.clone_state
    intent = clone_state.send_intents.get(leg.kind)
    unexpected, scanned = await discussion.scan_tail(
        tg, destination, recorded_last_id, label, expected
    )
    if intent is not None:
        sources = intent["sources"]
        if intent["kind"] == "pending_rest":
            if not unexpected:
                return scanned
        elif not unexpected:
            if intent["kind"] == "rest" and intent.get("rest_limits"):
                clone_state.send_intents[leg.kind] = {
                    "kind": "pending_rest",
                    "sources": list(sources),
                    "rest_limits": dict(intent["rest_limits"]),
                }
            else:
                settle(clone_state, leg)
            state.save(clone_state)
            return scanned
        elif len(unexpected) == len(sources):
            if intent["kind"] == "topic":
                if not _matches_topic_create(unexpected[0], intent.get("title")):
                    raise PolicyError(
                        f"clone {label} has unexpected tail messages; "
                        "manual repair is required",
                        unexpected=len(unexpected),
                    )
                clone_state.record_topic(sources[0], unexpected[0].id)
                settle(clone_state, leg)
            elif intent["kind"] == "rest":
                leg.record_raw_caption_rest(sources[0], unexpected[0].id)
                settle(clone_state, leg)
            elif intent["kind"] == "edit":
                adopted_ts = intent.get("edit_ts")
                if not isinstance(adopted_ts, int):
                    adopted_ts = leg.last_raw_edit_date(sources[0])
                leg.record_raw_edit(sources[0], unexpected[0].id, adopted_ts)
                settle(clone_state, leg)
            else:
                for source_id, item in zip(sources, unexpected, strict=True):
                    leg.record_raw_mapping(source_id, item.id)
                rest_sources = intent.get("rest_sources") or []
                if rest_sources:
                    first_rest = min(int(sid) for sid in rest_sources)
                    advance_to = max(
                        (sid for sid in sources if sid < first_rest), default=0
                    )
                    if advance_to:
                        leg.cursor = max(leg.cursor, advance_to)
                    rest_limits = intent.get("rest_limits") or {}
                    clone_state.send_intents[leg.kind] = {
                        "kind": "pending_rest",
                        "sources": [int(sid) for sid in rest_sources],
                        "rest_limits": {
                            str(int(sid)): int(rest_limits[str(int(sid))])
                            for sid in rest_sources
                            if str(int(sid)) in rest_limits
                        },
                    }
                else:
                    leg.cursor = max(leg.cursor, sources[-1])
                    settle(clone_state, leg)
            state.save(clone_state)
            note(
                f"clone {label}: adopted {len(sources)} message(s) an interrupted "
                "run sent but did not record"
            )
            return scanned
    if unexpected:
        raise PolicyError(
            f"clone {label} has unexpected tail messages; manual repair is required",
            unexpected=len(unexpected),
        )
    return scanned
