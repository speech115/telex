"""CLI contract for `clone sync --resume-on-flood`: report/degradation aggregation,
exit code preservation, preflight flag refusal, and no-progress loop protection."""

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from telex import cli, config, dispatch, preflight, registry, session
from telex.cli import main
from telex.clone import state
from telex.errors import PolicyError
from tests.fakes.clone import (
    CloneReuploadClient,
    CloneSyncClient,
    legacy_group,
    message,
    seed_clone,
)


def _inline_url_keyboard() -> types.ReplyInlineMarkup:
    return types.ReplyInlineMarkup(
        rows=[
            types.KeyboardInlineButtonRow(
                buttons=[
                    types.KeyboardInlineButton(
                        text="Open",
                        type=types.InlineButtonTypeUrl(url="https://example.com"),
                    )
                ]
            )
        ]
    )


def _wire_resume(monkeypatch, client, *, advance_clock: bool = True):
    now = state._now()
    elapsed = [0]
    opened: list[bool] = []
    waits: list[int] = []

    @asynccontextmanager
    async def connect(*args, **kwargs):
        opened.append(True)
        try:
            yield client
        finally:
            opened.pop()

    async def pause(seconds: int) -> None:
        assert not opened
        assert len(waits) < 5, "tight loop without progress"
        waits.append(seconds)
        if advance_clock:
            elapsed[0] += seconds
            monkeypatch.setattr(
                state, "_now", lambda: now + timedelta(seconds=elapsed[0])
            )

    monkeypatch.setattr(state, "_now", lambda: now + timedelta(seconds=elapsed[0]))
    monkeypatch.setattr(session, "client", connect)
    monkeypatch.setattr(dispatch, "_pause", pause, raising=False)
    return now, waits


def test_resume_on_flood_aggregates_degradations_counters_and_exits_2(
    config_env, monkeypatch, capsys
):
    """Degradations and counters before FloodWait survive resume and keep exit 2."""
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)

    external_reply = types.MessageReplyHeader(
        reply_to_msg_id=1, reply_to_peer_id=types.PeerChat(456)
    )
    view_once = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7), ttl_seconds=5)
    messages = [
        message(2, message="quoted", reply_to=external_reply),
        message(3, message="buttons", reply_markup=_inline_url_keyboard()),
        message(4, message="secret", media=view_once),
        message(5, action=types.MessageActionChatEditTitle(title="Renamed")),
        message(6, message="before flood"),
        message(7, message="after flood"),
    ]

    class FloodOnSeventhClient(CloneReuploadClient):
        def __init__(self):
            super().__init__(messages, protected=True)
            self.destination_last_id = 1001
            self.flooded_once = False

        async def __call__(self, request):
            if (
                isinstance(request, functions.messages.SendMessageRequest)
                and "after flood" in (request.message or "")
                and not self.flooded_once
            ):
                self.flooded_once = True
                raise telethon_errors.FloodWaitError(request=request, capture=61)
            return await super().__call__(request)

    client = FloodOnSeventhClient()
    _, waits = _wire_resume(monkeypatch, client)

    code = main(["clone", "sync", "@source", "--resume-on-flood", "--json"])
    assert code == 2

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert waits == [62]
    assert sync["copied"] == 4
    assert sync["reuploaded"] == 4
    assert sync["skipped_service"] == 1
    assert sync["skipped_unsupported"] == [{"id": 4, "kind": "MessageMediaPhotoTTL"}]
    assert sync["quote_flattened"] == [{"id": 2, "peer": 456, "reason": "unreachable"}]
    assert sync["markup_dropped"] == [
        {
            "id": 3,
            "buttons": [
                {
                    "type": "KeyboardButtonUrl",
                    "text": "Open",
                    "url": "https://example.com",
                }
            ],
        }
    ]
    assert sync["cursor"] == 7
    assert sync["up_to_date"] is False


