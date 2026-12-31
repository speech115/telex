import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
import pytest
import uvicorn
from telethon import errors
from telethon.crypto import AuthKey
from telethon.tl import functions as f
from telethon.tl import types as t
from test_server import call, text
from test_setup import Telegram

from telex import auth, host, limits, sealed, server, setup
from telex import call as line

if os.name == "nt":
    pytest.skip("`telex host` is for Linux and macOS", allow_module_level=True)

BROWSER = {"accept": "text/html,*/*;q=0.8"}
BACK = "https://claude.ai/api/mcp/auth_callback"
ANNA = t.User(id=201, first_name="Анна", access_hash=1)
BORIS = t.User(id=202, first_name="Борис", access_hash=2)
EVE = t.User(id=203, first_name="Ева", access_hash=3)


class Phone(Telegram):
    async def connect(self):
        self.there = True
        if not self.path.exists():
            session = sealed.at(self.path)
            session.auth_key = AuthKey(data=self.world.me.id.to_bytes(8) * 32)
            session.save()
            session.close()

    async def get_me(self):
        if self.world.trouble:
            raise errors.FloodWaitError(None, 5)
        return await super().get_me()

    async def send_code_request(self, phone):
        self.world.codes += 1
        return await super().send_code_request(phone)

    async def __call__(self, request):
        if isinstance(request, f.auth.LogOutRequest):
            if self.world.no_line:
                raise ConnectionError
            self.world.undone += 1
        return await super().__call__(request)


@pytest.fixture
async def house(socket_dir, monkeypatch):
    monkeypatch.setattr(server, "STATE", socket_dir)
    monkeypatch.setattr(server, "CONFIG", socket_dir / "telex.toml")
    monkeypatch.setattr(host, "PROGRAM", [sys.executable, str(Path(__file__).with_name("guest.py"))])
    monkeypatch.setattr(host, "LOOK", 0)
    monkeypatch.setattr(sealed, "KEY", secrets.token_bytes(32))
    world = SimpleNamespace(scan=asyncio.Event(), locked=False, refuse=None, undone=0, me=ANNA, behind=0, trouble=False,
                            no_line=False, codes=0)  # fmt: skip
    monkeypatch.setattr(setup, "client", lambda path, keys, **_: Phone(world, path))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.CONFIG.write_text(f'api_id = 1\napi_hash = "x"\nhost_url = "{url}"\n')
    found = SimpleNamespace(url=url, world=world, state=socket_dir)

    async def open_():
        found.house = host.House(url, socket_dir)
        found.web = uvicorn.Server(uvicorn.Config(host.app_of(found.house), log_level="error"))
        found.task = asyncio.create_task(found.web.serve([sock.dup()]))
        while not found.web.started:
            await asyncio.sleep(0.01)

    async def close():
        found.web.should_exit = True
        await found.task

    found.open, found.close = open_, close
    old = os.umask(0o077)
    await open_()
    for who in (ANNA, BORIS):
        host.invite(who.first_name)
    yield found
    await close()
    os.umask(old)


async def knock(http, back=BACK):
    """What Claude does with the address: it registers, and sends the browser to the login page."""
    client = (await http.post("/register", json={"redirect_uris": [back], "token_endpoint_auth_method": "none"})).json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    page = await http.get("/authorize", params={
        "client_id": client["client_id"], "redirect_uri": back, "response_type": "code",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})  # fmt: skip
    return page.headers["location"], client["client_id"], verifier


async def step_of(http, page, *steps):
    async with asyncio.timeout(40):
        while (view := (await http.get(page + "state")).json())["step"] not in steps:
            await asyncio.sleep(0.05)
    return view


async def tokens(http, client, verifier, address):
    code = re.search(r"code=([^&]+)", address)[1]
    return (await http.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": BACK,
                                            "client_id": client, "code_verifier": verifier})).json()  # fmt: skip


