from telethon.sessions import StringSession

from telex import lookup, tg


def test_every_client_on_the_login_is_called_telex_in_the_list_of_devices():
    account = tg.Account("main", StringSession(), 1, "x", tg.Log(":memory:"))
    for client in (account, lookup.reader(account)):
        said = client._init_request
        assert (said.device_model, said.app_version, said.system_version) == ("Telex", "1.0", tg.DEVICE["system_version"])
