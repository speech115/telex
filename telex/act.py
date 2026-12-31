import contextlib
import inspect

from telethon import errors, utils
from telethon.tl import functions as f
from telethon.tl import types as t

from . import api
from .api import when
from .view import brief, essence, poll, sort

DULL = {"settings", "notify_settings", "bot_info", "pts", "available_reactions", "usernames",
        "stories_max_id", "participants", "exported_invite", "can_pin_message", "stickerset",
        "emoji_status", "profile_color", "video_calls_available", "phone_calls_available",
        "read_inbox_max_id", "read_outbox_max_id", "default_banned_rights", "theme"}  # fmt: skip
FOREVER = 2**31 - 1
MOD = ("ban_users", "delete_messages", "pin_messages", "invite_users")
FULL = (*MOD, "change_info", "manage_call", "manage_topics", "add_admins")


def many(value) -> list:
    return value if isinstance(value, list) else [value]


def shown(m) -> dict:
    return brief(m) if m else {}


def is_channel(chat) -> bool:
    return isinstance(chat, t.InputPeerChannel)


async def edit(a, chat, message_id: int, text: str, format: str = ""):
    try:
        row = shown(await a.edit_message(chat, message_id, text, parse_mode=format or None))
        if row:
            a.log.add([row], live=True)
        return row
    except errors.MessageNotModifiedError:
        row = shown(await a.get_messages(chat, ids=message_id))
        if row:
            a.log.add([row], live=True)
        return row | {"note": "it says exactly this already"}


async def delete(a, chat, message_id: int | list, only_for_me: bool = False):
    if only_for_me and is_channel(chat):
        raise api.Refused("in a channel or supergroup a message is deleted for everyone or not at all")
    done = await a.delete_messages(chat, many(message_id), revoke=not only_for_me)
    here = await a.marked(chat)
    a.gone(many(message_id), here if here < 0 else None)  # Telegram tells everyone but the one who did it
    return {"deleted": sum(r.pts_count for r in done)}


async def forward(a, chat, message_id: int | list, to: str, copy: bool = False,
                  silent: bool = False):  # fmt: skip
    ids = many(message_id)
    sent = await a.forward_messages(await a.get_input_entity(to), ids, chat,
                                    drop_author=copy, silent=silent)  # fmt: skip
    lost = [i for i, m in zip(ids, sent, strict=True) if not m]
    sent_rows = [brief(m) for m in sent if m]
    if sent_rows:
        a.log.add(sent_rows, live=True)
        for m in sent:
            if m and (m.chat_id not in a.latest or m.id > a.latest[m.chat_id][1]):
                a.latest[m.chat_id] = (m.date, m.id, True)
                a.waits[m.chat_id] = False
    if not lost:
        return {"sent": sent_rows}
    gone = []
    with contextlib.suppress(errors.RPCError, OSError):
        there = await a.get_messages(chat, ids=lost)
        gone = [i for i, m in zip(lost, there, strict=True) if not m]
    unsure = [i for i in lost if i not in gone]
    return {"sent": sent_rows} | ({"not_sent_missing_there": gone} if gone else {}) | (
        {"not_confirmed_check_the_chat": unsure} if unsure else {})


async def react(a, chat, message_id: int, emoji: str = "", big: bool = False):
    """no emoji: take the reaction back"""
    kind = t.ReactionCustomEmoji(int(emoji)) if emoji.isdigit() else t.ReactionEmoji(emoji)
    await a(f.messages.SendReactionRequest(chat, message_id, big=big,
                                           reaction=[kind] if emoji else []))  # fmt: skip


async def pin(a, chat, message_id: int, silent: bool = False, only_for_me: bool = False):
    if only_for_me and await a.marked(chat) < 0:
        raise api.Refused("in a group or channel a message is pinned for everyone")
    await a(f.messages.UpdatePinnedMessageRequest(chat, message_id, silent=silent,
                                                  pm_oneside=only_for_me))  # fmt: skip


async def unpin(a, chat, message_id: int):
    await a(f.messages.UpdatePinnedMessageRequest(chat, message_id, unpin=True))


async def vote(a, chat, message_id: int, answers: list):
    """answers: their texts, or their numbers from 0"""
    m = await one(a, chat, message_id, t.MessageMediaPoll, "poll")
    texts = [x.text.text for x in m.media.poll.answers]
    picked = [x if isinstance(x, int) else texts.index(x) if x in texts else -1 for x in answers]
    if not all(0 <= i < len(texts) for i in picked):
        raise api.Refused("no such answer in this poll", {"answers": texts})
    options = [m.media.poll.answers[i].option for i in picked]
    await a(f.messages.SendVoteRequest(chat, message_id, options))
    updated = await a.get_messages(chat, ids=message_id)
    if updated:
        a.log.add([brief(updated)], live=True)
    return poll(updated.media)


