"""Extended MCP tools providing full parity with the `tg` CLI."""

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import confirm, tasks
from .tools import AccountParam, Chat

_UNSET: Any = ...
_CLONE_SYNC_MAX_RUNTIME_S = 90

AdminRight = Literal[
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
]
_ALLOWED_ADMIN_RIGHTS = frozenset(
    {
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
    }
)


def _eq_opt(name: str, value: str | None) -> list[str]:
    return [f"{name}={value}"] if value not in (None, "") else []


def _register_read(server: MCPServer) -> None:
    from . import tools

    READ = tools.READ
    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref

    @server.tool(annotations=READ, structured_output=False)
    async def tg_status(account: AccountParam = None) -> str:
        """Offline overview of configured accounts, daemons, archives, and clones."""
        return out(await tg("status", account=account))

    @server.tool(annotations=READ, structured_output=False)
    async def tg_archive_search(
        query: str,
        chat: Chat | None = None,
        from_user: str | None = None,
        since: str | None = None,
        limit: int = 20,
        account: AccountParam = None,
    ) -> str:
        """Search the local offline SQLite message archive with zero Telegram RPCs."""
        ref: str | None = None
        note: dict[str, Any] | None = None
        if chat:
            ref, note = await chat_ref(chat, account=account)
        return out(
            await tg(
                "archive",
                "search",
                *opt("--chat", ref),
                *_eq_opt("--from", from_user),
                *opt("--since", since),
                *opt("--limit", limit),
                "--",
                query,
                account=account,
            ),
            note,
        )

    @server.tool(annotations=READ, structured_output=False)
    async def tg_archive_read(
        chat: Chat,
        around_id: int | None = None,
        limit: int = 30,
        account: AccountParam = None,
    ) -> str:
        """Read messages for one chat from the local offline SQLite archive."""
        ref, note = await chat_ref(chat, account=account)
        return out(
            await tg(
                "archive",
                "read",
                *opt("--around-id", around_id),
                *opt("--limit", limit),
                "--",
                ref,
                account=account,
            ),
            note,
        )

    @server.tool(annotations=READ, structured_output=False)
    async def tg_clone_status(
        source: str | None = None,
        account: AccountParam = None,
    ) -> str:
        """Show offline status of configured channel/group clones."""
        pos = ["--", source] if source else []
        return out(await tg("clone", "status", *pos, account=account))

    @server.tool(annotations=READ, structured_output=False)
    async def tg_members(
        chat: Chat,
        query: str = "",
        admins: bool = False,
        requests: bool = False,
        limit: int = 50,
        account: AccountParam = None,
    ) -> str:
        """List chat members/admins, or pending join requests if requests=true."""
        ref, note = await chat_ref(chat, account=account)
        if requests:
            return out(
                await tg(
                    "members",
                    "requests",
                    *opt("--limit", limit),
                    "--",
                    ref,
                    account=account,
                ),
                note,
            )
        return out(
            await tg(
                "members",
                "list",
                *_eq_opt("--query", query),
                flag("--admins", admins),
                *opt("--limit", limit),
                "--",
                ref,
                account=account,
            ),
            note,
        )

    @server.tool(annotations=READ, structured_output=False)
    async def tg_invites(
        chat: Chat,
        revoked: bool = False,
        limit: int = 50,
        account: AccountParam = None,
    ) -> str:
        """List exported invite links created by the active account for a chat."""
        ref, note = await chat_ref(chat, account=account)
        return out(
            await tg(
                "invite",
                "list",
                flag("--revoked", revoked),
                *opt("--limit", limit),
                "--",
                ref,
                account=account,
            ),
            note,
        )


