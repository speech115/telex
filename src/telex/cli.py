"""Process lifecycle for `tg`: parse, preflight, execute, emit, journal.

The grammar lives in parser.py, pre-network validation in preflight.py, and
network routing in dispatch.py. What stays here is the shape of a single
invocation and nothing else.
"""

import argparse
import contextlib
import io
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager
from typing import NoReturn

from telex import (
    deadline,
    invocations,
    output,
    pace,
    peer_index,
    preflight,
    registry,
    remote,
    safety,
    trace,
)
from telex.config import load_config, resolve_account
from telex.errors import CommandTimeoutError, PartialFailure, TelexError
from telex.formatting import mask_phones_in_text
from telex.parser import build_parser, command_path, shared_tree


def _logger():
    import logging

    return logging.getLogger(__name__)


def _error_site(err: BaseException) -> str | None:
    """`module:function` of the innermost telex frame that raised `err`."""
    site = None
    frame = err.__traceback__
    while frame is not None:
        module = frame.tb_frame.f_globals.get("__name__", "")
        if module.startswith("telex."):
            site = f"{module.removeprefix('telex.')}:{frame.tb_frame.f_code.co_name}"
        frame = frame.tb_next
    return site


__all__ = ["build_parser", "main", "entrypoint"]

HELP_TOKENS = frozenset({"-h", "--help", "--version"})

TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class _TerminationSignal(BaseException):
    """SIGTERM/SIGHUP escape: a BaseException, for the same reason."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class UsageError(TelexError):
    """Argument misuse; parser.error already put the detail on stderr."""

    code = "USAGE"


def _enable_verbose_diagnostics():
    import logging

    configured = []
    for name in ("telex", "telethon"):
        logger = logging.getLogger(name)
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        configured.append((logger, logger.level, logger.propagate, handler))
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
    return configured


def _restore_diagnostics(configured) -> None:
    for logger, level, propagate, handler in configured:
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


def _apply_global_defaults(args) -> None:
    """Backfill global flags argparse suppressed on the subparser it matched.

    The default deadline (CONTRACT §1) is 60 s of wall time; long-running
    commands keep none — each command declares its own in `telex.registry`.
    """
    defaults = {
        "account": None,
        "json": False,
        "readonly": False,
        "timeout": registry.lookup(args).default_timeout(args),
        "verbose": False,
    }
    for name, default in defaults.items():
        if not hasattr(args, name):
            setattr(args, name, default)


@contextlib.contextmanager
def _honest_termination():
    """Let SIGTERM/SIGHUP journal the run, then die by the signal anyway.

    CONTRACT §6 promises one object per parsed command; a default-disposition
    kill appends none. Raising from the handler lets main's `finally` write the
    honest row, and `entrypoint` then restores the default disposition and
    re-raises so the shell still sees a signal death. Nothing else is done
    here: a killed run must not wait on cleanup that could hang.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def fire(signum, frame):
        raise _TerminationSignal(signum)

    previous = [(number, signal.signal(number, fire)) for number in TERMINATION_SIGNALS]
    try:
        yield
    finally:
        for number, handler in previous:
            signal.signal(number, handler)


@contextmanager
def _tolerate_hangup():
    """Let an error envelope fail to reach a reader that already hung up.

    The error arms are siblings of `except BrokenPipeError`, so without this
    a closed pipe would escape past the journal and leave the run recorded
    with its pre-failure codes.
    """
    try:
        yield
    except BrokenPipeError:
        _silence_stdout()


def _silence_stdout() -> None:
    """Point stdout at /dev/null so shutdown cannot re-raise a broken pipe."""
    try:
        fd = sys.stdout.fileno()
    except (OSError, ValueError):
        return
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, fd)
    os.close(devnull)


