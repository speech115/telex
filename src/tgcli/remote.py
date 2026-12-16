"""Run a clone command on the host that owns clone state, over ssh.

`[clone] remote` in config.toml names that host. Its `tg` gets the caller's
argv as given, and what it printed and its exit code come back unchanged, so
`--json` documents and exit codes match a run on the host itself.
"""

from __future__ import annotations

import hashlib
import shlex
import subprocess
from typing import TYPE_CHECKING, NamedTuple

from tgcli import env, state_paths
from tgcli.config import default_config_path, load_config
from tgcli.errors import CommandTimeoutError, TgcliError

if TYPE_CHECKING:
    from tgcli.config import Config
    from tgcli.registry import Command

FAILURES = {
    255: "ssh failed",
    127: "`tg` did not start; it must be on the PATH of non-interactive ssh",
}
SSH_MUX_PERSIST_SECONDS = 300
_UNIX_PATH_MAX = 80


class Reply(NamedTuple):
    exit_code: int
    stdout: str
    stderr: str


def _ssh_mux_options(host: str) -> list[str]:
    """Persistent ControlMaster options for `host` when enabled and path fits."""
    if (env.get("TGCLI_SSH_MUX") or "1").strip() == "0":
        return []
    try:
        ssh_dir = state_paths.ensure_state_dir("ssh")
    except OSError:
        return []
    digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
    ctl = str(ssh_dir / f"cm-{digest}")
    if len(ctl.encode("utf-8")) > _UNIX_PATH_MAX:
        return []
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={ctl}",
        "-o",
        f"ControlPersist={SSH_MUX_PERSIST_SECONDS}",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]


def clone_host(spec: Command, config: Config | None) -> str | None:
    """The host `spec` runs on, or None to run it here.

    Without a config file a clone command runs here, as `clone status` always
    has; a config that does not parse still fails.
    """
    if spec.runs_on != "clone":
        return None
    if config is None:
        path = default_config_path()
        if not path.exists():
            return None
        config = load_config(path)
    return config.clone_remote


def run(host: str, argv: list[str], timeout: float | None) -> Reply:
    """`tg <argv>` on `host`, given up after `timeout` seconds.

    ssh's own failure (255), a remote `tg` that could not start (127, the
    shell's command-not-found) and an ssh killed by a signal are a TgcliError,
    so `--json` still gets one document instead of an empty stdout. The
    timeout holds on tg-serve worker threads, where no SIGALRM deadline runs.
    """
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        *_ssh_mux_options(host),
        host,
        "--",
        shlex.join(["tg", *argv]),
    ]
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandTimeoutError(
            f"clone host {host!r} did not answer within {timeout}s"
        ) from exc
    except OSError as exc:
        raise TgcliError(f"cannot reach clone host {host!r}: {exc}") from exc
    if done.returncode < 0:
        reason = f"ssh was killed by signal {-done.returncode}"
    else:
        reason = FAILURES.get(done.returncode)
    if reason is not None:
        detail = done.stderr.strip().splitlines()[-1:] or [f"exit {done.returncode}"]
        raise TgcliError(f"clone host {host!r}: {reason}: {detail[0]}")
    return Reply(done.returncode, done.stdout, done.stderr)
