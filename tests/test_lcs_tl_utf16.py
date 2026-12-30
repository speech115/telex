"""Tests for Hyyrö bit-parallel LCS parity, zero-to_dict TL field walks, and BMP/SMP UTF-16 slicing."""

import random
from datetime import UTC, datetime, timedelta

from conftest import NOW
from telethon.tl import types as t

from telex import carry, instead, match, proof


def test_hyyro_lcs_parity_and_tl_fields_zero_to_dict():
    def ref_exact(i, n, j, m, fits):
        best = [[0] * (m - j + 1) for _ in range(n - i + 1)]
        for x in range(n - i - 1, -1, -1):
            for y in range(m - j - 1, -1, -1):
                best[x][y] = 1 + best[x + 1][y + 1] if fits(i + x, j + y) else max(best[x + 1][y], best[x][y + 1])
        found, x, y = [], 0, 0
        while x < n - i and y < m - j and best[x][y]:
            if fits(i + x, j + y):
                found.append((i + x, j + y))
                x, y = x + 1, y + 1
            elif best[x][y + 1] == best[x][y]:
                y += 1
            else:
                x += 1
        return found

    rng = random.Random(42)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    for trial in range(80):
        na, nb = rng.randint(0, 35), rng.randint(0, 35)
        alphabet = [f"k{k}" for k in range(rng.randint(2, 12))]
        a = [rng.choice(alphabet) for _ in range(na)]
        b = [rng.choice(alphabet) for _ in range(nb)]
        if trial % 2 == 0:
            da = sorted(t0 + timedelta(seconds=rng.randint(0, 20)) for _ in range(na))
            db = sorted(t0 + timedelta(seconds=rng.randint(0, 20)) for _ in range(nb))
        else:
            da = [t0 + timedelta(seconds=rng.randint(0, 20)) for _ in range(na)]
            db = [t0 + timedelta(seconds=rng.randint(0, 20)) for _ in range(nb)]
        fits = lambda x, y, a=a, b=b, da=da, db=db: a[x] == b[y] and db[y] >= da[x]
        got = match.exact(0, na, 0, nb, fits, a=a, b=b, da=da, db=db)
        exp = ref_exact(0, na, 0, nb, fits)
        assert len(got) == len(exp), f"trial {trial}: len {len(got)} != {len(exp)}"
        assert all(fits(x, y) for x, y in got)
        assert all(got[k][0] < got[k + 1][0] and got[k][1] < got[k + 1][1] for k in range(len(got) - 1))

    to_dict_calls = 0

    class TrackedMsg(t.Message):
        def to_dict(self):
            nonlocal to_dict_calls
            to_dict_calls += 1
            return super().to_dict()

    class TrackedPhoto(t.Photo):
        def to_dict(self):
            nonlocal to_dict_calls
            to_dict_calls += 1
            return super().to_dict()

    ph = TrackedPhoto(1, 2, b"ref", NOW, [t.PhotoSize("x", 10, 10, 100)], 2)
    m1 = TrackedMsg(id=1, peer_id=t.PeerChannel(10), date=NOW, message="hello", media=t.MessageMediaPhoto(photo=ph))
    m2 = TrackedMsg(id=2, peer_id=t.PeerChannel(20), date=NOW, message="hello", media=t.MessageMediaPhoto(photo=ph))
    assert proof.differences(m1, m2, {}, proof.Counter()) == []
    assert match.things(m1.media) == [ph]
    assert carry.swapped(m1.media, {1: ph}).photo is ph
    assert to_dict_calls == 0, f"Unexpected {to_dict_calls} to_dict() calls!"


def test_instead_utf16_wide_piece_and_cut_with_bmp_smp_and_surrogates():
    assert instead.wide("a\ud800b") == 3
    assert instead.wide("hello world") == 11
    emoji_text = "😀" * 50 + " " + "😀" * 50
    parts = instead.cut(emoji_text, None, 120, 120)
    assert all(len(txt) <= 120 for txt, _ in parts)
    assert "".join(txt for txt, _ in parts).replace(" ", "") == "😀" * 100


def test_a_text_of_emoji_that_telegram_takes_whole_is_not_cut():
    assert instead.cut("😀" * 4096, None, 4096, 4096) == [("😀" * 4096, None)]
    assert [len(x) for x, _ in instead.cut("😀" * 5000, None, 4096, 4096)] == [4096, 904]
