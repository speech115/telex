"""Direct mutations on existing messages: edit, delete, react, pin, vote, bot click."""

from __future__ import annotations

from typing import Any

from telethon import errors as telethon_errors
from telethon.errors import MessageNotModifiedError
from telethon.tl import functions, types

from telex import chatref, markup, safety
from telex.errors import NotFoundError, PolicyError


async def _input_peer(tg, chat: str):
    try:
        return await chatref.resolve_input(tg, chat)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


async def edit_message(
    tg,
    chat: str,
    message_id: int,
    text: str,
    *,
    account: str,
    fmt: str = "plain",
) -> dict:
    body, entities = markup.render(text, fmt)
    peer = await _input_peer(tg, chat)
    safety.append_audit("edit", account, {"chat": chat, "message_id": message_id})
    try:
        message = await tg.edit_message(
            peer,
            message_id,
            body,
            formatting_entities=entities,
            parse_mode=None,
        )
        edited_id = message.id
    except MessageNotModifiedError:
        edited_id = message_id
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    safety.append_audit("edit-result", account, {"message_id": edited_id})
    return {"message_id": edited_id}


async def delete_message(
    tg,
    chat: str,
    message_id: int,
    *,
    account: str,
) -> dict:
    peer = await _input_peer(tg, chat)
    safety.append_audit("delete", account, {"chat": chat, "message_id": message_id})
    try:
        await tg.delete_messages(peer, [message_id], revoke=True)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    safety.append_audit("delete-result", account, {"message_id": message_id})
    return {"message_id": message_id}


async def react_message(
    tg: Any,
    chat: str,
    message_id: int,
    *,
    account: str,
    emoji: str | None = None,
    big: bool = False,
    clear: bool = False,
) -> dict[str, Any]:
    """Set or clear an emoji reaction on a message."""
    peer = await _input_peer(tg, chat)
    safety.append_audit(
        "react",
        account,
        {"chat": chat, "message_id": message_id, "emoji": emoji, "clear": clear},
    )
    reactions: list[types.TypeReaction] = (
        [] if clear else [types.ReactionEmoji(emoticon=emoji or "")]
    )
    await tg(
        functions.messages.SendReactionRequest(
            peer=peer,
            msg_id=message_id,
            big=big or None,
            reaction=reactions,
        )
    )
    safety.append_audit(
        "react-result",
        account,
        {"message_id": message_id, "emoji": None if clear else emoji},
    )
    return {
        "message_id": message_id,
        "emoji": None if clear else emoji,
        "cleared": clear,
    }


async def pin_message(
    tg: Any,
    chat: str,
    message_id: int,
    *,
    account: str,
    unpin: bool = False,
    silent: bool = False,
    oneside: bool = False,
) -> dict[str, Any]:
    """Pin or unpin a message in a chat."""
    peer = await _input_peer(tg, chat)
    safety.append_audit(
        "pin",
        account,
        {
            "chat": chat,
            "message_id": message_id,
            "unpin": unpin,
            "silent": silent,
            "oneside": oneside,
        },
    )
    await tg(
        functions.messages.UpdatePinnedMessageRequest(
            peer=peer,
            id=message_id,
            silent=silent or None,
            unpin=unpin or None,
            pm_oneside=oneside or None,
        )
    )
    status = "unpinned" if unpin else "pinned"
    safety.append_audit(
        "pin-result", account, {"message_id": message_id, "status": status}
    )
    return {"message_id": message_id, "status": status}


def _answer_text(answer: Any) -> str:
    raw = getattr(answer, "text", "")
    text = getattr(raw, "text", raw)
    return str(text or "")


async def vote_poll(
    tg: Any,
    chat: str,
    message_id: int,
    options: list[str],
    *,
    account: str,
    by_index: bool = False,
) -> dict[str, Any]:
    """Vote in a poll by exact option text (or 0-based ASCII index)."""
    peer = await _input_peer(tg, chat)
    message = await tg.get_messages(peer, ids=message_id)
    if message is None:
        raise NotFoundError(f"message not found: {message_id}")
    media = getattr(message, "media", None)
    poll = (
        getattr(media, "poll", None)
        if isinstance(media, types.MessageMediaPoll)
        else None
    )
    if poll is None:
        raise PolicyError(f"message {message_id} does not contain a poll")
    answers = list(getattr(poll, "answers", ()))
    chosen_bytes: list[bytes] = []
    chosen_labels: list[str] = []
    for raw_choice in options:
        matched = None
        if not by_index:
            needle = raw_choice.strip().casefold()
            for answer in answers:
                if _answer_text(answer).strip().casefold() == needle:
                    matched = answer
                    break
        if matched is None and raw_choice.isascii() and raw_choice.isdigit():
            idx = int(raw_choice)
            if 0 <= idx < len(answers):
                matched = answers[idx]
        if matched is None:
            raise NotFoundError(f"poll option not found: {raw_choice!r}")
        if matched.option not in chosen_bytes:
            chosen_bytes.append(matched.option)
            chosen_labels.append(_answer_text(matched))
    safety.append_audit(
        "vote",
        account,
        {"chat": chat, "message_id": message_id, "options": chosen_labels},
    )
    await tg(
        functions.messages.SendVoteRequest(
            peer=peer, msg_id=message_id, options=chosen_bytes
        )
    )
    safety.append_audit(
        "vote-result",
        account,
        {"message_id": message_id, "options": chosen_labels},
    )
    return {"message_id": message_id, "voted": chosen_labels}


