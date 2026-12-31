"""`telex watch`: the question "what is new since N", asked again and again.

  telex watch chat=@name                    a line for each batch: {"next": N, "news": [...]}
  telex watch after=N --plain               go on from a line that you have; JSON without the ⟦ ⟧ marks
  telex watch --run './bot.sh' settle=8     the batch goes to the command's stdin

Any filter of `search after=` will do: account, chat, sender, query, settle (seconds of silence, 5 unless you
say otherwise). With --run the place and the batch are kept in files until the command ends with 0: whatever is
killed or changed meanwhile, the same batch comes again, and it may come twice. `--name` tells two bots with the same words apart."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable

from .locks import hold

LONG = 50
SLOWEST = 60
HANDED = ".batch"


def taken(words: list[str], flag: str) -> str:
    if flag not in words:
        return ""
    at = words.index(flag)
    if at + 1 == len(words):
        raise SystemExit(f"{flag} needs a value")
    value = words[at + 1]
    del words[at : at + 2]
    return value


class Place:
    def __init__(self, state: str, name: str):
        folder = f"{state}/watch"
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.path = f"{folder}/{name}"
        self.lock = open(f"{self.path}.lock", "w")  # noqa: SIM115 - held as long as this process lives
        try:
            hold(self.lock)
        except OSError:
            raise SystemExit(f"this watch runs already ({name}); give another one a --name") from None

    def read(self, end: str = "") -> str:
        try:
            with open(self.path + end) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def write(self, text: str, end: str = "") -> None:
        with open(f"{self.path}.new", "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, self.path + end)


def unmarked(text: str) -> str:
    return re.sub(r"⟦/?\w+⟧", "", text)


def main(words: list[str], ask: Callable[[list[str]], tuple[int, bytes]], state: str) -> int:
    if "--help" in words:
        print(__doc__)
        return 0
    plain = "--plain" in words
    words = [w for w in words if w != "--plain"]
    command, name = taken(words, "--run"), taken(words, "--name")
    given = dict(w.split("=", 1) for w in words if "=" in w)
    if odd := [w for w in words if "=" not in w]:
        raise SystemExit(f"expected key=value, got {odd[0]!r}")
    after = given.pop("after", "")
    place = None
    if command:
        wish = json.dumps([sorted(given.items()), command])
        place = Place(state, re.sub(r"[^\w.-]", "_", name) or hashlib.sha256(wish.encode()).hexdigest()[:12])
        after = place.read().strip() or after
    filters = [f"{k}={v}" for k, v in ({"settle": "5"} | given).items()]
    pause = 1
    while True:
        line = place.read(HANDED) if place else ""
        if not line:
            first = not after or after == "now"
            code, answer = ask(["search", f"after={after or 'now'}", *filters, f"wait={0 if first else LONG}"])
            if code == 3 or b"the service went away" in answer:
                time.sleep(2)
                continue
            if code == 5:
                time.sleep(10)
                continue
            if code:
                sys.stderr.buffer.write(answer)
                return code
            line = unmarked(answer.decode()) if plain else answer.decode()
        batch = json.loads(unmarked(line))
        n = str(batch["next"])
        if batch["news"] and not place:
            sys.stdout.write(line)
            sys.stdout.flush()
        elif batch["news"] and place:
            place.write(line, HANDED)
            if done := subprocess.run(command, shell=True, check=False, input=line, text=True,
                                      env=os.environ | {"TELEX_CURSOR": n}).returncode:  # fmt: skip
                print(f"watch: the command ended with {done}; the same news again in {pause} s", file=sys.stderr, flush=True)
                time.sleep(pause)
                pause = min(2 * pause, SLOWEST)
                continue
        if place and n != after:
            place.write(f"{n}\n")
        if place and batch["news"]:
            place.write("", HANDED)
        pause, after = 1, n
