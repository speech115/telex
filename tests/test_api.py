import inspect
from pathlib import Path

import pytest
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import api

OPEN = [n for n in api.METHODS if n not in api.WIPES and (not api.DENIED.search(n) or api.HARMLESS.match(n))]


def sample(annotation, depth=0):
    kind, many = api._kind(annotation)
    if kind in api.PEERS:
        value = "Команда" if kind == "InputChannel" else "@masha"
    elif kind in api.ALIASES:
        name = min(api.ALIASES[kind], key=lambda n: sum(
            p.default is inspect.Parameter.empty for p in api.fields(api.TYPES[n]).values()))
        value = json_for(api.TYPES[name], depth + 1)
    else:
        value = {"int": 5, "str": "x", "bytes": "eA==", "bool": True, "float": 1.5,
                 "datetime": "2026-12-31T10:00:00+04:00"}.get(kind, {"_": "InputPeerSelf"})
    return [value] if many else value


def json_for(cls, depth=0):
    body = {k: sample(p.annotation, depth) for k, p in api.fields(cls).items()
            # Telethon defaults a bytes random_id to an int, so it is required in truth.
            if p.default is inspect.Parameter.empty or (k, p.annotation) == ("random_id", bytes)}
    return body if cls.__name__.endswith("Request") else {"_": api.name_of(cls), **body}


def test_the_closed_methods_are_written_down():
    book = Path(__file__).with_name("closed.txt")
    assert sorted(set(api.METHODS) - set(OPEN)) == book.read_text().split()


@pytest.mark.parametrize("name", OPEN)
async def test_every_open_method_builds_from_json(account, name):
    args = json_for(api.METHODS[name])
    await account.invoke(name, args, write=not api.is_read(name))
    assert type(account.sent[-1]) is api.METHODS[name]


async def test_json_equals_native(account):
    await account.invoke("messages.sendReaction", {
        "peer": "маша федорова", "msg_id": 2, "reaction": [{"_": "ReactionEmoji", "emoticon": "👍"}],
    }, write=True)
    native = f.messages.SendReactionRequest(
        t.InputPeerUser(101, 1), 2, reaction=[t.ReactionEmoji("👍")])
    assert bytes(account.sent[-1]) == bytes(native)


@pytest.mark.parametrize("name", [
    "auth.logOut", "account.deleteAccount", "account.updatePasswordSettings",
    "account.resetAuthorization", "messages.editChatCreator", "payments.sendStarsForm",
    "account.getTmpPassword", "functions.invokeWithLayer", "wallet.sendTransfer",
])
async def test_account_and_money_stay_closed(account, name):
    with pytest.raises(api.Refused, match="closed"):
        await account.invoke(name, {}, write=True)
    assert not account.sent


@pytest.mark.parametrize("name", [
    "messages.deleteMessages", "messages.getBotCallbackAnswer", "channels.joinChannel",
])
async def test_get_refuses_changes(account, name):
    with pytest.raises(api.Refused, match="`do`"):
        await account.invoke(name, {}, write=False)


@pytest.mark.parametrize("name", [
    "channels.deleteChannel", "channels.deleteHistory", "messages.deleteChat", "messages.deleteHistory",
    "messages.deletePhoneCallHistory", "messages.deleteSavedHistory", "messages.deleteTopicHistory",
])
async def test_nobody_deletes_a_whole_chat_or_its_history(account, name):
    for write in (True, False):
        with pytest.raises(api.Refused, match="whole chat"):
            await account.invoke(name, {}, write=write)
    assert not account.sent


@pytest.mark.parametrize("args", [
    {"peer": 777000}, {"peer": "Telegram"}, {"peer": {"_": "InputPeerUser", "user_id": 777000,
                                                     "access_hash": 3}},
])
async def test_login_code_chat_is_closed_every_way(account, args):
    with pytest.raises(api.Refused):
        await account.invoke("messages.getHistory", args, write=False)
    assert not any(isinstance(r, f.messages.GetHistoryRequest) for r in account.sent)


async def test_login_code_never_leaves_in_results(account):
    raw = await account.invoke("messages.getDialogs", {"offset_peer": "me"}, write=False)
    assert "12345" not in str(raw) and "счёт" in str(raw)


async def test_two_mashas_are_never_guessed(account):
    with pytest.raises(api.Refused, match="pass an id"):
        await account.invoke("messages.getHistory", {"peer": "Маша"}, write=False)


@pytest.mark.parametrize("args,why", [
    ({"peer": "me", "msg_id": 1, "emoji": "x"}, "unknown"), ({"peer": "me"}, "missing"),
    ({"peer": "me", "msg_id": 1, "reaction": ["👍"]}, "ReactionEmoji"),
])
async def test_wrong_arguments_teach(account, args, why):
    with pytest.raises(api.Refused, match=why):
        await account.invoke("messages.sendReaction", args, write=True)


def test_big_ids_survive_javascript():
    assert api.dump(t.ReactionCustomEmoji(5368324170671202286))["document_id"] == "5368324170671202286"


def test_exactly_these_harmless_ones_are_open():
    excepted = {n for n in api.METHODS if api.DENIED.search(n) and api.HARMLESS.match(n)}
    assert {n for n in excepted if not n.startswith(("payments.get", "payments.check"))} == {
        "account.getAuthorizations", "account.getWebAuthorizations", "account.getAccountTTL",
        "payments.displayStarGift", "payments.saveStarGift", "payments.toggleStarGiftsPinnedToTop",
        "payments.createStarGiftCollection", "payments.updateStarGiftCollection",
        "payments.reorderStarGiftCollections", "payments.deleteStarGiftCollection",
        "payments.toggleChatStarGiftNotifications"}
    api.allowed("account.getAuthorizations", write=False)
    for name in ("payments.transferStarGift", "payments.convertStarGift"):
        with pytest.raises(api.Refused, match="closed"):
            api.allowed(name, write=True)


async def test_a_time_without_its_offset_is_never_guessed(account):
    with pytest.raises(api.Refused, match="offset"):
        await account.invoke("messages.sendMessage", {"peer": "@masha", "message": "x", "schedule_date": "2027-01-05T10:00:00"}, write=True)
    assert not account.done
