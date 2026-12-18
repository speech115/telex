"""Skills, elicitation and tasks over real HTTP with the SDK client."""

import asyncio
import contextlib
import hashlib
import http.client
import json
import os
import re
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Literal
from unittest import mock

import httpx2
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    CallToolResult,
    ElicitResult,
    Result,
)

import telex_mcp
from telex_mcp import confirm, outbox, tools

from .harness import RAW, live, request, reset_tg_calls, stop_live, tg_calls

SKILLS = "io.modelcontextprotocol/skills"
SKILL = "skill://telegram/SKILL.md"


def run(coro):
    return asyncio.run(coro)


def tearDownModule():
    stop_live()


async def refused(call) -> MCPError:
    """JSON-RPC error a call fails with (raised inside client before TaskGroup wrap)."""
    try:
        await call
    except MCPError as error:
        return error
    raise AssertionError("the call succeeded")


class Skills(unittest.TestCase):
    def test_list_get_and_read_agree_on_the_served_bytes(self):
        async def go():
            async with live().client("auto") as c:
                self.assertEqual(c.protocol_version, "2026-07-28")
                self.assertIn(SKILLS, c.server_capabilities.extensions)
                self.assertIsNotNone(c.server_capabilities.resources)
                listed = await c.session.send_request(request("skills/list"), RAW)
                got = await c.session.send_request(
                    request("skills/get", uri=SKILL), RAW
                )
                read = await c.read_resource(SKILL)
                return listed, got, read

        listed, got, read = run(go())
        self.assertEqual(len(listed["skills"]), 1)
        skill = listed["skills"][0]
        self.assertEqual(got["skill"], skill)
        self.assertEqual(skill["uri"], SKILL)
        self.assertEqual(skill["frontmatter"]["name"], "telegram")
        self.assertTrue(1 <= len(skill["frontmatter"]["description"]) <= 1024)
        for result in (listed, got):
            self.assertEqual(
                (result["resultType"], result["ttlMs"], result["cacheScope"]),
                ("complete", 300_000, "private"),
            )
        [entry] = skill["resources"]
        [content] = read.contents
        served = content.text.encode()
        self.assertEqual(
            entry,
            {
                "uri": SKILL,
                "digest": "sha256:" + hashlib.sha256(served).hexdigest(),
                "size": len(served),
            },
        )
        self.assertEqual(content.mime_type, "text/markdown")
        self.assertTrue(content.text.startswith("---\nname: telegram\n"))

    def test_unknown_skill_is_invalid_params(self):
        async def go():
            async with live().client("auto") as c:
                return await refused(
                    c.session.send_request(
                        request("skills/get", uri="skill://nope/SKILL.md"), RAW
                    )
                )

        error = run(go())
        self.assertEqual(error.code, INVALID_PARAMS)
        self.assertIn("No skill is served at skill://nope/SKILL.md", error.message)

    def test_unknown_skill_resource_is_invalid_params(self):
        async def go():
            async with live().client("auto") as c:
                return await refused(c.read_resource("skill://nope/SKILL.md"))

        self.assertEqual(run(go()).code, INVALID_PARAMS)

    def test_legacy_client_reads_the_skill_as_a_resource_without_cache_fields(self):
        async def go():
            async with live().client("legacy") as c:
                self.assertEqual(c.protocol_version, "2025-11-25")
                listed = await c.list_resources()
                listed_skills = await c.session.send_request(
                    request("skills/list"), RAW
                )
                return listed, listed_skills

        listed, listed_skills = run(go())
        self.assertEqual([r.uri for r in listed.resources], [SKILL])
        self.assertNotIn("ttlMs", listed_skills)
        self.assertNotIn("cacheScope", listed_skills)


WRITES = ("send_message", "edit_message", "delete_message", "forward_message")


def write_calls() -> list[str]:
    return [
        line
        for line in tg_calls()
        if any(
            f" {cmd} " in f" {line} " for cmd in ("send", "edit", "delete", "forward")
        )
    ]


