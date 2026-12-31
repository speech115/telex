# Telex Design Principles

Principles are durable tradeoff rules for Telex. Order equals priority when two principles conflict.

## P1 — Safety and Data Integrity Over Speed

- **Rule:** When a performance optimization risks silent data loss, database corruption, account bans, or unintended Telegram writes, reject or redesign it rather than shipping the faster unsafe path.
- **Because:** Telex manages real personal Telegram accounts and local archives; a single silent message drop, database corruption, or unasked `send` destroys trust that milliseconds cannot buy back.
- **Example:** Reject `PRAGMA synchronous=OFF`, `immutable=1` on active WAL databases, `orjson <= 3.13.0` (unpatched critical CVEs), and bypassing file-hash verification on CDN downloads, even when they benchmark faster.

## P2 — Eliminate Work Before Cheapening It

- **Rule:** When optimizing a slow path, remove unnecessary work, redundant RPCs, duplicate serialization, and idle polling before tuning micro-operations or adding native accelerators.
- **Because:** Removing unnecessary work (don't do it → don't do it again → do it less → do it later → do it concurrently → do it cheaper) yields larger wins with simpler code than micro-tuning work that should not happen at all.
- **Example:** Eliminate full-table scans (`#735`, `#753`) and replace fixed-interval polling loops with event-driven wakeups before considering native codecs or C extensions.

## P3 — Three-OS Parity Over Single-OS Cleverness

- **Rule:** When an OS-specific fast path improves Linux or macOS at the expense of Windows correctness or breaks `AGENTS.md` Rule 3 (`fcntl`, Unix sockets, or signals outside `locks.py`, `local.py`, `call.py`, `service.py`), keep the portable core clean and guard OS fast paths behind explicit fallbacks.
- **Because:** Telex runs as a daily daemon on macOS, Linux, and Windows; unguarded OS assumptions (`mmap_size`, `os.pread`, `AF_UNIX`, or systemd privilege directives) break real users' machines silently.
- **Example:** Guard hard-linking and positional reads behind cross-platform fallbacks, and keep `PRAGMA mmap_size=0` on Windows and macOS.

## P4 — Zero New Dependencies Unless Roofline-Proven

- **Rule:** When Python's standard library and already-installed libraries (`telethon`, `cryptg`, `cryptography`, `httpx2`, `sqlite3`, `mcp`, `uvicorn`) can keep Telex overhead negligible relative to hardware, network, and Telegram limits, choose zero new dependencies over adding a package.
- **Because:** Every new dependency expands supply-chain risk, cross-OS wheel maintenance (including Windows ARM64 and Intel macOS), startup cost, and owner approval burden (`CONTRIBUTING.md`).
- **Example:** Reject `orjson` and defer optional accelerators (`msgspec`, `uvloop`) unless live traces show Python serialization or loop overhead still materially affects real user wait time after zero-dependency fixes are exhausted.

## P5 — Prioritize by Share of Real User Waiting Time, Not Microbenchmark Multipliers

- **Rule:** When choosing what to optimize next, rank work by the share of real user waiting time (or real idle resource burn) it removes rather than by isolated microbenchmark speedup multipliers.
- **Because:** A `1,000×` speedup on an operation that accounts for `0.2 ms` of a `2,000 ms` call saves `0.01%` of user wait time, while cutting a `1,200 ms` local stall in `read`, `chats`, or `search` to `< 50 ms` cuts user wait time dramatically (Amdahl's law).
- **Example:** Diagnose and fix pure-local `read`, `chats`, and `search` calls taking `> 1 s` with zero Telegram RPCs (visible in `calls.jsonl`) before landing isolated `3×–200×` micro-optimizations on helpers that rarely appear in live calls.

## P6 — Prove Every Claim With Matched Evidence (Live Measurement When Telegram or Network Is the Limiter)

- **Rule:** When deciding adopt/adapt/reject for an optimization, require reproducible interleaved (`AB/BA`, `N >= 6`, target `8..15`) measurements with error counts, work counts, and guardrails—and when the limiter is Telegram or the network, adopt only after a live measurement against real Telegram rather than an offline mock alone.
- **Because:** Offline mocks assume fixed per-request latency and omit Telegram's dynamic rate limits, DC routing, and flood control, while intuition often mispredicts real CPython and Telegram behavior.
- **Example:** In `#747`, raising single-file download concurrency from 4 to 8 pieces looked `2×` faster in an offline fixed-delay mock (`43 s → 22 s`), but on the live server a 42 MB file took `6.9 s` and `6.7 s` (`4` and `4` pauses) with 4 pieces vs `6.7 s` and `7.7 s` (`16` and `18` pauses — `4×` more pauses, no speedup) with 8 pieces, forcing revert `#750`.

## P7 — Small Verifiable Units Over Monolithic Rewrites

- **Rule:** When landing improvements to Telex, split them into independent, test-first, reversible PRs (`one change = one PR` to `main`) rather than bundling unrelated subsystems into one large diff.
- **Because:** Isolated PRs preserve git bisectability, keep blast radius small, enable clean live before/after measurement on each change, and prevent a regression in one subsystem from blocking safe wins in another (`AGENTS.md` Rule 5).
- **Example:** Land `history.py` flood-wait pace recovery, local `read`/`chats`/`search` latency fixes, session caching, and zero-poll waiting as separate PRs rather than one combined optimization branch.
