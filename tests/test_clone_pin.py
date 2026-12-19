"""Pinned-message carry-over: pure decide + live sync_phase."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl import functions, types

from telex import pace, safety
from telex.clone import pin, state
from telex.errors import PolicyError
from tests.conftest import make_session_fake
from tests.fakes.clone import (
    CloneCommentsClient,
    CloneForumClient,
    CloneSyncClient,
    anchor,
    corrupt_slot,
    message,
    seed_clone,
    seed_comments_clone,
)


def _pin_state(**overrides) -> pin.PinState:
    values = {"pinned_dest_id": None, "pin_occupied": False}
    values.update(overrides)
    return pin.PinState(**values)


def test_decide_unmapped_when_source_pin_absent_from_id_map():
    decision = pin.decide(12, {1: 1}, _pin_state())
    assert decision.status == "unmapped"
    assert decision.destination_id is None


def test_decide_set_when_mapped_and_never_resolved():
    decision = pin.decide(12, {12: 9}, _pin_state())
    assert decision.status == "set"
    assert decision.destination_id == 9


def test_decide_occupied_when_destination_was_recorded_occupied():
    decision = pin.decide(12, {12: 9}, _pin_state(pin_occupied=True))
    assert decision.status == "occupied"
    assert decision.destination_id is None


def test_a_pin_both_set_and_occupied_fails_to_load():
    saved = state.CloneState.new(account_user_id=1, source_peer_id=2, source_title="S")
    corrupt_slot(saved, "UPDATE meta SET pinned_dest_id = 9, pin_occupied = 1")
    with pytest.raises(PolicyError):
        state.load(saved.clone_id)


def test_snapshot_from_state_without_live_check():
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="S"
    )
    assert pin.snapshot(clone_state) == {
        "source_id": None,
        "destination_id": None,
        "status": "unmapped",
    }
    clone_state.pinned_dest_id = 9
    assert pin.snapshot(clone_state) == {
        "source_id": None,
        "destination_id": 9,
        "status": "set",
    }
    clone_state.pinned_dest_id = None
    clone_state.pin_occupied = True
    assert pin.snapshot(clone_state) == {
        "source_id": None,
        "destination_id": None,
        "status": "occupied",
    }


class _SourceBranchClient:
    """Fakes just enough of TelegramClient to resolve raw request inputs.

    Mirrors ``telethon.client.users.UserMethods._call``, which always awaits
    ``request.resolve(self, utils)`` before sending. Real ``resolve()``
    implementations (generated on the ``functions`` classes) turn full
    entities into the exact Input* type Telegram expects, so replaying that
    step here is what makes the assertions below load-bearing rather than
    permissive.
    """

    def __init__(self, *, pinned_msg_id: int):
        self.pinned_msg_id = pinned_msg_id
        self.destination = types.Channel(
            id=999,
            title="Dest",
            photo=types.ChatPhotoEmpty(),
            date=None,
            access_hash=555,
            broadcast=True,
            creator=True,
        )
        self.requests: list[object] = []

    async def get_input_entity(self, entity):
        return telethon_utils.get_input_peer(entity)

    async def __call__(self, request):
        await request.resolve(self, telethon_utils)
        self.requests.append(request)
        if isinstance(request, functions.users.GetFullUserRequest):
            return SimpleNamespace(
                full_user=SimpleNamespace(pinned_msg_id=self.pinned_msg_id)
            )
        if isinstance(request, functions.messages.GetFullChatRequest):
            return SimpleNamespace(
                full_chat=SimpleNamespace(pinned_msg_id=self.pinned_msg_id)
            )
        if isinstance(request, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(full_chat=SimpleNamespace(pinned_msg_id=None))
        if isinstance(request, functions.messages.UpdatePinnedMessageRequest):
            return True
        raise AssertionError(f"unexpected request: {request!r}")


@pytest.mark.asyncio
async def test_sync_phase_user_source_uses_get_full_user(monkeypatch):
    """User sources must hit GetFullUserRequest with a resolved InputUser."""
    monkeypatch.setattr(safety, "append_audit", lambda *a, **k: None)
    source = types.User(id=123, access_hash=555, first_name="Alice")
    client = _SourceBranchClient(pinned_msg_id=44)
    clone_state = state.CloneState.new(
        account_user_id=42, source_peer_id=123, source_title="Alice"
    )
    clone_state.destination_peer_id = 999
    clone_state.record_mapping(44, 19)

    result = await pin.sync_phase(
        client,
        clone_state,
        source,
        client.destination,
        client,
        "main",
    )

    assert result == {"source_id": 44, "destination_id": 19, "status": "set"}
    assert clone_state.pinned_dest_id == 19
    full_user_requests = [
        req
        for req in client.requests
        if isinstance(req, functions.users.GetFullUserRequest)
    ]
    assert len(full_user_requests) == 1
    assert isinstance(full_user_requests[0].id, types.InputUser)
    assert full_user_requests[0].id.user_id == 123
    assert full_user_requests[0].id.access_hash == 555


@pytest.mark.asyncio
async def test_sync_phase_chat_source_uses_get_full_chat(monkeypatch):
    """Basic-group sources must hit GetFullChatRequest keyed by chat_id."""
    monkeypatch.setattr(safety, "append_audit", lambda *a, **k: None)
    source = types.Chat(
        id=456,
        title="Basic Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=None,
        version=1,
    )
    client = _SourceBranchClient(pinned_msg_id=77)
    clone_state = state.CloneState.new(
        account_user_id=42, source_peer_id=456, source_title="Basic Group"
    )
    clone_state.destination_peer_id = 999
    clone_state.record_mapping(77, 29)

    result = await pin.sync_phase(
        client,
        clone_state,
        source,
        client.destination,
        client,
        "main",
    )

    assert result == {"source_id": 77, "destination_id": 29, "status": "set"}
    assert clone_state.pinned_dest_id == 29
    full_chat_requests = [
        req
        for req in client.requests
        if isinstance(req, functions.messages.GetFullChatRequest)
    ]
    assert len(full_chat_requests) == 1
    assert full_chat_requests[0].chat_id == 456


class _PinClient:
    """Records GetFullChannel + UpdatePinnedMessage for boundary tests."""

    def __init__(
        self,
        *,
        source_pinned: int | None,
        dest_pinned: int | None = None,
        flood_on_pin: bool = False,
    ):
        self.source = SimpleNamespace(id=123, title="Source")
        self.destination = SimpleNamespace(id=999, title="Dest", creator=True)
        self.destination_input = types.InputPeerChannel(channel_id=999, access_hash=555)
        self.source_pinned = source_pinned
        self.dest_pinned = dest_pinned
        self.flood_on_pin = flood_on_pin
        self.requests: list[object] = []

    async def get_input_entity(self, entity):
        if entity is self.destination:
            return self.destination_input
        raise AssertionError(f"unexpected get_input_entity: {entity!r}")

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.channels.GetFullChannelRequest):
            channel = request.channel
            pinned = (
                self.source_pinned
                if getattr(channel, "id", None) == self.source.id
                else self.dest_pinned
            )
            return SimpleNamespace(full_chat=SimpleNamespace(pinned_msg_id=pinned))
        if isinstance(request, functions.messages.UpdatePinnedMessageRequest):
            if self.flood_on_pin:
                raise telethon_errors.FloodWaitError(request=request, capture=30)
            return True
        raise AssertionError(f"unexpected request: {request!r}")


def _ready_clone(*, mapped: bool = True) -> state.CloneState:
    clone_state = state.CloneState.new(
        account_user_id=42, source_peer_id=123, source_title="Source"
    )
    clone_state.destination_peer_id = 999
    if mapped:
        clone_state.record_mapping(12, 9)
    return clone_state


@pytest.mark.asyncio
async def test_sync_phase_occupied_when_destination_already_pins(monkeypatch):
    audits: list[tuple] = []
    monkeypatch.setattr(
        safety,
        "append_audit",
        lambda action, account, details: audits.append((action, account, details)),
    )
    client = _PinClient(source_pinned=12, dest_pinned=77)
    clone_state = _ready_clone()

    async def mutate(request):
        return await client(request)

    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        mutate,
        "main",
    )

    assert result == {"source_id": 12, "destination_id": None, "status": "occupied"}
    assert clone_state.pin_occupied is True
    assert clone_state.pinned_dest_id is None
    assert not any(
        isinstance(r, functions.messages.UpdatePinnedMessageRequest)
        for r in client.requests
    )
    assert audits == []


@pytest.mark.asyncio
async def test_sync_phase_recovers_own_pin_after_crash_before_save(monkeypatch):
    """A crash between the pin RPC and the state save must not latch occupied.

    The destination carries exactly the pin this run would set — the pin a
    crashed previous run placed. The phase adopts it: `pinned_dest_id` is
    repaired and saved, no pin mutation is issued, and no `clone-sync-pin`
    audit row is written (the CLI contract reserves "set" for a mutation this run
    performed, so the recovery reports "unchanged").
    """
    audits: list[tuple] = []
    monkeypatch.setattr(
        safety,
        "append_audit",
        lambda action, account, details: audits.append((action, account, details)),
    )
    client = _PinClient(source_pinned=12, dest_pinned=9)
    clone_state = _ready_clone()

    async def mutate(request):
        return await client(request)

    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        mutate,
        "main",
    )

    assert result == {"source_id": 12, "destination_id": 9, "status": "unchanged"}
    assert clone_state.pinned_dest_id == 9
    assert clone_state.pin_occupied is False
    reloaded = state.load(clone_state.clone_id)
    assert reloaded is not None
    assert reloaded.pinned_dest_id == 9
    assert reloaded.pin_occupied is False
    fulls = [
        r
        for r in client.requests
        if isinstance(r, functions.channels.GetFullChannelRequest)
    ]
    assert len(fulls) == 2
    assert not any(
        isinstance(r, functions.messages.UpdatePinnedMessageRequest)
        for r in client.requests
    )
    assert audits == []


@pytest.mark.asyncio
async def test_sync_phase_second_run_uses_state_only_zero_rpcs(monkeypatch):
    audits: list[tuple] = []
    monkeypatch.setattr(
        safety,
        "append_audit",
        lambda action, account, details: audits.append((action, account, details)),
    )
    client = _PinClient(source_pinned=99, dest_pinned=None)
    clone_state = _ready_clone()
    clone_state.record_mapping(99, 50)
    clone_state.pinned_dest_id = 9

    async def mutate(request):
        return await client(request)

    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        mutate,
        "main",
    )

    assert result == {"source_id": None, "destination_id": 9, "status": "unchanged"}
    assert client.requests == []
    assert audits == []


@pytest.mark.asyncio
async def test_sync_phase_unmapped_when_source_has_no_pin(monkeypatch):
    audits: list[tuple] = []
    monkeypatch.setattr(
        safety,
        "append_audit",
        lambda action, account, details: audits.append((action, account, details)),
    )
    client = _PinClient(source_pinned=None)
    clone_state = _ready_clone()

    async def mutate(request):
        return await client(request)

    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        mutate,
        "main",
    )

    assert result == {"source_id": None, "destination_id": None, "status": "unmapped"}
    assert clone_state.pinned_dest_id is None
    assert clone_state.pin_occupied is False
    assert len(client.requests) == 1
    assert isinstance(client.requests[0], functions.channels.GetFullChannelRequest)
    assert getattr(client.requests[0].channel, "id", None) == 123
    assert audits == []


@pytest.mark.asyncio
async def test_sync_phase_no_audit_on_unmapped_occupied_unchanged(monkeypatch):
    audits: list[tuple] = []
    monkeypatch.setattr(
        safety,
        "append_audit",
        lambda action, account, details: audits.append((action, account, details)),
    )

    async def mutate(request):
        return await client(request)

    for kwargs, setup in (
        ({"source_pinned": None}, lambda s: None),
        ({"source_pinned": 12, "dest_pinned": 1}, lambda s: None),
        ({"source_pinned": 12}, lambda s: setattr(s, "pinned_dest_id", 9)),
    ):
        client = _PinClient(**kwargs)
        clone_state = _ready_clone()
        setup(clone_state)
        await pin.sync_phase(
            client,
            clone_state,
            client.source,
            client.destination,
            mutate,
            "main",
        )
    assert audits == []


class _MultiPinClient(CloneSyncClient):
    """Stateful fake serving InputMessagesFilterPinned streams and pin writes."""

    def __init__(
        self,
        messages=(),
        *,
        source_pins=(),
        dest_pins=(),
        on_pin_read=None,
        on_pin_write=None,
    ):
        super().__init__(messages)
        self.source_pins = list(source_pins)
        self.dest_pins = list(dest_pins)
        self.pin_reads: list[tuple[object, float | None]] = []
        self.on_pin_read = on_pin_read
        self.on_pin_write = on_pin_write

    async def iter_messages(
        self, entity, *, min_id=0, reverse=False, wait_time=None, filter=None
    ):
        if isinstance(filter, types.InputMessagesFilterPinned):
            self.pin_reads.append((entity, wait_time))
            pool = self.source_pins if entity is self.source else self.dest_pins
            for msg_id in list(pool):
                if self.on_pin_read is not None:
                    self.on_pin_read(entity, msg_id)
                yield message(msg_id, chat=entity)
            return
        async for item in super().iter_messages(
            entity,
            min_id=min_id,
            reverse=reverse,
            wait_time=wait_time,
            filter=filter,
        ):
            yield item

    async def __call__(self, request):
        if isinstance(request, functions.messages.UpdatePinnedMessageRequest):
            if self.on_pin_write is not None:
                self.on_pin_write(request)
            self.requests.append(request)
            if request.id not in self.dest_pins:
                self.dest_pins.insert(0, request.id)
            return True
        return await super().__call__(request)


def _pin_requests(client) -> list[functions.messages.UpdatePinnedMessageRequest]:
    return [
        req
        for req in client.requests
        if isinstance(req, functions.messages.UpdatePinnedMessageRequest)
    ]


def _pin_audits() -> list[dict]:
    path = safety.audit_path()
    if not path.exists():
        return []
    return [
        row
        for row in (json.loads(line) for line in path.read_text().splitlines())
        if row["action"] == "clone-sync-pin"
    ]


def test_cli_multi_pin_preserves_manual_pins_and_is_idempotent(
    config_env, monkeypatch, run_json
):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    clone_state.pin_occupied = True
    state.save(clone_state)

    client = _MultiPinClient(
        [message(2), message(3), message(4)],
        source_pins=[99, 4, 3, 2],
        dest_pins=[777, 20],
    )
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    first = run_json(["clone", "sync", "@source", "--pins", "--json"])
    assert first["sync"]["pinned"] == {
        "source_id": 4,
        "destination_id": 22,
        "status": "set",
    }
    pins = _pin_requests(client)
    assert [req.id for req in pins] == [21, 22]
    assert all(req.silent is True and not req.unpin for req in pins)
    assert 777 in client.dest_pins
    assert client.pin_reads == [
        (client.source, pace.PAGE_WAIT_S),
        (client.destination, pace.PAGE_WAIT_S),
    ]
    saved = state.load(clone_state.clone_id)
    assert saved is not None
    assert saved.pinned_dest_id == 22
    assert saved.pin_occupied is False
    assert [row["destination_message_id"] for row in _pin_audits()] == [
        21,
        22,
    ]

    client.messages.append(message(5))
    second = run_json(["clone", "sync", "@source", "--pins", "--json"])
    assert second["sync"]["pinned"] == {
        "source_id": 4,
        "destination_id": 22,
        "status": "unchanged",
    }
    assert len(_pin_requests(client)) == 2
    assert len(_pin_audits()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_pins", "expected_source_id"),
    [([], None), ([99, 88], 99)],
)
async def test_all_pins_skips_destination_read_when_no_mapped_pins(
    source_pins, expected_source_id
):
    client = _MultiPinClient(source_pins=source_pins, dest_pins=[777])
    clone_state = _ready_clone()

    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )

    assert result == {
        "source_id": expected_source_id,
        "destination_id": None,
        "status": "unmapped",
    }
    assert client.pin_reads == [(client.source, pace.PAGE_WAIT_S)]
    assert _pin_requests(client) == []
    assert _pin_audits() == []


@pytest.mark.asyncio
async def test_all_pins_paginates_and_paces_many_writes(pace_clock):
    clone_state = _ready_clone(mapped=False)
    for idx in range(1, 121):
        clone_state.record_mapping(idx, 1000 + idx)
    client = _MultiPinClient(
        source_pins=list(range(120, 0, -1)),
        dest_pins=[5000, *range(1113, 1000, -1)],
    )

    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )

    assert result == {"source_id": 120, "destination_id": 1120, "status": "set"}
    assert [req.id for req in _pin_requests(client)] == list(range(1114, 1121))
    assert 5000 in client.dest_pins
    assert pace_clock.sleeps == [pace.SEND_INTERVAL_S, pace.SEND_INTERVAL_S]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flood_cls",
    [telethon_errors.FloodWaitError, telethon_errors.FloodPremiumWaitError],
)
async def test_all_pins_propagates_flood_and_resumes_idempotently(flood_cls):
    clone_state = _ready_clone(mapped=False)
    for src, dst in ((10, 100), (20, 200), (30, 300)):
        clone_state.record_mapping(src, dst)
    failed = {"once": False}

    def fail_second(request):
        if request.id == 200 and not failed["once"]:
            failed["once"] = True
            raise flood_cls(request=request, capture=30)

    client = _MultiPinClient(
        source_pins=[30, 20, 10],
        dest_pins=[999],
        on_pin_write=fail_second,
    )

    with pytest.raises(flood_cls):
        await pin.sync_phase(
            client,
            clone_state,
            client.source,
            client.destination,
            client,
            "main",
            all_pins=True,
        )

    assert [req.id for req in _pin_requests(client)] == [100]
    reloaded = state.load(clone_state.clone_id)
    assert reloaded is not None
    assert reloaded.pinned_dest_id == 100

    resumed = await pin.sync_phase(
        client,
        reloaded,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    assert resumed == {"source_id": 30, "destination_id": 300, "status": "set"}
    assert [req.id for req in _pin_requests(client)] == [100, 200, 300]
    assert 999 in client.dest_pins


@pytest.mark.asyncio
async def test_all_pins_respects_max_runtime_during_reads_and_writes(monkeypatch):
    clone_state = _ready_clone(mapped=False)
    for src, dst in ((10, 100), (20, 200), (30, 300)):
        clone_state.record_mapping(src, dst)
    budget = {"left": 10.0}
    monkeypatch.setattr(pace, "remaining", lambda: budget["left"])

    def exhaust_on_dest(entity, _msg_id):
        if entity is client.destination:
            budget["left"] = 0.0

    client = _MultiPinClient(
        source_pins=[30, 20, 10],
        dest_pins=[999],
        on_pin_read=exhaust_on_dest,
    )
    during_read = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    assert during_read == {
        "source_id": 30,
        "destination_id": None,
        "status": "unmapped",
    }
    assert _pin_requests(client) == []
    assert _pin_audits() == []

    budget["left"] = 10.0
    client.on_pin_read = None
    client.on_pin_write = lambda req: budget.__setitem__(
        "left", 0.0 if req.id == 100 else budget["left"]
    )
    mid_write = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    assert mid_write == {"source_id": 10, "destination_id": 100, "status": "set"}
    assert [req.id for req in _pin_requests(client)] == [100]
    assert len(_pin_audits()) == 1

    budget["left"] = 10.0
    client.on_pin_write = None
    finished = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    assert finished == {"source_id": 30, "destination_id": 300, "status": "set"}
    assert [req.id for req in _pin_requests(client)] == [100, 200, 300]


@pytest.mark.asyncio
async def test_all_pins_tolerates_message_not_modified_race():
    clone_state = _ready_clone(mapped=False)
    clone_state.record_mapping(10, 100)
    clone_state.record_mapping(20, 200)

    def raise_not_modified(request):
        raise telethon_errors.MessageNotModifiedError(request=request)

    client = _MultiPinClient(
        source_pins=[20, 10],
        dest_pins=[],
        on_pin_write=raise_not_modified,
    )
    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    assert result == {"source_id": 20, "destination_id": 200, "status": "unchanged"}
    assert clone_state.pinned_dest_id == 200


def test_cli_multi_pin_warns_for_unmapped_source_pin(config_env, monkeypatch, capsys):
    from telex.cli import main

    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 2
    state.save(clone_state)

    client = _MultiPinClient(
        [message(2), message(3)],
        source_pins=[99, 3, 2],
        dest_pins=[777],
    )
    client.destination_last_id = 20
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--pins", "--json"]) == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err and "99" in captured.err
    assert 777 in client.dest_pins


@pytest.mark.asyncio
async def test_all_pins_warns_and_continues_on_non_transient_pin_refusal(capsys):
    clone_state = _ready_clone(mapped=False)
    clone_state.record_mapping(10, 100)
    clone_state.record_mapping(20, 200)

    def fail_first(request):
        if request.id == 100:
            raise telethon_errors.PinRestrictedError(request=request)

    client = _MultiPinClient(
        source_pins=[20, 10],
        dest_pins=[999],
        on_pin_write=fail_first,
    )
    result = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    err = capsys.readouterr().err
    assert result == {"source_id": 20, "destination_id": 200, "status": "set"}
    assert [req.id for req in _pin_requests(client)] == [200]
    assert 999 in client.dest_pins
    assert "warning:" in err and "10" in err


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["forum", "megagroup", "basic", "dialog"])
async def test_all_pins_mirrors_non_broadcast_and_forum_sources_idempotently(
    config_env, kind, capsys
):
    clone_state = seed_clone(kind=kind, title=f"{kind} source")
    clone_state.record_mapping(5, 50)
    clone_state.record_mapping(8, 80)
    state.save(clone_state)

    client = _MultiPinClient(
        source_pins=[99, 8, 5],
        dest_pins=[777, 50],
    )
    if kind == "forum":
        forum_client = CloneForumClient([])
        client.source = forum_client.source
        client.destination = forum_client.destination

    first = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    err = capsys.readouterr().err
    assert first == {"source_id": 8, "destination_id": 80, "status": "set"}
    assert [req.id for req in _pin_requests(client)] == [80]
    assert 777 in client.dest_pins
    assert "warning:" in err and "99" in err

    second = await pin.sync_phase(
        client,
        clone_state,
        client.source,
        client.destination,
        client,
        "main",
        all_pins=True,
    )
    assert second == {"source_id": 8, "destination_id": 80, "status": "unchanged"}
    assert len(_pin_requests(client)) == 1


class _DiscussionPinClient(CloneCommentsClient):
    """Stateful fake serving pinned messages for source/dest discussion groups."""

    def __init__(self, *, source_pins=(), dest_pins=(), on_pin_write=None):
        super().__init__([], [])
        self.source_group_pins = list(source_pins)
        self.dest_group_pins = list(dest_pins)
        self.on_pin_write = on_pin_write
        self.pin_reads: list[tuple[object, float | None]] = []

    async def get_input_entity(self, ref):
        if ref is self.destination_group:
            return types.InputPeerChannel(channel_id=888, access_hash=1)
        if ref is self.source_group:
            return types.InputPeerChannel(channel_id=55, access_hash=1)
        return await super().get_input_entity(ref)

    async def iter_messages(
        self, entity, *, min_id=0, reverse=False, wait_time=None, filter=None
    ):
        if isinstance(filter, types.InputMessagesFilterPinned):
            self.pin_reads.append((entity, wait_time))
            pool = (
                self.source_group_pins
                if entity is self.source_group
                else self.dest_group_pins
            )
            for item in list(pool):
                yield item if hasattr(item, "id") else message(item, chat=entity)
            return
        async for item in super().iter_messages(
            entity,
            min_id=min_id,
            reverse=reverse,
            wait_time=wait_time,
            filter=filter,
        ):
            yield item

    async def __call__(self, request):
        if isinstance(request, functions.messages.UpdatePinnedMessageRequest):
            if self.on_pin_write is not None:
                self.on_pin_write(request)
            self.requests.append(request)
            if request.id not in self.dest_group_pins:
                self.dest_group_pins.insert(0, request.id)
            return True
        return await super().__call__(request)


@pytest.mark.asyncio
async def test_sync_discussion_pins_mirrors_comments_and_anchors_preserving_manual_pins(
    config_env, capsys
):
    clone_state = seed_comments_clone(pinned_dest_id=42)
    clone_state.record_mapping(10, 100)
    clone_state.record_discussion_mapping(201, 501)
    clone_state.record_anchor(202, 502)
    state.save(clone_state)

    client = _DiscussionPinClient(
        source_pins=[
            message(299, chat=55),
            anchor(203, 10, source_channel_id=123, chat=55),
            message(202, chat=55),
            message(201, chat=55),
        ],
        dest_pins=[777, 501],
    )
    ctx = SimpleNamespace(
        source_group=client.source_group,
        destination_group=client.destination_group,
        anchor_cache={100: 503},
    )

    first = await pin.sync_discussion_pins(
        client,
        clone_state,
        client.source,
        client,
        "main",
        resolve_ctx=ctx,
    )
    err = capsys.readouterr().err

    assert first == {"source_id": 203, "destination_id": 503, "status": "set"}
    pins = _pin_requests(client)
    assert [req.id for req in pins] == [502, 503]
    assert all(
        req.peer.channel_id == 888 and req.silent is True and not req.unpin
        for req in pins
    )
    assert 777 in client.dest_group_pins
    assert "warning:" in err and "299" in err
    reloaded = state.load(clone_state.clone_id)
    assert reloaded is not None
    assert reloaded.pinned_dest_id == 42
    assert [row["destination_message_id"] for row in _pin_audits()] == [502, 503]
    assert all(row.get("leg") == "discussion" for row in _pin_audits())

    second = await pin.sync_discussion_pins(
        client,
        clone_state,
        client.source,
        client,
        "main",
        resolve_ctx=ctx,
    )
    assert second == {"source_id": 203, "destination_id": 503, "status": "unchanged"}
    assert len(_pin_requests(client)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flood_cls",
    [telethon_errors.FloodWaitError, telethon_errors.FloodPremiumWaitError],
)
async def test_sync_discussion_pins_propagates_flood_errors(config_env, flood_cls):
    clone_state = seed_comments_clone()
    clone_state.record_discussion_mapping(201, 501)
    state.save(clone_state)

    def raise_flood(request):
        raise flood_cls(request=request, capture=25)

    client = _DiscussionPinClient(
        source_pins=[message(201, chat=55)],
        dest_pins=[],
        on_pin_write=raise_flood,
    )
    with pytest.raises(flood_cls):
        await pin.sync_discussion_pins(
            client,
            clone_state,
            client.source,
            client,
            "main",
            source_group=client.source_group,
            destination_group=client.destination_group,
        )


@pytest.mark.asyncio
async def test_sync_discussion_pins_handles_unreadable_source_and_runtime_cap(
    config_env, monkeypatch, capsys
):
    clone_state = seed_comments_clone()
    client = _DiscussionPinClient()

    async def refuse_group(ref):
        if isinstance(ref, types.PeerChannel) and ref.channel_id == 55:
            raise telethon_errors.ChannelPrivateError(request=None)
        return await _DiscussionPinClient.get_entity(client, ref)

    client.get_entity = refuse_group
    res = await pin.sync_discussion_pins(
        client,
        clone_state,
        client.source,
        client,
        "main",
    )
    assert res == {"source_id": None, "destination_id": None, "status": "unmapped"}
    assert "warning:" in capsys.readouterr().err

    monkeypatch.setattr(pace, "remaining", lambda: 0.0)
    capped = await pin.sync_discussion_pins(
        client,
        clone_state,
        client.source,
        client,
        "main",
    )
    assert capped == {"source_id": None, "destination_id": None, "status": "unmapped"}


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("order", [[], ["--posts-first"]])
def test_explicit_pins_reconcile_linked_pins(
    config_env, monkeypatch, run_json, enabled, order
):
    saved = seed_comments_clone()
    saved.record_discussion_mapping(201, 501)
    state.save(saved)
    client = _DiscussionPinClient(source_pins=[201], dest_pins=[601])
    client.group_last_id = 501
    make_session_fake(monkeypatch, client)
    run_json(
        ["clone", "sync", "@source", *order, *(["--pins"] if enabled else []), "--json"]
    )
    assert client.dest_group_pins == ([501, 601] if enabled else [601])