def _register_chat_tools(server: MCPServer) -> None:
    from . import tools

    COMMIT = tools.COMMIT
    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_chat(
        action: Literal["join", "leave", "create", "edit"],
        chat: Chat | None = None,
        target: str | None = None,
        title: str | None = None,
        kind: Literal["channel", "supergroup", "group"] = "channel",
        about: str | None = None,
        users: list[str] | None = None,
        account: AccountParam = None,
        approval: confirm.ChatApproval = _UNSET,
    ) -> str:
        """Join, leave, create, or edit a Telegram chat or channel."""
        confirm.check(approval, f"chat {action}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "chat", acct, action, chat, target, title, kind, about, users
            )
        )
        if action == "join":
            join_target = target or chat
            if not join_target:
                raise ToolError("chat join requires target (invite link or handle)")
            return out(await tg("chat", "join", "--", join_target, account=acct))
        if action == "leave":
            if not chat:
                raise ToolError("chat leave requires chat")
            ref = (
                bound[0]
                if bound
                else (await chat_ref(chat, strict=True, account=acct))[0]
            )
            return out(await tg("chat", "leave", "--", ref, account=acct))
        if action == "create":
            if not title:
                raise ToolError("chat create requires title")
            resolved_users: list[str] = []
            if users:
                if bound and len(bound) == len(users):
                    resolved_users = list(bound)
                else:
                    for item in users:
                        resolved_users.append(
                            (await chat_ref(item, strict=True, account=acct))[0]
                        )
            user_flags = [f"--user={item}" for item in resolved_users]
            return out(
                await tg(
                    "chat",
                    "create",
                    "--kind",
                    kind,
                    *_eq_opt("--about", about),
                    *user_flags,
                    "--",
                    title,
                    account=acct,
                )
            )
        if not chat:
            raise ToolError("chat edit requires chat")
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        return out(
            await tg(
                "chat",
                "edit",
                *_eq_opt("--title", title),
                *_eq_opt("--about", about),
                "--",
                ref,
                account=acct,
            )
        )

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_invite(
        action: Literal["create", "revoke"],
        chat: Chat,
        link: str | None = None,
        title: str | None = None,
        expire: str | None = None,
        usage_limit: int | None = None,
        request_needed: bool = False,
        account: AccountParam = None,
        approval: confirm.InviteApproval = _UNSET,
    ) -> str:
        """Create or revoke a chat invite link."""
        confirm.check(approval, f"invite {action}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "invite",
                acct,
                action,
                chat,
                link,
                title,
                expire,
                usage_limit,
                request_needed,
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        if action == "revoke":
            if not link:
                raise ToolError("invite revoke requires link")
            return out(await tg("invite", "revoke", "--", ref, link, account=acct))
        return out(
            await tg(
                "invite",
                "create",
                *_eq_opt("--title", title),
                *opt("--expire", expire),
                *opt("--usage-limit", usage_limit),
                flag("--request-needed", request_needed),
                "--",
                ref,
                account=acct,
            )
        )


def _register_member_tools(server: MCPServer) -> None:
    from . import tools

    COMMIT = tools.COMMIT
    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_member_action(
        action: Literal[
            "add", "ban", "unban", "admin-set", "admin-revoke", "approve", "reject"
        ],
        chat: Chat,
        user: str | None = None,
        users: list[str] | None = None,
        fwd_limit: int | None = None,
        preset: Literal["mod", "full"] | None = None,
        title: str | None = None,
        rights: list[AdminRight] | None = None,
        until: str | None = None,
        delete_messages: bool = False,
        account: AccountParam = None,
        approval: confirm.MemberActionApproval = _UNSET,
    ) -> str:
        """Add, ban/unban, set/revoke admin rights, or approve/reject join requests."""
        for item in rights or ():
            if item not in _ALLOWED_ADMIN_RIGHTS:
                raise ToolError(f"unsupported admin right: {item!r}")
        confirm.check(approval, f"members {action}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "member",
                acct,
                action,
                chat,
                user,
                users,
                fwd_limit,
                preset,
                title,
                rights,
                until,
                delete_messages,
            )
        )
        if action == "add":
            if user is not None and users is not None:
                raise ToolError("members add accepts user or users, not both")
            targets = (
                list(users)
                if users is not None
                else ([user] if user is not None else [])
            )
            if not targets:
                raise ToolError("members add requires user or users")
            if bound and len(bound) == 1 + len(targets):
                ref = bound[0]
                user_refs = list(bound[1:])
            else:
                ref, _ = await chat_ref(chat, strict=True, account=acct)
                user_refs = [
                    (await chat_ref(item, strict=True, account=acct))[0]
                    for item in targets
                ]
            return out(
                await tg(
                    "members",
                    "add",
                    *opt("--fwd-limit", fwd_limit),
                    "--",
                    ref,
                    *user_refs,
                    account=acct,
                )
            )
        if users is not None:
            raise ToolError("users is only valid for action='add'")
        if user is None:
            raise ToolError(f"members {action} requires user")
        if bound and len(bound) == 2:
            ref, user_ref = bound
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_ref, _ = await chat_ref(user, strict=True, account=acct)
        if action == "ban":
            return out(
                await tg(
                    "members",
                    "ban",
                    *opt("--until", until),
                    flag("--delete-messages", delete_messages),
                    "--",
                    ref,
                    user_ref,
                    account=acct,
                )
            )
        if action == "admin-set":
            right_flags = [f"--{r.replace('_', '-')}" for r in (rights or ())]
            return out(
                await tg(
                    "members",
                    "admin-set",
                    *opt("--preset", preset),
                    *_eq_opt("--title", title),
                    *right_flags,
                    "--",
                    ref,
                    user_ref,
                    account=acct,
                )
            )
        return out(await tg("members", action, "--", ref, user_ref, account=acct))