async def new_poll(a, chat, question: str, answers: list, multiple: bool = False,
                   public: bool = False, correct: int | None = None):  # fmt: skip
    """correct: number from 0, makes it a quiz"""
    def said(s):
        return t.TextWithEntities(s, [])

    body = t.Poll(id=0, question=said(question), hash=0, multiple_choice=multiple,
                  public_voters=public, quiz=correct is not None,
                  answers=[t.PollAnswer(said(x), bytes([i])) for i, x in enumerate(answers)])  # fmt: skip
    right = None if correct is None else [correct]
    return shown(await a.send_message(chat, file=t.InputMediaPoll(body, correct_answers=right)))


async def click(a, chat, message_id: int, button: str = "", number: int | None = None):
    """a bot's button by its label, or by number from 0"""
    m = await one(a, chat, message_id, object, "message")
    labels = [b.text for row in await m.get_buttons() or () for b in row]
    if number is None:
        if labels.count(button) != 1:
            raise api.Refused("not the label of one button", {"buttons": labels})
        number = labels.index(button)
    answer = await m.click(number)
    return {"answer": essence(answer)}


async def mark_read(a, chat):
    await a.send_read_acknowledge(chat)


async def mark_unread(a, chat):
    await a(f.messages.MarkDialogUnreadRequest(t.InputDialogPeer(chat), unread=True))


async def mute(a, chat, until: str = ""):
    """no `until`: forever"""
    end = when(until) if until else api.datetime.fromtimestamp(FOREVER, api.UTC)
    await a(f.account.UpdateNotifySettingsRequest(
        t.InputNotifyPeer(chat), t.InputPeerNotifySettings(mute_until=end)))  # fmt: skip


async def unmute(a, chat):
    await a(f.account.UpdateNotifySettingsRequest(
        t.InputNotifyPeer(chat),
        t.InputPeerNotifySettings(mute_until=api.datetime.fromtimestamp(0, api.UTC))))  # fmt: skip


async def pin_chat(a, chat, on: bool = True):
    await a(f.messages.ToggleDialogPinRequest(t.InputDialogPeer(chat), pinned=on))


async def archive(a, chat, on: bool = True):
    await a.edit_folder(chat, 1 if on else 0)


async def join(a, link: str):
    """a public @name, or an invite link"""
    name, invited = utils.parse_username(link)
    if name and invited:
        got = await a(f.messages.ImportChatInviteRequest(name))
    else:
        got = await a(f.channels.JoinChannelRequest(await a.get_input_entity(link)))
    return chats_in(a, got)


async def leave(a, chat):
    if isinstance(chat, t.InputPeerUser | t.InputPeerSelf):
        raise api.Refused("a private chat cannot be left; deleting it is not offered here")
    if is_channel(chat):
        await a.delete_dialog(chat)
    else:  # there delete_dialog would delete the owner's copy of the history too
        await a(f.messages.DeleteChatUserRequest(chat.chat_id, t.InputUserSelf()))


async def create(a, title: str, kind: str = "channel", about: str = "", users: list = ()):  # pyright: ignore[reportArgumentType]
    """kind: channel, supergroup or group"""
    who = [await a.get_input_entity(u) for u in users]
    if kind == "group":
        got = await a(f.messages.CreateChatRequest(users=who, title=title))
        out = [m.user_id for m in getattr(got, "missing_invitees", None) or ()]
        return chats_in(a, got.updates) | ({"could_not_add": out} if out else {})
    if kind not in ("channel", "supergroup"):
        raise api.Refused("kind is channel, supergroup or group")
    got = await a(f.channels.CreateChannelRequest(title, about, broadcast=kind == "channel",
                                                  megagroup=kind == "supergroup"))  # fmt: skip
    made = chats_in(a, got)
    if who:
        try:
            made |= await add(a, await a.get_input_entity(made["chats"][0]["id"]), users)
        except errors.RPCError as e:
            made["people_not_added"] = f"{e}; the chat is made, use `add`"
    return made


async def rename(a, chat, title: str = "", about: str | None = None, photo: dict | None = None):
    """what is left out stays; photo: a file as in `send`"""
    new = t.InputChatUploadedPhoto(file=await a.uploaded(photo)) if photo else None
    if title and is_channel(chat):
        await a(f.channels.EditTitleRequest(chat, title))
    elif title:
        await a(f.messages.EditChatTitleRequest(chat.chat_id, title))
    if about is not None:
        await a(f.messages.EditChatAboutRequest(chat, about))
    if new:
        await a(f.channels.EditPhotoRequest(chat, new) if is_channel(chat)
                else f.messages.EditChatPhotoRequest(chat.chat_id, new))  # fmt: skip


