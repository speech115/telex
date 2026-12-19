"""Every CLI command is classified, and every write is refused when read-only.

Each command declares its class and readonly gate in `telex.registry`; a
command could once ship without a gate (the removed `accounts import` did). A
new command now fails here until it has a registry entry and sits in exactly
one class below.
"""

import argparse

from telex.parser import build_parser
from telex.registry import COMMANDS

READS = {
    "clone verify",
    "contacts",
    "dialogs",
    "inbox",
    "info",
    "invite list",
    "media download",
    "media manifest",
    "members list",
    "members requests",
    "message",
    "read",
    "resolve",
    "search",
}
LOCAL_READS = {
    "accounts list",
    "accounts show",
    "archive list",
    "archive read",
    "archive search",
    "archive status",
    "clone status",
    "doctor",
    "events channel",
    "events tail",
    "status",
}
GATED_WRITES = {
    "accounts login": ["accounts", "login", "spare", "--phone", "+10000000000"],
    "accounts remove": ["accounts", "remove", "spare", "--confirm"],
    "archive add": ["archive", "add", "@chat"],
    "archive backfill": ["archive", "backfill", "@chat"],
    "archive init": ["archive", "init"],
    "archive remove": ["archive", "remove", "@chat"],
    "archive sync": ["archive", "sync"],
    "archive transcribe": ["archive", "transcribe"],
    "archive prune-media": ["archive", "prune-media"],
    "bot click": ["bot", "click", "@bot", "1", "--index", "0"],
    "chat create": ["chat", "create", "My Channel"],
    "chat edit": ["chat", "edit", "@chat", "--title", "New"],
    "chat join": ["chat", "join", "https://t.me/+abc1234567"],
    "chat leave": ["chat", "leave", "@chat"],
    "clone init": ["clone", "init", "@chat"],
    "clone sync": ["clone", "sync", "@chat"],
    "delete": ["delete", "@chat", "1"],
    "dialog archive": ["dialog", "archive", "@chat"],
    "dialog mark-read": ["dialog", "mark-read", "@chat"],
    "dialog mark-unread": ["dialog", "mark-unread", "@chat"],
    "dialog mute": ["dialog", "mute", "@chat"],
    "dialog pin": ["dialog", "pin", "@chat"],
    "edit": ["edit", "@chat", "1", "hi"],
    "events dlq": ["events", "dlq", "--replay"],
    "events webhook": [
        "events",
        "webhook",
        "--url",
        "https://example.com/hook",
        "--once",
    ],
    "forward": ["forward", "@chat", "1", "@other"],
    "invite create": ["invite", "create", "@chat"],
    "invite revoke": ["invite", "revoke", "@chat", "https://t.me/+abc"],
    "members add": ["members", "add", "@chat", "@user"],
    "members admin-revoke": ["members", "admin-revoke", "@chat", "@user"],
    "members admin-set": ["members", "admin-set", "@chat", "@user", "--preset", "mod"],
    "members approve": ["members", "approve", "@chat", "@user"],
    "members ban": ["members", "ban", "@chat", "@user"],
    "members reject": ["members", "reject", "@chat", "@user"],
    "members unban": ["members", "unban", "@chat", "@user"],
    "pin": ["pin", "@chat", "1"],
    "profile set": ["profile", "set", "--bio", "hi"],
    "react": ["react", "@chat", "1", "👍"],
    "send": ["send", "@chat", "hi"],
    "setup": ["setup"],
    "vote": ["vote", "@chat", "1", "0"],
}


def _leaves(parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()):
    subparsers = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    if not subparsers:
        yield " ".join(prefix)
        return
    for action in subparsers:
        seen: set[int] = set()
        for name, child in action.choices.items():
            if id(child) not in seen:
                seen.add(id(child))
                yield from _leaves(child, (*prefix, name))


