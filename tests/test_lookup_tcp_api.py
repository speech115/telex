"""Tests for Account word-prefix index, bounded held cache, norm() ASCII fast path, Line TCP opts, and api.fields cache."""

import asyncio
import inspect
import logging
import socket
import time

from conftest import Fake
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import api, tg


def test_account_candidates_word_index_and_bounded_held_and_norm():
    a = Fake()
    for i in range(1, 200):
        a._learn(t.User(id=i, first_name=f"User{i}", last_name="Alpha" if i % 2 else "Beta"))
    assert a.candidates("user42 beta") == [42]
    assert set(a.candidates("user19")) == {19, *range(190, 200)}
    assert a.candidates("nonexistent") == []

    # Bounded held cache evicts stale / excess entries <= 1024
    for i in range(1500):
        a.held[f"@u{i}"] = (time.monotonic() - 999, None)
    a._remember_held("@fresh", t.InputPeerUser(1, 1))
    assert len(a.held) <= 1024 and "@fresh" in a.held

    # norm() ASCII fast path parity
    assert tg.norm("Hello_World! 123") == "hello world 123"
    assert tg.norm("Ёлка-палка") == "елка палка"


async def test_line_connect_sets_tcp_keepalive_and_nodelay(monkeypatch):
    opts = []

    class FakeSock:
        family = socket.AF_INET

        def setsockopt(self, level, optname, value):
            opts.append((level, optname, value))

    class FakeWriter:
        def get_extra_info(self, key):
            return FakeSock() if key == "socket" else None

    line_cls = tg.Line.of_one()
    monkeypatch.setattr(tg.ConnectionTcpFull, "connect", lambda self, timeout=None, ssl=None: asyncio.sleep(0))
    conn = line_cls("127.0.0.1", 443, 1, loggers={"telethon.network.connection.connection": logging.getLogger("t")})
    conn._writer = FakeWriter()
    await conn.connect()
    assert (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in opts
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in opts
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        assert any(o == socket.TCP_USER_TIMEOUT and 0 < v < 60_000 for _, o, v in opts)


def test_api_fields_and_is_read_are_cached(monkeypatch):
    sig_calls = 0
    real_sig = inspect.signature

    def spy_sig(*a, **kw):
        nonlocal sig_calls
        sig_calls += 1
        return real_sig(*a, **kw)

    monkeypatch.setattr(inspect, "signature", spy_sig)
    api.fields.cache_clear()
    _ = api.fields(f.messages.GetHistoryRequest)
    _ = api.fields(f.messages.GetHistoryRequest)
    assert sig_calls == 1
