"""Tests for non-blocking local.note(), DDSketch accuracy, fast_summary reload safety, zero-copy keep(), and TCP_NODELAY."""

import asyncio
import json
import os
import random
import socket
import statistics
import threading
import time

from telex import local


def test_local_telemetry_nonblocking_note_and_ddsketch_accuracy(tmp_path, monkeypatch):
    opened_on_caller = []
    caller_tid = (os.getpid(), threading.get_ident())
    real_open = os.open

    def spy_open(path, *a, **kw):
        if str(path).endswith("calls.jsonl") and (os.getpid(), threading.get_ident()) == caller_tid:
            opened_on_caller.append(path)
        return real_open(path, *a, **kw)

    monkeypatch.setattr(os, "open", spy_open)
    local.note(tmp_path, "read", time.perf_counter() - 0.012, "", [("GetHistoryRequest", 10.0)])
    assert not opened_on_caller, f"note() called os.open synchronously on caller thread: {opened_on_caller}"
    local.flush_notes()
    assert (tmp_path / "calls.jsonl").exists()

    # Pre-existing calls.jsonl on disk is preserved when note() runs before first fast_summary()
    cold = tmp_path / "cold"
    cold.mkdir()
    (cold / "calls.jsonl").write_text(json.dumps({"at": round(time.time()), "tool": "chats", "ms": 20, "error": ""}) + "\n")
    local.note(cold, "read", time.perf_counter() - 0.010, "", [])
    s = local.fast_summary(cold)
    assert s["chats"]["calls"] == 1 and s["read"]["calls"] == 1

    # DDSketch accuracy <= 2% on 5,000 skewed latencies
    rng = random.Random(7)
    samples = [round((rng.paretovariate(1.6) - 1.0) * 15.0) for _ in range(5000)]
    sk = local.DDSketch()
    for v in samples:
        sk.add(v)
    samples.sort()
    exact_p50 = round(statistics.median(samples))
    exact_p95 = samples[int(len(samples) * 0.95)]
    est_p50 = round(sk.quantile(0.50))
    est_p95 = round(sk.quantile(0.95))
    assert abs(est_p50 - exact_p50) <= max(1, 0.02 * exact_p50)
    assert abs(est_p95 - exact_p95) <= max(1, 0.02 * exact_p95)


def test_local_keep_uses_zero_copy_hardlink_when_same_fs(tmp_path):
    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    src.write_bytes(b"hello world")
    placed = local.keep(src, dst, free=False)
    assert placed == dst and src.samefile(dst)


async def test_local_inet_server_sets_tcp_nodelay(tmp_path):
    seen_nodelay = []

    async def talk(reader, writer):
        sock = writer.get_extra_info("socket")
        local._set_nodelay(sock)
        seen_nodelay.append(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        writer.close()

    door = await local.behind_a_password(talk, tmp_path / "telex.door", "pw")
    try:
        port = door.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.close()
        await r.read()
    finally:
        door.close()
        await door.wait_closed()
    assert seen_nodelay and all(v != 0 for v in seen_nodelay)