def link_of(name):
    return next(f"/i/{code}" for code, i in host.invitations().items() if i["name"] == name)


async def join(house, who, name=None):
    house.world.me, house.world.scan = who, asyncio.Event()
    async with httpx.AsyncClient(base_url=house.url) as http:
        assert (await http.get(link_of(name or who.first_name), headers=BROWSER)).status_code == 200
        page, client, verifier = await knock(http)
        assert "Telex" in (await http.get(page)).text
        house.world.scan.set()
        view = await step_of(http, page, "done", "refused", "failed")
        assert view["step"] == "done", view
        assert view["hosted"]["next"].startswith(BACK + "?code=")
        return await tokens(http, client, verifier, view["hosted"]["next"]) | {"client": client}


async def test_two_people_scan_and_each_sees_only_their_own_telegram(house):
    anna, boris = await join(house, ANNA), await join(house, BORIS)
    for who, mine, other in ((anna, "секрет 201", "секрет 202"), (boris, "секрет 202", "секрет 201")):
        said = text(await call(house.url, who["access_token"], "read", chat="@masha"))
        assert mine in said and other not in said
    assert len({p.process.pid for p in house.house.people.values()}) == 2
    for id in ("201", "202"):
        folder = house.state / "people" / id
        assert not [f for f in (folder, *folder.rglob("*")) if f.stat().st_mode & 0o077]


async def test_a_copied_folder_opens_no_login(house):
    await join(house, ANNA)
    raw = (house.state / "people/201/state/main.session").read_bytes()
    assert ANNA.id.to_bytes(8) * 4 not in raw
    assert not [f for f in house.state.rglob("*") if f.is_file() and sealed.KEY.hex().encode() in f.read_bytes()]


async def test_the_key_of_the_house_is_made_once(house):
    key = host.key_of_house(house.state)
    path = house.state / "telex-host.key"
    assert host.key_of_house(house.state) == key and len(key) == 32 and not path.stat().st_mode & 0o077
    await join(house, ANNA)
    path.unlink()
    with pytest.raises(SystemExit, match="put it back"):
        host.key_of_house(house.state)
    path.write_text("x")
    with pytest.raises(SystemExit, match="not a key"):
        host.key_of_house(house.state)


async def test_the_owner_hears_that_a_login_nobody_can_open_stays_in_telegram(house, monkeypatch, capsys):
    await join(house, ANNA)
    person = house.house.people["201"]
    await person.stop()
    monkeypatch.setattr(setup, "client", lambda path, keys, **_: sealed.at(path))
    monkeypatch.setattr(sealed, "KEY", secrets.token_bytes(32))
    with pytest.raises(SystemExit, match="NOT logged out of Telegram.*Settings > Devices"):
        await asyncio.to_thread(host.remove, "Анна")
    assert not person.folder.exists() and "logged out" not in capsys.readouterr().out
    assert not list(house.state.glob("still_open_*"))


async def test_one_person_cannot_send_without_end(house):
    server.CONFIG.write_text(server.CONFIG.read_text() + "most_messages = 2\n")
    anna = await join(house, ANNA)
    config = (house.state / "people/201/telex.toml").read_text()
    assert "most_messages = 2\n" in config and f"most_strangers = {limits.STRANGERS}\n" in config
    said = [await call(house.url, anna["access_token"], "send", chat="@masha", text=str(i)) for i in range(3)]
    assert [x.is_error for x in said] == [False, False, True] and "allows 2 messages in 24 hours" in text(said[2])


async def test_an_agent_reads_how_to_connect_itself(house):
    link = house.url + link_of("Анна")
    async with httpx.AsyncClient() as http:
        for accept in ("*/*", "text/markdown, text/html, */*"):
            said = await http.get(link, headers={"accept": accept})
            assert said.headers["content-type"].startswith("text/markdown") and "set-cookie" not in said.headers
            assert link in said.text and f"telex {house.url}/mcp" in said.text and "{{" not in said.text
            assert "Allow" in said.text
        assert "invitation link" in (await http.get(house.url)).text
        page = await http.get(link, headers={"accept": "text/html,*/*"})
        assert f"открой {link} через curl" in page.text and "{{" not in page.text
        assert "xdg-open" not in (await http.get(house.url)).text
        assert (await http.get(house.url + "/i/" + "x" * 22)).status_code == 404


