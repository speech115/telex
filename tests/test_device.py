import tomllib
from pathlib import Path

from telethon.sessions import StringSession
from telethon.tl import types

from telex import lookup, tg


def test_every_client_on_the_login_is_called_telex_in_the_list_of_devices():
    account = tg.Account("main", StringSession(), 1, "x", tg.Log(":memory:"))
    major, minor, _ = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["version"].split(".")
    for client in (account, lookup.reader(account)):
        said = client._init_request
        assert (said.device_model, said.app_version, said.system_version) == ("Telex", f"{major}.{minor}", tg.DEVICE["system_version"])


def test_a_username_is_found_without_reading_every_name(tmp_path):
    account = tg.Account("main", str(tmp_path / "main"), 1, "x", tg.Log(":memory:"))
    account.session.process_entities(types.contacts.Contacts([], 0, [types.User(id=5, access_hash=7, username="Masha")]))
    account.session.save()
    assert account.session.get_entity_rows_by_username("masha")[:2] == (5, 7)
    plan = account.session._cursor().execute("EXPLAIN QUERY PLAN SELECT id FROM entities WHERE username='masha'").fetchall()
    assert "telex_username" in str(plan)
    account.session.close()