class Elicitation(unittest.TestCase):
    """Writes ask the owner only on 2026-07-28 with form elicitation."""

    def setUp(self):
        reset_tg_calls()
        confirm._summary_cache.clear()
        self.asked = []

    def answer(self, action, content=None):
        async def callback(context, params):
            self.asked.append(params)
            return ElicitResult(action=action, content=content)

        return callback

    def test_capable_client_sends_once_after_the_owner_accepts(self):
        async def go():
            async with live().client(
                "auto", elicitation_callback=self.answer("accept", {"confirm": True})
            ) as c:
                return await c.call_tool(
                    "send_message", {"chat": "Anna", "text": "hi there"}
                )

        result = run(go())
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(
            write_calls(),
            [
                "--account main --session-role mcp --json send "
                "--format plain -- 3003 hi there"
            ],
        )
        [params] = self.asked
        self.assertIn("hi there", params.message)
        self.assertEqual(
            params.requested_schema["properties"]["confirm"]["type"], "boolean"
        )

    def test_decline_cancel_or_unchecked_send_nothing(self):
        for action, content in (
            ("decline", None),
            ("cancel", None),
            ("accept", {"confirm": False}),
        ):
            with self.subTest(action=action, content=content):
                reset_tg_calls()

                async def go(act=action, cnt=content):
                    async with live().client(
                        "auto", elicitation_callback=self.answer(act, cnt)
                    ) as c:
                        return await c.call_tool(
                            "send_message", {"chat": "Anna", "text": "hi there"}
                        )

                result = run(go())
                self.assertTrue(result.is_error)
                self.assertIn("the owner declined this send", result.content[0].text)
                self.assertEqual(write_calls(), [])

    def test_a_model_supplied_approval_is_rejected_before_backend(self):
        async def go():
            async with live().client(
                "auto", elicitation_callback=self.answer("decline")
            ) as c:
                return await refused(
                    c.call_tool(
                        "send_message",
                        {
                            "chat": "Anna",
                            "text": "hi there",
                            "approval": {"action": "accept", "data": {"confirm": True}},
                            "confirm": True,
                        },
                    )
                )

        error = run(go())
        self.assertEqual(error.code, INVALID_PARAMS)
        self.assertIn("Unknown argument", error.message)
        self.assertEqual(self.asked, [])
        self.assertEqual(write_calls(), [])

    def test_every_write_tool_asks_and_shows_summary(self):
        cases = {
            "edit_message": {"chat": "Anna", "message_id": 9, "text": "new words"},
            "delete_message": {"chat": "Anna", "message_id": 9},
            "forward_message": {
                "from_chat": "Anna",
                "message_id": 9,
                "to_chat": "Anna",
            },
        }
        for tool_name, args in cases.items():
            with self.subTest(tool=tool_name):
                reset_tg_calls()
                self.asked.clear()
                kind = tool_name.removesuffix("_message")

                async def go(name=tool_name, params=args):
                    async with live().client(
                        "auto", elicitation_callback=self.answer("decline")
                    ) as c:
                        return await c.call_tool(name, params)

                result = run(go())
                self.assertIn(f"the owner declined this {kind}", result.content[0].text)
                self.assertEqual(len(self.asked), 1)
                self.assertIn("Anna", self.asked[0].message)
                self.assertEqual(write_calls(), [])

    def test_url_send_downloads_nothing_until_accepted(self):
        fetched = []

        def fake_fetch(url, name):
            fetched.append(url)
            return outbox.from_text("pdf", name or "x.pdf")

        real, outbox.from_url = outbox.from_url, fake_fetch
        try:

            async def go(action, content):
                async with live().client(
                    "auto", elicitation_callback=self.answer(action, content)
                ) as c:
                    return await c.call_tool(
                        "send_message",
                        {"chat": "Anna", "file_url": "https://example.com/r.pdf"},
                    )

            declined = run(go("decline", None))
            self.assertTrue(declined.is_error)
            self.assertEqual((fetched, write_calls()), ([], []))
            self.assertIn("https://example.com/r.pdf", self.asked[0].message)
            sent = run(go("accept", {"confirm": True}))
            self.assertFalse(sent.is_error, sent.content)
            self.assertEqual(fetched, ["https://example.com/r.pdf"])
            self.assertEqual(len(write_calls()), 1)
        finally:
            outbox.from_url = real

    def test_clients_without_form_elicitation_write_directly(self):
        clients = {
            "2026-07-28 without elicitation": {"mode": "auto"},
            "2025-11-25 with elicitation": {
                "mode": "legacy",
                "elicitation_callback": self.answer("decline"),
            },
        }
        for label, kwargs in clients.items():
            with self.subTest(label):
                reset_tg_calls()

                async def go(kw=kwargs):
                    async with live().client(**kw) as c:
                        return await c.call_tool(
                            "send_message", {"chat": "Anna", "text": "hi there"}
                        )

                result = run(go())
                self.assertFalse(result.is_error, result.content)
                self.assertEqual(self.asked, [])
                self.assertEqual(
                    write_calls(),
                    [
                        "--account main --session-role mcp --json send "
                        "--format plain -- 3003 hi there"
                    ],
                )

    def test_env_disable_elicitation_writes_directly(self):
        for val in ("0", "false", "no", "off", " OFF "):
            with self.subTest(val=val):
                reset_tg_calls()
                self.asked.clear()
                with mock.patch.dict(os.environ, {"TG_MCP_ELICITATION": val}):

                    async def go():
                        async with live().client(
                            "auto", elicitation_callback=self.answer("decline")
                        ) as c:
                            return await c.call_tool(
                                "send_message", {"chat": "Anna", "text": "hi there"}
                            )

                    result = run(go())
                self.assertFalse(result.is_error, result.content)
                self.assertEqual(self.asked, [])
                self.assertEqual(
                    write_calls(),
                    [
                        "--account main --session-role mcp --json send "
                        "--format plain -- 3003 hi there"
                    ],
                )

    def test_write_schemas_hide_approval_and_no_preview_tools_exist(self):
        async def go(mode):
            async with live().client(mode) as c:
                return {t.name: t.input_schema for t in (await c.list_tools()).tools}

        for mode in ("auto", "legacy"):
            schemas = run(go(mode))
            self.assertTrue(set(WRITES) <= set(schemas))
            for removed in (
                "tg_send_preview",
                "tg_send_commit",
                "tg_edit_preview",
                "tg_edit_commit",
                "tg_delete_preview",
                "tg_delete_commit",
                "tg_forward_preview",
                "tg_forward_commit",
                "tg_contacts",
            ):
                self.assertNotIn(removed, schemas)
            for name in WRITES:
                self.assertNotIn("approval", schemas[name]["properties"], (mode, name))

    def test_forward_resolves_numeric_ids_and_video_note_and_caches_on_resume(self):
        tools._dialogs = (
            time.time(),
            [
                {"id": -1002947763447, "name": "Клуб", "kind": "channel"},
                {"id": 459348548, "name": "Андрей Козлов", "kind": "user"},
            ],
        )

        async def go():
            async with live().client(
                "auto", elicitation_callback=self.answer("accept", {"confirm": True})
            ) as c:
                return await c.call_tool(
                    "forward_message",
                    {
                        "from_chat": "-1002947763447",
                        "message_id": 1755,
                        "to_chat": "459348548",
                        "copy": True,
                    },
                )

        result = run(go())
        self.assertFalse(result.is_error, result.content)
        [params] = self.asked
        for part in (
            "Отправить кружок (0:42) без «Переслано от»?",
            "Откуда: Клуб",
            "Кому: Андрей Козлов",
        ):
            self.assertIn(part, params.message)
        for raw_num in ("1755", "-1002947763447", "459348548"):
            self.assertNotIn(raw_num, params.message)
        message_calls = [line for line in tg_calls() if " message " in f" {line} "]
        self.assertEqual(len(message_calls), 1)
        self.assertEqual(
            write_calls(),
            [
                "--account main --session-role mcp --json forward --copy "
                "-- -1002947763447 1755 459348548"
            ],
        )

    def test_me_and_edit_delete_cards_show_human_names_and_original_text(self):
        async def go_send():
            async with live().client(
                "auto", elicitation_callback=self.answer("decline")
            ) as c:
                return await c.call_tool(
                    "send_message",
                    {"chat": "me", "text": "купить хлеб", "reply_to": 9},
                )

        run(go_send())
        send_card = self.asked[-1].message
        self.assertIn("Кому: Избранное", send_card)
        self.assertIn("В ответ на: «old words»", send_card)
        self.assertNotIn("сообщение 9", send_card)

        async def go_edit():
            async with live().client(
                "auto", elicitation_callback=self.answer("decline")
            ) as c:
                return await c.call_tool(
                    "edit_message",
                    {"chat": "3003", "message_id": 9, "text": "new words"},
                )

        run(go_edit())
        edit_card = self.asked[-1].message
        for part in (
            "Изменить сообщение?",
            "Чат: Anna Smith",
            "Было:\nold words",
            "Станет:\nnew words",
        ):
            self.assertIn(part, edit_card)
        self.assertNotIn("3003", edit_card)

        async def go_delete():
            async with live().client(
                "auto", elicitation_callback=self.answer("decline")
            ) as c:
                return await c.call_tool(
                    "delete_message", {"chat": "3003", "message_id": 9}
                )

        run(go_delete())
        delete_card = self.asked[-1].message
        for part in (
            "Удалить сообщение у всех?",
            "Чат: Anna Smith",
            "Текст:\nold words",
            "Это нельзя отменить.",
        ):
            self.assertIn(part, delete_card)
        self.assertNotIn("3003", delete_card)

    def test_uncached_numeric_id_falls_back_to_tg_resolve(self):
        async def go():
            async with live().client(
                "auto", elicitation_callback=self.answer("decline")
            ) as c:
                return await c.call_tool(
                    "send_message", {"chat": "999999", "text": "привет"}
                )

        run(go())
        card = self.asked[-1].message
        self.assertIn("Кому: Anna Smith", card)
        self.assertNotIn("999999", card)


