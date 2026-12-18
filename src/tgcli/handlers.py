"""Command handlers: turn a parsed namespace into one command module call.

Each function here is the `run` of one entry in `tgcli.registry`. Local
handlers take `(args)` or `(args, config)`; network handlers are coroutines
taking `(tg, args, account)`. All of them return the result document.
Imports stay local to each handler so offline commands never import Telethon.
"""

from __future__ import annotations

from tgcli import deadline, env, output, safety
from tgcli.errors import PolicyError


def clone_status(args) -> dict:
    from tgcli.clone import status as clone_status_mod

    data = clone_status_mod.list_clones(args.source)
    from tgcli.clone import background

    for entry in data["clones"]:
        job = background.status(entry["clone_id"])
        if job:
            entry["background"] = job
        if clone_status_mod.half_initialized(entry):
            output.note(
                f"clone {entry['source']['id']} has comments enabled but no "
                "linked discussion group; finish it with: tg clone init "
                f"{entry['source']['id']}"
            )
    return data


def accounts_list(args, config) -> dict:
    from tgcli.commands import accounts as accounts_cmd

    return accounts_cmd.list_accounts(config)


def accounts_show(args, config) -> dict:
    from tgcli.commands import accounts as accounts_cmd

    return accounts_cmd.show_account(config, args.alias)


def accounts_remove(args, config) -> dict:
    from tgcli.commands import accounts as accounts_cmd

    if args.confirm:
        safety.enforce_local_mutation_allowed(args.readonly)
    return accounts_cmd.remove_account(
        config,
        args.alias,
        confirm=bool(args.confirm),
        keep_session=bool(getattr(args, "keep_session", False)),
        role=getattr(args, "remove_role", None),
    )


def accounts_login(args, config) -> dict:
    from tgcli import loop
    from tgcli.commands import login as login_cmd

    if getattr(args, "continue_id", None):
        return loop.run(
            login_cmd.continue_login(
                login_id=args.continue_id,
                code=getattr(args, "code", None),
                password_stdin=bool(getattr(args, "password_stdin", False)),
            )
        )
    return loop.run(
        login_cmd.start_login(
            config,
            args.alias,
            phone=args.phone,
            api_id=getattr(args, "api_id", None),
            api_hash=getattr(args, "api_hash", None),
            force=bool(getattr(args, "force", False)),
            role=getattr(args, "login_role", None),
        )
    )


def setup(args) -> dict:
    from tgcli.commands import setup as setup_cmd

    requested = args.alias or args.account or env.get("TGCLI_ACCOUNT")
    args.account = setup_cmd.resolve_alias(requested)
    return deadline.run(
        setup_cmd.run(
            args.account, open_browser=not args.no_browser, timeout=args.timeout
        ),
        args.timeout,
    )


def status(args, config) -> dict:
    from tgcli.commands import status as status_cmd

    return status_cmd.overview(config, args.account)


def doctor(args, config) -> dict:
    from tgcli.commands import doctor as doctor_cmd

    connect = bool(getattr(args, "connect", False))
    if not connect:
        return doctor_cmd.run_offline(config, args.account, readonly=args.readonly)
    coro = doctor_cmd.run(config, args.account, connect=True, readonly=args.readonly)
    return deadline.run(coro, args.timeout)


async def dialogs(tg, args, account) -> dict:
    from tgcli.archive import dialogs_cache
    from tgcli.commands import dialogs as dialogs_cmd

    unanswered_only = bool(getattr(args, "unanswered_only", False))
    exclude_kinds = getattr(args, "exclude_kinds", None)
    result = await dialogs_cmd.fetch_dialogs(
        tg,
        limit=args.limit,
        unread_only=args.unread_only,
        unanswered_only=unanswered_only,
        kind=args.kind,
        exclude_kinds=exclude_kinds,
        account_session=account.session,
    )
    if (
        not args.unread_only
        and not unanswered_only
        and args.kind is None
        and not exclude_kinds
        and not args.readonly
    ):
        dialogs_cache.save_dialogs(
            account.alias,
            result["dialogs"],
            fetched_limit=args.limit,
            has_more=bool(result.get("more")),
        )
    return result


