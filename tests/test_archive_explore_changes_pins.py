"""Characterization pins for archive read validation and channel polling."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    PeerChannel,
    UpdateDeleteChannelMessages,
    UpdateDeleteMessages,
)
from telethon.tl.types.updates import (
    ChannelDifference,
    ChannelDifferenceEmpty,
    ChannelDifferenceTooLong,
)

from tgcli.archive import changes, explore, store as store_mod
from tgcli.errors import PolicyError


@pytest.mark.parametrize(
    ("chat", "kw", "message"),
    [
        ("  ", {}, "archive read CHAT must be non-empty"),
        ("7", {"around_id": 0}, "archive read --around-id must be positive"),
        (
            "7",
            {"around_id": 1, "around_date": datetime(2026, 1, 1, tzinfo=UTC)},
            "archive read accepts only one of --around-id or --around-date",
        ),
    ],
)
def test_archive_read_rejects_bad_centers(tmp_path, chat, kw, message):
    conn = store_mod.connect(tmp_path / "archive.db")
    try:
        with pytest.raises(PolicyError) as raised:
            explore.read(conn, chat, **kw)
        assert str(raised.value) == message
    finally:
        conn.close()


CHANNEL = Channel(
    id=1234,
    title="News",
    photo=ChatPhotoEmpty(),
    date=datetime(2026, 1, 1, tzinfo=UTC),
    access_hash=99,
    megagroup=False,
    username="news",
)


class Answer:
    def __init__(self, result):
        self.result = result

    async def __call__(self, _request):
        return self.result


def _message(message_id: int) -> Message:
    return Message(
        id=message_id,
        peer_id=PeerChannel(1234),
        message="m",
        date=datetime(2026, 1, 1, tzinfo=UTC),
    )


async def _poll(result):
    return await changes.poll_channel(Answer(result), object(), 40, limit=5)


@pytest.mark.asyncio
async def test_poll_channel_shapes_each_answer():
    assert await _poll(ChannelDifferenceEmpty(pts=41)) == {
        "events": [],
        "pts": 41,
        "final": True,
        "too_long": False,
    }
    assert await _poll(SimpleNamespace()) == {
        "events": [],
        "pts": 40,
        "final": True,
        "too_long": False,
    }
    assert await _poll(
        ChannelDifferenceTooLong(
            dialog=SimpleNamespace(pts=None), messages=[], chats=[], users=[]
        )
    ) == {"events": [], "pts": None, "final": False, "too_long": True}
    page = await _poll(
        ChannelDifference(
            pts=44,
            new_messages=[_message(11)],
            other_updates=[
                UpdateDeleteMessages(messages=[3], pts=1, pts_count=1),
                UpdateDeleteChannelMessages(
                    channel_id=1234, messages=[4], pts=44, pts_count=1
                ),
            ],
            chats=[CHANNEL],
            users=[],
            final=False,
        )
    )
    assert page["pts"] == 44
    assert page["final"] is False
    new, deleted = page["events"]
    assert (new["type"], new["message"]["id"]) == ("message_new", 11)
    assert new["message"]["permalink"] == "https://t.me/news/11"
    assert deleted == {"type": "message_delete", "peer": -1000000001234, "ids": [4]}


@pytest.mark.parametrize(
    "center",
    [{"around_id": 2}, {"around_date": datetime(2026, 1, 2, tzinfo=UTC)}],
    ids=["around-id", "around-date"],
)
def test_a_centered_read_orders_messages_by_date(tmp_path, center):
    conn = store_mod.connect(tmp_path / "archive.db")
    try:
        with conn:
            store_mod.ensure_meta(conn, account_user_id=42, account_alias="main")
            store_mod.upsert_sync_state(
                conn, 7, oldest_id=1, newest_id=3, more=False, chat_ref="7"
            )
            for message_id, day in ((1, 3), (2, 1), (3, 2)):
                store_mod.upsert_message(
                    conn,
                    7,
                    {
                        "id": message_id,
                        "date": f"2026-01-{day:02d}T00:00:00+00:00",
                        "text": "m",
                        "from": {"id": 7},
                    },
                )
        page = explore.read(conn, "7", limit=4, **center)
        assert [m["id"] for m in page["messages"]] == [2, 3, 1]
    finally:
        conn.close()