def test_resume_on_flood_merges_two_partial_failures_across_pause(
    config_env, monkeypatch, capsys
):
    """Both pre-flood and post-flood quote fallbacks are merged in the report."""
    clone_state = seed_clone(kind="basic", title="Legacy group")
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)

    reply_a = types.MessageReplyHeader(
        reply_to_msg_id=1, reply_to_peer_id=types.PeerChat(456)
    )
    reply_b = types.MessageReplyHeader(
        reply_to_msg_id=2, reply_to_peer_id=types.PeerChat(789)
    )

    class FloodBeforeSecondQuote(CloneReuploadClient):
        def __init__(self):
            super().__init__(
                [
                    message(2, message="first", reply_to=reply_a),
                    message(3, message="second", reply_to=reply_b),
                ]
            )
            self.source = legacy_group()
            self.destination_last_id = 1001
            self.flooded_once = False

        async def __call__(self, request):
            if (
                isinstance(request, functions.messages.SendMessageRequest)
                and "second" in (request.message or "")
                and not self.flooded_once
            ):
                self.flooded_once = True
                raise telethon_errors.FloodWaitError(request=request, capture=30)
            return await super().__call__(request)

    client = FloodBeforeSecondQuote()
    _, waits = _wire_resume(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--resume-on-flood", "--json"]) == 2

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert waits == [31]
    assert sync["copied"] == 2
    assert sync["quote_flattened"] == [
        {"id": 2, "peer": 456, "reason": "unreachable"},
        {"id": 3, "peer": 789, "reason": "unreachable"},
    ]


def test_resume_on_flood_preserves_report_when_flood_hits_during_finish(
    config_env, monkeypatch, capsys
):
    """Flood during finish after copying all posts still preserves report and exit 2."""
    clone_state = seed_clone()
    clone_state.record_mapping(1, 1001)
    clone_state.cursor = 1
    state.save(clone_state)

    reply = types.MessageReplyHeader(
        reply_to_msg_id=1, reply_to_peer_id=types.PeerChat(456)
    )

    class FloodDuringFinish(CloneReuploadClient):
        def __init__(self):
            super().__init__(
                [message(2, message="quoted", reply_to=reply)], protected=True
            )
            self.destination_last_id = 1001
            self.flooded_once = False

        async def iter_messages(self, entity, **kwargs):
            if (
                isinstance(kwargs.get("filter"), types.InputMessagesFilterPinned)
                and not self.flooded_once
            ):
                self.flooded_once = True
                raise telethon_errors.FloodWaitError(request=None, capture=45)
            async for item in super().iter_messages(entity, **kwargs):
                yield item

    client = FloodDuringFinish()
    _, waits = _wire_resume(monkeypatch, client)

    assert (
        main(["clone", "sync", "@source", "--pins", "--resume-on-flood", "--json"]) == 2
    )

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert waits == [46]
    assert sync["copied"] == 1
    assert sync["quote_flattened"] == [{"id": 2, "peer": 456, "reason": "unreachable"}]
    assert sync["up_to_date"] is False


def test_resume_on_flood_preflight_rejects_all_and_limit(monkeypatch, capsys):
    """`--resume-on-flood` with `--all` or `--limit` fails in preflight."""

    def forbid(*args, **kwargs):
        raise AssertionError("must fail in preflight before config/session")

    monkeypatch.setattr(cli, "load_config", forbid)
    monkeypatch.setattr(config, "load_config", forbid)
    monkeypatch.setattr(session, "client", forbid)

    assert main(["clone", "sync", "--all", "--resume-on-flood", "--json"]) == 2
    err = json.loads(capsys.readouterr().err.splitlines()[-1])["error"]
    assert err["code"] == "BLOCKED"
    assert "--resume-on-flood requires one source without --limit" in err["message"]

    assert (
        main(
            ["clone", "sync", "@source", "--limit", "5", "--resume-on-flood", "--json"]
        )
        == 1
    )
    capsys.readouterr()

    parser = cli.build_parser()
    spec = registry.COMMANDS["clone sync"]
    namespace = SimpleNamespace(
        command="clone",
        clone_command="sync",
        source="@source",
        all=False,
        limit=5,
        resume_on_flood=True,
        readonly=False,
        max_runtime=None,
        timeout=None,
        session_role=None,
    )
    with pytest.raises(
        PolicyError, match="--resume-on-flood requires one source without --limit"
    ):
        preflight.prepare(parser, namespace, spec)


@pytest.mark.parametrize(
    "mode", ["remembered_stuck", "live_stuck", "progress_then_stuck"]
)
def test_resume_on_flood_stops_tight_loop_without_progress_while_honoring_wait(
    config_env, monkeypatch, capsys, mode
):
    """Honors one wait, then exits 5 if the resumed attempt makes no progress."""
    clone_state = seed_clone()
    if mode == "remembered_stuck":
        client = CloneSyncClient([message(2)])
        now, waits = _wire_resume(monkeypatch, client, advance_clock=False)
        clone_state.retry_not_before = (now + timedelta(seconds=61)).isoformat()
        state.save(clone_state)
    elif mode == "live_stuck":
        messages = [
            message(2, action=types.MessageActionChatEditTitle(title="s1")),
            message(3, action=types.MessageActionChatEditTitle(title="s2")),
            message(4, message="always floods"),
        ]

        class AlwaysFloods(CloneSyncClient):
            async def __call__(self, request):
                if isinstance(request, functions.messages.ForwardMessagesRequest):
                    raise telethon_errors.FloodWaitError(request=request, capture=61)
                return await super().__call__(request)

        client = AlwaysFloods(messages)
        _, waits = _wire_resume(monkeypatch, client)
    else:

        class FloodOnThirdForever(CloneSyncClient):
            async def __call__(self, request):
                if isinstance(
                    request, functions.messages.ForwardMessagesRequest
                ) and 3 in list(request.id):
                    raise telethon_errors.FloodWaitError(request=request, capture=61)
                return await super().__call__(request)

        client = FloodOnThirdForever([message(2, silent=True), message(3)])
        _, waits = _wire_resume(monkeypatch, client)

    code = main(["clone", "sync", "@source", "--resume-on-flood", "--json"])
    assert code == 5

    err = json.loads(capsys.readouterr().err.splitlines()[-1])["error"]
    assert err["code"] == "FLOOD_WAIT"
    assert err["retry_after"] == 61
    assert waits == [62]
    if mode == "progress_then_stuck":
        saved = state.load(clone_state.clone_id)
        assert saved is not None and saved.cursor == 2


def test_resume_on_flood_continues_across_multiple_floods_when_making_progress(
    config_env, monkeypatch, capsys
):
    """Multiple FloodWaits keep resuming while each resumed attempt makes progress."""
    seed_clone()
    flooded_ids: set[int] = set()

    class FloodOncePerMessage(CloneSyncClient):
        async def __call__(self, request):
            if isinstance(request, functions.messages.ForwardMessagesRequest):
                for target in (3, 4):
                    if target in list(request.id) and target not in flooded_ids:
                        flooded_ids.add(target)
                        raise telethon_errors.FloodWaitError(
                            request=request, capture=30
                        )
            return await super().__call__(request)

    client = FloodOncePerMessage(
        [message(2, silent=True), message(3), message(4, silent=True)]
    )
    _, waits = _wire_resume(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--resume-on-flood", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert waits == [31, 31]
    assert sync["copied"] == 3
    assert sync["forwarded"] == 3
    assert sync["cursor"] == 4


def test_finish_cap_is_resumable(config_env, monkeypatch, run_json):
    from telex import pace
    from telex.clone import sync

    seed_clone()
    _wire_resume(monkeypatch, CloneSyncClient([message(2)]))

    async def capped(run):
        raise pace.CapReached("cap during edit")

    monkeypatch.setattr(sync, "_apply_cdc_mutations", capped)
    data = run_json(["clone", "sync", "@source", "--max-runtime", "100", "--json"])
    assert data["remaining"] and data["stop_reason"] == "wall_clock_cap"


def test_progress_on_link_edits_resumes_twice(config_env, monkeypatch, run_json):
    seed_clone()
    pending = [
        message(i, message="t.me/source/2", entities=[types.MessageEntityUrl(0, 13)])
        for i in range(2, 5)
    ]

    class Client(CloneSyncClient):
        async def iter_messages(self, entity, **kwargs):
            if entity is self.destination and isinstance(
                kwargs.get("filter"), types.InputMessagesFilterUrl
            ):
                for row in list(pending):
                    yield row
                return
            async for row in super().iter_messages(entity, **kwargs):
                yield row

        async def __call__(self, req):
            if isinstance(req, functions.messages.EditMessageRequest):
                if self.pause:
                    self.pause = False
                    raise telethon_errors.FloodWaitError(req, capture=5)
                self.pause = True
                pending.pop(0)
                return
            return await super().__call__(req)

    client = Client([message(i) for i in range(2, 5)])
    client.pause = False
    client.source.username = "source"
    _, waits = _wire_resume(monkeypatch, client)
    run_json(
        ["clone", "sync", "@source", "--posts-first", "--resume-on-flood", "--json"]
    )
    assert waits == [6, 6] and not pending
