import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import types

import pytest
from conftest import NOW, Fake, message
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import act, auth, call, local, tg
from telex import server as srv


@pytest.fixture(params=["windows"] if os.name == "nt" else ["socket", "windows"])
async def door(request, socket_dir, monkeypatch):
    for module in (local, call):
        monkeypatch.setattr(module, "WINDOWS", request.param == "windows")
    monkeypatch.setattr(srv, "STATE", socket_dir)
    monkeypatch.setattr(call, "STATE", str(socket_dir))
    monkeypatch.setattr(tg, "FILES", socket_dir / "files")
    account = Fake()
    mcp, app = local.Server("Telex"), srv.Telex([account], "http://x")
    mcp.state = socket_dir
    srv.register(mcp, app)
    async with await local.listen(mcp, app):
        yield account, socket_dir


async def run(monkeypatch, *words, stdin=""):
    monkeypatch.setattr(sys, "argv", ["telex", *words])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return await asyncio.to_thread(call.main)



def calls(state):
    return [json.loads(x) for x in (state / "calls.jsonl").read_text().splitlines()]


async def test_read_and_its_trace(door, monkeypatch, capsys):
    account, state = door
    assert await run(monkeypatch, "read", "chat=@masha", "limit=2", "--plain") == 0
    assert json.loads(capsys.readouterr().out)["messages"]
    [line] = calls(state)
    assert (line["tool"], line["via"], line["error"]) == ("read", "local", "")
    assert "masha" not in (state / "calls.jsonl").read_text()


async def test_a_stranger_does_not_get_in(door, monkeypatch, capsys):
    account, state = door
    if not call.WINDOWS:
        assert (state / "telex.sock").stat().st_mode & 0o077 == 0
        return
    port = (state / "telex.door").read_text().split()[0]
    (state / "telex.door").write_text(f"{port} guessed")
    assert await run(monkeypatch, "send", "chat=@masha", "text=hi") == 1
    assert not account.sent


async def test_the_answer_is_whole(door, monkeypatch, capsys):
    monkeypatch.setattr(srv, "MAX_CHARS", 50)
    await run(monkeypatch, "read", "chat=@masha", "--plain")
    assert "truncated" not in json.loads(capsys.readouterr().out)


async def test_a_word_it_does_not_know_stops_the_call(door, monkeypatch, capsys):
    account, state = door
    assert await run(monkeypatch, "send", "chat=@masha", "text=да", "replyto=5") == 1
    assert "send has no replyto; it takes chat, text" in capsys.readouterr().err
    assert not account.sent and calls(state)[-1]["error"]


async def test_text_from_stdin_stays_text(door, monkeypatch, capsys):
    account, _ = door
    assert await run(monkeypatch, "send", "chat=@masha", "text=-", stdin="12345") == 0
    assert account.sent[-1].message == "12345"


async def test_an_action(door, monkeypatch, capsys):
    account, _ = door
    assert await run(monkeypatch, "act", "react", "chat=@masha", "message_id=5", "emoji=👍") == 0
    assert account.sent[-1].msg_id == 5


async def test_a_change_repeated_by_an_impatient_caller_happens_once(door, monkeypatch, capsys):
    account, _ = door
    gate, plain = asyncio.Event(), account.send_message

    async def slow(*a, **k):
        await gate.wait()
        return await plain(*a, **k)
    monkeypatch.setattr(account, "send_message", slow)
    monkeypatch.setattr(local, "PATIENCE", 0.05)
    words = "send", "chat=@masha", "text=раз"
    assert await run(monkeypatch, *words) == 1
    assert "not be done twice" in capsys.readouterr().err
    gate.set()
    assert await run(monkeypatch, *words) == 0 and len(account.done) == 1
    assert await run(monkeypatch, *words) == 0 and len(account.done) == 2


SEND = "send", "chat=@masha", "text=раз"


UNIX = pytest.mark.skipif(os.name == "nt", reason="there are no Unix sockets in Python on Windows")


def dies_before_it_reads(state):
    with socket.socket(socket.AF_UNIX) as wire:
        wire.connect(str(state / "telex.sock"))
        wire.sendall("\0".join([os.getcwd(), *SEND]).encode())
        wire.shutdown(socket.SHUT_WR)
        assert wire.recv(1, socket.MSG_PEEK) == b"0"


def dies_before_it_tells(state):
    unread, stdout = os.pipe()
    os.close(unread)
    with os.fdopen(stdout, "wb") as nobody:
        done = subprocess.run([sys.executable, "-m", "telex.call", *SEND], stdout=nobody, stderr=subprocess.PIPE,
                              env=os.environ | {"TELEX_STATE": str(state)}, check=False)
    assert done.returncode and b"BrokenPipe" in done.stderr


