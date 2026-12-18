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
    schedule: str | None = None,
    comments_of: int | None = None,
    poll: str | None = None,
    poll_options: list[str] | None = None,
    poll_multiple: bool = False,
    poll_quiz: bool = False,
    poll_correct: int | None = None,
    poll_public: bool = False,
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
        schedule,
        comments_of,
        poll,
        tuple(poll_options) if poll_options is not None else None,
        poll_multiple,
        poll_quiz,
        poll_correct,
        poll_public,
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
    schedule: str | None = None,
    comments_of: int | None = None,
    poll: str | None = None,
    poll_options: list[str] | None = None,
    poll_multiple: bool = False,
    poll_quiz: bool = False,
    poll_correct: int | None = None,
    poll_public: bool = False,
    file_url: str | None = None,
    file_content: str | None = None,
    file_name: str | None = None,
    account: str | None = None,
) -> str:
    has_file = bool(file_url) or file_content is not None
    if poll is not None:
        title = "Отправить опрос?"
    elif has_file:
        title = "Отправить файл?"
    else:
        title = "Отправить сообщение?"
    lines = [title]
    if account:
        lines.append(f"Аккаунт: {_inline(account, 64)}")
    lines.append(f"Кому: {_inline(chat)}")
    if comments_of is not None:
        lines.append(f"Комментарий к посту: #{comments_of}")
    if reply_to_preview:
        lines.append(f"В ответ на: {_inline(reply_to_preview, 140)}")
    elif reply_to:
        lines.append("В ответ на сообщение")
    if topic:
        lines.append(f"Тема форума: {topic}")
    if schedule:
        lines.append(f"Отложенная отправка: {_inline(schedule, 64)}")
    if silent:
        lines.append("Без звука")
    if poll is not None:
        lines.append(f"Вопрос: {_inline(poll, 200)}")
        if poll_options:
            joined = ", ".join(_inline(opt, 60) for opt in poll_options)
            lines.append(f"Варианты: {joined}")
        flags = [
            label
            for label, on in (
                ("множественный выбор", poll_multiple),
                ("викторина", poll_quiz),
                ("открытое голосование", poll_public),
            )
            if on
        ]
        if poll_quiz and poll_correct is not None:
            flags.append(f"правильный #{poll_correct}")
        if flags:
            lines.append(f"Режим опроса: {', '.join(flags)}")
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
    schedule: str | None = None,
    comments_of: int | None = None,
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
        acct,
        chat,
        text,
        reply_to,
        topic,
        silent,
        file_url,
        file_content,
        file_name,
        schedule=schedule,
        comments_of=comments_of,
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
                schedule=schedule,
                comments_of=comments_of,
                file_url=file_url,
                file_content=file_content,
                file_name=file_name,
                account=acct if acct != tools.ACCOUNT else None,
            ),
            (ref,) if ref is not None else (),
        )

    return await _elicit_cached(ctx, key, build)


async def _ask_send_poll(
    chat: str,
    question: str,
    options: list[str],
    multiple: bool = False,
    quiz: bool = False,
    correct_option: int | None = None,
    public: bool = False,
    reply_to: int | None = None,
    topic: int | None = None,
    silent: bool = False,
    schedule: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    if len(options) < 2:
        raise ToolError("send_poll requires at least 2 options")
    if not asks(ctx):
        return None
    from . import tools

    acct = tools._resolve_account(account)
    key = send_key(
        acct,
        chat,
        "",
        reply_to,
        topic,
        silent,
        None,
        None,
        None,
        schedule=schedule,
        poll=question,
        poll_options=options,
        poll_multiple=multiple,
        poll_quiz=quiz,
        poll_correct=correct_option,
        poll_public=public,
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
                "",
                reply_to=reply_to,
                reply_to_preview=reply_preview,
                topic=topic,
                silent=silent,
                schedule=schedule,
                poll=question,
                poll_options=options,
                poll_multiple=multiple,
                poll_quiz=quiz,
                poll_correct=correct_option,
                poll_public=public,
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
PollApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_send_poll)]
EditApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_edit)]
DeleteApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_delete)]
ForwardApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_forward)]


def action_key(kind: str, acct: str, *parts: Any) -> tuple[Any, ...]:
    """Deterministic cache key for extended write tool elicitation and peer binding."""
    normalized = tuple(tuple(p) if isinstance(p, list) else p for p in parts)
    return (kind, acct, *normalized)


