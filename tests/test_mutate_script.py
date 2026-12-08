"""scripts/mutate.py: which mutants it builds and what its exit code claims."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "mutate.py"


@pytest.fixture
def mutate(monkeypatch) -> ModuleType:
    name = "tgcli_mutate_script"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *argv: str) -> None:
    subprocess.run(["git", *argv], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "old.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_mutant_slices_a_non_ascii_line_by_bytes(mutate):
    source = 'label = "…" + ("a" if size == 4 else "b")\n'

    [mutant] = mutate.mutants("m.py", source, {1})

    assert mutant.before == "size == 4"
    assert mutant.after == "(size != 4)"
    assert 'label = "…" + ("a" if (size != 4) else "b")' in mutant.source
    ast.parse(mutant.source)


def test_chained_comparison_yields_one_mutant_per_operator(mutate):
    found = mutate.mutants("m.py", "ok = 0 < x <= limit\n", {1})

    assert sorted(mutant.after for mutant in found) == [
        "(0 < x > limit)",
        "(0 >= x <= limit)",
    ]


def test_untracked_python_file_counts_as_fully_added(mutate, repo, monkeypatch):
    (repo / "src" / "new.py").write_text("a = 1\nb = a == 1\n")
    (repo / "src" / "notes.txt").write_text("not python\n")
    monkeypatch.setattr(mutate, "ROOT", repo)

    assert mutate.changed_lines("HEAD", ["src"]) == {"src/new.py": {1, 2}}


def test_limit_that_skips_mutants_does_not_exit_zero(mutate, repo, monkeypatch, capsys):
    (repo / "src" / "old.py").write_text("x = 1\ny = x == 1 or x != 2\n")
    monkeypatch.setattr(mutate, "ROOT", repo)
    calls = []

    def fake_suite(tree, timeout):
        calls.append(tree)
        return 0 if len(calls) == 1 else 1

    monkeypatch.setattr(mutate, "run_suite", fake_suite)
    monkeypatch.setattr(sys, "argv", ["mutate.py", "--base", "HEAD", "--limit", "1"])

    code = mutate.main()

    assert code == 3
    assert "not run (--limit)" in capsys.readouterr().out


def _commit_repo(repo: Path, files: dict[str, str], message: str) -> None:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)


def test_real_pytest_selection_skips_unrelated_tests_and_uncovered_lines(
    mutate, repo, monkeypatch, capsys
):
    _commit_repo(
        repo,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/calc.py": "def classify(x):\n    return 'other'\n",
            "tests/test_calc.py": (
                "from pkg.calc import classify\n\n"
                "def test_classify_one():\n"
                "    assert classify(0) == 'other'\n"
            ),
            "tests/test_unrelated.py": (
                "def test_unrelated_stuff():\n    assert 2 + 2 == 4\n"
            ),
        },
        "add pkg",
    )
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def classify(x):\n"
        "    if x > 10 and x > 5:\n"
        "        return 'big'\n"
        "    return 'other'\n"
        "\n"
        "def dead_branch(x):\n"
        "    if x == 99:\n"
        "        return True\n"
        "    return False\n"
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from pkg.calc import classify\n\n"
        "def test_classify_one():\n"
        "    assert classify(20) == 'big'\n"
        "    assert classify(0) == 'other'\n"
    )
    monkeypatch.setattr(mutate, "ROOT", repo)
    recorded_invocations: list[list[str]] = []
    real_run_pytest = mutate._run_pytest

    def spy_run_pytest(tree, timeout, pytest_args, extra_env=None):
        recorded_invocations.append(list(pytest_args))
        return real_run_pytest(tree, timeout, pytest_args, extra_env=extra_env)

    monkeypatch.setattr(mutate, "_run_pytest", spy_run_pytest)
    monkeypatch.setattr(
        sys, "argv", ["mutate.py", "--base", "HEAD", "--jobs", "1", "src"]
    )

    code = mutate.main()
    out = capsys.readouterr().out

    assert code == 1
    lines = out.splitlines()
    assert lines[0] == "killed\tsrc/pkg/calc.py:2\tx > 10 -> (x <= 10)"
    assert lines[1] == "killed\tsrc/pkg/calc.py:2\tx > 5 -> (x <= 5)"
    assert lines[2] == (
        "SURVIVED\tsrc/pkg/calc.py:2\tx > 10 and x > 5 -> (x > 10 or x > 5)"
    )
    assert lines[3] == "SURVIVED\tsrc/pkg/calc.py:7\tx == 99 -> (x != 99)"
    assert "2 of 4 survived" in lines[4]
    mutant_calls = recorded_invocations[1:]
    assert len(mutant_calls) == 3
    assert all(
        args == ["tests/test_calc.py::test_classify_one"] for args in mutant_calls
    )


def test_import_time_mutation_falls_back_to_full_suite(
    mutate, repo, monkeypatch, capsys
):
    _commit_repo(
        repo,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/cfg.py": "FLAG = False\n",
            "tests/test_cfg.py": (
                "from pkg.cfg import FLAG\n\n"
                "def test_flag():\n    assert FLAG is True\n"
            ),
        },
        "add cfg",
    )
    (repo / "src" / "pkg" / "cfg.py").write_text("FLAG = 2 > 1\n")
    monkeypatch.setattr(mutate, "ROOT", repo)
    monkeypatch.setattr(
        sys, "argv", ["mutate.py", "--base", "HEAD", "--jobs", "1", "src"]
    )

    code = mutate.main()
    out = capsys.readouterr().out

    assert code == 0
    assert "killed\tsrc/pkg/cfg.py:1\t2 > 1 -> (2 <= 1)" in out


def test_subprocess_coverage_kills_mutant(mutate, repo, monkeypatch, capsys):
    _commit_repo(
        repo,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/sub.py": "def check(n):\n    return False\n",
            "tests/test_sub.py": (
                "import subprocess\n"
                "import sys\n"
                "\n"
                "def test_sub_invocation():\n"
                "    rc = subprocess.run(\n"
                '        [sys.executable, "-c",\n'
                '         "from pkg.sub import check; assert check(5)"],\n'
                "        check=False,\n"
                "    ).returncode\n"
                "    assert rc == 0\n"
            ),
        },
        "add sub",
    )
    (repo / "src" / "pkg" / "sub.py").write_text("def check(n):\n    return n > 3\n")
    monkeypatch.setattr(mutate, "ROOT", repo)
    monkeypatch.setattr(
        sys, "argv", ["mutate.py", "--base", "HEAD", "--jobs", "1", "src"]
    )

    code = mutate.main()
    out = capsys.readouterr().out

    assert code == 0
    assert "killed\tsrc/pkg/sub.py:2\tn > 3 -> (n <= 3)" in out


def test_parallel_jobs_preserve_order_and_isolation(mutate, repo, monkeypatch, capsys):
    _commit_repo(
        repo,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/par.py": "def f(a, b):\n    return False\n",
            "tests/test_par.py": (
                "from pkg.par import f\n"
                "\n"
                "def test_f():\n"
                "    assert f(2, 2) is True\n"
                "    assert f(0, 2) is False\n"
                "    assert f(2, 0) is False\n"
            ),
        },
        "add par",
    )
    (repo / "src" / "pkg" / "par.py").write_text(
        "def f(a, b):\n    return a > 1 and b > 1\n"
    )
    monkeypatch.setattr(mutate, "ROOT", repo)
    monkeypatch.setattr(
        sys, "argv", ["mutate.py", "--base", "HEAD", "--jobs", "2", "src"]
    )

    code = mutate.main()
    out = capsys.readouterr().out

    assert code == 0
    lines = out.splitlines()
    assert lines[0] == "killed\tsrc/pkg/par.py:2\ta > 1 -> (a <= 1)"
    assert lines[1] == "killed\tsrc/pkg/par.py:2\ta > 1 and b > 1 -> (a > 1 or b > 1)"
    assert lines[2] == "killed\tsrc/pkg/par.py:2\tb > 1 -> (b <= 1)"
    assert "0 of 3 survived" in lines[3]