@pytest.mark.parametrize("dies", [dies_before_it_reads, dies_before_it_tells])
async def test_a_change_whose_answer_nobody_took_is_not_done_again(door, monkeypatch, capsys, dies):
    account, state = door
    if call.WINDOWS:
        pytest.skip("these two speak to a Unix socket")
    await asyncio.to_thread(dies, state)
    assert len(account.done) == 1
    assert await run(monkeypatch, *SEND) == 0 and len(account.done) == 1
    assert '"id":77' in capsys.readouterr().out
    assert await run(monkeypatch, *SEND) == 0 and len(account.done) == 2


async def test_a_named_change_happens_once_even_when_its_answer_was_read(door, monkeypatch, capsys):
    account, _ = door
    account.fail = errors.ChatWriteForbiddenError(None)
    assert await run(monkeypatch, *SEND, "--once=a") == 1
    account.fail, account.sent = None, []
    assert [await run(monkeypatch, *SEND, "--once=a") for _ in range(3)] == [0] * 3 and len(account.done) == 1
    [first, *others] = capsys.readouterr().out.splitlines()
    assert others == [first] * 2
    assert await run(monkeypatch, *SEND, "--once=b") == 0 and len(account.done) == 2
    assert await run(monkeypatch, *SEND) == 0 and len(account.done) == 3
    assert await run(monkeypatch, *SEND, "--once=") == 1 and len(account.done) == 3
    assert "needs a key" in capsys.readouterr().err


async def test_a_named_change_ignores_plain_position_and_working_directory(door, monkeypatch, capsys, tmp_path):
    account, _ = door
    other = tmp_path / "other"
    other.mkdir()
    assert await run(monkeypatch, *SEND, "--once=k1") == 0
    marked = capsys.readouterr().out
    assert await run(monkeypatch, "--plain", "--once=k1", *SEND) == 0
    plain = capsys.readouterr().out
    assert len(account.done) == 1
    assert plain == local.bare(marked)

    assert await run(monkeypatch, "--plain", *SEND, "--once=k2") == 0
    plain_first = capsys.readouterr().out
    monkeypatch.chdir(other)
    assert await run(monkeypatch, "--once=k2", *SEND) == 0
    marked_second = capsys.readouterr().out
    assert len(account.done) == 2
    assert plain_first == local.bare(marked_second)


async def test_a_named_send_of_a_file_is_the_same_while_its_path_is(door, monkeypatch, capsys, tmp_path):
    account, _ = door
    sent = []

    async def takes(peer, file, **_):
        sent.append(file)
        return message(77, 101, "")
    monkeypatch.setattr(account, "send_file", takes)
    for name in "ab":
        (tmp_path / name).mkdir()
        (tmp_path / name / "note.txt").write_text(f"from {name}")
    words = "send", "chat=@masha", "files=note.txt", "--once=f"
    monkeypatch.chdir(tmp_path / "a")
    assert await run(monkeypatch, *words) == 0 and len(sent) == 1
    (tmp_path / "a/note.txt").unlink()
    if os.name != "nt":  # a link that now leads to another file
        (tmp_path / "a/note.txt").symlink_to(tmp_path / "b/note.txt")
    assert await run(monkeypatch, *words) == 0 and len(sent) == 1
    monkeypatch.chdir(tmp_path / "b")
    assert await run(monkeypatch, "send", "chat=@masha", f"files={tmp_path / 'a/note.txt'}", "--once=f") == 0 and len(sent) == 1
    assert await run(monkeypatch, *words) == 0 and len(sent) == 2


async def test_a_file_of_a_user_who_does_not_exist_is_an_answer(door, monkeypatch, capsys):
    assert await run(monkeypatch, "send", "chat=@masha", "files=~nobody-here/x") == 1
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("place", [0, 1, 2])
async def test_a_named_script_happens_once_wherever_its_name_stands(door, monkeypatch, capsys, place):
    account, _ = door
    words = ["run", '{"tool": "send", "args": {"chat": "@masha", "text": "раз"}}']
    words.insert(place, "--once=s")
    assert [await run(monkeypatch, *words) for _ in range(2)] == [0, 0] and len(account.done) == 1


async def test_a_script_that_failed_says_so_wherever_its_name_stands(door, monkeypatch, capsys):
    assert await run(monkeypatch, "--plain", "run", '{"tool": "nothing"}') == 1


