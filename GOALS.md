# Telex Project Goals

Every goal defines a measurable outcome (not an implementation) with a baseline on `main` (`3db7a95`, after `#754`), a concrete target, a guardrail, and a verification method.

## Project goals

### G1 — Fast Live Tool Calls Split by Telegram Time vs Telex Time

- **Metric:** 7-day `p50` and `p95` wall-clock latency from `calls.jsonl` for `read`, `chats`, `search`, `file`, and `send`, reported separately for **Telegram time** (sum of RPC entries in `wire` without the `wait` ones, whose sleep is inside of the RPC entry already, capped at total `ms`) and **Telex time** (`max(0, ms - telegram_ms)`), plus the count of pure-local calls (`wire == []`) exceeding `1,000 ms`.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`, after `#754`): `local.summary()` currently aggregates total `ms` without splitting Telegram time from Telex time; live server logs on the ~3M-message database show pure-local (`wire == []`) `read`, `chats`, and `search` calls exceeding `1,000 ms`, while live 42 MB `file` downloads take `6.7–6.9 s` (`4` pauses, `#750`). Per-tool 7-day `p50`/`p95` split baselines are recorded from the live server's `calls.jsonl` prior to each PR.
- **Target:** For `read`, `chats`, `search`, `file`, and `send`: Telex time `p50 < 50 ms` and `p95 < 250 ms` on interactive local/cached calls, `0` pure-local (`wire == []`) calls `> 1,000 ms`, and Telegram time bounded strictly by real network RTT, server bandwidth, and Telegram rate limits with no redundant round trips or self-inflicted pauses.
- **Guardrail:** Zero silent message drops, zero unintended Telegram writes, identical tool output semantics, and `uv run ruff check .` + `uv run pytest -q -n auto` 100% green.
- **Method:** Aggregate the 7-day window of `calls.jsonl` on the live server into per-tool `telegram_ms` and `telex_ms` `p50`/`p95` (`read`, `chats`, `search`, `file`, `send`) before and after each PR; reproduce and gate local stalls offline on synthetic multi-100k-message databases.

### G2 — Near-Zero Idle Overhead and Bounded Daemon Footprint

- **Metric:** Daemon idle CPU usage and timer wakeups per second when quiet, steady-state RSS over multi-day uptime, and local `status` call-log aggregation latency on a 5 MB `calls.jsonl`.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`): `>= 27 wakeups/s` across five fixed-interval sleep loops (`news.py` 5 Hz, `events.py` 1 Hz, `Log.keep` 1 Hz, `caught_up` 20 Hz, `history.turn` 20 Hz); `local.summary()` on a 5 MB (`49,019`-line) `calls.jsonl` takes `554.1 ms` p50; in-memory entity and turn caches are unbounded; memory compaction runs once after 300 s and never repeats.
- **Target:** `0` periodic idle polling wakeups/s across waiting loops (`< 5 ms` wakeup latency on new events), near-zero idle CPU on the server, bounded steady-state RSS over multi-day uptime, and `status` call-log aggregation `< 5 ms` p50 on a 5 MB log.
- **Guardrail:** Zero missed wakeups, zero leaked waiters on task cancellation, call-log percentile accuracy within `<= 2%` of exact values, and all `events`, `news`, `history`, and `local` tests passing.
- **Method:** Measure idle daemon CPU and wakeup rate over a 60 s quiet window before and after changes on the server, and run `uv run pytest -q tests/test_events.py tests/test_news.py tests/test_history.py tests/test_local.py`.

### G3 — Wire-Speed Transfers and Self-Healing Sync Without Extra Pauses

- **Metric:** Live single-file transfer speed (`MiB/s`) and `FloodWait` pause count on 40–200 MB files, backfill pace recovery after a `FloodWait`, and message completeness across concurrent reads and gap fills.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`): live 42 MB downloads take `6.7–6.9 s` (`~6.1–6.3 MiB/s`, `4` pauses, `#750`); `history.py` doubles its page interval on every `FloodWait` up to `60 s` and never restores the configured pace afterward; file download writes run synchronously on the event loop; clone transfers commit per piece.
- **Target:** Improved live transfer throughput only when proven with equal or fewer `FloodWait` pauses on real Telegram (`P6`), automatic backfill pace recovery after sustained clean pages, `0 ms` event-loop stalls during file writes, and `0` silent message drops under concurrent reads or gap fills.
- **Guardrail:** Byte-identical transfers (hash-verified), zero chunk-size protocol errors, no increase in `FloodWait` pauses on live measurements, and 100% pass on `tests/test_large.py`, `tests/test_history.py`, `tests/test_speed.py`.
- **Method:** Run alternating live A/B transfers of the same 40–200 MB file (with owner approval) recording wall time, `MiB/s`, and `FloodWait` count, plus `uv run pytest -q tests/test_large.py tests/test_history.py tests/test_speed.py`.

### G4 — Minimal Disk Write Amplification and Cross-Platform Responsiveness

