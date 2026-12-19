"""Run the ordinary CLI in a detached process on the clone state host."""

import contextlib
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

from telex import atomic, env, state_paths
from telex.errors import PolicyError
from telex.output import note


def _record(path: Path, status: str, **details):
    atomic.replace_text(path, json.dumps({"status": status, **details}))


def job_dir(slot: str) -> Path:
    return state_paths.state_dir() / "clone-jobs" / slot


def status(slot: str):
    root = job_dir(slot)
    try:
        with (root / "lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                running = {"status": "running", "log": str(root / "progress.log")}
                with contextlib.suppress(OSError, UnicodeError):
                    running["progress"] = (root / "progress.txt").read_text()
                return running
            info = json.loads((root / "status.json").read_text())
            if info["status"] == "started":
                info["status"] = "interrupted"
            return {**info, "log": str(root / "progress.log")}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def start(args, clone):
    from telex.clone import state

    slot = clone["id"]
    with state.slot_lock(slot):
        return _launch(args, clone, slot)


def _launch(args, clone, slot):
    from telex.clone import lookup, state

    meta = state.load_meta(slot)
    if meta is None or meta.destination_peer_id != clone["destination"]["id"]:
        raise PolicyError("clone changed before background start")
    root = state_paths.ensure_state_dir("clone-jobs", slot)
    info = {
        "url": f"https://t.me/c/{meta.destination_peer_id}/1",
        "log": str(root / "progress.log"),
    }
    flags = ["--account", args.account, "--json"]
    if getattr(args, "session_role", None):
        flags.extend(["--session-role", args.session_role])
    with (root / "lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**info, "status": "running"}
        child_env = {
            k: v for k, v in os.environ.items() if not k.startswith(env.PREFIXES)
        }
        child_env.update(env.telex_env())
        for report in ("verify.json", "sync.json", "progress.txt"):
            (root / report).unlink(missing_ok=True)
        _record(root / "status.json", "started")
        try:
            with (root / "progress.log").open("w") as log:
                os.fchmod(log.fileno(), 0o600)
                subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "telex.clone.background",
                        str(root),
                        lookup.source_ref(meta),
                        *flags,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    pass_fds=(lock.fileno(),),
                    start_new_session=True,
                    env=child_env,
                )
        except OSError as exc:
            _record(root / "status.json", "failed")
            raise PolicyError("clone initialized but background start failed") from exc
    return {**info, "status": "started"}


def run(root: Path, source: str, flags: list[str]) -> int:
    from telex.clone.progress import stage_listener

    def publish(line: str):
        with contextlib.suppress(OSError):
            atomic.replace_text(root / "progress.txt", line, durable=False)

    token = stage_listener.set(publish)
    try:
        return _pipeline(root, source, flags, publish)
    finally:
        stage_listener.reset(token)


def _pipeline(root, source, flags, publish) -> int:

    from telex.cli import main

    result = root / "status.json"
    codes = {}
    for stage, options in (
        ("sync", ["--posts-first", "--resume-on-flood"]),
        ("verify", []),
    ):
        publish(f"clone {stage} started")
        note(f"clone {stage} started")
        path = root / f"{stage}.json"
        with path.open("w") as stream, contextlib.redirect_stdout(stream):
            os.fchmod(stream.fileno(), 0o600)
            code = main(["clone", stage, source, *flags, *options])
        codes[stage] = code
        note(f"clone {stage} exit {code}")
        if stage == "sync":
            try:
                complete = json.loads(path.read_text()).get("remaining") is False
            except ValueError:
                complete = False
            if not complete or code not in (0, 2):
                _record(result, "incomplete", **codes)
                return code or 2
    _record(result, "attention" if any(codes.values()) else "complete", **codes)
    return codes["sync"] or codes["verify"]


if __name__ == "__main__":
    run(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])