@UNIX
async def test_a_change_that_was_done_stays_done_when_the_service_leaves_before_the_receipt(socket_dir, monkeypatch, capsys):
    monkeypatch.setattr(call, "STATE", str(socket_dir))
    asked = []

    async def leaves(reader, writer):
        asked.append(await reader.read(-1) if not asked else await reader.read(1))
        if len(asked) == 1:
            writer.write(b"0 r1\nsent")
            writer.close()
        else:
            writer.transport.abort()
    async with await asyncio.start_unix_server(leaves, socket_dir / "telex.sock"):
        assert await run(monkeypatch, *SEND) == 0
    assert capsys.readouterr().out == "sent" and len(asked) == 2


async def test_a_withdrawn_key_takes_its_pair_along(tmp_path):
    (tmp_path / "owner.json").write_text("{}")
    owner = auth.Owner("http://x", tmp_path)
    client = types.SimpleNamespace(client_id="c")
    one, other = owner.issue("c", [], None), owner.issue("c", [], None)
    await owner.revoke_token(await owner.load_access_token(one.access_token))
    assert await owner.load_refresh_token(client, one.refresh_token) is None
    assert await owner.load_refresh_token(client, other.refresh_token)
    await owner.revoke_token(await owner.load_refresh_token(client, other.refresh_token))
    assert await owner.load_access_token(other.access_token) is None


async def test_a_used_key_is_dead(tmp_path):
    (tmp_path / "owner.json").write_text("{}")
    owner = auth.Owner("http://x", tmp_path)
    used = await owner.load_refresh_token(types.SimpleNamespace(client_id="c"), owner.issue("c", [], None).refresh_token)
    await owner.exchange_refresh_token(types.SimpleNamespace(client_id="c"), used, [])
    with pytest.raises(auth.TokenError):
        await owner.exchange_refresh_token(types.SimpleNamespace(client_id="c"), used, [])


@UNIX
async def test_a_service_that_dies_is_no_success(socket_dir, monkeypatch, capsys):
    monkeypatch.setattr(call, "STATE", str(socket_dir))

    async def dies(reader, writer):
        await reader.read(-1)
        writer.close()
    async with await asyncio.start_unix_server(dies, socket_dir / "telex.sock"):
        assert await run(monkeypatch, "send", "chat=@masha", "text=x") == 1
    assert "look at the chat" in capsys.readouterr().err


async def test_a_script_given_again_joins_the_one_at_work(door, monkeypatch):
    account, _ = door
    gate, plain = asyncio.Event(), account.send_message

    async def slow(*a, **k):
        await gate.wait()
        return await plain(*a, **k)
    monkeypatch.setattr(account, "send_message", slow)
    lines = '{"tool": "send", "args": {"chat": "@masha", "text": "раз"}}'
    both = [asyncio.create_task(asyncio.to_thread(call.ask, ["run", lines])) for _ in range(2)]
    await asyncio.sleep(0.2)
    gate.set()
    assert [code for code, _ in await asyncio.gather(*both)] == [0, 0] and len(account.done) == 1


async def test_failures_have_codes(door, monkeypatch, capsys):
    account, state = door
    assert await run(monkeypatch, "read", "chat=777000") == 1

    async def flood(*a, **k):
        raise errors.FloodWaitError(None, 9)
    monkeypatch.setattr(account, "page", flood)
    assert await run(monkeypatch, "read", "chat=@masha") == 5
    assert "wait 9 s" in capsys.readouterr().err
    assert [c["error"] for c in calls(state)] == ["Refused", "FloodWaitError"]


async def test_batch_from_stdin_returns_each_result_and_refuses_changes(door, monkeypatch, capsys):
    account, _ = door
    assert await run(monkeypatch, "help") == 0
    assert "batch calls=-" in capsys.readouterr().out
    requests = [
        {"tool": "read", "args": {"chat": "101", "limit": 1}},
        {"tool": "send", "args": {"chat": "101", "text": "нет"}},
        {"tool": "read", "args": {"chat": "102", "limit": 1}},
    ]
    assert await run(monkeypatch, "--plain", "batch", "calls=-", stdin=json.dumps(requests)) == 0
    first, refused, last = json.loads(capsys.readouterr().out)["answers"]
    assert first["result"]["chat"]["id"] == 101 and first["result"]["seen"] == 2
    assert refused["tool"] == "send" and "a batch only reads" in refused["error"]
    assert not any(isinstance(r, f.messages.SendMessageRequest) for r in account.sent)
    assert last["result"]["chat"]["id"] == 102 and last["result"]["messages"] == []


