"""The background service: launchd on a Mac, systemd on Linux, a program that starts with the login on Windows."""

import contextlib
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import call

LABEL = "telex"
WINDOWS = os.name == "nt"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
PAUSE = 30
READY = 90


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
    return plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [program(), "serve"], "EnvironmentVariables": places(), "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30, "ProcessType": "Background",
        "StandardOutPath": str(log()), "StandardErrorPath": str(log()),
    })  # fmt: skip


def systemd() -> str:
    there = "".join(f'Environment="{name}={value}"\n' for name, value in places().items())
    return f"""[Unit]
Description=Telex: your Telegram for AI agents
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


def halt() -> None:
    if WINDOWS:
        call.ask(["--leave"])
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
    while True:
        with log().open("ab") as out:
            done = subprocess.run([sys.executable, "-X", "utf8", "-m", "telex.call", "serve"], stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=out, creationflags=subprocess.CREATE_NO_WINDOW, check=False)  # fmt: skip
        if done.returncode == 0:
            return
        time.sleep(PAUSE)


def windowless() -> list[str]:
    return [str(Path(sys.executable).with_name("pythonw.exe")), "-X", "utf8", "-m", "telex.call", "serve", "--tended"]


def begin_on_windows() -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN) as key:
        winreg.SetValueEx(key, "Telex", 0, winreg.REG_SZ, subprocess.list2cmdline(windowless()))
    apart = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    none = subprocess.DEVNULL
    try:  # out of the job of the terminal, which may take everybody along when it closes
        subprocess.Popen(windowless(), stdin=none, stdout=none, stderr=none, creationflags=apart | subprocess.CREATE_BREAKAWAY_FROM_JOB)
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
        import winreg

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