def _execute(
    args, spec: registry.Command, argv: list[str], *, config=None
) -> dict | remote.Reply:
    """Run one prepared invocation, opening only the resources it needs.

    A clone command goes to the `[clone] remote` host when there is one.
    """
    with trace.span("config"):
        host = remote.clone_host(spec, config)
    if host is not None:
        with trace.span("remote_ssh"):
            return remote.run(host, argv, args.timeout)
    if spec.needs == "none":
        with trace.handler_span():
            return spec.run(args)
    with trace.span("config"):
        cfg = config if config is not None else load_config()
    if spec.needs == "config":
        with trace.handler_span():
            return spec.run(args, cfg)
    data = _execute_network(args, cfg)
    if getattr(args, "start_clone", False) and "background" not in data:
        from telex.clone import background

        data["background"] = background.start(args, data["clone"])
    return data


def _execute_network(args, config) -> dict:
    """Own account resolution, audit context, and one network invocation."""
    with trace.span("config"):
        account = resolve_account(config, args.account)
        args.account = account.alias
        if args.verbose:
            _logger().debug(
                "resolved account=%s command=%s", account.alias, args.command
            )
    token = safety.set_audit_role(getattr(args, "session_role", None))
    try:
        with trace.span("peer_index"):
            indexed = peer_index.try_command(args, account, config=config)
        if indexed is not None:
            return indexed
        if config.archive_mode != "off":
            with trace.span("fast_read"):
                from telex.archive import fast_read

                with fast_read.use_config(config):
                    cached = fast_read.try_command(args, account, config=config)
            if cached is not None:
                return cached
        with trace.span("import_dispatch"):
            from telex import dispatch
        with trace.span("event_loop"):
            if config.archive_mode != "off":
                from telex.archive import fast_read

                with fast_read.use_config(config):
                    network = dispatch.run_network(args, account)
                    return deadline.run(network, args.timeout)
            network = dispatch.run_network(args, account)
            return deadline.run(network, args.timeout)
    finally:
        safety.reset_audit_role(token)


def _emit(args, spec: registry.Command, data) -> None:
    if isinstance(data, remote.Reply):
        output.pass_through(data.stdout, data.stderr)
        return
    if spec.emit == "none":
        return
    if args.json:
        output.emit_json(data)
    else:
        output.emit_readable(data)


def _parse(
    parser: argparse.ArgumentParser, tokens: list[str]
) -> argparse.Namespace | int:
    """Parse argv, or return the exit code of a run that never got a command.

    argparse prints help on stdout and exits 0 for `-h`, and it reaches `-h`
    from any grouped short option: the value `-hi` would otherwise be a silent
    no-op reported as success. Held-back help text reaches stdout only when an
    exact help or version token proves the caller asked for it.
    """
    printed = io.StringIO()
    try:
        with output.redirect_stdout(printed):
            return parser.parse_args(tokens)
    except SystemExit as err:
        if err.code == 0 and HELP_TOKENS.intersection(tokens):
            sys.stdout.write(printed.getvalue())
            return 0
        if err.code == 0:
            with contextlib.suppress(SystemExit):
                parser.error(
                    "a value starting with '-' was read as options; pass the "
                    "flags first and such values after '--'"
                )
        return 1


def _error_json_line(err: TelexError) -> str:
    payload = {
        "error": {
            "code": err.code,
            "message": mask_phones_in_text(str(err)),
            **err.details,
        }
    }
    return output._json_line(payload)


def _valid_shim_fallback(value: str | None) -> str | None:
    if not value or len(value) > 32:
        return None
    if all(
        ch.isascii() and (ch.islower() or ch.isdigit() or ch == "_") for ch in value
    ):
        return value
    return None


def _invocation_routing(
    spec: registry.Command, result_data: dict | remote.Reply | None
) -> tuple[str, str, str | None]:
    transport = invocations.active_transport() or "cold"
    reasons: list[str] = []
    if transport == "cold":
        from telex import env as env_mod, keep as keep_mod

        if shim_fb := _valid_shim_fallback(env_mod.get("TELEX_SHIM_FALLBACK")):
            reasons.append(f"shim:{shim_fb}")
        if keeper_fb := keep_mod.consume_fallback_reason():
            reasons.append(keeper_fb)
    source = "local" if spec.needs != "network" else "live"
    if spec.needs == "network":
        if peer_index.consume_last_hit():
            source = "index"
        fast_read = sys.modules.get("telex.archive.fast_read")
        outcome = fast_read.consume_last_outcome() if fast_read is not None else None
        if outcome is not None:
            if hasattr(outcome, "data"):
                source = "archive"
            elif hasattr(outcome, "reason"):
                reasons.append(f"fast_read:{outcome.reason}")
        elif (
            source == "live"
            and isinstance(result_data, dict)
            and result_data.get("source") in ("archive", "index")
        ):
            source = str(result_data["source"])
    return source, transport, ";".join(reasons) if reasons else None


