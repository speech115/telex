"""A display name shared by a peer that refuses us still resolves the others.

The session file maps display names to peers. When a private channel and a
user carry the same name, a refusal on the channel must not abort the lookup.
"""

import json

import pytest
from telethon import errors as telethon_errors, utils
from telethon.sessions import SQLiteSession
from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake
from tests.fakes.messages import DATE, message
from tgcli.cli import main
from tgcli.client import Client

NAME = "Fixture Person"
USER_ID = 4242
CHANNEL_ID = 777


def _private_channel() -> types.Channel:
    return types.Channel(
        CHANNEL_ID, NAME, types.ChatPhotoEmpty(), DATE, access_hash=77, broadcast=True
    )


class SessionFileClient(Client):
    """A real tgcli Client on a real session file; Telegram RPCs are stubbed."""

    def __init__(self, path, entities, *, accessible):
        super().__init__(SQLiteSession(str(path)), 1, "offline-placeholder")
        self.requests = []
        self.accessible = {utils.get_peer_id(entity) for entity in accessible}
        self._by_id = {utils.get_peer_id(entity): entity for entity in entities}
        users = [item for item in entities if isinstance(item, types.User)]
        chats = [item for item in entities if not isinstance(item, types.User)]
        self.session.process_entities(types.contacts.ResolvedPeer(None, chats, users))
        reachable = [self._by_id[peer_id] for peer_id in self.accessible]
        self.messages = FakeClient(
            messages=[message(7, item, message="needle") for item in reachable],
            message_total=1,
        )

    async def connect(self):
        raise AssertionError("No network connection allowed")

    def _fetch(self, input_peer):
        peer_id = utils.get_peer_id(input_peer)
        if peer_id not in self.accessible:
            raise telethon_errors.ChannelPrivateError(request=None)
        return self._by_id[peer_id]

    async def __call__(self, request, *args, **kwargs):
        self.requests.append(request)
        if isinstance(request, functions.users.GetUsersRequest):
            return [self._fetch(item) for item in request.id]
        if isinstance(request, functions.channels.GetChannelsRequest):
            return types.messages.Chats(chats=[self._fetch(i) for i in request.id])
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            for peer_dialog in request.peers:
                self._fetch(peer_dialog.peer)
            return types.messages.PeerDialogs(
                dialogs=[],
                messages=[],
                chats=[],
                users=[],
                state=types.updates.State(
                    pts=0, qts=0, date=DATE, seq=0, unread_count=0
                ),
            )
        if isinstance(
            request,
            functions.messages.SendMessageRequest
            | functions.messages.ForwardMessagesRequest
            | functions.messages.EditMessageRequest
            | functions.messages.DeleteMessagesRequest,
        ):
            return types.Updates(
                updates=[types.UpdateMessageID(id=99, random_id=1)],
                users=[],
                chats=[],
                date=DATE,
                seq=0,
            )
        raise AssertionError(f"Unexpected offline RPC: {type(request).__name__}")

    async def edit_message(self, entity, message_id, text, **kwargs):
        self.requests.append(("edit_message", entity, message_id, text))
        return message(message_id, entity, message=text)

    async def delete_messages(self, entity, message_ids, **kwargs):
        self.requests.append(("delete_messages", entity, message_ids))

    def iter_messages(self, *args, **kwargs):
        return self.messages.iter_messages(*args, **kwargs)

    async def get_messages(self, *args, **kwargs):
        return await self.messages.get_messages(*args, **kwargs)


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        'default_account = "main"\n[accounts.main]\n'
        'api_id = 12345\napi_hash = "offline-placeholder"\n'
    )
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    monkeypatch.setenv("TGCLI_READONLY", "1")


COMMANDS = [
    ["resolve", "--json", "--", NAME],
    ["read", "--json", "--", NAME],
    ["search", "--json", "--", NAME, "needle"],
    ["info", "--json", "--", NAME],
]


def _request_kinds(client) -> list[str]:
    return [type(request).__name__ for request in client.requests]


@pytest.mark.parametrize("case", ["unique", "duplicate", "renamed"])
def test_send_previews_only_an_unambiguous_current_name(
    config_env, monkeypatch, capsys, tmp_path, case
):
    user = types.User(USER_ID, first_name=NAME, access_hash=41)
    entities = [user]
    if case == "duplicate":
        entities.append(types.User(4243, first_name=NAME, access_hash=42))
    client = SessionFileClient(tmp_path / "s", entities, accessible=entities)
    if case == "renamed":
        user.first_name = "Different Person"
    make_session_fake(monkeypatch, client)
    media = tmp_path / "sample.mp4"
    media.write_bytes(b"sample")
    code = main(["send", "--json", "--dry-run", NAME, "--file", str(media)])
    result = json.loads(capsys.readouterr().out)
    if case == "unique":
        assert code == 0
        assert result["to"]["id"] == USER_ID
        assert result["dry_run"] is True
    else:
        assert code == 2
        assert "numeric" in result["error"]["message"]
    assert set(_request_kinds(client)) <= {"GetUsersRequest"}


@pytest.mark.parametrize("argv", COMMANDS, ids=lambda argv: argv[0])
def test_a_name_whose_every_peer_refuses_is_not_found(
    config_env, monkeypatch, capsys, tmp_path, argv
):
    client = SessionFileClient(tmp_path / "s", [_private_channel()], accessible=[])
    make_session_fake(monkeypatch, client)

    assert main(argv) == 4

    output = capsys.readouterr()
    assert json.loads(output.out)["error"]["code"] == "NOT_FOUND"
    expected = (
        ["GetPeerDialogsRequest", "GetChannelsRequest"]
        if argv[0] == "read"
        else ["GetChannelsRequest"]
    )
    assert _request_kinds(client) == expected