async def test_the_login_survives_a_restart_of_the_host(house):
    anna = await join(house, ANNA)
    await house.close()
    await house.open()
    assert "секрет 201" in text(await call(house.url, anna["access_token"], "read", chat="@masha"))


async def test_a_telex_that_falls_comes_back_by_itself(house):
    anna = await join(house, ANNA)
    house.house.people["201"].process.kill()
    await asyncio.sleep(0.1)
    assert "секрет 201" in text(await call(house.url, anna["access_token"], "read", chat="@masha"))


async def test_a_telex_whose_host_was_killed_ends_too(house):
    await join(house, ANNA)
    await house.close()
    folder = house.state / "people/201"
    env = os.environ | {"TELEX_STATE": str(folder / "state"), "TELEX_CONFIG": str(folder / "telex.toml"),
                        sealed.ENV: sealed.KEY.hex()}
    parent = await asyncio.create_subprocess_exec("sh", "-c", f"TELEX_HOST=$$ {' '.join(host.PROGRAM)} & echo $!; wait", env=env,
                                                  stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)  # fmt: skip
    guest = int(await parent.stdout.readline())
    assert await host.listens(host.Person(folder))
    parent.kill()
    async with asyncio.timeout(20):
        while alive(guest):
            await asyncio.sleep(0.1)
    await house.open()


async def test_a_second_app_of_the_same_person_shares_the_login(house):
    one, before = await join(house, ANNA), None
    before = house.house.people["201"].process.pid
    two = await join(house, ANNA)
    assert house.world.undone == 1 and house.house.people["201"].process.pid == before
    for who in (one, two):
        assert "секрет 201" in text(await call(house.url, who["access_token"], "read", chat="@masha"))


async def test_nobody_comes_in_without_an_invitation(house):
    async with httpx.AsyncClient(base_url=house.url, headers={"origin": house.url}) as http:
        page, *_ = await knock(http)
        assert "Telex" in (await http.get(page)).text
        for route, form in (("use-phone", {}), ("phone", {"phone": "+79991112233"}), ("invite", {"invite": "x" * 22}),
                            ("invite", {"invite": "../../telex"}), ("invite", {})):  # fmt: skip
            answer = await http.post(page + route, json=form)
            assert answer.status_code == 400 and answer.json()["step"] == "invite"
        assert not list((house.state / "logins").iterdir())  # Telegram was not asked for anything
        assert (await http.get("/i/" + "x" * 22)).status_code == 404
        answer = await http.post(page + "invite", json={"invite": f" {house.url}{link_of('Анна')} "})
        assert answer.json()["step"] == "qr"


async def test_an_invitation_is_for_one_telegram(house):
    await join(house, ANNA)
    house.world.me, house.world.scan = EVE, asyncio.Event()
    async with httpx.AsyncClient(base_url=house.url) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        house.world.scan.set()
        view = await step_of(http, page, "done", "refused")
    assert view["step"] == "refused" and not view["hosted"]["next"] and house.world.undone == 1
    assert list(house.house.people) == ["201"]


