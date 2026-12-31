"""The background service: launchd on a Mac, systemd on Linux, a program that starts with the login on Windows."""

import contextlib
import importlib
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import call, locks

on_windows: Any = subprocess  # its flags for a new process exist only there

LABEL = "telex"
WINDOWS = os.name == "nt"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
PAUSE = 30
READY = 90
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def program() -> str:
    return str(Path(sys.prefix) / ("Scripts/telex.exe" if WINDOWS else "bin/telex"))


def places() -> dict[str, str]:
    return {name: os.environ[name] for name in ("TELEX_STATE", "TELEX_CONFIG") if name in os.environ}


def unit() -> Path:
    if sys.platform == "darwin":
        return Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
    return Path(f"~/.config/systemd/user/{LABEL}.service").expanduser()


def log() -> Path:
    return Path(call.STATE) / "service.log"


def plist() -> bytes:
    # Not "Background", which macOS holds back: the same work took 160 ms there and 22 ms here
    return plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [program(), "serve"], "EnvironmentVariables": {"PATH": PATH} | places(), "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30, "ProcessType": "Standard",
        "StandardOutPath": str(log()), "StandardErrorPath": str(log()),
    })  # fmt: skip


def systemd() -> str:
    there = "".join(f'Environment="{name}={value}"\n' for name, value in places().items())
    return f"""[Unit]
Description=Telex: the best Telegram for AI agents
After=network-online.target

[Service]
ExecStart="{program()}" serve
{there}Restart=on-failure
RestartSec=30
NoNewPrivileges=yes

[Install]
WantedBy=default.target
"""


def tell(*words: str) -> subprocess.CompletedProcess:
    return subprocess.run(words, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)


def answers() -> bool:
    return call.ask(["help"])[0] == 0


def watched() -> bool:
    """Whether `tended` is at work. Its lock ends with it, however it ends."""
    try:
        with (Path(call.STATE) / "tended.lock").open("a") as lock:
            locks.hold(lock)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def halt_on_windows() -> None:
    heard = call.ask(["--leave"])[0] != 3
    for _ in range(200 if heard else 0):
        if not watched():
            return
        time.sleep(0.1)
    if watched():  # it is still connecting, or waits to start a fallen service again
        tell("taskkill", "/T", "/F", "/PID", (Path(call.STATE) / "tended.pid").read_text())
        for _ in range(100):
            if not watched():
                return
            time.sleep(0.1)


def halt() -> None:
    if WINDOWS:
        halt_on_windows()
    elif sys.platform == "darwin":
        tell("launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}")
    elif shutil.which("systemctl"):
        tell("systemctl", "--user", "stop", LABEL)
    for _ in range(200):
        if not answers():
            return
        time.sleep(0.1)
    raise SystemExit("`telex serve` runs outside the background service: stop it first")


def tended() -> None:
    """Windows has nobody who would start a fallen program again."""
    lock = (Path(call.STATE) / "tended.lock").open("a")
    try:
        locks.hold(lock)
    except BlockingIOError:
        return
    (Path(call.STATE) / "tended.pid").write_text(str(os.getpid()))
    while True:
        with log().open("ab") as out:
            done = subprocess.run([sys.executable, "-X", "utf8", "-m", "telex.call", "serve"], stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=out, creationflags=on_windows.CREATE_NO_WINDOW, check=False)  # fmt: skip
        if done.returncode == 0:
            return
        time.sleep(PAUSE)


def windowless() -> list[str]:
    return [str(Path(sys.executable).with_name("pythonw.exe")), "-X", "utf8", "-m", "telex.call", "serve", "--tended"]


def begin_on_windows() -> None:
    winreg: Any = importlib.import_module("winreg")

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN) as key:
        winreg.SetValueEx(key, "Telex", 0, winreg.REG_SZ, subprocess.list2cmdline(windowless()))
    apart = on_windows.DETACHED_PROCESS | on_windows.CREATE_NEW_PROCESS_GROUP
    none = subprocess.DEVNULL
    try:  # out of the job of the terminal, which may take everybody along when it closes
        subprocess.Popen(windowless(), stdin=none, stdout=none, stderr=none, creationflags=apart | on_windows.CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        subprocess.Popen(windowless(), stdin=none, stdout=none, stderr=none, creationflags=apart)


def begin() -> None:
    if WINDOWS:
        return begin_on_windows()
    place = unit()
    place.parent.mkdir(parents=True, exist_ok=True)
    place.write_bytes(plist() if sys.platform == "darwin" else systemd().encode())
    if sys.platform == "darwin":
        for _ in range(20):  # launchd needs a moment to forget the last one
            done = tell("launchctl", "bootstrap", f"gui/{os.getuid()}", str(place))
            if done.returncode == 0:
                return
            time.sleep(0.25)
    elif shutil.which("systemctl"):
        tell("loginctl", "enable-linger")
        tell("systemctl", "--user", "daemon-reload")
        done = tell("systemctl", "--user", "enable", "--now", LABEL)
        if done.returncode == 0:
            return
    else:
        raise SystemExit("There is no systemd here. Keep `telex serve` running with a tool of your own.")
    raise SystemExit(f"The background service did not start: {done.stderr.strip()}")


def start() -> None:
    halt()
    log().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        log().unlink(missing_ok=True)
    begin()
    for _ in range(READY * 4):
        if answers():
            print("Telex is running in the background.")
            return
        time.sleep(0.25)
    where = f"journalctl --user -u {LABEL}" if sys.platform == "linux" else log()
    raise SystemExit(f"Telex does not answer yet. Look here: {where}")


def forget() -> None:
    if WINDOWS:
        winreg: Any = importlib.import_module("winreg")

        with contextlib.suppress(FileNotFoundError), winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN) as key:
            winreg.DeleteValue(key, "Telex")
        return
    if sys.platform != "darwin" and shutil.which("systemctl"):
        tell("systemctl", "--user", "disable", LABEL)
    unit().unlink(missing_ok=True)


def stop() -> None:
    halt()
    forget()
    print("Telex is stopped and will not start by itself. `telex start` brings it back.")