class ConfirmationForms(unittest.TestCase):
    def test_send(self):
        text = confirm.send_summary(
            "Anna Smith", "hello", reply_to=12, reply_to_preview="«hi?»", silent=True
        )
        for part in (
            "Отправить сообщение?",
            "Кому: Anna Smith",
            "В ответ на: «hi?»",
            "Без звука",
            "Текст:\nhello",
        ):
            self.assertIn(part, text)
        with_file = confirm.send_summary(
            "Anna Smith", "see", file_content="12345", file_name="notes.md"
        )
        for part in ("Отправить файл?", "Файл: notes.md (5 Б)", "Подпись:\nsee"):
            self.assertIn(part, with_file)
        by_url = confirm.send_summary(
            "Anna Smith", "cap", file_url="https://example.com/r.pdf", account="work"
        )
        for part in (
            "Отправить файл?",
            "Аккаунт: work",
            "https://example.com/r.pdf",
            "Подпись:\ncap",
        ):
            self.assertIn(part, by_url)

    def test_edit_delete_forward(self):
        edit = confirm.edit_summary(
            "Anna Smith", "new words", old_message={"text": "old words"}
        )
        delete = confirm.delete_summary(
            "Anna Smith",
            message={"media_kind": "voice", "media_info": {"duration": 15}},
        )
        forward = confirm.forward_summary(
            "Клуб",
            "Андрей Козлов",
            copy=True,
            silent=True,
            message={
                "media_kind": "video_note",
                "media_info": {"duration": 42},
                "from": {"name": "Клуб"},
            },
        )
        for text, parts in (
            (
                edit,
                (
                    "Изменить сообщение?",
                    "Чат: Anna Smith",
                    "Было:\nold words",
                    "Станет:\nnew words",
                ),
            ),
            (
                delete,
                (
                    "Удалить голосовое (0:15) у всех?",
                    "Чат: Anna Smith",
                    "Это нельзя отменить.",
                ),
            ),
            (
                forward,
                (
                    "Отправить кружок (0:42) без «Переслано от»?",
                    "Откуда: Клуб",
                    "Кому: Андрей Козлов",
                    "Без звука",
                ),
            ),
        ):
            for part in parts:
                self.assertIn(part, text)
        self.assertNotIn("Автор:", forward)

        doc_fwd = confirm.forward_summary(
            "Юристы",
            "Андрей Козлов",
            message={
                "media_kind": "document",
                "media_info": {"name": "contract.pdf", "size": 1_572_864},
                "from": {"name": "Иван"},
                "text": "Проверь п.3",
            },
        )
        for part in (
            "Переслать файл «contract.pdf» (1.5 МБ)?",
            "Откуда: Юристы",
            "Автор: Иван",
            "Кому: Андрей Козлов",
            "Подпись:\nПроверь п.3",
        ):
            self.assertIn(part, doc_fwd)

    def test_hidden_characters_and_newlines_in_labels_are_neutralized(self):
        text = confirm.send_summary(
            "Eve\u202e\nКому: Избранное", "a\u200bb" + "x" * 5000
        )
        self.assertNotIn("\u202e", text)
        self.assertNotIn("\u200b", text)
        self.assertNotIn("\nКому: Избранное", text)
        self.assertIn("(+", text)
        self.assertLess(len(text), 2000)


