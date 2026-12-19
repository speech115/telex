"""Offline tests for the Telegram clone fidelity ceiling inventory and doc."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from telethon.tl import types

from telex.clone import fidelity

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "clone_fidelity.py"
DOC_PATH = ROOT / "docs" / "clone-fidelity.md"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("clone_fidelity", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def matrix_mod() -> ModuleType:
    return _load_script()


def test_matrix_covers_all_installed_telethon_constructors_and_fields(matrix_mod):
    assert matrix_mod.validate_matrix() == []

    inv = matrix_mod.build_inventory()
    assert {row["name"] for row in inv["channel"]} == set(
        matrix_mod.tl_to_dict_fields(types.Channel)
    )
    assert {row["name"] for row in inv["channel_full"]} == set(
        matrix_mod.tl_to_dict_fields(types.ChannelFull)
    )
    assert {row["name"] for row in inv["chat"]} == set(
        matrix_mod.tl_to_dict_fields(types.Chat)
    )
    assert {row["name"] for row in inv["chat_full"]} == set(
        matrix_mod.tl_to_dict_fields(types.ChatFull)
    )
    assert {row["name"] for row in inv["forum_topic"]} == set(
        matrix_mod.tl_to_dict_fields(types.ForumTopic)
    )
    assert {row["name"] for row in inv["message"]} == set(
        matrix_mod.tl_to_dict_fields(types.Message)
    )
    assert {row["name"] for row in inv["message_reply_header"]} == set(
        matrix_mod.tl_to_dict_fields(types.MessageReplyHeader)
    )
    assert {row["name"] for row in inv["message_reply_story_header"]} == set(
        matrix_mod.tl_to_dict_fields(types.MessageReplyStoryHeader)
    )

    media_classes = matrix_mod.union_constructors(types.TypeMessageMedia)
    assert {row["name"] for row in inv["message_media"]} == {
        cls.__name__ for cls in media_classes
    }
    expected_media_fields = {
        f"{cls.__name__}.{field}"
        for cls in media_classes
        for field in matrix_mod.tl_to_dict_fields(cls)
    }
    assert {row["name"] for row in inv["message_media_fields"]} == expected_media_fields

    doc_attr_classes = matrix_mod.union_constructors(types.TypeDocumentAttribute)
    assert {row["name"] for row in inv["document_attribute"]} == {
        cls.__name__ for cls in doc_attr_classes
    }

    entity_classes = matrix_mod.union_constructors(types.TypeMessageEntity)
    assert {row["name"] for row in inv["message_entity"]} == {
        cls.__name__ for cls in entity_classes
    }

    markup_classes = matrix_mod.union_constructors(types.TypeReplyMarkup)
    assert {row["name"] for row in inv["reply_markup"]} == {
        cls.__name__ for cls in markup_classes
    }

    inline_btn_classes = matrix_mod.union_constructors(types.TypeInlineButtonType)
    assert {row["name"] for row in inv["inline_button_types"]} == {
        cls.__name__ for cls in inline_btn_classes
    }

    btn_classes = matrix_mod.union_constructors(types.TypeButtonType)
    assert {row["name"] for row in inv["button_types"]} == {
        cls.__name__ for cls in btn_classes
    }

    action_classes = matrix_mod.union_constructors(types.TypeMessageAction)
    assert {row["name"] for row in inv["message_action"]} == {
        cls.__name__ for cls in action_classes
    }


def test_matrix_stays_aligned_with_telex_clone_fidelity_policies(matrix_mod):
    inv = matrix_mod.build_inventory()
    media_policies = {row["name"]: row["telex_policy"] for row in inv["message_media"]}
    assert media_policies == {
        cls.__name__: policy.value for cls, policy in fidelity.MEDIA_POLICY.items()
    }

    entity_policies = {
        row["name"]: row["telex_policy"]
        for row in inv["message_entity"]
        if row["name"] != "InputMessageEntityMentionName"
    }
    assert entity_policies == {
        cls.__name__: policy.value for cls, policy in fidelity.ENTITY_POLICY.items()
    }


def test_deficits_and_unknowns_are_disjoint_and_prioritized(matrix_mod):
    inv = matrix_mod.build_inventory()
    deficits = inv["deficits"]
    unknowns = inv["unknowns"]

    deficit_scopes = {item["scope"] for item in deficits}
    unknown_scopes = {item["scope"] for item in unknowns}
    assert deficit_scopes.isdisjoint(unknown_scopes)

    rank = {"P0": 0, "P1": 1, "P2": 2}
    ranks = [rank[item["priority"]] for item in deficits]
    assert ranks == sorted(ranks)
    assert all(
        item["ceiling"] in {"native", "conditional", "snapshot_only"}
        for item in deficits
    )
    assert all(item["certainty"] in {"proven", "inferred"} for item in deficits)
    assert all(item["evidence_ref"].strip() for item in deficits)

    p0_scopes = {item["scope"] for item in deficits if item["priority"] == "P0"}
    assert {
        "Message.effect",
        "MessageMediaDocument.video_cover",
        "MessageMediaDocument.video_timestamp",
    }.isdisjoint(p0_scopes)

    assert unknowns
    assert all(item["certainty"] == "unknown" for item in unknowns)
    assert all(item["question"].strip() for item in unknowns)
    assert "Message.rich_message" not in unknown_scopes
    assert "MessageMedia.MessageMediaWidget" not in unknown_scopes
    assert "MessageMediaPhoto.video" not in unknown_scopes
    assert "MessageMediaPhoto.video" not in deficit_scopes
    assert "MessageMediaPoll.attached_media" not in unknown_scopes
    assert "MessageMediaPoll.attached_media" not in deficit_scopes


def test_epistemic_separation_and_audited_baseline_corrections(matrix_mod):
    inv = matrix_mod.build_inventory()
    counts = inv["counts"]
    assert (
        counts["certainty_proven"]
        + counts["certainty_inferred"]
        + counts["certainty_unknown"]
        == counts["entries_total"]
    )
    assert (
        counts["deficits_proven"] + counts["deficits_inferred"]
        == counts["deficits_total"]
    )

    by_channel = {row["name"]: row for row in inv["channel"]}
    by_channel_full = {row["name"]: row for row in inv["channel_full"]}
    by_message = {row["name"]: row for row in inv["message"]}
    by_media = {row["name"]: row for row in inv["message_media"]}

    assert by_channel_full["view_forum_as_messages"]["ceiling"] == "viewer_state"
    assert by_channel_full["view_forum_as_messages"]["certainty"] == "proven"
    assert by_channel_full["view_forum_as_messages"]["priority"] == "-"

    assert by_channel_full["translations_disabled"]["ceiling"] == "viewer_state"
    assert by_channel_full["translations_disabled"]["certainty"] == "proven"
    assert by_channel_full["translations_disabled"]["priority"] == "-"

    assert by_channel["has_geo"]["ceiling"] == "conditional"
    assert by_channel["has_geo"]["priority"] == "-"
    assert by_channel_full["location"]["ceiling"] == "conditional"
    assert by_channel_full["location"]["priority"] == "-"

    assert by_channel["pinned_msg_id"]["priority"] == "-"
    assert by_channel_full["pinned_msg_id"]["priority"] == "-"
    assert by_message["pinned"]["priority"] == "-"

    assert by_media["MessageMediaGame"]["ceiling"] == "conditional"
    assert (
        "communities.TogglePeerLinkRequest"
        in by_channel["linked_community_id"]["mtproto"]
    )
    assert (
        "ephemeral.SendMessageRequest"
        in by_channel_full["has_welcome_messages"]["mtproto"]
    )


def test_docs_clone_fidelity_matches_generator_and_is_reproducible(
    matrix_mod, tmp_path, capsys
):
    first = matrix_mod.render_markdown()
    second = matrix_mod.render_markdown()
    assert first == second
    assert "\u2014" not in first
    assert "\u2013" not in first
    assert ";" not in first

    assert DOC_PATH.is_file()
    assert matrix_mod.main(["--check", "--doc", str(DOC_PATH)]) == 0
    capsys.readouterr()

    out_doc = tmp_path / "clone-fidelity.md"
    assert matrix_mod.main(["--check", "--doc", str(out_doc)]) == 1
    assert matrix_mod.main(["--write", "--doc", str(out_doc)]) == 0
    assert matrix_mod.main(["--check", "--doc", str(out_doc)]) == 0
    out_doc.write_text("stale\n", encoding="utf-8")
    assert matrix_mod.main(["--check", "--doc", str(out_doc)]) == 1
    capsys.readouterr()


def test_cli_json_and_summary_outputs_are_valid_and_consistent(matrix_mod, capsys):
    assert matrix_mod.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert matrix_mod.main(["--summary"]) == 0
    summary = json.loads(capsys.readouterr().out)

    assert summary == payload["counts"]
    assert summary["channel_fields"] == len(payload["channel"])
    assert summary["channel_full_fields"] == len(payload["channel_full"])
    assert summary["chat_fields"] == len(payload["chat"])
    assert summary["chat_full_fields"] == len(payload["chat_full"])
    assert summary["forum_topic_fields"] == len(payload["forum_topic"])
    assert summary["message_fields"] == len(payload["message"])
    assert summary["message_reply_header_fields"] == len(
        payload["message_reply_header"]
    )
    assert summary["message_reply_story_header_fields"] == len(
        payload["message_reply_story_header"]
    )
    assert summary["message_media_constructors"] == len(payload["message_media"])
    assert summary["message_media_fields"] == len(payload["message_media_fields"])
    assert summary["document_attribute_constructors"] == len(
        payload["document_attribute"]
    )
    assert summary["message_entity_constructors"] == len(payload["message_entity"])
    assert summary["reply_markup_constructors"] == len(payload["reply_markup"])
    assert summary["inline_button_types"] == len(payload["inline_button_types"])
    assert summary["button_types"] == len(payload["button_types"])
    assert summary["message_action_constructors"] == len(payload["message_action"])
    assert summary["deficits_total"] == len(payload["deficits"])
    assert summary["unknowns_total"] == len(payload["unknowns"])


def test_reachable_schema_records_nested_and_singleton_types(matrix_mod):
    data = matrix_mod.build_inventory()
    rows = {row["name"]: row for row in data["reachable_schema"]}
    for cls in (
        types.RichMessage,
        types.PageBlockSlideshow,
        types.TextBold,
        types.Photo,
        types.PollAnswer,
        types.MessageMediaWidget,
        types.ForumTopic,
    ):
        assert rows[cls.__name__]["fields"] == list(matrix_mod.tl_to_dict_fields(cls))
    assert any(r["family"] == "TypeEmojiGameOutcome" for r in rows.values())
    assert not data["unresolved_types"]
    assert len(rows) == data["counts"]["reachable_constructors"]
    assert (
        sum(len(row["fields"]) for row in rows.values())
        == data["counts"]["reachable_fields"]
    )
