"""Slow tool calls as MCP tasks (`io.modelcontextprotocol/tasks`, SEP-2663).

A tools/call becomes a task only when its 2026-07-28 request declares this extension
and the tool reaches `offload()` (e.g. URL downloads or `get_media`). Validation and
confirmation happen synchronously first; `offload()` runs the remainder on the event
loop and returns the task handle, while older or non-task clients run inline.

Tasks live in process memory for TTL_MS after creation (lost on restart) and belong
to the OAuth client and subject that created them.
"""

import asyncio
import contextvars
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.server import require_client_extension
from mcp.server.request_state import authenticated_principal
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    ImageContent,
    RequestParams,
    TextContent,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field

IDENTIFIER = "io.modelcontextprotocol/tasks"
TTL_MS = 900_000
POLL_MS = 2000
logger = logging.getLogger(__name__)


class Cancelled(Exception):
    """Raised at a checkpoint once the client cancelled the task."""


@dataclass
class Task:
    id: str
    principal: str | None
    tool: str
    created: float
    updated: float
    status: str = "working"
    message: str | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    cancel_requested: bool = False
    runner: asyncio.Task | None = None

    def wire(self) -> dict[str, Any]:
        """Task payload as carried by tasks/get and CreateTaskResult."""
        task = {
            "taskId": self.id,
            "status": self.status,
            "createdAt": _iso(self.created),
            "lastUpdatedAt": _iso(self.updated),
            "ttlMs": TTL_MS,
            "pollIntervalMs": POLL_MS,
        }
        if self.message:
            task["statusMessage"] = self.message
        if self.status == "completed":
            task["result"] = self.result
        if self.status == "failed":
            task["error"] = self.error
        return task

    def finish(
        self,
        status: str,
        message: str | None = None,
        result: CallToolResult | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        self.status, self.message, self.error, self.updated = (
            status,
            message,
            error,
            time.time(),
        )
        self.result = (
            result.model_dump(by_alias=True, mode="json", exclude_none=True)
            if result
            else None
        )


@dataclass
class _Offer:
    """Set by interceptor during tasks-declaring calls; offload() attaches its task."""

    principal: str | None
    tool: str
    task: Task | None = None


_tasks: dict[str, Task] = {}
_offer: contextvars.ContextVar[_Offer | None] = contextvars.ContextVar(
    "tg_mcp_task_offer", default=None
)
_current: contextvars.ContextVar[Task | None] = contextvars.ContextVar(
    "tg_mcp_task", default=None
)


def _iso(at: float) -> str:
    return (
        datetime.fromtimestamp(at, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def offload(job: Callable[[], Awaitable[Any]]) -> Any:
    """Run job inline, or start it in the background when the call accepts tasks.

    When offloaded, returns a placeholder replaced with the task handle; job must own
    everything it needs since the request ends immediately."""
    offer = _offer.get()
    if offer is None or offer.task is not None:
        return await job()
    _prune()
    now = time.time()
    task = Task(secrets.token_urlsafe(24), offer.principal, offer.tool, now, now)
    _tasks[task.id] = task
    task.runner = asyncio.get_running_loop().create_task(
        _run(task, job), context=contextvars.Context()
    )
    offer.task = task
    return ""


def _prune() -> None:
    """Forget finished tasks older than their TTL."""
    now = time.time()
    for done in [
        t.id
        for t in _tasks.values()
        if t.status != "working" and now - t.created > TTL_MS / 1000
    ]:
        del _tasks[done]


def checkpoint() -> None:
    """Stop a cancelled task before side effects; no-op for inline calls."""
    task = _current.get()
    if task is not None and task.cancel_requested:
        raise Cancelled


async def _run(task: Task, job: Callable[[], Awaitable[Any]]) -> None:
    """Run job and record its outcome the way an inline tools/call would."""
    _current.set(task)
    try:
        value = await job()
    except Cancelled:
        task.finish("cancelled", "cancelled by the client before Telegram was changed")
    except asyncio.CancelledError:
        task.finish("cancelled", "the server stopped")
        raise
    except MCPError as exc:
        task.finish(
            "failed",
            exc.message,
            error=exc.error.model_dump(by_alias=True, mode="json", exclude_none=True),
        )
    except ToolError as exc:
        task.finish(
            "completed",
            result=CallToolResult(
                content=[
                    TextContent(
                        type="text", text=f"Error executing tool {task.tool}: {exc}"
                    )
                ],
                is_error=True,
            ),
        )
    except Exception:
        logger.exception("Task of tool %r raised an unexpected exception", task.tool)
        task.finish(
            "completed",
            result=CallToolResult(
                content=[
                    TextContent(type="text", text=f"Error executing tool {task.tool}")
                ],
                is_error=True,
            ),
        )
    else:
        task.finish("completed", result=CallToolResult(content=_content(value)))


def _content(value: Any) -> list[TextContent | ImageContent]:
    """Convert tool return value (str or Image) to MCP content blocks."""
    items = value if isinstance(value, list) else [value]
    return [
        TextContent(type="text", text=item)
        if isinstance(item, str)
        else item.to_image_content()
        for item in items
    ]


async def shutdown() -> None:
    """Stop background jobs when the server stops."""
    runners = [t.runner for t in _tasks.values() if t.runner and not t.runner.done()]
    for runner in runners:
        runner.cancel()
    await asyncio.gather(*runners, return_exceptions=True)


class TaskParams(RequestParams):
    task_id: str = Field(alias="taskId")


class UpdateTaskParams(TaskParams):
    input_responses: dict[str, Any] = Field(alias="inputResponses")


class Tasks(Extension):
    identifier = IDENTIFIER

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding("tasks/get", TaskParams, self.get_task),
            MethodBinding("tasks/update", UpdateTaskParams, self.update_task),
            MethodBinding("tasks/cancel", TaskParams, self.cancel_task),
        ]

    async def intercept_tool_call(
        self,
        params: CallToolRequestParams,
        ctx: ServerRequestContext,
        call_next: CallNext,
    ) -> HandlerResult:
        declared = (
            ctx.session.client_capabilities.extensions
            if ctx.session.client_capabilities
            else None
        )
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS or IDENTIFIER not in (
            declared or {}
        ):
            return await call_next(ctx)
        offer = _Offer(authenticated_principal(ctx), params.name)
        token = _offer.set(offer)
        try:
            result = await call_next(ctx)
        finally:
            _offer.reset(token)
        return (
            result
            if offer.task is None
            else {"resultType": "task", **offer.task.wire()}
        )

    async def get_task(
        self, ctx: ServerRequestContext, params: TaskParams
    ) -> dict[str, Any]:
        return {"resultType": "complete", **self._owned(ctx, params.task_id).wire()}

    async def update_task(
        self, ctx: ServerRequestContext, params: UpdateTaskParams
    ) -> dict[str, Any]:
        self._owned(ctx, params.task_id)
        return {"resultType": "complete"}

    async def cancel_task(
        self, ctx: ServerRequestContext, params: TaskParams
    ) -> dict[str, Any]:
        task = self._owned(ctx, params.task_id)
        if task.status == "working":
            task.cancel_requested = True
        return {"resultType": "complete"}

    def _owned(self, ctx: ServerRequestContext, task_id: str) -> Task:
        require_client_extension(ctx, IDENTIFIER)
        _prune()
        task = _tasks.get(task_id)
        if task is None or task.principal != authenticated_principal(ctx):
            raise MCPError(
                code=INVALID_PARAMS,
                message=f"No task {task_id!r} (unknown, expired or not yours)",
            )
        return task