async def test_many_calls_in_one_run(door, monkeypatch, capsys):
    lines = [{"tool": "read", "args": {"chat": "@masha"}}, {"tool": "nope"}]
    assert await run(monkeypatch, "run", stdin="\n".join(map(json.dumps, lines))) == 1
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["messages"] and "nope" in second["error"]
    assert await run(monkeypatch, "run", stdin=json.dumps(lines[0])) == 0
    capsys.readouterr()
    await run(monkeypatch, "status")
    status = json.loads(capsys.readouterr().out)
    assert status["calls_7_days"]["read"]["calls"] == 2 and status["calls_7_days"]["unknown"]


async def test_a_file_is_saved_and_the_spool_is_empty(door, monkeypatch, capsys):
    account, state = door

    async def fetched(*asked):
        (state / "files").mkdir(exist_ok=True)
        (state / "files" / "t").write_bytes(b"x\xff")
        return [(state / "files" / "t", "../a.bin", "")]
    monkeypatch.setattr(srv.Telex, "fetched", lambda self, *a: fetched(*a))
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=5", f"to={state}") == 0
    assert (state / "a.bin").read_bytes() == b"x\xff" and not list((state / "files").iterdir())
    (state / "a.bin").write_bytes(b"the owner's own")
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=5", f"to={state}") == 0
    assert (state / "a-2.bin").read_bytes() == b"x\xff"
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=5", f"to={state}/a.bin") == 1
    assert (state / "a.bin").read_bytes() == b"the owner's own" and not (state / "a-3.bin").exists()


@pytest.mark.parametrize("links", [True, False])
def test_a_saved_file_is_not_copied_where_the_disk_can_link(tmp_path, monkeypatch, links):
    spool, copied, copy = tmp_path / "t", [], local.shutil.copyfileobj
    spool.write_bytes(b"x")
    monkeypatch.setattr(local.shutil, "copyfileobj", lambda *a: (copied.append(1), copy(*a)))
    if not links:
        def link(*_):
            raise OSError(18, "Invalid cross-device link")
        monkeypatch.setattr(local.os, "link", link)
    assert local.keep(spool, tmp_path / "a", free=False) == tmp_path / "a"
    spool.unlink()
    assert (tmp_path / "a").read_bytes() == b"x" and bool(copied) != links


async def test_help_names_the_arguments(door, monkeypatch, capsys):
    assert await run(monkeypatch, "help", "act") == 0
    assert "react" in capsys.readouterr().out


def test_words_of_an_action_stay_words(tmp_path):
    for word in ("2026", "true", "[1]", "007"):
        for key in ("text", "title", "question"):
            assert local.meaning(["act", "edit", f"{key}={word}"], tmp_path)[1]["args"] == {key: word}
    assert local.meaning(["act", "pin", "message_id=5", "silent=true"], tmp_path)[1]["args"] == {"message_id": 5, "silent": True}


def test_every_argument_that_is_words_is_known():
    every = [p for fn in act.ACTIONS.values() for p in act.takes(fn).values()]
    assert {p.name for p in every if p.annotation in (str, str | None)} - {"to", "user"} == local.WORDS


async def test_service_down(socket_dir, monkeypatch, capsys):
    monkeypatch.setattr(call, "STATE", str(socket_dir))
    assert await run(monkeypatch, "status") == 3


def test_the_command_starts_light():
    code = "import sys; sys.path.insert(0, '.'); import telex.call; print([m for m in ('telethon', 'mcp', 'json', 're') if m in sys.modules])"
    assert subprocess.check_output([sys.executable, "-IS", "-c", code], text=True).strip() == "[]"


async def test_local_files_are_sent(door, monkeypatch, capsys):
    account, state = door
    (state / "отчет.txt").write_text("привет")
    _, args, _ = local.meaning(["send", "chat=me", "files=отчет.txt"], state)
    with local.lent(args) as args:
        [f] = args["files"]
        assert f["name"] == "отчет.txt" and tg.file_bytes(f)[0].endswith(f["token"])


async def test_an_album_comes_whole(door, monkeypatch, capsys):
    account, state = door

    def photo(i, album):
        m = message(i, 101, "")
        m.grouped_id = album
        m.media = t.MessageMediaPhoto(photo=t.Photo(i, 2, b"", NOW, [t.PhotoSize("x", 5, 6, 7)], 4))
        return m

    here = {i: photo(i, a) for i, a in ((4, 1), (5, 8), (6, 8), (7, None))}

    async def get(peer, ids):
        return [here.get(i) for i in ids] if isinstance(ids, list) else here[ids]

    async def fetch(m, path):
        path.write_bytes(bytes([m.id]))
    monkeypatch.setattr(account, "get_messages", get)
    monkeypatch.setattr(account, "fetch", fetch)
    goal = state / "new"
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=6", "album=true",
                     f"to={goal}") == 0
    assert sorted(p.read_bytes() for p in goal.iterdir()) == [b"\5", b"\6"]
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=6", f"to={goal}") == 0
    assert len(list(goal.iterdir())) == 2 and not list((state / "files").iterdir())


