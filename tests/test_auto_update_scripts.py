"""Tests for shared auto-update helpers: curl fallback, fatal cc, symlink sourcing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.macos_os

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _make_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("script_name", ["auto-update-mac.sh", "auto-update-vps.sh"])
def test_check_ci_green_falls_back_to_curl_when_gh_fails(tmp_path: Path, script_name):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _make_exec(
        fake_bin / "gh",
        '#!/bin/sh\nif [ "$1" = auth ]; then exit 0; fi\nexit 1\n',
    )
    _make_exec(
        fake_bin / "curl",
        "#!/bin/sh\nprintf '%s' '{\"check_runs\":["
        '{"name":"checks","status":"completed","conclusion":"success"},'
        '{"name":"test","status":"completed","conclusion":"success"}]}\'\n',
    )
    script = SCRIPTS / script_name
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TELEX_MAC_REPO": str(ROOT),
        "TELEX_VPS_REPO": str(ROOT),
    }
    proc = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{script}" && PATH="{fake_bin}:$PATH" check_ci_green deadbeef',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_install_native_shim_fails_nonzero_on_compile_error_and_works_via_symlink(
    tmp_path: Path,
):
    repo = tmp_path / "repo"
    (repo / "shim").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "shim" / "tg_fast.c").write_text("int main(void) { broken syntax }\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "broken shim"], check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()

    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    symlink = tmp_path / "auto-update-link"
    symlink.symlink_to(SCRIPTS / "auto-update-mac.sh")
    fake_cc = _make_exec(tmp_path / "fake-cc", "#!/bin/sh\nexit 1\n")

    proc = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{symlink}" && CC="{fake_cc}" install_native_shim "{sha}"',
        ],
        env={**os.environ, "HOME": str(home), "TELEX_MAC_REPO": str(repo)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert not (home / ".local" / "bin" / "tg").exists()
