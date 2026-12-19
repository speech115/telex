"""Stdlib-only session path resolution and flock probing (no asyncio/Telethon)."""

from __future__ import annotations

import fcntl
from pathlib import Path

from telex import keep
from telex.config import Account, validate_role_name
from telex.errors import ConfigError
from telex.state_paths import state_dir


def _role_stem(account: Account, role: str) -> str:
    """``<session>@<role>`` stem, reusing an on-disk casefold match when present."""
    validate_role_name(role)
    wanted = f"{account.session}@{role}".casefold()
    directory = state_dir() / "sessions"
    if directory.is_dir():
        for path in directory.glob("*.session"):
            if path.stem.casefold() == wanted:
                return path.stem
    return f"{account.session}@{role}"


def session_path(account: Account, role: str | None = None) -> Path:
    if role is None:
        stem = account.session
    else:
        stem = _role_stem(account, role)
    sessions_dir = state_dir() / "sessions"
    path = sessions_dir / f"{stem}.session"
    if path.resolve().parent != sessions_dir.resolve():
        raise ConfigError(
            f"session {stem!r} would resolve outside the sessions directory"
        )
    return path


def list_roles(account: Account) -> list[str]:
    """Role names authorized beside the primary, sorted case-insensitively."""
    directory = state_dir() / "sessions"
    if not directory.is_dir():
        return []
    prefix = f"{account.session}@".casefold()
    roles: list[str] = []
    for path in directory.glob("*.session"):
        stem = path.stem
        if stem.casefold().startswith(prefix) and "@" in stem:
            roles.append(stem.split("@", 1)[1])
    roles.sort(key=str.casefold)
    return roles


def role_session_files(account: Account) -> dict[str, list[Path]]:
    """Every role's `.session` paths, including orphaned `.session.bak` files."""
    directory = state_dir() / "sessions"
    if not directory.is_dir():
        return {}
    prefix = f"{account.session}@".casefold()
    spelling: dict[str, str] = {}
    found: dict[str, list[Path]] = {}
    files = [*directory.glob("*.session"), *directory.glob("*.session.bak")]
    for path in sorted(files):
        name = path.name.removesuffix(".bak")
        stem = name.removesuffix(".session")
        if not stem.casefold().startswith(prefix):
            continue
        role = spelling.setdefault(
            stem.split("@", 1)[1].casefold(), stem.split("@", 1)[1]
        )
        paths = found.setdefault(role, [])
        if directory / name not in paths:
            paths.append(directory / name)
    return dict(sorted(found.items(), key=lambda item: item[0].casefold()))


def session_label(account: Account, role: str | None = None) -> str:
    if role is None:
        return account.session
    return _role_stem(account, role)


def lock_file_held(lock_path: Path) -> bool | None:
    """Probe whether another process holds `lock_path` right now."""
    try:
        handle = lock_path.open("w")
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        handle.close()


def lock_held(session_file: Path) -> bool | None:
    """Probe whether another process holds this session's lock."""
    if not session_file.is_file():
        return False
    if keep.alive(session_file.stem.casefold()):
        return False
    return lock_file_held(session_file.with_suffix(".lock"))


def clear_dc_auth_keys(session_file: Path) -> None:
    """Delete any cached cross-DC auth keys belonging to `session_file`."""
    stem = session_file.name.removesuffix(".bak").removesuffix(".session").casefold()
    if not stem:
        return
    dc_dir = state_dir() / "dc_keys"
    if not dc_dir.is_dir():
        return
    for candidate in dc_dir.iterdir():
        if not candidate.is_file():
            continue
        name = candidate.name.casefold()
        if name == f"{stem}.json" or (
            name.startswith(f"{stem}-") and name.endswith(".json")
        ):
            candidate.unlink(missing_ok=True)
