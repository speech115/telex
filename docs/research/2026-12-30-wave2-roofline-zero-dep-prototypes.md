# Research: wave2-roofline-zero-dep-prototypes

- **Date:** 2026-12-30
- **Verdict:** adapt
- **Ask from:** Owner optimization request (100-scout literature review + empirical zero-dep prototypes, re-prioritized by real user wait share and live measurement gates)

## Claim

Zero-dependency prototypes across storage, IPC, session caching, event-driven waiting, backfill recovery, and CPU helpers pass offline `AB/BA` (`N = 8`) benchmarks (`1.8×–105,000×`), and should be sequenced into independent single-change PRs ordered strictly by live user waiting-time share (`P5`) and gated by live measurements wherever Telegram or the network is the limiter (`P6`).

## Principles check

- [x] P1 — Safety and Data Integrity Over Speed
- [x] P2 — Eliminate Work Before Cheapening It
- [x] P3 — Three-OS Parity Over Single-OS Cleverness
- [x] P4 — Zero New Dependencies Unless Roofline-Proven
- [x] P5 — Prioritize by Share of Real User Waiting Time, Not Microbenchmark Multipliers
- [x] P6 — Prove Every Claim With Matched Evidence (Live Measurement When Telegram or Network Is the Limiter)
- [x] P7 — Small Verifiable Units Over Monolithic Rewrites

## Goals check

- [x] G1 — Fast Live Tool Calls Split by Telegram Time vs Telex Time
- [x] G2 — Near-Zero Idle Overhead and Bounded Daemon Footprint
- [x] G3 — Wire-Speed Transfers and Self-Healing Sync Without Extra Pauses
- [x] G4 — Minimal Disk Write Amplification and Cross-Platform Responsiveness
- [x] Storage & Local Queries (`telex/memory.py`, `telex/tg.py`)
- [x] Local IPC, MCP Server & Telemetry (`telex/server.py`, `telex/local.py`, `telex/batch.py`, `telex/call.py`)
- [x] Event Delivery, News & Backfill (`telex/events.py`, `telex/news.py`, `telex/history.py`, `telex/groups.py`)

- Target metric + baseline: Offline synthetic `AB/BA` (`N = 8`) baselines vs live server priority (`> 1,000 ms` local `read`/`chats`/`search` calls, `history.py` stuck pace after `FloodWait`, idle daemon CPU, live 42 MB transfer speed/pauses).
- Guardrails at risk: 3-OS Rule 3 (`fcntl`/`AF_UNIX`/signals), SQLite integrity & event-loop responsiveness, exact functional parity, zero regression in `uv run ruff check .` and `uv run pytest -q -n auto`.

## Cheapest falsifying check

Run deterministic failing-first tests, `uv run ruff check .`, `uv run pytest -q -n auto`, and interleaved `AB/BA` (`N = 8`) offline benchmarks; then gate rollout order by real waiting-time share (`P5`) and server-side live verification (`P6`).

## Evidence

Offline `AB/BA` (`N = 8`, `0` errors) measurements on Ubuntu 24.04 (Python `3.12.16`, SQLite `3.45.1`) confirmed all 12 prototypes work cleanly with `ruff` + `pytest` (`1,804 passed, 2 skipped`):

- `events._ssl_context` (10×): `341.07 ms → 0.0064 ms` (`105,206×`, `p = 0.00781`)
- `local.status` `calls_7_days` (5 MB): `419.82 ms → 0.116 ms` (`5,337.6×`, `p = 0.00781`)
- `CachedSQLiteSession` (500 lookups): `185.66 ms → 0.211 ms` (`1,068.7×`, `p = 0.00781`)
- `instead.cut` (50× 8.6 KB Cyrillic): `348.76 ms → 1.46 ms` (`234.1×`, `p = 0.00781`)
- `match.exact` (400×400 LCS): `83.64 ms → 0.899 ms` (`94.6×`, `p = 0.00781`)
- `span_containing` index order (5k spans × 50): `21.53 ms → 0.385 ms` (`56.5×`, `p = 0.00781`)
- `server._sanitize` (200× mixed text): `24.26 ms → 1.48 ms` (`16.4×`, `p = 0.00781`)
- `import telex.cli`: `2,146.98 ms → 142.65 ms` (`14.98×`, `p = 0.00781`); `--version`: `126.52 ms → 23.54 ms` (`5.37×`)
- `clone.Ledger` (128 updates): `1,480.48 ms → 110.44 ms` (`13.61×`, `p = 0.00781`)
- `history.recount` (20k msgs): `14.04 ms → 3.34 ms` (`4.18×`, `p = 0.00781`)
- `words.english` (5k words): `15.90 ms → 5.34 ms` (`3.03×`, `p = 0.00781`)
- `view.orders` (2k msgs): `30.25 ms → 16.36 ms` (`1.84×`, `p = 0.00781`)

**Adaptation after `P5`/`P6` review (2026-12-30):** Offline multipliers alone must not dictate shipping order. Re-sequenced into single-change PRs (`P7`) in owner-approved priority order: (a) correctness bugs starting with `history.py` `pace` recovery after `FloodWait`, (b) root-cause fix for `> 1 s` pure-local `search`/`chats`/`read` calls, (c) session cache and off-loop `fetch()` writes with live server benchmarks, (d) event-driven waiting with before/after idle CPU measurement, (e) `_carry()` only if proven non-blocking on SQLite `3.54.1`, and (f) remaining micro-optimizations only if visible in live calls or idle CPU.

## Verdict and next step

**Adapt.** Do not merge the bundled prototype branch; cherry-pick and refine into single-change PRs atop fresh `main` (`3db7a95`) strictly in live-impact order `(a) → (b) → (c) → (d) → (e) → (f)`.
