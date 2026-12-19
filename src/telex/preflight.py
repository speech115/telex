"""Everything that must hold before a session is opened.

`prepare` normalizes and validates a parsed namespace in place: time bounds,
the readonly gate, and each command's own argument checks.
It either returns cleanly or fails closed — `parser.error` (SystemExit) for
grammar-level mistakes, `TelexError` for policy ones. No network, no config.

Which gate and which checks apply is declared per command in
`telex.registry`; the hooks it names live here.
"""

from __future__ import annotations

import argparse
import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from telex import safety
from telex.config import validate_role_name
from telex.errors import PolicyError

if TYPE_CHECKING:
    from telex.registry import Command

Hook = Callable[[argparse.ArgumentParser, argparse.Namespace], None]


def prepare(parser: argparse.ArgumentParser, args, spec: Command) -> None:
    _prepare_session_role(args)
    _prepare_max_runtime(args)
    _enforce_gate(args, spec)
    if spec.prepare is not None:
        spec.prepare(parser, args)
    _prepare_resume_on_flood(args)


def _prepare_resume_on_flood(args) -> None:
    if getattr(args, "resume_on_flood", False) and (
        getattr(args, "all", False) or getattr(args, "limit", None) is not None
    ):
        raise PolicyError("--resume-on-flood requires one source without --limit")


def _enforce_gate(args, spec: Command) -> None:
    """The readonly gate a command declares."""
    if not spec.gated(args):
        return
    if spec.gate == "telegram":
        safety.enforce_mutation_allowed(args.readonly)
    elif spec.gate == "local":
        safety.enforce_local_mutation_allowed(args.readonly)


def _prepare_max_runtime(args) -> None:
    """--max-runtime is a wall-clock cap: non-positive values are misuse."""
    cap = getattr(args, "max_runtime", None)
    if cap is not None and (not math.isfinite(cap) or cap <= 0):
        raise PolicyError("--max-runtime must be a positive finite number of seconds")
    timeout = getattr(args, "timeout", None)
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise PolicyError("--timeout must be a positive finite number of seconds")


def prepare_send(parser: argparse.ArgumentParser, args) -> None:
    files = getattr(args, "file", None)
    poll = getattr(args, "poll", None)
    if args.text is None and not files and poll is None:
        parser.error("send requires TEXT, --file PATH, or --poll QUESTION")
    if getattr(args, "schedule", None) is not None:
        bounds("schedule")(parser, args)
        if args.schedule is not None and args.schedule <= datetime.now(UTC):
            raise PolicyError("send --schedule must be in the future")
    if getattr(args, "comments_of", None) is not None:
        if getattr(args, "topic", None) is not None:
            parser.error("send cannot combine --comments-of with --topic")
        if getattr(args, "reply_to", None) is not None:
            parser.error("send cannot combine --comments-of with --reply-to")
    if poll is not None:
        if not isinstance(poll, str) or not poll.strip():
            raise PolicyError("send --poll question must be non-empty")
        raw_options = getattr(args, "poll_options", None) or []
        options = [item.strip() for item in raw_options]
        if len(options) < 2 or len(options) > 10:
            parser.error("send --poll requires between 2 and 10 --option values")
        if any(not item for item in options):
            raise PolicyError("send --option values must be non-empty")
        if len({item.casefold() for item in options}) != len(options):
            raise PolicyError("send --option values must be unique")
        args.poll_options = options
        if getattr(args, "poll_quiz", False) and getattr(args, "poll_multiple", False):
            parser.error("send --poll cannot combine --quiz with --multiple")
        correct = getattr(args, "poll_correct", None)
        if correct is not None:
            if not getattr(args, "poll_quiz", False):
                parser.error("send --correct requires --quiz")
            if correct < 0 or correct >= len(options):
                raise PolicyError(
                    f"send --correct must be between 0 and {len(options) - 1}"
                )
        elif getattr(args, "poll_quiz", False):
            parser.error("send --quiz requires --correct INDEX")
    elif (
        getattr(args, "poll_options", None)
        or getattr(args, "poll_multiple", False)
        or getattr(args, "poll_quiz", False)
        or getattr(args, "poll_correct", None) is not None
        or getattr(args, "poll_public", False)
    ):
        parser.error("poll flags require --poll QUESTION")


