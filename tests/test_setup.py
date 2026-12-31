import asyncio
import json
import os
import plistlib
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import MASHA
from telethon import errors

from telex import auth, call, cli, server, service, setup, setup_web, skill, tg

HASH = "0123456789abcdef" * 2


class QR:
    url = "tg://login?token=x"

    def __init__(self, world):
        self.world, self.expires = world, datetime.now(UTC) + timedelta(seconds=30 + world.behind)

    async def wait(self, timeout):
        self.world.waited = timeout
        await self.world.scan.wait()
        if self.world.locked:
            raise errors.SessionPasswordNeededError(None)


class Telegram:
    """What the page needs of Telegram; `world` is shared by every client."""

    def __init__(self, world, path):
        self.world, self.path, self.there = world, path, False
        self._sender = SimpleNamespace(_state=SimpleNamespace(time_offset=world.behind))

    def is_connected(self):
        return self.there

    async def connect(self):
        self.there = True
        self.path.write_text("a session")

    async def disconnect(self):
        self.there = False

    async def log_out(self):
        self.world.undone += 1

    async def get_me(self):
        return self.world.me

    async def qr_login(self):
        if self.world.refuse:
            raise self.world.refuse
        return QR(self.world)

    async def __call__(self, request):
        return SimpleNamespace(hint="a cat")

    async def send_code_request(self, phone):
        return SimpleNamespace(phone_code_hash="h")

    async def sign_in(self, phone=None, code=None, password=None, phone_code_hash=None):
        if code not in (None, "12345"):
            raise errors.PhoneCodeInvalidError(None)
        if password not in (None, "right"):
            raise errors.PasswordHashInvalidError(None)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATE", tmp_path / "state")
    monkeypatch.setattr(server, "CONFIG", tmp_path / "telex.toml")
    server.STATE.mkdir()
    there = SimpleNamespace(scan=asyncio.Event(), locked=False, refuse=None, undone=0, me=MASHA, behind=0)
    monkeypatch.setattr(setup, "client", lambda path, keys, **_: Telegram(there, path))
    return there


async def until(true):
    async with asyncio.timeout(2):
        while not true():
            await asyncio.sleep(0.005)


async def test_the_page_from_the_keys_to_the_end(world):
    flow = setup.Flow("main")
    await flow.start()
    async with setup_web.serve(flow) as site:
        def ask(path="", body=None, **headers):
            request = urllib.request.Request(site.url + path, None if body is None else json.dumps(body).encode(),
                                             {"Content-Type": "application/json"} | headers)
            try:
                with urllib.request.urlopen(request, timeout=5) as answer:
                    return answer.status, answer.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        assert 'lang="en"' in (await asyncio.to_thread(ask))[1]
        assert 'lang="ru"' in (await asyncio.to_thread(ask, **{"Accept-Language": "ru-RU,en;q=0.5"}))[1]
        assert (await asyncio.to_thread(ask, "cancel", {}, Origin="http://evil.example"))[0] == 403
        code, said = await asyncio.to_thread(ask, "keys", {"api_id": "x", "api_hash": HASH})
        assert code == 400 and json.loads(said)["error"] == {"code": "api_id"}
        code, said = await asyncio.to_thread(ask, "keys", {"api_id": "17", "api_hash": HASH})
        assert code == 200 and json.loads(said)["qr"]["svg"].startswith("<svg")
        assert not server.CONFIG.exists()
        world.scan.set()
        await asyncio.wait_for(flow.finished.wait(), 2)
        said = json.loads((await asyncio.to_thread(ask, "state"))[1])
        assert said["step"] == "done" and said["user"]["username"] == "masha" and site.final_delivered.is_set()
    await flow.close()
    assert tomllib.loads(server.CONFIG.read_text()) == {"api_id": 17, "api_hash": HASH, "accounts": ["main"]}
    assert setup.session("main").read_text() == "a session" and not flow.staged.exists()
    assert tg.Log(server.STATE / "main.db").owner() == MASHA.id
    if os.name != "nt":
        assert server.CONFIG.stat().st_mode & 0o077 == 0


