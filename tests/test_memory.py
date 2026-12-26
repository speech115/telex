import random
import shutil
import sqlite3
import time

import pytest

from telex import memory, tg, words

OLD, NOW = "2020-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"


def row(id, text="", chat=101, date=NOW, **more):
    return {"chat_id": chat, "id": id, "date": date, "from_id": 101, "text": text} | more


def news(log, since=0, **how):
    return [(r[4], tg.json.loads(r[6])["id"]) for r in log.news(since, 99, **how)]


@pytest.mark.parametrize("same", [
    "счет счета счету счетами", "казанский казанского казанском", "договор договора договорами", "оплатить оплатили оплатит",
    "встреча встречи встречу", "invoice invoices", "pay pays paying", "company companies", "running run", "things thing"])  # fmt: skip
def test_forms_of_a_word_have_one_root(same):
    assert len({words.root(w) for w in same.split()}) == 1


@pytest.mark.parametrize(("roots", "extra", "wildcard"), [(64, [], False), (65, [], True), (64, ["running"], True)])
def test_prefix_search_counts_words_with_a_shorter_root(roots, extra, wildcard):
    log = tg.Log(":memory:")
    texts = ["runner"] + [f"running{i}" for i in range(roots)] + extra
    log.add([row(i, text) for i, text in enumerate(texts + ["other"], 1)])
    assert ('"running"*' in log.forms("running")) == wildcard
    assert [m["text"] for m in log.search("running", None, 100)] == texts[::-1]


@pytest.mark.parametrize("word", ["", "я", "он", "мм", "1500", "http", "as", "glass", "ёж", "день", "вокзал", "business"])
def test_a_root_begins_its_word(word):
    assert word.startswith(words.root(word)) and (words.root(word) or not word)


@pytest.mark.parametrize(("query", "ids"), [
    ("счет", [3, 1]), ("счетами", [3, 1]), ("сч", [3, 1]), ("аренда", [1]), ("счет аренда", [1]), ("аренда OR row", [4, 1]),
    ("ro", [4]), ("договор | row", [4, 2]), ("счет аренда ИЛИ подписали договор", [2, 1]), ("zebra", []), ("OR", []), ("r", [])])  # fmt: skip
def test_words_are_found_by_form_beginning_and_choice(query, ids):
    log = tg.Log(":memory:")
    log.add([row(1, "Оплатил счета за аренду"), row(2, "Подпишем договором, подписали"), row(3, "СЧЁТ"), row(4, "the row is full")])
    assert [m["id"] for m in log.search(query, None, 9)] == ids


def test_a_beginning_that_many_words_have_is_still_found():
    log = tg.Log(":memory:")
    log.add([row(i, f"прим{chr(1072 + i % 32)}{chr(1072 + i // 32)}ж") for i in range(1, 200)])
    assert len(log.search("прим", None, 999)) == 199 and '"прим"*' in log.forms("прим")


def test_a_large_batch_keeps_the_latest_wording_and_excludes_service_messages():
    log = tg.Log(":memory:")
    log.add([row(1, "before"), row(2, "parcel", chat=tg.api.SERVICE_PEER), row(1, "parcel", edited=NOW),
             *(row(i, "parcel") for i in range(3, 1001))])
    assert not log.search("before", None, 1)
    assert [m["id"] for m in log.search("parcel", None, 1001)] == [*range(1000, 2, -1), 1]


def test_an_edit_leaves_no_old_word_behind():
    log = tg.Log(":memory:")
    log.add([row(1, "суббота")])
    log.add([row(1, "воскресенье", edited=NOW)])
    assert not log.search("суббота", None, 9) and log.search("воскресенье", None, 9) and not log.unfindable()


