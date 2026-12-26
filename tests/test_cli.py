import os

import pytest
from conftest import MASHA, Fake
from telethon import errors

from telex import cli, server, tg


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATE", tmp_path / "state")
    monkeypatch.setattr(server, "CONFIG", tmp_path / "c.toml")
    server.CONFIG.write_text('api_id=1\napi_hash="x"\npublic_url="http://x"\naccounts=["main"]')
    return tmp_path


async def test_config_opens_private_files(home):
    config, [account] = server.load()
    assert account.alias == "main" and config["public_url"] == "http://x"
    files = list(server.STATE.iterdir())
    assert files and (os.name == "nt" or all(f.stat().st_mode & 0o077 == 0 for f in files))


async def test_check_prints_no_content(home, monkeypatch, capsys):
    async def nothing(accounts):
        pass
    monkeypatch.setattr(tg, "start", nothing)
    monkeypatch.setattr(server, "load", lambda: ({}, [Fake()]))
    with pytest.raises(SystemExit) as done:
        await cli.check()
    text = capsys.readouterr().out
    assert "счёт" not in text and "Маша" not in text and text.count("ms") == 8
    assert done.value.code == 0, text


async def test_login_wants_a_known_alias(home):
    with pytest.raises(SystemExit, match="nobody"):
        await cli.login("nobody")


@pytest.mark.parametrize("scanned_before", [True, False])
async def test_login_asks_for_the_cloud_password(home, monkeypatch, capsys, scanned_before):
    needed = errors.SessionPasswordNeededError(request=None)
    typed = iter(["wrong", "right"])

    class QR:
        url = "tg://login?token=x"

        async def wait(self, timeout):
            raise needed

    class Waiting(Fake):
        done = False

        async def connect(self): ...
        async def disconnect(self): ...
        async def is_user_authorized(self):
            return self.done

        async def qr_login(self):
            if scanned_before:
                raise needed
            return QR()

        async def sign_in(self, *, password):
            if password == "wrong":
                raise errors.PasswordHashInvalidError(request=None)
            self.done = True

        async def get_me(self):
            return MASHA

    monkeypatch.setattr(server, "load", lambda only: ({}, [Waiting()]))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: next(typed))
    await cli.login("main")
    text = capsys.readouterr().out
    assert "Wrong password" in text and "Connected: main" in text


@pytest.mark.parametrize("known,fresh", [("main", True), ("other", True), ("main", False)])
async def test_a_sign_in_with_another_persons_phone_is_undone(home, monkeypatch, known, fresh):
    server.CONFIG.write_text(server.CONFIG.read_text().replace('["main"]', '["main", "other"]'))
    server.STATE.mkdir()
    log = tg.Log(server.STATE / "main.db")
    tg.Log(server.STATE / f"{known}.db").own(MASHA.id if known == "other" else 999)
    out = []

    class Scanned(Fake):
        asked = 0

        async def connect(self): ...
        async def disconnect(self): ...
        async def is_user_authorized(self):
            self.asked += 1
            return not fresh or self.asked > 1

        async def get_me(self):
            return MASHA

        async def log_out(self):
            out.append(self.alias)

    monkeypatch.setattr(server, "load", lambda only: ({}, [Scanned(log)]))
    with pytest.raises(SystemExit, match="not the right account"):
        await cli.login("main")
    assert out == ["main"] * fresh and log.owner() == (999 if known == "main" else None)


async def test_the_service_stays_and_says_that_nobody_is_logged_in(home, monkeypatch):
    async def quiet(self): ...

    async def nobody(self):
        return False
    monkeypatch.setattr(tg.Account, "connect", quiet)
    monkeypatch.setattr(tg.Account, "disconnect", quiet)
    monkeypatch.setattr(tg.Account, "is_user_authorized", nobody)
    config, accounts = server.load()
    app = server.Telex(accounts, "")
    await tg.start(app.accounts)
    with pytest.raises(server.api.Refused, match="telex setup"):
        app.account(None)