def test_every_command_is_in_exactly_one_class():
    classes = [
        READS,
        LOCAL_READS,
        set(GATED_WRITES),
    ]
    leaves = sorted(_leaves(build_parser()))
    unclassified = [leaf for leaf in leaves if not any(leaf in c for c in classes)]
    doubled = [leaf for leaf in leaves if sum(leaf in c for c in classes) > 1]
    stale = sorted(set().union(*classes) - set(leaves))
    assert (unclassified, doubled, stale) == ([], [], [])


def test_every_command_is_registered_with_its_class():
    """`telex.registry` is what the lifecycle routes on; it must agree with
    the parser's leaves and with the classes above, gate included."""
    expected = {
        **dict.fromkeys(READS, "read"),
        **dict.fromkeys(LOCAL_READS, "local-read"),
        **dict.fromkeys(GATED_WRITES, "write"),
    }
    assert set(COMMANDS) == set(_leaves(build_parser()))
    assert {key: spec.kind for key, spec in COMMANDS.items()} == expected
    ungated = sorted(
        key
        for key, spec in COMMANDS.items()
        if (spec.kind == "write") != (spec.gate != "none")
    )
    assert ungated == []


def test_every_clone_command_and_only_those_run_on_the_clone_host():
    on_clone_host = {key for key, spec in COMMANDS.items() if spec.runs_on == "clone"}
    assert on_clone_host == {key for key in COMMANDS if key.startswith("clone ")}


def test_kept_commands_match_registry_keep_mode_and_native_shim():
    import re
    from pathlib import Path

    from telex import keep

    registry_kept = {key for key, spec in COMMANDS.items() if spec.keep_mode == "kept"}
    assert keep.KEPT == registry_kept
    assert all(COMMANDS[key].kind == "read" for key in keep.KEPT)

    shim_src = (Path(__file__).parents[1] / "shim" / "tg_fast.c").read_text()

    def _c_body(signature: str) -> str:
        start = shim_src.index(signature)
        end = shim_src.index("\n}", start)
        return shim_src[start:end]

    c_single = set(
        re.findall(r'strcmp\(cmd,\s*"([^"]+)"\)', _c_body("is_kept_single("))
    )
    c_flags = set(re.findall(r'strcmp\(flag,\s*"([^"]+)"\)', _c_body("is_value_flag(")))
    py_single = {cmd for cmd in keep.KEPT if " " not in cmd}
    assert c_single == py_single
    assert c_flags == set(keep._VALUE_FLAGS)
    for cmd in keep.KEPT - py_single:
        group, sub = cmd.split()
        assert (
            f'strcmp(cmd, "{group}")' in shim_src
            or f'strcmp(command, "{group}")' in shim_src
        )
        assert (
            f'strcmp(sub, "{sub}")' in shim_src
            or f'strcmp(subcommand, "{sub}")' in shim_src
        )

    def _c_pair_set(body: str) -> set[str]:
        found: set[str] = set()
        for m in re.finditer(
            r'if\s*\(strcmp\(cmd,\s*"([^"]+)"\)\s*==\s*0\)\s*return true;', body
        ):
            found.add(m.group(1))
        for m in re.finditer(
            r'if\s*\(strcmp\(cmd,\s*"([^"]+)"\)\s*==\s*0\)\s*\{([^}]+)\}', body
        ):
            group, block = m.group(1), m.group(2)
            for sub in re.findall(r'strcmp\(sub,\s*"([^"]+)"\)', block):
                found.add(f"{group} {sub}")
        return found

    assert _c_pair_set(_c_body("is_kept_multi(")) == keep.KEPT - py_single

    assert keep.WARM_OFFLINE <= set(COMMANDS)
    assert all(COMMANDS[key].kind == "local-read" for key in keep.WARM_OFFLINE)
    assert _c_pair_set(_c_body("is_warm_offline(")) == set(keep.WARM_OFFLINE)

    assert keep.WARM_WRITES <= set(COMMANDS)
    assert all(
        COMMANDS[key].kind == "write" and COMMANDS[key].needs == "network"
        for key in keep.WARM_WRITES
    )
    assert _c_pair_set(_c_body("is_warm_write(")) == set(keep.WARM_WRITES)