def test_each_message_is_told_once_as_it_is_now():
    log = tg.Log(":memory:")
    log.add([row(1, "a"), row(2, "b"), row(3, "c")], live=True)
    first = log.head()
    assert news(log) == [(101, 1), (101, 2), (101, 3)]
    log.add([row(1, "a", views=5, reactions={"👍": 1})])
    assert news(log, first) == []
    log.add([row(2, "b!", edited=NOW)])
    log.deleted([3], None)
    log.deleted([3], None)
    assert news(log, first) == [(101, 2), (101, 3)] and news(log) == [(101, 1), (101, 2), (101, 3)]


def test_the_past_wakes_nobody_until_it_changes():
    log = tg.Log(":memory:")
    log.add([row(1, "old", date=OLD), row(2, "voice", date=OLD, media="voice")])
    start = log.head()
    log.heard((101, 2), "what was said", "m")
    log.deleted([1], None, quiet=True)
    assert news(log) == [] and log.head() > start
    log.add([row(2, "voice, corrected", date=OLD, media="voice", edited=NOW)])
    log.add([row(7, "an old one, corrected now", date=OLD, edited=NOW)], live=True)
    assert news(log) == [(101, 2), (101, 7)]


def test_numbers_only_grow_whatever_happens_to_the_file_or_the_clock(tmp_path, monkeypatch):
    memory.Memory.clock = 0
    log = tg.Log(tmp_path / "a.db")
    log.add([row(1, "a")])
    log.db.close()
    shutil.copy(tmp_path / "a.db", tmp_path / "backup.db")
    log = tg.Log(tmp_path / "a.db")
    log.add([row(2, "b")])
    seen = log.head()
    other = tg.Log(":memory:")
    other.add([row(1, "x")])
    assert other.head() > seen
    seen = other.head()
    memory.Memory.clock = 0
    time.sleep(0.005)
    back = tg.Log(tmp_path / "backup.db")
    back.add([row(3, "c")])
    assert back.head() > seen
    seen = back.head()
    monkeypatch.setattr(memory, "now_ms", lambda: 5)
    back.add([row(4, "d")])
    assert back.head() == seen + 1


def test_a_log_of_an_earlier_version_is_taken_over(tmp_path):
    db = sqlite3.connect(tmp_path / "a.db")
    db.executescript("""CREATE TABLE messages(id INTEGER PRIMARY KEY, peer_id INTEGER, message_id INTEGER, date TEXT,
        from_id INTEGER, text TEXT, edited_at TEXT, deleted_at TEXT, payload TEXT, UNIQUE(peer_id, message_id));
        CREATE INDEX by_id ON messages(id, date, peer_id); CREATE VIRTUAL TABLE fts USING fts5(text)""")
    db.executemany("INSERT INTO messages(peer_id, message_id, date, text, payload) VALUES(101,?,?,'счета',?)",
                   [(i, NOW, f'{{"id": {i}, "text": "счета"}}') for i in range(1, 2500)])
    db.commit()
    for _ in range(2):
        log = tg.Log(tmp_path / "a.db")
        assert len(log.search("счет", None, 9999)) == 2499 and news(log) == [] and log.unfindable() == 0
        log.db.close()


def test_a_takeover_killed_at_any_moment_goes_on_at_the_next_start(tmp_path, monkeypatch):
    path, connect = tmp_path / "a.db", sqlite3.connect
    for left in range(1000):
        opened = []
        path.unlink(missing_ok=True)
        db = connect(path)
        db.executescript("""CREATE TABLE messages(id INTEGER PRIMARY KEY, peer_id INTEGER, message_id INTEGER, date TEXT,
            from_id INTEGER, text TEXT, edited_at TEXT, deleted_at TEXT, payload TEXT, UNIQUE(peer_id, message_id));
            CREATE VIRTUAL TABLE fts USING fts5(text);
            INSERT INTO messages(peer_id, message_id, date, text, payload) VALUES(101, 1, '2026-01-01', 'счета', '{"id": 1}')""")
        db.close()

        class Dying(sqlite3.Connection):
            def execute(self, *a, left=[left]):
                opened.append(self)
                left[0] -= 1
                if left[0] < 0:
                    raise KeyboardInterrupt
                return super().execute(*a)

        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", lambda path, uri: connect(path, uri=uri, factory=Dying))
            try:
                tg.Log(path).db.close()
                break
            except KeyboardInterrupt:
                opened[0].close()
        log = tg.Log(path)
        assert log.search("счет", None, 9) and not news(log) and not log.unfindable()
        log.db.close()
    assert 10 < left < 999