async def invite(a, chat, title: str = "", until: str = "", uses: int | None = None,
                 by_request: bool = False):  # fmt: skip
    """makes a link"""
    return essence(await a(f.messages.ExportChatInviteRequest(
        chat, title=title or None, expire_date=when(until) if until else None, usage_limit=uses,
        request_needed=by_request)))  # fmt: skip


async def revoke_invite(a, chat, link: str):
    await a(f.messages.EditExportedChatInviteRequest(chat, link, revoked=True))


async def add(a, chat, users: list):
    missing = []
    for user in [await a.get_input_entity(u) for u in many(users)]:
        got = await a(f.channels.InviteToChannelRequest(chat, [user]) if is_channel(chat)
                      else f.messages.AddChatUserRequest(chat.chat_id, user, 100))  # fmt: skip
        missing += [m.user_id for m in getattr(got, "missing_invitees", ())]
    return {"could_not_add": missing}


async def ban(a, chat, user: str, until: str = "", delete_messages: bool = False):
    who = await a.get_input_entity(user)
    if not is_channel(chat):  # a basic group keeps no list of the banned
        if until:
            raise api.Refused("a basic group can only remove a person, not for a time")
        await a(f.messages.DeleteChatUserRequest(chat.chat_id, who, revoke_history=delete_messages))
        if delete_messages:
            a.log.invalidate(await a.marked(chat))
        return
    await a.edit_permissions(chat, who, when(until) if until else None, view_messages=False)
    if delete_messages:
        await a(f.channels.DeleteParticipantHistoryRequest(chat, who))
        a.log.invalidate(await a.marked(chat))


async def unban(a, chat, user: str):
    await a.edit_permissions(chat, await a.get_input_entity(user))


async def admin(a, chat, user: str, rights: str | list = "mod", title: str = ""):
    """rights: mod, full, none, or a list such as ["post_messages", "pin_messages"]"""
    named = {"mod": MOD, "full": FULL, "none": ()}
    if isinstance(rights, str) and rights not in named:
        raise api.Refused(f"rights: {list(named)} or a list")
    wanted = dict.fromkeys(named[rights] if isinstance(rights, str) else rights, True)
    if rights == "full" and is_channel(chat) and not (await a.get_entity(chat)).megagroup:
        wanted |= {"post_messages": True, "edit_messages": True}
    if not is_channel(chat):  # a basic group knows only admin or not
        await a(f.messages.EditChatAdminRequest(chat.chat_id, await a.get_input_entity(user),
                                                is_admin=bool(wanted)))  # fmt: skip
        return
    await a(f.channels.EditAdminRequest(chat, await a.get_input_entity(user),
                                        t.ChatAdminRights(**wanted), title))  # fmt: skip


async def answer_request(a, chat, user: str, approve: bool):
    """a person asking to join"""
    who = await a.get_input_entity(user)
    await a(f.messages.HideChatJoinRequestRequest(chat, who, approved=approve))


async def profile(a, first_name: str | None = None, last_name: str | None = None,
                  about: str | None = None, username: str | None = None,
                  photo: dict | None = None):  # fmt: skip
    """what is left out stays; username "" removes it"""
    if (first_name, last_name, about) != (None,) * 3:
        await a(f.account.UpdateProfileRequest(first_name, last_name, about))
    if username is not None:
        await a(f.account.UpdateUsernameRequest(username.removeprefix("@")))
    if photo:
        await a(f.photos.UploadProfilePhotoRequest(file=await a.uploaded(photo)))


async def members(a, chat, who: str, query: str, limit: int) -> dict:
    kind = t.ChannelParticipantsAdmins() if who == "admins" else None
    rows = []
    found = await a.get_participants(chat, limit, search=query, filter=kind)
    for u in found:
        a._learn(u)
        role = essence(getattr(u, "participant", None)) or {}
        kind_ = type(getattr(u, "participant", None)).__name__
        rows.append({"id": u.id, "name": utils.get_display_name(u), "username": u.username,
                     "bot": u.bot, "role": "owner" if "Creator" in kind_ else
                     "admin" if "Admin" in kind_ else None, "title": role.get("rank")})  # fmt: skip
    return some(who, [{k: v for k, v in row.items() if v} for row in rows],
                found.total if not (kind or query) or len(rows) >= limit else None)  # the total is of everybody


def some(what: str, rows: list, total: int | None) -> dict:
    more = {"more": f"{len(rows)} of {total}: raise `limit` or ask by `query`"} if (total or 0) > len(rows) else {}
    return more | {what: rows}


def role(who) -> str:
    if isinstance(who, t.User):
        return ""
    if getattr(who, "creator", False):
        return "creator"
    if getattr(who, "admin_rights", None):
        return "admin"
    return "left" if getattr(who, "left", False) else "member"


