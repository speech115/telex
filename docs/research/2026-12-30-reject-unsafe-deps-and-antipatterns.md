# Research: reject-unsafe-deps-and-antipatterns

- **Date:** 2026-12-30
- **Verdict:** reject
- **Ask from:** Candidate speedups surfaced during literature review (`#747` 8-piece regular-DC download without live test, `orjson <= 3.13.0`, `OOMScoreAdjust=-300` in `--user` systemd, Telethon `cdn_supported=True`, `entity_cache_limit=1000`, `PRAGMA mmap_size > 0` default, `str.translate(dict)` non-ASCII, `re.IGNORECASE` single regex, `io_uring` C ext, `3.13t`/`PYTHON_JIT=1`, `200`-ID `channels.GetMessagesRequest`)

## Claim

Adopting these performance changes would reduce CPU/I/O or download latency across `G1`–`G4` without violating `P1`, `P3`, `P4`, or `P6`.

## Principles check

- [x] P1 — Safety and Data Integrity Over Speed
- [x] P2 — Eliminate Work Before Cheapening It
- [x] P3 — Three-OS Parity Over Single-OS Cleverness
- [x] P4 — Zero New Dependencies Unless Roofline-Proven
- [x] P6 — Prove Every Claim With Matched Evidence (Live Measurement When Telegram or Network Is the Limiter)

## Goals check

- [x] G1 — Fast Live Tool Calls Split by Telegram Time vs Telex Time
- [x] G2 — Near-Zero Idle Overhead and Bounded Daemon Footprint
- [x] G3 — Wire-Speed Transfers and Self-Healing Sync Without Extra Pauses
- [x] G4 — Minimal Disk Write Amplification and Cross-Platform Responsiveness

- Target metric + baseline: Live download time/pauses (`6.7–6.9 s`, `4` pauses on 42 MB `#750`), JSON serialization, daemon memory/RSS, and text scanning latencies across `G1`–`G4`.
- Guardrails at risk: Memory safety (CVEs), SQLite corruption freedom (`integrity_check`), Telegram flood limits, 3-OS parity, Cyrillic performance.

## Cheapest falsifying check

Desk check against `P1`/`P3`/`P4`/`P6`, source inspection across SQLite, Telethon `1.46.0`, CPython `3.12`, Linux/macOS/Windows kernel docs, and live server comparison for `#747` vs `#750`. Reject immediately upon finding a safety/integrity hazard, 3-OS breakage, or live regression.

## Evidence

- **8-piece regular-DC download concurrency (`#747` → reverted `#750`, `P6`):** Offline fixed-delay mock predicted `43 s → 22 s` for 200 MB, but live server tests on a 42 MB file measured `6.9 s` / `6.7 s` (`4` / `4` pauses) at 4 pieces vs `6.7 s` / `7.7 s` (`16` / `18` pauses — `4×` more pauses, no speedup) at 8 pieces.
- **`orjson <= 3.13.0` (`P1`/`P4`):** Unpatched critical CVEs (`CVE-2026-111186/120506/111182/111189`) AND non-ASCII `PyUnicode` UTF-8 cache makes `loads(str)` **`2.11×` slower** than stdlib `json`.
- **`OOMScoreAdjust=-300` in `--user` systemd (`P3`):** Unprivileged `--user` units lack `CAP_SYS_RESOURCE`, so negative values fail or are ignored; not present on `main` (`service.py` sets only `NoNewPrivileges=yes`) and must not be added.
- **Two-connection RW WAL checkpoint caveat (`P1`):** SQLite `< 3.51.3` (e.g., Ubuntu 24.04's `3.45.1`) has a documented WAL-reset corruption window (`sqlite.org/wal.html#11`), whereas the owner's production server runs SQLite `3.54.1` (fixed). Do not modify `Log._carry()` unless proven that checkpointing neither races on `< 3.51.3` nor blocks the event loop.
- **`cdn_supported=True` in Telethon `1.46.0` (`P1`):** Uncaught `_CdnRedirect`, skips SHA-256 `FileHash` verification, and calls AES-IGE instead of AES-CTR.
- **`entity_cache_limit=1000` (`P2`/`P6`):** Triggers Telethon `updates.py:295-310` `retain()` spin storm (**>121 ms/tick** at 5k channels) whenever `len(cache) > limit` while evicting 0 entries.
- **`str.translate(dict)` non-ASCII & `re.IGNORECASE` single regex (`P6`):** `str.translate` regresses **`3.6×–56.7×`** on Cyrillic (`_PyUnicode_TranslateCharmap` boxing); single `re.IGNORECASE` alternation is **`14×`** slower than flat substring checks.
- **200-ID `channels.GetMessagesRequest` (`P1`/`P6`):** Layer 225/234 caps `getMessages` at **100 IDs** with a 300-ID / 30 s `FloodWait` cliff.
- **Native/runtime detours (`P3`/`P4`):** `io_uring` C ext (`1.06×` naive, Linux-only), `3.13t`/`PYTHON_JIT=1` (`-5% to -20%` on single-loop daemon), SHM IPC (Windows `NULL` ACL, `/dev/shm` 64 MB cap), `PRAGMA mmap_size > 0` default (Windows truncation break, Linux/macOS CoW `SIGBUS`), FTS5 `columnsize=0` (DDL error with `contentless_delete=1` on `3.45.1`).

## Verdict and next step

**Reject.** All listed anti-patterns violate `P1`, `P3`, `P4`, or `P6` with verified evidence. Keep recorded in `docs/research/` so future contributors never re-propose them without new empirical evidence.
