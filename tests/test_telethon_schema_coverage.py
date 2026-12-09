"""Schema guards that catch newly added Telethon TL media types and Message fields."""

from __future__ import annotations

import inspect

from telethon.tl import types

from tgcli import media_extract


def _tl_classes(prefix: str) -> set[type]:
    return {
        getattr(types, name)
        for name in dir(types)
        if name.startswith(prefix) and inspect.isclass(getattr(types, name))
    }


def _init_fields(cls: type) -> set[str]:
    return {
        name for name in inspect.signature(cls.__init__).parameters if name != "self"
    }


def test_every_tl_message_media_type_is_classified_for_messages_json():
    all_media = _tl_classes("MessageMedia")
    classified = set(media_extract.MEDIA_EXTRACTION_POLICY)
    missing = all_media - classified
    stale = classified - all_media
    assert missing == set(), (
        f"unclassified MessageMedia types in media_extract: "
        f"{sorted(c.__name__ for c in missing)}"
    )
    assert stale == set(), (
        f"stale MEDIA_EXTRACTION_POLICY keys: {sorted(c.__name__ for c in stale)}"
    )


def test_every_tl_message_field_is_classified_for_messages_json():
    all_fields = _init_fields(types.Message) | _init_fields(types.MessageService)
    classified = set(media_extract.MESSAGE_FIELD_DISPOSITION)
    missing = all_fields - classified
    stale = classified - all_fields
    assert missing == set(), (
        f"unclassified Message fields in media_extract: {sorted(missing)}"
    )
    assert stale == set(), f"stale MESSAGE_FIELD_DISPOSITION keys: {sorted(stale)}"
