# Research: proof-tl-fields-adaptation

- **Date:** 2026-12-30
- **Verdict:** adapt
- **Ask from:** Proposal to replace recursive `TLObject.to_dict()` in `proof.py`, `match.py`, and `carry.py` with cached `__init__` field lists + `vars(obj)` union

## Claim

Replacing `TLObject.to_dict()` with cached field inspection in `proof.differences()`, `proof.plain()`, `match.things()`, and `carry.swapped()` will reduce clone verification CPU cost by `>= 2×` with `0` `to_dict()` calls and `100%` parity on `tests/test_proof.py` and `tests/test_clone.py`, consistent with `P1`, `P2`, `P5`, and `P6`.

## Principles check

- [x] P1 — Safety and Data Integrity Over Speed
- [x] P2 — Eliminate Work Before Cheapening It
- [x] P5 — Prioritize by Share of Real User Waiting Time, Not Microbenchmark Multipliers
- [x] P6 — Prove Every Claim With Matched Evidence (Live Measurement When Telegram or Network Is the Limiter)

## Goals check

- [x] G1 — Fast Live Tool Calls Split by Telegram Time vs Telex Time

- Target metric + baseline: `proof.differences()` on 100 `Message+Photo` pairs, baseline `18.21 ms` (`[17.92, 19.15] ms`); low priority per `P5` until higher-share live call delays are resolved.
- Guardrails at risk: `tests/test_proof.py::test_damage_to_any_field_is_seen` (dynamic field `from_the_future`), `tests/test_clone.py` (Telex-internal `message.named = True` attribute), zero `to_dict()` calls.

## Cheapest falsifying check

Run `tests/test_proof.py`, `tests/test_clone.py`, and an interleaved `AB/BA` (`N = 8`) benchmark of `proof.differences()` on 100 `Message+Photo` pairs. Adopt/adapt only if `>= 2×` faster with `0` test failures; reject if naive implementation regresses (`< 1.0×`) or breaks `test_clone.py`.

## Evidence

1. **First prototype failed both correctness and speed (`P1` + `P6`):**
   - Naive Python scan `[k for k in vars(obj) if not k.startswith("_") and k not in base_set]` flagged Telex's internal `message.named = True` (`clone.py:357`), breaking 27 tests in `test_clone.py` and `test_breaks.py`.
   - Even after excluding `"named"`, `AB/BA` (`N = 8`) measured `18.95 ms → 20.94 ms` (**`0.91×` regression**, `p = 0.01562`) because per-node Python dict-key scans plus `plain()` calls on ~38 identical/empty `Message` fields cost more bytecode than Telethon's flat `Message.to_dict()` literal.
2. **Adapted prototype (`P2` + C set diff):**
   - Excluded `_INTERNAL_ATTRS = frozenset({"named"})`, used C-level `d.keys() - base_set` in `_extra_fields()`, cached pre-sorted `sorted_base`, flattened `plain()` to build one dict instead of three, and added a `va is vb` / primitive equality short-circuit in `differences()` (preserving `reply_to` parent remapping).
   - Re-measured `AB/BA` (`N = 8`, 2026-12-30): **`18.21 ms [17.92, 19.15] → 5.47 ms [5.31, 6.01]` (`3.32×` faster, `p = 0.00781`, `0` errors, `0` `to_dict()` calls)**.
   - Guardrails: `test_proof.py`, `test_clone.py`, and `test_breaks.py` all 100% green.

## Verdict and next step

**Adapt.** Naive `tl_fields + vars()` regressed `0.91×` and broke `message.named`; the adapted version achieves **`3.32×`** with full parity. Per `P5`, defer landing until higher-share live latency and idle-overhead PRs are completed and only ship if clone verification shows up meaningfully in real runs.
