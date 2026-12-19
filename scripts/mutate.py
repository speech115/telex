"""Mutation check for the lines a branch changed: is each behavior pinned?

For every comparison and every `and`/`or` on a line of `src/` that differs
from BASE, flip it in a scratch copy of the tree, run the suite, and report
whether a test failed. A mutant that survives is a behavior no test pins, or
code that changes nothing. Too slow for the gate: run it before asking for
review.

    uv run python scripts/mutate.py              # lines changed vs origin/main
    uv run python scripts/mutate.py --base HEAD~3 --limit 20
    uv run python scripts/mutate.py --base 73945c3~1 src/telex/commands/send.py

With --commands the mutants are whole commands instead: the handler of every
entry in `telex.registry.COMMANDS` raises on its first statement, one handler
at a time. A command that survives has no test that notices it is gone.

    uv run python scripts/mutate.py --commands

Exit 0 when every mutant was killed, 1 when one survived, 2 when the
unmutated suite already fails in the scratch copy or a command's handler
cannot be found, 3 when none survived but --limit left some mutants unrun.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
REGISTRY = "src/telex/registry.py"
KNOCKOUT = 'raise RuntimeError("knocked out by scripts/mutate.py")'
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
FAST_BATCH_SIZE = 16
SINGLE_PROC_LIMIT = 32
FULL_FALLBACK_LIMIT = 250

_BASELINE_ARGS: list[str] = []
_BASELINE_ENV: dict[str, str] = {}

COV_PLUGIN_SOURCE = '''"""Pytest plugin for sys.monitoring line coverage."""

from __future__ import annotations

from collections import defaultdict
import json
import os
from pathlib import Path
import sys
import time
import pytest

TARGETS: dict[str, str] = json.loads(os.environ.get("TELEX_MUTATE_COV_TARGETS", "{}"))
COV_DIR = os.environ.get("TELEX_MUTATE_COV_DIR", "")
_REALPATH_CACHE: dict[str, str | None] = {}
_CODE_REL: dict[object, str] = {}
_CURRENT_NODEID: str | None = None
_CURRENT_LINES: set[tuple[str, int]] = set()
_IMPORT_LINES: set[tuple[str, int]] = set()
_LINE_TO_TESTS: dict[str, list[str]] = defaultdict(list)
_DURATIONS: dict[str, float] = {}
_TOOL_ID: int | None = None


def _acquire_tool_id() -> int | None:
    if not hasattr(sys, "monitoring") or not TARGETS or not COV_DIR:
        return None
    mon = sys.monitoring
    for candidate in (mon.COVERAGE_ID, mon.PROFILER_ID, 4, 5):
        if mon.get_tool(candidate) is None:
            try:
                mon.use_tool_id(candidate, "telex_mutate_cov")
            except ValueError:
                continue
            return candidate
    return None


def _resolve(filename: str) -> str | None:
    cached = _REALPATH_CACHE.get(filename)
    if cached is not None or filename in _REALPATH_CACHE:
        return cached
    if filename.startswith("<"):
        _REALPATH_CACHE[filename] = None
        return None
    rel = TARGETS.get(os.path.realpath(filename))
    _REALPATH_CACHE[filename] = rel
    return rel


def _on_start(code: object, offset: int) -> object:
    del offset
    filename = getattr(code, "co_filename", "")
    rel = _resolve(filename)
    if rel is not None and _TOOL_ID is not None:
        _CODE_REL[code] = rel
        sys.monitoring.set_local_events(_TOOL_ID, code, sys.monitoring.events.LINE)
    return sys.monitoring.DISABLE


def _on_line(code: object, lineno: int) -> None:
    rel = _CODE_REL.get(code)
    if rel is None:
        return
    key = (rel, lineno)
    if _CURRENT_NODEID is None:
        _IMPORT_LINES.add(key)
    else:
        _CURRENT_LINES.add(key)


def _install() -> None:
    global _TOOL_ID
    tid = _acquire_tool_id()
    if tid is None:
        return
    _TOOL_ID = tid
    mon = sys.monitoring
    mon.register_callback(tid, mon.events.PY_START, _on_start)
    mon.register_callback(tid, mon.events.LINE, _on_line)
    mon.set_events(tid, mon.events.PY_START)


_install()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    global _CURRENT_NODEID, _CURRENT_LINES
    del nextitem
    prev_env = os.environ.get("TELEX_MUTATE_NODEID")
    nodeid = item.nodeid
    _CURRENT_NODEID = nodeid
    _CURRENT_LINES = set()
    os.environ["TELEX_MUTATE_NODEID"] = nodeid
    started = time.monotonic()
    try:
        yield
    finally:
        _DURATIONS[nodeid] = time.monotonic() - started
        for rel, line in _CURRENT_LINES:
            _LINE_TO_TESTS[f"{rel}:{line}"].append(nodeid)
        _CURRENT_LINES = set()
        _CURRENT_NODEID = None
        if prev_env is None:
            os.environ.pop("TELEX_MUTATE_NODEID", None)
        else:
            os.environ["TELEX_MUTATE_NODEID"] = prev_env


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    del session, exitstatus
    if _TOOL_ID is not None:
        mon = sys.monitoring
        mon.set_events(_TOOL_ID, 0)
        mon.free_tool_id(_TOOL_ID)
    if not COV_DIR:
        return
    payload = {
        "durations": _DURATIONS,
        "line_to_tests": dict(_LINE_TO_TESTS),
        "import_lines": [[rel, line] for rel, line in sorted(_IMPORT_LINES)],
    }
    Path(COV_DIR, f"{os.getpid()}.json").write_text(json.dumps(payload))
'''

SITECUSTOMIZE_SOURCE = '''"""Subprocess sys.monitoring coverage recorder."""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import sys

_NODEID = os.environ.get("TELEX_MUTATE_NODEID", "")
_COV_DIR = os.environ.get("TELEX_MUTATE_COV_DIR", "")
_TARGETS: dict[str, str] = json.loads(os.environ.get("TELEX_MUTATE_COV_TARGETS", "{}"))
_REALPATH_CACHE: dict[str, str | None] = {}
_CODE_REL: dict[object, str] = {}
_HITS: set[tuple[str, int]] = set()
_TOOL_ID: int | None = None


def _resolve(filename: str) -> str | None:
    cached = _REALPATH_CACHE.get(filename)
    if cached is not None or filename in _REALPATH_CACHE:
        return cached
    if filename.startswith("<"):
        _REALPATH_CACHE[filename] = None
        return None
    rel = _TARGETS.get(os.path.realpath(filename))
    _REALPATH_CACHE[filename] = rel
    return rel


def _on_start(code: object, offset: int) -> object:
    del offset
    filename = getattr(code, "co_filename", "")
    rel = _resolve(filename)
    if rel is not None and _TOOL_ID is not None:
        _CODE_REL[code] = rel
        sys.monitoring.set_local_events(_TOOL_ID, code, sys.monitoring.events.LINE)
    return sys.monitoring.DISABLE


def _on_line(code: object, lineno: int) -> None:
    rel = _CODE_REL.get(code)
    if rel is not None:
        _HITS.add((rel, lineno))


def _flush() -> None:
    if _TOOL_ID is not None:
        mon = sys.monitoring
        mon.set_events(_TOOL_ID, 0)
        mon.free_tool_id(_TOOL_ID)
    if not _HITS or not _COV_DIR or not _NODEID:
        return
    payload = {
        "durations": {},
        "line_to_tests": {f"{rel}:{line}": [_NODEID] for rel, line in _HITS},
        "import_lines": [],
    }
    Path(_COV_DIR, f"sub-{os.getpid()}.json").write_text(json.dumps(payload))


def _install() -> None:
    global _TOOL_ID
    if not _NODEID or not _COV_DIR or not _TARGETS or not hasattr(sys, "monitoring"):
        return
    mon = sys.monitoring
    for candidate in (mon.COVERAGE_ID, mon.PROFILER_ID, 4, 5):
        if mon.get_tool(candidate) is None:
            try:
                mon.use_tool_id(candidate, "telex_mutate_sub")
            except ValueError:
                continue
            _TOOL_ID = candidate
            break
    if _TOOL_ID is None:
        return
    mon.register_callback(_TOOL_ID, mon.events.PY_START, _on_start)
    mon.register_callback(_TOOL_ID, mon.events.LINE, _on_line)
    mon.set_events(_TOOL_ID, mon.events.PY_START)
    atexit.register(_flush)


_install()
'''


@dataclass(frozen=True)
class Mutant:
    path: str
    line: int
    before: str
    after: str
    source: str


@dataclass(frozen=True)
class CoverageMap:
    line_to_tests: dict[tuple[str, int], tuple[str, ...]]
    import_lines: frozenset[tuple[str, int]]
    recorded_tests: int

    def tests_for(self, path: str, line: int) -> tuple[str, ...]:
        return self.line_to_tests.get((path, line), ())


def changed_lines(base: str, paths: list[str]) -> dict[str, set[int]]:
    """Lines under PATHS that differ from BASE, by repository-relative path."""
    diff = subprocess.run(
        ["git", "diff", "-U0", base, "--", *paths],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    lines: dict[str, set[int]] = {}
    path = None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            path = row[6:] if row.startswith("+++ b/") else None
        elif path and path.endswith(".py") and (match := HUNK.match(row)):
            start, count = int(match[1]), int(match[2] or 1)
            lines.setdefault(path, set()).update(range(start, start + count))
    untracked = subprocess.run(
        ["git", "ls-files", "-z", "--others", "--exclude-standard", "--", *paths],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode()
    for name in filter(None, untracked.split("\0")):
        if name.endswith(".py") and (ROOT / name).is_file():
            count = len((ROOT / name).read_text().splitlines())
            lines.setdefault(name, set()).update(range(1, count + 1))
    return lines


def mutants(path: str, source: str, lines: set[int]) -> list[Mutant]:
    """One mutant per comparison operator or `and`/`or` on single LINES.

    A chained comparison (`0 < x <= n`) yields one mutant per operator.
    """
    found = []
    rows = source.splitlines(keepends=True)
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Compare | ast.BoolOp):
            continue
        if node.lineno not in lines or node.lineno != node.end_lineno:
            continue
        for flipped in flips(node):
            row = rows[node.lineno - 1]
            raw = row.encode()
            assert node.end_col_offset is not None
            before = raw[node.col_offset : node.end_col_offset].decode()
            after = f"({ast.unparse(flipped)})"
            mutated = raw[: node.col_offset].decode() + after
            mutated += raw[node.end_col_offset :].decode()
            rows[node.lineno - 1] = mutated
            found.append(Mutant(path, node.lineno, before, after, "".join(rows)))
            rows[node.lineno - 1] = row
    return sorted(found, key=lambda mutant: (mutant.line, mutant.after))


def flips(node: ast.Compare | ast.BoolOp) -> list[ast.expr]:
    """Each single-operator flip of a comparison or `and`/`or` node."""
    if isinstance(node, ast.BoolOp):
        op = ast.And() if isinstance(node.op, ast.Or) else ast.Or()
        return [ast.BoolOp(op, node.values)]
    result: list[ast.expr] = []
    for index, operator in enumerate(node.ops):
        swap = SWAP.get(type(operator))
        if swap is not None:
            ops = [*node.ops[:index], swap(), *node.ops[index + 1 :]]
            result.append(ast.Compare(node.left, ops, node.comparators))
    return result


def command_handlers(registry: str) -> dict[str, tuple[str, str]]:
    """The (module, function) behind each key of the registry's COMMANDS.

    Reads the table as written: `_lazy("module", "function")`, or a helper
    that returns `_lazy("module", name)`, in the `run` of each entry.
    """
    tree = ast.parse(registry)
    helpers: dict[str, str] = {}
    table: ast.Dict | None = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Return) and isinstance(inner.value, ast.Call):
                    module, function = _lazy_arguments(inner.value)
                    if module is not None and function is None:
                        helpers[node.name] = module
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name) and target.id == "COMMANDS":
                if isinstance(node.value, ast.Dict):
                    table = node.value
    if table is None:
        raise LookupError(f"no COMMANDS table in {REGISTRY}")
    found: dict[str, tuple[str, str]] = {}
    for key, entry in zip(table.keys, table.values, strict=True):
        command = _text(key)
        if command is None:
            raise LookupError(f"a COMMANDS key in {REGISTRY} is not a string literal")
        handler = _handler_of(_run_argument(entry), helpers)
        if handler is None:
            raise LookupError(f"cannot find the handler of {command!r} in {REGISTRY}")
        found[command] = handler
    return found


def _handler_of(
    run: ast.Call | None, helpers: dict[str, str]
) -> tuple[str, str] | None:
    if run is None:
        return None
    module, function = _lazy_arguments(run)
    if module is not None and function is not None:
        return module, function
    helper = helpers.get(_called(run) or "")
    name = _text(run.args[0]) if len(run.args) == 1 else None
    if helper is not None and name is not None:
        return helper, name
    return None


def _called(call: ast.Call) -> str | None:
    return call.func.id if isinstance(call.func, ast.Name) else None


def _text(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _lazy_arguments(call: ast.Call) -> tuple[str | None, str | None]:
    """The literal module and function of a `_lazy(module, function)` call."""
    if _called(call) != "_lazy" or len(call.args) != 2:
        return None, None
    return _text(call.args[0]), _text(call.args[1])


def _run_argument(entry: ast.expr) -> ast.Call | None:
    if not isinstance(entry, ast.Call):
        return None
    named = [keyword.value for keyword in entry.keywords if keyword.arg == "run"]
    run = named[0] if named else entry.args[0] if entry.args else None
    return run if isinstance(run, ast.Call) else None


def knock_out(source: str, function: str) -> tuple[int, str]:
    """SOURCE with FUNCTION raising on its first statement, and that line."""
    for node in ast.parse(source).body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name != function:
            continue
        body = node.body[1:] if ast.get_docstring(node) is not None else node.body
        if not body:
            break
        rows = source.splitlines(keepends=True)
        line = body[0].lineno
        indent = " " * body[0].col_offset
        rows.insert(line - 1, f"{indent}{KNOCKOUT}\n")
        mutated = "".join(rows)
        ast.parse(mutated)
        return line, mutated
    raise LookupError(f"no statement to knock out in {function}")


def knockouts(root: Path) -> list[Mutant]:
    """One mutant per command handler, labelled with the commands it runs."""
    commands: dict[tuple[str, str], list[str]] = defaultdict(list)
    handlers = command_handlers((root / REGISTRY).read_text())
    for command, handler in handlers.items():
        commands[handler].append(command)
    found = []
    for (module, function), names in commands.items():
        path = f"src/{module.replace('.', '/')}.py"
        line, mutated = knock_out((root / path).read_text(), function)
        found.append(Mutant(path, line, ", ".join(names), "raise", mutated))
    return sorted(found, key=lambda mutant: (mutant.path, mutant.line))


def _run_pytest(
    tree: Path,
    timeout: float,
    pytest_args: list[str],
    extra_env: dict[str, str] | None = None,
) -> int:
    home_dir = tree / "home"
    home_dir.mkdir(exist_ok=True)
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("TELEX_", "TGCLI_"))
    }
    pythonpath = str(tree / "src")
    if extra_env and "PYTHONPATH_PREPEND" in extra_env:
        pythonpath = f"{extra_env['PYTHONPATH_PREPEND']}{os.pathsep}{pythonpath}"
    env.update(
        PYTHONPATH=pythonpath,
        HOME=str(home_dir),
        PYTHONDONTWRITEBYTECODE="1",
    )
    if extra_env:
        for key, value in extra_env.items():
            if key != "PYTHONPATH_PREPEND":
                env[key] = value
    try:
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "--no-header"]
            + ["-p", "no:cacheprovider", *pytest_args],
            cwd=tree,
            env=env,
            capture_output=True,
            timeout=timeout,
        ).returncode
    except subprocess.TimeoutExpired:
        return -1


def run_suite(tree: Path, timeout: float) -> int:
    """Run the full unskipped test suite inside scratch TREE."""
    test_files = list((tree / "tests").rglob("test_*.py"))
    xdist = ["-n", "auto", "--dist", "worksteal"] if len(test_files) > 4 else []
    args = [*_BASELINE_ARGS, *xdist, "tests", "--ignore=tests/live"]
    extra_env = dict(_BASELINE_ENV) if _BASELINE_ENV else None
    return _run_pytest(tree, timeout, args, extra_env=extra_env)


def killed(tree: Path, mutant: Mutant, timeout: float) -> bool:
    """Return True if the full suite fails when MUTANT is applied to TREE."""
    target = tree / mutant.path
    original = target.read_text()
    target.write_text(mutant.source)
    try:
        return run_suite(tree, timeout) != 0
    finally:
        target.write_text(original)


def _write_coverage_helper(
    helper_dir: Path,
    cov_dir: Path,
    base_tree: Path,
    target_paths: set[str],
) -> dict[str, str]:
    helper_dir.mkdir(parents=True, exist_ok=True)
    cov_dir.mkdir(parents=True, exist_ok=True)
    (helper_dir / "_mutate_cov.py").write_text(COV_PLUGIN_SOURCE)
    (helper_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_SOURCE)
    target_map = {
        os.path.realpath(str(base_tree / rel)): rel for rel in sorted(target_paths)
    }
    return {
        "PYTHONPATH_PREPEND": str(helper_dir),
        "TELEX_MUTATE_COV_TARGETS": json.dumps(target_map),
        "TELEX_MUTATE_COV_DIR": str(cov_dir),
    }


def _load_coverage_map(cov_dir: Path) -> CoverageMap | None:
    if not cov_dir.is_dir():
        return None
    durations: dict[str, float] = {}
    raw_lines: dict[str, set[str]] = defaultdict(set)
    import_lines: set[tuple[str, int]] = set()
    for report in sorted(cov_dir.glob("*.json")):
        data = json.loads(report.read_text())
        for nodeid, elapsed in data.get("durations", {}).items():
            durations[nodeid] = elapsed
        for key, nodeids in data.get("line_to_tests", {}).items():
            raw_lines[key].update(nodeids)
        for rel, line in data.get("import_lines", []):
            import_lines.add((rel, int(line)))
    if not durations:
        return None
    line_to_tests: dict[tuple[str, int], tuple[str, ...]] = {}
    for key, nodeids in raw_lines.items():
        rel, line_str = key.rsplit(":", 1)
        ordered = tuple(sorted(nodeids, key=lambda n: (durations.get(n, 999.0), n)))
        line_to_tests[(rel, int(line_str))] = ordered
    return CoverageMap(
        line_to_tests=line_to_tests,
        import_lines=frozenset(import_lines),
        recorded_tests=len(durations),
    )


def _tracked_files() -> list[str]:
    listing = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    raw = subprocess.run(
        listing,
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode()
    return [name for name in filter(None, raw.split("\0")) if (ROOT / name).is_file()]


def _copy_base_tree(base_tree: Path, files: list[str]) -> None:
    base_tree.mkdir(parents=True, exist_ok=True)
    for name in files:
        dst = base_tree / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, dst)
    (base_tree / "home").mkdir(exist_ok=True)


def _create_worker_trees(
    scratch: Path,
    base_tree: Path,
    files: list[str],
    count: int,
) -> list[Path]:
    trees: list[Path] = []
    for index in range(count):
        worker_tree = scratch / f"worker-{index}"
        worker_tree.mkdir(parents=True, exist_ok=True)
        for name in files:
            dst = worker_tree / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.link(base_tree / name, dst)
        (worker_tree / "home").mkdir(exist_ok=True)
        trees.append(worker_tree)
    return trees


def _run_baseline(
    base_tree: Path,
    scratch: Path,
    timeout: float,
    target_paths: set[str],
    collect_coverage: bool,
) -> tuple[int, CoverageMap | None]:
    global _BASELINE_ARGS, _BASELINE_ENV
    cov_dir = scratch / "_mutate_cov_data"
    if not collect_coverage:
        return run_suite(base_tree, timeout), None
    helper_dir = scratch / "_mutate_helper"
    cov_env = _write_coverage_helper(helper_dir, cov_dir, base_tree, target_paths)
    prev_args, prev_env = _BASELINE_ARGS, _BASELINE_ENV
    _BASELINE_ARGS = ["-p", "_mutate_cov"]
    _BASELINE_ENV = cov_env
    try:
        rc = run_suite(base_tree, timeout)
    finally:
        _BASELINE_ARGS = prev_args
        _BASELINE_ENV = prev_env
    if rc != 0:
        return rc, None
    return 0, _load_coverage_map(cov_dir)


def _kill_with_coverage(
    worker_tree: Path,
    mutant: Mutant,
    timeout: float,
    coverage: CoverageMap | None,
    verify_survivors: bool,
    full_suite_lock: threading.Lock,
) -> bool:
    if coverage is None or (mutant.path, mutant.line) in coverage.import_lines:
        with full_suite_lock:
            return run_suite(worker_tree, timeout) != 0
    covering = coverage.tests_for(mutant.path, mutant.line)
    if not covering:
        if verify_survivors:
            with full_suite_lock:
                return run_suite(worker_tree, timeout) != 0
        return False
    if len(covering) > FULL_FALLBACK_LIMIT:
        with full_suite_lock:
            return run_suite(worker_tree, timeout) != 0
    fast_batch = covering[:FAST_BATCH_SIZE]
    if _run_pytest(worker_tree, timeout, list(fast_batch)) != 0:
        return True
    rest = covering[FAST_BATCH_SIZE:]
    if rest:
        if len(rest) > SINGLE_PROC_LIMIT:
            with full_suite_lock:
                rc = _run_pytest(
                    worker_tree, timeout, ["-n", "auto", "--dist", "worksteal", *rest]
                )
        else:
            rc = _run_pytest(worker_tree, timeout, list(rest))
        if rc != 0:
            return True
    if verify_survivors:
        with full_suite_lock:
            return run_suite(worker_tree, timeout) != 0
    return False


def _evaluate_mutant(
    worker_pool: queue.Queue[Path],
    base_tree: Path,
    mutant: Mutant,
    timeout: float,
    coverage: CoverageMap | None,
    verify_survivors: bool,
    full_suite_lock: threading.Lock,
) -> bool:
    worker_tree = worker_pool.get()
    try:
        target = worker_tree / mutant.path
        target.unlink()
        target.write_text(mutant.source)
        try:
            home_dir = worker_tree / "home"
            shutil.rmtree(home_dir, ignore_errors=True)
            home_dir.mkdir(exist_ok=True)
            return _kill_with_coverage(
                worker_tree,
                mutant,
                timeout,
                coverage,
                verify_survivors,
                full_suite_lock,
            )
        finally:
            target.unlink()
            os.link(base_tree / mutant.path, target)
    finally:
        worker_pool.put(worker_tree)


def _default_jobs() -> int:
    cpus = os.cpu_count() or 2
    return max(1, min(6, cpus // 2))


def _collect_candidates(base: str, paths: list[str]) -> list[Mutant]:
    return [
        mutant
        for path, lines in sorted(changed_lines(base, paths).items())
        if (ROOT / path).is_file()
        for mutant in mutants(path, (ROOT / path).read_text(), lines)
    ]


def _run_batch(
    batch: list[Mutant],
    worker_trees: list[Path],
    base_tree: Path,
    timeout: float,
    coverage: CoverageMap | None,
    verify_survivors: bool,
) -> int:
    worker_pool: queue.Queue[Path] = queue.Queue()
    for tree in worker_trees:
        worker_pool.put(tree)
    full_suite_lock = threading.Lock()
    survived = 0
    with ThreadPoolExecutor(max_workers=len(worker_trees)) as executor:
        futures: list[tuple[Mutant, Future[bool]]] = [
            (
                mutant,
                executor.submit(
                    _evaluate_mutant,
                    worker_pool,
                    base_tree,
                    mutant,
                    timeout,
                    coverage,
                    verify_survivors,
                    full_suite_lock,
                ),
            )
            for mutant in batch
        ]
        for mutant, future in futures:
            status = "killed" if future.result() else "SURVIVED"
            survived += status == "SURVIVED"
            where = f"{mutant.path}:{mutant.line}"
            print(f"{status}\t{where}\t{mutant.before} -> {mutant.after}", flush=True)
    return survived


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("paths", nargs="*", default=["src"])
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--jobs", "-j", type=int, default=_default_jobs())
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--verify-survivors", action="store_true")
    parser.add_argument(
        "--commands",
        action="store_true",
        help="knock out each command's handler instead of mutating changed lines",
    )
    args = parser.parse_args()

    if args.commands:
        try:
            candidates = knockouts(ROOT)
        except (LookupError, OSError, SyntaxError) as error:
            print(f"cannot knock out the commands: {error}")
            return 2
        limit = args.limit
    else:
        candidates = _collect_candidates(args.base, args.paths)
        if not candidates:
            print(f"no comparison or and/or on lines changed since {args.base}")
            return 0
        limit = 30 if args.limit is None else args.limit
    batch = candidates[:limit]
    target_paths = {mutant.path for mutant in batch}
    files = _tracked_files()
    with tempfile.TemporaryDirectory(prefix="telex-mutate-") as scratch_dir:
        scratch = Path(scratch_dir)
        base_tree = scratch / "base"
        _copy_base_tree(base_tree, files)
        rc, coverage = _run_baseline(
            base_tree,
            scratch,
            args.timeout,
            target_paths,
            collect_coverage=not args.full,
        )
        if rc != 0:
            print("the unmutated suite fails in the scratch copy; nothing to measure")
            return 2
        worker_count = 1 if coverage is None else min(max(1, args.jobs), len(batch))
        worker_trees = _create_worker_trees(scratch, base_tree, files, worker_count)
        survived = _run_batch(
            batch,
            worker_trees,
            base_tree,
            args.timeout,
            coverage,
            args.verify_survivors,
        )
    skipped = len(candidates) - len(batch)
    tail = f", {skipped} not run (--limit)" if skipped else ""
    print(f"{survived} of {len(batch)} survived{tail}")
    if survived:
        return 1
    return 3 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