async def test_keys_that_telegram_refuses_are_asked_again(world):
    world.refuse, flow = errors.ApiIdInvalidError(None), setup.Flow("main")
    assert await flow.act("keys", {"api_id": "17", "api_hash": HASH}) == "invalid"
    assert flow.step == "keys" and flow.error == {"code": "bad_keys"} and not server.CONFIG.exists()
    world.refuse = None
    assert await flow.act("keys", {"api_id": "17", "api_hash": HASH}) == "ok" and flow.step == "qr"
    await flow.close()


@pytest.mark.parametrize("behind", [260, -260])
async def test_a_wrong_clock_does_not_keep_a_dead_code_on_the_page(world, behind):
    world.behind, world.waited, flow = behind, None, setup.Flow("main")
    await flow.act("keys", {"api_id": "17", "api_hash": HASH})
    await until(lambda: world.waited)
    assert 25 < flow.view()["qr"]["expires_in"] <= 30 and 25 < world.waited < 30.01  # the clocks may stand still, and floats round
    await flow.close()


async def test_the_login_hears_that_the_code_was_scanned(tmp_path, monkeypatch):
    """Telegram tells it with an update, and sends none to a client that wants none."""
    async def connect(self): ...
    monkeypatch.setattr(server, "STATE", tmp_path)
    monkeypatch.setattr(server, "CONFIG", tmp_path / "telex.toml")
    monkeypatch.setattr(setup.TelegramClient, "connect", connect)
    flow = setup.Flow("main")
    flow.keys = 17, HASH
    assert not (await flow.opened())._no_updates
    await flow.close()


async def test_the_cloud_password_after_the_code(world):
    world.locked, flow = True, setup.Flow("main")
    await flow.act("keys", {"api_id": "17", "api_hash": HASH})
    world.scan.set()
    await until(lambda: flow.step == "password")
    assert flow.view()["hint"] == "a cat"
    assert await flow.act("password", {"password": "wrong"}) == "invalid" and flow.error == {"code": "bad_password"}
    assert await flow.act("password", {"password": "right"}) == "ok" and flow.step == "done"


async def test_a_phone_number_in_place_of_the_code(world):
    flow = setup.Flow("main")
    await flow.act("keys", {"api_id": "17", "api_hash": HASH})
    assert await flow.act("use-phone", {}) == "ok"
    assert await flow.act("phone", {"phone": "+1 555 123-45-67"}) == "ok"
    assert "5551234" not in json.dumps(flow.view())
    assert await flow.act("code", {"code": "11111"}) == "invalid" and flow.error == {"code": "bad_code"}
    assert await flow.act("code", {"code": "12 345"}) == "ok" and flow.step == "done"


async def test_a_second_account_needs_no_keys_and_is_not_the_first_again(world):
    setup.remember("main", (17, HASH))
    tg.Log(server.STATE / "main.db").own(MASHA.id)
    flow = setup.Flow("work")
    await flow.start()
    assert flow.step == "qr"
    world.scan.set()
    await until(lambda: flow.error)
    assert "already, as main" in flow.error["detail"] and world.undone == 1
    assert setup.config()["accounts"] == ["main"] and not setup.session("work").exists()
    world.me = SimpleNamespace(id=5, first_name="W", last_name=None, username=None)
    assert await flow.act("qr", {}) == "ok"
    await until(lambda: setup.config()["accounts"] == ["main", "work"])
    await flow.close()


async def test_an_account_that_works_is_kept(world):
    setup.remember("main", (17, HASH))
    setup.session("main").write_text("old")
    flow = setup.Flow("main")
    await flow.start()
    assert flow.step == "connected" and await flow.act("keep", {}) == "ok" and flow.step == "done"


async def test_a_page_that_was_closed_ends_the_setup(world, monkeypatch):
    setup.remember("main", (17, HASH))
    monkeypatch.setattr(setup, "AWAY", 0.2)
    monkeypatch.setattr(setup, "LINGER", 0.1)
    monkeypatch.setattr(setup.webbrowser, "open", lambda _: True)
    async with asyncio.timeout(10):
        assert not await setup.browser("main")


def test_a_last_line_without_an_end_is_no_trouble(world):
    server.CONFIG.write_text('accounts = ["main"]')
    setup.put("public_url", "https://x.example")
    assert setup.config() == {"accounts": ["main"], "public_url": "https://x.example"}


