"""The owner confirms each write in a form the client shows (MCP elicitation).

Only for a 2026-07-28 request whose client declares form elicitation: the write
tool first returns an InputRequiredResult showing what will happen, and runs
only when the client resumes with the owner's acceptance. Every other client
(2025-11-25, ChatGPT, Grok, no elicitation capability) runs directly.

Set ``TG_MCP_ELICITATION=0`` (or ``false``/``no``/``off``) to disable server-side
elicitation when the client confirms writes natively (e.g. Claude Duet with
``Always ask`` tool permissions).
"""

import asyncio
import hashlib
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp_types.version import is_version_at_least
from pydantic import BaseModel, Field

from . import outbox, untrusted

MAX_TEXT = 1500
SUMMARY_TTL_S = 300
MAX_CACHED_SUMMARIES = 256
_summary_cache: dict[tuple[Any, ...], tuple[float, str, tuple[str, ...]]] = {}
_UNSET: Any = ...


class Approval(BaseModel):
    confirm: bool = Field(True, title="Да, выполнить")


def asks(ctx: Context) -> bool:
    """Whether request elicits (>= 2026-07-28 and form elicitation, bare `{}` ok)."""
    if os.environ.get("TG_MCP_ELICITATION", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return False
    version = ctx.protocol_version
    if version is None or not is_version_at_least(version, "2026-07-28"):
        return False
    elicitation = (
        ctx.client_capabilities.elicitation if ctx.client_capabilities else None
    )
    return elicitation is not None and (
        elicitation.form is not None or elicitation.url is None
    )


def _text(text: str, limit: int = MAX_TEXT) -> str:
    """Neutralize invisible/bidi chars deterministically across elicitation rounds."""
    text = untrusted.neutralize(text)
    return (
        text
        if len(text) <= limit
        else text[:limit] + f"… (+{len(text) - limit} символов)"
    )


def _inline(text: str, limit: int = 120) -> str:
    """Single-line neutralized label so names or captions cannot spoof card lines."""
    cleaned = re.sub(r"\s+", " ", untrusted.neutralize(text)).strip()
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def _format_duration(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    total = max(1, round(value))
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return (
        f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
    )


def _format_size(value: Any) -> str | None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    if value < 1024:
        return f"{value} Б"
    for unit, scale in (("КБ", 1024), ("МБ", 1024**2), ("ГБ", 1024**3)):
        if value < scale * 1024 or unit == "ГБ":
            formatted = f"{value / scale:.1f}".removesuffix(".0")
            return f"{formatted} {unit}"
    return f"{value} Б"


def _media_label(message: dict | None) -> str | None:
    if not isinstance(message, dict):
        return None
    kind = message.get("media_kind")
    raw_info = message.get("media_info")
    info: dict[Any, Any] = raw_info if isinstance(raw_info, dict) else {}
    dur = _format_duration(info.get("duration"))
    size = _format_size(info.get("size"))
    raw_name = info.get("name")
    name = _inline(str(raw_name), 60) if raw_name else None
    mime = str(info.get("mime") or "").casefold()

    if kind == "video_note":
        return f"кружок ({dur})" if dur else "кружок"
    if kind == "voice":
        return f"голосовое ({dur})" if dur else "голосовое"
    if kind == "photo":
        return "фото"
    if kind == "video":
        return f"видео ({dur})" if dur else "видео"
    if kind == "audio":
        parts = [
            part
            for part in (f"«{name}»" if name else None, f"({dur})" if dur else None)
            if part
        ]
        return "аудио" + (" " + " ".join(parts) if parts else "")
    if kind == "document":
        if mime in ("image/webp", "application/x-tgsticker") or (
            name and name.casefold().endswith((".tgs", ".webp"))
        ):
            return "стикер"
        parts = [
            part
            for part in (f"«{name}»" if name else None, f"({size})" if size else None)
            if part
        ]
        return "файл" + (" " + " ".join(parts) if parts else "")
    if kind is None:
        raw_media = message.get("media")
        if raw_media == "MessageMediaPoll":
            return "опрос"
        if raw_media == "MessageMediaContact":
            return "контакт"
        if raw_media in ("MessageMediaGeo", "MessageMediaGeoLive", "MessageMediaVenue"):
            return "геолокацию"
    return None


def _reply_snippet(message: dict | None) -> str | None:
    if not isinstance(message, dict):
        return None
    media = _media_label(message)
    body = _inline(str(message.get("text") or ""), 80)
    if media and body:
        return f"{media} «{body}»"
    if media:
        return media
    if body:
        return f"«{body}»"
    return None


def _cache_get(key: tuple[Any, ...]) -> tuple[str, tuple[str, ...]] | None:
    now = time.time()
    entry = _summary_cache.get(key)
    if entry is None:
        return None
    until, summary, refs = entry
    if until < now:
        _summary_cache.pop(key, None)
        return None
    return summary, refs


def _cache_put(key: tuple[Any, ...], summary: str, refs: tuple[str, ...] = ()) -> None:
    now = time.time()
    for expired in [k for k, (until, _, _) in _summary_cache.items() if until < now]:
        _summary_cache.pop(expired, None)
    if len(_summary_cache) >= MAX_CACHED_SUMMARIES:
        oldest = min(_summary_cache, key=lambda k: _summary_cache[k][0])
        _summary_cache.pop(oldest, None)
    _summary_cache[key] = (now + SUMMARY_TTL_S, summary, refs)


def consume_bound_refs(key: tuple[Any, ...]) -> tuple[str, ...] | None:
    """Return and clear the resolved peer refs pinned during elicitation preview."""
    entry = _summary_cache.pop(key, None)
    if entry is None:
        return None
    until, _, refs = entry
    if until < time.time() or not refs:
        return None
    return refs


def send_key(
    acct: str,
    chat: str,
    text: str,
    reply_to: int | None,
    topic: int | None,
    silent: bool,
    file_url: str | None,
    file_content: str | None,
    file_name: str | None,
) -> tuple[Any, ...]:
    content_hash = (
        hashlib.sha256(file_content.encode()).hexdigest()
        if file_content is not None
        else None
    )
    return (
        "send",
        acct,
        chat,
        text,
        reply_to,
        topic,
        silent,
        file_url,
        content_hash,
        file_name,
    )


def edit_key(acct: str, chat: str, message_id: int, text: str) -> tuple[Any, ...]:
    return ("edit", acct, chat, message_id, text)


def delete_key(acct: str, chat: str, message_id: int) -> tuple[Any, ...]:
    return ("delete", acct, chat, message_id)


def forward_key(
    acct: str,
    from_chat: str,
    message_id: int,
    to_chat: str,
    copy: bool,
    silent: bool,
) -> tuple[Any, ...]:
    return ("forward", acct, from_chat, message_id, to_chat, copy, silent)


def send_summary(
    chat: str,
    text: str = "",
    *,
    reply_to: int | None = None,
    reply_to_preview: str | None = None,
    topic: int | None = None,
    silent: bool = False,
    file_url: str | None = None,
    file_content: str | None = None,
    file_name: str | None = None,
    account: str | None = None,
) -> str:
    has_file = bool(file_url) or file_content is not None
    lines = ["Отправить файл?" if has_file else "Отправить сообщение?"]
    if account:
        lines.append(f"Аккаунт: {_inline(account, 64)}")
    lines.append(f"Кому: {_inline(chat)}")
    if reply_to_preview:
        lines.append(f"В ответ на: {_inline(reply_to_preview, 140)}")
    elif reply_to:
        lines.append("В ответ на сообщение")
    if topic:
        lines.append(f"Тема форума: {topic}")
    if silent:
        lines.append("Без звука")
    if file_url:
        if file_name:
            lines.append(
                f"Файл: {_inline(file_name, 80)} (по ссылке {_inline(file_url, 200)})"
            )
        else:
            lines.append(f"Файл по ссылке: {_inline(file_url, 200)}")
    elif file_content is not None:
        size = _format_size(len(file_content.encode()))
        lines.append(f"Файл: {_inline(file_name or 'file', 80)} ({size})")
    if text:
        lines += ["Подпись:" if has_file else "Текст:", _text(text)]
    return "\n".join(lines)


def edit_summary(
    chat: str,
    text: str,
    *,
    old_message: dict | None = None,
    account: str | None = None,
) -> str:
    media = _media_label(old_message)
    title = f"Изменить подпись ({media})?" if media else "Изменить сообщение?"
    lines = [title]
    if account:
        lines.append(f"Аккаунт: {_inline(account, 64)}")
    lines.append(f"Чат: {_inline(chat)}")
    old_text = (
        str(old_message.get("text") or "") if isinstance(old_message, dict) else ""
    )
    if old_text:
        lines += ["Было:", _text(old_text, 400)]
    lines += ["Станет:" if old_text else "Новый текст:", _text(text)]
    return "\n".join(lines)


def delete_summary(
    chat: str,
    *,
    message: dict | None = None,
    account: str | None = None,
) -> str:
    media = _media_label(message)
    what = media or "сообщение"
    lines = [f"Удалить {what} у всех?"]
    if account:
        lines.append(f"Аккаунт: {_inline(account, 64)}")
    lines.append(f"Чат: {_inline(chat)}")
    body = str(message.get("text") or "") if isinstance(message, dict) else ""
    if body:
        lines += ["Подпись:" if media else "Текст:", _text(body, 400)]
    lines.append("Это нельзя отменить.")
    return "\n".join(lines)


def forward_summary(
    from_chat: str,
    to_chat: str,
    *,
    copy: bool = False,
    silent: bool = False,
    message: dict | None = None,
    account: str | None = None,
) -> str:
    media = _media_label(message)
    what = media or "сообщение"
    title = f"Отправить {what} без «Переслано от»?" if copy else f"Переслать {what}?"
    lines = [title]
    if account:
        lines.append(f"Аккаунт: {_inline(account, 64)}")
    from_label = _inline(from_chat)
    to_label = _inline(to_chat)
    lines.append(f"Откуда: {from_label}")
    sender = None
    if isinstance(message, dict) and isinstance(message.get("from"), dict):
        raw_sender = message["from"].get("name") or message["from"].get("username")
        if raw_sender:
            sender = _inline(str(raw_sender), 80)
    if sender and sender.casefold() != from_label.casefold():
        lines.append(f"Автор: {sender}")
    lines.append(f"Кому: {to_label}")
    if silent:
        lines.append("Без звука")
    body = str(message.get("text") or "") if isinstance(message, dict) else ""
    if body:
        lines += ["Подпись:" if media else "Текст:", _text(body, 400)]
    return "\n".join(lines)


async def _elicit_cached(
    ctx: Context,
    key: tuple[Any, ...],
    build: Callable[[], Awaitable[tuple[str, tuple[str, ...]]]],
) -> Elicit[Approval]:
    if ctx.request_state is not None:
        cached = _cache_get(key)
        if cached is not None:
            return Elicit(cached[0], Approval)
    summary, refs = await build()
    _cache_put(key, summary, refs)
    return Elicit(summary, Approval)


async def _ask_send(
    chat: str,
    text: str = "",
    reply_to: int | None = None,
    silent: bool = False,
    topic: int | None = None,
    file_url: str | None = None,
    file_content: str | None = None,
    file_name: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    if not asks(ctx):
        return None
    if file_url:
        try:
            outbox.check_url(file_url)
        except outbox.OutboxError as exc:
            raise ToolError(str(exc)) from None
    from . import tools

    acct = tools._resolve_account(account)
    key = send_key(
        acct, chat, text, reply_to, topic, silent, file_url, file_content, file_name
    )

    async def build() -> tuple[str, tuple[str, ...]]:
        chat_label, ref = await tools.describe_chat(
            chat, strict=True, account=acct, resolve_remote=(reply_to is None)
        )
        reply_preview = None
        if reply_to is not None:
            reply_msg, dialog_title = await tools.fetch_message_snapshot(
                ref, reply_to, account=acct
            )
            reply_preview = _reply_snippet(reply_msg)
            if dialog_title and tools.REF.match(chat_label):
                chat_label = dialog_title
        return (
            send_summary(
                chat_label,
                text,
                reply_to=reply_to,
                reply_to_preview=reply_preview,
                topic=topic,
                silent=silent,
                file_url=file_url,
                file_content=file_content,
                file_name=file_name,
                account=acct if acct != tools.ACCOUNT else None,
            ),
            (ref,) if ref is not None else (),
        )

    return await _elicit_cached(ctx, key, build)


async def _ask_message_action(
    ctx: Context,
    chat: str,
    message_id: int,
    account: str | None,
    key: tuple[Any, ...],
    render: Callable[[str, dict[str, Any] | None, str | None], str],
) -> Elicit[Approval] | None:
    if not asks(ctx):
        return None
    from . import tools

    acct = tools._resolve_account(account)

    async def build() -> tuple[str, tuple[str, ...]]:
        chat_label, ref = await tools.describe_chat(
            chat, strict=True, account=acct, resolve_remote=False
        )
        msg, dialog_title = await tools.fetch_message_snapshot(
            ref, message_id, account=acct
        )
        if dialog_title and tools.REF.match(chat_label):
            chat_label = dialog_title
        return render(chat_label, msg, acct if acct != tools.ACCOUNT else None), (
            (ref,) if ref is not None else ()
        )

    return await _elicit_cached(ctx, key, build)


async def _ask_edit(
    chat: str,
    message_id: int,
    text: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    return await _ask_message_action(
        ctx,
        chat,
        message_id,
        account,
        edit_key(acct, chat, message_id, text),
        lambda label, msg, shown: edit_summary(
            label, text, old_message=msg, account=shown
        ),
    )


async def _ask_delete(
    chat: str,
    message_id: int,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    return await _ask_message_action(
        ctx,
        chat,
        message_id,
        account,
        delete_key(acct, chat, message_id),
        lambda label, msg, shown: delete_summary(label, message=msg, account=shown),
    )


async def _ask_forward(
    from_chat: str,
    message_id: int,
    to_chat: str,
    copy: bool = False,
    silent: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    if not asks(ctx):
        return None
    from . import tools

    acct = tools._resolve_account(account)
    key = forward_key(acct, from_chat, message_id, to_chat, copy, silent)

    async def build() -> tuple[str, tuple[str, ...]]:
        (from_label, from_ref), (to_label, to_ref) = await asyncio.gather(
            tools.describe_chat(from_chat, account=acct, resolve_remote=False),
            tools.describe_chat(to_chat, strict=True, account=acct),
        )
        msg, dialog_title = await tools.fetch_message_snapshot(
            from_ref, message_id, account=acct
        )
        if dialog_title and tools.REF.match(from_label):
            from_label = dialog_title
        return (
            forward_summary(
                from_label,
                to_label,
                copy=copy,
                silent=silent,
                message=msg,
                account=acct if acct != tools.ACCOUNT else None,
            ),
            (from_ref, to_ref) if from_ref is not None and to_ref is not None else (),
        )

    return await _elicit_cached(ctx, key, build)


SendApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_send)]
EditApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_edit)]
DeleteApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_delete)]
ForwardApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_forward)]


