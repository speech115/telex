"""Name resolution in tools.chat_ref / match_dialogs."""

import asyncio
import time
import unittest

from telex_mcp import tools

DIALOGS = [
    {
        "id": -1001,
        "name": "Love. Death. Transformers.",
        "username": "lovedeathtransformers",
        "kind": "channel",
    },
    {"id": 2002, "name": "Мета Лаборатория", "username": None, "kind": "user"},
    {"id": 3003, "name": "Anna Smith", "username": "annas", "kind": "user"},
    {"id": 4004, "name": "Joanna", "username": None, "kind": "user"},
]


class ChatRef(unittest.TestCase):
    def setUp(self):
        tools._dialogs = (time.time(), DIALOGS)

    def resolve(self, chat):
        return asyncio.run(tools.chat_ref(chat))

    def test_me_and_self_mean_the_account(self):
        for chat in ("me", "Me", " self ", "Избранное"):
            self.assertEqual(self.resolve(chat), ("me", None))

    def test_short_word_does_not_match_inside_another_word(self):
        self.assertEqual([d["id"] for d in tools.match_dialogs("ann")], [3003])
        self.assertEqual([d["id"] for d in tools.match_dialogs("death")], [-1001])

    def test_word_start_beats_substring(self):
        self.assertEqual([d["id"] for d in tools.match_dialogs("anna")], [3003])

    def test_exact_name_wins(self):
        self.assertEqual([d["id"] for d in tools.match_dialogs("Joanna")], [4004])

    def test_substring_is_the_last_resort(self):
        self.assertEqual([d["id"] for d in tools.match_dialogs("oann")], [4004])


if __name__ == "__main__":
    unittest.main()