def _run_command(
    args: argparse.Namespace,
    spec: registry.Command,
    parser: argparse.ArgumentParser,
    *,
    argv: list[str],
    config=None,
    direct_json: bool = False,
    started_ns: int | None = None,
    parse_ns: int = 0,
) -> tuple[int, dict | remote.Reply | None, TelexError | None, str]:
    """Execute one prepared command, logging invocation metadata in finally."""
    with trace.activate(started_ns=started_ns, parse_ns=parse_ns) as rec:
        lifecycle_ctx = (
            rec.span("lifecycle", start_ns=rec.started_ns + rec.parse_ns)
            if rec is not None
            else contextlib.nullcontext()
        )
        lifecycle_ctx.__enter__()
        with trace.span("preflight"):
            _apply_global_defaults(args)
            pace.reset(getattr(args, "max_runtime", None))
            verbose_diagnostics = (
                _enable_verbose_diagnostics()
                if not direct_json and args.verbose
                else []
            )
        started = time.monotonic()
        exit_code = 1
        error_code = None
        error_site = error_type = None
        retry_after = None
        result_data: dict | remote.Reply | None = None
        envelope: TelexError | None = None
        stdout_text = ""
        try:
            term = contextlib.nullcontext() if direct_json else _honest_termination()
            with term:
                with deadline.armed(args.timeout):
                    with trace.span("preflight"):
                        preflight.prepare(parser, args, spec)
                    data = _execute(args, spec, argv, config=config)
                result_data = data
                if not direct_json:
                    with trace.span("emit"):
                        _emit(args, spec, data)
                exit_code = data.exit_code if isinstance(data, remote.Reply) else 0
        except SystemExit:
            error_code = "USAGE"
            exit_code = 1
            if direct_json or args.json:
                envelope = UsageError("invalid arguments")
        except BrokenPipeError as err:
            if direct_json:
                error_code = "RUNTIME"
                error_site, error_type = _error_site(err), type(err).__name__
                exit_code = 1
                envelope = TelexError(str(err) or type(err).__name__)
            else:
                _silence_stdout()
                error_code = "BROKEN_PIPE"
                exit_code = 0
        except PartialFailure as err:
            error_code = err.code
            exit_code = err.exit_code
            retry_after = err.cause.details.get("retry_after")
            with trace.span("emit"):
                if direct_json:
                    stdout_text = output._json_line(err.data)
                else:
                    with _tolerate_hangup():
                        if args.json:
                            output.emit_json(err.data)
                        else:
                            output.emit_error(err, as_json=False)
        except deadline.AlarmFired:
            envelope = CommandTimeoutError("invocation deadline exceeded")
            error_code = envelope.code
            exit_code = envelope.exit_code
        except _TerminationSignal as err:
            error_code = "TERMINATED"
            exit_code = 128 + err.signum
            raise
        except TelexError as err:
            error_code = err.code
            error_site = _error_site(err)
            exit_code = err.exit_code
            retry_after = err.details.get("retry_after")
            envelope = err
        except Exception as err:
            error_code = "RUNTIME"
            error_site, error_type = _error_site(err), type(err).__name__
            exit_code = 1
            if not direct_json and args.verbose:
                import traceback

                sys.stderr.write(mask_phones_in_text(traceback.format_exc()))
            envelope = TelexError(str(err) or type(err).__name__)
        except BaseException as err:
            interrupted = isinstance(err, KeyboardInterrupt)
            error_code = "INTERRUPTED" if interrupted else "UNHANDLED"
            exit_code = 130 if interrupted else 1
            raise
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            if not direct_json and args.verbose:
                _logger().debug(
                    "completed command=%s exit_code=%s duration_ms=%s",
                    args.command,
                    exit_code,
                    duration_ms,
                )
            if not direct_json and envelope is not None:
                with trace.span("emit"):
                    with _tolerate_hangup():
                        output.emit_error(envelope, as_json=args.json)
            with trace.span("journal"):
                stop_reason = (
                    result_data.get("stop_reason")
                    if isinstance(result_data, dict)
                    else None
                )
                source, transport, fallback_reason = _invocation_routing(
                    spec, result_data
                )
                command_name = command_path(parser, args)
                invocations.log_invocation(
                    command=command_name,
                    account=args.account,
                    role=getattr(args, "session_role", None),
                    exit_code=exit_code,
                    error=error_code,
                    error_site=error_site,
                    error_type=error_type,
                    duration_ms=duration_ms,
                    retry_after=retry_after,
                    stop_reason=stop_reason,
                    source=source,
                    transport=transport,
                    fallback_reason=fallback_reason,
                )
            lifecycle_ctx.__exit__(None, None, None)
            if rec is not None:
                trace.emit(
                    rec.snapshot(
                        command=command_name,
                        command_class=trace.command_class_for(
                            command_name,
                            spec.kind,
                            remote_clone=isinstance(result_data, remote.Reply),
                        ),
                        transport=transport,
                        source=source,
                        exit_code=exit_code,
                        account=args.account,
                    )
                )
            if verbose_diagnostics:
                _restore_diagnostics(verbose_diagnostics)
        return exit_code, result_data, envelope, stdout_text


