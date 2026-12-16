"""Branches of `tg-serve` that the end-to-end keep/listen tests do not reach."""

import asyncio
import json
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest
from telethon.tl import types

from tests.conftest import short_env
from tgcli import cli, events as events_mod, keep, serve
from tgcli.errors import ConfigError

pytestmark = pytest.mark.macos_os

CONFIG = """
[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.spare]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def env(monkeypatch):
    with short_env(monkeypatch, config=CONFIG, prefix="tgp") as (root, state):
        (state / "keep").mkdir(parents=True)
        (state / "sessions").mkdir(parents=True)
        monkeypatch.setattr(serve, "RELEASE_POLL_SECONDS", 0.02)
        monkeypatch.setattr(serve, "LISTEN_RETRY_SECONDS", 0.01)
        monkeypatch.setattr(serve, "DAEMON_SCAN_SECONDS", 0.02)
        yield root


def wait_for(cond, message: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def recording_invoke(monkeypatch, codes: dict[str, int] | None = None, stdout="{}"):
    invoked: list[list[str]] = []

    def fake(argv, parser, stdin=""):
        invoked.append(list(argv))
        code = next((c for k, c in (codes or {}).items() if k in argv), 0)
        return {"exit_code": code, "stdout": stdout + "\n", "stderr": ""}

    monkeypatch.setattr(serve, "invoke", fake)
    return invoked


def clone_listener(**fields) -> serve.Listener:
    listener = serve.Listener("main", ["--account", "main"], clone_sync=True)
    listener.parser = cli.build_parser()
    listener.synced = time.monotonic()
    listener.synced_wall = time.time()
    listener.clone_synced = time.monotonic()
    listener.clone_synced_wall = time.time()
    listener.cloned_peers = {-100123: "@src"}
    listener.clone_dirty = True
    listener.clone_dirty_sources = {"@src"}
    listener.clone_last = 0.0
    for key, value in fields.items():
        setattr(listener, key, value)
    return listener


def test_tick_runs_clone_sync_all_when_period_elapsed(monkeypatch, capsys):
    invoked = recording_invoke(monkeypatch, {"--all": 4}, stdout='{"bad": 1}')
    monkeypatch.setattr(serve, "_cloned_peers_for", lambda uid: {-100123: "@src"})
    listener = clone_listener(clone_synced=None)

    listener.tick()

    assert [a[-3:] for a in invoked] == [["clone", "sync", "--all"]]
    assert invoked[0][:5] == ["--account", "main", "--json", "--max-runtime", "120"]
    assert listener.clone_synced is not None
    assert listener.clone_dirty is False
    assert listener.clone_dirty_sources == set()
    assert listener.clone_last is None
    assert 'listen: clone sync exit 4: {"bad": 1}' in capsys.readouterr().err


def test_tick_notes_failed_per_source_clone_sync(monkeypatch, capsys):
    invoked = recording_invoke(monkeypatch, {"@src": 2}, stdout="x" * 400)
    monkeypatch.setattr(serve, "_cloned_peers_for", lambda uid: {})
    listener = clone_listener()

    listener.tick()

    assert [a[-3:] for a in invoked] == [["clone", "sync", "@src"]]
    assert f"listen: clone sync @src exit 2: {'x' * 300}\n" in capsys.readouterr().err
    assert listener.cloned_peers == {}


def test_tick_falls_back_to_clone_sync_when_live_edit_fails(monkeypatch, capsys):
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    invoked = recording_invoke(monkeypatch)
    monkeypatch.setattr(serve, "_cloned_peers_for", lambda uid: {-100123: "@src"})

    async def failing_sync_text(tg, source_ref, alias, *, pending_edits=None):
        raise RuntimeError("boom")

    monkeypatch.setattr("tgcli.clone.sync.sync_text", failing_sync_text)
    monkeypatch.setattr("tgcli.session.mutation_safe_scope", _null_scope)
    listener = clone_listener(_tg=object(), clone_pending_edits={"@src": [object()]})

    listener.tick()

    assert "listen: clone live edit sync @src: boom" in capsys.readouterr().err
    assert [a[-3:] for a in invoked] == [["clone", "sync", "@src"]]


def test_tick_skips_source_when_live_edit_applied(monkeypatch):
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    invoked = recording_invoke(monkeypatch)
    monkeypatch.setattr(serve, "_cloned_peers_for", lambda uid: {})
    applied: list[tuple[str, object]] = []

    async def sync_text(tg, source_ref, alias, *, pending_edits=None):
        applied.append((source_ref, pending_edits))

    monkeypatch.setattr("tgcli.clone.sync.sync_text", sync_text)
    monkeypatch.setattr("tgcli.session.mutation_safe_scope", _null_scope)
    edit = object()
    listener = clone_listener(
        _tg=object(),
        clone_dirty_sources={"@src", "@other"},
        clone_pending_edits={"@src": [edit]},
    )

    listener.tick()

    assert applied == [("@src", [edit])]
    assert [a[-3:] for a in invoked] == [["clone", "sync", "@other"]]
    assert listener.clone_pending_edits == {}


@pytest.mark.parametrize("env_var", ["TGCLI_READONLY", "TGCLI_NO_SEND"])
def test_tick_skips_source_when_live_edit_blocked(monkeypatch, capsys, env_var):
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    monkeypatch.setenv(env_var, "1")
    invoked = recording_invoke(monkeypatch)
    monkeypatch.setattr(serve, "_cloned_peers_for", lambda uid: {})
    listener = clone_listener(_tg=object(), clone_pending_edits={"@src": [object()]})

    listener.tick()

    assert invoked == []
    assert (
        "listen: clone live edit sync @src blocked by readonly/no-send"
        in capsys.readouterr().err
    )


class _NullScope:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


def _null_scope(tg):
    return _NullScope()


def test_tick_without_parser_does_nothing(monkeypatch):
    invoked = recording_invoke(monkeypatch)
    listener = serve.Listener("main", ["--account", "main"])
    listener.tick()
    assert invoked == []
    assert listener.synced is None


def test_tick_notes_failed_archive_sync(monkeypatch, capsys):
    invoked = recording_invoke(monkeypatch, {"sync": 5}, stdout='{"remaining": 3}')
    monkeypatch.setattr(serve, "_archived_channels", lambda alias: frozenset({9}))
    listener = serve.Listener("main", ["--account", "main"])
    listener.parser = cli.build_parser()

    listener.tick()

    assert [a[-2:] for a in invoked] == [["archive", "sync"]]
    assert invoked[0][:5] == ["--account", "main", "--json", "--max-runtime", "20"]
    assert 'listen: archive sync exit 5: {"remaining": 3}' in capsys.readouterr().err
    assert listener.first is None and listener.last is None
    assert listener._syncing is False
    assert listener.synced is not None
    assert listener.channels == frozenset({9})


def test_tick_rearms_after_capped_sync_and_transcribes_new_media(monkeypatch):
    out = json.dumps({"remaining": 2, "media": {"downloaded": 1}})
    invoked = recording_invoke(monkeypatch, stdout=out)
    monkeypatch.setattr(serve, "_archived_channels", lambda alias: frozenset())
    listener = serve.Listener("main", ["--account", "main"])
    listener.parser = cli.build_parser()

    listener.tick()
    assert listener._transcribe_thread is not None
    listener._transcribe_thread.join(timeout=5)

    assert listener.first is not None and listener.first == listener.last
    assert [a[-4:] for a in invoked] == [
        ["--max-runtime", "20", "archive", "sync"],
        ["archive", "transcribe", "--limit", "20"],
    ]
    assert invoked[1][:5] == ["--account", "main", "--json", "--max-runtime", "300"]


def test_tick_skips_transcribe_when_disabled_or_nothing_downloaded(monkeypatch):
    out = json.dumps({"media": {"downloaded": 1}})
    invoked = recording_invoke(monkeypatch, stdout=out)
    monkeypatch.setattr(serve, "_archived_channels", lambda alias: frozenset())
    listener = serve.Listener("main", ["--account", "main"], auto_transcribe=False)
    listener.parser = cli.build_parser()
    listener.tick()
    assert listener._transcribe_thread is None
    assert len(invoked) == 1


def test_on_update_queues_channel_edits_for_cloned_source():
    listener = serve.Listener("main", ["--account", "main"], clone_sync=True)
    listener.cloned_peers = {-1000000000055: "@src"}
    message = types.Message(id=9, peer_id=types.PeerChannel(55), message="v2")
    update = types.UpdateEditChannelMessage(message=message, pts=3, pts_count=1)

    asyncio.run(listener.on_update(update))

    assert listener.clone_dirty is True
    assert listener.clone_dirty_sources == {"@src"}
    assert listener.clone_pending_edits == {"@src": [message]}


def test_on_update_uses_stat_cached_config_and_picks_up_new_deny_chats(
    env, monkeypatch
):
    from tgcli import config as config_mod

    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    config_mod._CONFIG_CACHE.clear()
    real_loads = config_mod.tomllib.loads
    parses: list[int] = []

    def counting_loads(text):
        parses.append(1)
        return real_loads(text)

    monkeypatch.setattr(config_mod.tomllib, "loads", counting_loads)
    store = events_mod.EventStore()
    listener = serve.Listener(
        "main", ["--account", "main"], event_bus=events_mod.EventBus(store)
    )
    for msg_id in (10, 11):
        update = types.UpdateShortMessage(
            id=msg_id, user_id=7, message="hi", pts=msg_id, pts_count=1, date=None
        )
        asyncio.run(listener.on_update(update))

    assert parses == [1]
    assert store.latest_seq() == 2

    cfg_path = env / "config.toml"
    cfg_path.write_text(cfg_path.read_text() + "\n[safety]\ndeny_chats = [7]\n")
    blocked = types.UpdateShortMessage(
        id=12, user_id=7, message="secret", pts=12, pts_count=1, date=None
    )
    asyncio.run(listener.on_update(blocked))

    assert len(parses) == 2
    assert store.latest_seq() == 2


def run_keep_loop(server, shutdown):
    thread = threading.Thread(
        target=serve._keep_loop,
        args=(server, cli.build_parser(), "main", 30.0, None),
        kwargs={"shutdown_event": shutdown},
        daemon=True,
    )
    thread.start()
    return thread


def ask(path: Path, payload: bytes = b'{"argv": ["status"]}\n') -> bytes:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(3.0)
    try:
        client.connect(str(path))
        client.sendall(payload)
        return client.recv(4096)
    finally:
        client.close()


@pytest.fixture
def sock_path(monkeypatch):
    monkeypatch.setattr(serve, "RELEASE_POLL_SECONDS", 0.02)
    sock_dir = Path(tempfile.mkdtemp(prefix="tgs"))
    yield sock_dir / "t.sock"
    shutil.rmtree(sock_dir, ignore_errors=True)


def bound(path: Path, cls=socket.socket) -> socket.socket:
    server = cls(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(8)
    return server


def test_keep_loop_does_not_answer_a_caller_that_hung_up(monkeypatch, sock_path):
    answered: list[object] = []
    closed = threading.Event()
    real_read = serve._read_request

    def read_after_close(conn):
        closed.wait(timeout=3.0)
        return real_read(conn)

    def fake_answer(request, parser, name, mark):
        answered.append(request)
        return {"exit_code": 0, "stdout": "", "stderr": ""}, False

    monkeypatch.setattr(serve, "_read_request", read_after_close)
    monkeypatch.setattr(serve, "answer", fake_answer)
    server, shutdown = bound(sock_path), threading.Event()
    thread = run_keep_loop(server, shutdown)
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(str(sock_path))
        client.sendall(b'{"argv": ["status"]}\n')
        client.close()
        closed.set()
        monkeypatch.setattr(serve, "_read_request", real_read)
        assert json.loads(ask(sock_path))["exit_code"] == 0
        assert answered == [{"argv": ["status"]}]
    finally:
        shutdown.set()
        thread.join(timeout=3.0)
        server.close()


def test_keep_loop_drops_the_reply_of_an_interrupted_request(monkeypatch, sock_path):
    calls: list[int] = []

    def fake_answer(request, parser, name, mark):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return {"exit_code": 0, "stdout": "", "stderr": ""}, False

    monkeypatch.setattr(serve, "answer", fake_answer)
    server, shutdown = bound(sock_path), threading.Event()
    thread = run_keep_loop(server, shutdown)
    try:
        assert ask(sock_path) == b""
        assert json.loads(ask(sock_path))["exit_code"] == 0
        assert thread.is_alive()
    finally:
        shutdown.set()
        thread.join(timeout=3.0)
        server.close()


class FlakyAccept(socket.socket):
    failures = 1

    def accept(self):
        if FlakyAccept.failures:
            FlakyAccept.failures -= 1
            raise OSError("transient")
        return super().accept()


def test_keep_loop_survives_a_failed_accept(monkeypatch, sock_path):
    monkeypatch.setattr(
        serve,
        "answer",
        lambda request, parser, name, mark: (
            {"exit_code": 0, "stdout": "", "stderr": ""},
            False,
        ),
    )
    FlakyAccept.failures = 1
    server, shutdown = bound(sock_path, FlakyAccept), threading.Event()
    thread = run_keep_loop(server, shutdown)
    try:
        assert json.loads(ask(sock_path))["exit_code"] == 0
        assert FlakyAccept.failures == 0
    finally:
        shutdown.set()
        thread.join(timeout=3.0)
        server.close()


def test_keep_loop_exits_when_a_request_asks_it_to(monkeypatch, sock_path):
    monkeypatch.setattr(
        serve, "answer", lambda request, parser, name, mark: (serve._DECLINED, True)
    )
    server, shutdown = bound(sock_path), threading.Event()
    thread = run_keep_loop(server, shutdown)
    try:
        assert json.loads(ask(sock_path)) == {"declined": True}
        thread.join(timeout=3.0)
        assert not thread.is_alive()
    finally:
        shutdown.set()
        thread.join(timeout=3.0)
        server.close()


def test_listen_touches_release_when_a_keeper_holds_the_session(env, monkeypatch):
    stop = threading.Event()
    calls: list[int] = []

    def busy_keep(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            stop.set()
        return serve.KEEP_BUSY

    monkeypatch.setattr(serve, "keep", busy_keep)
    monkeypatch.setattr(serve.keep_mod, "alive", lambda name: True)

    assert serve.listen("main", None, shutdown_event=stop) == 0

    assert len(calls) == 2
    assert keep.release_path("main").exists()


def test_listen_lends_the_session_after_each_keep(env, monkeypatch):
    stop = threading.Event()
    calls: list[int] = []
    lent: list[Path] = []

    def done_keep(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            stop.set()
        return 0

    monkeypatch.setattr(serve, "keep", done_keep)
    monkeypatch.setattr(serve, "_let_borrower_in", lent.append)

    assert serve.listen("main", None, shutdown_event=stop) == 0

    assert len(calls) == 2
    assert [p.name for p in lent] == ["main.lock"]
    assert not keep.release_path("main").exists()


def test_daemon_notes_config_errors_and_keeps_scanning(env, monkeypatch, capsys):
    import signal

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    stop = threading.Event()
    calls: list[int] = []

    def broken_config():
        calls.append(1)
        if len(calls) == 2:
            stop.set()
        raise ConfigError("broken toml")

    monkeypatch.setattr(serve, "load_config", broken_config)

    assert serve.daemon(shutdown_event=stop) == 0

    assert signal.getsignal(signal.SIGINT) is prev_sigint
    assert signal.getsignal(signal.SIGTERM) is prev_sigterm
    with serve._stop_event(None, signal.SIGINT, signal.SIGTERM) as managed_stop:
        assert signal.getsignal(signal.SIGINT) is not prev_sigint
        assert not managed_stop.is_set()
    assert signal.getsignal(signal.SIGINT) is prev_sigint
    assert signal.getsignal(signal.SIGTERM) is prev_sigterm
    assert len(calls) == 2
    assert "daemon: config error: broken toml" in capsys.readouterr().err


def test_daemon_starts_one_worker_per_account_with_a_session(env, monkeypatch):
    (env / "state" / "sessions" / "main.session").write_bytes(b"x")
    stop = threading.Event()
    started: list[tuple[str, bool]] = []

    def worker(alias, role, *, clone_sync, shared_parser, event_bus, shutdown_event):
        started.append((alias, clone_sync))
        shutdown_event.wait(timeout=5.0)

    monkeypatch.setattr(serve, "_run_daemon_account", worker)
    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(
            serve.daemon(clone_sync_accounts=frozenset({"main"}), shutdown_event=stop)
        ),
        daemon=True,
    )
    thread.start()
    try:
        wait_for(lambda: started, "daemon started no worker")
        time.sleep(0.15)
    finally:
        stop.set()
        thread.join(timeout=10)
    assert result == [0]
    assert started == [("main", True)]


def test_daemon_worker_notes_a_crashed_listen(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))

    def crash(*args, **kwargs):
        raise RuntimeError("exploded")

    monkeypatch.setattr(serve, "listen", crash)
    serve._run_daemon_account(
        "main",
        None,
        clone_sync=False,
        shared_parser=cli.build_parser(),
        event_bus=serve.events_mod.EventBus(),
        shutdown_event=threading.Event(),
    )
    assert "daemon(main): stopped with error: exploded" in capsys.readouterr().err


def test_keep_rejects_overlong_socket_path_before_publishing_sock(monkeypatch):
    import contextlib
    import sys

    root = Path(tempfile.mkdtemp(prefix="tgl"))
    try:
        limit = 104 if sys.platform == "darwin" else 108
        suffix = "/keep/main.sock"
        pad_len = (limit + 1) - len(str(root)) - 1 - len(suffix)
        state = root / ("a" * max(pad_len, 1))
        (state / "sessions").mkdir(parents=True)
        (state / "sessions" / "main.session").write_bytes(b"x")
        cfg = root / "config.toml"
        cfg.write_text(CONFIG)
        monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
        monkeypatch.setenv("TGCLI_STATE_DIR", str(state))

        @contextlib.contextmanager
        def fake_holding(*args, **kwargs):
            yield object()

        monkeypatch.setattr(serve, "_holding", fake_holding)
        sock = keep.socket_path("main")
        assert len(str(sock).encode()) == limit + 1
        with pytest.raises(OSError):
            serve.keep("main", None, 1.0)
        assert not sock.exists()
        assert not sock.with_suffix(".bind").exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)
