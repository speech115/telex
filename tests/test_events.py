import asyncio
import base64
import json
import time

import httpx2 as httpx
import pytest
import uvicorn
from conftest import Fake
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from standard import verify

from telex import events, memory, server, tg

SECRET, OTHER = ("whsec_" + base64.b64encode(bytes([n]) * 32).decode() for n in (1, 2))
URL = "https://receiver.example/cb"


def now(ms=0):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + ms / 1000))


def row(id, text="", chat=101, **more):
    return {"chat_id": chat, "id": id, "date": now(), "from_id": 101, "from": "Маша", "text": text} | more


class Owner:
    def __init__(self):
        self.db = {"access": {}, "refresh": {"x": {"client_id": "gpt", "expires_at": time.time() + 999}}}


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(memory.Memory, "clock", 0)
    monkeypatch.setattr(events, "get_access_token", lambda: AccessToken(token="t", client_id="gpt", scopes=[]))

    class World:
        accounts, owner, got, status = [Fake(), Fake()], Owner(), [], 200
        checks = 0

        def start(self):
            self.ev = events.Events(self.accounts, self.owner, tmp_path, server.event)
            return self.ev

        async def subscribe(self, secret=SECRET, url=URL, **more):
            return await self.ev.subscribe(None, events.Subscribe.model_validate(
                {"name": events.NAME, "delivery": {"mode": "webhook", "url": url, "secret": secret}} | more))

        async def round(self):
            for id in list(self.ev.subs):
                await self.ev.step(id)
            told, self.got = self.got, []
            return told

    w = World()
    w.accounts[1].alias = "work"
    async def marked(self, peer):
        return 1 if isinstance(peer, tg.types.InputPeerSelf) else tg.utils.get_peer_id(peer)
    monkeypatch.setattr(Fake, "marked", marked)

    def post(url, body, headers):
        said = json.loads(body)
        assert verify(SECRET, headers, body) or verify(OTHER, headers, body)
        if said.get("type") == "verification":
            w.checks += 1
            return 200, json.dumps({"challenge": said["challenge"]}).encode()
        assert headers["webhook-id"] == said["eventId"] and headers["X-MCP-Subscription-Id"] in w.ev.subs
        if w.status == 200:
            w.got.append(said)
        return w.status, b""
    monkeypatch.setattr(events, "post", post)
    w.start()
    return w


def ids(told):
    return [(e["data"]["account"], e["data"]["message_id"]) for e in told]


async def test_a_new_message_is_told_once_and_only_what_came_after_the_subscription(world):
    a, b = world.accounts
    a.log.add([row(1, "до подписки")], live=True)
    await world.subscribe()
    assert await world.round() == []
    a.log.add([row(2, "привет ⟦x⟧"), row(3, "моё", from_id=1), row(4, "code 12345", chat=777000, from_id=777000)], live=True)
    b.log.add([row(2, "на работе")], live=True)
    told = await world.round()
    assert ids(told) == [("main", 2), ("work", 2)]
    assert "привет" in told[0]["data"]["text"] and told[0]["data"]["text"].count("⟦") == 2
    assert await world.round() == []
    a.log.add([row(2, "привет, правка", edited=now(5000))], live=True)
    assert await world.round() == []


async def test_filters(world):
    a, b = world.accounts
    a.kinds |= {101: "person", -1000000000500: "group", 7: "bot"}
    await world.subscribe(arguments={"account": "main", "chat_kind": "person"})
    a.log.add([row(1, "да"), row(2, "группа", chat=-1000000000500), row(3, "бот", chat=7)], live=True)
    b.log.add([row(4, "другой аккаунт")], live=True)
    assert ids(await world.round()) == [("main", 1)]


async def test_one_chat(world):
    await world.subscribe(arguments={"account": "main", "chat": "@masha"})
    world.accounts[0].log.add([row(1, "да"), row(2, "нет", chat=102)], live=True)
    assert ids(await world.round()) == [("main", 1)]


@pytest.mark.parametrize("arguments", [{"chat": "@masha"}, {"account": "main", "chat": "777000"}, {"account": "no"},
                                       {"chat_kind": "dm"}, {"who": "x"}, {"account": 5}])
