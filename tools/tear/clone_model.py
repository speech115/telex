"""Tear model for `telex.clone` + `telex.quota` + `telex.proof`."""

from __future__ import annotations

import dataclasses
import shutil
import tempfile
from pathlib import Path
from typing import Any

from host import OpenCtx, TearModel, TestSpec, assert_that, choice, expect_eq
from telethon.tl import types as t
from test_clone import HERE, NOW, THERE, Lost, answer, photo, post
from test_quota import Clock, Counting

from telex import clone, proof


class CloneLedgerModel(TearModel):
    def open(self, ctx: OpenCtx) -> None:
        self.bug = ctx.bug
        self.tmp = Path(tempfile.mkdtemp(prefix="tear-telex-clone-"))
        self.db_path = self.tmp / "clone.db"
        self.quota_path = self.tmp / "quota.json"
        self.clock = Clock()
        self.next_src_id = 2
        self.next_group_id = 100
        self.edit_rev = 0
        self.syncs_ok = 0
        self.syncs_failed = 0
        self.synced_now = False

        source = {
            1: t.MessageService(
                id=1,
                peer_id=t.PeerChannel(HERE),
                date=NOW,
                action=t.MessageActionChannelCreate("src"),
            )
        }
        self.tg = Counting(source, self.clock, self.quota_path)
        self.tg.limit = 8
        self.ledger = clone.Ledger(self.db_path)
        self.ledger.begin(HERE, THERE, 1)
        self.alive_src: list[int] = []
        self.deleted_src: set[int] = set()
        self.fwd_src: set[int] = set()
        self.report = proof.Report(0)

    def _reopen_ledger(self) -> None:
        self.ledger.db.close()
        self.ledger = clone.Ledger(self.db_path)

    def _non_service_copies(self) -> list[Any]:
        return [
            m
            for _, m in sorted(self.tg.chats[THERE].items())
            if m is not None and not isinstance(m, t.MessageService)
        ]

    def choices(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if len(self.alive_src) < 10:
            out.append(choice({"op": "add_text"}, weight=4))
            out.append(choice({"op": "add_photo"}, weight=3))
            out.append(choice({"op": "add_album"}, weight=2))
            out.append(choice({"op": "add_fwd"}, weight=2))
            if self.alive_src:
                out.append(choice({"op": "add_reply", "target": self.alive_src[-1]}, weight=3))
                out.append(choice({"op": "add_reply", "target": self.alive_src[0]}, weight=2))
        editable = [i for i in self.alive_src if i not in self.fwd_src]
        if editable:
            out.append(choice({"op": "edit", "id": editable[0]}, weight=2))
            if len(editable) > 1:
                out.append(choice({"op": "edit", "id": editable[-1]}, weight=2))
        if self.alive_src:
            out.append(choice({"op": "delete_src", "id": self.alive_src[-1]}, weight=2))
            out.append(choice({"op": "pin_toggle", "id": self.alive_src[0]}, weight=1))
        out.append(choice({"op": "sync"}, weight=5))
        out.append(choice({"op": "sync_drop", "when": "before", "at": 1}, weight=2))
        out.append(choice({"op": "sync_drop", "when": "after", "at": 1}, weight=2))
        out.append(choice({"op": "sync_drop", "when": "after", "at": 2}, weight=2))
        out.append(choice({"op": "reopen"}, weight=1))
        out.append(choice({"op": "advance_hour"}, weight=1))
        return out

    def _op_add_text(self, _action: Any) -> dict[str, Any]:
        i = self.next_src_id
        self.next_src_id += 1
        self.tg.chats[HERE][i] = post(i, f"[src={i}] source-post-number-{i:04d}-body")
        self.alive_src.append(i)
        return {"added": i, "kind": "text"}

    def _op_add_photo(self, _action: Any) -> dict[str, Any]:
        i = self.next_src_id
        self.next_src_id += 1
        self.tg.chats[HERE][i] = post(i, f"[src={i}] source-photo-caption-{i:04d}", media=photo(i * 10))
        self.alive_src.append(i)
        return {"added": i, "kind": "photo"}

    def _op_add_album(self, _action: Any) -> dict[str, Any]:
        i1, i2 = self.next_src_id, self.next_src_id + 1
        self.next_src_id += 2
        gid = self.next_group_id
        self.next_group_id += 1
        self.tg.chats[HERE][i1] = post(i1, f"[src={i1}] source-album-caption-{i1:04d}", media=photo(i1 * 10), grouped_id=gid)
        self.tg.chats[HERE][i2] = post(i2, "", media=photo(i2 * 10), grouped_id=gid)
        self.alive_src.extend([i1, i2])
        return {"added": [i1, i2], "kind": "album"}

    def _op_add_fwd(self, _action: Any) -> dict[str, Any]:
        i = self.next_src_id
        self.next_src_id += 1
        header = t.MessageFwdHeader(date=NOW, from_name="someone")
        self.tg.chats[HERE][i] = post(i, f"[src={i}] forwarded-post-number-{i:04d}", fwd_from=header)
        self.alive_src.append(i)
        self.fwd_src.add(i)
        return {"added": i, "kind": "fwd"}

    def _op_add_reply(self, action: Any) -> dict[str, Any]:
        target = action["target"]
        i = self.next_src_id
        self.next_src_id += 1
        self.tg.chats[HERE][i] = post(i, f"[src={i}] reply-to-target-{target:04d}-body", reply_to=answer(target))
        self.alive_src.append(i)
        return {"added": i, "kind": "reply", "target": target}

    def _op_edit(self, action: Any) -> dict[str, Any]:
        i = action["id"]
        if i in self.tg.chats[HERE] and self.tg.chats[HERE][i] is not None:
            self.edit_rev += 1
            self.tg.chats[HERE][i].message = f"[src={i}] edited-post-number-{i:04d}-rev-{self.edit_rev:02d}"
            return {"edited": i, "rev": self.edit_rev}
        return {"edited": None}

    def _op_delete_src(self, action: Any) -> dict[str, Any]:
        i = action["id"]
        if i in self.alive_src:
            self.alive_src.remove(i)
            self.deleted_src.add(i)
            self.tg.chats[HERE].pop(i, None)
            return {"deleted": i}
        return {"deleted": None}

    def _op_pin_toggle(self, action: Any) -> dict[str, Any]:
        i = action["id"]
        m = self.tg.chats[HERE].get(i)
        if m is not None:
            m.pinned = not bool(m.pinned)
            return {"pinned": i, "val": m.pinned}
        return {"pinned": None}

    def _op_reopen(self, _action: Any) -> dict[str, Any]:
        self._reopen_ledger()
        return {"reopened": True}

    def _op_advance_hour(self, _action: Any) -> dict[str, Any]:
        self.clock.at += 3602
        return {"clock": self.clock.at}

    async def _run_sync(self, fail_map: dict[int, str], drop: bool) -> dict[str, Any]:
        self.tg.sent.clear()
        self.tg.fail = fail_map
        if self.bug == "forget-ledger-after-drop" and drop:
            with self.ledger.db:
                self.ledger.db.execute("DELETE FROM sent")
        try:
            report = await clone.run(self.tg, self.ledger)
        except Lost:
            if self.bug == "forget-ledger-after-drop":
                with self.ledger.db:
                    self.ledger.db.execute("DELETE FROM sent")
            self.tg.fail = {}
            self.syncs_failed += 1
            self.synced_now = False
            self._reopen_ledger()
            return {"sync": "lost"}
        self.tg.fail = {}
        self.syncs_ok += 1
        self.synced_now = True
        self.report = report
        return {"sync": "ok", "ok": report.ok, "different": list(report.different), "outcomes": dict(report.outcomes)}

    async def _op_sync(self, _action: Any) -> dict[str, Any]:
        return await self._run_sync({}, drop=False)

    async def _op_sync_drop(self, action: Any) -> dict[str, Any]:
        return await self._run_sync({action["at"]: action["when"]}, drop=True)

    async def act(self, action: Any) -> Any:
        op = action["op"]
        if op in ("add_text", "add_photo", "add_album", "add_fwd", "add_reply", "edit", "delete_src", "pin_toggle"):
            self.synced_now = False
        res = getattr(self, f"_op_{op}")(action)
        return await res if hasattr(res, "__await__") else res

    def check(self) -> None:
        pairs = self.ledger.pairs()
        copies = self._non_service_copies()
        copy_ids = {m.id for m in copies}

        assert_that(
            len(set(pairs.values())) == len(pairs),
            "ledger-copy-ids-unique",
            f"duplicate copy ids in ledger: {pairs}",
        )
        missing_in_copy = [cid for cid in pairs.values() if cid not in copy_ids]
        assert_that(
            not missing_in_copy,
            "ledger-points-to-existing-copy",
            f"ledger references nonexistent copy ids: {missing_in_copy}",
        )

        if self.synced_now and self.syncs_ok > 0:
            self._collect("clean-sync")
            if self.syncs_failed > 0:
                self._collect("recovered-after-drop")

            for sid in self.alive_src:
                assert_that(
                    sid in pairs,
                    "all-alive-posts-cloned",
                    f"source post {sid} missing from ledger after clean sync (pairs={pairs})",
                )
                src_m = self.tg.chats[HERE][sid]
                copy_m = self.tg.chats[THERE][pairs[sid]]
                expect_eq(
                    copy_m.message,
                    src_m.message,
                    "cloned-text-matches-source",
                    f"src {sid} text {src_m.message!r} != copy {pairs[sid]} text {copy_m.message!r}",
                )

            known_copy_ids = set(pairs.values()) | {
                r[0] for r in self.ledger.db.execute("SELECT copy FROM rest").fetchall()
            }
            extra_copies = [m for m in copies if m.id not in known_copy_ids]
            alive_copy_texts = {self.tg.chats[THERE][pairs[sid]].message for sid in self.alive_src if sid in pairs}
            dups = [  # without words it is the rest of an album, of a post that was deleted: counted below
                m.id
                for m in extra_copies
                if m.message and (m.message in alive_copy_texts or m.message.startswith(tuple(f"[src={i}] " for i in self.alive_src)))
            ]
            assert_that(
                not dups,
                "no-duplicate-messages-for-alive-posts",
                f"copy channel has duplicate messages {dups} for alive posts (pairs={pairs}, copy_ids={sorted(copy_ids)})",
            )
            assert_that(
                len(extra_copies) <= len(self.deleted_src),
                "no-unexplained-extra-copies",
                f"more extra copies ({[m.id for m in extra_copies]}) than deleted source posts ({sorted(self.deleted_src)})",
            )
            unexplained = set(self.report.strays) - {m.id for m in extra_copies}
            assert_that(
                dataclasses.replace(self.report, strays=sorted(unexplained)).ok,
                "proof-report-ok-after-clean-sync",
                f"clone.run returned ok=False after clean sync: {self.report.summary()}",
            )

    def state(self) -> dict[str, Any]:
        return {
            "alive_src": list(self.alive_src),
            "deleted_src": sorted(self.deleted_src),
            "pairs": self.ledger.pairs(),
            "copy_ids": [m.id for m in self._non_service_copies()],
            "syncs_ok": self.syncs_ok,
            "syncs_failed": self.syncs_failed,
        }

    def close(self) -> None:
        try:
            self.ledger.db.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)


SPECS = [
    TestSpec(
        id="clone-ledger-sync",
        description="Channel cloning ledger, edits, deletes, albums, drops, and quota recovery",
        factory=CloneLedgerModel,
        hosts=["telex_clone"],
        max_steps=15,
        bug="forget-ledger-after-drop",
    )
]
