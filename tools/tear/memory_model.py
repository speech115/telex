"""Tear model for `telex.memory` + `telex.tg.Log` (spans, holes, FTS5, tombstones, 777000 isolation)."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from host import OpenCtx, TearModel, TestSpec, assert_that, choice, expect_eq

from telex import memory, tg

NOW = "2099-01-01T00:00:00+00:00"
OLD = "2020-01-01T00:00:00+00:00"
CHATS = [101, 102]
WORDS = ["счета", "договор", "оплата", "документ", "отчет", "invoice", "contract", "receipt"]


class MemorySpansFtsModel(TearModel):
    def open(self, ctx: OpenCtx) -> None:
        self.bug = ctx.bug
        self.tmp = Path(tempfile.mkdtemp(prefix="tear-telex-memory-"))
        self.db_path = self.tmp / "mem.db"
        self.orig_clock = memory.Memory.clock
        memory.Memory.clock = 0
        self.log = tg.Log(self.db_path)
        self.word_seq = 0
        self.max_head = 0
        self.live_words: dict[tuple[int, int], str] = {}
        self.replaced_words: set[str] = set()
        self.pre_deleted: set[tuple[int, int]] = set()
        self.deleted_keys: set[tuple[int, int]] = set()
        self.active_ids: dict[int, list[int]] = {c: [] for c in CHATS}
        self.next_live_id: dict[int, int] = {101: 20, 102: 20}
        self.followed: set[int] = set()
        self.secret_word: str | None = None

    def _next_unique_word(self, prefix: str = "tok") -> str:
        self.word_seq += 1
        base = WORDS[self.word_seq % len(WORDS)]
        return f"{base}{prefix}{self.word_seq:05d}"

    def choices(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for c in CHATS:
            out.append(choice({"op": "live_add", "chat": c}, weight=4))
            out.append(choice({"op": "page", "chat": c, "low": 1, "high": 5}, weight=2))
            out.append(choice({"op": "page", "chat": c, "low": 6, "high": 10}, weight=2))
            out.append(choice({"op": "page", "chat": c, "low": 4, "high": 8}, weight=2))
            out.append(choice({"op": "page", "chat": c, "low": 12, "high": 15}, weight=2))
            out.append(choice({"op": "follow_start", "chat": c}, weight=1))
            out.append(choice({"op": "pre_delete", "chat": c, "mid": 7}, weight=2))
            out.append(choice({"op": "invalidate", "chat": c}, weight=1))
            if self.active_ids[c]:
                mid = self.active_ids[c][-1]
                out.append(choice({"op": "edit", "chat": c, "mid": mid}, weight=3))
                out.append(choice({"op": "heard", "chat": c, "mid": mid}, weight=2))
                out.append(choice({"op": "pictured", "chat": c, "mid": mid}, weight=2))
                out.append(choice({"op": "delete_existing", "chat": c, "mid": mid}, weight=2))
        out.append(choice({"op": "add_service_777000"}, weight=2))
        out.append(choice({"op": "reopen"}, weight=2))
        return out

    def _op_follow_start(self, action: Any) -> dict[str, Any]:
        c = action["chat"]
        self.log.follow.add(c)
        self.followed.add(c)
        with self.log.db:
            self.log.news_begin_after(c, self.next_live_id[c] - 1)
        return {"follow": c}

    def _op_live_add(self, action: Any) -> dict[str, Any]:
        c = action["chat"]
        mid = self.next_live_id[c]
        self.next_live_id[c] += 1
        w = self._next_unique_word("live")
        row = {"chat_id": c, "id": mid, "date": NOW, "from_id": c, "text": w, "media": "photo"}
        self.log.add([row], live=True)
        with self.log.db:
            self.log.grown(c, mid)
        self.live_words[(c, mid)] = w
        self.active_ids[c].append(mid)
        return {"chat": c, "mid": mid, "word": w}

    def _op_page(self, action: Any) -> dict[str, Any]:
        c, low, high = action["chat"], action["low"], action["high"]
        rows = []
        for mid in range(low, high + 1):
            if (c, mid) not in self.live_words:
                w = self._next_unique_word("hist")
                rows.append({"chat_id": c, "id": mid, "date": OLD, "from_id": c, "text": w})
                self.live_words[(c, mid)] = w
                self.active_ids[c].append(mid)
        self.log.page(c, rows, low, high)
        return {"chat": c, "span": [low, high], "inserted": len(rows)}

    def _op_edit(self, action: Any) -> dict[str, Any]:
        c, mid = action["chat"], action["mid"]
        old_w = self.live_words.get((c, mid))
        new_w = self._next_unique_word("edit")
        if self.bug == "skip-fts-reindex":
            with self.log.db:
                self.log.db.execute(
                    "UPDATE messages SET text=?, edited_at=? WHERE peer_id=? AND message_id=?",
                    (new_w, NOW, c, mid),
                )
        else:
            self.log.add(
                [{"chat_id": c, "id": mid, "date": NOW, "from_id": c, "text": new_w, "edited": NOW}],
                live=True,
            )
        if old_w:
            self.replaced_words.add(old_w)
        self.live_words[(c, mid)] = new_w
        return {"edited": [c, mid], "new": new_w}

    def _op_heard(self, action: Any) -> dict[str, Any]:
        c, mid = action["chat"], action["mid"]
        w = self._next_unique_word("voice")
        self.log.heard((c, mid), w, "gigaam")
        return {"heard": [c, mid], "word": w}

    def _op_pictured(self, action: Any) -> dict[str, Any]:
        c, mid = action["chat"], action["mid"]
        row = self.log.db.execute(
            "SELECT edited_at FROM messages WHERE peer_id=? AND message_id=?", (c, mid)
        ).fetchone()
        if row is not None:
            w = self._next_unique_word("ocr")
            self.log.pictured((c, mid, row[0]), f"hash-{c}-{mid}-{self.word_seq}", (w, "ocr"))
            return {"pictured": [c, mid], "word": w}
        return {"pictured": None}

    def _op_pre_delete(self, action: Any) -> dict[str, Any]:
        c, mid = action["chat"], action["mid"]
        if (c, mid) not in self.live_words:
            self.pre_deleted.add((c, mid))
        self.deleted_keys.add((c, mid))
        self.log.deleted([mid], c)
        return {"pre_deleted": [c, mid]}

    def _op_delete_existing(self, action: Any) -> dict[str, Any]:
        c, mid = action["chat"], action["mid"]
        self.deleted_keys.add((c, mid))
        self.log.deleted([mid], c)
        return {"deleted": [c, mid]}

    def _op_add_service_777000(self, _action: Any) -> dict[str, Any]:
        w = self._next_unique_word("code777")
        self.log.add([{"chat_id": 777000, "id": self.word_seq, "date": NOW, "from_id": 777000, "text": w}], live=True)
        self.secret_word = w
        return {"service_word": w}

    def _op_invalidate(self, action: Any) -> dict[str, Any]:
        c = action["chat"]
        self.log.invalidate(c)
        self.followed.discard(c)
        return {"invalidated": c}

    def _op_reopen(self, _action: Any) -> dict[str, Any]:
        self.log.db.close()
        self.log = tg.Log(self.db_path)
        return {"reopened": True}

    def act(self, action: Any) -> Any:
        return getattr(self, f"_op_{action['op']}")(action)

    def check(self) -> None:
        head = self.log.head()
        assert_that(head >= self.max_head, "seq-monotonic", f"head moved backwards: {head} < {self.max_head}")
        self.max_head = head

        for c in CHATS:
            spans = self.log.db.execute(
                "SELECT low, high FROM spans WHERE peer_id=? ORDER BY low", (c,)
            ).fetchall()
            for idx, (low, high) in enumerate(spans):
                assert_that(
                    low <= high + 1,
                    "span-bounds-valid",
                    f"invalid span {(low, high)} for chat {c} (all={spans})",
                )
                if idx > 0:
                    prev_low, prev_high = spans[idx - 1]
                    assert_that(
                        prev_high + 1 < low,
                        "spans-disjoint-and-merged",
                        f"overlapping or unmerged adjacent spans {(prev_low, prev_high)} and {(low, high)} in chat {c}",
                    )
            if len(spans) >= 2:
                self._collect("multi-span-with-hole")

        unfindable = self.log.unfindable()
        expect_eq(unfindable, 0, "fts-zero-unfindable", f"word_index missed {unfindable} messages")

        for old_w in list(self.replaced_words)[-4:]:
            hits = self.log.search(old_w, None, 5)
            assert_that(not hits, "fts-no-stale-edited-word", f"stale word {old_w!r} still found after edit: {hits}")

        for c, mid in self.pre_deleted:
            if (c, mid) in self.live_words:
                self._collect("tombstone-caught-late-insert")
                assert_that(
                    self.log.was_deleted(c, mid),
                    "gone-before-it-came-trigger",
                    f"message {(c, mid)} was deleted before insert, but deleted_at is NULL after insert!",
                )

        leaked_view = self.log.db.execute("SELECT count(*) FROM changes WHERE peer_id=777000").fetchone()[0]
        expect_eq(leaked_view, 0, "no-777000-in-changes-view")
        if self.secret_word is not None:
            self._collect("checked-777000-isolation")
            assert_that(
                not self.log.search(self.secret_word, None, 5),
                "no-777000-in-search",
                f"777000 secret word {self.secret_word!r} leaked into search!",
            )
            assert_that(
                all(r[4] != 777000 for r in self.log.news(0, 100)),
                "no-777000-in-news",
                "777000 message leaked into log.news()!",
            )

    def state(self) -> dict[str, Any]:
        return {
            "head": self.max_head,
            "spans_101": self.log.db.execute("SELECT low, high FROM spans WHERE peer_id=101 ORDER BY low").fetchall(),
            "msgs": len(self.live_words),
            "deleted": len(self.deleted_keys),
        }

    def close(self) -> None:
        memory.Memory.clock = self.orig_clock
        try:
            self.log.db.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)


SPECS = [
    TestSpec(
        id="memory-spans-fts",
        description="SQLite spans/holes merging, FTS5 sync on edits/OCR/voice, gone_before_it_came trigger, 777000 isolation",
        factory=MemorySpansFtsModel,
        hosts=["telex_memory"],
        max_steps=16,
        bug="skip-fts-reindex",
    )
]