def test_what_an_older_version_wrote_after_a_way_back_is_seen(tmp_path):
    log = tg.Log(tmp_path / "a.db")
    log.add([row(1, "before"), row(2, "same")], live=True)
    copied = log.head()
    log.db.close()
    db = sqlite3.connect(tmp_path / "a.db")
    db.execute("CREATE VIRTUAL TABLE fts USING fts5(text)")
    db.execute("UPDATE messages SET text='after', payload='{\"id\": 1, \"text\": \"after\"}' WHERE message_id=1")
    db.commit()
    db.close()
    for _ in range(2):
        log = tg.Log(tmp_path / "a.db")
        assert log.search("after", None, 9) and not log.search("before", None, 9) and not log.unfindable()
        assert log.db.execute("SELECT count(*) FROM changes WHERE seq>?", (copied,)).fetchone() == (2,)
        log.db.close()


def test_another_program_follows_the_changes(tmp_path):
    log, rng = tg.Log(tmp_path / "a.db"), random.Random(1)
    reader, at, copy = sqlite3.connect(f"file:{tmp_path}/a.db?mode=ro", uri=True), 0, {}
    for _ in range(60):
        id = rng.randrange(1, 30)
        rng.choice([lambda: log.add([row(id, f"text {rng.random()}", edited=NOW, date=rng.choice([OLD, NOW]))]),
                    lambda: log.deleted([id], None)])()  # fmt: skip
        if rng.random() < 0.3:
            for seq, i, text, gone in reader.execute(
                "SELECT seq, message_id, text, deleted_at FROM changes WHERE seq>? ORDER BY seq LIMIT 500", (at,)):
                at, copy[i] = seq, (text, gone)
    copy |= {i: (t, g) for i, t, g in reader.execute("SELECT message_id, text, deleted_at FROM changes WHERE seq>?", (at,))}
    assert copy == {i: (t, g) for i, t, g in log.db.execute("SELECT message_id, text, deleted_at FROM messages")}
    log.add([row(1, "Login code: 5", chat=777000)])
    assert not reader.execute("SELECT 1 FROM changes WHERE peer_id=777000").fetchall()


@pytest.mark.parametrize("seed", range(60))
def test_a_range_never_says_more_than_was_read(seed):
    rng, log = random.Random(seed), tg.Log(":memory:")
    known, top, log.follow = set(), rng.choice([0, 40]), {5}
    with log.db:
        log.span(5, top + 1, top)
    for _ in range(80):
        what = rng.random()
        if what < 0.4:
            for id in range(top + 1, top + rng.randrange(2, 4)):
                known.add(id)
                top = id
            with log.db:
                log.grown(5, top)
        elif what < 0.5:
            top += rng.randrange(1, 9)
            with log.db:
                log.span(5, top + 1, top)
        elif hole := log.holes().get(5):
            low, high = max(hole[1] + 1, hole[0] - rng.randrange(1, 12)), hole[0] - 1
            known |= set(range(low, high + 1))
            log.page(5, [], low, high)
        low, above = log.holes().get(5, (1, 0))
        assert set(range(low, top + 1)) <= known and not known & set(range(above + 1, low))
    while hole := log.holes().get(5):
        asked = set(range(hole[1] + 1, hole[0]))
        assert asked and not known & asked  # nothing is read twice
        known |= asked
        log.page(5, [], min(asked), max(asked))
    assert known == set(range(1, top + 1))  # and no gap was passed over