async def _elicit_action(
    ctx: Context,
    *,
    key: tuple[Any, ...],
    title: str,
    account: str | None,
    peers: list[tuple[str, str | None]] | None = None,
    details: list[tuple[str, Any]] | None = None,
) -> Elicit[Approval] | None:
    for label, peer_query in peers or ():
        if not peer_query or not peer_query.strip().lstrip("@"):
            raise ToolError(f"{label}: chat reference cannot be empty")
    if not asks(ctx):
        return None
    from . import tools

    acct = tools._resolve_account(account)

    async def build() -> tuple[str, tuple[str, ...]]:
        lines = [title]
        if acct != tools.ACCOUNT:
            lines.append(f"Аккаунт: {_inline(acct, 64)}")
        peer_list = list(peers or ())
        resolved_peers = (
            await asyncio.gather(
                *(
                    tools.describe_chat(str(peer_query), strict=True, account=acct)
                    for _, peer_query in peer_list
                )
            )
            if peer_list
            else []
        )
        refs: list[str] = []
        for (label, _), (resolved_label, ref) in zip(
            peer_list, resolved_peers, strict=True
        ):
            lines.append(f"{label}: {_inline(resolved_label)}")
            if ref is not None:
                refs.append(ref)
        for label, value in details or ():
            if value is None or value == "" or value is False:
                continue
            shown = (
                "да"
                if value is True
                else (
                    ", ".join(str(x) for x in value)
                    if isinstance(value, (list, tuple))
                    else str(value)
                )
            )
            lines.append(f"{label}: {_inline(shown, 200)}")
        return "\n".join(lines), tuple(refs)

    return await _elicit_cached(ctx, key, build)


async def _ask_create_chat(
    title: str,
    kind: str = "channel",
    about: str | None = None,
    users: list[str] | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("create_chat", acct, title, kind, about, users)
    peers: list[tuple[str, str | None]] = [("Участник", u) for u in (users or ())]
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить chat create?",
        account=account,
        peers=peers,
        details=[("Тип", kind), ("Название", title), ("Описание", about)],
    )


async def _ask_update_chat(
    chat: str,
    title: str | None = None,
    about: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("update_chat", acct, chat, title, about)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить chat edit?",
        account=account,
        peers=[("Чат", chat)],
        details=[("Название", title), ("Описание", about)],
    )


async def _ask_join_chat(
    target: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("join_chat", acct, target)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить chat join?",
        account=account,
        details=[("Цель", target)],
    )


async def _ask_leave_chat(
    chat: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("leave_chat", acct, chat)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить chat leave?",
        account=account,
        peers=[("Чат", chat)],
    )


async def _ask_create_invite(
    chat: str,
    title: str | None = None,
    expire: str | None = None,
    usage_limit: int | None = None,
    request_needed: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key(
        "create_invite", acct, chat, title, expire, usage_limit, request_needed
    )
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить invite create?",
        account=account,
        peers=[("Чат", chat)],
        details=[
            ("Название", title),
            ("Истекает", expire),
            ("Лимит использований", usage_limit),
            ("Одобрение заявок", request_needed),
        ],
    )


async def _ask_revoke_invite(
    chat: str,
    link: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("revoke_invite", acct, chat, link)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить invite revoke?",
        account=account,
        peers=[("Чат", chat)],
        details=[("Ссылка", link)],
    )


async def _ask_add_members(
    chat: str,
    users: list[str],
    fwd_limit: int | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    if not users:
        raise ToolError("add_members requires at least one user")
    if fwd_limit is not None and (fwd_limit < 0 or fwd_limit > 2_147_483_647):
        raise ToolError("fwd_limit must be between 0 and 2147483647")
    acct = tools._resolve_account(account)
    key = action_key("add_members", acct, chat, users, fwd_limit)
    peers: list[tuple[str, str | None]] = [("Чат", chat)] + [
        ("Пользователь", item) for item in users
    ]
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить members add?",
        account=account,
        peers=peers,
        details=[("Переслать сообщений", fwd_limit)],
    )


async def _ask_ban_member(
    chat: str,
    user: str,
    until: str | None = None,
    delete_messages: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("ban_member", acct, chat, user, until, delete_messages)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить members ban?",
        account=account,
        peers=[("Чат", chat), ("Пользователь", user)],
        details=[("До", until), ("Удалить сообщения", delete_messages)],
    )


async def _ask_unban_member(
    chat: str,
    user: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("unban_member", acct, chat, user)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить members unban?",
        account=account,
        peers=[("Чат", chat), ("Пользователь", user)],
    )


async def _ask_set_admin(
    chat: str,
    user: str,
    preset: str | None = None,
    title: str | None = None,
    rights: list[str] | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("set_admin", acct, chat, user, preset, title, rights)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить members admin-set?",
        account=account,
        peers=[("Чат", chat), ("Пользователь", user)],
        details=[("Пресет", preset), ("Права", rights), ("Должность", title)],
    )


async def _ask_revoke_admin(
    chat: str,
    user: str,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("revoke_admin", acct, chat, user)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить members admin-revoke?",
        account=account,
        peers=[("Чат", chat), ("Пользователь", user)],
    )


