"""The tg argparse grammar: subparser tree only, no behaviour.

Kept apart from cli.py so the command surface can be read and changed without
touching process lifecycle, and from preflight.py so grammar-level shape checks
stay distinct from safety gates.
"""

from __future__ import annotations

import argparse
import functools

from tgcli import __version__
from tgcli.archive import arguments as archive_arguments
from tgcli.formatting import FORMATS, mask_phones_in_text
from tgcli.media_kinds import MEDIA_KINDS


class _Parser(argparse.ArgumentParser):
    """Every parser in the tree: flags must be spelled in full.

    argparse otherwise accepts any unique long-option prefix, so `--c` reaches
    `--confirm` and `--w` reaches `--write` — the gates that exist precisely
    because a mutation has to be typed deliberately. `add_subparsers` defaults
    `parser_class` to `type(self)`, so every subparser inherits this.

    Parse errors quote the caller's argv, and argparse writes them to stderr
    itself, past `output.emit_error`; they are masked here so a phone typed as
    an argument stays masked too (the CLI contract).
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        super().error(mask_phones_in_text(message))


def _global_flags() -> _Parser:
    global_flags = _Parser(add_help=False, argument_default=argparse.SUPPRESS)
    global_flags.add_argument("--account", help="account alias from config")
    global_flags.add_argument(
        "--session-role",
        dest="session_role",
        metavar="NAME",
        help="named session role beside the primary",
    )
    global_flags.add_argument("--json", action="store_true", help="JSON to stdout")
    global_flags.add_argument("--readonly", action="store_true")
    global_flags.add_argument("--timeout", type=float)
    global_flags.add_argument(
        "--max-runtime",
        type=float,
        dest="max_runtime",
        metavar="SECONDS",
        help="wall-clock cap for long runs: exhausting it is a normal stop, "
        "exit 0 with a resume pointer",
    )
    global_flags.add_argument("-v", "--verbose", action="store_true")
    return global_flags


def _dialog_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--unanswered-only", action="store_true")
    parser.add_argument("--kind", choices=["user", "group", "channel"])
    parser.add_argument(
        "--exclude-kind",
        dest="exclude_kinds",
        action="append",
        choices=["user", "group", "channel"],
        help="exclude dialog kind (repeatable)",
    )


def build_parser() -> argparse.ArgumentParser:
    global_flags = _global_flags()
    parser = _Parser(
        prog="tg", description="Stateless Telegram CLI", parents=[global_flags]
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_accounts = sub.add_parser(
        "accounts", help="Manage accounts", parents=[global_flags]
    )
    accounts_sub = p_accounts.add_subparsers(dest="subcommand", required=True)
    accounts_sub.add_parser(
        "list", help="List configured accounts", parents=[global_flags]
    )
    p_show = accounts_sub.add_parser(
        "show",
        help="Show offline account and session status",
        parents=[global_flags],
    )
    p_show.add_argument("alias", metavar="ALIAS")
    p_remove = accounts_sub.add_parser(
        "remove",
        help="Remove a configured account",
        parents=[global_flags],
    )
    p_remove.add_argument("alias", metavar="ALIAS")
    p_remove.add_argument(
        "--confirm",
        action="store_true",
        help="actually remove; without this, refuse",
    )
    p_remove.add_argument(
        "--keep-session",
        action="store_true",
        help="leave the session file and .bak in place",
    )
    p_remove.add_argument(
        "--role",
        dest="remove_role",
        metavar="NAME",
        help="remove one named session role without touching config or primary",
    )
    p_login = accounts_sub.add_parser(
        "login",
        help="Authorize a session by phone + confirmation code",
        parents=[global_flags],
    )
    p_login.add_argument("alias", nargs="?", metavar="ALIAS")
    p_login.add_argument(
        "--continue",
        dest="continue_id",
        metavar="LOGIN_ID",
        help="resume a pending login attempt",
    )
    p_login.add_argument("--phone", help="phone number for authorization")
    p_login.add_argument("--api-id", dest="api_id", type=int)
    p_login.add_argument("--api-hash", dest="api_hash")
    p_login.add_argument(
        "--force",
        action="store_true",
        help="replace a still-authorized session",
    )
    p_login.add_argument(
        "--code",
        help="confirmation code, or - to read one line from stdin",
    )
    p_login.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the cloud password from stdin (never argv)",
    )
    p_login.add_argument(
        "--role",
        dest="login_role",
        metavar="NAME",
        help="authorize a named session role beside the primary",
    )

    p_setup = sub.add_parser(
        "setup",
        help="Log in to Telegram through a page in the browser",
        parents=[global_flags],
    )
    p_setup.add_argument(
        "alias",
        nargs="?",
        metavar="ALIAS",
        help="account alias (default: --account, the config default, or main)",
    )
    p_setup.add_argument(
        "--no-browser",
        dest="no_browser",
        action="store_true",
        help="print the page's link without opening a browser",
    )

    p_dialogs = sub.add_parser("dialogs", help="List dialogs", parents=[global_flags])
    p_dialogs.add_argument("--limit", type=int, default=50)
    p_dialogs.add_argument("--unread-only", action="store_true")
    _dialog_filters(p_dialogs)
    p_dialogs.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local archive cache and fetch directly from Telegram",
    )

    p_contacts = sub.add_parser(
        "contacts",
        help="Search cached contacts and dialogs with --live fallback",
        parents=[global_flags],
    )
    p_contacts.add_argument("query", nargs="?", help="name, @username, or exact phone")
    p_contacts.add_argument("--limit", type=int, default=50)
    p_contacts.add_argument(
        "--dialogs",
        action="store_true",
        help="include non-contact dialogs (groups, channels, recent DMs)",
    )
    p_contacts.add_argument(
        "--live",
        action="store_true",
        help="refresh contacts directly from Telegram, bypassing local index TTL",
    )

    p_inbox = sub.add_parser(
        "inbox",
        help="Read recent messages across matching dialogs",
        parents=[global_flags],
    )
    p_inbox.add_argument(
        "--unread-only",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="only include dialogs with unread messages or mentions (default: true)",
    )
    _dialog_filters(p_inbox)
    p_inbox.add_argument("--since", help="ISO date/datetime lower bound")
    p_inbox.add_argument(
        "--max-dialogs",
        type=int,
        default=10,
        help="maximum matched dialogs to read (capped at 25)",
    )
    p_inbox.add_argument(
        "--per-dialog-limit",
        type=int,
        default=10,
        help="maximum messages per dialog (capped at 30)",
    )

    sub.add_parser(
        "status",
        help="Offline overview of all accounts, daemons, archives, and clones",
        parents=[global_flags],
    )

    p_doctor = sub.add_parser(
        "doctor", help="Check environment and session health", parents=[global_flags]
    )
    p_doctor.add_argument(
        "--connect",
        action="store_true",
        help="also probe Telegram authorization (live)",
    )

    archive_arguments.add_to(sub, global_flags)

    p_read = sub.add_parser(
        "read", help="Read recent messages from a dialog", parents=[global_flags]
    )
    p_read.add_argument("chat", help="@username, t.me link, or dialog id")
    p_read.add_argument("--limit", type=int, default=20)
    p_read.add_argument(
        "--before-id", type=int, help="only messages older than this id"
    )
    p_read.add_argument("--after-id", type=int, help="only messages newer than this id")
    p_read.add_argument("--since", help="ISO date/datetime lower bound")
    p_read.add_argument("--until", help="ISO date/datetime upper bound")
    p_read.add_argument("--topic", type=int, help="forum topic id")
    p_read.add_argument(
        "--comments-of",
        type=int,
        dest="comments_of",
        help="channel post message id whose comments to read",
    )
    p_read.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local archive and fetch directly from Telegram",
    )

    p_search = sub.add_parser(
        "search", help="Search messages in a dialog", parents=[global_flags]
    )
    p_search.add_argument("chat", nargs="?", help="@username, t.me link, or dialog id")
    p_search.add_argument("query", nargs="?")
    p_search.add_argument("--all", action="store_true")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--from", dest="from_user")
    p_search.add_argument("--since", help="ISO date/datetime lower bound")
    p_search.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local archive and search directly in Telegram",
    )

    p_message = sub.add_parser(
        "message", help="Read one message by id", parents=[global_flags]
    )
    p_message.add_argument("chat", help="@username, t.me link, or dialog id")
    p_message.add_argument("message_id", type=int)
    p_message.add_argument("--context", type=int, default=0)
    p_message.add_argument(
        "--read-by",
        action="store_true",
        help="fetch exact read timestamp (outgoing DM) or readers list (group)",
    )

    p_info = sub.add_parser("info", help="Show dialog metadata", parents=[global_flags])
    p_info.add_argument("chat", help="@username, t.me link, or dialog id")
    p_info.add_argument("--full", action="store_true")
    p_info.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local peer index and fetch directly from Telegram",
    )

    p_resolve = sub.add_parser(
        "resolve",
        help="Resolve a phone, @username, link, or id to a peer",
        parents=[global_flags],
    )
    p_resolve.add_argument("ref", help="+phone, @username, t.me link, or dialog id")
    p_resolve.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local peer index and resolve directly on Telegram",
    )

    p_media = sub.add_parser(
        "media", help="Inspect or download message media", parents=[global_flags]
    )
    media_sub = p_media.add_subparsers(dest="media_command", required=True)
    p_download = media_sub.add_parser("download", parents=[global_flags])
    p_download.add_argument("source", help="t.me link or chat reference")
    p_download.add_argument("message_id", nargs="?", type=int)
    p_download.add_argument(
        "--output", help="final output path or bulk output directory"
    )
    p_download.add_argument(
        "--parallel",
        type=int,
        default=4,
        help="chunk requests in flight for one large file (default 4)",
    )
    p_download.add_argument(
        "--message-ids",
        dest="message_ids",
        help="comma-separated message ids for bulk download (max 100)",
    )
    p_download.add_argument(
        "--type",
        dest="media_type",
        choices=list(MEDIA_KINDS),
        help="bulk: keep only this media kind",
    )
    p_download.add_argument(
        "--since", help="bulk: ISO 8601 lower bound on message date"
    )
    p_download.add_argument(
        "--limit",
        type=int,
        dest="download_limit",
        help="bulk filter mode max items (default 100, max 100)",
    )
    p_download.add_argument(
        "--codec",
        choices=("h264", "h265", "hevc", "av1"),
        help="story video: pick this encoding from document/alt_documents",
    )
    p_download.add_argument(
        "--album",
        action="store_true",
        help="download every media message in the target message's album",
    )
    p_manifest = media_sub.add_parser(
        "manifest",
        help="List media in a chat without downloading",
        parents=[global_flags],
    )
    p_manifest.add_argument("source", help="@username, t.me link, or dialog id")
    p_manifest.add_argument(
        "--type",
        dest="media_type",
        choices=list(MEDIA_KINDS),
        help="keep only this media kind",
    )
    p_manifest.add_argument("--since", help="ISO 8601 lower bound on message date")
    p_manifest.add_argument("--limit", type=int, default=100)

    p_send = sub.add_parser(
        "send", help="Send a message or file", parents=[global_flags]
    )
    p_send.add_argument("chat", help="@username, t.me link, or dialog id")
    p_send.add_argument("text", nargs="?", help="message text")
    p_send.add_argument(
        "--format",
        choices=FORMATS,
        default=None,
        dest="format",
        help=(
            "rich-text format of TEXT/caption, default md "
            "(html supports quote/spoiler/custom emoji)"
        ),
    )
    p_send.add_argument("--reply-to", type=int, dest="reply_to")
    p_send.add_argument(
        "--file",
        action="append",
        help="file path to send (repeatable for albums, max 10)",
    )
    p_send.add_argument("--caption")
    p_send.add_argument("--topic", type=int)
    p_send.add_argument("--silent", action="store_true")
    p_send.add_argument(
        "--schedule", help="ISO 8601 datetime to schedule message delivery"
    )
    p_send.add_argument(
        "--comments-of",
        type=int,
        dest="comments_of",
        help="post a comment under this channel message id",
    )
    p_send.add_argument("--poll", help="send a poll with this question")
    p_send.add_argument(
        "--option",
        dest="poll_options",
        action="append",
        help="poll answer option (repeatable, 2..10 options)",
    )
    p_send.add_argument(
        "--multiple",
        dest="poll_multiple",
        action="store_true",
        help="allow multiple poll choices",
    )
    p_send.add_argument(
        "--quiz", dest="poll_quiz", action="store_true", help="quiz-mode poll"
    )
    p_send.add_argument(
        "--correct",
        dest="poll_correct",
        type=int,
        help="0-based index of correct quiz option",
    )
    p_send.add_argument(
        "--public",
        dest="poll_public",
        action="store_true",
        help="show non-anonymous poll voters",
    )

    p_edit = sub.add_parser("edit", help="Edit a message", parents=[global_flags])
    p_edit.add_argument("chat")
    p_edit.add_argument("message_id", type=int)
    p_edit.add_argument("text")
    p_edit.add_argument(
        "--format",
        choices=FORMATS,
        default=None,
        dest="format",
        help=(
            "rich-text format of TEXT, default plain "
            "(html supports quote/spoiler/custom emoji)"
        ),
    )

    p_delete = sub.add_parser("delete", help="Delete a message", parents=[global_flags])
    p_delete.add_argument("chat")
    p_delete.add_argument("message_id", type=int)

    p_forward = sub.add_parser(
        "forward",
        help="Forward a message to another chat",
        parents=[global_flags],
    )
    p_forward.add_argument("from_chat", help="source chat")
    p_forward.add_argument("message_id", type=int, help="id of the message to forward")
    p_forward.add_argument("chat", help="destination chat")
    p_forward.add_argument(
        "--copy",
        action="store_true",
        help='send as a new message, without the "Forwarded from" header',
    )
    p_forward.add_argument("--silent", action="store_true")

    p_clone = sub.add_parser(
        "clone", help="Copy a supported chat", parents=[global_flags]
    )
    clone_sub = p_clone.add_subparsers(dest="clone_command", required=True)
    p_clone_status = clone_sub.add_parser("status", parents=[global_flags])
    p_clone_status.add_argument(
        "source", nargs="?", help="filter to one source (id or title substring)"
    )
    p_clone_init = clone_sub.add_parser("init", parents=[global_flags])
    p_clone_init.add_argument(
        "--start",
        dest="start_clone",
        action="store_true",
        help="copy posts first in the background, then verify",
    )
    p_clone_init.add_argument("source", help="source channel, supergroup, or dialog")
    p_clone_init.add_argument(
        "--replace",
        action="store_true",
        help="supersede an incompatible or stale clone: archive its state and "
        "start a fresh destination pair",
    )
    p_clone_init.add_argument(
        "--no-comments",
        action="store_true",
        help="create a posts-only clone without a discussion-group peer",
    )
    p_clone_sync = clone_sub.add_parser("sync", parents=[global_flags])
    clone_sync_what = p_clone_sync.add_mutually_exclusive_group(required=True)
    clone_sync_what.add_argument(
        "source", nargs="?", help="source channel, supergroup, or dialog"
    )
    clone_sync_what.add_argument(
        "--all",
        action="store_true",
        help="sync every clone of this account in one run",
    )
    resume = p_clone_sync.add_mutually_exclusive_group()
    resume.add_argument("--limit", type=int)
    resume.add_argument(
        "--resume-on-flood",
        action="store_true",
        help="release session and resume one clone after FloodWait (without --limit)",
    )
    p_clone_sync.add_argument(
        "--posts-first",
        action="store_true",
        help="copy posts before discussion history, preserving reply dependencies",
    )
    p_clone_sync.add_argument(
        "--pins",
        action="store_true",
        help="mirror missing message, discussion and forum topic pins (may be slow)",
    )
    p_clone_sync.add_argument(
        "--mirror-deletes",
        action="store_true",
        help="delete destination copies when source messages are deleted "
        "(default keeps deleted messages as an archive)",
    )
    p_clone_verify = clone_sub.add_parser("verify", parents=[global_flags])
    p_clone_verify.add_argument(
        "--incremental",
        action="store_true",
        help="reuse verified unchanged pairs when safe",
    )
    media_mode = p_clone_verify.add_mutually_exclusive_group()
    media_mode.add_argument(
        "--fast-media",
        action="store_true",
        help="compare shared objects, server hashes, then download when needed",
    )
    media_mode.add_argument(
        "--hash-media",
        action="store_true",
        help="download both sides and compare SHA-256 of mapped media",
    )
    p_clone_verify.add_argument("source", help="source channel, supergroup, or dialog")
    p_clone_verify.add_argument(
        "--limit",
        type=int,
        help="verify only the most recent N messages per leg",
    )

    p_events = sub.add_parser(
        "events",
        help="Read, forward, and stream real-time Telegram events from the daemon",
        parents=[global_flags],
    )
    events_sub = p_events.add_subparsers(dest="events_command", required=True)

    def _add_event_filters(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--name",
            dest="names",
            action="append",
            default=[],
            help="event name filter (repeatable), e.g. telegram.message_new",
        )
        subparser.add_argument(
            "--kind",
            dest="kinds",
            action="append",
            default=[],
            choices=["user", "group", "channel", "unknown"],
            help="chat kind filter (repeatable)",
        )
        subparser.add_argument(
            "--peer",
            dest="peers",
            action="append",
            type=int,
            default=[],
            help="marked peer id filter (repeatable)",
        )
        subparser.add_argument(
            "--incoming-only",
            dest="incoming_only",
            action="store_true",
            help="drop outgoing messages sent by this account",
        )

    p_ev_tail = events_sub.add_parser(
        "tail",
        help="Read recent events or follow the live socket",
        parents=[global_flags],
    )
    p_ev_tail.add_argument("--since", type=int, default=0)
    p_ev_tail.add_argument("--limit", type=int, default=50)
    p_ev_tail.add_argument("--follow", action="store_true")
    _add_event_filters(p_ev_tail)

    p_ev_hook = events_sub.add_parser(
        "webhook",
        help="Deliver events to an HTTP webhook with cursor tracking and DLQ",
        parents=[global_flags],
    )
    p_ev_hook.add_argument("--url", required=True, help="HTTP(S) webhook URL")
    p_ev_hook.add_argument("--consumer", help="stable cursor name for this consumer")
    p_ev_hook.add_argument(
        "--token-env",
        dest="token_env",
        help="env var holding a Bearer token (Grokbot / OpenClaw)",
    )
    p_ev_hook.add_argument(
        "--secret-env",
        dest="secret_env",
        help="env var holding a Standard Webhooks signing secret (whsec_...)",
    )
    p_ev_hook.add_argument("--max-retries", dest="max_retries", type=int, default=3)
    p_ev_hook.add_argument(
        "--once",
        action="store_true",
        help="deliver currently pending events and exit",
    )
    _add_event_filters(p_ev_hook)

    p_ev_dlq = events_sub.add_parser(
        "dlq",
        help="List or replay dead-lettered webhook events",
        parents=[global_flags],
    )
    p_ev_dlq.add_argument("--consumer", help="filter to one consumer name")
    p_ev_dlq.add_argument("--replay", action="store_true")
    p_ev_dlq.add_argument("--token-env", dest="token_env")
    p_ev_dlq.add_argument("--secret-env", dest="secret_env")

    p_ev_chan = events_sub.add_parser(
        "channel",
        help="Run a stdio Claude Code Channels MCP server backed by events.sock",
        parents=[global_flags],
    )
    _add_event_filters(p_ev_chan)

    p_chat = sub.add_parser(
        "chat", help="Join, leave, create, or edit chats", parents=[global_flags]
    )
    chat_sub = p_chat.add_subparsers(dest="chat_command", required=True)
    p_chat_join = chat_sub.add_parser(
        "join",
        help="Join a chat or channel by invite link or handle",
        parents=[global_flags],
    )
    p_chat_join.add_argument(
        "target", help="t.me/+hash invite link, @username, or channel reference"
    )
    p_chat_leave = chat_sub.add_parser(
        "leave", help="Leave a channel or group", parents=[global_flags]
    )
    p_chat_leave.add_argument("chat", help="@username, t.me link, or dialog id")
    p_chat_create = chat_sub.add_parser(
        "create", help="Create a channel, supergroup, or group", parents=[global_flags]
    )
    p_chat_create.add_argument("title", help="chat or channel title")
    p_chat_create.add_argument(
        "--kind",
        choices=["channel", "supergroup", "group"],
        default="channel",
        help="chat type to create (default: channel)",
    )
    p_chat_create.add_argument("--about", default="", help="channel/supergroup bio")
    p_chat_create.add_argument(
        "--user",
        dest="users",
        action="append",
        help="initial member to invite (repeatable; required for --kind group)",
    )
    p_chat_edit = chat_sub.add_parser(
        "edit",
        help="Update a channel or group title, description, or photo",
        parents=[global_flags],
    )
    p_chat_edit.add_argument("chat", help="@username, t.me link, or dialog id")
    p_chat_edit.add_argument("--title", help="new chat title")
    p_chat_edit.add_argument("--about", help="new chat description")
    p_chat_edit.add_argument("--photo", help="path to new chat photo file")

    p_invite = sub.add_parser(
        "invite", help="Manage chat invite links", parents=[global_flags]
    )
    invite_sub = p_invite.add_subparsers(dest="invite_command", required=True)
    p_inv_list = invite_sub.add_parser(
        "list", help="List exported invite links", parents=[global_flags]
    )
    p_inv_list.add_argument("chat", help="@username, t.me link, or dialog id")
    p_inv_list.add_argument(
        "--revoked", action="store_true", help="list revoked invites instead of active"
    )
    p_inv_list.add_argument("--limit", type=int, default=50)
    p_inv_create = invite_sub.add_parser(
        "create", help="Create a new invite link", parents=[global_flags]
    )
    p_inv_create.add_argument("chat", help="@username, t.me link, or dialog id")
    p_inv_create.add_argument("--title", help="optional label for the invite")
    p_inv_create.add_argument("--expire", help="ISO 8601 expiration datetime")
    p_inv_create.add_argument(
        "--usage-limit",
        type=int,
        dest="usage_limit",
        help="maximum number of uses (cannot combine with --request-needed)",
    )
    p_inv_create.add_argument(
        "--request-needed",
        action="store_true",
        dest="request_needed",
        help="require admin approval for join requests",
    )
    p_inv_revoke = invite_sub.add_parser(
        "revoke", help="Revoke an exported invite link", parents=[global_flags]
    )
    p_inv_revoke.add_argument("chat", help="@username, t.me link, or dialog id")
    p_inv_revoke.add_argument("link", help="invite link URL to revoke")

    p_members = sub.add_parser(
        "members",
        help="Manage chat members, admins, bans, and join requests",
        parents=[global_flags],
    )
    members_sub = p_members.add_subparsers(dest="members_command", required=True)
    p_mem_list = members_sub.add_parser(
        "list", help="List chat participants or admins", parents=[global_flags]
    )
    p_mem_list.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_list.add_argument("--query", default="", help="search query filter")
    p_mem_list.add_argument(
        "--admins", action="store_true", help="list administrators only"
    )
    p_mem_list.add_argument("--limit", type=int, default=50)

    p_mem_add = members_sub.add_parser(
        "add",
        help="Add one or more users to an existing channel or group",
        parents=[global_flags],
    )
    p_mem_add.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_add.add_argument(
        "users", nargs="+", help="@username or user id (one or more)"
    )
    p_mem_add.add_argument(
        "--fwd-limit",
        dest="fwd_limit",
        type=int,
        default=0,
        help="recent messages to forward to newly added users (basic groups only)",
    )

    p_mem_ban = members_sub.add_parser(
        "ban", help="Ban or kick a user from a chat", parents=[global_flags]
    )
    p_mem_ban.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_ban.add_argument("user", help="@username or user id")
    p_mem_ban.add_argument("--until", help="ISO 8601 ban expiration datetime")
    p_mem_ban.add_argument(
        "--delete-messages",
        action="store_true",
        dest="delete_messages",
        help="delete the user's message history in this chat",
    )

    p_mem_unban = members_sub.add_parser(
        "unban", help="Lift a ban on a user", parents=[global_flags]
    )
    p_mem_unban.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_unban.add_argument("user", help="@username or user id")

    p_mem_admin = members_sub.add_parser(
        "admin-set", help="Grant admin rights to a user", parents=[global_flags]
    )
    p_mem_admin.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_admin.add_argument("user", help="@username or user id")
    p_mem_admin.add_argument(
        "--preset", choices=["mod", "full"], help="rights preset (mod or full)"
    )
    p_mem_admin.add_argument("--title", default="", help="custom admin rank title")
    for flag_name, dest in (
        ("--change-info", "change_info"),
        ("--post-messages", "post_messages"),
        ("--edit-messages", "edit_messages"),
        ("--delete-messages", "delete_messages"),
        ("--ban-users", "ban_users"),
        ("--invite-users", "invite_users"),
        ("--pin-messages", "pin_messages"),
        ("--add-admins", "add_admins"),
        ("--anonymous", "anonymous"),
        ("--manage-call", "manage_call"),
        ("--manage-topics", "manage_topics"),
    ):
        p_mem_admin.add_argument(flag_name, dest=dest, action="store_true")

    p_mem_revoke = members_sub.add_parser(
        "admin-revoke", help="Revoke admin rights from a user", parents=[global_flags]
    )
    p_mem_revoke.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_revoke.add_argument("user", help="@username or user id")

    p_mem_reqs = members_sub.add_parser(
        "requests", help="List pending join requests", parents=[global_flags]
    )
    p_mem_reqs.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_reqs.add_argument("--limit", type=int, default=50)

    p_mem_approve = members_sub.add_parser(
        "approve", help="Approve a pending join request", parents=[global_flags]
    )
    p_mem_approve.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_approve.add_argument("user", help="@username or user id")

    p_mem_reject = members_sub.add_parser(
        "reject", help="Reject a pending join request", parents=[global_flags]
    )
    p_mem_reject.add_argument("chat", help="@username, t.me link, or dialog id")
    p_mem_reject.add_argument("user", help="@username or user id")

    p_dialog = sub.add_parser(
        "dialog",
        help="Update dialog state: read status, mute, pin, archive",
        parents=[global_flags],
    )
    dialog_sub = p_dialog.add_subparsers(dest="dialog_command", required=True)
    p_dlg_read = dialog_sub.add_parser(
        "mark-read", help="Mark a dialog as read", parents=[global_flags]
    )
    p_dlg_read.add_argument("chat", help="@username, t.me link, or dialog id")
    p_dlg_read.add_argument(
        "--max-id",
        type=int,
        default=0,
        dest="max_id",
        help="highest message id to mark read (default: latest)",
    )
    p_dlg_unread = dialog_sub.add_parser(
        "mark-unread", help="Mark a dialog as unread", parents=[global_flags]
    )
    p_dlg_unread.add_argument("chat", help="@username, t.me link, or dialog id")
    p_dlg_mute = dialog_sub.add_parser(
        "mute", help="Mute or unmute notifications for a dialog", parents=[global_flags]
    )
    p_dlg_mute.add_argument("chat", help="@username, t.me link, or dialog id")
    p_dlg_mute.add_argument("--until", help="ISO 8601 mute expiration datetime")
    p_dlg_mute.add_argument(
        "--forever", action="store_true", help="mute indefinitely (default)"
    )
    p_dlg_mute.add_argument(
        "--unmute", action="store_true", help="unmute notifications"
    )
    p_dlg_pin = dialog_sub.add_parser(
        "pin", help="Pin or unpin a dialog in the chat list", parents=[global_flags]
    )
    p_dlg_pin.add_argument("chat", help="@username, t.me link, or dialog id")
    p_dlg_pin.add_argument("--unpin", action="store_true", help="unpin the dialog")
    p_dlg_arch = dialog_sub.add_parser(
        "archive",
        help="Move a dialog into or out of Telegram Archive folder",
        parents=[global_flags],
    )
    p_dlg_arch.add_argument("chat", help="@username, t.me link, or dialog id")
    p_dlg_arch.add_argument(
        "--unarchive", action="store_true", help="return dialog to main folder"
    )

    p_react = sub.add_parser(
        "react",
        help="Set or clear an emoji reaction on a message",
        parents=[global_flags],
    )
    p_react.add_argument("chat", help="@username, t.me link, or dialog id")
    p_react.add_argument("message_id", type=int)
    p_react.add_argument("emoji", nargs="?", help="reaction emoji (omit with --clear)")
    p_react.add_argument(
        "--big", action="store_true", help="send big reaction animation"
    )
    p_react.add_argument(
        "--clear", action="store_true", help="remove your reaction from the message"
    )

    p_pin = sub.add_parser(
        "pin", help="Pin or unpin a message in a chat", parents=[global_flags]
    )
    p_pin.add_argument("chat", help="@username, t.me link, or dialog id")
    p_pin.add_argument("message_id", type=int)
    p_pin.add_argument("--unpin", action="store_true", help="unpin the message")
    p_pin.add_argument("--silent", action="store_true", help="pin without notification")
    p_pin.add_argument(
        "--oneside",
        action="store_true",
        help="pin only for yourself in a private chat",
    )

    p_vote = sub.add_parser(
        "vote", help="Vote in a Telegram poll", parents=[global_flags]
    )
    p_vote.add_argument("chat", help="@username, t.me link, or dialog id")
    p_vote.add_argument("message_id", type=int)
    p_vote.add_argument(
        "options", nargs="+", help="exact option text (or 0-based ASCII index)"
    )
    p_vote.add_argument(
        "--by-index",
        action="store_true",
        dest="by_index",
        help="interpret options strictly as 0-based indices",
    )

    p_bot = sub.add_parser(
        "bot", help="Interact with Telegram bots", parents=[global_flags]
    )
    bot_sub = p_bot.add_subparsers(dest="bot_command", required=True)
    p_bot_click = bot_sub.add_parser(
        "click", help="Click an inline button on a message", parents=[global_flags]
    )
    p_bot_click.add_argument("chat", help="@username, t.me link, or dialog id")
    p_bot_click.add_argument("message_id", type=int)
    p_bot_click.add_argument("--button", help="button text to match")
    p_bot_click.add_argument("--index", type=int, help="0-based inline button index")
    p_bot_click.add_argument("--data", help="raw UTF-8 callback data string")
    p_bot_click.add_argument(
        "--data-hex", dest="data_hex", help="raw hex-encoded callback data bytes"
    )

    p_profile = sub.add_parser(
        "profile", help="Manage the active account's profile", parents=[global_flags]
    )
    profile_sub = p_profile.add_subparsers(dest="profile_command", required=True)
    p_prof_set = profile_sub.add_parser(
        "set",
        help="Update profile name, bio, username, or photo",
        parents=[global_flags],
    )
    p_prof_set.add_argument("--first-name", dest="first_name")
    p_prof_set.add_argument("--last-name", dest="last_name")
    p_prof_set.add_argument("--bio")
    p_prof_set.add_argument("--username")
    p_prof_set.add_argument(
        "--clear-username",
        dest="clear_username",
        action="store_true",
        help="remove the account's public username",
    )
    p_prof_set.add_argument("--photo", help="path to profile photo file")
    return parser


def command_path(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    """The subcommand words the caller chose, e.g. `archive sync`.

    Each level names its own dest (`command`, `store_command`, ...), so the
    path is read off the tree rather than from a list kept beside it.
    """
    words: list[str] = []
    current: argparse.ArgumentParser | None = parser
    while current is not None:
        action = next(
            (
                item
                for item in current._actions
                if isinstance(item, argparse._SubParsersAction)
            ),
            None,
        )
        if action is None:
            break
        name = getattr(args, action.dest, None)
        if name is None:
            break
        words.append(name)
        current = action.choices.get(name)
    return " ".join(words)


@functools.cache
def shared_tree() -> argparse.ArgumentParser:
    return build_parser()


def command_key(args: argparse.Namespace) -> str:
    """The full command path of a parsed namespace, e.g. `archive sync`.

    The key of `tgcli.registry.COMMANDS` and of the journal's `command` field;
    read off a cached parse tree so no module needs the caller's parser.
    """
    return command_path(shared_tree(), args)
