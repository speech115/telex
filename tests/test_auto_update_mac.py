import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "auto-update-mac.sh"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, text: str) -> str:
    (repo / "f.txt").write_text(text)
    git(repo, "add", "f.txt")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", text)
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("checkout", ["main", "other", "dirty"])
def test_sync_local_main_fast_forwards_or_keeps_local_work(tmp_path, checkout):
    upstream = tmp_path / "upstream"
    git(tmp_path, "init", "-q", "-b", "main", str(upstream))
    old = commit(upstream, "old")
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(upstream), str(repo))
    if checkout == "other":
        git(repo, "switch", "-qc", "other")
    if checkout == "dirty":
        (repo / "f.txt").write_text("local edit")
    new = commit(upstream, "new")
    git(repo, "fetch", "-q", "origin")
    log = tmp_path / "update.log"

    subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && sync_local_main'],
        check=True,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
            "TELEX_MAC_REPO": str(repo),
            "TGCLI_MAC_UPDATE_LOG": str(log),
        },
    )

    if checkout == "dirty":
        assert git(repo, "rev-parse", "main") == old
        assert (repo / "f.txt").read_text() == "local edit"
        assert "main stays on" in log.read_text()
    else:
        assert git(repo, "rev-parse", "main") == new
        assert (checkout == "main") == ((repo / "f.txt").read_text() == "new")
