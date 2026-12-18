"""Extended MCP tools: interactions, offline archive, admin, and clone sync."""

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import confirm, scoping, tasks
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


def _register_archive_tools(server: MCPServer) -> None:
    from . import tools

    tg = tools.tg
    out = tools.out
    opt = tools.opt

    @server.tool(
        annotations=scoping.register_meta(
            "search_archive", toolset="archive", read_only=True, open_world=False
        ),
        structured_output=False,
    )
    async def search_archive(
        query: str,
        chat: Chat | None = None,
        from_user: str | None = None,
        since: str | None = None,
        limit: int = 20,
        account: AccountParam = None,
    ) -> str:
        """Full-text search the local offline SQLite message archive with zero Telegram
        RPCs (default limit=20). Pick over search_messages for fast offline lookup.
        """
        chat_arg = chat.strip() if chat is not None else None
        if chat is not None and not chat_arg:
            raise ToolError("chat reference cannot be empty")
        return out(
            await tg(
                "archive",
                "search",
                *_eq_opt("--chat", chat_arg),
                *_eq_opt("--from", from_user),
                *opt("--since", since),
                *opt("--limit", limit),
                "--",
                query,
                account=account,
            )
        )

    @server.tool(
        annotations=scoping.register_meta(
            "read_archive", toolset="archive", read_only=True, open_world=False
        ),
        structured_output=False,
    )
    async def read_archive(
        chat: Chat,
        around_id: int | None = None,
        limit: int = 30,
        account: AccountParam = None,
    ) -> str:
        """Read one chat's history from the local offline SQLite archive with zero
        Telegram RPCs (default limit=30). Pass around_id to center on a message.
        """
        chat_arg = chat.strip()
        if not chat_arg:
            raise ToolError("chat reference cannot be empty")
        return out(
            await tg(
                "archive",
                "read",
                *opt("--around-id", around_id),
                *opt("--limit", limit),
                "--",
                chat_arg,
                account=account,
            )
        )


