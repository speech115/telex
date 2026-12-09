"""scripts/size.py: what it counts and what it compares against."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "size.py"
THOUSAND_TOKENS = "x" * 4299 + "\n"


def _git(root: Path, *argv: str) -> None:
    subprocess.run(["git", *argv], cwd=root, check=True, capture_output=True)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def _repo(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _write(
        root,
        {
            "src/pkg/a.py": THOUSAND_TOKENS,
            "src/pkg/sub/b.py": THOUSAND_TOKENS * 2,
            "tests/test_a.py": THOUSAND_TOKENS * 9,
        },
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _run(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def test_size_report_counts_src_by_package_and_shows_the_change(tmp_path):
    root = _repo(tmp_path)
    _write(
        root,
        {"src/pkg/a.py": THOUSAND_TOKENS * 2, "src/pkg/sub/new.py": THOUSAND_TOKENS},
    )

    result = _run(root, "--base", "HEAD")

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "estimated tokens under src/, change since HEAD",
        "src/pkg/sub     3.0k  +1.0k",
        "src/pkg/*       2.0k  +1.0k",
        "total           5.0k  +2.0k",
    ]


def test_size_report_shows_a_package_the_branch_removed(tmp_path):
    root = _repo(tmp_path)
    (root / "src/pkg/sub/b.py").unlink()

    result = _run(root, "--base", "HEAD")

    assert "src/pkg/sub     0.0k  -2.0k" in result.stdout.splitlines()


def test_size_report_ignores_what_the_base_gained_after_the_branch_left(tmp_path):
    root = _repo(tmp_path)
    _git(root, "branch", "feature")
    _write(root, {"src/pkg/later.py": THOUSAND_TOKENS * 5})
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "main moves on")
    trunk = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(root, "checkout", "-q", "feature")
    _write(root, {"src/pkg/a.py": THOUSAND_TOKENS * 2})

    result = _run(root, "--base", trunk)

    assert result.stdout.splitlines()[-1] == "total           4.0k  +1.0k"


def test_size_report_without_the_base_commit_still_reports(tmp_path):
    root = _repo(tmp_path)

    result = _run(root, "--base", "origin/main")

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "estimated tokens under src/",
        "src/pkg/sub     2.0k",
        "src/pkg/*       1.0k",
        "total           3.0k",
    ]
