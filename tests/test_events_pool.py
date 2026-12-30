"""Tests for webhook singleton SSLContext, Happy Eyeballs SSRF checks, coalesced saves, and retry backoff."""

import asyncio
import contextlib
import errno
import http.client
import http.server
import selectors
import socket
import ssl
import threading
import time

import pytest
from conftest import Fake

from telex import events, news


async def test_events_coalesces_saves_per_batch(tmp_path, monkeypatch):
    a = Fake()
    a.log.begun = 0
    a.log.add([{"chat_id": 100 + i, "id": i, "from_id": 100 + i, "text": f"hi {i}", "date": "2026-12-01T00:00:00+00:00"}
               for i in range(1, 9)])
    owner = type("O", (), {"db": {"access": {}, "refresh": {}}})()
    ev = events.Events([a], owner, tmp_path, lambda acc, r: {"chat_id": r["chat_id"], "message_id": r["id"], "date": r["date"]})
    ev.subs["s1"] = {"client": "c", "url": "https://example.com/hook", "keys": [], "wish": {}, "chat": 0, "at": {"main": 0}, "until": time.time() + 999}
    saves = 0
    orig_save = ev.save

    def count_save():
        nonlocal saves
        saves += 1
        orig_save()

    monkeypatch.setattr(ev, "save", count_save)
    monkeypatch.setattr(ev, "deliver", lambda _id, _e: asyncio.sleep(0, result=True))
    await ev.step("s1")
    assert saves <= 2


def test_events_singleton_ssl_and_happy_eyeballs_ssrf_checks(monkeypatch):
    ctx_calls = 0
    real_ctx = ssl.create_default_context

    def spy_ctx(*a, **kw):
        nonlocal ctx_calls
        ctx_calls += 1
        return real_ctx(*a, **kw)

    monkeypatch.setattr(events, "_SSL_CTX", None)
    monkeypatch.setattr(ssl, "create_default_context", spy_ctx)
    c1, c2 = events._ssl_context(), events._ssl_context()
    assert c1 is c2 and ctx_calls == 1

    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, **kw: [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:4860:4860::8888", p, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", p)),
    ])
    addrs = events.public_addrs("example.com", 443)
    assert len(addrs) == 2

    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", p)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", p, 0, 0)),
    ])
    with pytest.raises(PermissionError):
        events.public_addrs("rebind.example", 443)


def test_a_long_answer_does_not_spoil_the_next_post(monkeypatch):
    class Long(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.send_header("content-length", "200000")
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(b"z" * 200_000)

        def log_message(self, *args):
            pass

    monkeypatch.setattr(events, "Pinned", http.client.HTTPConnection)
    monkeypatch.setattr(events, "_POOL", {})
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Long) as there:
        there.daemon_threads = True
        threading.Thread(target=there.serve_forever, daemon=True).start()
        try:
            assert [events.post(f"https://127.0.0.1:{there.server_port}/", b"{}", {})[0] for _ in range(3)] == [200] * 3
        finally:
            there.shutdown()


def test_a_slow_address_is_not_given_up_for_one_that_does_not_answer(monkeypatch):
    monkeypatch.setattr(events, "STAGGER", 0.05)
    asked = []

    class Slow(socket.socket):
        """The first one is ready after 0.3 s, the second never."""

        def connect_ex(self, address):
            asked.append(address)
            if len(asked) == 1:
                threading.Timer(0.3, super().connect_ex, (address,)).start()
            return 0

    class Selector(selectors.SelectSelector):
        def select(self, timeout=None):
            begun = time.monotonic()
            while time.monotonic() - begun < timeout:
                for key in list(self.get_map().values()):
                    try:
                        key.fileobj.getpeername()
                    except OSError:
                        continue
                    return [(key, selectors.EVENT_WRITE)]
                time.sleep(0.01)
            return []

    with socket.create_server(("127.0.0.1", 0)) as there:
        monkeypatch.setattr(events.socket, "socket", Slow)
        monkeypatch.setattr(events.selectors, "DefaultSelector", Selector)
        port = there.getsockname()[1]
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 9))]
        with contextlib.closing(events._dial_happy_eyeballs(infos, 3)) as won:
            assert won.getpeername()[1] == port and len(asked) == 2


def test_an_address_that_refuses_gives_way_to_the_next():
    with socket.create_server(("127.0.0.1", 0)) as there, socket.create_server(("127.0.0.1", 0)) as gone:
        port, shut = there.getsockname()[1], gone.getsockname()[1]
        gone.close()
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)) for p in (shut, port)]
        with contextlib.closing(events._dial_happy_eyeballs(infos, 5)) as won:
            assert won.getpeername()[1] == port and won.gettimeout() == 5
        there.close()
        with contextlib.suppress(TimeoutError), pytest.raises(ConnectionError):  # Windows tries for longer than this
            events._dial_happy_eyeballs(infos, 1)


def test_an_address_with_no_way_to_it_gives_way_at_once(monkeypatch):
    class NoWay(socket.socket):
        def connect_ex(self, address):
            return errno.ENETUNREACH if address[1] == 9 else super().connect_ex(address)

    with socket.create_server(("127.0.0.1", 0)) as there:
        monkeypatch.setattr(events.socket, "socket", NoWay)
        port = there.getsockname()[1]
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)) for p in (9, port)]
        with contextlib.closing(events._dial_happy_eyeballs(infos, 5)) as won:
            assert won.getpeername()[1] == port
        with pytest.raises(OSError) as e:
            events._dial_happy_eyeballs(infos[:1], 1)
        assert e.value.errno == errno.ENETUNREACH


async def test_the_events_end_when_telex_leaves(tmp_path, monkeypatch):
    monkeypatch.setattr(news, "LEAVING", asyncio.Event())
    owner = type("O", (), {"db": {"access": {}, "refresh": {}}})()
    running = asyncio.create_task(events.Events([Fake()], owner, tmp_path, None).run())
    await asyncio.sleep(0.05)
    news.LEAVING.set()
    await asyncio.wait_for(running, 1)
