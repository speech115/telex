import base64
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from telethon.sessions import MemorySession
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import tg

if os.name == "nt":  # every commit waits for the disk there, and the tests make thousands
    CONNECT = sqlite3.connect

    def hasty(*args, **more):
        db = CONNECT(*args, **more)
        db.execute("PRAGMA synchronous=OFF")
        return db
    sqlite3.connect = hasty

NOW = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
MASHA = t.User(id=101, first_name="Маша", last_name="Фёдорова", access_hash=1, username="masha")
MASHA2 = t.User(id=102, first_name="Маша", last_name="Иванова", access_hash=2)
SERVICE = t.User(id=777000, first_name="Telegram", access_hash=3)
TEAM = t.Channel(id=500, title="Команда", photo=t.ChatPhotoEmpty(), date=NOW, access_hash=4,
                 megagroup=True)
USERS = [MASHA, MASHA2, SERVICE]


def message(id, user, text):
    return t.Message(id=id, peer_id=t.PeerUser(user), message=text, date=NOW)


HISTORY = {101: [message(2, 101, "оплатим счёт завтра"), message(1, 101, "привет")]}


class Fake(tg.Account):
    def __init__(self, log=None):
        super().__init__("main", MemorySession(), 1, "x", log or tg.Log(":memory:"))
        self.sent, self.fail = [], None
        self.now: dict[int, t.Message | None] = {}
        self.tops, self.team = [HISTORY[101][0]], TEAM
        self._mb_entity_cache.extend(USERS, [TEAM])
        self.session.process_entities(t.contacts.Found([], [], [TEAM], USERS))
        for entity in (*USERS, TEAM):
            self._learn(entity)

    @property
    def done(self):
        return [r for r in self.sent if not isinstance(r, f.users.GetUsersRequest)]

    async def caught_up(self):
        pass

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        await request.resolve(self, tg.utils)
        bytes(request)
        self.sent.append(request)
        if self.fail:
            raise self.fail
        match request:
            case f.messages.GetHistoryRequest():
                rows = HISTORY.get(getattr(request.peer, "user_id", 101), [])
                rows = [m for m in rows if not request.offset_id or m.id < request.offset_id]
                if len(rows) > request.limit > 0:
                    return t.messages.MessagesSlice(len(rows), rows[: request.limit], [], [], USERS)
                return t.messages.Messages(rows, [], [], USERS)
            case f.messages.GetMessagesRequest():
                ids = [getattr(x, "id", 1) for x in request.id]
                rows = [self.now.get(i, message(i, 101, "а")) or t.MessageEmpty(i, None) for i in ids]
                return t.messages.Messages(rows, [], [], USERS)
            case f.messages.SearchGlobalRequest() | f.messages.SearchRequest():
                rows = [message(9, 777000, "Login code: 12345"), HISTORY[101][0]]
                return t.messages.Messages(rows, [], [], USERS)
            case f.messages.GetDialogsRequest():
                top = [message(9, 777000, "Login code: 12345"), HISTORY[101][0]]
                read = t.PeerNotifySettings()
                dialogs = [
                    t.Dialog(m.peer_id, m.id, 0, 0, 3, 0, 0, 0, read) for m in top
                ]
                return t.messages.Dialogs(dialogs, top, [], USERS)
            case f.messages.GetPeerDialogsRequest():
                asked = {tg.utils.get_peer_id(p.peer) for p in request.peers}
                top = [m for m in self.tops if tg.utils.get_peer_id(m.peer_id) in asked]
                return t.messages.PeerDialogs(
                    [t.Dialog(m.peer_id, m.id, 0, 0, 3, 0, 0, 0, t.PeerNotifySettings())
                     for m in top], top, [self.team], USERS, None)
            case f.contacts.GetContactsRequest():
                return t.contacts.Contacts([], 0, USERS)
            case f.messages.SendMessageRequest():
                return t.UpdateShortSentMessage(id=77, pts=1, pts_count=1, date=NOW, out=True)
            case f.contacts.ResolveUsernameRequest():
                return t.contacts.ResolvedPeer(t.PeerUser(101), [], USERS)
            case f.users.GetUsersRequest() if not isinstance(request.id[0], t.InputUserSelf):
                return [u for u in USERS if u.id == request.id[0].user_id]
            case f.users.GetUsersRequest():
                return [t.User(id=7, is_self=True, first_name="Я", access_hash=5)]
            case f.upload.SaveFilePartRequest():
                return True
        return t.Updates([], [], [], NOW, 0)


@pytest.fixture
def socket_dir():
    with TemporaryDirectory(dir=None if os.name == "nt" else "/tmp", ignore_cleanup_errors=True) as directory:
        yield Path(directory)


@pytest.fixture
def account():
    return Fake()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
