"""After an installation: the program, its background service and its skill, without any Telegram account. For CI."""

import os
import subprocess
import sys
import time
from pathlib import Path

TELEX = Path.home() / ".local/bin" / ("telex.exe" if os.name == "nt" else "telex")
CONFIG = Path.home() / ".config/telex.toml"


def telex(*words: str) -> tuple[int, str]:
    done = subprocess.run([TELEX, *words], capture_output=True, text=True, encoding="utf-8", timeout=150, stdin=subprocess.DEVNULL)
    print("$ telex", *words, "->", done.returncode, "\n" + done.stdout + done.stderr, flush=True)
    return done.returncode, done.stdout + done.stderr


def main() -> None:
    if CONFIG.exists():
        sys.exit(f"{CONFIG} exists: this is somebody's own Telex")
    assert telex("--version")[0] == 0
    assert telex("status")[0] == 3, "nothing runs yet"
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(f'api_id = 1\napi_hash = "{"0" * 32}"\naccounts = ["main"]\n')
    code, said = telex("start")
    if code:
        log = Path.home() / ".local/state/telex/service.log"
        print(log.read_text("utf-8", "replace") if log.exists() else "no log")
    assert code == 0, said
    code, said = telex("help", "send")
    assert code == 0 and "reply_to" in said
    code, said = telex("chats")
    assert code == 1 and "telex setup" in said, "it runs and says what is missing"
    assert telex("start")[0] == 0, "a second start replaces the first"
    assert telex("skill")[0] == 0
    skill = Path.home() / ".agents/skills/telex/SKILL.md"
    assert "name: telex" in skill.read_text("utf-8")
    assert telex("stop")[0] == 0
    time.sleep(1)
    assert telex("status")[0] == 3, "it is stopped"
    assert telex("uninstall")[0] == 0 and not skill.exists()
    print("All of it works.")


main()
