"""Tests for warm-write keeper routing, at-most-once delivery, cwd, and SSH mux."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
from pathlib import Path

from telex import keep, remote, serve
from telex.parser import build_parser


def test_keep_target_classifies_warm_writes_and_offline() -> None:
    send_t = keep.target(["--json", "send", "me", "hi"])
    assert send_t is not None and send_t.mode == "warm_write"

    mute_t = keep.target(["--json", "dialog", "mute", "me"])
    assert mute_t is not None and mute_t.mode == "warm_write"

    members_t = keep.target(["--json", "members", "list", "@chan"])
    assert members_t is not None and members_t.mode == "kept"

    status_t = keep.target(["--json", "status"])
    assert status_t is not None and status_t.mode == "warm_offline"


def test_keep_write_never_retries_after_socket_drop(
    config_env, monkeypatch, capsys
) -> None:
    import tempfile

    sock_dir = Path(tempfile.mkdtemp(prefix="tgkw-", dir="/tmp"))
    sock_path = sock_dir / "main.sock"
    monkeypatch.setattr(keep, "socket_path", lambda name: sock_path)

    received: list[bytes] = []
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)

    def _drop_after_recv() -> None:
        conn, _ = srv.accept()
        with conn:
            received.append(conn.recv(4096))
        srv.close()

    t = threading.Thread(target=_drop_after_recv, daemon=True)
    t.start()
    monkeypatch.setenv("TELEX_KEEP", "300")
    monkeypatch.setenv("TELEX_READONLY", "0")

    try:
        code = keep.try_kept(["--json", "send", "me", "hello"])
    finally:
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)
        sock_dir.rmdir()

    assert len(received) == 1
    assert code == 1
    err_doc = json.loads(capsys.readouterr().out)
    assert err_doc["error"]["code"] == "RUNTIME"


def test_serve_answer_resolves_cwd_and_enforces_readonly_on_warm_write(
    config_env, tmp_path
) -> None:
    parser = build_parser()
    mark = keep.fingerprint()
    sample = tmp_path / "note.txt"
    sample.write_bytes(b"hello")
    req = {
        "argv": ["--json", "send", "me", "--file", "note.txt"],
        "env": {**keep.telex_env(), "TELEX_READONLY": "1"},
        "fingerprint": mark,
        "transport": "keeper",
        "cwd": str(tmp_path),
    }
    reply, stop = serve.answer(req, parser, "main", mark)
    assert not stop
    assert reply["exit_code"] == 2
    assert json.loads(reply["stdout"])["error"]["code"] == "BLOCKED"


def test_resolve_request_cwd_absolutizes_relative_paths(tmp_path) -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["send", "me", "--file", "a.txt", "--file", "/abs/b.txt", "--file", "~/c.txt"]
    )
    assert serve._resolve_request_cwd(args, str(tmp_path)) is True
    assert args.file == [str(tmp_path / "a.txt"), "/abs/b.txt", "~/c.txt"]

    rel_args = parser.parse_args(["send", "me", "--file", "rel.txt"])
    assert serve._resolve_request_cwd(rel_args, None) is False

    tilde_args = parser.parse_args(["send", "me", "--file", "~/d.txt"])
    assert serve._resolve_request_cwd(tilde_args, None) is True
    assert tilde_args.file == ["~/d.txt"]


def test_read_request_rejects_partial_line_without_newline() -> None:
    s1, s2 = socket.socketpair()
    try:
        s1.sendall(b'{"argv":["send","me","hi"]}')
        s1.shutdown(socket.SHUT_WR)
        assert serve._read_request(s2) is None
    finally:
        s1.close()
        s2.close()


def test_warm_offline_timeout_falls_back_to_cold(config_env, monkeypatch) -> None:
    monkeypatch.setenv("TELEX_KEEP", "300")

    def _timeout(*args, **kwargs):
        raise keep.ReplyTimeout("busy")

    monkeypatch.setattr(keep, "ask", _timeout)
    assert keep.try_kept(["--json", "status"]) is None
    assert keep.consume_fallback_reason() == "keeper:warm_timeout"


def test_remote_ssh_mux_options(monkeypatch, tmp_path) -> None:
    short_state = Path("/tmp/telex-mux-test")
    monkeypatch.setenv("TELEX_STATE_DIR", str(short_state))
    monkeypatch.delenv("TELEX_SSH_MUX", raising=False)
    opts = remote._ssh_mux_options("ubuntu-vps")
    assert "ControlMaster=auto" in opts
    assert any(opt.startswith("ControlPath=") for opt in opts)

    monkeypatch.setenv("TELEX_SSH_MUX", "0")
    assert remote._ssh_mux_options("ubuntu-vps") == []


def test_offline_doctor_and_accounts_do_not_import_telethon(config_env) -> None:
    import sys

    script = (
        "import sys; from telex import cli; "
        "assert cli.main(['--json', 'accounts', 'list']) == 0; "
        "assert cli.main(['--json', 'status']) == 0; "
        "assert 'asyncio' not in sys.modules, 'asyncio imported'; "
        "assert 'telethon' not in sys.modules, 'telethon imported'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
