"""Every `tg` command and what it needs, in one table.

`COMMANDS` maps each leaf of the parser (`"archive sync"`, `"send"`) to a
`Command`. The lifecycle (`cli`), preflight and network dispatch look a
command's properties up here instead of comparing `args.command`, so adding a
command is one entry plus its handler. `tests/test_command_classes.py` fails
the gate when a parser leaf has no entry or an entry has no leaf.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from tgcli import preflight
from tgcli.parser import command_key

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from typing import Literal

    Predicate = Callable[[argparse.Namespace], bool]
    Hook = Callable[[argparse.ArgumentParser, argparse.Namespace], None]


def _lazy_args_hook(module: str, attr: str) -> Hook:
    def _hook(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
        getattr(importlib.import_module(module), attr)(args)

    return _hook


def _always(args: argparse.Namespace) -> bool:
    return True


def _never(args: argparse.Namespace) -> bool:
    return False


class Command:
    """What one command needs from the lifecycle.

    kind: `read` asks Telegram, `local-read` touches neither Telegram nor
      tgcli state, `write` changes Telegram or local state.
    needs: `none` runs `run(args)` before the config is loaded, `config` runs
      `run(args, config)`, `network` awaits `run(tg, args, account)` in one
      session.
    gate: the readonly gate preflight enforces when `gated(args)` holds —
      `telegram` (readonly and TGCLI_NO_SEND), `local` (readonly only), or
      `handler` (enforced by the handler itself).
    deadline: the default `--timeout` (CONTRACT §1); None is no deadline.
    mutation_safe: open a session that never retries a request blind, for
      writes whose resend is not idempotent.
    prepare: argument checks run in preflight, after the gate.
    emit: `data` prints the result document, `none` prints nothing (the
      command owns stdout).
    runs_on: `clone` runs the command on the `[clone] remote` host when the
      config names one, so clone state has a single owner.
    """

    __slots__ = (
        "kind",
        "needs",
        "run",
        "gate",
        "gated",
        "deadline",
        "mutation_safe",
        "prepare",
        "emit",
        "keep_mode",
        "runs_on",
    )

    def __init__(
        self,
        *,
        kind: Literal["read", "local-read", "write"],
        needs: Literal["none", "config", "network"],
        run: Callable,
        gate: Literal["none", "telegram", "local", "handler"] = "none",
        gated: Predicate = _always,
        deadline: float | None | Callable[[argparse.Namespace], float | None] = 60.0,
        mutation_safe: Predicate = _never,
        prepare: Hook | None = None,
        emit: Literal["data", "none"] = "data",
        keep_mode: Literal["none", "kept"] = "none",
        runs_on: Literal["local", "clone"] = "local",
    ) -> None:
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "needs", needs)
        object.__setattr__(self, "run", run)
        object.__setattr__(self, "gate", gate)
        object.__setattr__(self, "gated", gated)
        object.__setattr__(self, "deadline", deadline)
        object.__setattr__(self, "mutation_safe", mutation_safe)
        object.__setattr__(self, "prepare", prepare)
        object.__setattr__(self, "emit", emit)
        object.__setattr__(self, "keep_mode", keep_mode)
        object.__setattr__(self, "runs_on", runs_on)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"Command is immutable: cannot set {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"Command is immutable: cannot delete {name!r}")

    def _key(self) -> tuple[object, ...]:
        return (
            self.kind,
            self.needs,
            self.run,
            self.gate,
            self.gated,
            self.deadline,
            self.mutation_safe,
            self.prepare,
            self.emit,
            self.keep_mode,
            self.runs_on,
        )

    def __eq__(self, other: object) -> bool:
        return (
            self._key() == other._key()
            if isinstance(other, Command)
            else NotImplemented
        )

    def __hash__(self) -> int:
        return hash(self._key())

    def default_timeout(self, args: argparse.Namespace) -> float | None:
        deadline = self.deadline
        if deadline is None or isinstance(deadline, (int, float)):
            return deadline
        return deadline(args)


def _then(*hooks: Hook) -> Hook:
    def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
        for hook in hooks:
            hook(parser, args)

    return run


def _lazy(module: str, name: str) -> Callable:
    def call(*args, **kwargs):
        return getattr(importlib.import_module(module), name)(*args, **kwargs)

    return call


def _handler(name: str) -> Callable:
    return _lazy("tgcli.handlers", name)


def _archive(name: str) -> Callable:
    return _lazy("tgcli.archive.handlers", name)


def _flag(name: str) -> Predicate:
    return lambda args: bool(getattr(args, name, None))


def _login_deadline(args: argparse.Namespace) -> float | None:
    return None if getattr(args, "continue_id", None) else 60.0


def _read(
    run: Callable, *, keep_mode: Literal["none", "kept"] = "kept", **kwargs
) -> Command:
    return Command(kind="read", needs="network", run=run, keep_mode=keep_mode, **kwargs)


def _write(run: Callable, **kwargs) -> Command:
    return Command(kind="write", needs="network", run=run, gate="telegram", **kwargs)


def _archive_write(run: Callable, **kwargs) -> Command:
    return Command(kind="write", needs="network", run=run, gate="local", **kwargs)


def _archive_read(run: Callable, **kwargs) -> Command:
    return Command(kind="local-read", needs="config", run=run, **kwargs)


COMMANDS: dict[str, Command] = {
    "accounts list": Command(
        kind="local-read", needs="config", run=_handler("accounts_list")
    ),
    "accounts show": Command(
        kind="local-read", needs="config", run=_handler("accounts_show")
    ),
    "accounts remove": Command(
        kind="write",
        needs="config",
        run=_handler("accounts_remove"),
        gate="handler",
        gated=_flag("confirm"),
    ),
    "accounts login": Command(
        kind="write",
        needs="config",
        run=_handler("accounts_login"),
        gate="local",
        deadline=_login_deadline,
        prepare=preflight.prepare_login,
    ),
    "archive list": _archive_read(_archive("list_scope")),
    "archive read": _archive_read(
        _archive("read"),
        prepare=_then(
            preflight.bounds("since", "until", "around_date"),
            _lazy_args_hook("tgcli.archive.preflight", "prepare_read"),
        ),
    ),
    "archive search": _archive_read(
        _archive("search"),
        prepare=_then(
            preflight.bounds("since", "until"),
            _lazy_args_hook("tgcli.archive.preflight", "prepare_search"),
        ),
    ),
    "archive status": _archive_read(_archive("status")),
    "archive transcribe": Command(
        kind="write",
        needs="config",
        run=_archive("transcribe"),
        gate="local",
        deadline=None,
        prepare=_lazy_args_hook("tgcli.archive.preflight", "prepare_transcribe"),
    ),
    "archive prune-media": Command(
        kind="write",
        needs="config",
        run=_archive("prune_media"),
        gate="local",
        gated=lambda a: not getattr(a, "dry_run", False),
        deadline=None,
        prepare=_lazy_args_hook("tgcli.archive.preflight", "prepare_prune_media"),
    ),
    "archive init": _archive_write(_archive("init")),
    "archive add": _archive_write(_archive("add")),
    "archive remove": _archive_write(_archive("remove")),
    "archive backfill": _archive_write(
        _archive("backfill"),
        deadline=None,
        prepare=_lazy_args_hook("tgcli.archive.preflight", "apply_backfill"),
    ),
    "archive sync": _archive_write(
        _archive("sync"),
        deadline=None,
        prepare=_lazy_args_hook("tgcli.archive.preflight", "apply_sync"),
    ),
    "clone status": Command(
        kind="local-read",
        needs="none",
        run=_handler("clone_status"),
        runs_on="clone",
    ),
    "clone init": _write(
        _handler("clone_init"),
        deadline=None,
        mutation_safe=_always,
        runs_on="clone",
    ),
    "clone sync": _write(
        _handler("clone_sync"),
        deadline=None,
        mutation_safe=_always,
        prepare=preflight.limit("clone sync"),
        runs_on="clone",
    ),
    "clone verify": Command(
        kind="read",
        needs="network",
        run=_handler("clone_verify"),
        deadline=None,
        prepare=preflight.limit("clone verify"),
        runs_on="clone",
    ),
    "doctor": Command(kind="local-read", needs="config", run=_handler("doctor")),
    "status": Command(kind="local-read", needs="config", run=_handler("status")),
    "events tail": Command(
        kind="local-read",
        needs="none",
        run=_lazy("tgcli.commands.events", "tail"),
        deadline=None,
    ),
    "events webhook": Command(
        kind="write",
        needs="none",
        run=_lazy("tgcli.commands.events", "webhook"),
        gate="telegram",
        deadline=None,
    ),
    "events dlq": Command(
        kind="write",
        needs="none",
        run=_lazy("tgcli.commands.events", "dlq"),
        gate="telegram",
        gated=_flag("replay"),
    ),
    "events channel": Command(
        kind="local-read",
        needs="none",
        run=_lazy("tgcli.commands.events", "channel"),
        deadline=None,
        emit="none",
    ),
    "setup": Command(
        kind="write",
        needs="none",
        run=_handler("setup"),
        gate="local",
        deadline=900.0,
    ),
    "dialogs": _read(
        _handler("dialogs"), prepare=preflight.limit("dialogs", allow_zero=True)
    ),
    "inbox": _read(_handler("inbox"), prepare=preflight.prepare_inbox),
    "info": _read(_handler("info")),
    "message": _read(_handler("message")),
    "read": _read(
        _handler("read"),
        prepare=_then(
            preflight.bounds("since", "until"),
            preflight.limit("read"),
            preflight.prepare_read,
        ),
    ),
    "resolve": _read(_handler("resolve")),
    "search": _read(_handler("search"), prepare=preflight.prepare_search),
    "media manifest": _read(
        _handler("media_manifest"),
        deadline=None,
        prepare=_then(preflight.bounds("since"), preflight.limit("media manifest")),
    ),
    "media download": _read(
        _handler("media_download"),
        keep_mode="none",
        deadline=None,
        prepare=preflight.bounds("since"),
    ),
    "send": _write(_handler("send"), prepare=preflight.prepare_send),
    "edit": _write(_handler("edit")),
    "delete": _write(_handler("delete")),
    "forward": _write(_handler("forward")),
    "chat join": _write(_handler("chat_join"), mutation_safe=_always),
    "chat leave": _write(_handler("chat_leave"), mutation_safe=_always),
    "chat create": _write(
        _handler("chat_create"),
        mutation_safe=_always,
        prepare=preflight.prepare_chat_create,
    ),
    "chat edit": _write(
        _handler("chat_edit"),
        mutation_safe=_always,
        prepare=preflight.prepare_chat_edit,
    ),
    "invite list": _read(
        _handler("invite_list"),
        keep_mode="none",
        prepare=preflight.limit("invite list"),
    ),
    "invite create": _write(
        _handler("invite_create"),
        mutation_safe=_always,
        prepare=preflight.prepare_invite_create,
    ),
    "invite revoke": _write(_handler("invite_revoke"), mutation_safe=_always),
    "members list": _read(
        _handler("members_list"),
        keep_mode="none",
        prepare=preflight.limit("members list"),
    ),
    "members add": _write(
        _handler("members_add"),
        mutation_safe=_always,
        prepare=preflight.prepare_members_add,
    ),
    "members ban": _write(
        _handler("members_ban"),
        mutation_safe=_always,
        prepare=preflight.bounds("until"),
    ),
    "members unban": _write(_handler("members_unban"), mutation_safe=_always),
    "members admin-set": _write(
        _handler("members_admin_set"),
        mutation_safe=_always,
        prepare=preflight.prepare_members_admin_set,
    ),
    "members admin-revoke": _write(
        _handler("members_admin_revoke"), mutation_safe=_always
    ),
    "members requests": _read(
        _handler("members_requests"),
        keep_mode="none",
        prepare=preflight.limit("members requests"),
    ),
    "members approve": _write(_handler("members_approve"), mutation_safe=_always),
    "members reject": _write(_handler("members_reject"), mutation_safe=_always),
    "dialog mark-read": _write(_handler("dialog_mark_read")),
    "dialog mark-unread": _write(_handler("dialog_mark_unread")),
    "dialog mute": _write(
        _handler("dialog_mute"), prepare=preflight.prepare_dialog_mute
    ),
    "dialog pin": _write(_handler("dialog_pin")),
    "dialog archive": _write(_handler("dialog_archive")),
    "react": _write(_handler("react"), prepare=preflight.prepare_react),
    "pin": _write(_handler("pin")),
    "vote": _write(_handler("vote"), mutation_safe=_always),
    "bot click": _write(
        _handler("bot_click"),
        mutation_safe=_always,
        prepare=preflight.prepare_bot_click,
    ),
    "profile set": _write(
        _handler("profile_set"),
        mutation_safe=_always,
        prepare=preflight.prepare_profile_set,
    ),
}


def lookup(args: argparse.Namespace) -> Command:
    key = command_key(args)
    if key == "send" and getattr(args, "dry_run", False):
        return _read(_handler("send"), keep_mode="none", prepare=preflight.prepare_send)
    try:
        return COMMANDS[key]
    except KeyError:
        raise AssertionError(f"unregistered command: {key}") from None
