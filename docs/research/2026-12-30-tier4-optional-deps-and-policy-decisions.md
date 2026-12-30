# Research: tier4-optional-deps-and-policy-decisions

- **Date:** 2026-12-30
- **Verdict:** reject
- **Ask from:** Optional dependencies (`msgspec`, `uvloop`+`httptools`, `WarpCrypto` vs LGPLv3 `tgcrypto-c`, native OCR extras, C99 `<1 ms` IPC shim), `WAL+FULL` for `Log`, warm-start snapshot hydration, and `chat_stats` schema changes

## Claim

Adding optional dependencies, switching `Log` off `WAL+NORMAL`, or adding warm-start / `chat_stats` schema layers now would meaningfully cut live user wait time across `G1`–`G4`, consistent with `P1`, `P3`, `P4`, and `P5`.

## Principles check

- [x] P1 — Safety and Data Integrity Over Speed
- [x] P3 — Three-OS Parity Over Single-OS Cleverness
- [x] P4 — Zero New Dependencies Unless Roofline-Proven
- [x] P5 — Prioritize by Share of Real User Waiting Time, Not Microbenchmark Multipliers

## Goals check

- [x] G1 — Fast Live Tool Calls Split by Telegram Time vs Telex Time
- [x] G2 — Near-Zero Idle Overhead and Bounded Daemon Footprint
- [x] G3 — Wire-Speed Transfers and Self-Healing Sync Without Extra Pauses
- [x] G4 — Minimal Disk Write Amplification and Cross-Platform Responsiveness

- Target metric + baseline: Warm CLI IPC (`~23.5 ms` Python `-IS` floor vs `<1 ms` C99 shim), raw HTTP RPS (`11.6k` stdlib vs `48.3k` `uvloop` — converges within `1.17×` at `>= 1.03 ms` handler work), `Log` durability (`WAL+NORMAL` vs `FULL` `4.23 ms` macOS `F_FULLFSYNC`).
- Guardrails at risk: MIT license cleanliness, 3-OS wheel matrix (including Win ARM64 / Intel macOS), simplicity, and focus on real user wait share (`P5`).

## Cheapest falsifying check

Desk check against `P4`, `P5`, license compatibility, and owner policy review (`2026-12-30`). Reject/defer any option that adds external dependencies or tackles negligible share of live call latency.

## Evidence

- **Owner policy confirmed (2026-12-30):**
  - Keep **zero new dependencies** (`P4`): reject adding `msgspec`, `uvloop`, `httptools`, `WarpCrypto`/`tgcrypto-c` (LGPLv3+ conflict), native OCR extras, or native IPC shims.
  - Keep **`WAL+NORMAL`** for `Log` (tail replays cleanly via `catch_up()`, avoiding `4.23 ms` macOS `F_FULLFSYNC` stalls).
  - **Defer** warm-start `<50 ms`, `chat_stats`, and all Tier-4 work until live `calls.jsonl` bottlenecks (`G1`), `history.py` flood recovery (`G3`), session caching / async file writes, and zero-poll idle CPU (`G2`) are resolved and measured.
  - **macOS `ProcessType=Standard`:** defer to its own dedicated PR requiring live speed and idle-power measurements (`G4`, `P6`).
  - **Tier 3 scope narrowed to `media_only` only:** requires a minimal prototype and live alternating test of one 40–200 MB file (with owner OK before running) comparing wall speed and `FloodWait` pauses (`P6`).

## Verdict and next step

**Reject** adding new dependencies or changing `Log` durability now, and **defer** warm-start / `chat_stats` / Tier 4 per `P4` and `P5`. Re-open only if live `calls.jsonl` traces (`G1`) prove a remaining bottleneck after zero-dependency fixes land.
