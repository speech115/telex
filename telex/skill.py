"""Telling the AI agents on this computer about Telex: a skill for each, and for Codex a rule."""

import json
import os
import shutil
from importlib import resources
from pathlib import Path

from . import service

READS = ["chats", "read", "search", "about", "schema", "get", "batch", "read_draft", "clone_status", "history", "status", "help"]


def home(name: str, usual: str) -> Path:
    return Path(os.environ.get(name) or usual).expanduser()


def places() -> dict[str, Path]:
    """`~/.agents/skills` is read by Codex, Gemini CLI, Cursor and others; Claude Code and Antigravity have their own."""
    found = {"Codex, Gemini CLI, Cursor": Path("~/.agents/skills/telex").expanduser()}
    if (claude := home("CLAUDE_CONFIG_DIR", "~/.claude")).is_dir():
        found["Claude Code"] = claude / "skills/telex"
    if (gemini := Path("~/.gemini/config").expanduser()).is_dir():
        found["Antigravity"] = gemini / "skills/telex"
    return found


def rule() -> Path:
    return home("CODEX_HOME", "~/.codex") / "rules/telex.rules"


def rules(command: str) -> str:
    names = json.dumps(["telex", command])
    reads = json.dumps(READS)
    why = 'decision="allow", justification="this only reads Telegram, through the service of Telex")'
    return (f"prefix_rule(pattern=[{names}, {reads}], {why}\n"
            f'prefix_rule(pattern=[{names}, "--plain", {reads}], {why}\n')  # fmt: skip


def install() -> None:
    text = resources.files("telex").joinpath("SKILL.md").read_text("utf-8")
    for folder in places().values():
        if folder.is_symlink():
            continue
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(text, "utf-8")
    if home("CODEX_HOME", "~/.codex").is_dir():
        rule().parent.mkdir(parents=True, exist_ok=True)
        rule().write_text(rules(service.program()))
    print(f"The skill is there for: {'; '.join(places())}. Start a new chat in your agent.")


def remove() -> None:
    for folder in places().values():
        if folder.is_symlink():
            folder.unlink()
        else:
            shutil.rmtree(folder, ignore_errors=True)
    rule().unlink(missing_ok=True)