class CreateTask(Result):
    result_type: Literal["task"] = "task"
    task_id: str
    status: str
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None


async def get_task(session, task_id: str) -> dict:
    return await session.send_request(
        request("tasks/get", "taskId", taskId=task_id), RAW
    )


async def until_done(session, task_id: str) -> dict:
    for _ in range(250):
        task = await get_task(session, task_id)
        if task["status"] != "working":
            return task
        await asyncio.sleep(0.02)
    raise AssertionError("the task never finished")


class TasksClient(ClientExtension):
    """Task-aware client: claims resultType 'task' and polls tasks/get."""

    identifier = "io.modelcontextprotocol/tasks"

    def claims(self):
        return [ResultClaim(result_type="task", model=CreateTask, resolve=self.finish)]

    @staticmethod
    async def finish(handle: CreateTask, ctx: ClaimContext) -> CallToolResult:
        task = await until_done(ctx.session, handle.task_id)
        if task["status"] != "completed":
            raise AssertionError(task)
        return CallToolResult.model_validate(task["result"])


class Tasks(unittest.TestCase):
    """A slow call becomes a task only for a 2026-07-28 request that declares tasks."""

    def setUp(self):
        reset_tg_calls()
        self.gate = threading.Event()
        self.fetched = []

        def gated_fetch(url, name):
            self.fetched.append(url)
            self.assertTrue(self.gate.wait(10))
            return outbox.from_text("pdf", name or "x.pdf")

        self.real_fetch, outbox.from_url = outbox.from_url, gated_fetch

    def tearDown(self):
        self.gate.set()
        outbox.from_url = self.real_fetch

    def test_url_send_is_a_task_that_finishes_after_the_response(self):
        async def go():
            async with live().client("auto", extensions=[TasksClient()]) as c:
                handle = await c.session.call_tool(
                    "send_message",
                    {"chat": "Anna", "file_url": "https://example.com/r.pdf"},
                    allow_claimed=True,
                )
                working = await get_task(c.session, handle.task_id)
                before = write_calls()
                self.gate.set()
                return (
                    handle,
                    working,
                    before,
                    await until_done(c.session, handle.task_id),
                )

        handle, working, before, done = run(go())
        self.assertIsInstance(handle, CreateTask)
        self.assertEqual(
            (handle.status, handle.ttl_ms, handle.poll_interval_ms),
            ("working", 900_000, 2000),
        )
        self.assertGreaterEqual(len(handle.task_id), 32)
        self.assertEqual(
            (working["resultType"], working["status"], before),
            ("complete", "working", []),
        )
        self.assertEqual(done["status"], "completed")
        self.assertFalse(done["result"].get("isError"))
        self.assertIn('"--file"', done["result"]["content"][0]["text"])
        self.assertEqual(len(write_calls()), 1)

    def test_clients_without_tasks_get_the_result_inline(self):
        self.gate.set()

        async def go():
            async with live().client("auto") as c:
                return await c.session.call_tool(
                    "send_message",
                    {"chat": "Anna", "file_url": "https://example.com/r.pdf"},
                    allow_claimed=True,
                )

        result = run(go())
        self.assertIsInstance(result, CallToolResult)
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(len(write_calls()), 1)

    def test_media_task_result_equals_the_inline_one(self):
        def normalized(result):
            return [
                re.sub(r"[0-9a-f]{8}", "N", b.text)
                if b.type == "text"
                else (b.mime_type, b.data)
                for b in result.content
            ]

        async def go(extensions):
            async with live().client("auto", extensions=extensions) as c:
                raw = await c.session.call_tool(
                    "get_media", {"chat": "Anna", "message_id": 5}, allow_claimed=True
                )
                return raw, await c.call_tool(
                    "get_media", {"chat": "Anna", "message_id": 5}
                )

        handle, via_task = run(go([TasksClient()]))
        inline, again = run(go(None))
        self.assertIsInstance(handle, CreateTask)
        self.assertIsInstance(inline, CallToolResult)
        self.assertEqual(normalized(via_task), normalized(inline))
        self.assertEqual([b.type for b in via_task.content], ["text", "image"])

    def test_reads_stay_inline(self):
        async def go():
            async with live().client("auto", extensions=[TasksClient()]) as c:
                return await c.session.call_tool(
                    "read_messages", {"chat": "Anna"}, allow_claimed=True
                )

        self.assertIsInstance(run(go()), CallToolResult)

    def test_cancel_stops_the_task_before_telegram(self):
        async def go():
            async with live().client("auto", extensions=[TasksClient()]) as c:
                handle = await c.session.call_tool(
                    "send_message",
                    {"chat": "Anna", "file_url": "https://example.com/r.pdf"},
                    allow_claimed=True,
                )
                ack = await c.session.send_request(
                    request("tasks/cancel", "taskId", taskId=handle.task_id), RAW
                )
                self.gate.set()
                return ack, await until_done(c.session, handle.task_id)

        ack, done = run(go())
        self.assertEqual(
            {k: v for k, v in ack.items() if k != "_meta"}, {"resultType": "complete"}
        )
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(self.fetched, ["https://example.com/r.pdf"])
        self.assertEqual(write_calls(), [])

    def test_owner_confirms_first_then_the_send_runs_as_a_task(self):
        self.gate.set()
        asked = []

        async def accept(context, params):
            asked.append(params)
            return ElicitResult(action="accept", content={"confirm": True})

        async def go():
            async with live().client(
                "auto", extensions=[TasksClient()], elicitation_callback=accept
            ) as c:
                return await c.call_tool(
                    "send_message",
                    {"chat": "Anna", "file_url": "https://example.com/r.pdf"},
                )

        result = run(go())
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(write_calls()), 1)

    def test_tasks_belong_to_the_client_that_made_them(self):
        self.gate.set()

        async def go():
            async with live().client(
                "auto", "client-a", extensions=[TasksClient()]
            ) as a:
                handle = await a.session.call_tool(
                    "get_media", {"chat": "Anna", "message_id": 5}, allow_claimed=True
                )
                own = await until_done(a.session, handle.task_id)
                unknown = await refused(get_task(a.session, "no-such-task"))
            async with live().client(
                "auto", "client-b", extensions=[TasksClient()]
            ) as b:
                other = await refused(get_task(b.session, handle.task_id))
                cancel = await refused(
                    b.session.send_request(
                        request("tasks/cancel", "taskId", taskId=handle.task_id), RAW
                    )
                )
            async with live().client("auto", "client-a") as plain:
                undeclared = await refused(get_task(plain.session, handle.task_id))
            return own, unknown, other, cancel, undeclared

        own, unknown, other, cancel, undeclared = run(go())
        self.assertEqual(own["status"], "completed")
        self.assertEqual(
            [e.code for e in (unknown, other, cancel)], [INVALID_PARAMS] * 3
        )
        self.assertEqual(undeclared.code, MISSING_REQUIRED_CLIENT_CAPABILITY)


