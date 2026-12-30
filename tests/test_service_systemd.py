"""Tests for Linux --user systemd memory/timer defaults and AGENTS.md Rule 3 cross-OS AST boundary."""

import ast
import plistlib
from pathlib import Path

import pytest

from telex import service, tg

RULE3_ALLOWED = {"locks.py", "local.py", "call.py", "service.py"}
SIGNAL_ALLOWED = RULE3_ALLOWED | {"server.py"}


def test_systemd_memory_and_timer_tuning_omits_privileged_oom_and_keeps_plist_unchanged():
    unit = service.systemd()
    assert "OOMScoreAdjust" not in unit
    assert 'Environment="MALLOC_ARENA_MAX=2"' in unit
    assert 'Environment="MALLOC_MMAP_THRESHOLD_=131072"' in unit
    assert 'Environment="MALLOC_TRIM_THRESHOLD_=131072"' in unit
    assert "TimerSlackNSec=100ms" in unit
    assert "MemoryAccounting=yes" in unit
    assert "MemoryHigh=512M" in unit
    # macOS ProcessType stays Background until separately benchmarked
    assert plistlib.loads(service.plist())["ProcessType"] == "Background"


def test_rule3_cross_os_ast_boundary():
    pkg = Path(tg.__file__).parent
    for py in sorted(pkg.glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "fcntl" and py.name not in RULE3_ALLOWED:
                        pytest.fail(f"Rule 3 violation in {py.name}: import fcntl")
                    if alias.name == "signal" and py.name not in SIGNAL_ALLOWED:
                        pytest.fail(f"Rule 3 violation in {py.name}: import signal")
            elif isinstance(node, ast.ImportFrom):
                if node.module == "fcntl" and py.name not in RULE3_ALLOWED:
                    pytest.fail(f"Rule 3 violation in {py.name}: from fcntl")
                if node.module == "signal" and py.name not in SIGNAL_ALLOWED:
                    pytest.fail(f"Rule 3 violation in {py.name}: from signal")
            elif isinstance(node, ast.Attribute) and node.attr == "AF_UNIX" and py.name not in RULE3_ALLOWED:
                pytest.fail(f"Rule 3 violation in {py.name}: AF_UNIX")