async def test_a_wrong_filter_is_refused(world, arguments):
    with pytest.raises(MCPError):
        await world.subscribe(arguments=arguments)
    assert not world.ev.subs


@pytest.mark.parametrize("more", [{"url": "http://receiver.example/cb"}, {"url": "https://a:b@receiver.example/"},
                                  {"url": None}, {"secret": "whsec_c2hvcnQ="}, {"secret": "x"}, {"cursor": "99999999999999"},
                                  {"cursor": "1/nobody:5"}, {"name": "telegram.other"}])
async def test_a_wrong_request_is_refused(world, more):
    with pytest.raises(MCPError):
        await world.subscribe(**more)
    assert not world.ev.subs


async def test_nothing_is_lost_while_the_address_is_down_or_the_service_restarts(world, monkeypatch):
    await world.subscribe()
    world.status = 503
    world.accounts[0].log.add([row(1, "раз"), row(2, "два")], live=True)
    assert await world.round() == []
    [(tries, later)] = world.ev.failed.values()
    assert tries == 1 and later > time.time()
    world.status = 200
    world.start()
    assert ids(await world.round()) == [("main", 1), ("main", 2)]
    world.start()
    assert await world.round() == []


@pytest.mark.parametrize("status, rounds", [(410, 1), (413, 1), (302, 1), (500, events.TRIES)])
async def test_a_refused_event_does_not_hold_the_rest_for_ever(world, status, rounds):
    await world.subscribe()
    world.accounts[0].log.add([row(1, "раз")], live=True)
    world.status = status
    for _ in range(rounds):
        await world.round()
    world.status = 200
    world.accounts[0].log.add([row(2, "два")], live=True)
    assert ids(await world.round()) == [("main", 2)]


async def test_a_refresh_keeps_the_place_and_signs_with_both_keys(world):
    first = await world.subscribe()
    world.accounts[0].log.add([row(1, "раз")], live=True)
    again = await world.subscribe(OTHER, cursor=first["cursor"], ttlMs=1)
    assert again["id"] == first["id"] and world.checks == 1 and len(world.ev.subs) == 1
    assert ids(await world.round()) == [("main", 1)]
    seen = []
    events_post = events.post
    events.post = lambda url, body, headers: seen.append((body, headers)) or events_post(url, body, headers)
    world.accounts[0].log.add([row(2, "два")], live=True)
    await world.round()
    events.post = events_post
    assert all(verify(k, seen[0][1], seen[0][0]) for k in (SECRET, OTHER))


async def test_a_cursor_brings_back_what_was_missed_but_not_the_whole_past(world):
    got = await world.subscribe()
    world.ev.subs.clear()
    world.accounts[0].log.add([row(1, "пока подписки не было")], live=True)
    assert not (await world.subscribe(cursor=got["cursor"]))["truncated"]
    assert ids(await world.round()) == [("main", 1)]
    world.ev.subs.clear()
    assert (await world.subscribe(cursor="0"))["truncated"]


async def test_the_words_of_a_voice_message_come_when_they_are_heard(world):
    log = world.accounts[0].log
    await world.subscribe()
    log.add([row(1, media="voice"), row(2, media="voice", date=now(-2 * events.HOUR))], live=True)
    assert [e["data"].get("transcript") for e in await world.round()] == [None, None]
    for id in (1, 2):
        log.heard((101, id), "купи хлеба", "x")
    [told] = await world.round()
    assert told["data"]["message_id"] == 1 and "купи хлеба" in told["data"]["transcript"]


async def test_unsubscribing_and_a_revoked_client_stop_it(world, monkeypatch):
    await world.subscribe()
    ask = events.Subscribe(name=events.NAME, delivery={"url": URL})
    assert await world.ev.unsubscribe(None, ask) == {} == await world.ev.unsubscribe(None, ask)
    assert not world.ev.subs
    await world.subscribe()
    world.owner.db["refresh"].clear()
    task = asyncio.create_task(world.ev.run())
    await asyncio.sleep(0.05)
    task.cancel()
    assert not world.ev.subs


async def test_an_address_that_does_not_answer_the_challenge_gets_nothing(world, monkeypatch):
    monkeypatch.setattr(events, "post", lambda *_: (200, b'{"challenge": "x"}'))
    with pytest.raises(MCPError) as e:
        await world.subscribe()
    assert e.value.error.code == -32015 and e.value.error.data == {"reason": "challenge_failed"} and not world.ev.subs


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.100.1.1", "::1", "::ffff:10.0.0.1", "64:ff9b::a00:1"])
def test_only_public_addresses(host):
    with pytest.raises(PermissionError):
        events.public_addrs(host, 443)


