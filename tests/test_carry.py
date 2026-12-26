
from types import SimpleNamespace

import pytest
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t
from test_clone import ANEW, HERE, THERE, Telegram, odd, refusing, texts
from test_proof import NOW, post

from telex import carry, clone, instead

PIECE, LINK = carry.PIECE, "https://t.me/c/1"


class Store:

    def __init__(self, data: bytes):
        self.data, self.parts, self.read, self.saved, self.made = data, {}, [], [], []
        self.ends, self.breaks_at = 0, None
        self.message = post(5, "x", media=t.MessageMediaDocument(document=self.document(50, b"old")))

    def document(self, number, reference):
        name = t.DocumentAttributeFilename("a.bin")
        return t.Document(number, 1, reference, NOW, "a/b", len(self.data), 2, [name])

    async def get_messages(self, peer, ids):
        if peer == "copy":
            return [post(i, "", media=t.MessageMediaDocument(document=self.document(900, b"new"))) if i == 7 else None for i in ids]
        return [post(5, "x", media=t.MessageMediaDocument(document=self.document(50, b"fresh")))]

    async def iter(self, place, offset, stride, size):
        while offset < len(self.data):
            if self.ends and place.file_reference == b"old" and offset >= self.ends:
                raise errors.FileReferenceExpiredError(None)
            self.read.append(offset // size)
            yield self.data[offset : offset + size]
            offset += stride

    def iter_download(self, place, offset, stride, request_size, file_size, dc_id):
        return Closing(self.iter(place, offset, stride, request_size))

    async def __call__(self, r):
        if isinstance(r, f.messages.UploadMediaRequest):
            file = r.media.file
            if missing := set(range(file.parts)) - self.parts.keys():
                raise errors.FilePartMissingError(None, min(missing))
            whole = b"".join(self.parts[n] for n in range(file.parts))
            assert isinstance(file, t.InputFileBig) == (len(whole) > carry.BIG)
            self.made.append((whole, r.media))
            return t.MessageMediaDocument(document=self.document(900, b"new"))
        if len(self.saved) == self.breaks_at:
            raise ConnectionError
        assert isinstance(r, f.upload.SaveBigFilePartRequest) == (len(self.data) > carry.BIG)
        self.saved.append(r.file_part)
        self.parts[r.file_part] = r.bytes
        return True


class Closing:
    def __init__(self, gen):
        self.gen = gen

    def __aiter__(self):
        return self.gen

    async def close(self):
        await self.gen.aclose()


def carrier(store, book=None, **room):
    return carry.Carrier(store, book or clone.Ledger(":memory:"), "source", "copy", instead.Room(**room))


SMALL, LARGE = b"x" * (PIECE + 5), b"".join(bytes([n]) * PIECE for n in range(21)) + b"end"


@pytest.mark.parametrize("data", [SMALL, LARGE])
async def test_a_file_travels_whole_in_pieces_and_only_once(data):
    store = Store(data)
    one = carrier(store)
    first, again = [await one.message(store.message) for _ in range(2)]
    assert store.made[0][0] == data and len(store.made) == 1 and first.media.document.id == again.media.document.id == 900
    assert sorted(store.saved) == list(range(-(-len(data) // PIECE)))
    sent = store.made[0][1]
    assert sent.mime_type == "a/b" and sent.attributes[0].file_name == "a.bin" and sent.force_file


async def test_a_broken_upload_goes_on_where_it_stood():
    store, book = Store(LARGE), clone.Ledger(":memory:")
    store.breaks_at = 12
    with pytest.raises(ConnectionError):
        await carrier(store, book).message(store.message)
    store.breaks_at = None
    await carrier(store, book).message(store.message)
    assert store.made[0][0] == LARGE and len(store.saved) <= 22 + carry.LANES


async def test_pieces_that_telegram_threw_away_are_sent_again():
    store, book = Store(LARGE), clone.Ledger(":memory:")
    store.breaks_at = 12
    with pytest.raises(ConnectionError):
        await carrier(store, book).message(store.message)
    store.breaks_at = None
    store.parts.clear()
    await carrier(store, book).message(store.message)
    assert store.made[0][0] == LARGE


async def test_the_right_to_read_is_renewed_on_the_way():
    store = Store(LARGE)
    store.ends = 9 * PIECE
    await carrier(store).message(store.message)
    assert store.made[0][0] == LARGE and len(store.saved) == 22


async def test_a_file_that_is_too_large_for_this_account_is_refused_before_it_is_read():
    store = Store(LARGE)
    with pytest.raises(carry.Unfit):
        await carrier(store, parts=21).message(store.message)
    assert not store.read


def text(words):
    return t.TextWithEntities(words, [])


POLL = t.Poll(5, text("Who?"), [t.PollAnswer(text("a"), b"0"), t.PollAnswer(text("b"), b"1")], 0, quiz=True)
TOLD = [
    (t.MessageMediaDice(6, "🎲"), "бросок", "🎲 6"),
    (t.MessageMediaGame(t.Game(1, 1, "c", "Chess", "play", t.PhotoEmpty(0))), "игра", "Chess"),
    (t.MessageMediaInvoice("Book", "x", "RUB", 999, "x"), "счёт на оплату", "999 RUB"),
    (t.MessageMediaGiveaway([1], 5, NOW, months=3), "розыгрыш", "5 × Premium, 3 мес."),
    (t.MessageMediaStory(t.PeerChannel(1), 7), "история", ""),
    (t.MessageMediaPaidMedia(50, [t.MessageExtendedMediaPreview()]), "платный пост", "1 шт., 50 ⭐"),
    (t.MessageMediaPoll(POLL, t.PollResults()), "опрос", "Who?\n• a\n• b"),
    (t.MessageMediaToDo(t.TodoList(text("do"), [t.TodoItem(1, text("x"))])), "список дел", "☐ x"),
    (t.MessageMediaContact("+7", "Anna", "S", "", 0), "контакт", "Anna S\n+7"),
    (t.MessageMediaVenue(t.GeoPoint(2, 1, 0), "Cafe", "Street", "", "", ""), "место", "Cafe\nStreet"),
    (t.MessageMediaUnsupported(), "сообщение неизвестного вида", ""),
]


async def copied(source, copy=(), guarded=False, refused=()):
    tg = refusing(Telegram(source), refused, odd, ANEW)
    tg.guarded = guarded
    for words in copy:
        tg.put(post(0, words))
    book = clone.Ledger(":memory:")
    book.begin(HERE, THERE, 0 if copy else 1)
    return tg, book, await clone.run(tg, book)


@pytest.mark.parametrize(("media", "kind", "facts"), TOLD)
async def test_words_in_place_of_a_post_carry_a_sign_a_link_and_the_authors_own_words(media, kind, facts):
    source = {2: post(2, "жирно", media=media, entities=[t.MessageEntityBold(0, 5)]), 3: post(3, "after")}
    tg, _, report = await copied(source, refused={2})
    found, after = [m for m in tg.chats[THERE].values() if isinstance(m, t.Message)]
    head, _, rest = found.message.partition("\n")
    assert head == f"[Telex] {kind}, оригинал: {LINK}/2" and facts in rest and rest.endswith("жирно")
    raw, bold = found.message.encode("utf-16-le"), next(e for e in found.entities if isinstance(e, t.MessageEntityBold))
    assert raw[bold.offset * 2 : (bold.offset + bold.length) * 2].decode("utf-16-le") == "жирно"
    assert after.message == "after" and report.ok and report.summary()["told_in_words"] == [2]


@pytest.mark.parametrize("marks", [0, 250])
async def test_a_long_text_is_cut_and_no_letter_or_style_is_lost(marks):
    words = "\n\n".join(f"👍 {n} " + "слово " * (n % 40) + "конец." for n in range(130))
    styles = [t.MessageEntityBold(n * 30, 10) for n in range(marks)] or [t.MessageEntityItalic(1000, 9000)]
    tg, book, report = await copied({2: post(2, words, entities=styles)}, guarded=True)
    parts = [m for m in tg.chats[THERE].values() if isinstance(m, t.Message)]
    assert report.ok and len(parts) > 1 and all(len(m.message) <= 4096 and len(m.entities or []) <= 100 for m in parts)
    assert "".join("".join(m.message.split()) for m in parts) == "".join(words.split())
    assert sum(e.length for m in parts for e in m.entities or []) >= sum(e.length for e in styles) - 2 * len(parts)
    parts[1].message = parts[1].message[:-1] + "!"
    assert not (await clone.prove(tg, book)).ok


def rows(words):
    return {n: post(n, w) for n, w in enumerate(words, 2)}


@pytest.mark.parametrize(
    ("source", "copy", "after"),
    [
        ("a b c", "a b c", "a b c"),
        ("a b c", "a note b", "a note b c"),
        ("a b c d", "a b d", "a b d"),
        ("ok ok ok", "ok ok", "ok ok ok"),
    ],
)
async def test_a_copy_without_a_record_goes_on_where_it_stands(source, copy, after):
    source, copy, after = ([f"{w}, и ещё много слов об этом" for w in x.split()] for x in (source, copy, after))
    tg, _, _ = await copied(rows(source), copy=copy)
    assert texts(tg) == after


async def test_one_chance_likeness_does_not_make_the_posts_before_it_look_removed():
    tg, _, _ = await copied(rows("a b c d e".split()), copy=["note", "e"])
    assert {"a", "b", "c", "d", "e"} <= set(texts(tg))


@pytest.mark.parametrize(
    ("edit_date", "copy"),
    [(NOW, ["the quick brown fox jumped", "the quick brown fox jump"]), (NOW, ["the quick brown fox jumped"]), (None, ["the quick brown fox jumped"])],
)
async def test_what_may_be_a_note_is_not_written_over(edit_date, copy):
    tg, _, _ = await copied({2: post(2, "the quick brown fox jumps", edit_date=edit_date)}, copy=copy)
    assert texts(tg) == [*copy, "the quick brown fox jumps"]


async def test_a_large_copy_without_a_record_is_matched_whole():
    words = [f"word {n}" if n % 3 else "ok" for n in range(1500)]
    there = [w for n, w in enumerate(words) if n % 50 != 1] + ["note"]
    tg, book, report = await copied(rows([*words, "new"]), copy=there)
    assert texts(tg) == [*there, "new"] and len(report.notes) == 1
    assert all(tg.chats[THERE][d].message == tg.chats[HERE][s].message for s, d in book.pairs().items())


async def test_the_limits_are_asked_of_telegram():
    class Client:
        async def get_me(self):
            return SimpleNamespace(premium=True)

        async def __call__(self, r):
            pairs = [t.JsonObjectValue("message_length_limit_premium", t.JsonNumber(8192.0)),
                     t.JsonObjectValue("caption_length_limit_premium", t.JsonNumber(4096.0))]  # fmt: skip
            return t.help.AppConfig(0, t.JsonObject(pairs))

    assert await instead.room(Client()) == instead.Room(8192, 4096, 4000, True)