async def _elicit_simple(
    ctx: Context, title: str, details: list[tuple[str, Any]], account: str | None
) -> Elicit[Approval] | None:
    if not asks(ctx):
        return None
    from . import tools

    acct = tools._resolve_account(account)
    lines = [title]
    if acct != tools.ACCOUNT:
        lines.append(f"Аккаунт: {_inline(acct, 64)}")
    for label, value in details:
        if value is not None and value != "" and value is not False:
            lines.append(f"{label}: {_inline(str(value), 160)}")
    return Elicit("\n".join(lines), Approval)


async def _ask_chat(
    action: str,
    chat: str | None = None,
    target: str | None = None,
    title: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx,
        f"Выполнить chat {action}?",
        [("Чат", chat), ("Цель", target), ("Название", title)],
        account,
    )


async def _ask_invite(
    action: str,
    chat: str,
    link: str | None = None,
    title: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx,
        f"Выполнить invite {action}?",
        [("Чат", chat), ("Ссылка", link), ("Название", title)],
        account,
    )


async def _ask_member_action(
    action: str,
    chat: str,
    user: str,
    preset: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx,
        f"Выполнить members {action}?",
        [("Чат", chat), ("Пользователь", user), ("Пресет", preset)],
        account,
    )


async def _ask_dialog(
    action: str,
    chat: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx, f"Выполнить dialog {action}?", [("Чат", chat)], account
    )