async def test_two_accounts_at_once_cannot_share_an_invitation(house, monkeypatch):
    leave, start = Phone.disconnect, Phone.__init__

    def born(self, world, path):
        start(self, world, path)
        self.me = world.me

    async def get_me(self):
        return self.me

    monkeypatch.setattr(Phone, "__init__", born)
    monkeypatch.setattr(Phone, "get_me", get_me)

    async def slowly(self):
        await asyncio.sleep(0.3)
        await leave(self)

    monkeypatch.setattr(Phone, "disconnect", slowly)
    async with httpx.AsyncClient(base_url=house.url) as one, httpx.AsyncClient(base_url=house.url) as two:
        pages = []
        for http, who in ((one, ANNA), (two, EVE)):
            house.world.me = who
            await http.get(link_of("Анна"), headers=BROWSER)
            pages.append((await knock(http))[0])
            await http.get(pages[-1])
        house.world.scan.set()
        ends = [(await step_of(http, page, "done", "refused", "failed"))["step"]
                for http, page in zip((one, two), pages, strict=True)]  # fmt: skip
    assert sorted(ends) == ["done", "failed"] and len(house.house.people) == 1
    [invite] = [i for i in host.invitations().values() if i["name"] == "Анна"]
    assert [str(invite["id"])] == list(house.house.people)


async def test_an_app_that_gave_its_access_back_gets_nothing_more(house):
    anna, door = await join(house, ANNA), house.house
    client = await door.get_client(next(iter(door.db["clients"])))
    old = await door.load_refresh_token(client, anna["refresh_token"])
    new = await door.exchange_refresh_token(client, old, [])
    guest = host.Guest(house.state / "people/201/state")
    assert guest.db["refresh"]
    await door.revoke_token(await door.load_access_token(new.access_token))
    assert not guest.db["refresh"] and not await door.load_refresh_token(client, anna["refresh_token"])


async def test_one_invitation_cannot_flood_phones_with_codes(house):
    async with httpx.AsyncClient(base_url=house.url, headers={"origin": house.url}) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        for _ in range(4):
            page, *_ = await knock(http)
            await http.get(page)
            for _ in range(3):
                await http.post(page + "use-phone", json={})
                answer = (await http.post(page + "phone", json={"phone": "+79991112233"})).json()
        assert house.world.codes == host.MOST_CODES and answer["error"]["code"] == "flood"


async def test_a_login_that_goes_wrong_after_the_scan_is_closed_in_telegram(house):
    house.world.trouble = True
    async with httpx.AsyncClient(base_url=house.url) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        house.world.scan.set()
        async with asyncio.timeout(5):
            while not (await http.get(page + "state")).json()["error"]:
                await asyncio.sleep(0.05)
    next(iter(house.house.pending.values())).until = 0
    async with asyncio.timeout(5):
        while house.house.pending:
            await asyncio.sleep(0.05)
    assert house.world.undone == 1


async def test_a_telex_that_does_not_start_leaves_nobody_behind(house, monkeypatch):
    monkeypatch.setattr(host, "PROGRAM", ["false"])
    monkeypatch.setattr(host.Person, "ready", lambda self, _=0: asyncio.sleep(0.2, False))
    async with httpx.AsyncClient(base_url=house.url) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        house.world.scan.set()
        assert (await step_of(http, page, "done", "failed"))["step"] == "failed"
    await gone(house, "201")
    assert house.world.undone == 1


async def test_a_program_that_cannot_be_run_is_tried_again(house, monkeypatch):
    anna, good = await join(house, ANNA), host.PROGRAM
    monkeypatch.setattr(host, "PROGRAM", ["/there/is/no/such/program"])
    house.house.people["201"].process.kill()
    await asyncio.sleep(1.5)
    monkeypatch.setattr(host, "PROGRAM", good)
    assert "секрет 201" in text(await call(house.url, anna["access_token"], "read", chat="@masha"))


async def test_a_long_registration_is_refused(house):
    async with httpx.AsyncClient(base_url=house.url) as http:
        ask = {"redirect_uris": [BACK], "token_endpoint_auth_method": "none", "client_name": "x" * 5000}
        assert (await http.post("/register", json=ask)).status_code == 400
    assert not house.house.db["clients"]


