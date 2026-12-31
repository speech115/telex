"""Tests for webhook SSRF checks, coalesced saves, and retry backoff."""

import asyncio
import contextlib
import http.server
import socket
import threading
import time

import pytest
from conftest import Fake

from telex import events, news


def here(monkeypatch, *places):
    monkeypatch.setattr(events, "public_addrs", lambda host, port: [(0, 0, 0, "", (place, port)) for place in places])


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


def test_every_address_of_a_name_has_to_be_public(monkeypatch):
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

    here(monkeypatch, "127.0.0.1")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Long) as there:
        there.daemon_threads = True
        threading.Thread(target=there.serve_forever, daemon=True).start()
        try:
            assert [events.post(f"http://127.0.0.1:{there.server_port}/", b"{}", {})[0] for _ in range(3)] == [200] * 3
        finally:
            there.shutdown()


def test_an_address_that_refuses_gives_way_to_the_next(monkeypatch):
    dialled, connect = [], events.httpcore2.SyncBackend.connect_tcp

    def spy(self, host, *args):
        dialled.append(host)
        if host == "192.0.2.1":
            raise events.httpcore2.ConnectError
        return connect(self, host, *args)
    monkeypatch.setattr(events.httpcore2.SyncBackend, "connect_tcp", spy)
    here(monkeypatch, "192.0.2.1", "127.0.0.1")
    with socket.create_server(("127.0.0.1", 0)) as there:
        port = there.getsockname()[1]
        with contextlib.closing(events.Checked().connect_tcp("receiver.example", port, 5)):
            assert dialled == ["192.0.2.1", "127.0.0.1"]
    here(monkeypatch, "192.0.2.1")
    with pytest.raises(ConnectionError):
        events.post("http://receiver.example/", b"{}", {})


def test_a_private_address_is_not_dialled(monkeypatch):
    with pytest.raises(PermissionError):
        events.post("https://127.0.0.1/", b"{}", {})


async def test_the_events_end_when_telex_leaves(tmp_path, monkeypatch):
    monkeypatch.setattr(news, "LEAVING", asyncio.Event())
    owner = type("O", (), {"db": {"access": {}, "refresh": {}}})()
    running = asyncio.create_task(events.Events([Fake()], owner, tmp_path, None).run())
    await asyncio.sleep(0.05)
    news.LEAVING.set()
    await asyncio.wait_for(running, 1)
