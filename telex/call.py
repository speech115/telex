import os
import sys

STATE = os.environ.get("TELEX_STATE") or os.path.expanduser("~/.local/state/telex")
CONFIG = os.environ.get("TELEX_CONFIG") or os.path.expanduser("~/.config/telex.toml")
MANAGE = {"serve", "setup", "login", "start", "stop", "skill", "uninstall", "remote", "host", "check", "launcher"}
WINDOWS = os.name == "nt"


def ask(words: list[str]) -> tuple[int, bytes]:
    return exchange(words)[:2]


def dial():
    """The line to the service, and the password that Windows needs."""
    import _socket

    if WINDOWS:
        with open(f"{STATE}/telex.door") as f:
            port, password = f.read().split()
        wire, place = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM), ("127.0.0.1", int(port))
    else:
        wire, place, password = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM), f"{STATE}/telex.sock", ""
    wire.connect(place)
    return wire, [password] if password else []


def exchange(words: list[str]) -> tuple[int, bytes, str]:
    try:
        wire, first = dial()
    except OSError:
        return 3, b"Telex is not running. Start it: telex start. Never connected yet: telex setup\n", ""
    wire.sendall("\0".join([*first, os.getcwd(), *words]).encode("utf-8", "surrogateescape"))
    wire.shutdown(1)  # SHUT_WR
    parts: list[bytes] = []
    while part := wire.recv(1 << 20):
        parts.append(part)
    head, _, answer = b"".join(parts).partition(b"\n")
    if not head:
        return 1, b"the service went away: look at the chat before you try again\n", ""
    code, _, receipt = head.partition(b" ")
    return int(code), answer, receipt.decode()


def filled(words: list[str]) -> list[str]:
    """`text=-` takes the words from the standard input, and so does `run`."""
    if words == ["run"]:
        return ["run", sys.stdin.read()]
    asks = [w.endswith("=-") and not w.startswith("to=") for w in words]
    typed = sys.stdin.read() if any(asks) else ""
    return [w[:-1] + typed if ask else w for w, ask in zip(words, asks)]


def main() -> int:
    words = sys.argv[1:]
    if WINDOWS:
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if reconfigure := getattr(stream, "reconfigure", None):
                reconfigure(encoding="utf-8")
    if words in (["--version"], ["version"]):
        from importlib.metadata import version

        print(version("telex"))
        return 0
    if words in ([], ["help"], ["--help"], ["-h"]):
        from .usage import USAGE

        print(USAGE, end="")
        return 0
    if WINDOWS and words and words[0] in {*MANAGE, "watch"} and not sys.flags.utf8_mode:
        import subprocess  # files and pipes in the language of the system would lose letters

        return subprocess.run([sys.executable, "-X", "utf8", "-m", "telex.call", *words], check=False).returncode
    if words and words[0] in MANAGE:
        packages_are_hidden = sys.flags.no_site
        if packages_are_hidden:
            inside = os.path.abspath(__file__).split("/lib/python")[0]
            python = f"{inside}/bin/python"
            os.execv(python, [python, "-m", "telex.call", *words])
        from .cli import main as manage

        return manage() or 0
    if words[:1] == ["watch"]:
        from .watch import main as watch

        try:
            return watch(words[1:], ask, STATE)
        except KeyboardInterrupt:
            return 130
    words = filled(words)
    if any("\0" in w for w in words):
        code, answer, receipt = 2, b"a NUL character cannot be sent: nothing was done\n", ""
    else:
        code, answer, receipt = exchange(words)
    stream = sys.stderr if code and words[:1] != ["run"] else sys.stdout
    stream.buffer.write(answer)
    stream.flush()
    if receipt:
        try:  # noqa: SIM105 - contextlib would make every start of the command slower
            ask(["--taken", receipt])
        except OSError:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