def test_what_the_owner_wrote_in_the_settings_stays(world):
    server.CONFIG.write_text('# mine\naccounts = [\n  "main",\n]\n[history]\napi_id = 3\n')
    setup.remember("work", (17, HASH))
    text = server.CONFIG.read_text()
    assert "# mine" in text and tomllib.loads(text) == {
        "accounts": ["main", "work"], "api_id": 17, "api_hash": HASH, "history": {"api_id": 3}}


@pytest.mark.parametrize("ends", ["done", "cancelled", "breaks"])
def test_the_service_comes_back_however_the_login_ends(world, monkeypatch, ends):
    setup.remember("main", (17, HASH))
    done = []

    async def browser(alias):
        if ends == "breaks":
            raise OSError
        return ends == "done"
    monkeypatch.setattr(setup, "browser", browser)
    monkeypatch.setattr(setup, "no_browser_here", lambda: False)
    for name in ("halt", "start"):
        monkeypatch.setattr(service, name, lambda name=name: done.append(name))
    monkeypatch.setattr(skill, "install", lambda: done.append("skill"))
    if ends == "done":
        setup.setup()
    else:
        with pytest.raises((SystemExit, OSError)):
            setup.setup()
    assert done == ["halt"] + ["skill"] * (ends == "done") + ["start"]


def test_the_skill_goes_to_every_agent_that_is_here_and_away_again(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".claude").mkdir(), (tmp_path / ".codex").mkdir()
    skill.install()
    here = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert here == [".agents/skills/telex/SKILL.md", ".claude/skills/telex/SKILL.md", ".codex/rules/telex.rules"]
    skill.remove()
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_codex_may_only_read_without_a_question():
    [plain, marked] = skill.rules("/x/telex").splitlines()
    for rule in plain, marked:
        words = set(re.findall(r'"([^"]+)"', rule))
        assert not words & {"send", "act", "do", "draft_message", "clone_run", "run", "file", "watch", "launcher", "setup"}
        assert {"chats", "batch"} <= words


def test_windows_stops_a_service_that_does_not_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(call, "STATE", str(tmp_path))
    monkeypatch.setattr(service, "WINDOWS", True)
    monkeypatch.setattr(call, "ask", lambda words: (3, b""))
    code = f"import sys; from telex import service, call; call.STATE = {str(tmp_path)!r}; service.subprocess.run = " \
           "lambda *a, **k: (print('up', flush=True), service.time.sleep(60)); service.subprocess.CREATE_NO_WINDOW = 0; service.tended()"
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as one:
        assert one.stdout.readline() == "up\n" and service.watched()

        def kill(*words):
            assert words[0] == "taskkill" and words[-1] == str(one.pid)
            one.kill(), one.wait()
        if os.name != "nt":
            monkeypatch.setattr(service, "tell", kill)
        service.halt()
    assert not service.watched()


def test_the_files_of_the_service_name_this_program(monkeypatch):
    monkeypatch.setenv("TELEX_STATE", "/there")
    said = plistlib.loads(service.plist())
    assert said["ProcessType"] == "Standard"  # an agent waits for its answers
    assert said["ProgramArguments"][1:] == ["serve"] and said["EnvironmentVariables"]["TELEX_STATE"] == "/there"
    assert 'Environment="TELEX_STATE=/there"' in service.systemd() and "serve\n" in service.systemd()


def test_who_may_come_in_from_outside(world, monkeypatch, capsys):
    setup.remember("main", (17, HASH))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "a long password")
    with pytest.raises(SystemExit, match="telex remote"):
        auth.Owner("https://x.example", server.STATE)
    cli.remote("https://x.example/")
    assert setup.config()["public_url"] == "https://x.example" and "a long password" not in capsys.readouterr().out
    owner = auth.Owner("https://x.example", server.STATE)
    code = auth.pyotp.TOTP(owner.owner["totp_secret"]).now()
    assert not owner.check("another password", code) and owner.check("a long password", code)


def test_the_version_and_the_help_need_no_service(monkeypatch, capsys):
    for words, said in (["--version"], r"\d+\.\d+\.\d+"), ([], "telex TOOL"), (["setup", "--help"], "telex start"):
        monkeypatch.setattr(call.sys, "argv", ["telex", *words])
        monkeypatch.setattr(call, "WINDOWS", False)
        assert call.main() == 0 and re.search(said, capsys.readouterr().out)