def pictures(account, monkeypatch, *there, broken=()):
    """Messages `there` hold a picture each. Returns what Telegram was asked for."""
    asked = []

    def photo(i):
        m = message(i, 101, "")
        m.media = t.MessageMediaPhoto(photo=t.Photo(i, 2, b"", NOW, [t.PhotoSize("x", 5, 6, 7)], 4))
        return m

    async def get(peer, ids):
        asked.append(ids)
        return [photo(i) if i in there else None for i in ids]

    async def fetch(m, path):
        path.write_bytes(bytes([m.id]))
        if m.id in broken:
            raise errors.FloodWaitError(request=None, capture=90)
    monkeypatch.setattr(account, "get_messages", get)
    monkeypatch.setattr(account, "fetch", fetch)
    return asked


async def test_files_of_several_messages_come_in_one_call(door, monkeypatch, capsys):
    account, state = door
    asked = pictures(account, monkeypatch, 5, 7, 9)
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=9,5,7,5", f"to={state / 'new'}") == 0
    saved = capsys.readouterr().out.splitlines()
    assert [open(p, "rb").read() for p in saved] == [b"\x09", b"\x05", b"\x07"]
    assert asked == [[9, 5, 7]] and len(calls(state)) == 1 and not list((state / "files").iterdir())


async def test_a_message_without_a_file_is_named_before_anything_is_saved(door, monkeypatch, capsys):
    account, state = door
    pictures(account, monkeypatch, 5)
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=5,6,8", f"to={state / 'new'}") == 1
    assert "no file in messages 6, 8" in capsys.readouterr().err and not (state / "new").exists()


async def test_when_one_of_several_files_fails_nothing_is_left_behind(door, monkeypatch, capsys):
    account, state = door
    pictures(account, monkeypatch, 5, 6, broken=[6])
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=5,6", f"to={state / 'new'}") == 5
    assert not (state / "new").exists() and not list((state / "files").iterdir())


@pytest.mark.parametrize(("words", "why"), [
    (["message_id=5,x", "to=new"], "message_id"),
    (["message_id=5,6"], "to=FOLDER"),
    (["message_id=5,6", "to=-"], "to=FOLDER"),
    (["message_id=5,6", "album=true", "to=new"], "album"),
    (["message_id=" + ",".join(map(str, range(1, 102))), "to=new"], "100"),
])
async def test_several_files_are_refused_in_words(door, monkeypatch, capsys, words, why):
    account, state = door
    asked = pictures(account, monkeypatch, 5, 6)
    assert await run(monkeypatch, "file", "chat=@masha", *words) == 1
    assert why in capsys.readouterr().err and not asked


async def test_a_folder_that_is_named_as_one_is_made(door, monkeypatch, capsys):
    account, state = door
    pictures(account, monkeypatch, 5)

    async def one(peer, ids, many=account.get_messages):
        return (await many(peer, [ids]))[0]
    monkeypatch.setattr(account, "get_messages", one)
    assert await run(monkeypatch, "file", "chat=@masha", "message_id=5", f"to={state}/deep/new/") == 0
    assert [p.read_bytes() for p in (state / "deep" / "new").iterdir()] == [b"\5"]


@UNIX
def test_the_launcher_runs_the_command(socket_dir, monkeypatch):
    from telex import cli

    monkeypatch.setenv("HOME", str(socket_dir))
    (socket_dir / ".local/bin").mkdir(parents=True)
    cli.launcher()
    done = subprocess.run([socket_dir / ".local/bin/telex", "status"], capture_output=True,
                          text=True, check=False)
    assert done.returncode == 3 and "not running" in done.stderr


async def test_a_text_cannot_name_another_chat(door, monkeypatch, capsys):
    account, _ = door
    assert await run(monkeypatch, "send", "chat=@masha", "text=-", stdin="hi\0chat=300") == 2
    assert await run(monkeypatch, "send", "chat=@masha", "text=hi", "chat=300") == 1
    said = capsys.readouterr().err
    assert "NUL" in said and "twice" in said


def test_help_on_a_russian_windows(monkeypatch):
    """Git Bash hands over a pipe in cp1251, which has no emoji."""
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1251")
    monkeypatch.setattr(call, "WINDOWS", True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "argv", ["telex", "help"])
    assert call.main() == 0
    out.flush()
    assert "👍" in out.buffer.getvalue().decode()