- **Metric:** Redundant disk bytes written and synchronous event-loop disk syscalls during local file retention, webhook delivery, call logging, and message ingestion, plus daemon responsiveness vs idle power across Linux, macOS, and Windows.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`): retaining a local file copies all bytes instead of reusing the same filesystem entry; webhook delivery rewrites `events.json` after each individual event; each tool call appends to `calls.jsonl` synchronously on the event loop; 30k-row local bulk ingest takes `3.59 s` (`8,361 rows/s`); macOS launchd service runs at background QoS (`service.py`), while Linux systemd `--user` sets only `NoNewPrivileges=yes`.
- **Target:** Zero unnecessary full-file byte copies on the same filesystem, at most `1` state-file rewrite per webhook batch, `0` synchronous call-log writes blocking interactive calls on the event loop, and verified macOS responsiveness without unjustified idle power increase.
- **Guardrail:** Crash-safe atomic file updates on Linux, macOS, and Windows, zero database corruption (`PRAGMA integrity_check`), no background checkpointing that blocks the event loop, and strict `AGENTS.md` Rule 3 compliance.
- **Method:** Measure bytes written and event-loop latency in offline storage/IPC tests (`uv run pytest -q tests/test_local.py tests/test_events.py tests/test_service.py`) and compare macOS live speed and idle power in a dedicated PR.

## Subsystem goals

### Storage & Local Queries (`telex/memory.py`, `telex/tg.py`)

- **Metric:** Interactive local `read`, `chats`, and `search` `p50`/`p95` latency on large databases (100k–3M messages) under cold and warm cache, event-loop stall duration during background maintenance, and full-table scan count in hot query plans.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`): on a small warm 30k-row synthetic database, `aloof("read", 100)` is `0.99 ms`, `aloof("search", 50)` is `1.30 ms`, `aloof("held")` is `0.84 ms`, `aloof("busiest")` is `0.85 ms`, `aloof("attached")` is `0.82 ms`, and 30k-row ingest is `3.59 s`; on the owner's ~3M-message server, pure-local `read`, `chats`, and `search` still show `> 1,000 ms` calls (`#753` eliminated two startup scans down to `0.02 s` and `0.04 s`).
- **Target:** Interactive local `read`, `chats`, and `search` `< 50 ms` p50 and `< 250 ms` p95 on large databases, `0` background maintenance pauses `> 50 ms` on the event loop, and `0` unexpected full-table scans on hot queries.
- **Guardrail:** Zero database corruption, zero WAL pinning by idle readers, and 100% read/search recall parity.
- **Method:** Profile local `read`, `chats`, and `search` on a synthetic multi-100k-message database with cold/warm cache and concurrent background writes, plus `EXPLAIN QUERY PLAN` tests in `uv run pytest -q tests/test_memory.py`.

### Local IPC, MCP Server & Telemetry (`telex/server.py`, `telex/local.py`, `telex/batch.py`, `telex/call.py`)

- **Metric:** Output formatting latency for large responses, `status` call-log summary latency on 5 MB logs, serialization passes per local/batch call, and synchronous disk writes per tool call on the event loop.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`): formatting 5,000 Cyrillic messages via `server.out` takes `36.24 ms` p50; `local.summary` on 5 MB `calls.jsonl` takes `554.1 ms` p50; `import telex.cli` takes `2,237.1 ms` and `telex --version` takes `129.7 ms`; every tool call writes `calls.jsonl` synchronously on the event loop.
- **Target:** `server.out` on 5,000 Cyrillic messages `< 10 ms` p50, `status` summary on 5 MB `calls.jsonl` `< 5 ms` p50, single serialization pass per local/batch call, and `0` synchronous call-log writes on the event loop.
- **Guardrail:** Identical JSON/text outputs, zero lost telemetry on clean shutdown, and 100% pass on `tests/test_local.py`, `tests/test_server.py`, `tests/test_batch.py`.
- **Method:** Benchmark `server.out` and `local.summary` on synthetic 5k-message and 5 MB call-log fixtures and run `uv run pytest -q tests/test_local.py tests/test_server.py tests/test_batch.py`.

### Event Delivery, News & Backfill (`telex/events.py`, `telex/news.py`, `telex/history.py`, `telex/groups.py`)

- **Metric:** Idle wakeups per second, connections and state-file writes per 50-event webhook batch, and backfill pace recovery after a `FloodWait`.
- **Baseline:** 2026-12-30 on `main` (`3db7a95`): `news.py`, `events.py`, `history.py`, and `caught_up()` sleep-poll at `1–20 Hz`; webhook delivery creates a fresh connection and rewrites `events.json` per event; `history.py` monotonically doubles its delay on `FloodWait` and never recovers; `groups.py` polls up to 10 active supergroups every 10–30 s (`#751`, `#754`).
- **Target:** `0` idle polling wakeups/s in wait loops, connection reuse and `<= 1` state-file write per 50-event webhook batch, and automatic backfill pace recovery after sustained clean pages.
- **Guardrail:** Full SSRF protection (blocking private/loopback/link-local targets, DNS rebinding, and redirects), exact cursor ordering in `news`, and zero increase in Telegram rate-limit errors.
- **Method:** Run `uv run pytest -q tests/test_events.py tests/test_news.py tests/test_history.py tests/test_groups.py` and verify idle CPU before and after on the live daemon.
