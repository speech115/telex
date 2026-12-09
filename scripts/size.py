"""How much code an agent has to read, and how much this branch added.

Prints the size of each package under `src/` in the working tree and its
change since the commit where this branch left BASE, so what BASE gained
afterwards is not counted against the branch. Sizes are estimated tokens:
bytes / 4.3, the ratio the cl100k_base tokenizer gave for this tree's `src/`.
It only reports: the exit code is always 0, and a BASE git does not know
drops the change column.

    uv run python scripts/size.py                 # change since origin/main
    uv run python scripts/size.py --base v7.0.0
"""

from __future__ import annotations

import argparse
import subprocess
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BYTES_PER_TOKEN = 4.3


def package(path: str) -> str:
    """`src/tgcli/clone` for a file in it, `src/tgcli/*` for `src/tgcli/cli.py`."""
    parts = path.split("/")
    return "/".join(parts[:3] if len(parts) > 3 else [*parts[:2], "*"])


def _git(root: Path, *argv: str) -> str | None:
    done = subprocess.run(
        ["git", *argv], cwd=root, capture_output=True, text=True, check=False
    )
    return done.stdout if done.returncode == 0 else None


def tree_sizes(root: Path) -> Counter[str]:
    """Bytes per package of the files under src/ that git tracks or would track."""
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    sizes: Counter[str] = Counter()
    for name in sorted(set(filter(None, (listed or "").split("\0")))):
        file = root / name
        if name.startswith("src/") and file.is_file():
            sizes[package(name)] += file.stat().st_size
    return sizes


def base_sizes(root: Path, base: str) -> Counter[str] | None:
    """Bytes per package under src/ where HEAD left BASE, or None without BASE."""
    fork = _git(root, "merge-base", "HEAD", base)
    if fork is None:
        return None
    listed = _git(root, "ls-tree", "-r", "-l", "-z", fork.strip(), "--", "src")
    if listed is None:
        return None
    sizes: Counter[str] = Counter()
    for row in filter(None, listed.split("\0")):
        meta, name = row.split("\t", 1)
        size = meta.split()[3]
        if size.isdigit():
            sizes[package(name)] += int(size)
    return sizes


def report(now: Counter[str], before: Counter[str] | None) -> list[str]:
    """One row per package, largest first, then the total."""
    names = sorted(set(now) | set(before or ()), key=lambda name: (-now[name], name))
    width = max(len(name) for name in [*names, "total"])
    rows = []
    for name in [*names, "total"]:
        size = now.total() if name == "total" else now[name]
        row = f"{name:<{width}}  {size / BYTES_PER_TOKEN / 1000:>6.1f}k"
        if before is not None:
            was = before.total() if name == "total" else before[name]
            row += f"  {(size - was) / BYTES_PER_TOKEN / 1000:+.1f}k"
        rows.append(row)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    before = base_sizes(args.root, args.base)
    since = f", change since {args.base}" if before is not None else ""
    print(f"estimated tokens under src/{since}")
    print("\n".join(report(tree_sizes(args.root), before)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