async def test_somebody_may_come_while_the_others_are_started(house):
    await join(house, ANNA)
    await house.close()
    await house.open()
    boris = await join(house, BORIS)
    (house.state / "people/201/state/revoked").touch()
    await gone(house, "201")
    assert "секрет 202" in text(await call(house.url, boris["access_token"], "read", chat="@masha"))


async def test_the_page_belongs_to_the_browser_that_opened_it(house):
    async with httpx.AsyncClient(base_url=house.url) as mine, httpx.AsyncClient(base_url=house.url) as other:
        await mine.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(mine)
        assert (await other.get(page + "state")).status_code == 404  # nobody has opened it yet
        await mine.get(page)
        assert (await other.get(page)).status_code == 400
        assert (await other.get(page + "state")).status_code == 404
        assert (await mine.get(page + "state")).json()["step"] == "qr"
        good = {"origin": house.url}
        assert (await mine.post(page + "use-phone", json={}, headers={"origin": "https://evil.example"})).status_code == 403
        assert (await mine.post(page + "use-phone", json={}, headers=good)).json()["step"] == "phone"
        ended = (await mine.post(page + "cancel", json={}, headers=good)).json()
        assert ended["step"] == "cancelled" and "error=access_denied" in ended["hosted"]["next"]


@pytest.mark.parametrize("back", ["https://evil.example/cb", "http://chatgpt.com/cb", "https://chatgpt.com.evil.example/cb",
                                  "http://localhost.evil.example/cb", "http://localhost@evil.example/cb", "evil://chatgpt.com/cb",
                                  "https://oauth-redirect.googleusercontent.com/r/evil-project",
                                  "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1/../evil-project",
                                  "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1%2f..%2fevil"])  # fmt: skip
async def test_a_code_goes_only_to_an_app_that_is_known(house, back):
    async with httpx.AsyncClient(base_url=house.url) as http:
        answer = await http.post("/register", json={"redirect_uris": [back], "token_endpoint_auth_method": "none"})
    assert answer.status_code == 400 and answer.json()["error"] == "invalid_redirect_uri"


async def test_gemini_is_let_in(house):
    async with httpx.AsyncClient(base_url=house.url) as http:
        page, *_ = await knock(http, "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-a1B2_3")
        assert '"app": "Gemini"' in (await http.get(page)).text


async def test_the_next_app_needs_no_qr_code(house):
    house.world.scan = asyncio.Event()
    async with httpx.AsyncClient(base_url=house.url, headers={"origin": house.url}) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        house.world.scan.set()
        await step_of(http, page, "done")
        house.world.scan = asyncio.Event()

        page, client, verifier = await knock(http)
        assert '"step": "allow"' in (await http.get(page)).text
        assert (await http.get(page + "state")).json()["hosted"]["next"] is None
        assert (await http.post(page + "allow", json={}, headers={"origin": "https://evil.example"})).status_code == 403
        view = (await http.post(page + "allow", json={})).json()
        token = await tokens(http, client, verifier, view["hosted"]["next"])
        assert view["step"] == "done" and view["user"]["first_name"] == "Анна"
        assert "секрет 201" in text(await call(house.url, token["access_token"], "read", chat="@masha"))
        assert not list((house.state / "logins").iterdir())

        page, *_ = await knock(http)
        await http.get(page)
        me = http.cookies["me"]
        assert (await http.post(page + "forget", json={})).json()["step"] == "invite"
        assert "me" not in http.cookies
        assert (await http.post(page + "allow", json={})).status_code == 400
    for bad in (me, "201.", "201.x", "x"):
        async with httpx.AsyncClient(base_url=house.url, cookies={"me": bad}) as http:
            page, *_ = await knock(http)
            assert '"step": "invite"' in (await http.get(page)).text


async def test_a_browser_is_not_known_any_more_once_the_person_has_left(house):
    async with httpx.AsyncClient(base_url=house.url, headers={"origin": house.url}) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        house.world.scan.set()
        await step_of(http, page, "done")
        page, *_ = await knock(http)
        assert '"step": "allow"' in (await http.get(page)).text
        (house.state / "people/201/leave").touch()
        assert (await http.post(page + "allow", json={})).json()["hosted"]["next"] is None