async def about(a, chat, what: str, query: str, message_id: int, limit: int) -> dict:
    if what in ("members", "admins"):
        return await members(a, chat, what, query, limit)
    if what == "requests":
        r = await a(f.messages.GetChatInviteImportersRequest(
            chat, None, t.InputUserEmpty(), limit, requested=True, q=query or None))  # fmt: skip
        names = {u.id: utils.get_display_name(u) for u in r.users}
        rows = [essence(x) | {"name": names.get(x.user_id)} for x in r.importers]
        return some(what, rows, r.count)
    if what == "invites":
        r = await a(f.messages.GetExportedChatInvitesRequest(chat, t.InputUserSelf(), limit))
        return some(what, essence(r.invites) or [], r.count)
    if what == "read_by":
        if isinstance(chat, t.InputPeerUser):
            return {what: essence(await a(f.messages.GetOutboxReadDateRequest(chat, message_id)))}
        r = await a(f.messages.GetMessageReadParticipantsRequest(chat, message_id))
        return {what: essence(r)}
    if what != "info":
        raise api.Refused("what is info, members, admins, requests, invites or read_by")
    if isinstance(chat, t.InputPeerUser | t.InputPeerSelf):
        r = await a(f.users.GetFullUserRequest(chat))  # pyright: ignore[reportArgumentType] - Telethon turns it into an InputUser
        full, near = r.full_user, r.users[0]
    elif is_channel(chat):
        r = await a(f.channels.GetFullChannelRequest(chat))
        full, near = r.full_chat, next(c for c in r.chats if c.id == chat.channel_id)
    else:
        r = await a(f.messages.GetFullChatRequest(chat.chat_id))
        full, near = r.full_chat, r.chats[0]
    a._learn(near)
    about = {"kind": sort(near), "role": role(near)}
    return {k: v for k, v in about.items() if v} | {k: v for k, v in (essence(full) | essence(near)).items() if k not in DULL}


ACTIONS = {fn.__name__: fn for fn in (
    edit, delete, forward, react, pin, unpin, vote, new_poll, click, mark_read, mark_unread, mute,
    unmute, pin_chat, archive, join, leave, create, rename, invite, revoke_invite, add, ban, unban,
    admin, answer_request, profile)}  # fmt: skip


async def one(a, chat, message_id: int, media: type, what: str):
    m = await a.get_messages(chat, ids=message_id)
    if not m or not isinstance(m.media, media):
        raise api.Refused(f"no such {what}")
    return m


async def belongs(a, chat, message_id) -> None:
    """Outside channels ids are shared by all chats of an account, and Telegram takes any of them."""
    if message_id is None or is_channel(chat):
        return
    ids = many(message_id)
    found = await a.get_messages(chat, ids=ids)
    if lost := [i for i, m in zip(ids, found, strict=True) if not m]:
        raise api.Refused(f"nothing was changed: not in this chat: {', '.join(map(str, lost))}")


def chats_in(a, updates) -> dict:
    found = getattr(updates, "chats", None) or []
    for chat in found:
        a._learn(chat)
    return {"chats": [{"id": utils.get_peer_id(c), "name": c.title} for c in found]}


def takes(fn) -> dict[str, inspect.Parameter]:
    return {k: p for k, p in inspect.signature(fn).parameters.items() if k != "a"}


def usage(name: str, *, compact: bool = False) -> str:
    params = takes(ACTIONS[name])
    items = [(k, p) for k, p in params.items() if not (compact and k == "chat")]
    parts = [k if p.default is p.empty else f"{k}?" for k, p in items]
    note = f" - {ACTIONS[name].__doc__}" if ACTIONS[name].__doc__ else ""
    return f"{name}({','.join(parts) if compact else ', '.join(parts)}){note}"


def manual(*, compact: bool = False) -> str:
    if not compact:
        return "\n".join(map(usage, ACTIONS))
    no_chat = [n for n in ACTIONS if "chat" not in takes(ACTIONS[n])]
    lines = [usage(n, compact=True) for n in ACTIONS]
    return f"All except {'/'.join(no_chat)} take chat. " + "; ".join(lines)


async def act(a, name: str, args: dict) -> dict:
    if name not in ACTIONS:
        raise api.Refused(f"actions: {', '.join(ACTIONS)}")
    known = takes(ACTIONS[name])
    lacking = [k for k, p in known.items() if p.default is p.empty and k not in args]
    if lacking or set(args) - set(known):
        raise api.Refused(f"use {usage(name)}")
    if "chat" in args:
        args = args | {"chat": await a.get_input_entity(args["chat"])}
        if name not in ("vote", "click"):  # they look at the message themselves
            await belongs(a, args["chat"], args.get("message_id"))
    done = await ACTIONS[name](a, **args)
    return {"done": name} | (done or {})
