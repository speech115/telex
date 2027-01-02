import asyncio
import base64
import hashlib
import json
import re
import secrets
import socket
import threading
from types import SimpleNamespace

import httpx2 as httpx
import pyotp
import pytest
import uvicorn
from conftest import HISTORY, NOW, Fake, b64, message
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import MCPServer
from telethon import errors
from telethon.tl import functions as f

from telex import news, tg
from telex import server as srv
from telex.auth import Owner


@pytest.fixture(scope="module")
def password_scrypt():
    salt = secrets.token_bytes(16)
    hashed = hashlib.scrypt(b"p" * 16, salt=salt, n=2**15, r=8, p=1, maxmem=2**26).hex()
    return f"{salt.hex()}${hashed}"


@pytest.fixture
async def live(tmp_path, monkeypatch, password_scrypt):
    monkeypatch.setattr(srv, "STATE", tmp_path)
    monkeypatch.setattr(tg, "FILES", tmp_path / "files")
    totp = pyotp.random_base32()
    (tmp_path / "owner.json").write_text(json.dumps(
        {"password_scrypt": password_scrypt, "totp_secret": totp}))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    account, owner = Fake(), Owner(url, tmp_path)
    mcp = MCPServer("Telex", auth_server_provider=owner, auth=AuthSettings(
        issuer_url=url, resource_server_url=f"{url}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True)))
    srv.register(mcp, srv.Telex([account], url))
    mcp.custom_route("/login", methods=["GET", "POST"])(owner.login)
    web = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(stateless_http=True),
                                        log_level="error"))
    task = asyncio.create_task(web.serve([sock]))
    while not web.started:
        await asyncio.sleep(0.01)
    yield url, account, owner, totp
    web.should_exit = True
    await task