def _register_messaging_interaction_tools(server: MCPServer) -> None:
    from . import tools

    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(
        annotations=scoping.register_meta(
            "update_dialog",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def update_dialog(
        action: Literal[
            "mark_read",
            "mark_unread",
            "mute",
            "unmute",
            "pin",
            "unpin",
            "archive",
            "unarchive",
        ],
        chat: Chat,
        max_id: int | None = None,
        until: str | None = None,
        account: AccountParam = None,
        approval: confirm.DialogApproval = _UNSET,
    ) -> str:
        """Change dialog state: mark_read, mark_unread, mute, unmute, pin, unpin,
        archive, or unarchive. Pass max_id for mark_read or until for mute.
        """
        if max_id is not None and action != "mark_read":
            raise ToolError("max_id is only valid for action='mark_read'")
        if until is not None and action != "mute":
            raise ToolError("until is only valid for action='mute'")
        confirm.check(approval, f"dialog {action}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("dialog", acct, action, chat, max_id, until)
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        cli_action: str
        extra: list[Any] = []
        if action == "mark_read":
            cli_action = "mark-read"
            extra = opt("--max-id", max_id)
        elif action == "mark_unread":
            cli_action = "mark-unread"
        elif action == "mute":
            cli_action = "mute"
            extra = opt("--until", until)
        elif action == "unmute":
            cli_action = "mute"
            extra = ["--unmute"]
        elif action == "pin":
            cli_action = "pin"
        elif action == "unpin":
            cli_action = "pin"
            extra = ["--unpin"]
        elif action == "archive":
            cli_action = "archive"
        else:
            cli_action = "archive"
            extra = ["--unarchive"]
        return out(await tg("dialog", cli_action, *extra, "--", ref, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "react_message",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def react_message(
        chat: Chat,
        message_id: int,
        emoji: str | None = None,
        big: bool = False,
        clear: bool = False,
        account: AccountParam = None,
        approval: confirm.ReactApproval = _UNSET,
    ) -> str:
        """Add an emoji reaction to a message, or clear it with clear=true."""
        confirm.check(approval, "react")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("react", acct, chat, message_id, emoji, big, clear)
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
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

    @server.tool(
        annotations=scoping.register_meta(
            "pin_message",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def pin_message(
        chat: Chat,
        message_id: int,
        unpin: bool = False,
        silent: bool = False,
        oneside: bool = False,
        account: AccountParam = None,
        approval: confirm.PinApproval = _UNSET,
    ) -> str:
        """Pin or unpin (unpin=true) a message in a chat. Pass oneside=true to pin only
        for the owner.
        """
        confirm.check(approval, "pin")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("pin", acct, chat, message_id, unpin, silent, oneside)
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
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

    @server.tool(
        annotations=scoping.register_meta(
            "vote_poll",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def vote_poll(
        chat: Chat,
        message_id: int,
        options: list[str],
        by_index: bool = False,
        account: AccountParam = None,
        approval: confirm.VoteApproval = _UNSET,
    ) -> str:
        """Vote in a poll message by option text, or by 0-based index when
        by_index=true.
        """
        if not options:
            raise ToolError("vote_poll requires at least one option")
        confirm.check(approval, "vote")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("vote", acct, chat, message_id, options, by_index)
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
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

    @server.tool(
        annotations=scoping.register_meta(
            "click_bot_button",
            toolset="messaging",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def click_bot_button(
        chat: Chat,
        message_id: int,
        button: str | None = None,
        index: int | None = None,
        data: str | None = None,
        data_hex: str | None = None,
        account: AccountParam = None,
        approval: confirm.BotClickApproval = _UNSET,
    ) -> str:
        """Click an inline keyboard button on a bot message, matched by button label,
        0-based index, callback data, or hex data.
        """
        confirm.check(approval, "bot-click")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "bot_click", acct, chat, message_id, button, index, data, data_hex
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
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


def _register_admin_read_tools(server: MCPServer) -> None:
    from . import tools

    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref

    @server.tool(
        annotations=scoping.register_meta(
            "list_members", toolset="admin", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def list_members(
        chat: Chat,
        mode: Literal["members", "admins", "requests"] = "members",
        query: str = "",
        limit: int = 50,
        account: AccountParam = None,
    ) -> str:
        """List chat members, admins, or pending join requests (default mode=members,
        limit=50). Use query to filter members or admins.
        """
        if mode == "requests" and query:
            raise ToolError("query is not supported when mode='requests'")
        ref, note = await chat_ref(chat, account=account)
        if mode == "requests":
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
                flag("--admins", mode == "admins"),
                *opt("--limit", limit),
                "--",
                ref,
                account=account,
            ),
            note,
        )

    @server.tool(
        annotations=scoping.register_meta(
            "list_invites", toolset="admin", read_only=True, open_world=True
        ),
        structured_output=False,
    )
    async def list_invites(
        chat: Chat,
        revoked: bool = False,
        limit: int = 50,
        account: AccountParam = None,
    ) -> str:
        """List active invite links created by the active account for a chat, or revoked
        ones with revoked=true (default limit=50).
        """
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


def _register_admin_chat_and_invite_tools(server: MCPServer) -> None:
    from . import tools

    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(
        annotations=scoping.register_meta(
            "create_chat",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def create_chat(
        title: str,
        kind: Literal["channel", "supergroup", "group"] = "channel",
        about: str | None = None,
        users: list[str] | None = None,
        account: AccountParam = None,
        approval: confirm.CreateChatApproval = _UNSET,
    ) -> str:
        """Create a new Telegram channel (default), supergroup, or group, optionally
        inviting initial users.
        """
        confirm.check(approval, "chat create")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("create_chat", acct, title, kind, about, users)
        )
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

    @server.tool(
        annotations=scoping.register_meta(
            "update_chat",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def update_chat(
        chat: Chat,
        title: str | None = None,
        about: str | None = None,
        account: AccountParam = None,
        approval: confirm.UpdateChatApproval = _UNSET,
    ) -> str:
        """Update a Telegram chat or channel's title and/or about description."""
        confirm.check(approval, "chat edit")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("update_chat", acct, chat, title, about)
        )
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

    @server.tool(
        annotations=scoping.register_meta(
            "join_chat",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def join_chat(
        target: str,
        account: AccountParam = None,
        approval: confirm.JoinChatApproval = _UNSET,
    ) -> str:
        """Join a public channel/group by @username or a private chat via t.me invite
        link.
        """
        confirm.check(approval, "chat join")
        acct = _resolve_account(account)
        confirm.consume_bound_refs(confirm.action_key("join_chat", acct, target))
        return out(await tg("chat", "join", "--", target, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "leave_chat",
            toolset="admin",
            read_only=False,
            destructive=True,
            open_world=True,
        ),
        structured_output=False,
    )
    async def leave_chat(
        chat: Chat,
        account: AccountParam = None,
        approval: confirm.LeaveChatApproval = _UNSET,
    ) -> str:
        """Leave a Telegram group or channel; rejoining private chats requires a new
        invite.
        """
        confirm.check(approval, "chat leave")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(confirm.action_key("leave_chat", acct, chat))
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        return out(await tg("chat", "leave", "--", ref, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "create_invite",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def create_invite(
        chat: Chat,
        title: str | None = None,
        expire: str | None = None,
        usage_limit: int | None = None,
        request_needed: bool = False,
        account: AccountParam = None,
        approval: confirm.CreateInviteApproval = _UNSET,
    ) -> str:
        """Create a new chat invite link with optional title, expiry, usage limit, or
        join-request approval.
        """
        confirm.check(approval, "invite create")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key(
                "create_invite", acct, chat, title, expire, usage_limit, request_needed
            )
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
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

    @server.tool(
        annotations=scoping.register_meta(
            "revoke_invite",
            toolset="admin",
            read_only=False,
            destructive=True,
            open_world=True,
        ),
        structured_output=False,
    )
    async def revoke_invite(
        chat: Chat,
        link: str,
        account: AccountParam = None,
        approval: confirm.RevokeInviteApproval = _UNSET,
    ) -> str:
        """Permanently revoke an existing chat invite link so it stops working."""
        confirm.check(approval, "invite revoke")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("revoke_invite", acct, chat, link)
        )
        ref = (
            bound[0] if bound else (await chat_ref(chat, strict=True, account=acct))[0]
        )
        return out(await tg("invite", "revoke", "--", ref, link, account=acct))


def _register_admin_member_and_profile_tools(server: MCPServer) -> None:
    from . import tools

    tg = tools.tg
    out = tools.out
    opt = tools.opt
    flag = tools.flag
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(
        annotations=scoping.register_meta(
            "add_members",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def add_members(
        chat: Chat,
        users: list[str],
        fwd_limit: int | None = None,
        account: AccountParam = None,
        approval: confirm.AddMembersApproval = _UNSET,
    ) -> str:
        """Add one or more users to a group or channel; fwd_limit sets forwarded history
        count for basic groups.
        """
        if not users:
            raise ToolError("add_members requires at least one user")
        confirm.check(approval, "members add")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("add_members", acct, chat, users, fwd_limit)
        )
        if bound and len(bound) == 1 + len(users):
            ref = bound[0]
            user_refs = list(bound[1:])
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_refs = [
                (await chat_ref(item, strict=True, account=acct))[0] for item in users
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

    @server.tool(
        annotations=scoping.register_meta(
            "ban_member",
            toolset="admin",
            read_only=False,
            destructive=True,
            open_world=True,
        ),
        structured_output=False,
    )
    async def ban_member(
        chat: Chat,
        user: str,
        until: str | None = None,
        delete_messages: bool = False,
        account: AccountParam = None,
        approval: confirm.BanMemberApproval = _UNSET,
    ) -> str:
        """Ban a user from a group or channel (optionally until a date or deleting their
        messages via delete_messages=true).
        """
        confirm.check(approval, "members ban")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("ban_member", acct, chat, user, until, delete_messages)
        )
        if bound and len(bound) == 2:
            ref, user_ref = bound
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_ref, _ = await chat_ref(user, strict=True, account=acct)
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

    @server.tool(
        annotations=scoping.register_meta(
            "unban_member",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def unban_member(
        chat: Chat,
        user: str,
        account: AccountParam = None,
        approval: confirm.UnbanMemberApproval = _UNSET,
    ) -> str:
        """Lift a ban on a user in a group or channel."""
        confirm.check(approval, "members unban")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("unban_member", acct, chat, user)
        )
        if bound and len(bound) == 2:
            ref, user_ref = bound
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_ref, _ = await chat_ref(user, strict=True, account=acct)
        return out(await tg("members", "unban", "--", ref, user_ref, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "set_admin",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def set_admin(
        chat: Chat,
        user: str,
        preset: Literal["mod", "full"] | None = None,
        title: str | None = None,
        rights: list[AdminRight] | None = None,
        account: AccountParam = None,
        approval: confirm.SetAdminApproval = _UNSET,
    ) -> str:
        """Promote a member to admin using a preset (mod/full), explicit rights list,
        and optional custom title.
        """
        for item in rights or ():
            if item not in _ALLOWED_ADMIN_RIGHTS:
                raise ToolError(f"unsupported admin right: {item!r}")
        confirm.check(approval, "members admin-set")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("set_admin", acct, chat, user, preset, title, rights)
        )
        if bound and len(bound) == 2:
            ref, user_ref = bound
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_ref, _ = await chat_ref(user, strict=True, account=acct)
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

    @server.tool(
        annotations=scoping.register_meta(
            "revoke_admin",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def revoke_admin(
        chat: Chat,
        user: str,
        account: AccountParam = None,
        approval: confirm.RevokeAdminApproval = _UNSET,
    ) -> str:
        """Remove admin privileges from a member in a group or channel."""
        confirm.check(approval, "members admin-revoke")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("revoke_admin", acct, chat, user)
        )
        if bound and len(bound) == 2:
            ref, user_ref = bound
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_ref, _ = await chat_ref(user, strict=True, account=acct)
        return out(
            await tg("members", "admin-revoke", "--", ref, user_ref, account=acct)
        )

    @server.tool(
        annotations=scoping.register_meta(
            "handle_join_request",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def handle_join_request(
        chat: Chat,
        user: str,
        approve: bool,
        account: AccountParam = None,
        approval: confirm.JoinRequestApproval = _UNSET,
    ) -> str:
        """Approve (approve=true) or reject (approve=false) a user's pending join
        request for a chat.
        """
        verb = "approve" if approve else "reject"
        confirm.check(approval, f"members {verb}")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("join_request", acct, chat, user, approve)
        )
        if bound and len(bound) == 2:
            ref, user_ref = bound
        else:
            ref, _ = await chat_ref(chat, strict=True, account=acct)
            user_ref, _ = await chat_ref(user, strict=True, account=acct)
        return out(await tg("members", verb, "--", ref, user_ref, account=acct))

    @server.tool(
        annotations=scoping.register_meta(
            "update_profile",
            toolset="admin",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def update_profile(
        first_name: str | None = None,
        last_name: str | None = None,
        bio: str | None = None,
        username: str | None = None,
        clear_username: bool = False,
        account: AccountParam = None,
        approval: confirm.ProfileApproval = _UNSET,
    ) -> str:
        """Update the active account's first name, last name, bio, or username
        (clear_username=true clears it).
        """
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


def _register_clone_tools(server: MCPServer) -> None:
    from . import tools

    tg = tools.tg
    out = tools.out
    opt = tools.opt
    chat_ref = tools.chat_ref
    _resolve_account = tools._resolve_account

    @server.tool(
        annotations=scoping.register_meta(
            "sync_clone",
            toolset="clone",
            read_only=False,
            destructive=False,
            open_world=True,
        ),
        structured_output=False,
    )
    async def sync_clone(
        source: str | None = None,
        all: bool = False,
        limit: int | None = None,
        account: AccountParam = None,
        approval: confirm.CloneSyncApproval = _UNSET,
    ) -> str:
        """Sync one configured chat clone by source, or all clones with all=true
        (bounded 90s runtime, offloaded as a task).
        """
        if all and source is not None:
            raise ToolError("sync_clone accepts source or all=true, not both")
        confirm.check(approval, "clone sync")
        acct = _resolve_account(account)
        bound = confirm.consume_bound_refs(
            confirm.action_key("clone_sync", acct, source, all, limit)
        )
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
            raise ToolError("sync_clone requires source or all=true")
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
    """Register extended tools for archive, messaging, admin, and clone toolsets."""
    _register_archive_tools(server)
    _register_messaging_interaction_tools(server)
    _register_admin_read_tools(server)
    _register_admin_chat_and_invite_tools(server)
    _register_admin_member_and_profile_tools(server)
    _register_clone_tools(server)
