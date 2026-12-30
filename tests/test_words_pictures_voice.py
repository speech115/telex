"""Tests for words.py (ё vowel + string-method english stemmer), pictures.py (OMP env & off-loop sha256), and voice.py keepalive."""

import asyncio
import hashlib
import re

from telex import pictures, voice, words


def test_words_russian_yo_and_english_stemmer_parity():
    assert words.root("ёжики") != "ёжики"

    many = re.compile("(?<=[^sui])s$|(?<=i)es$")
    english_re = re.compile("(?:ied|ing|ed|er|est|ly|[eiy])$")

    def ref_english(word: str) -> str:
        one = many.sub("", word) if len(word) > 3 else word
        cut = english_re.sub("", one)
        if len(cut) < 3 or not re.search("[aeiouy]", cut):
            return one
        if len(one) - len(cut) > 1 and cut[-1] == cut[-2] and cut[-1] not in "aeiouls":
            return cut[:-1]
        return cut

    samples = [
        "cat", "cats", "bus", "status", "ies", "tries", "tried", "trying", "running",
        "stopped", "bigger", "biggest", "quickly", "happy", "happily", "making",
        "files", "class", "classes", "miss", "misses", "sky", "dry", "fly", "flies",
        "box", "boxes", "called", "calling", "pulling", "passing", "bosses", "a", "",
    ]
    for w in samples:
        assert words.english(w) == ref_english(w), f"mismatch on {w!r}"


async def test_pictures_recognise_sets_omp_env_and_sha256_matches(tmp_path, monkeypatch):
    sample = tmp_path / "img.jpg"
    sample.write_bytes(b"fake-image-bytes")
    assert pictures._sha256(sample) == hashlib.sha256(b"fake-image-bytes").hexdigest()

    seen_env = {}

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return b"hello ocr", b""

    async def fake_exec(*args, **kwargs):
        seen_env.update(kwargs.get("env") or {})
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    text, tool = await pictures.recognise(["ocr", "{file}"], sample)
    assert text == "hello ocr" and tool == "ocr"
    assert seen_env.get("OMP_THREAD_LIMIT") == "1"
    assert seen_env.get("OMP_WAIT_POLICY") == "passive"


async def test_voice_speech_server_sets_keepalive_expiry():
    client = voice.speech_server({"url": "http://127.0.0.1:8767/v1/audio/transcriptions"})
    try:
        assert client._transport._pool._keepalive_expiry >= 50.0
    finally:
        await client.aclose()