async def test_chatgpt_finds_the_events_over_http(world, monkeypatch):
    class Verifier:
        async def verify_token(self, token):
            return AccessToken(token=token, client_id="gpt", scopes=[])
    monkeypatch.undo()
    mcp = MCPServer("Telex", token_verifier=Verifier(), auth=AuthSettings(issuer_url="http://x", resource_server_url="http://x/mcp"),
                    extensions=[world.ev])
    world.ev.advertise(mcp)
    web = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(stateless_http=True), port=0, log_level="error"))
    task = asyncio.create_task(web.serve())
    while not web.started:
        await asyncio.sleep(0.01)
    url = f"http://127.0.0.1:{web.servers[0].sockets[0].getsockname()[1]}/mcp"

    async def ask(method, params, version):
        async with httpx.AsyncClient() as h:
            r = await h.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers={
                "Authorization": "Bearer t", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": version,
                "Mcp-Method": method})
        return json.loads(r.text.split("data: ", 1)[-1])
    who = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}
    old = await ask("initialize", who, "2025-06-18")
    assert old["result"]["capabilities"]["events"] == {} and "tools" in old["result"]["capabilities"]
    meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientInfo": who["clientInfo"],
                      "io.modelcontextprotocol/clientCapabilities": {}}}
    new = await ask("server/discover", meta, "2026-07-28")
    assert new["result"]["capabilities"]["events"] == {}, new
    for params, version in ({}, "2025-06-18"), (meta, "2026-07-28"):
        listed = await ask("events/list", params, version)
        assert listed["result"]["events"][0]["name"] == events.NAME, listed
    refused = await ask("events/subscribe", {"name": events.NAME, "delivery": {"url": "http://x", "secret": SECRET}}, "2025-06-18")
    assert refused["error"]["code"] == -32602
    web.should_exit = True
    await task


async def test_chats_are_told_side_by_side_and_each_in_its_order(world, monkeypatch):
    there, most, post = [0], [0], events.post

    def slow(*asked):
        there[0] += 1
        most[0] = max(most[0], there[0])
        time.sleep(0.02)
        there[0] -= 1
        return post(*asked)
    await world.subscribe()
    monkeypatch.setattr(events, "post", slow)
    world.accounts[0].log.add([row(10 * chat + n, "да", chat=chat) for n in range(3) for chat in range(201, 207)], live=True)
    told = await world.round()
    assert 1 < most[0] <= events.AT_ONCE and len(told) == 18
    for chat in range(201, 207):
        assert [e["data"]["message_id"] for e in told if e["eventId"].split("_")[2] == str(chat)] == [10 * chat + n for n in range(3)]
    assert await world.round() == []


async def test_one_refused_event_does_not_repeat_the_others_and_a_cursor_never_skips_it(world, monkeypatch):
    post, bad = events.post, [True]

    def picky(url, body, headers):
        if bad[0] and json.loads(body).get("data", {}).get("message_id") == 1:
            return 503, b""
        return post(url, body, headers)
    await world.subscribe()
    monkeypatch.setattr(events, "post", picky)
    log = world.accounts[0].log
    log.add([row(1, "раз", chat=201)], live=True)
    log.add([row(2, "два", chat=202)], live=True)
    log.add([row(3, "три", chat=201)], live=True)
    [first] = await world.round()
    assert first["data"]["message_id"] == 2 and [tries for tries, _ in world.ev.failed.values()] == [1]
    assert await world.round() == [] and [tries for tries, _ in world.ev.failed.values()] == [2]
    bad[0] = False
    assert ids(await world.round()) == [("main", 1), ("main", 3)] and not world.ev.failed
    assert await world.round() == []
    world.ev.subs.clear()
    await world.subscribe(cursor=first["cursor"])
    assert ("main", 1) in ids(await world.round())