def _register_dialog_and_message_tools(server: MCPServer) -> None:
    from . import tools

    COMMIT = tools.COMMIT
    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_dialog(
        action: Literal["mark-read", "mark-unread", "mute", "pin", "archive"],
        chat: Chat,
        max_id: int | None = None,
        until: str | None = None,
        unmute: bool = False,
        unpin: bool = False,
        unarchive: bool = False,
        account: AccountParam = None,
        approval: confirm.DialogApproval = _UNSET,
    ) -> str:
        """Update dialog state: mark-read, mark-unread, mute, pin, or archive."""
        confirm.check(approval, f"dialog {action}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "dialog", acct, action, chat, max_id, until, unmute, unpin, unarchive
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        extra: list[Any] = []
        if action == "mark-read":
            extra = opt("--max-id", max_id)
        elif action == "mute":
            extra = [*opt("--until", until), flag("--unmute", unmute)]
        elif action == "pin":
            extra = [flag("--unpin", unpin)]
        elif action == "archive":
            extra = [flag("--unarchive", unarchive)]
        return out(await tg("dialog", action, *extra, "--", ref, account=acct))

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_message_action(
        action: Literal["react", "pin", "vote", "bot-click"],
        chat: Chat,
        message_id: int,
        emoji: str | None = None,
        big: bool = False,
        clear: bool = False,
        unpin: bool = False,
        silent: bool = False,
        oneside: bool = False,
        options: list[str] | None = None,
        by_index: bool = False,
        button: str | None = None,
        index: int | None = None,
        data: str | None = None,
        data_hex: str | None = None,
        account: AccountParam = None,
        approval: confirm.MessageActionApproval = _UNSET,
    ) -> str:
        """React to, pin/unpin, vote in a poll, or click an inline bot button."""
        confirm.check(approval, action)
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "msg",
                acct,
                action,
                chat,
                message_id,
                emoji,
                big,
                clear,
                unpin,
                silent,
                oneside,
                options,
                by_index,
                button,
                index,
                data,
                data_hex,
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        if action == "react":
            pos: list[Any] = [ref, message_id]
            if emoji and not clear:
                pos.append(emoji)
            return out(
                await tg(
                    "react",
                    flag("--big", big),
                    flag("--clear", clear),
                    "--",
                    *pos,
                    account=acct,
                )
            )
        if action == "pin":
            return out(
                await tg(
                    "pin",
                    flag("--unpin", unpin),
                    flag("--silent", silent),
                    flag("--oneside", oneside),
                    "--",
                    ref,
                    message_id,
                    account=acct,
                )
            )
        if action == "vote":
            if not options:
                raise ToolError("vote requires options (texts or 0-based indices)")
            return out(
                await tg(
                    "vote",
                    flag("--by-index", by_index),
                    "--",
                    ref,
                    message_id,
                    *options,
                    account=acct,
                )
            )
        return out(
            await tg(
                "bot",
                "click",
                *_eq_opt("--button", button),
                *opt("--index", index),
                *_eq_opt("--data", data),
                *_eq_opt("--data-hex", data_hex),
                "--",
                ref,
                message_id,
                account=acct,
            )
        )


def _register_profile_and_clone_tools(server: MCPServer) -> None:
    from . import tools

    COMMIT = tools.COMMIT
    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_profile_set(
        first_name: str | None = None,
        last_name: str | None = None,
        bio: str | None = None,
        username: str | None = None,
        clear_username: bool = False,
        account: AccountParam = None,
        approval: confirm.ProfileApproval = _UNSET,
    ) -> str:
        """Update the active account's first name, last name, bio, or username."""
        confirm.check(approval, "profile set")
        acct = _resolve_account(account)
        confirm.consume_bound_refs(
            confirm.action_key(
                "profile", acct, first_name, last_name, bio, username, clear_username
            )
        )
        return out(
            await tg(
                "profile",
                "set",
                *_eq_opt("--first-name", first_name),
                *_eq_opt("--last-name", last_name),
                *_eq_opt("--bio", bio),
                *_eq_opt("--username", username),
                flag("--clear-username", clear_username),
                account=acct,
            )
        )

    @server.tool(annotations=COMMIT, structured_output=False)
    async def tg_clone(
        action: Literal["init", "sync"],
        source: str | None = None,
        replace: bool = False,
        no_comments: bool = False,
        all: bool = False,
        limit: int | None = None,
        account: AccountParam = None,
        approval: confirm.CloneApproval = _UNSET,
    ) -> str:
        """Initialize or sync a chat clone (offloaded with bounded runtime)."""
        confirm.check(approval, f"clone {action}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "clone", acct, action, source, replace, no_comments, all, limit
            )
        )
        if action == "init":
            if not source:
                raise ToolError("clone init requires source")
            ref = (
                bound[0]
                if bound
                else (await chat_ref(source, strict=True, account=acct))[0]
            )

            async def run_init() -> str:
                return out(
                    await tg(
                        "clone",
                        "init",
                        flag("--replace", replace),
                        flag("--no-comments", no_comments),
                        "--",
                        ref,
                        account=acct,
                    )
                )

            return await tasks.offload(run_init)
        if all:

            async def run_sync_all() -> str:
                return out(
                    await tg(
                        "--max-runtime",
                        str(_CLONE_SYNC_MAX_RUNTIME_S),
                        "clone",
                        "sync",
                        "--all",
                        *opt("--limit", limit),
                        account=acct,
                    )
                )

            return await tasks.offload(run_sync_all)
        if not source:
            raise ToolError("clone sync requires source or all=true")
        ref = (
            bound[0]
            if bound
            else (await chat_ref(source, strict=True, account=acct))[0]
        )

        async def run_sync_one() -> str:
            return out(
                await tg(
                    "--max-runtime",
                    str(_CLONE_SYNC_MAX_RUNTIME_S),
                    "clone",
                    "sync",
                    *opt("--limit", limit),
                    "--",
                    ref,
                    account=acct,
                )
            )

        return await tasks.offload(run_sync_one)


def register(server: MCPServer) -> None:
    """Register extended read and write tools backed by `tg` CLI commands."""
    _register_read(server)
    _register_chat_tools(server)
    _register_member_tools(server)
    _register_dialog_and_message_tools(server)
    _register_profile_and_clone_tools(server)
