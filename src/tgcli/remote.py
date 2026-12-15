"""Run a clone command on the host that owns clone state, over ssh.

`[clone] remote` in config.toml names that host. Its `tg` gets the caller's
argv as given, and what it printed and its exit code come back unchanged, so
`--json` documents and exit codes match a run on the host itself.
"""

from __future__ import annotations

import shlex
import subprocess
from typing import TYPE_CHECKING, NamedTuple

from tgcli.config import default_config_path, load_config
from tgcli.errors import TgcliError

if TYPE_CHECKING:
    from tgcli.config import Config
    from tgcli.registry import Command

SSH_FAILED = 255


class Reply(NamedTuple):
    exit_code: int
    stdout: str
    stderr: str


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


def run(host: str, argv: list[str]) -> Reply:
    """`tg <argv>` on `host`; ssh's own failure (exit 255) is a TgcliError."""
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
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
        )
    except OSError as exc:
        raise TgcliError(f"cannot reach clone host {host!r}: {exc}") from exc
    if done.returncode == SSH_FAILED:
        detail = done.stderr.strip().splitlines()[-1:] or ["ssh exited 255"]
        raise TgcliError(f"ssh to clone host {host!r} failed: {detail[0]}")
    return Reply(done.returncode, done.stdout, done.stderr)