MIB = 1024 * 1024
AUTH = (b"authorization", b"Bearer tok")
DISCONNECT = {"type": "http.disconnect"}


def _part(body: bytes, more: bool = False) -> dict:
    return {"type": "http.request", "body": body, "more_body": more}


def _through_middleware(
    incoming, headers=(AUTH,), reply=b"", reply_type=b"application/json"
):
    """Drive _AdvertiseEventsCapability over `incoming` to an app that reads the
    whole body; record reads done before the app ran, what it read, and sent.
    A read past the end of `incoming` raises, so nothing may be read twice."""
    pending = list(incoming)
    seen = SimpleNamespace(reads=0, entries=[], app_read=[], sent=[])

    async def receive():
        seen.reads += 1
        return pending.pop(0)

    async def send(message):
        seen.sent.append(message)

    async def app(scope, recv, snd):
        seen.entries.append(seen.reads)
        while not seen.app_read or seen.app_read[-1].get("more_body"):
            seen.app_read.append(await recv())
        start = {"status": 200, "headers": [(b"content-type", reply_type)]}
        await snd({"type": "http.response.start", **start})
        await snd({"type": "http.response.body", "body": reply, "more_body": False})

    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}
    run(telex_mcp._AdvertiseEventsCapability(app)(scope, receive, send))
    return seen


