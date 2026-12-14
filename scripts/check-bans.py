"""Checks that keep a live account and its safety contracts out of trouble.

- Floods are caught through ``tg_errors.FLOOD_ERRORS``: naming one class lets
  the other 420 (FLOOD_PREMIUM_WAIT) pass as a refusal.
- Every ``iter_messages`` call passes ``wait_time``: Telethon otherwise reads
  history pages back to back.
- State read back later is written through ``tgcli.atomic.replace_text``,
  never bare ``write_text`` / ``write_bytes`` a crash can leave half-written.
- Chat references resolve through ``tgcli.chatref.resolve`` or
  ``tgcli.chatref.resolve_input``, never bare ``chatref.parse(...)``: raw
  parsing skips marked peer-id verification and preview peer pinning.
- Async ``except Exception`` handlers that swallow errors must re-raise
  ``tg_errors.RUN_ABORTING_ERRORS`` or ``tg_errors.NOT_REFUSALS`` first so
  floods and dead sessions are never masked as warnings (ADR-0129).
- Direct stdout/stderr writes stay inside ``output.py`` and the CLI/server
  wrappers; commands emit data via ``output.emit_*`` and diagnostics via
  ``output.note()``.
- Exit codes and process exits stay centralized in ``errors.py`` and the CLI
  entrypoints, never scattered through command handlers.
- ``TelegramClient`` / ``SQLiteSession`` are constructed only in ``session.py``
  and ``client.py`` so every connection uses tgcli's pacing and lock checks.
- ``sqlite3.connect`` stays inside store openers and
  ``state_paths.connect_readonly_sqlite`` so read-only URIs are percent-encoded
  and store invariants are not bypassed.
- Broad sync ``except Exception`` (and ``telex_mcp`` async ``except Exception``)
  handlers may not silently swallow errors without binding and using the
  exception or logging a diagnostic.
- ``src/telex_mcp`` never imports ``telethon`` directly; it goes through
  ``tg`` / ``tg-serve``.
"""

from __future__ import annotations

import argparse
import ast
from pathlib import Path

FLOOD_CLASSES = {"FloodWaitError", "FloodPremiumWaitError"}

ABORT_GUARD_ALLOWLIST = frozenset(
    {
        "src/tgcli/cli.py",
        "src/tgcli/commands/doctor.py",
        "src/tgcli/commands/setup.py",
    }
)

STREAM_WRITE_ALLOWLIST = frozenset(
    {
        "src/tgcli/output.py",
        "src/tgcli/cli.py",
        "src/tgcli/keep.py",
        "src/tgcli/serve.py",
        "src/telex_mcp/__init__.py",
    }
)

EXIT_ALLOWLIST = frozenset(
    {
        "src/tgcli/errors.py",
        "src/tgcli/cli.py",
        "src/tgcli/keep.py",
        "src/tgcli/serve.py",
        "src/telex_mcp/auth.py",
    }
)

RAW_CLIENT_ALLOWLIST = frozenset(
    {
        "src/tgcli/session.py",
        "src/tgcli/client.py",
    }
)

RAW_SQLITE_ALLOWLIST = frozenset(
    {
        "src/tgcli/state_paths.py",
        "src/tgcli/archive/schema.py",
        "src/tgcli/clone/statedb.py",
        "src/tgcli/events.py",
    }
)

_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})
_LOGGER_METHODS = frozenset({"debug", "info", "warning", "error", "exception"})
_LOGGER_RECEIVERS = frozenset({"logging", "log", "logger", "_log", "_logger"})
_SQLITE_MODULES = frozenset({"sqlite3", "sqlite3.dbapi2"})
_SQLITE_OPENERS = frozenset({"connect", "Connection"})