def run_parsed_json(
    args: argparse.Namespace,
    spec: registry.Command,
    parser: argparse.ArgumentParser,
    *,
    argv: list[str],
    config=None,
    raw: bool = False,
) -> dict:
    """Direct `--json` execution for pre-parsed kept reads inside `tg-serve`."""
    err_buf = io.StringIO()
    with output.redirect_stderr(err_buf):
        exit_code, result_data, envelope, stdout_text = _run_command(
            args, spec, parser, argv=argv, config=config, direct_json=True
        )
        if isinstance(result_data, remote.Reply):
            err_buf.write(result_data.stderr)
            return {
                "exit_code": exit_code,
                "stdout": result_data.stdout,
                "stderr": err_buf.getvalue(),
            }
        if envelope is not None:
            line = _error_json_line(envelope)
            stdout_text = line
            err_buf.write(line)
        elif exit_code == 0 and not raw:
            stdout_text = output._json_line(result_data)
    err_text = err_buf.getvalue()
    if raw and exit_code == 0:
        reply: dict = {"exit_code": 0, "data": result_data}
        if err_text:
            reply["stderr"] = err_text
        return reply
    return {"exit_code": exit_code, "stdout": stdout_text, "stderr": err_text}


def main(
    argv: list[str] | None = None, *, parser: argparse.ArgumentParser | None = None
) -> int:
    """Run one invocation. `tg-serve` passes the parser it built once."""
    started_ns = time.perf_counter_ns()
    parser = parser or shared_tree()
    tokens = sys.argv[1:] if argv is None else argv
    parsed = _parse(parser, tokens)
    if isinstance(parsed, int):
        return parsed
    spec = registry.lookup(parsed)
    parse_ns = time.perf_counter_ns() - started_ns
    exit_code, _, _, _ = _run_command(
        parsed,
        spec,
        parser,
        argv=tokens,
        direct_json=False,
        started_ns=started_ns,
        parse_ns=parse_ns,
    )
    return exit_code


def _die_by_signal(signum: int) -> NoReturn:
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    sys.exit(128 + signum)


def entrypoint() -> None:
    try:
        exit_code = main()
    except BrokenPipeError:
        _silence_stdout()
        exit_code = 0
    except _TerminationSignal as err:
        _die_by_signal(err.signum)
    sys.exit(exit_code)
