import secrets

import pytest
from telethon.crypto import AuthKey
from telethon.sessions import StringSession

from telex import sealed

SECRET, KEY = b"\x07" * 256, secrets.token_bytes(32)


def made(path, key=KEY):
    s = sealed.Sealed(str(path), key)
    s.set_dc(2, "149.154.167.51", 443)
    s.auth_key = AuthKey(data=SECRET)
    s.save()
    return s


def test_the_file_of_a_login_does_not_show_its_key(tmp_path):
    s = made(tmp_path / "main")
    assert s.auth_key.key == SECRET
    s.set_dc(2, "149.154.167.51", 443)
    assert s.auth_key.key == SECRET
    s.save()
    s.close()
    assert not [f for f in tmp_path.iterdir() if SECRET[:16] in f.read_bytes()]
    again = sealed.Sealed(str(tmp_path / "main"), KEY)
    assert again.auth_key.key == SECRET and again.dc_id == 2
    assert StringSession.save(again) and again.clone().filename == ":memory:"  # what a clone and a download from another server need
    again.close()


def test_another_key_opens_nothing(tmp_path):
    made(tmp_path / "main").close()
    with pytest.raises(sealed.WrongKey):
        sealed.Sealed(str(tmp_path / "main"), secrets.token_bytes(32))


def test_without_a_key_everything_is_as_before(tmp_path, monkeypatch):
    assert sealed.at(tmp_path / "main") == str(tmp_path / "main")
    monkeypatch.setattr(sealed, "KEY", KEY)
    assert isinstance(sealed.at(tmp_path / "main"), sealed.Sealed)
