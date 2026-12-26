"""What a copy must never do: write to a strange chat, touch the owner's words, call itself whole when it is not."""

import sqlite3

import pytest
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t
from test_clone import (  # noqa: F401
    ABOVE,  # fmt: skip
    COPIED_GROUP,
    GROUP,
    HERE,
    NOW,
    THERE,
    Group,
    Lost,
    Remembering,
    Telegram,
    answer,
    ledger,
    photo,
    post,
    texts,
)
from test_clone_owners import two  # noqa: F401
from test_clones import Whole, home  # noqa: F401

from telex import clone, clones

LONG = "Бюджет на июнь одобрен, смета лежит у Анны"
SECRET = {n: post(n, f"Только для своих: пункт {n}") for n in range(4, 10)}


def world(source, copy=(), kind=Telegram):
    tg = kind(source)
    for x in copy:
        tg.put(post(0, x) if isinstance(x, str) else post(0, media=x))
    return tg


def fresh(name=":memory:"):
    book = clone.Ledger(name)
    book.begin(HERE, THERE, 0)
    return book


@pytest.mark.parametrize(("source", "copy"), [
    ({2: post(2, LONG, edit_date=NOW)}, ["купить молока"]),
    ({2: post(2, "OK"), **SECRET}, ["OK"]),
    ({2: post(2, LONG), **SECRET}, [LONG]),
    ({1: post(1, "OK"), 2: post(2, "да"), 3: post(3, "нет"), **SECRET}, ["OK", "да", "нет"]),
])  # fmt: skip
async def test_a_strange_chat_gets_nothing_at_all(home, source, copy):  # noqa: F811
    tg = Whole()
    tg.chats[HERE], tg.chats[THERE] = source, {}
    for n, x in enumerate(copy, 1):
        tg.chats[THERE][n] = post(n, x, peer=THERE)
    with pytest.raises(clone.Stop, match="no record"):
        await clones.sync(tg, home, HERE, THERE)
    assert not tg.sent and texts(tg) == copy and not list(home.glob("clone-*.db"))


def split(end="OK"):
    return post(2, "слово " * 682 + ".\n\n" + end)