async def _ask_join_request(
    chat: str,
    user: str,
    approve: bool,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    verb = "approve" if approve else "reject"
    key = action_key("join_request", acct, chat, user, approve)
    return await _elicit_action(
        ctx,
        key=key,
        title=f"Выполнить members {verb}?",
        account=account,
        peers=[("Чат", chat), ("Пользователь", user)],
    )


async def _ask_dialog(
    action: str,
    chat: str,
    max_id: int | None = None,
    until: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    if max_id is not None and action != "mark_read":
        raise ToolError("max_id is only valid for action='mark_read'")
    if until is not None and action != "mute":
        raise ToolError("until is only valid for action='mute'")
    acct = tools._resolve_account(account)
    key = action_key("dialog", acct, action, chat, max_id, until)
    verb = action.replace("_", "-")
    return await _elicit_action(
        ctx,
        key=key,
        title=f"Выполнить dialog {verb}?",
        account=account,
        peers=[("Чат", chat)],
        details=[("До сообщения", max_id), ("До", until)],
    )


async def _ask_react(
    chat: str,
    message_id: int,
    emoji: str | None = None,
    big: bool = False,
    clear: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("react", acct, chat, message_id, emoji, big, clear)
    verb = "react clear" if clear else "react"
    return await _elicit_action(
        ctx,
        key=key,
        title=f"Выполнить {verb}?",
        account=account,
        peers=[("Чат", chat)],
        details=[
            ("Сообщение", message_id),
            ("Реакция", emoji),
            ("Большая", big),
            ("Снять реакцию", clear),
        ],
    )


async def _ask_pin(
    chat: str,
    message_id: int,
    unpin: bool = False,
    silent: bool = False,
    oneside: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("pin", acct, chat, message_id, unpin, silent, oneside)
    verb = "unpin" if unpin else "pin"
    return await _elicit_action(
        ctx,
        key=key,
        title=f"Выполнить {verb}?",
        account=account,
        peers=[("Чат", chat)],
        details=[
            ("Сообщение", message_id),
            ("Открепить", unpin),
            ("Без звука", silent),
            ("Только у себя", oneside),
        ],
    )


async def _ask_vote(
    chat: str,
    message_id: int,
    options: list[str],
    by_index: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    if not options:
        raise ToolError("vote_poll requires at least one option")
    acct = tools._resolve_account(account)
    key = action_key("vote", acct, chat, message_id, options, by_index)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить vote?",
        account=account,
        peers=[("Чат", chat)],
        details=[
            ("Сообщение", message_id),
            ("Варианты", options),
            ("По индексу", by_index),
        ],
    )


async def _ask_bot_click(
    chat: str,
    message_id: int,
    button: str | None = None,
    index: int | None = None,
    data: str | None = None,
    data_hex: str | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key("bot_click", acct, chat, message_id, button, index, data, data_hex)
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить bot-click?",
        account=account,
        peers=[("Чат", chat)],
        details=[
            ("Сообщение", message_id),
            ("Кнопка", button),
            ("Индекс кнопки", index),
            ("Данные", data),
            ("Данные (hex)", data_hex),
        ],
    )


async def _ask_profile_set(
    first_name: str | None = None,
    last_name: str | None = None,
    bio: str | None = None,
    username: str | None = None,
    clear_username: bool = False,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    acct = tools._resolve_account(account)
    key = action_key(
        "profile", acct, first_name, last_name, bio, username, clear_username
    )
    return await _elicit_action(
        ctx,
        key=key,
        title="Обновить профиль Telegram?",
        account=account,
        details=[
            ("Имя", first_name),
            ("Фамилия", last_name),
            ("Био", bio),
            ("Username", username),
            ("Удалить username", clear_username),
        ],
    )


async def _ask_clone_sync(
    source: str | None = None,
    all: bool = False,
    limit: int | None = None,
    account: str | None = None,
    ctx: Context = _UNSET,
) -> Elicit[Approval] | None:
    from . import tools

    if all and source is not None:
        raise ToolError("sync_clone accepts source or all=true, not both")
    if not all and not source:
        raise ToolError("sync_clone requires source or all=true")
    acct = tools._resolve_account(account)
    key = action_key("clone_sync", acct, source, all, limit)
    peers: list[tuple[str, str | None]] = [("Источник", source)] if not all else []
    return await _elicit_action(
        ctx,
        key=key,
        title="Выполнить clone sync?",
        account=account,
        peers=peers,
        details=[("Все клоны", all), ("Лимит", limit)],
    )


CreateChatApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_create_chat)]
UpdateChatApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_update_chat)]
JoinChatApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_join_chat)]
LeaveChatApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_leave_chat)]
CreateInviteApproval = Annotated[
    ElicitationResult[Approval], Resolve(_ask_create_invite)
]
RevokeInviteApproval = Annotated[
    ElicitationResult[Approval], Resolve(_ask_revoke_invite)
]
AddMembersApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_add_members)]
BanMemberApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_ban_member)]
UnbanMemberApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_unban_member)]
SetAdminApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_set_admin)]
RevokeAdminApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_revoke_admin)]
JoinRequestApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_join_request)]
DialogApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_dialog)]
ReactApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_react)]
PinApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_pin)]
VoteApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_vote)]
BotClickApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_bot_click)]
ProfileApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_profile_set)]
CloneSyncApproval = Annotated[ElicitationResult[Approval], Resolve(_ask_clone_sync)]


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