def prepare_read(parser: argparse.ArgumentParser, args) -> None:
    if getattr(args, "topic", None) is not None and (
        getattr(args, "comments_of", None) is not None
    ):
        parser.error("read cannot combine --topic with --comments-of")


def _prepare_session_role(args) -> None:
    role = getattr(args, "session_role", None)
    if role is None:
        return
    validate_role_name(role)


def _parse_when(
    parser: argparse.ArgumentParser, value: str | datetime | None, flag: str
) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            parser.error(f"{flag} expects an ISO 8601 date or datetime")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def prepare_search(parser: argparse.ArgumentParser, args) -> None:
    if args.all:
        if args.query is not None or args.chat is None:
            parser.error("search --all takes exactly one QUERY")
        if args.from_user is not None or args.since is not None:
            parser.error("search --all only supports QUERY and --limit")
        args.query, args.chat = args.chat, None
    elif args.chat is None or args.query is None:
        parser.error("search requires CHAT QUERY (or --all QUERY)")
    limit("search", allow_zero=True)(parser, args)
    bounds("since")(parser, args)


def prepare_inbox(parser: argparse.ArgumentParser, args) -> None:
    if args.max_dialogs is not None and args.max_dialogs < 0:
        raise PolicyError("inbox --max-dialogs must not be negative")
    if args.per_dialog_limit is not None and args.per_dialog_limit < 0:
        raise PolicyError("inbox --per-dialog-limit must not be negative")
    bounds("since")(parser, args)


def limit(command: str, *, allow_zero: bool = False) -> Hook:
    """A hook that refuses a non-positive --limit; no --limit (None) passes.

    `allow_zero` is for reads whose `more` answers "is there anything" at 0.
    """

    def check(parser: argparse.ArgumentParser, args) -> None:
        if args.limit is not None and args.limit < (0 if allow_zero else 1):
            rule = "not be negative" if allow_zero else "be positive"
            raise PolicyError(f"{command} --limit must {rule}")

    return check


_BOUND_FLAGS = {
    "since": "--since",
    "until": "--until",
    "around_date": "--around-date",
    "expire": "--expire",
    "schedule": "--schedule",
}


def bounds(*names: str) -> Hook:
    """A hook that parses the named time-bound flags to datetimes."""

    def parse(parser: argparse.ArgumentParser, args) -> None:
        for name in names:
            setattr(
                args,
                name,
                _parse_when(parser, getattr(args, name, None), _BOUND_FLAGS[name]),
            )

    return parse


def prepare_login(parser: argparse.ArgumentParser, args) -> None:
    """Validate login flag combinations (the local gate runs first).

    TELEX_NO_SEND deliberately does not apply.
    """
    continue_id = getattr(args, "continue_id", None)
    if continue_id:
        if args.alias is not None:
            raise PolicyError("accounts login --continue takes no ALIAS")
        for flag, value in (
            ("--phone", getattr(args, "phone", None)),
            ("--api-id", getattr(args, "api_id", None)),
            ("--api-hash", getattr(args, "api_hash", None)),
        ):
            if value is not None:
                raise PolicyError(f"accounts login --continue rejects {flag}")
        if getattr(args, "force", False):
            raise PolicyError("accounts login --continue rejects --force")
        if getattr(args, "login_role", None) is not None:
            raise PolicyError("accounts login --continue rejects --role")
        return
    if args.alias is None:
        raise PolicyError("accounts login requires ALIAS (or --continue LOGIN_ID)")
    if getattr(args, "code", None) is not None:
        raise PolicyError("accounts login rejects --code without --continue")
    if getattr(args, "password_stdin", False):
        raise PolicyError("accounts login rejects --password-stdin without --continue")
    phone = getattr(args, "phone", None)
    if not isinstance(phone, str) or not phone.strip():
        if phone is not None:
            raise PolicyError("accounts login --phone must be non-empty")
        raise PolicyError("accounts login requires --phone PHONE")
    args.phone = phone.strip()
    api_id = getattr(args, "api_id", None)
    api_hash = getattr(args, "api_hash", None)
    if (api_id is None) ^ (api_hash is None):
        raise PolicyError("--api-id and --api-hash are required together")
    login_role = getattr(args, "login_role", None)
    if login_role is not None:
        validate_role_name(login_role)