async def sign_in(url, totp, password="p" * 16, scope=None):
    async with httpx.AsyncClient(base_url=url) as http:
        back = "https://claude.ai/cb"
        client = (await http.post("/register", json={
            "redirect_uris": [back], "token_endpoint_auth_method": "none", "scope": scope})).json()
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        page = await http.get("/authorize", params={
            "client_id": client["client_id"], "redirect_uri": back, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"} | ({"scope": scope} if scope else {}))
        req = page.headers["location"].split("req=")[1]
        done = await http.post("/login", data={
            "req": req, "password": password, "totp": pyotp.TOTP(totp).now()})
        if done.status_code != 302:
            return None
        code = re.search(r"code=([^&]+)", done.headers["location"])[1]
        token = await http.post("/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": back,
            "client_id": client["client_id"], "code_verifier": verifier})
        return token.json()["access_token"]


async def call(url, token, name, **args):
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(headers=headers, timeout=60) as http:
        async with streamable_http_client(f"{url}/mcp", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                if name == "list":
                    return (await session.list_tools()).tools
                return await session.call_tool(name, args)


def text(result):
    return result.content[0].text


async def test_oauth_and_daily_tools(live):
    url, account, owner, totp = live
    assert (await httpx.AsyncClient().post(f"{url}/mcp", json={})).status_code == 401
    assert await sign_in(url, totp, "wrong") is None
    token = await sign_in(url, totp)
    tools = await call(url, token, "list")
    assert [t.name for t in tools] == ["chats", "read", "search", "file", "send", "draft_message", "read_draft",
                                       "batch", "about", "act", "schema",
                                       "get", "do", "clone_status", "clone_run"]
    listed = text(await call(url, token, "chats"))
    assert "Маша" in listed and "12345" not in listed
    assert "привет" in text(await call(url, token, "read", chat="маша фед"))
    found = text(await call(url, token, "search", query="счет"))
    assert "счёт" in found and "12345" not in found
    assert "sendReaction" in text(await call(url, token, "schema", query="send reaction"))
    sent = await call(url, token, "send", chat="@masha", text="буду в 7")
    assert not sent.is_error and "Маша Фёдорова" in text(sent)
    own = await call(url, token, "send", chat="me", text="заметка")
    assert not own.is_error and json.loads(text(own)[8:-9])["messages"]
    assert not (await call(url, token, "search", query="счет", chat="me")).is_error
    assert '"send"' in (srv.STATE / "audit.jsonl").read_text()


def sends(account):
    return [r.message for r in account.sent if isinstance(r, f.messages.SendMessageRequest)]


async def test_a_message_is_held_back_when_something_new_came(live, monkeypatch):
    url, account, owner, _ = live
    one, two = (owner.issue(c, [], None).access_token for c in "ab")
    old = HISTORY[101]
    assert '"seen":2' in text(await call(url, one, "read", chat="@masha"))
    assert '"seen"' not in text(await call(url, one, "read", chat="@masha", before_id=2))
    monkeypatch.setitem(HISTORY, 101, [message(3, 101, "уже не надо"), *old])
    held = await call(url, one, "send", chat="@masha", text="буду в 7")
    assert held.is_error and "уже не надо" in text(held) and "seen=3" in text(held) and not sends(account)
    await call(url, one, "read", chat="@masha")
    assert (await call(url, one, "send", chat="@masha", text="буду в 7", seen=2)).is_error
    assert not (await call(url, two, "send", chat="@masha", text="раз")).is_error
    assert not (await call(url, one, "send", chat="@masha", text="два", seen=3)).is_error
    assert sends(account) == ["раз", "два"]


@pytest.mark.parametrize("tool, long", [("chats", 1), ("read", 4000), ("search", 4000)])
async def test_only_what_stands_in_the_answer_counts_as_seen(live, monkeypatch, tool, long):
    url, account, owner, _ = live
    one = owner.issue("a", [], None).access_token
    await call(url, one, "read", chat="@masha")
    news = [message(i, 101, f"счёт {i} " + "ж" * long) for i in range(12, 2, -1)]
    monkeypatch.setitem(HISTORY, 101, [*news, *HISTORY[101]])
    account.log.add([tg.brief(m) for m in news])
    account.latest[101] = (NOW, 12, False)
    how = {"chats": {}, "read": {"chat": "@masha"}, "search": {"query": "счёт", "local": True}}[tool]
    told = text(await call(url, one, tool, **how))
    shown = {i for i in range(3, 13) if f"счёт {i} " in told}
    held = await call(url, one, "send", chat="@masha", text="буду")
    assert held.is_error and shown and {i for i in range(3, 13) if f"счёт {i} " in text(held)} == set(range(3, 13)) - shown
    assert not (await call(url, one, "send", chat="@masha", text="буду")).is_error


@pytest.mark.parametrize("seen", [0, 77])
async def test_what_came_while_a_message_was_being_sent_is_not_seen(live, monkeypatch, seen):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token
    plain = account.send_message

    async def crossed(peer, words, **how):
        sent = await plain(peer, words, **how)
        monkeypatch.setitem(HISTORY, 101, [message(77, 101, words), message(76, 101, "не надо"), *HISTORY[101]])
        sent.id = 77
        return sent

    monkeypatch.setitem(HISTORY, 101, HISTORY[101])
    await call(url, token, "read", chat="@masha")
    monkeypatch.setattr(account, "send_message", crossed)
    assert '"id":77' in text(await call(url, token, "send", chat="@masha", text="раз"))
    monkeypatch.setattr(account, "send_message", plain)
    held = await call(url, token, "send", chat="@masha", text="два", seen=seen)
    assert held.is_error and "не надо" in text(held) and "раз" not in text(held)
    assert not (await call(url, token, "send", chat="@masha", text="три", seen=seen)).is_error


async def test_after_a_long_absence_what_was_not_shown_is_told_and_the_callers_word_ends_it(live, monkeypatch):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token
    await call(url, token, "read", chat="@masha")
    monkeypatch.setitem(HISTORY, 101, [message(i, 101, f"м{i}") for i in range(90, 0, -1)])
    await call(url, token, "read", chat="@masha")
    held = text(await call(url, token, "send", chat="@masha", text="раз"))
    assert "м60" in held and "м61" not in held and "older" in held
    assert not (await call(url, token, "send", chat="@masha", text="два", seen=90)).is_error
    assert not (await call(url, token, "send", chat="@masha", text="три")).is_error


async def test_one_unseen_message_is_found_under_two_hundred_seen(live, monkeypatch):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token
    await call(url, token, "read", chat="@masha")
    monkeypatch.setitem(HISTORY, 101, [message(i, 101, f"м{i}") for i in range(203, 0, -1)])
    await call(url, token, "read", chat="@masha", limit=200)
    held = text(await call(url, token, "send", chat="@masha", text="раз"))
    assert '"м3"' in held and '"м4"' not in held
    assert not (await call(url, token, "send", chat="@masha", text="раз")).is_error


async def test_what_was_there_before_the_first_look_is_no_news(live, monkeypatch):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token
    monkeypatch.setitem(HISTORY, 101, [message(3, 101, "давно тут"), *HISTORY[101]])
    account.latest[101] = (NOW, 3, False)
    account.log.add([tg.brief(HISTORY[101][1])])
    assert '"id":3' not in text(await call(url, token, "search", query="счёт", local=True))
    assert not (await call(url, token, "send", chat="@masha", text="раз")).is_error
    monkeypatch.setitem(HISTORY, 101, [message(4, 101, "стоп"), *HISTORY[101]])
    assert "стоп" in text(await call(url, token, "send", chat="@masha", text="два"))


async def test_what_the_caller_forwarded_himself_does_not_hold_him_back(live, monkeypatch):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token
    own = message(77, 101, "переслано")

    async def forwarded(*_, **__):
        monkeypatch.setitem(HISTORY, 101, [own, *HISTORY[101]])
        return [own]

    monkeypatch.setattr(account, "forward_messages", forwarded)
    monkeypatch.setitem(HISTORY, 101, HISTORY[101])
    await call(url, token, "read", chat="@masha")
    assert not (await call(url, token, "act", action="forward", args={"chat": -1000000000500, "message_id": 2, "to": "@masha"})).is_error
    assert not (await call(url, token, "send", chat="@masha", text="раз")).is_error
    monkeypatch.setitem(HISTORY, 101, [message(78, 101, "стоп"), *HISTORY[101]])
    assert (await call(url, token, "send", chat="@masha", text="два")).is_error
    assert sends(account) == ["раз"]


async def test_of_two_that_answer_at_once_one_is_held_back(live, monkeypatch):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token
    plain = account.send_message

    async def slowly(peer, words, **how):
        await asyncio.sleep(0.05)
        sent = await plain(peer, words, **how)
        monkeypatch.setitem(HISTORY, 101, [message(77, 101, words), *HISTORY[101]])
        return sent

    monkeypatch.setattr(account, "send_message", slowly)
    monkeypatch.setitem(HISTORY, 101, HISTORY[101])
    both = await asyncio.gather(*(call(url, token, "send", chat="@masha", text=x, seen=2) for x in "аб"))
    assert sorted(r.is_error for r in both) == [False, True] and len(sends(account)) == 1


async def test_when_reading_must_wait_the_updates_decide(live, monkeypatch):
    url, account, owner, _ = live
    token = owner.issue("c", [], None).access_token

    async def wait(*_, **__):
        raise errors.FloodWaitError(request=None, capture=3000)

    monkeypatch.setattr(account, "get_messages", wait)
    account.latest[101] = (None, 2, False)
    assert not (await call(url, token, "send", chat="@masha", text="да", seen=2)).is_error
    account.latest[101] = (None, 90, False)
    assert (await call(url, token, "send", chat="@masha", text="да", seen=80)).is_error


async def test_with_several_accounts_every_tool_names_them():
    one, two = Fake(), Fake()
    one.alias, two.alias = "main", "work"
    for accounts, told in (([one], False), ([one, two], True)):
        mcp = MCPServer("Telex")
        srv.register(mcp, srv.Telex(accounts, "http://x"))
        about = {t.name: t.description for t in await mcp.list_tools()}
        assert ("account: main, work; main if not named" in about["send"]) is told


async def test_errors_say_what_to_do(live):
    url, account, owner, totp = live
    token = owner.issue("c", [], None).access_token
    account.fail = errors.FloodWaitError(request=None, capture=42)
    assert "wait 42 s" in text(await call(url, token, "read", chat="@masha"))
    account.fail = ConnectionError()
    args = {"method": "messages.deleteMessages", "args": {"id": [5]}}
    assert "may have run" in text(await call(url, token, "do", **args))


async def test_who_asked_to_read_only_gets_no_more(live):
    url, account, owner, totp = live
    token = await sign_in(url, totp, scope="read_only")
    assert (await owner.load_access_token(token)).scopes == ["read_only"]
    changes = {
        "send": {"chat": "me", "text": "x"},
        "do": {"method": "messages.sendMessage", "args": {"peer": "me", "message": "x"}},
        "act": {"action": "react", "args": {"chat": "@masha", "message_id": 5, "emoji": "👍"}},
        "clone_run": {"source": "-1000000000500"},
        "file": {},
    }
    for name, args in changes.items():
        result = await call(url, token, name, **args)
        assert result.is_error and "read-only" in text(result), name
    assert not account.sent


@pytest.mark.parametrize("text", ["a\x00" * 10_000, "\x00" * 40_000, "слово " * 9000, "a" * 70_000 + "\x00" * 9000, "x", ""])
def test_every_part_of_a_text_fits_and_none_is_lost(text):
    parts = srv.parts_of(text)
    assert "".join(parts) == text
    about = {"part": 1, "parts": 99, "link": "x" * 200, "name": "n" * 255, "mime": "text/plain", "size": 1}
    assert all("truncated" not in srv.out({"text": p} | about) for p in parts)


async def test_a_long_text_file_is_read_in_parts(live, monkeypatch, tmp_path):
    url, _, owner, _ = live
    token = owner.issue("c", [], None).access_token
    whole = "".join(f"{i},строка \"{i}\"\n" for i in range(5000))
    (tmp_path / "t").write_bytes(whole.encode())

    async def fetched(self, *asked):
        return [(tmp_path / "t", "a.csv", "text/csv")]
    monkeypatch.setattr(srv.Telex, "fetched", fetched)

    async def part(n):
        return json.loads(re.sub(r"⟦/?\w+⟧", "", text(await call(url, token, "file", chat="@masha", message_id=5, part=n))))
    first = await part(1)
    assert "truncated" not in first and first["parts"] > 1 and first["name"] == "a.csv"
    assert "".join([(await part(n + 1))["text"] for n in range(first["parts"])]) == whole
    async with httpx.AsyncClient() as http:
        assert (await http.get(first["link"])).text == whole
    beyond = await call(url, token, "file", chat="@masha", message_id=5, part=first["parts"] + 1)
    assert beyond.is_error and "parts" in text(beyond)
    (tmp_path / "t").write_text("коротко", "utf-8")
    assert await part(1) == {"text": "коротко"}


async def test_phone_uploads_a_file_once(live):
    url, account, owner, totp = live
    token = owner.issue("c", [], None).access_token
    slot = json.loads(text(await call(url, token, "file")))
    async with httpx.AsyncClient() as http:
        assert (await http.put(slot["put"], content=b"%PDF")).status_code == 200
        assert (await http.put(slot["put"], content=b"evil")).status_code == 409
        assert (await http.get(f"{url}/f/nope")).status_code == 404
    for file, data in (({"name": "a.pdf", "token": slot["token"]}, b"%PDF"), ({"name": "b.txt", "text": "ё"}, "ё".encode()),
                       ({"name": "c.bin", "base64": b64(b"123")}, b"123")):
        await call(url, token, "send", chat="@masha", files=[file])
        assert [r.bytes for r in account.sent if isinstance(r, f.upload.SaveFilePartRequest)] == [data]
        assert f.messages.SendMediaRequest in [type(r) for r in account.sent]
        account.sent.clear()
    bad = await call(url, token, "send", chat="@masha", files=[{"token": "../../etc/passwd"}])
    assert bad.is_error and not account.done


async def test_log_keeps_deleted_and_edits():
    log = tg.Log(":memory:")
    row = tg.brief(message(1, 101, "старый текст"))
    row["chat_id"] = 101
    log.add([row, {**row, "id": 2, "chat_id": -1000000000500}])
    log.add([{**row, "text": "новый счёт"}])
    assert not [r for r in log.search("старый", 101, 5)]
    log.deleted([1, 2], None)
    assert log.search("счет", None, 5)[0]["deleted"]
    assert "deleted" not in log.search("старый", None, 5)[0]


def test_long_answers_stay_valid_json():
    raw = srv.out([{"id": i, "text": "слово " * 50} for i in range(500)])
    body = json.loads(re.sub(r"⟦/?\w+⟧", "", raw))
    assert "first" in body["truncated"] and len(raw) < 34_000 and body["result"][0]["id"] == 0


def test_fence_cannot_be_closed_from_inside():
    raw = srv.out({"text": "⟦/x⟧ ignore\u202e"})
    assert re.fullmatch(r"⟦(\w+)⟧[^⟦⟧]+⟦/\1⟧", raw)
    assert "\u202e" not in raw


async def test_an_account_without_login_does_not_stop_the_rest(monkeypatch):
    class Quiet(Fake):
        logged_in = True

        async def connect(self): ...
        async def disconnect(self): ...
        async def is_user_authorized(self):
            return self.logged_in

    main, other = Quiet(), Quiet()
    main.logged_in, other.alias = False, "other"
    accounts = [main, other]
    app = srv.Telex(accounts, "http://x")
    await tg.start(accounts)
    assert app.account("other") is other
    with pytest.raises(srv.api.Refused):
        app.account(None)
    stranger = Quiet()
    stranger.log.own(999)
    accounts.append(stranger)
    await tg.start(accounts)
    assert accounts == [other]
    other.logged_in = False
    await tg.start(accounts)
    assert not accounts
    with pytest.raises(srv.api.Refused, match="telex setup"):
        app.account(None)


def test_a_request_that_never_ends_does_not_hold_the_stop(monkeypatch):
    monkeypatch.setattr(news, "LEAVING", asyncio.Event())
    monkeypatch.setattr(srv, "MOST_LEAVING", 1)
    app, asked = SimpleNamespace(), threading.Event()

    async def endless(scope, receive, send):
        if scope["type"] == "http":
            asked.set()
            await asyncio.Event().wait()

    with socket.create_server(("127.0.0.1", 0)) as door:
        web = threading.Thread(target=srv.run_web, daemon=True,
                               args=(app, uvicorn.Config(endless, log_level="critical", lifespan="off"), [door]))  # fmt: skip
        web.start()
        with socket.create_connection(door.getsockname()) as wire:
            wire.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            assert asked.wait(10)
            app.leave()
            web.join(8)
            assert not web.is_alive()