async def test_a_token_of_nobody_opens_nothing(house):
    async with httpx.AsyncClient(base_url=house.url) as http:
        said = base64.urlsafe_b64encode(b'{"token":"x","client_id":"x","scopes":[],"subject":"201"}').decode()
        for head in ({}, {"Authorization": "Bearer x"}, {"Authorization": f"Bearer {said}"}):
            answer = await http.post("/mcp", json={}, headers=head)
            assert answer.status_code == 401 and "resource_metadata=" in answer.headers["www-authenticate"]


async def test_a_lost_answer_to_a_refresh_does_not_end_the_connection(house):
    anna = await join(house, ANNA)
    ask = {"grant_type": "refresh_token", "refresh_token": anna["refresh_token"], "client_id": anna["client"]}
    async with httpx.AsyncClient(base_url=house.url) as http:
        first, again = [await http.post("/token", data=ask) for _ in "ab"]
        assert first.status_code == again.status_code == 200
        row = house.house.db["refresh"][auth.digest(anna["refresh_token"])]
        assert row["used"] and row["expires_at"] - host.time.time() <= host.TWICE
        row["expires_at"] = 1
        assert (await http.post("/token", data=ask)).status_code == 400
    assert "секрет 201" in text(await call(house.url, again.json()["access_token"], "read", chat="@masha"))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def gone(house, id):
    async with asyncio.timeout(30):
        while (house.state / "people" / id).exists():
            await asyncio.sleep(0.05)


async def test_ending_the_session_in_telegram_deletes_everything(house):
    anna, boris = await join(house, ANNA), await join(house, BORIS)
    (house.state / "people/201/state/revoked").touch()
    await gone(house, "201")
    async with httpx.AsyncClient(base_url=house.url) as http:
        answer = await http.post("/mcp", json={}, headers={"Authorization": f"Bearer {anna['access_token']}"})
        assert answer.status_code == 401
    assert "секрет 202" in text(await call(house.url, boris["access_token"], "read", chat="@masha"))
    await join(house, ANNA)


async def test_trouble_at_a_start_deletes_nothing(house):
    anna = await join(house, ANNA)
    trouble = house.state / "people/201/state/trouble"
    trouble.touch()
    house.house.people["201"].process.kill()
    await asyncio.sleep(4)
    assert trouble.exists() and await house.house.people["201"].ended() is None
    trouble.unlink()
    assert "секрет 201" in text(await call(house.url, anna["access_token"], "read", chat="@masha"))


async def test_the_owner_of_the_house_removes_a_person(house, capsys):
    await join(house, ANNA)
    old = link_of("Анна")
    await asyncio.to_thread(host.remove, "Анна")
    assert (house.state / "logged_out_201").exists() and not (house.state / "people/201").exists()
    assert [i["name"] for i in host.invitations().values()] == ["Борис"] and not house.house.db["access"]
    async with httpx.AsyncClient(base_url=house.url) as http:
        assert (await http.get(old)).status_code == 404


async def test_a_login_is_not_thrown_away_before_telegram_has_closed_it(house):
    anna = await join(house, ANNA)
    folder = house.state / "people/201"
    (folder / "state/no_line").touch()
    house.world.no_line = True
    (folder / "leave").touch()
    await asyncio.sleep(5)
    assert (folder / "state/main.session").exists() and not house.world.undone
    async with httpx.AsyncClient(base_url=house.url) as http:
        answer = await http.post("/mcp", json={}, headers={"Authorization": f"Bearer {anna['access_token']}"})
        assert answer.status_code == 401
    house.world.no_line = False
    await gone(house, "201")
    assert house.world.undone == 1