async def test_words_heard_while_an_earlier_event_is_refused_are_told_too(world, monkeypatch):
    post, bad = events.post, [True]

    def picky(url, body, headers):
        if bad[0] and json.loads(body).get("data", {}).get("message_id") == 1:
            return 503, b""
        return post(url, body, headers)
    await world.subscribe()
    monkeypatch.setattr(events, "post", picky)
    log = world.accounts[0].log
    log.add([row(1, "раз", chat=201)], live=True)
    log.add([row(2, chat=202, media="voice")], live=True)
    assert ids(await world.round()) == [("main", 2)]
    log.heard((202, 2), "купи хлеба", "x")
    bad[0] = False
    first, heard = await world.round()
    assert ids([first, heard]) == [("main", 1), ("main", 2)] and "купи хлеба" in heard["data"]["transcript"]
    assert not any(world.ev.told.values())
    assert await world.round() == []


def refuses(world, chat):
    """The address takes everything but this chat, until the test puts `post` back."""
    usual = events.post
    return lambda url, body, head: (500, b"") if json.loads(body).get("data", {}).get("chat_id") == chat else usual(url, body, head)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("then", ["edited", "heard"])
async def test_a_message_that_changed_before_it_was_told_is_still_new(world, monkeypatch, restart, then):
    a, _ = world.accounts
    await world.subscribe()
    a.log.add([row(1, "первое", media="voice"), row(2, "другой чат", chat=102)], live=True)
    if then == "edited":
        a.log.add([row(1, "правка", edited=now(1000))], live=True)
    else:
        a.log.heard((101, 1), "сказано", "whisper")
    with monkeypatch.context() as m:
        m.setattr(events, "post", refuses(world, 101))
        assert ids(await world.round()) == [("main", 2)]
    if restart:
        world.start()
    [told] = await world.round()
    assert told["eventId"] == "tg_main_101_1_new"
    assert ("правка" in told["data"]["text"]) if then == "edited" else ("сказано" in told["data"]["transcript"])
    a.log.add([row(1, "вторая правка", edited=now(2000))], live=True)
    assert await world.round() == [] and not any(s["owed"] for s in world.ev.subs.values())


async def test_a_message_changed_beyond_the_first_page_is_told_once(world, monkeypatch):
    monkeypatch.setattr(events, "PAGE", 3)
    a, _ = world.accounts
    await world.subscribe()
    a.log.add([row(i, f"n{i}") for i in range(1, 8)], live=True)
    a.log.add([row(1, "правка", edited=now(1000))], live=True)
    told = [x for _ in range(4) for x in ids(await world.round())]
    assert sorted(told) == [("main", i) for i in range(1, 8)]


async def test_a_message_changed_while_it_is_told_is_not_told_again(world, monkeypatch):
    a, _ = world.accounts
    await world.subscribe()
    a.log.add([row(1, "первое"), row(2, "второе")], live=True)
    usual = a.log
    deliver = world.ev.deliver

    async def slowly(id, event):
        done = await deliver(id, event)
        if event["data"]["message_id"] == 1:
            usual.add([row(1, "правка", edited=now(1000))], live=True)
        return done
    monkeypatch.setattr(world.ev, "deliver", slowly)
    assert ids([*await world.round(), *await world.round()]) == [("main", 1), ("main", 2)]


async def test_what_the_wish_leaves_out_is_not_owed_for_ever(world):
    a, _ = world.accounts
    await world.subscribe(chat_kind="person")
    a.log.add([row(1, "первое"), row(2, "второе")], live=True)
    a.log.add([row(1, "правка", edited=now(1000))], live=True)
    await world.round()
    await world.round()
    assert not any(s["owed"] for s in world.ev.subs.values())


async def test_moving_the_place_does_not_read_the_whole_backlog(world):
    a, _ = world.accounts
    a.log.add([row(i, f"n{i}") for i in range(1, 2001)], live=True)
    a.log.add([row(1, "правка", edited=now(1000))], live=True)
    places = [came for (came,) in a.log.db.execute("SELECT came FROM messages ORDER BY came LIMIT 5")]
    work = 0

    def count():
        nonlocal work
        work += 1
    a.log.db.set_progress_handler(count, 1)
    try:
        assert a.log.overtaken(places[0] - 1, places[0]) == [(101, 1)]
        assert a.log.overtaken(places[1], places[2]) == []
    finally:
        a.log.db.set_progress_handler(None, 1)
    assert work < 200
