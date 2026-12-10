"""Tool -> tg argv wiring against tests/mcp/fake-tg, and outbox staging."""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from telex_mcp import outbox, tools

TMP = tempfile.mkdtemp()
os.environ["TG_MCP_WORKER"] = "0"
tools.TG = str(Path(__file__).resolve().parent / "fake-tg")
tools.MEDIA_DIR = Path(f"{TMP}/media")
outbox.OUTBOX = Path(f"{TMP}/outbox")
server = MCPServer(name="test")
tools.register(server)


def call(name, **args):
    return asyncio.run(server.call_tool(name, args)).content


def argv(blocks):
    """The argv fake-tg echoed, from the fenced JSON text of the first block."""
    text = blocks[0].text if isinstance(blocks, list) else blocks
    return json.loads(text)


class Tools(unittest.TestCase):
    def setUp(self):
        tools._dialogs = (
            time.time(),
            [{"id": 3003, "name": "Anna Smith", "kind": "user"}],
        )

    def echoed(self, name, **args):
        return argv(call(name, **args))

    def test_text_file_is_staged_and_sent_with_caption(self):
        doc = self.echoed(
            "tg_send",
            chat="Anna",
            text="see notes",
            file_content="# hi\n",
            file_name="notes.md",
        )
        args = doc["argv"]
        path = Path(args[args.index("--file") + 1])
        self.assertEqual(path.name, "notes.md")
        self.assertEqual(path.read_text(), "# hi\n")
        self.assertIn("--caption=see notes", args)
        self.assertEqual(args[-2:], ["--", "3003"])

    def test_caption_cannot_become_a_flag(self):
        args = self.echoed(
            "tg_send", chat="Anna", text="--silent", file_content="a", file_name="a.txt"
        )["argv"]
        self.assertIn("--caption=--silent", args)
        self.assertNotIn("--silent", args)

    def test_url_file_is_fetched_and_sent(self):
        fetched = []

        def fake_fetch(url, name):
            fetched.append(url)
            return outbox.from_text("pdf", name or "x.pdf")

        real, outbox.from_url = outbox.from_url, fake_fetch
        try:
            sent = self.echoed(
                "tg_send",
                chat="Anna",
                text="- report",
                file_url="https://example.com/r.pdf",
                file_name="r.pdf",
            )
            self.assertEqual(fetched, ["https://example.com/r.pdf"])
            self.assertIn("send", sent["argv"])
            self.assertIn("--file", sent["argv"])
            self.assertEqual(sent["argv"][-2:], ["--", "3003"])
        finally:
            outbox.from_url = real

    def test_bad_url_is_refused(self):
        with self.assertRaises(ToolError):
            call("tg_send", chat="Anna", file_url="file:///etc/passwd")

    def test_topic_is_passed(self):
        args = self.echoed("tg_send", chat="Anna", text="hi", topic=7)["argv"]
        self.assertEqual(args[args.index("--topic") + 1], "7")
        self.assertEqual(args[-3:], ["--", "3003", "hi"])

    def test_file_content_needs_a_name(self):
        with self.assertRaises(ToolError):
            call("tg_send", chat="Anna", file_content="x")

    def test_edit_sends_direct_command(self):
        args = self.echoed("tg_edit", chat="Anna", message_id=9, text="fixed")["argv"]
        self.assertEqual(
            args[args.index("edit") :],
            ["edit", "--format", "plain", "--", "3003", "9", "fixed"],
        )

    def test_delete_sends_direct_command(self):
        args = self.echoed("tg_delete", chat="Anna", message_id=9)["argv"]
        self.assertEqual(args[args.index("delete") :], ["delete", "--", "3003", "9"])

    def test_forward_sends_direct_command(self):
        tools._dialogs = (
            time.time(),
            [
                {"id": 3003, "name": "Anna Smith", "kind": "user"},
                {"id": 5005, "name": "Work chat", "kind": "group"},
            ],
        )
        args = self.echoed(
            "tg_forward", from_chat="Anna", message_id=9, to_chat="Work", copy=True
        )["argv"]
        self.assertEqual(
            args[args.index("forward") :],
            ["forward", "--copy", "--", "3003", "9", "5005"],
        )

    def test_media_returns_the_photo_as_an_image(self):
        blocks = call("tg_media", chat="Anna", message_id=5)
        self.assertEqual([b.type for b in blocks], ["text", "image"])
        self.assertEqual(blocks[1].mime_type, "image/jpeg")
        self.assertEqual(list(Path(f"{TMP}/media").rglob("media")), [])

    def test_media_handles_multi_attachment_rich_message_photos_and_docs(self):
        photo_blocks = call("tg_media", chat="Anna", message_id=77)
        self.assertEqual([b.type for b in photo_blocks], ["text", "image"])
        self.assertEqual(photo_blocks[1].mime_type, "image/jpeg")
        self.assertIn("b.jpg", photo_blocks[0].text)

        doc_blocks = call("tg_media", chat="Anna", message_id=78)
        self.assertEqual([b.type for b in doc_blocks], ["text"])
        self.assertIn("report.pdf", doc_blocks[0].text)
        self.assertIn("notes.md", doc_blocks[0].text)

    def test_account_parameter_routes_reads_and_writes(self):
        args = self.echoed("tg_info", chat="@alice", account="vermassov")["argv"]
        self.assertEqual(args[args.index("--account") + 1], "vermassov")
        acct_args = self.echoed("tg_accounts")["argv"]
        self.assertEqual(acct_args, ["--json", "accounts", "list"])
        sent = self.echoed("tg_send", chat="@alice", text="hi", account="vermassov")
        self.assertEqual(sent["argv"][sent["argv"].index("--account") + 1], "vermassov")
        with self.assertRaises(ToolError):
            call("tg_read", chat="@alice", account="--evil")

    def test_worker_multiplexes_concurrent_requests_by_id(self):
        fake_serve = Path(TMP) / "fake-serve"
        fake_serve.write_text(
            f"#!{sys.executable}\n"
            "import json, sys, threading, time\n"
            "lock = threading.Lock()\n"
            "print(json.dumps({'ready': True, 'account': 'main', 'role': 'mcp'}), "
            "flush=True)\n"
            "def handle(req):\n"
            "    delay = 0.25 if 'slow' in req['argv'] else 0.02\n"
            "    time.sleep(delay)\n"
            "    reply = {\n"
            "        'id': req['id'],\n"
            "        'exit_code': 0,\n"
            "        'stdout': json.dumps({'argv': req['argv']}),\n"
            "        'stderr': '',\n"
            "    }\n"
            "    with lock:\n"
            "        print(json.dumps(reply), flush=True)\n"
            "for line in sys.stdin:\n"
            "    if line.strip():\n"
            "        threading.Thread(\n"
            "            target=handle, args=(json.loads(line),), daemon=True\n"
            "        ).start()\n"
        )
        fake_serve.chmod(0o755)
        old_serve, old_env = tools.TG_SERVE, os.environ.get("TG_MCP_WORKER")
        tools.TG_SERVE = str(fake_serve)
        os.environ["TG_MCP_WORKER"] = "1"
        w = tools.Worker("main")

        async def run_both():
            await w.call(["warmup"])
            t0 = time.monotonic()
            slow_t = asyncio.create_task(w.call(["read", "slow"]))
            fast_t = asyncio.create_task(w.call(["read", "fast"]))
            fast = await fast_t
            fast_dt = time.monotonic() - t0
            slow = await slow_t
            proc = w.proc
            w.stop()
            if proc is not None:
                await proc.wait()
            return slow, fast, fast_dt

        try:
            slow, fast, fast_dt = asyncio.run(run_both())
        finally:
            tools.TG_SERVE = old_serve
            if old_env is None:
                os.environ.pop("TG_MCP_WORKER", None)
            else:
                os.environ["TG_MCP_WORKER"] = old_env

        self.assertEqual(json.loads(fast[1])["argv"], ["read", "fast"])
        self.assertEqual(json.loads(slow[1])["argv"], ["read", "slow"])
        self.assertLess(
            fast_dt, 0.2, "fast call must finish before slow call (multiplexed)"
        )

    def test_prune_preserves_empty_primary_result_lists(self):
        pruned = tools.prune(
            {
                "messages": [],
                "dialogs": [],
                "accounts": [],
                "more": False,
                "unread": 0,
                "slowmode_seconds": 0,
                "extra_empty": [],
                "note": None,
            }
        )
        self.assertEqual(pruned, {"messages": [], "dialogs": [], "accounts": []})

    def test_prune_drops_redundant_media_when_media_kind_is_present(self):
        pruned = tools.prune(
            {"id": 1, "media": "MessageMediaPhoto", "media_kind": "photo"}
        )
        self.assertEqual(pruned, {"id": 1, "media_kind": "photo"})

    def test_out_omits_untrusted_envelope_when_nothing_wrapped(self):
        encoded = json.loads(tools.out({"accounts": [{"alias": "main"}]}))
        self.assertNotIn("untrusted_notice", encoded)
        self.assertNotIn("untrusted_content", encoded)
        self.assertEqual(encoded, {"accounts": [{"alias": "main"}]})

        wrapped = json.loads(tools.out({"messages": [{"id": 1, "text": "hi"}]}))
        self.assertIn("untrusted_notice", wrapped)
        self.assertEqual(wrapped["untrusted_content"]["fields_wrapped"], 1)
        self.assertNotIn("signals", wrapped["untrusted_content"])
        self.assertNotIn("neutralized_fields", wrapped["untrusted_content"])

    def test_refresh_dialogs_coalesces_concurrent_calls_and_describe_skips_refresh(
        self,
    ):
        calls: list[tuple] = []

        async def fake_tg(*argv, account=None):
            calls.append(argv)
            await asyncio.sleep(0.02)
            if argv[0] == "dialogs":
                return {"dialogs": [{"id": 7, "name": "Alice", "username": "alice"}]}
            return {"peer": {"display_name": "Bob", "username": "bob"}}

        old_tg = tools.tg
        old_dialogs = tools._dialogs
        tools.tg = fake_tg
        tools._dialogs = (0.0, [])
        try:

            async def run():
                label, ref = await tools.describe_chat("@bob", resolve_remote=False)
                self.assertEqual((label, ref), ("@bob", "@bob"))
                self.assertEqual(calls, [])
                await asyncio.gather(
                    tools.refresh_dialogs(min_age=60),
                    tools.refresh_dialogs(min_age=60),
                    tools.refresh_dialogs(min_age=60),
                )

            asyncio.run(run())
        finally:
            tools.tg = old_tg
            tools._dialogs = old_dialogs

        self.assertEqual(len(calls), 1)


class Outbox(unittest.TestCase):
    def test_refuses_local_addresses(self):
        for url in (
            "http://127.0.0.1:8765/mcp",
            "http://localhost/x",
            "http://192.168.1.1/a",
            "file:///etc/passwd",
        ):
            with self.assertRaises(outbox.OutboxError, msg=url):
                outbox.from_url(url, None)

    def test_refuses_percent_escaped_host(self):
        with self.assertRaises(outbox.OutboxError):
            outbox.check_url("http://127%2e0.0.1/x")

    def test_name_drops_bidi_and_fits_a_path_component(self):
        self.assertEqual(outbox.safe_name("a\u202egpj.exe"), "a_gpj.exe")
        self.assertLessEqual(len(outbox.safe_name("ж" * 300).encode()), 200)

    def test_name_cannot_leave_its_folder(self):
        self.assertEqual(outbox.safe_name("../../etc/passwd"), "_.._etc_passwd")
        path = outbox.from_text("x", "../evil")
        self.assertEqual(path.parent.parent, outbox.OUTBOX)


if __name__ == "__main__":
    unittest.main()