async def test_whoever_was_removed_while_they_logged_in_stays_out(house, monkeypatch):
    house.world.me = ANNA
    welcomes, asked = house.house.welcomes, []
    monkeypatch.setattr(house.house, "welcomes", lambda *a: asked.append(1) or (len(asked) == 1 and welcomes(*a)))
    async with httpx.AsyncClient(base_url=house.url) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        house.world.scan.set()
        assert (await step_of(http, page, "done", "failed"))["step"] == "failed"
    assert not house.house.people


async def test_files_that_wait_have_a_limit(house):
    anna = await join(house, ANNA)
    files = house.state / "people/201/state/files"
    place = json.loads(text(await call(house.url, anna["access_token"], "file")))
    with (files / "big").open("wb") as f:
        f.truncate(server.ROOM)
    async with httpx.AsyncClient() as http:
        assert (await http.put(place["put"], content=b"x" * 3_000_000)).status_code == 413
    assert not (files / place["token"]).exists()


async def test_a_file_goes_to_its_own_telex(house):
    anna = await join(house, ANNA)
    await join(house, BORIS)
    place = json.loads(text(await call(house.url, anna["access_token"], "file")))
    async with httpx.AsyncClient() as http:
        assert (await http.put(place["put"], content=b"x" * 3_000_000)).json() == {"size": 3_000_000}
        other = place["put"].replace(house.house.people["201"].about["slug"], house.house.people["202"].about["slug"])
        assert (await http.put(other, content=b"x")).status_code == 404
    assert (house.state / "people/201/state/files" / place["token"]).stat().st_size == 3_000_000


async def test_the_front_page_and_the_commands(house, capsys):
    async with httpx.AsyncClient(base_url=house.url) as http:
        page = await http.get("/", headers={"accept-language": "ru", "accept": "text/html"})
        assert "connectorUrl=http%3A%2F%2F127.0.0.1%3A" in page.text and "{{" not in page.text
        assert f"{house.url}/mcp" in page.text and 'lang="ru"' in page.text
        assert (await http.get("/", headers={"host": "evil.example"})).status_code == 400
    host.main(["people"])
    assert "Анна: not here now" in capsys.readouterr().out
    for words in ([], ["invite", "Анна"], ["remove", "Ева"], ["http://x.example"]):
        with pytest.raises(SystemExit):
            host.main(words)
    assert "host" in line.MANAGE


@pytest.fixture
async def public(house):
    server.CONFIG.write_text(server.CONFIG.read_text() + 'public = true\noperator = "A <b> & Co"\ncontact = "help@example.com"\n')
    return house


async def come(house, who, **headers):
    """Somebody whom nobody invited."""
    house.world.me, house.world.scan = who, asyncio.Event()
    async with httpx.AsyncClient(base_url=house.url, headers=headers) as http:
        page, client, verifier = await knock(http)
        assert "Telex" in (await http.get(page)).text
        assert (await http.get(page + "state")).json()["step"] == "qr"
        house.world.scan.set()
        view = await step_of(http, page, "done", "refused", "full", "failed")
        return view, await tokens(http, client, verifier, view["hosted"]["next"]) if view["step"] == "done" else None


async def test_a_public_host_lets_a_stranger_in_with_few_tools(public):
    view, eve = await come(public, EVE)
    assert view["step"] == "done"
    token = eve["access_token"]
    tools = {t.name: t for t in await call(public.url, token, "list")}
    assert list(tools) == ["chats", "read", "search", "file", "send", "draft_message", "read_draft", "about",
                           "edit_message", "react", "mark_read"]  # fmt: skip
    assert all(t.title and t.annotations.title == t.title and t.description for t in tools.values())
    changes = {name for name, t in tools.items() if not t.annotations.read_only_hint}
    assert changes == {"send", "draft_message", "edit_message", "react", "mark_read"}
    assert {name for name, t in tools.items() if t.annotations.destructive_hint} == {"send", "draft_message", "edit_message"}
    assert "секрет 203" in text(await call(public.url, token, "read", chat="@masha"))
    for name, args in (("do", {"method": "account.deleteAccount"}), ("act", {"action": "leave", "args": {"chat": "@masha"}})):
        assert (await call(public.url, token, name, **args)).is_error
    assert "name a chat" in text(await call(public.url, token, "file"))
    assert not (await call(public.url, token, "mark_read", chat="@masha")).is_error
    assert not (await call(public.url, token, "react", chat="@masha", message_id=1, emoji="👍")).is_error
    config = (public.state / "people/203/telex.toml").read_text()
    assert "history = false" in config and not any(i["id"] for i in host.invitations().values())