def _iter_inline_buttons(message: Any) -> list[Any]:
    markup_obj = getattr(message, "reply_markup", None)
    rows = getattr(markup_obj, "rows", None) or ()
    return [button for row in rows for button in (getattr(row, "buttons", None) or ())]


async def click_bot_button(
    tg: Any,
    chat: str,
    message_id: int,
    *,
    account: str,
    button_text: str | None = None,
    index: int | None = None,
    raw_data: str | None = None,
    data_hex: str | None = None,
) -> dict[str, Any]:
    """Click an inline callback button on a message."""
    peer = await _input_peer(tg, chat)
    selected_text: str | None = None
    callback_data: bytes | None = None

    if data_hex is not None:
        try:
            callback_data = bytes.fromhex(data_hex)
        except ValueError:
            raise PolicyError("bot click --data-hex must be valid hex") from None
    elif raw_data is not None:
        callback_data = raw_data.encode("utf-8")
    else:
        message = await tg.get_messages(peer, ids=message_id)
        if message is None:
            raise NotFoundError(f"message not found: {message_id}")
        buttons = _iter_inline_buttons(message)
        if not buttons:
            raise PolicyError(f"message {message_id} has no inline buttons")
        if index is not None:
            if index < 0 or index >= len(buttons):
                raise NotFoundError(
                    f"button index {index} out of range (0..{len(buttons) - 1})"
                )
            chosen = buttons[index]
        else:
            needle = (button_text or "").strip().casefold()
            exact = [
                btn
                for btn in buttons
                if str(getattr(btn, "text", "")).strip().casefold() == needle
            ]
            matches = (
                exact
                if exact
                else [
                    btn
                    for btn in buttons
                    if needle in str(getattr(btn, "text", "")).casefold()
                ]
            )
            if not matches:
                raise NotFoundError(f"inline button not found: {button_text!r}")
            if len(matches) > 1:
                labels = [str(getattr(btn, "text", "")) for btn in matches]
                raise PolicyError(
                    f"ambiguous button {button_text!r}: matches {labels}; pass --index"
                )
            chosen = matches[0]
        selected_text = str(getattr(chosen, "text", ""))
        btn_type = getattr(chosen, "type", None)
        btn_url = getattr(chosen, "url", None) or getattr(btn_type, "url", None)
        if isinstance(btn_url, str) and btn_url:
            return {
                "message_id": message_id,
                "button": selected_text,
                "kind": "url",
                "callback_url": btn_url,
            }
        if getattr(chosen, "requires_password", False) or getattr(
            btn_type, "requires_password", False
        ):
            raise PolicyError(
                f"button {selected_text!r} requires 2FA password confirmation"
            )
        data = getattr(chosen, "data", None)
        if not isinstance(data, bytes):
            data = getattr(btn_type, "data", None)
        if not isinstance(data, bytes):
            kind_name = type(btn_type if btn_type is not None else chosen).__name__
            raise PolicyError(
                f"button {selected_text!r} is not a callback button ({kind_name})"
            )
        callback_data = data

    safety.append_audit(
        "bot-click",
        account,
        {"chat": chat, "message_id": message_id, "button": selected_text},
    )
    try:
        answer = await tg(
            functions.messages.GetBotCallbackAnswerRequest(
                peer=peer, msg_id=message_id, data=callback_data
            )
        )
    except telethon_errors.BotResponseTimeoutError:
        safety.append_audit(
            "bot-click-result",
            account,
            {"message_id": message_id, "status": "timeout"},
        )
        return {
            "message_id": message_id,
            "button": selected_text,
            "status": "timeout",
        }
    result: dict[str, Any] = {
        "message_id": message_id,
        "button": selected_text,
        "status": "ok",
        "callback_message": getattr(answer, "message", None),
        "alert": bool(getattr(answer, "alert", False)),
        "callback_url": getattr(answer, "url", None),
    }
    safety.append_audit(
        "bot-click-result",
        account,
        {"message_id": message_id, "status": "ok", "alert": result["alert"]},
    )
    return result
