
import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import Fake
from mcp.server.mcpserver import MCPServer
from takeover import adopt
from telethon.tl import types as t
from test_clone import HERE, NOW, THERE
from test_clones import PAIRS, Whole, home, old  # noqa: F401 - fixtures

from telex import clone, clones, server


class Person:

    def __init__(self, me, made=()):
        self.me, self.made = me, made

    async def get_me(self):
        return SimpleNamespace(id=self.me)

    async def get_entity(self, peer):
        if peer.channel_id == 699:
            raise ValueError("no such chat here")
        return t.Channel(peer.channel_id, "x", t.ChatPhotoEmpty(), NOW, creator=peer.channel_id in self.made)


def ledger(state, source, copy, owner=None):
    found = clone.Ledger(state / f"clone-{source}-{copy}.db")
    found.begin(source, copy, 0)
    found.auto = True
    if owner:
        found.owner = owner
    return found


def jobs(state, person, sole=False):
    work = clones.Jobs(person, state, sole=sole)
    work.asked = []

    async def run(source, copy, **_):
        work.asked.append((source, copy))
    work.run = run
    return work


@pytest.mark.parametrize("first", [0, 1])
async def test_the_keeper_never_touches_the_copy_of_another_account(tmp_path, first):
    ledger(tmp_path, 500, 600, 7), ledger(tmp_path, 501, 601, 8)
    nobodys, strange = ledger(tmp_path, 502, 602), ledger(tmp_path, 503, 699)
    both = jobs(tmp_path, Person(7)), jobs(tmp_path, Person(8, made=[602]))
    for work in (both[first], both[1 - first]):
        await clones.fresh(work)
    assert both[0].asked == [(500, 600)] and both[1].asked == [(501, 601), (502, 602)]
    assert nobodys.owner == 8 and strange.owner is None


async def test_the_only_account_goes_on_with_a_copy_that_names_no_owner(tmp_path):
    book, work = ledger(tmp_path, 500, 600), jobs(tmp_path, Person(7), sole=True)
    await clones.fresh(work)
    assert work.asked == [(500, 600)] and book.owner == 7


async def test_one_account_that_fails_does_not_stop_the_keeper(tmp_path):
    ledger(tmp_path, 500, 600, 7)
    work = jobs(tmp_path, Person(7))

    async def away():
        raise ConnectionError
    work.account.get_me = away
    await clones.fresh(work)
    assert not work.asked


async def test_a_run_by_the_wrong_account_is_refused(home):  # noqa: F811
    tg = Whole()
    book = clone.Ledger(home / f"clone-{HERE}-{THERE}.db")
    book.begin(HERE, THERE, 7)
    with pytest.raises(clone.Stop, match="which account"):
        await clones.sync(tg, home, HERE, THERE)
    assert book.owner is None and not tg.sent
    book.owner = 8
    with pytest.raises(clone.Stop, match="another account"):
        await clones.sync(tg, home, HERE, THERE, sole=True)
    assert not tg.sent


async def test_a_takeover_writes_the_owner_down_also_afterwards(home, old):  # noqa: F811
    tg, path = Whole(), home / f"clone-{HERE}-{THERE}.db"
    await adopt(tg, home, old)
    book = clone.Ledger(path)
    assert book.owner == 7
    with book.db:
        book.db.execute("DELETE FROM owner")
    assert "owner" in str(await adopt(tg, home, old))
    assert book.owner == 7 and book.pairs() == PAIRS
    with pytest.raises(clone.Stop, match="already"):
        await adopt(tg, home, old)


@pytest.fixture
def two(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATE", tmp_path)
    one, other = Fake(), Fake()
    other.alias = "work"
    other.get_me = lambda: asyncio.sleep(0, SimpleNamespace(id=8))
    app, mcp = server.Telex([one, other], "http://x"), MCPServer("x")
    server.register(mcp, app)
    ledger(tmp_path, 501, 601, 7), ledger(tmp_path, 500, 600, 8), ledger(tmp_path, 502, 602)

    async def ask(name, **args):
        found = await mcp.call_tool(name, args)
        return json.loads((found.content if hasattr(found, "content") else found[0])[0].text[8:-9])
    return SimpleNamespace(app=app, ask=ask)


async def test_the_status_shows_every_copy_with_its_account(two):
    rows = await two.ask("clone_status")
    assert {(r.get("account"), r["source"]) for r in rows} == {
        ("main", -1000000000501), ("work", -1000000000500), (None, -1000000000502)}
    assert "which account" in next(r for r in rows if not r.get("account"))["failed"]
    assert [r["source"] for r in await two.ask("clone_status", account="work")] == [-1000000000500]


async def test_every_account_starts_only_its_own_copies(two, monkeypatch):
    asked = []
    for alias, work in two.app.jobs.items():
        monkeypatch.setattr(work, "start", lambda *a, alias=alias: asyncio.sleep(0, asked.append((alias, *a)) or "started"))
    await two.ask("clone_run", source="-1000000000500", account="work")
    assert asked == [("work", 500, 600, None, None, False)]
    with pytest.raises(Exception, match="account work"):
        await two.ask("clone_run", source="-1000000000500")
    assert len(asked) == 1