async def test_a_note_that_equals_the_end_of_a_post_is_never_deleted(ledger):  # noqa: F811
    tg = world({2: split()})
    tg.guarded, tg.fail = True, {1: "after"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    tg.put(post(0, "OK"))
    await clone.run(tg, ledger)
    tg.chats[HERE][2] = post(2, "коротко", edit_date=NOW)
    report = await clone.run(tg, ledger)
    assert "OK" in texts(tg) and not report.ok


async def test_what_another_machine_delivered_meanwhile_stays(ledger):  # noqa: F811
    other = clone.Ledger(":memory:")
    other.begin(HERE, THERE, 1)

    class Race(Remembering):
        async def get_messages(self, peer, limit=None, offset_id=0, min_id=0, ids=None):
            found = await super().get_messages(peer, limit, offset_id, min_id, ids)
            if min_id and not other.pairs():
                other.leave_out(1, "")
                other.arrived({2: self.put(post(0, LONG))}, {})
                self.known[clone.number(HERE, THERE, 2)] = other.pairs()[2]
            return found
    tg = world({2: post(2, LONG, edit_date=NOW)}, ["заметка"], Race)
    report = await clone.run(tg, ledger)
    assert report.ok and texts(tg) == ["заметка", LONG] and ledger.pairs() == other.pairs()


async def test_a_note_much_like_an_edited_post_is_not_rewritten():
    note = LONG.replace("июнь", "июль")
    tg = world({2: post(2, LONG, edit_date=NOW)}, [note])
    await clone.run(tg, fresh())
    assert texts(tg) == [note, LONG] and not tg.edits


async def test_a_picture_of_the_same_size_is_not_the_same_picture():
    tg = world({2: post(2, LONG), 3: None, 4: post(4, media=photo(41))}, [LONG, photo(999)])
    book = fresh()
    report = await clone.run(tg, book)
    assert not report.ok and report.strays == [3] and book.pairs() == {2: 2, 4: 4}
    tg.chats[HERE][4] = post(4, "подпись", media=photo(41), edit_date=NOW)
    assert (await clone.run(tg, book)).notes == [3] and tg.chats[THERE][3].media == photo(999)


@pytest.mark.parametrize("kind", [Telegram, Remembering])
async def test_nothing_is_sent_in_place_of_a_deleted_post(kind):
    tg = world({2: None, 3: post(3, LONG), 4: post(4, "ответ", reply_to=answer(2))}, [LONG], kind)
    report = await clone.run(tg, fresh())
    assert [r.message for r in tg.sent if hasattr(r, "message")] in ([], ["ответ"]) and texts(tg) == [LONG, "ответ"]
    assert "reply_to" in report.explained[4]


@pytest.mark.parametrize("cut", ["before the end is deleted", "by an earlier version"])
async def test_an_end_that_the_author_cut_off_does_not_stay_unsaid(ledger, cut):  # noqa: F811
    tg = world({2: split("Конец длинного поста, его потом убрали")})
    tg.guarded = True
    await clone.run(tg, ledger)
    first = min(ledger.pairs().values())
    tg.chats[HERE][2] = post(2, "коротко", edit_date=NOW)
    if cut.startswith("before"):
        class Cut(type(tg)):
            async def __call__(self, r):
                if isinstance(r, f.channels.DeleteMessagesRequest):
                    self.__class__ = Telegram
                    raise Lost
                return await super().__call__(r)
        tg.__class__ = Cut
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
    else:
        tg.chats[THERE][first].message = "коротко"
    assert not (await clone.prove(tg, ledger)).ok
    await clone.run(tg, ledger)
    assert (await clone.run(tg, ledger)).ok and texts(tg) == ["коротко"]


@pytest.mark.parametrize("end", ["OK", "Конец длинного поста, он стоит отдельно"])
async def test_the_end_of_a_post_is_not_sent_twice(ledger, end):  # noqa: F811
    tg = world({2: split(end), 3: post(3, LONG)})
    tg.guarded, tg.fail = True, {2: "after"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    report = await clone.run(tg, ledger)
    assert report.ok and texts(tg)[1:] == [end, LONG], report.different


@pytest.mark.parametrize("n", [0, 2, 3, 4])
async def test_an_album_whose_captions_go_on_below_it_is_read_back_whole(ledger, n):  # noqa: F811
    long = lambda i: f"{LONG}, лист {i} " + "слово " * 170 + f"и конец подписи к листу {i}"
    source = {2: post(2, LONG)} | {i: post(i, long(i), media=photo(i * 10), grouped_id=7, reply_to=answer(2)) for i in (3, 4)}
    tg = world(source)
    if n:
        tg.fail = {n: "after"}
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
    else:
        await clone.run(tg, ledger)
        ledger = fresh()
    report = await clone.run(tg, ledger)
    assert report.ok and len(texts(tg)) == 5 and not ledger.left_out(), (report.outcomes, report.different, texts(tg))


@pytest.mark.parametrize("record", ["kept", "lost"])
@pytest.mark.parametrize(("n", "most"), [(1, 1), (1, 2), (2, 1)])
async def test_an_album_sent_one_by_one_is_finished_after_a_break(ledger, monkeypatch, n, most, record):  # noqa: F811
    monkeypatch.setattr(clone, "WAYS", tuple(w for w in clone.WAYS if w != "carried"))

    class NoAlbums(Telegram):
        async def __call__(self, r):
            if len(getattr(r, "multi_media", ()) or (isinstance(r, f.messages.ForwardMessagesRequest) and r.id) or ()) > most:
                raise errors.BadRequestError(r, "MEDIA_ALBUM_ODD", 400)
            return await super().__call__(r)
    tg = world({i: post(i, f"{LONG}, лист {i}", media=photo(i * 10), grouped_id=7) for i in (2, 3, 4)}, kind=NoAlbums)
    tg.fail = {n: "after"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    report = await clone.run(tg, ledger if record == "kept" else fresh())
    assert report.ok and [x[-1] for x in texts(tg)] == ["2", "3", "4"], report.outcomes
    assert set(report.explained) == {2, 3, 4}


async def test_looking_at_the_copies_changes_no_record(two, tmp_path):  # noqa: F811
    path = tmp_path / "clone-500-600.db"
    db = sqlite3.connect(path)
    db.execute("INSERT INTO ledger(id, losses) VALUES(9, '{}')")
    db.commit()
    await two.ask("clone_status")
    assert db.execute("SELECT id FROM ledger").fetchall() == [(9,)]


@pytest.mark.parametrize("auto", [False, True])
async def test_the_copy_of_another_account_is_neither_run_nor_switched(two, tmp_path, auto):  # noqa: F811
    book, began = clone.Ledger(tmp_path / "clone-500-600.db"), []
    book.auto = not auto
    main = two.app.accounts[0]
    main._mb_entity_cache.extend([], [t.Channel(600, "Копия", t.ChatPhotoEmpty(), NOW, access_hash=1)])

    async def run(*a, **k):
        began.append(a)
    two.app.jobs["main"].run = run
    with pytest.raises(Exception, match="another account"):
        await two.ask("clone_run", source="-1000000000500", copy="-1000000000600", auto=auto, account="main")
    assert book.auto is not auto and not began


@pytest.mark.parametrize("end", [False, True])
@pytest.mark.parametrize("moment", range(1, 7))
async def test_a_break_while_the_copy_is_read_leaves_no_guess_without_its_mark(ledger, end, moment):  # noqa: F811
    tg = world({2: split() if end else post(2, "OK")}, () if end else ["OK"])
    if end:
        tg.guarded, tg.fail = True, {1: "after"}
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
        tg.put(post(0, "OK"))
    real, seen = ledger.db, []

    class Breaks:
        def __getattr__(self, name):
            return getattr(real, name)

        def __enter__(self):
            seen.append(1)
            if len(seen) == moment:
                raise Lost
            return real.__enter__()

        def __exit__(self, *a):
            return real.__exit__(*a)
    ledger.db = Breaks()
    try:
        await clone.run(tg, ledger)
    except Lost:
        pass
    ledger.db = real
    await clone.run(tg, ledger)
    tg.chats[HERE][2] = post(2, "коротко", edit_date=NOW)
    await clone.run(tg, ledger)
    assert "OK" in texts(tg)


@pytest.mark.parametrize("mine, theirs", [("OK", "OK"), (photo(31), photo(999))])
async def test_a_solid_neighbour_does_not_prove_a_guess(mine, theirs):
    after, book = "Второй длинный пост про отпуск и море", fresh()
    weak = lambda **more: post(3, mine, **more) if isinstance(mine, str) else post(3, media=mine, **more)
    tg = world({2: post(2, LONG), 3: weak(), 4: post(4, after)}, [LONG, theirs, after])
    await clone.run(tg, book)
    tg.chats[HERE][3] = post(3, "подпись автора", media=None if isinstance(mine, str) else mine, edit_date=NOW)
    await clone.run(tg, book)
    assert not tg.edits and "подпись автора" not in texts(tg)


async def test_an_album_with_one_proven_picture_is_proven_whole():
    parts = {i: post(i, words, media=photo(i * 10), grouped_id=7) for i, words in ((2, LONG), (3, ""))}
    tg, book = world(parts), fresh()
    for i, words in ((2, LONG), (3, "")):
        tg.put(post(0, words, media=photo(i * 100), grouped_id=57))
    await clone.run(tg, book)
    assert not any("guess" in lost for lost in book.losses().values()) and len(book.pairs()) == 2 and not tg.sent


async def test_a_guess_never_pins_the_owners_note():
    book = fresh()
    tg = world({2: post(2, LONG, pinned=True)})
    await clone.run(tg, book)
    assert tg.chats[THERE][book.pairs()[2]].pinned
    tg.chats[HERE][3] = post(3, "OK", pinned=True)
    tg.fail = {2: "before"}
    with pytest.raises(Lost):
        await clone.run(tg, book)
    note = tg.put(post(0, "OK"))
    report = await clone.run(tg, book)
    assert book.pairs()[3] == note and "guess" in book.losses()[3]
    assert not tg.chats[THERE][note].pinned
    assert not report.ok and report.different[3] == ["pinned"]


@pytest.mark.parametrize("how", [None, "before"])
@pytest.mark.parametrize("words, file, theirs", [("", 41, 999), ("OK", None, None)])
async def test_the_owners_message_is_taken_only_for_a_post_under_way(ledger, words, file, theirs, how):  # noqa: F811
    tg = world({2: post(2, LONG)})
    await clone.run(tg, ledger)
    tg.chats[HERE][3] = post(3, words, media=file and photo(file))
    if how:
        tg.fail = {2: how}
        with pytest.raises(Lost):
            await clone.run(tg, ledger)
    own, count = tg.put(post(0, words, media=theirs and photo(theirs))), len(tg.sent)
    await clone.run(tg, ledger)
    if how:
        assert ledger.pairs()[3] == own and "guess" in ledger.losses()[3]
    else:
        assert len(tg.sent) == count + 1 and ledger.pairs()[3] != own
    assert tg.chats[THERE][own].media == (theirs and photo(theirs))


@pytest.mark.parametrize("held, known", [(["Аня\nкласс"], True), (["Аня\nкласс", "мы тут о своём", "и ещё"], False)])
async def test_the_comments_of_a_copy_are_known_however_few(held, known):
    tg = Group()
    tg.chats[GROUP] = {i: m for i, m in tg.chats[GROUP].items() if i <= 2}
    del tg.chats[COPIED_GROUP][9]
    for words in held:
        tg.put(post(0, words, peer=COPIED_GROUP, reply_to=answer(10)))
    assert await clone.recognised(tg, GROUP, COPIED_GROUP, ABOVE) == known


@pytest.mark.parametrize("delivered", [True, False])
async def test_a_request_is_proven_whole_and_only_the_last_one_is_on_record(ledger, delivered):  # noqa: F811
    tg = world({2: post(2, "OK"), 3: post(3, LONG)})
    if delivered:
        tg.fail = {1: "after"}
    else:
        real = tg.deliver

        def deliver(r):
            if len(r.id) > 1:
                raise errors.BadRequestError(r, "MEDIA_INVALID", 400)
            return real(r)
        tg.chats[HERE] = {2: post(2, LONG), 3: post(3, "OK")}
        tg.deliver, tg.fail = deliver, {2: "after"}
    with pytest.raises(Lost):
        await clone.run(tg, ledger)
    if not delivered:
        own = tg.put(post(0, "OK"))
    await clone.run(tg, ledger)
    if delivered:
        assert ledger.pairs() == {2: 2, 3: 3} and not any("guess" in x for x in ledger.losses().values())
    else:
        assert ledger.pairs()[3] != own and texts(tg) == [LONG, "OK", "OK"]