async def inbox(tg, args, account) -> dict:
    from tgcli.commands import inbox as inbox_cmd

    return await inbox_cmd.fetch_inbox(
        tg,
        unread_only=bool(args.unread_only),
        unanswered_only=bool(getattr(args, "unanswered_only", False)),
        kind=args.kind,
        exclude_kinds=getattr(args, "exclude_kinds", None),
        since=args.since,
        max_dialogs=args.max_dialogs,
        per_dialog_limit=args.per_dialog_limit,
    )


async def read(tg, args, account) -> dict:
    from tgcli.commands import read as read_cmd

    return await read_cmd.fetch_messages(
        tg,
        args.chat,
        limit=args.limit,
        before_id=args.before_id,
        after_id=args.after_id,
        since=args.since,
        until=args.until,
        topic=args.topic,
        comments_of=getattr(args, "comments_of", None),
    )


async def search(tg, args, account) -> dict:
    from tgcli.commands import search as search_cmd

    if args.all:
        return await search_cmd.fetch_search_all(tg, args.query, limit=args.limit)
    return await search_cmd.fetch_search(
        tg,
        args.chat,
        args.query,
        limit=args.limit,
        from_user=args.from_user,
        since=args.since,
    )


async def message(tg, args, account) -> dict:
    from tgcli.commands import read as read_cmd

    return await read_cmd.fetch_message(
        tg,
        args.chat,
        args.message_id,
        context=args.context,
        read_by=bool(getattr(args, "read_by", False)),
    )


async def contacts(tg, args, account) -> dict:
    from tgcli.commands import contacts as contacts_cmd

    return await contacts_cmd.fetch_contacts(
        tg,
        account.session,
        query=getattr(args, "query", None),
        limit=args.limit,
        include_dialogs=bool(getattr(args, "dialogs", False)),
    )


async def info(tg, args, account) -> dict:
    from tgcli.commands import info as info_cmd

    fetch = info_cmd.fetch_info_full if args.full else info_cmd.fetch_info
    return await fetch(tg, args.chat, account_session=account.session)


async def resolve(tg, args, account) -> dict:
    from tgcli.commands import identity as identity_cmd

    return await identity_cmd.resolve(tg, args.ref, account_session=account.session)


async def media_manifest(tg, args, account) -> dict:
    from tgcli.commands import media_bulk

    return await media_bulk.manifest(
        tg, args.source, kind=args.media_type, since=args.since, limit=args.limit
    )


async def send(tg, args, account) -> dict:
    from tgcli.commands import send as send_cmd

    return await send_cmd.send_message(
        tg,
        args.chat,
        args.text,
        account=account.alias,
        reply_to=args.reply_to,
        file=args.file,
        caption=args.caption,
        topic=args.topic,
        silent=args.silent,
        fmt=args.format or "md",
        schedule=getattr(args, "schedule", None),
        comments_of=getattr(args, "comments_of", None),
        poll=getattr(args, "poll", None),
        poll_options=getattr(args, "poll_options", None),
        poll_multiple=bool(getattr(args, "poll_multiple", False)),
        poll_quiz=bool(getattr(args, "poll_quiz", False)),
        poll_correct=getattr(args, "poll_correct", None),
        poll_public=bool(getattr(args, "poll_public", False)),
    )


async def edit(tg, args, account) -> dict:
    from tgcli.commands import mutate as mutate_cmd

    return await mutate_cmd.edit_message(
        tg,
        args.chat,
        args.message_id,
        args.text,
        account=account.alias,
        fmt=args.format or "plain",
    )


async def delete(tg, args, account) -> dict:
    from tgcli.commands import mutate as mutate_cmd

    return await mutate_cmd.delete_message(
        tg,
        args.chat,
        args.message_id,
        account=account.alias,
    )


async def forward(tg, args, account) -> dict:
    from tgcli.commands import send as send_cmd

    return await send_cmd.forward_message(
        tg,
        args.from_chat,
        args.message_id,
        args.chat,
        account=account.alias,
        copy=args.copy,
        silent=args.silent,
    )