async def _ask_msg_action(
    action: str,
    chat: str,
    message_id: int,
    emoji: str | None = None,
    button: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx,
        f"Выполнить {action}?",
        [
            ("Чат", chat),
            ("Сообщение", message_id),
            ("Реакция", emoji),
            ("Кнопка", button),
        ],
        account,
    )


async def _ask_profile_set(
    first_name: str | None = None,
    last_name: str | None = None,
    bio: str | None = None,
    username: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx,
        "Обновить профиль Telegram?",
        [
            ("Имя", first_name),
            ("Фамилия", last_name),
            ("Био", bio),
            ("Username", username),
        ],
        account,
    )


async def _ask_clone(
    action: str,
    source: str | None = None,
    all: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    return await _elicit_simple(
        ctx,
        f"Выполнить clone {action}?",
        [("Источник", source), ("Все клоны", "да" if all else None)],
        account,
    )


ChatApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_chat)]
InviteApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_invite)]
MemberActionApproval = Annotated[
    ElicitationResult[Approval], Resolve(_ask_member_action)
]
DialogApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_dialog)]
MessageActionApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_msg_action)]
ProfileApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_profile_set)]
CloneApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_clone)]


def check(approval: ElicitationResult[Approval], kind: str) -> None:
    """Return when the owner confirmed, or when client was not asked; raise else."""
    if isinstance(approval, AcceptedElicitation) and (
        approval.data is None or approval.data.confirm
    ):
        return
    raise ToolError(
        f"the owner declined this {kind} in the confirmation form, "
        "so nothing was done; do not retry unless the owner asks for it again"
    )