async def test_a_stranger_cannot_send_codes_to_phones(public):
    async with httpx.AsyncClient(base_url=public.url, headers={"origin": public.url}) as http:
        page, *_ = await knock(http)
        await http.get(page)
        assert (await http.post(page + "use-phone", json={})).json()["error"]["code"] == "only_qr"
        next(iter(public.house.pending.values())).flow.step = "phone"
        assert (await http.post(page + "phone", json={"phone": "+79991112233"})).json()["error"]["code"] == "only_qr"
    assert not public.world.codes


async def test_an_invited_person_of_a_public_host_may_use_a_phone_number(public):
    async with httpx.AsyncClient(base_url=public.url, headers={"origin": public.url}) as http:
        await http.get(link_of("Анна"), headers=BROWSER)
        page, *_ = await knock(http)
        await http.get(page)
        assert (await http.post(page + "use-phone", json={})).json()["step"] == "phone"


async def test_a_full_public_host_undoes_the_login(public):
    server.CONFIG.write_text(server.CONFIG.read_text() + "most_people = 1\n")
    assert (await come(public, ANNA))[0]["step"] == "done"
    assert (await come(public, EVE))[0]["step"] == "full" and public.world.undone == 1
    assert (await come(public, ANNA))[0]["step"] == "done"


async def test_strangers_cannot_open_pages_without_end(public, monkeypatch):
    async def open_page(at):
        async with httpx.AsyncClient(base_url=public.url, headers={"x-forwarded-for": at}) as http:
            page, *_ = await knock(http)
            await http.get(page)
            return (await http.get(page + "state")).json()["step"]

    def open_now():
        return sum(1 for x in public.house.pending.values() if x.flow and x.until)

    for _ in range(host.MOST_PAGES + 2):
        assert await open_page("2001:db8::1") == "qr"
    assert open_now() == host.MOST_PAGES
    assert await open_page("203.0.113.9") == "qr"
    monkeypatch.setattr(host, "MOST_STRANGERS", 1)
    assert await open_page("203.0.113.10") == "crowded"


async def test_a_public_host_says_who_runs_it(public, monkeypatch):
    async with httpx.AsyncClient(base_url=public.url) as http:
        for name in ("help", "privacy", "terms"):
            for lang in ("ru", "en"):
                page = await http.get(f"/{name}?lang={lang}")
                assert page.status_code == 200 and "{{" not in page.text and "help@example.com" in page.text
                assert "<b> & Co" not in page.text and f'lang="{lang}"' in page.text
        assert 'class="public"' in (await http.get("/", headers={"accept": "text/html"})).text
    server.CONFIG.write_text(server.CONFIG.read_text().replace("operator", "nobody"))
    with pytest.raises(SystemExit, match="operator"):
        host.serve()


async def test_a_private_host_has_no_public_pages(house):
    async with httpx.AsyncClient(base_url=house.url) as http:
        assert (await http.get("/privacy")).status_code == 404


async def test_the_owner_removes_somebody_who_was_not_invited(public, capsys):
    await come(public, EVE)
    host.main(["people"])
    assert "203: Ева" in capsys.readouterr().out
    await asyncio.to_thread(host.main, ["remove", "203"])
    assert not public.house.people and "deleted" in capsys.readouterr().out