async def clone_init(tg, args, account) -> dict:
    from tgcli.commands import clone as clone_cmd

    return await clone_cmd.init_clone(
        tg,
        args.source,
        account.alias,
        replace=args.replace,
        no_comments=args.no_comments,
        start_clone=args.start_clone,
    )


async def clone_sync(tg, args, account) -> dict:
    from tgcli.clone import sync as sync_clone

    mirror_deletes = bool(getattr(args, "mirror_deletes", False))
    if args.all:
        return await sync_clone.sync_all(
            tg,
            account.alias,
            limit=args.limit,
            posts_first=args.posts_first,
            pins=args.pins,
            mirror_deletes=mirror_deletes,
        )
    return await sync_clone.sync_text(
        tg,
        args.source,
        account.alias,
        limit=args.limit,
        posts_first=args.posts_first,
        pins=args.pins,
        mirror_deletes=mirror_deletes,
    )


async def clone_verify(tg, args, account) -> dict:
    from tgcli.clone import verify as verify_clone

    return await verify_clone.verify_clone(
        tg,
        args.source,
        limit=args.limit,
        hash_media=args.hash_media,
        fast_media=args.fast_media,
        incremental=args.incremental,
    )


async def media_download(tg, args, account) -> dict:
    from tgcli.commands import media as media_cmd, media_bulk

    message_ids_raw = getattr(args, "message_ids", None)
    album = bool(getattr(args, "album", False))
    bulk = bool(
        message_ids_raw
        or getattr(args, "media_type", None)
        or getattr(args, "since", None)
        or getattr(args, "download_limit", None) is not None
    )
    if album and bulk:
        raise PolicyError("do not combine --album with bulk media flags")
    if bulk and args.message_id is not None:
        raise PolicyError("do not pass a single message_id with bulk media flags")
    if getattr(args, "codec", None) is not None and not media_cmd.is_story_link(
        args.source
    ):
        raise PolicyError("--codec applies to story sources only")

    def progress(current: int, total: int | None) -> None:
        output.note(f"downloaded {current}/{total if total is not None else '?'} bytes")

    story = media_cmd.is_story_link(args.source)
    if story and (bulk or album):
        raise PolicyError("story links support single download only")
    if album:
        source = media_cmd.parse_source(args.source, args.message_id)
        return await media_bulk.download_media_album(
            tg,
            source,
            account.alias,
            output=args.output,
            progress=progress,
        )
    if bulk:
        ids = media_bulk.parse_message_ids(message_ids_raw) if message_ids_raw else None
        return await media_bulk.download_media_bulk(
            tg,
            args.source,
            account.alias,
            message_ids=ids,
            kind=getattr(args, "media_type", None),
            since=getattr(args, "since", None),
            limit=getattr(args, "download_limit", None),
            output=args.output,
            progress=progress,
        )
    source = media_cmd.parse_source(args.source, args.message_id)
    return await media_cmd.download_media(
        tg,
        source,
        account.alias,
        output=args.output,
        parallel=args.parallel,
        codec=args.codec,
        progress=progress,
    )


