"""How much one person of `telex host` may send in a day.

Everybody there shares one app of Telegram, and Telegram may close it for what one of them does. People report messages from
strangers, so these are counted apart: writing first, inviting, calling, joining, and looking up phone numbers.
A copy of a channel (clones.py) goes through a client of its own and is not counted."""

import re
import sqlite3
import time

from telethon import utils
from telethon.tl import functions as f
from telethon.tl import types as t

from . import api

DAY = 24 * 60 * 60
MESSAGES, STRANGERS = 100, 5



def digits(phone: str) -> str:
    return "+" + re.sub(r"\D", "", phone)


SENDS = {
    f.messages.SendMessageRequest: lambda r: (r.peer, 1),
    f.messages.SendMediaRequest: lambda r: (r.peer, 1),
    f.messages.SendMultiMediaRequest: lambda r: (r.peer, len(r.multi_media)),
    f.messages.SendInlineBotResultRequest: lambda r: (r.peer, 1),
    f.messages.SendQuickReplyMessagesRequest: lambda r: (r.peer, len(r.id)),
    f.messages.SendScreenshotNotificationRequest: lambda r: (r.peer, 1),
    f.messages.ForwardMessagesRequest: lambda r: (r.to_peer, len(r.id)),
    f.messages.StartBotRequest: lambda r: (r.peer, 1),
}
MEETS = {
    f.messages.AddChatUserRequest: lambda r: [r.user_id],
    f.messages.CreateChatRequest: lambda r: r.users,
    f.messages.RequestEncryptionRequest: lambda r: [r.user_id],
    f.channels.InviteToChannelRequest: lambda r: r.users,
    f.phone.InviteToGroupCallRequest: lambda r: r.users,
    f.phone.InviteConferenceCallParticipantRequest: lambda r: [r.user_id],
    f.phone.RequestCallRequest: lambda r: [r.user_id],
}
ENTERS = {
    f.channels.JoinChannelRequest: lambda r: [str(utils.get_peer_id(r.channel))],
    f.messages.ImportChatInviteRequest: lambda r: [r.hash],
    f.chatlists.JoinChatlistInviteRequest: lambda r: [str(utils.get_peer_id(p)) for p in r.peers],
    f.chatlists.JoinChatlistUpdatesRequest: lambda r: [str(utils.get_peer_id(p)) for p in r.peers],
    f.contacts.ImportContactsRequest: lambda r: [digits(c.phone) for c in r.contacts],
    f.contacts.ResolvePhoneRequest: lambda r: [digits(r.phone)],
}
COUNTED = (*SENDS, *MEETS, *ENTERS)


async def is_stranger(a, id: int) -> bool:
    if id in (0, a._self_id) or id in a.latest:
        return False
    peer = await a.get_input_entity(t.PeerUser(id))
    return not (await a(f.messages.GetHistoryRequest(peer, 0, None, 0, 1, 0, 0, 0))).messages


class Daily:
    def __init__(self, db: sqlite3.Connection, messages: int = MESSAGES, strangers: int = STRANGERS):
        self.db, self.most = db, {"message": messages, "stranger": strangers}
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS spent(id INTEGER PRIMARY KEY, at INTEGER, what TEXT, who TEXT, n INTEGER)")

    async def take(self, a, request) -> list[int]:
        """The places in the book that `give_back` frees again. Refuses before anything reaches Telegram."""
        kind = type(request)
        if kind not in COUNTED:
            return []
        await request.resolve(a, utils)
        sent, users, places = 0, [], ENTERS[kind](request) if kind in ENTERS else []
        if kind in SENDS:
            peer, sent = SENDS[kind](request)
            if isinstance(peer, t.InputPeerSelf) or getattr(peer, "user_id", 0) == a._self_id:
                return []
            if isinstance(peer, t.InputPeerUser | t.InputPeerUserFromMessage):
                users = [peer]
            elif a.kinds.get(utils.get_peer_id(peer)) == "channel":  # the readers of a channel chose to be there
                return []
        elif kind in MEETS:
            users = MEETS[kind](request)
        ids = dict.fromkeys(u.user_id for u in users if hasattr(u, "user_id"))
        return self.write(sent, [str(id) for id in ids if await is_stranger(a, id)] + places)

    def write(self, sent: int, met: list[str]) -> list[int]:
        """No `await` in here: two calls at once cannot take the same place."""
        now = int(time.time())
        with self.db:
            self.db.execute("DELETE FROM spent WHERE at<=?", (now - DAY,))
            known = {who for (who,) in self.db.execute("SELECT who FROM spent WHERE what='stranger'")}
            wanted = [("message", "", sent)] * bool(sent) + [("stranger", who, 1) for who in dict.fromkeys(met) if who not in known]
            for what, most in self.most.items():
                used, first = self.db.execute("SELECT coalesce(sum(n), 0), min(at) FROM spent WHERE what=?", (what,)).fetchone()
                more = sum(n for kind, _, n in wanted if kind == what)
                if more and used + more > most:
                    raise api.Refused(self.said(what, used, most, first))
            return [self.db.execute("INSERT INTO spent(at, what, who, n) VALUES(?,?,?,?)", (now, *row)).lastrowid or 0 for row in wanted]

    @staticmethod
    def said(what: str, used: int, most: int, first: int | None) -> str:
        whom = "messages" if what == "message" else "new people and groups (nobody wrote in that chat before)"
        later = f"; the next place is free at {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(first + DAY))}" if first else ""
        return (f"nothing was sent: this server allows {most} {whom} in 24 hours, and {used} are used{later}. "
                "Tell the user, and do not look for a way around it")  # fmt: skip

    def give_back(self, places: list[int]) -> None:
        with self.db:
            self.db.executemany("DELETE FROM spent WHERE id=?", [(i,) for i in places])

    def not_met(self, places: list[int], ids: list[int]) -> None:
        """Telegram accepted an invitation and named people whom it did not add."""
        with self.db:
            self.db.executemany("DELETE FROM spent WHERE id=? AND what='stranger' AND who=?", [(i, str(id)) for i in places for id in ids])
