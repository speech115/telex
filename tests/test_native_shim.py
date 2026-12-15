"""Native C shim fast-path against a live `tg-serve --keep` Unix socket."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import ns, short_env
from tests.fakes.connecting import ConnectingClient, install
from tgcli import keep, serve

pytestmark = pytest.mark.macos_os

ROOT = Path(__file__).resolve().parent.parent
SHIM_SRC = ROOT / "shim" / "tg_fast.c"

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.other]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture(scope="module")
def shim_bin():
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("C compiler not available")
    out_dir = Path(tempfile.mkdtemp(prefix="tgshim"))
    binary = out_dir / "tg-fast"
    subprocess.run(
        [
            cc,
            "-O2",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(SHIM_SRC),
            "-o",
            str(binary),
            "-lm",
        ],
        check=True,
    )
    yield binary
    shutil.rmtree(out_dir, ignore_errors=True)


@pytest.fixture
def env(monkeypatch):
    with short_env(monkeypatch, config=CONFIG, prefix="tgs") as (root, _state):
        yield root


def _dialog(name: str, id_: int):
    return ns(
        id=id_,
        name=name,
        is_channel=False,
        is_group=False,
        entity=ns(username=None),
        unread_count=0,
        date=dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC),
    )


class _Keeper:
    def __init__(self, alias: str = "main", role: str | None = None):
        self.alias = alias
        self.role = role
        self.thread = threading.Thread(
            target=lambda: serve.keep(alias, role, 30.0), daemon=True
        )

    def start(self):
        self.thread.start()
        name = keep.key(self.alias, self.role)
        deadline = time.monotonic() + 5.0
        while (
            not (keep.socket_path(name).exists() and keep.shim_meta_path().exists())
            and self.thread.is_alive()
        ):
            assert time.monotonic() < deadline, "keeper did not publish socket/meta"
            time.sleep(0.01)
        assert self.thread.is_alive(), "keeper thread exited during startup"
        return self

    def stop(self):
        if self.thread.is_alive():
            keep.ask(keep.key(self.alias, self.role), {"release": True})
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


def _make_fallback_stub(root: Path) -> Path:
    stub = root / "tg-py-stub"
    stub.write_text('#!/bin/sh\necho "FALLBACK:$*"\nexit 42\n')
    stub.chmod(0o755)
    return stub


def test_native_shim_answers_kept_dialogs_with_unicode_and_low_latency(
    shim_bin: Path, env: Path, monkeypatch
):
    client = ConnectingClient(
        dialogs=[
            _dialog('Привет "мир" \n🚀🎉', 101),
            _dialog("Alice \\ Bob", 102),
        ]
    )
    install(monkeypatch, client)
    stub = _make_fallback_stub(env)
    keeper = _Keeper("main").start()
    try:
        proc_env = {
            **os.environ,
            "TGCLI_CONFIG": str(env / "config.toml"),
            "TGCLI_STATE_DIR": str(env / "state"),
            "TGCLI_PY_BIN": str(stub),
        }
        proc_env.pop("TGCLI_ACCOUNT", None)
        proc_env.pop("TGCLI_KEEP", None)

        warmup = subprocess.run(
            [str(shim_bin), "--json", "dialogs", "--limit", "5"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert warmup.returncode == 0, warmup.stderr
        data = json.loads(warmup.stdout)
        names = [d["name"] for d in data["dialogs"]]
        assert names == ['Привет "мир" \n🚀🎉', "Alice \\ Bob"]

        t0 = time.perf_counter()
        timed = subprocess.run(
            [str(shim_bin), "--json", "dialogs", "--limit", "5"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert timed.returncode == 0
        assert timed.stdout == warmup.stdout
        assert elapsed_ms < 100.0
        rows = [
            json.loads(line)
            for line in (env / "state" / "invocations.jsonl").read_text().splitlines()
        ]
        assert rows[-1]["transport"] == "shim"
    finally:
        keeper.stop()


def test_native_shim_routes_account_and_role_and_falls_back_cleanly(
    shim_bin: Path, env: Path, monkeypatch
):
    sessions_dir = env / "state" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "other@job.session").touch()
    client = ConnectingClient(dialogs=[_dialog("OtherRole", 202)])
    install(monkeypatch, client)
    stub = _make_fallback_stub(env)
    keeper = _Keeper("other", role="job").start()
    try:
        proc_env = {
            **os.environ,
            "TGCLI_CONFIG": str(env / "config.toml"),
            "TGCLI_STATE_DIR": str(env / "state"),
            "TGCLI_PY_BIN": str(stub),
        }
        proc_env.pop("TGCLI_ACCOUNT", None)
        proc_env.pop("TGCLI_KEEP", None)

        hit = subprocess.run(
            [
                str(shim_bin),
                "--account",
                "other",
                "--session-role=job",
                "--json",
                "dialogs",
            ],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert hit.returncode == 0
        assert json.loads(hit.stdout)["dialogs"][0]["name"] == "OtherRole"

        non_kept = subprocess.run(
            [str(shim_bin), "--json", "accounts", "list"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert non_kept.returncode == 42
        assert non_kept.stdout.strip() == "FALLBACK:--json accounts list"

        help_req = subprocess.run(
            [str(shim_bin), "dialogs", "--help"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert help_req.returncode == 42
        assert help_req.stdout.strip() == "FALLBACK:dialogs --help"

        keep_off = subprocess.run(
            [str(shim_bin), "--account", "other", "--session-role", "job", "dialogs"],
            capture_output=True,
            text=True,
            env={**proc_env, "TGCLI_KEEP": "0"},
            check=False,
        )
        assert keep_off.returncode == 42

        missing_sock = subprocess.run(
            [str(shim_bin), "--account", "main", "--json", "dialogs"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert missing_sock.returncode == 42

        env_stub = env / "env-stub.sh"
        env_stub.write_text('#!/bin/sh\necho "FB=$TGCLI_SHIM_FALLBACK"\nexit 42\n')
        env_stub.chmod(0o755)
        fb = subprocess.run(
            [str(shim_bin), "--account", "main", "--json", "dialogs"],
            capture_output=True,
            text=True,
            env={**proc_env, "TGCLI_PY_BIN": str(env_stub)},
            check=False,
        )
        assert fb.returncode == 42
        assert fb.stdout.strip() == "FB=connect_failed"
    finally:
        keeper.stop()


def test_native_shim_returns_timeout_instead_of_double_exec_on_recv_timeout(shim_bin):
    tmp = Path(tempfile.mkdtemp(prefix="tgshm"))
    try:
        state = tmp / "st"
        keep_dir = state / "keep"
        keep_dir.mkdir(parents=True)
        sock_path = keep_dir / "main.sock"
        (keep_dir / "shim.meta").write_text(
            f"default=main\n"
            f"alias:main=main\n"
            f"python={tmp / 'fallback.sh'}\n"
            f"py_root={tmp / 'missing_root'}\n"
            f"fingerprint=fp-test\n"
        )
        fallback_ran = tmp / "fallback_ran"
        fallback = tmp / "fallback.sh"
        fallback.write_text(f"#!/bin/sh\ntouch {fallback_ran}\necho fallback\nexit 0\n")
        os.chmod(fallback, 0o755)

        accepted = threading.Event()
        release = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(4)

        def slow_keeper():
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                accepted.set()
                release.wait(timeout=5.0)
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=slow_keeper, daemon=True)
        t.start()
        try:
            env = {
                **os.environ,
                "TGCLI_STATE_DIR": str(state),
                "TGCLI_PY_BIN": str(fallback),
                "TGCLI_KEEP": " 300 ",
            }
            proc = subprocess.run(
                [
                    str(shim_bin),
                    "--timeout",
                    "0.2",
                    "--json",
                    "read",
                    "me",
                    "--limit",
                    "1",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=10.0,
            )
            assert accepted.is_set(), (
                "shim did not hit fast path (check TGCLI_KEEP trim)"
            )
            assert not fallback_ran.exists(), (
                "shim fell back and double-executed after timeout"
            )
            assert proc.returncode == 1
            err = json.loads(proc.stdout)["error"]
            assert err["code"] == "TIMEOUT"
        finally:
            release.set()
            srv.close()
            t.join(timeout=2.0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_native_shim_lazy_auto_update_detaches_throttles_and_honors_disable(
    shim_bin: Path, env: Path
):
    state = env / "state"
    stub = _make_fallback_stub(env)
    marker = env / "updater.log"
    updater = state / "auto-update"
    updater.write_text(f"#!/bin/sh\nsleep 0.3\necho ran >> {marker}\n")
    updater.chmod(0o755)
    base_env = {**os.environ, "TGCLI_STATE_DIR": str(state), "TGCLI_PY_BIN": str(stub)}

    disabled = subprocess.run(
        [str(shim_bin), "--version"],
        capture_output=True,
        text=True,
        env={**base_env, "TGCLI_AUTO_UPDATE": "0"},
        timeout=5.0,
    )
    assert disabled.returncode == 42
    assert not (state / "auto-update.stamp").exists()

    t0 = time.monotonic()
    first = subprocess.run(
        [str(shim_bin), "--version"],
        capture_output=True,
        text=True,
        env=base_env,
        timeout=5.0,
    )
    elapsed = time.monotonic() - t0
    assert first.returncode == 42
    assert elapsed < 0.25, f"shim blocked on background updater ({elapsed:.2f}s)"
    assert (state / "auto-update.stamp").exists()

    second = subprocess.run(
        [str(shim_bin), "--version"],
        capture_output=True,
        text=True,
        env=base_env,
        timeout=5.0,
    )
    assert second.returncode == 42

    deadline = time.monotonic() + 3.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker.read_text().splitlines() == ["ran"]


def test_native_shim_serves_warm_offline_reads_without_spawning(
    shim_bin: Path, env: Path, monkeypatch, fake_ssh
):
    client = ConnectingClient(dialogs=[_dialog("Alice", 101)])
    install(monkeypatch, client)
    stub = _make_fallback_stub(env)
    proc_env = {
        **os.environ,
        "TGCLI_CONFIG": str(env / "config.toml"),
        "TGCLI_STATE_DIR": str(env / "state"),
        "TGCLI_PY_BIN": str(stub),
        "TGCLI_AUTO_UPDATE": "0",
    }
    proc_env.pop("TGCLI_ACCOUNT", None)
    proc_env.pop("TGCLI_KEEP", None)

    cold = subprocess.run(
        [str(shim_bin), "--json", "accounts", "list"],
        capture_output=True,
        text=True,
        env=proc_env,
        check=False,
    )
    assert cold.returncode == 42

    keeper = _Keeper("main").start()
    try:
        for argv, expected_key in [
            (["--json", "accounts", "list"], "accounts"),
            (["--json", "status"], "accounts"),
            (["--json", "clone", "status"], "clones"),
        ]:
            hit = subprocess.run(
                [str(shim_bin), *argv],
                capture_output=True,
                text=True,
                env=proc_env,
                check=False,
            )
            assert hit.returncode == 0, (argv, hit.stderr)
            assert expected_key in json.loads(hit.stdout), argv

        for write_argv in [
            ["--json", "send", "@alice", "hi", "--preview"],
            ["--json", "archive", "sync"],
            ["--json", "clone", "sync", "@alice"],
        ]:
            miss = subprocess.run(
                [str(shim_bin), *write_argv],
                capture_output=True,
                text=True,
                env=proc_env,
                check=False,
            )
            assert miss.returncode == 42, write_argv

        (env / "config.toml").write_text(
            CONFIG + '[clone]\nremote = "clone-host.invalid"\n'
        )
        owned = subprocess.run(
            [str(shim_bin), "--json", "clone", "status"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert (owned.returncode, owned.stdout) == (
            42,
            "FALLBACK:--json clone status\n",
        )
        assert fake_ssh.calls == []
    finally:
        keeper.stop()


def test_warm_offline_registry_parity_and_immutability():
    from tgcli import registry

    assert keep.WARM_OFFLINE <= set(registry.COMMANDS)
    for cmd in keep.WARM_OFFLINE:
        assert registry.COMMANDS[cmd].kind == "local-read", cmd
    assert "archive list" in keep.WARM_OFFLINE
    assert "archive changes" not in keep.WARM_OFFLINE
    assert "archive scope" not in keep.WARM_OFFLINE
    with pytest.raises(AttributeError):
        registry.COMMANDS["status"].kind = "write"  # type: ignore[misc]
    t = keep.Target("main", None, 60.0, True)
    assert hash(t) == hash(keep.Target("main", None, 60.0, True))
    with pytest.raises(AttributeError):
        t.account = "other"  # type: ignore[misc]


def test_native_shim_warm_offline_falls_back_on_stalled_keeper(shim_bin: Path):
    tmp = Path(tempfile.mkdtemp(prefix="tgwto"))
    try:
        state = tmp / "st"
        keep_dir = state / "keep"
        keep_dir.mkdir(parents=True)
        sock_path = keep_dir / "main.sock"
        (keep_dir / "shim.meta").write_text(
            f"default=main\nalias:main=main\npython={tmp / 'fb.sh'}\n"
            f"py_root={tmp / 'missing'}\nfingerprint=fp-test\n"
        )
        fallback = tmp / "fb.sh"
        fallback.write_text('#!/bin/sh\necho "FALLBACK:$*"\nexit 42\n')
        os.chmod(fallback, 0o755)
        release = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(4)

        def stall():
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                release.wait(timeout=5.0)
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=stall, daemon=True)
        t.start()
        try:
            proc = subprocess.run(
                [str(shim_bin), "--timeout", "0.2", "--json", "status"],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "TGCLI_STATE_DIR": str(state),
                    "TGCLI_PY_BIN": str(fallback),
                    "TGCLI_AUTO_UPDATE": "0",
                },
                timeout=5.0,
            )
            assert proc.returncode == 42
            assert proc.stdout.strip() == "FALLBACK:--timeout 0.2 --json status"
        finally:
            release.set()
            srv.close()
            t.join(timeout=2.0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_warm_offline_does_not_extend_keeper_idle_or_starve_slots(
    shim_bin: Path, env: Path, monkeypatch
):
    from tgcli.parser import build_parser

    parser = build_parser()
    slots = threading.BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    try:
        with serve._keeper_limits(slots, None):
            reply, stop = serve.answer(
                {
                    "argv": ["--json", "status"],
                    "env": {
                        "TGCLI_CONFIG": str(env / "config.toml"),
                        "TGCLI_STATE_DIR": str(env / "state"),
                    },
                    "fingerprint": "fp",
                },
                parser,
                "main",
                "fp",
            )
        assert reply == serve._DECLINED and stop is False
    finally:
        slots.release()

    client = ConnectingClient(dialogs=[_dialog("Alice", 101)])
    install(monkeypatch, client)
    stub = _make_fallback_stub(env)
    keeper_thread = threading.Thread(
        target=lambda: serve.keep("main", None, 0.4), daemon=True
    )
    keeper_thread.start()
    name = keep.key("main", None)
    deadline = time.monotonic() + 5.0
    while (
        not (keep.socket_path(name).exists() and keep.shim_meta_path().exists())
        and keeper_thread.is_alive()
    ):
        assert time.monotonic() < deadline
        time.sleep(0.01)

    proc_env = {
        **os.environ,
        "TGCLI_CONFIG": str(env / "config.toml"),
        "TGCLI_STATE_DIR": str(env / "state"),
        "TGCLI_PY_BIN": str(stub),
        "TGCLI_AUTO_UPDATE": "0",
    }
    proc_env.pop("TGCLI_ACCOUNT", None)
    proc_env.pop("TGCLI_KEEP", None)
    first = subprocess.run(
        [str(shim_bin), "--json", "status"],
        capture_output=True,
        text=True,
        env=proc_env,
        check=False,
    )
    assert first.returncode == 0
    for _ in range(4):
        time.sleep(0.15)
        subprocess.run(
            [str(shim_bin), "--json", "status"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
    keeper_thread.join(timeout=2.5)
    assert not keeper_thread.is_alive()