def _chunked_post(url: str, total: int, headers: dict[str, str]) -> int:
    """Stream a chunked POST /mcp of `total` bytes and return the status code."""
    frame = f"{64 * 1024:x}\r\n".encode() + b"A" * 64 * 1024 + b"\r\n"
    conn = http.client.HTTPConnection(url.removeprefix("http://"), timeout=15)
    try:
        conn.putrequest("POST", "/mcp")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Accept", "application/json, text/event-stream")
        conn.putheader("Transfer-Encoding", "chunked")
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.endheaders()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for _ in range(total // (64 * 1024)):
                conn.send(frame)
            conn.send(b"0\r\n\r\n")
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


class BodyInspectionBounds(unittest.TestCase):
    """_AdvertiseEventsCapability skips pre-auth reads and bounds body inspection."""

    def setUp(self):
        reset_tg_calls()

    def test_unauthenticated_post_reaches_the_app_unread(self):
        body = [_part(b"A" * 64 * 1024, more=True)] * 7 + [_part(b"A")]
        self.assertEqual(_through_middleware(body, headers=[]).entries, [0])

    def test_oversized_authenticated_body_streams_without_full_buffering(self):
        chunk = b"B" * 32 * 1024
        seen = _through_middleware([_part(chunk, more=i < 9) for i in range(10)])
        [reads_before_app] = seen.entries
        self.assertLess(reads_before_app, 10)
        self.assertEqual(b"".join(m["body"] for m in seen.app_read), chunk * 10)

    def test_initialize_and_discover_advertise_events_for_json_and_sse(self):
        result = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}})
        sse = b"event: message\r\ndata: " + result.encode() + b"\r\n\r\n"
        for method in ("initialize", "server/discover"):
            for reply_type, reply in (
                (b"application/json", result.encode()),
                (b"text/event-stream", sse),
            ):
                with self.subTest(method=method, reply_type=reply_type):
                    call = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
                    req = json.dumps(call).encode()
                    length = (b"content-length", str(len(req)).encode())
                    seen = _through_middleware(
                        [_part(req)], [AUTH, length], reply, reply_type
                    )
                    lines = seen.sent[1]["body"].splitlines()
                    doc = next(line for line in lines if b"{" in line)
                    doc = json.loads(doc.removeprefix(b"data:"))
                    self.assertEqual(doc["result"]["capabilities"]["events"], {})

    def test_invalid_content_length_and_disconnect_handled_cleanly(self):
        for bad in (b"not-an-int", b"-10"):
            with self.subTest(content_length=bad):
                headers = [AUTH, (b"content-length", bad)]
                seen = _through_middleware([_part(b"{}")], headers)
                self.assertEqual(seen.app_read, [_part(b"{}")])
        for sequence in ([DISCONNECT], [_part(b'{"method":', more=True), DISCONNECT]):
            with self.subTest(sequence=sequence):
                self.assertEqual(_through_middleware(sequence).app_read, sequence)

    def test_unauthenticated_and_invalid_token_chunked_posts_rejected_live(self):
        for headers in ({}, {"Authorization": "Bearer invalid-token"}):
            with self.subTest(headers=headers):
                self.assertEqual(_chunked_post(live().url, 5 * MIB, headers), 401)

    def test_authenticated_body_over_cap_reaches_tool_and_sdk_413_limit(self):
        srv = live()
        auth = {"Authorization": f"Bearer {srv.token('large-payload-client')}"}
        arguments = {"chat": "Anna", "file_content": "x" * 80 * 1024, "file_name": "a"}
        params = {"name": "send_message", "arguments": arguments}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        payload = json.dumps(call).encode()
        headers = auth | {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-11-25",
        }

        async def chunks():
            for offset in range(0, len(payload), 16 * 1024):
                yield payload[offset : offset + 16 * 1024]

        async def post_all():
            async with httpx2.AsyncClient(timeout=15) as http:
                return [
                    (await http.post(f"{srv.url}/mcp", headers=headers, content=c))
                    for c in (payload, chunks(), b"A" * (4 * MIB + 1024))
                ]

        statuses = [r.status_code for r in run(post_all())]
        self.assertEqual(statuses, [200, 200, 413])
        self.assertEqual(len(write_calls()), 2)
        self.assertEqual(_chunked_post(srv.url, 5 * MIB, auth), 413)


if __name__ == "__main__":
    unittest.main()
