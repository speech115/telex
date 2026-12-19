"""Strict local screenshot pairs. See docs/clone-replication.md for capture rules."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

MAGICK = shutil.which("magick")
PAIRS = os.getenv("TELEX_VISUAL_PAIRS")


def _dimensions(path):
    return subprocess.check_output(
        [MAGICK, "identify", "-ping", "-format", "%wx%h", f"png:{path}"],
        text=True,
        timeout=15,
    )


def _compare(source, clone, diff):
    assert not source.samefile(clone), "source and clone are the same file"
    a, b = _dimensions(source), _dimensions(clone)
    assert a == b, f"size changed from {a} to {b}"
    result = subprocess.run(
        [
            MAGICK,
            "compare",
            "-metric",
            "AE",
            "-fuzz",
            "0%",
            f"png:{source}",
            f"png:{clone}",
            f"png:{diff}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode in (0, 1), result.stderr
    assert result.returncode == 0 and result.stderr.split()[:1] == ["0"], (
        f"pixel mismatch ({result.stderr.strip()}), see {diff}"
    )
    diff.unlink(missing_ok=True)


@pytest.mark.skipif(
    not PAIRS, reason="set TELEX_VISUAL_PAIRS to a local capture directory"
)
def test_telegram_screenshot_pairs(tmp_path):
    assert MAGICK, "ImageMagick 7 is required for screenshot comparisons"
    _check_pairs(Path(PAIRS).resolve(), tmp_path)


def _check_pairs(root, tmp_path):
    originals = {p.name for p in (root / "source").glob("*.png")}
    copies = {p.name for p in (root / "clone").glob("*.png")}
    assert originals, "no original screenshots"
    assert originals == copies
    manifest = root / "expected.txt"
    if manifest.exists():
        expected = manifest.read_text(encoding="utf-8").splitlines()
        assert len(expected) == len(set(expected)), "duplicate screenshot IDs"
        assert originals == set(expected)
    failures = []
    for name in sorted(originals):
        try:
            _compare(root / "source" / name, root / "clone" / name, tmp_path / name)
        except AssertionError as exc:
            failures.append(f"{name} {exc}")
    assert not failures, "\n".join(failures)


@pytest.mark.skipif(not MAGICK, reason="optional ImageMagick 7")
def test_pixel_oracle_detects_one_pixel_and_layout_changes(tmp_path):
    src, copy, diff = (tmp_path / name for name in ("src.png", "copy.png", "diff.png"))
    subprocess.run([MAGICK, "-size", "40x40", "xc:white", str(src)], check=True)
    shutil.copyfile(src, copy)
    _compare(src, copy, diff)
    subprocess.run(
        [MAGICK, str(src), "-fill", "black", "-draw", "point 7,8", str(copy)],
        check=True,
    )
    with pytest.raises(AssertionError, match="pixel mismatch"):
        _compare(src, copy, diff)
    assert diff.stat().st_size > 0
    subprocess.run([MAGICK, str(src), "-crop", "40x39+0+0", str(copy)], check=True)
    with pytest.raises(AssertionError, match="size changed"):
        _compare(src, copy, diff)


@pytest.mark.skipif(not MAGICK, reason="optional ImageMagick 7")
def test_missing_slide_on_both_sides_cannot_pass(tmp_path):
    root = tmp_path / "pairs"
    for side in ("source", "clone"):
        (root / side).mkdir(parents=True)
        subprocess.run(
            [MAGICK, "-size", "40x40", "xc:white", str(root / side / "slide-1.png")],
            check=True,
        )
    (root / "expected.txt").write_text("slide-1.png\nslide-2.png\n")
    with pytest.raises(AssertionError, match="slide-2"):
        _check_pairs(root, tmp_path)