async def chat_join(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.join_chat(tg, args.target, account=account.alias)


async def chat_leave(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.leave_chat(tg, args.chat, account=account.alias)


async def chat_create(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.create_chat(
        tg,
        args.title,
        account=account.alias,
        kind=args.kind,
        about=args.about,
        users=getattr(args, "users", None),
    )


async def chat_edit(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.edit_chat(
        tg,
        args.chat,
        account=account.alias,
        title=args.title,
        about=args.about,
        photo=args.photo,
    )


async def invite_list(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.list_invites(
        tg, args.chat, revoked=bool(args.revoked), limit=args.limit
    )


async def invite_create(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.create_invite(
        tg,
        args.chat,
        account=account.alias,
        title=args.title,
        expire_date=args.expire,
        usage_limit=args.usage_limit,
        request_needed=bool(args.request_needed),
    )


async def invite_revoke(tg, args, account) -> dict:
    from tgcli.commands import chat as chat_cmd

    return await chat_cmd.revoke_invite(tg, args.chat, args.link, account=account.alias)


async def members_list(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.list_members(
        tg,
        args.chat,
        query=args.query,
        admins=bool(args.admins),
        limit=args.limit,
    )


async def members_add(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.add_members(
        tg,
        args.chat,
        list(args.users),
        account=account.alias,
        fwd_limit=args.fwd_limit,
    )


async def members_ban(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.ban_member(
        tg,
        args.chat,
        args.user,
        account=account.alias,
        until=args.until,
        delete_messages=bool(args.delete_messages),
    )


async def members_unban(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.unban_member(
        tg, args.chat, args.user, account=account.alias
    )


async def members_admin_set(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    flags = {
        field: bool(getattr(args, field, False))
        for field in members_cmd.ADMIN_RIGHT_FIELDS
    }
    return await members_cmd.set_admin(
        tg,
        args.chat,
        args.user,
        account=account.alias,
        preset=args.preset,
        flags=flags,
        title=args.title,
    )


async def members_admin_revoke(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.revoke_admin(
        tg, args.chat, args.user, account=account.alias
    )


async def members_requests(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.list_join_requests(tg, args.chat, limit=args.limit)


async def members_approve(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.decide_join_request(
        tg, args.chat, args.user, approved=True, account=account.alias
    )


async def members_reject(tg, args, account) -> dict:
    from tgcli.commands import members as members_cmd

    return await members_cmd.decide_join_request(
        tg, args.chat, args.user, approved=False, account=account.alias
    )


async def dialog_mark_read(tg, args, account) -> dict:
    from tgcli.commands import dialog_state

    return await dialog_state.mark_read(
        tg, args.chat, account=account.alias, max_id=args.max_id
    )


async def dialog_mark_unread(tg, args, account) -> dict:
    from tgcli.commands import dialog_state

    return await dialog_state.mark_unread(tg, args.chat, account=account.alias)


async def dialog_mute(tg, args, account) -> dict:
    from tgcli.commands import dialog_state

    return await dialog_state.mute_dialog(
        tg,
        args.chat,
        account=account.alias,
        until=args.until,
        unmute=bool(args.unmute),
    )


async def dialog_pin(tg, args, account) -> dict:
    from tgcli.commands import dialog_state

    return await dialog_state.pin_dialog(
        tg, args.chat, account=account.alias, unpin=bool(args.unpin)
    )


async def dialog_archive(tg, args, account) -> dict:
    from tgcli.commands import dialog_state

    return await dialog_state.archive_dialog(
        tg, args.chat, account=account.alias, unarchive=bool(args.unarchive)
    )


async def react(tg, args, account) -> dict:
    from tgcli.commands import mutate as mutate_cmd

    return await mutate_cmd.react_message(
        tg,
        args.chat,
        args.message_id,
        account=account.alias,
        emoji=args.emoji,
        big=bool(args.big),
        clear=bool(args.clear),
    )


async def pin(tg, args, account) -> dict:
    from tgcli.commands import mutate as mutate_cmd

    return await mutate_cmd.pin_message(
        tg,
        args.chat,
        args.message_id,
        account=account.alias,
        unpin=bool(args.unpin),
        silent=bool(args.silent),
        oneside=bool(args.oneside),
    )


async def vote(tg, args, account) -> dict:
    from tgcli.commands import mutate as mutate_cmd

    return await mutate_cmd.vote_poll(
        tg,
        args.chat,
        args.message_id,
        args.options,
        account=account.alias,
        by_index=bool(getattr(args, "by_index", False)),
    )


async def bot_click(tg, args, account) -> dict:
    from tgcli.commands import mutate as mutate_cmd

    return await mutate_cmd.click_bot_button(
        tg,
        args.chat,
        args.message_id,
        account=account.alias,
        button_text=args.button,
        index=args.index,
        raw_data=args.data,
        data_hex=getattr(args, "data_hex", None),
    )


async def profile_set(tg, args, account) -> dict:
    from tgcli.commands import profile as profile_cmd

    return await profile_cmd.set_profile(
        tg,
        account=account.alias,
        first_name=args.first_name,
        last_name=args.last_name,
        bio=args.bio,
        username=args.username,
        clear_username=bool(getattr(args, "clear_username", False)),
        photo=args.photo,
    )
