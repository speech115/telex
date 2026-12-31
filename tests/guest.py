"""One person's Telex in a process of its own, as `telex host` starts it, with a Telegram that is not there."""

import os
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parents[1]), str(Path(__file__).parent)]

import conftest
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t

from telex import server, tg

STATE = Path(os.environ["TELEX_STATE"])


class Guest(conftest.Fake):
    """Whose Telegram it is stands in the key of the session, which only the key of the host opens; the file `revoked` means that they ended it on the phone."""

    def __init__(self, alias, session, api_id, api_hash, log):
        super().__init__(log)
        self.whose = int.from_bytes(session.auth_key.key[:8])
        conftest.HISTORY[101] = [conftest.message(1, 101, f"секрет {self.whose}")]

    async def connect(self): ...
    async def disconnect(self): ...
    async def learn_names(self): ...
    async def stay(self): ...
    async def answers(self):
        return True

    async def is_user_authorized(self):
        return not (STATE / "revoked").exists() and not (STATE / "trouble").exists()

    async def get_me(self):
        return t.User(id=self.whose, is_self=True, first_name="Я", access_hash=5)

    async def log_out(self):
        if (STATE / "no_line").exists():
            return False
        (STATE.parents[2] / f"logged_out_{self.whose}").touch()
        return True

    async def __call__(self, request, *args, **more):
        if isinstance(request, f.users.GetUsersRequest) and (STATE / "revoked").exists():
            raise errors.AuthKeyUnregisteredError(request)
        await self.daily.take(self, request)  # the real one does it in `_call`, which is below what is played here
        return await super().__call__(request, *args, **more)


tg.Account = Guest
server.serve()