class _FileImports:
    def __init__(self, tree: ast.AST) -> None:
        self.sqlite_modules: set[str] = {"sqlite3"}
        self.sqlite_openers: set[str] = set()
        self.contextlib_modules: set[str] = {"contextlib"}
        self.suppress_names: set[str] = set()
        self.importlib_modules: set[str] = {"importlib"}
        self.import_module_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    if alias.name in _SQLITE_MODULES:
                        self.sqlite_modules.add(bound)
                    elif alias.name == "contextlib":
                        self.contextlib_modules.add(bound)
                    elif alias.name == "importlib":
                        self.importlib_modules.add(bound)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if mod in _SQLITE_MODULES:
                        if alias.name in _SQLITE_OPENERS:
                            self.sqlite_openers.add(bound)
                        elif alias.name == "dbapi2":
                            self.sqlite_modules.add(bound)
                    elif mod == "contextlib" and alias.name == "suppress":
                        self.suppress_names.add(bound)
                    elif mod == "importlib" and alias.name == "import_module":
                        self.import_module_names.add(bound)


def _contains_async(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Await | ast.AsyncFor | ast.AsyncWith):
                return True
    return False


def _expr_names(expr: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(expr):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def _handler_names(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"BaseException"}
    return _expr_names(handler.type)


def _always_reraises(handler: ast.ExceptHandler) -> bool:
    return bool(handler.body) and isinstance(handler.body[-1], ast.Raise)


def _is_logger_call(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id == "note"
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr == "note":
        return isinstance(func.value, ast.Name) and func.value.id in {"output", "out"}
    if func.attr not in _LOGGER_METHODS:
        return False
    receiver = func.value
    if isinstance(receiver, ast.Name) and receiver.id in _LOGGER_RECEIVERS:
        return True
    if isinstance(receiver, ast.Call):
        rf = receiver.func
        if isinstance(rf, ast.Name) and rf.id == "getLogger":
            return True
        if isinstance(rf, ast.Attribute) and rf.attr == "getLogger":
            return True
    return False


def _handler_observes_error(handler: ast.ExceptHandler) -> bool:
    bound = handler.name
    for stmt in handler.body:
        for node in ast.walk(stmt):
            if (
                bound is not None
                and isinstance(node, ast.Name)
                and node.id == bound
                and isinstance(node.ctx, ast.Load)
            ):
                return True
            if isinstance(node, ast.Call) and _is_logger_call(node.func):
                return True
    return False


def _is_sqlite_open_call(func: ast.expr, imports: _FileImports) -> bool:
    if isinstance(func, ast.Name):
        return func.id in imports.sqlite_openers
    if isinstance(func, ast.Attribute) and func.attr in _SQLITE_OPENERS:
        val = func.value
        if isinstance(val, ast.Name) and val.id in imports.sqlite_modules:
            return True
        if (
            isinstance(val, ast.Attribute)
            and val.attr == "dbapi2"
            and isinstance(val.value, ast.Name)
            and val.value.id in imports.sqlite_modules
        ):
            return True
    return False


def _is_broad_suppress_call(node: ast.Call, imports: _FileImports) -> bool:
    func = node.func
    is_suppress = (
        isinstance(func, ast.Name) and func.id in imports.suppress_names
    ) or (
        isinstance(func, ast.Attribute)
        and func.attr == "suppress"
        and isinstance(func.value, ast.Name)
        and func.value.id in imports.contextlib_modules
    )
    if not is_suppress:
        return False
    return any(bool(_expr_names(arg) & _BROAD_EXCEPTIONS) for arg in node.args)


def _dynamic_telethon_import(node: ast.Call, imports: _FileImports) -> bool:
    func = node.func
    is_dynamic = (
        isinstance(func, ast.Name)
        and (func.id == "__import__" or func.id in imports.import_module_names)
    ) or (
        isinstance(func, ast.Attribute)
        and func.attr == "import_module"
        and isinstance(func.value, ast.Name)
        and func.value.id in imports.importlib_modules
    )
    if not is_dynamic or not node.args:
        return False
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value == "telethon" or first.value.startswith("telethon.")
    return False


def _check_call(
    node: ast.Call,
    relative: str,
    *,
    imports: _FileImports,
    is_mcp: bool,
    check_state_write: bool,
    check_raw_chatref: bool,
    check_stream_write: bool,
    check_exit: bool,
    check_raw_client: bool,
    check_raw_sqlite: bool,
    errors: list[str],
) -> None:
    func = node.func
    if is_mcp and _dynamic_telethon_import(node, imports):
        errors.append(
            f"{relative}:{node.lineno} imports telethon inside telex_mcp; "
            "route Telegram calls through tg / tg-serve"
        )
    if check_raw_sqlite and _is_sqlite_open_call(func, imports):
        errors.append(
            f"{relative}:{node.lineno} calls sqlite3.connect directly; "
            "use tgcli.state_paths.connect_readonly_sqlite or the store opener"
        )
    if _is_broad_suppress_call(node, imports):
        errors.append(
            f"{relative}:{node.lineno} silently suppresses Exception/BaseException; "
            "narrow the exception type or handle and log the error"
        )
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if check_state_write and attr in {"write_text", "write_bytes"}:
            errors.append(
                f"{relative}:{node.lineno} calls {attr}; state files must "
                "go through tgcli.atomic.replace_text"
            )
        if attr == "iter_messages" and not any(
            keyword.arg == "wait_time" for keyword in node.keywords
        ):
            errors.append(
                f"{relative}:{node.lineno} calls iter_messages without wait_time; pass "
                "wait_time=pace.PAGE_WAIT_S in a loop or bulk walk, or "
                "wait_time=pace.INTERACTIVE_PAGE_WAIT for one chat read at the "
                "owner's request"
            )
        if (
            check_raw_chatref
            and attr == "parse"
            and isinstance(func.value, ast.Name)
            and func.value.id == "chatref"
        ):
            errors.append(
                f"{relative}:{node.lineno} calls chatref.parse directly; use "
                "tgcli.chatref.resolve or tgcli.chatref.resolve_input instead so "
                "marked peer ids and preview targets are verified"
            )
        if (
            check_stream_write
            and attr in {"write", "writelines"}
            and isinstance(func.value, ast.Attribute)
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
            and func.value.attr in {"stdout", "stderr"}
        ):
            stream = func.value.attr
            errors.append(
                f"{relative}:{node.lineno} writes directly to sys.{stream}; "
                "use tgcli.output.emit_json/emit_readable for stdout and "
                "tgcli.output.note() for stderr"
            )
        if (
            check_exit
            and isinstance(func.value, ast.Name)
            and (
                (func.value.id == "sys" and attr == "exit")
                or (func.value.id == "os" and attr == "_exit")
            )
        ):
            target = f"{func.value.id}.{attr}"
            errors.append(
                f"{relative}:{node.lineno} calls {target}; "
                "raise a tgcli.errors.TgcliError subclass instead"
            )
        if check_raw_client and attr in {"TelegramClient", "SQLiteSession"}:
            errors.append(
                f"{relative}:{node.lineno} constructs {attr} directly; "
                "open sessions through tgcli.session or tgcli.authclient"
            )
    elif (
        check_raw_client
        and isinstance(func, ast.Name)
        and func.id in {"TelegramClient", "SQLiteSession"}
    ):
        errors.append(
            f"{relative}:{node.lineno} constructs {func.id} directly; "
            "open sessions through tgcli.session or tgcli.authclient"
        )


def _check_try(
    node: ast.Try, relative: str, *, check_abort_guard: bool, errors: list[str]
) -> None:
    is_async = _contains_async(node.body)
    is_tgcli = relative.startswith("src/tgcli/")
    prior_names: set[str] = set()
    for handler in node.handlers:
        names = _handler_names(handler)
        catches_broad = handler.type is None or bool(names & _BROAD_EXCEPTIONS)
        if catches_broad and not _always_reraises(handler):
            if is_async and is_tgcli:
                if check_abort_guard:
                    guarded = (
                        "RUN_ABORTING_ERRORS" in prior_names
                        or "NOT_REFUSALS" in prior_names
                        or (
                            "FLOOD_ERRORS" in prior_names
                            and "UnauthorizedError" in prior_names
                        )
                    )
                    if not guarded:
                        errors.append(
                            f"{relative}:{handler.lineno} swallows Exception in an "
                            "async block without guarding tgcli.tg_errors."
                            "RUN_ABORTING_ERRORS or tgcli.tg_errors.NOT_REFUSALS first"
                        )
            elif not _handler_observes_error(handler):
                errors.append(
                    f"{relative}:{handler.lineno} silently swallows Exception; "
                    "narrow the exception type, log/record the error, or re-raise"
                )
        prior_names |= names


def _check_file(path: Path, relative: str) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    imports = _FileImports(tree)
    check_state_write = relative != "src/tgcli/atomic.py"
    check_flood = relative != "src/tgcli/tg_errors.py"
    check_raw_chatref = relative != "src/tgcli/chatref.py"
    check_abort_guard = relative not in ABORT_GUARD_ALLOWLIST
    check_stream_write = relative not in STREAM_WRITE_ALLOWLIST
    check_exit = relative not in EXIT_ALLOWLIST
    check_raw_client = relative not in RAW_CLIENT_ALLOWLIST
    check_raw_sqlite = relative not in RAW_SQLITE_ALLOWLIST
    is_mcp = relative.startswith("src/telex_mcp/")
    errors: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            _check_call(
                node,
                relative,
                imports=imports,
                is_mcp=is_mcp,
                check_state_write=check_state_write,
                check_raw_chatref=check_raw_chatref,
                check_stream_write=check_stream_write,
                check_exit=check_exit,
                check_raw_client=check_raw_client,
                check_raw_sqlite=check_raw_sqlite,
                errors=errors,
            )
        elif is_mcp and isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "telethon" or alias.name.startswith("telethon."):
                    errors.append(
                        f"{relative}:{node.lineno} imports telethon inside telex_mcp; "
                        "route Telegram calls through tg / tg-serve"
                    )
        elif is_mcp and isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "telethon" or mod.startswith("telethon."):
                errors.append(
                    f"{relative}:{node.lineno} imports telethon inside telex_mcp; "
                    "route Telegram calls through tg / tg-serve"
                )
        elif check_flood and isinstance(node, ast.Attribute):
            if node.attr in FLOOD_CLASSES:
                errors.append(
                    f"{relative}:{node.lineno} names {node.attr}; catch floods through "
                    "tgcli.tg_errors.FLOOD_ERRORS"
                )
        elif check_flood and isinstance(node, ast.Name):
            if node.id in FLOOD_CLASSES:
                errors.append(
                    f"{relative}:{node.lineno} names {node.id}; catch floods through "
                    "tgcli.tg_errors.FLOOD_ERRORS"
                )
        elif isinstance(node, ast.Try):
            _check_try(
                node, relative, check_abort_guard=check_abort_guard, errors=errors
            )
        elif check_exit and isinstance(node, ast.Raise) and node.exc is not None:
            exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if isinstance(exc, ast.Name) and exc.id == "SystemExit":
                errors.append(
                    f"{relative}:{node.lineno} raises SystemExit; "
                    "raise a tgcli.errors.TgcliError subclass instead"
                )
        elif check_exit and isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "exit_code"
                    for t in stmt.targets
                ):
                    errors.append(
                        f"{relative}:{stmt.lineno} defines exit_code outside "
                        "tgcli.errors; keep all exit codes in tgcli/errors.py"
                    )
    return errors


def check(root: Path) -> list[str]:
    errors: list[str] = []
    src_root = root / "src"
    if not src_root.is_dir():
        return errors
    for path in sorted(src_root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        errors.extend(_check_file(path, relative))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[1])
    args = parser.parse_args(argv)
    errors = check(args.root)
    if errors:
        for error in errors:
            print(error)
        return 1
    print("ban checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