def prepare_chat_create(parser: argparse.ArgumentParser, args) -> None:
    if not isinstance(args.title, str) or not args.title.strip():
        raise PolicyError("chat create requires a non-empty TITLE")
    args.title = args.title.strip()
    if args.kind == "group" and not getattr(args, "users", None):
        parser.error("chat create --kind group requires at least one --user")


def prepare_chat_edit(parser: argparse.ArgumentParser, args) -> None:
    if args.title is None and args.about is None and args.photo is None:
        parser.error("chat edit requires at least one of --title, --about, or --photo")
    if args.title is not None and not args.title.strip():
        raise PolicyError("chat edit --title must be non-empty")


def prepare_invite_create(parser: argparse.ArgumentParser, args) -> None:
    bounds("expire")(parser, args)
    usage_limit = getattr(args, "usage_limit", None)
    if usage_limit is not None and usage_limit < 1:
        raise PolicyError("invite create --usage-limit must be positive")
    if usage_limit is not None and getattr(args, "request_needed", False):
        raise PolicyError(
            "invite create cannot combine --usage-limit with --request-needed"
        )


_ADMIN_FLAG_DESTS = (
    "change_info",
    "post_messages",
    "edit_messages",
    "delete_messages",
    "ban_users",
    "invite_users",
    "pin_messages",
    "add_admins",
    "anonymous",
    "manage_call",
    "manage_topics",
)


def prepare_members_add(parser: argparse.ArgumentParser, args) -> None:
    fwd_limit = getattr(args, "fwd_limit", 0)
    if fwd_limit is not None and (fwd_limit < 0 or fwd_limit > 2_147_483_647):
        raise PolicyError("members add --fwd-limit must be between 0 and 2147483647")


def prepare_members_admin_set(parser: argparse.ArgumentParser, args) -> None:
    has_flag = any(bool(getattr(args, dest, False)) for dest in _ADMIN_FLAG_DESTS)
    if getattr(args, "preset", None) is None and not has_flag:
        parser.error(
            "members admin-set requires --preset (mod|full) or at least one right flag"
        )


def prepare_dialog_mute(parser: argparse.ArgumentParser, args) -> None:
    until = getattr(args, "until", None)
    forever = bool(getattr(args, "forever", False))
    unmute = bool(getattr(args, "unmute", False))
    if sum(bool(x) for x in (until is not None, forever, unmute)) > 1:
        parser.error(
            "dialog mute accepts at most one of --until, --forever, or --unmute"
        )
    if until is not None:
        bounds("until")(parser, args)


def prepare_react(parser: argparse.ArgumentParser, args) -> None:
    clear = bool(getattr(args, "clear", False))
    emoji = getattr(args, "emoji", None)
    if clear and emoji is not None:
        parser.error("react cannot combine EMOJI with --clear")
    if not clear and not emoji:
        parser.error("react requires EMOJI or --clear")


def prepare_bot_click(parser: argparse.ArgumentParser, args) -> None:
    selected = sum(
        x is not None for x in (args.button, args.index, args.data, args.data_hex)
    )
    if selected != 1:
        parser.error(
            "bot click requires exactly one of --button, --index, --data, or --data-hex"
        )
    if args.index is not None and args.index < 0:
        raise PolicyError("bot click --index must not be negative")


def prepare_profile_set(parser: argparse.ArgumentParser, args) -> None:
    clear_username = bool(getattr(args, "clear_username", False))
    username = getattr(args, "username", None)
    if clear_username and username is not None:
        parser.error("profile set cannot combine --username with --clear-username")
    if username is not None and not username.strip().lstrip("@"):
        raise PolicyError(
            "profile set --username must be non-empty; pass --clear-username to remove"
        )
    if not clear_username and all(
        getattr(args, field, None) is None
        for field in ("first_name", "last_name", "bio", "username", "photo")
    ):
        parser.error(
            "profile set requires at least one of --first-name, --last-name, "
            "--bio, --username, --clear-username, or --photo"
        )
