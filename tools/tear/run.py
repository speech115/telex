"""Entrypoint serving all Telex Tear models over Tear host protocol v4.

Usage:
    tear test --host "uv run python tools/tear/run.py" --runs 200
    tear test --host "uv run python tools/tear/run.py" --test clone-ledger-sync --runs 500
    tear test --host "uv run python tools/tear/run.py" --test clone-ledger-sync --plant-bug
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (HERE, ROOT, ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import clone_model  # noqa: E402
import events_model  # noqa: E402
import local_model  # noqa: E402
import memory_model  # noqa: E402
from host import serve_tests  # noqa: E402

SPECS = [*local_model.SPECS, *clone_model.SPECS, *events_model.SPECS, *memory_model.SPECS]


def main() -> None:
    serve_tests(SPECS)


if __name__ == "__main__":
    main()
