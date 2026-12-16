"""Read-only environment and session health checks."""

import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tgcli import keep, safety, session_paths, state_paths
from tgcli.commands import status as status_cmd
from tgcli.config import Config, default_config_path, resolve_account
from tgcli.output import note


def _writable(directory: Path) -> bool:
    probe = directory / ".doctor-probe"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with probe.open("w"):
            pass
    except OSError:
        return False
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    return True


def _mode_ok(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return True
    return not bool(mode & (stat.S_IRWXG | stat.S_IRWXO))


def _audit_perms_ok() -> bool:
    path = safety.audit_path()
    if not path.exists():
        return True
    return _mode_ok(path)


def _config_perms_ok() -> bool:
    """`load_config` already tried to tighten it; this reports a failure."""
    return _mode_ok(default_config_path())


def _session_perms_ok(session_file: Path) -> bool:
    """Missing files are ok; a loose .session or .session.bak is not."""
    backup = Path(str(session_file) + ".bak")
    return _mode_ok(session_file) and _mode_ok(backup)


def _state_writable() -> bool:
    try:
        return _writable(state_paths.ensure_state_dir())
    except OSError:
        return False


def _dir_size(path: str) -> int:
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _state_size() -> int:
    root = state_paths.state_dir()
    if not root.exists():
        return 0
    return _dir_size(str(root))


def _telethon_version() -> str:
    loaded = sys.modules.get("telethon")
    if loaded is not None and hasattr(loaded, "__version__"):
        return str(loaded.__version__)
    import importlib.metadata

    try:
        return importlib.metadata.version("telethon")
    except importlib.metadata.PackageNotFoundError:
        import telethon

        return str(telethon.__version__)


def _runtime_fingerprint() -> dict[str, str]:
    """Identify the interpreter and Telethon build running this command."""
    return {
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "telethon": _telethon_version(),
        "aes": _aes_backend(),
    }


def _has_libssl_ige() -> bool:
    import ctypes
    import ctypes.util
    import platform

    lib: str | None = None
    if sys.platform == "darwin":
        release = platform.mac_ver()[0]
        parts = [int(p) for p in release.split(".") if p.isdigit()]
        if len(parts) < 2:
            return False
        if parts[0] > 10 or (parts[0] == 10 and parts[1] > 14):
            lib = (
                ctypes.util.find_library("libssl.46")
                or ctypes.util.find_library("libssl.44")
                or ctypes.util.find_library("libssl.42")
            )
        else:
            lib = ctypes.util.find_library("ssl")
    else:
        lib = ctypes.util.find_library("ssl")
    if not lib:
        return False
    try:
        loaded = ctypes.cdll.LoadLibrary(lib)
    except OSError:
        return False
    return hasattr(loaded, "AES_ige_encrypt")


def _aes_backend() -> str:
    """The AES-IGE backend Telethon picked: cryptg, then OpenSSL, then pyaes.

    pyaes is pure Python and about 150x slower than cryptg on large media;
    `uv sync --extra fast` installs cryptg.
    """
    loaded_aes = sys.modules.get("telethon.crypto.aes")
    if loaded_aes is None:
        import importlib.util

        if importlib.util.find_spec("cryptg") is not None:
            return "cryptg"
        return "libssl" if _has_libssl_ige() else "pyaes"
    if loaded_aes.cryptg is not None:
        return "cryptg"
    if loaded_aes.libssl.decrypt_ige:
        return "libssl"
    return "pyaes"


def _lock_free(session_file: Path) -> bool:
    loaded_session = sys.modules.get("tgcli.session")
    if loaded_session is not None:
        return bool(loaded_session.lock_free(session_file))
    return session_paths.lock_held(session_file) is False


def _shared_env_checks() -> dict[str, Any]:
    return {
        "state_writable": _state_writable(),
        "audit_perms_ok": _audit_perms_ok(),
        "config_perms_ok": _config_perms_ok(),
        "state_size": _state_size(),
    }


def _local_ok(checks: dict) -> bool:
    for key, value in checks.items():
        if key in ("error", "authorized", "state_size"):
            continue
        if value is False:
            return False
    return True


def _check_role_offline(account, role: str) -> dict:
    session_file = session_paths.session_path(account, role=role)
    has_session_file = session_file.is_file()
    checks: dict = {
        "session_file": has_session_file,
        "lock_free": has_session_file and _lock_free(session_file),
        "session_perms_ok": _session_perms_ok(session_file),
        "authorized": None,
    }
    return {
        "name": role,
        "session": str(session_file),
        "checks": checks,
        "user": None,
        "ok": _local_ok(checks),
    }


async def _check_role(account, role: str, *, connect: bool) -> dict:
    if not connect:
        return _check_role_offline(account, role)
    from tgcli import session

    session_file = session_paths.session_path(account, role=role)
    has_session_file = session_file.is_file()
    checks: dict = {
        "session_file": has_session_file,
        "lock_free": has_session_file and _lock_free(session_file),
        "session_perms_ok": _session_perms_ok(session_file),
        "authorized": False,
    }
    user = None
    if checks["session_file"] and checks["lock_free"]:
        try:
            async with session.client(account, role=role) as tg:
                me = await tg.get_me()
                checks["authorized"] = me is not None
                if me is not None:
                    user = {
                        "id": getattr(me, "id", None),
                        "username": getattr(me, "username", None),
                        "name": getattr(me, "first_name", None),
                    }
        except Exception as exc:
            checks["error"] = str(exc)
    ok = _local_ok(checks) and bool(checks["authorized"])
    return {
        "name": role,
        "session": str(session_file),
        "checks": checks,
        "user": user,
        "ok": ok,
    }


def _check_account_offline(account, shared: dict[str, Any] | None = None) -> dict:
    env_checks = shared if shared is not None else _shared_env_checks()
    session_file = session_paths.session_path(account)
    has_session_file = session_file.is_file()
    checks: dict = {
        "session_file": has_session_file,
        "lock_free": has_session_file and _lock_free(session_file),
        "state_writable": env_checks["state_writable"],
        "audit_perms_ok": env_checks["audit_perms_ok"],
        "config_perms_ok": env_checks["config_perms_ok"],
        "session_perms_ok": _session_perms_ok(session_file),
        "state_size": env_checks["state_size"],
        "authorized": None,
    }
    roles = [
        _check_role_offline(account, role) for role in session_paths.list_roles(account)
    ]
    ok = _local_ok(checks) and all(role["ok"] for role in roles)
    return {
        "alias": account.alias,
        "session": str(session_file),
        "checks": checks,
        "user": None,
        "roles": roles,
        "ok": ok,
    }


async def check_account(
    account, *, connect: bool = False, shared: dict[str, Any] | None = None
) -> dict:
    if not connect:
        return _check_account_offline(account, shared=shared)
    from tgcli import session

    env_checks = shared if shared is not None else _shared_env_checks()
    session_file = session_paths.session_path(account)
    has_session_file = session_file.is_file()
    checks: dict = {
        "session_file": has_session_file,
        "lock_free": has_session_file and _lock_free(session_file),
        "state_writable": env_checks["state_writable"],
        "audit_perms_ok": env_checks["audit_perms_ok"],
        "config_perms_ok": env_checks["config_perms_ok"],
        "session_perms_ok": _session_perms_ok(session_file),
        "state_size": env_checks["state_size"],
        "authorized": False,
    }
    user = None
    if checks["session_file"] and checks["lock_free"]:
        try:
            async with session.client(account) as tg:
                me = await tg.get_me()
                checks["authorized"] = me is not None
                if me is not None:
                    user = {
                        "id": getattr(me, "id", None),
                        "username": getattr(me, "username", None),
                        "name": getattr(me, "first_name", None),
                    }
        except Exception as exc:
            checks["error"] = str(exc)
    roles = [
        await _check_role(account, role, connect=True)
        for role in session_paths.list_roles(account)
    ]
    ok = (
        _local_ok(checks)
        and all(role["ok"] for role in roles)
        and bool(checks["authorized"])
    )
    return {
        "alias": account.alias,
        "session": str(session_file),
        "checks": checks,
        "user": user,
        "roles": roles,
        "ok": ok,
    }


def _finalize_reports(
    reports: list[dict], config: Config, daemon_info: dict[str, Any]
) -> dict:
    if not reports:
        note("no Telegram account is set up yet; run: tg setup")
    for report in reports:
        if not report["checks"]["session_file"]:
            note(
                f"account {report['alias']!r} is not logged in; "
                f"run: tg setup {report['alias']}"
            )
        if report["degraded"]:
            note(
                f"warning: account {report['alias']!r} fast-path degraded: "
                + ", ".join(report["degraded"])
            )
    runtime = _runtime_fingerprint()
    top_degraded = sorted({reason for r in reports for reason in r["degraded"]})
    if runtime["aes"] == "pyaes":
        top_degraded.append("aes_slow:pyaes")
    if not daemon_info["alive"] and daemon_info["health"] is not None:
        top_degraded.append("daemon_stale_heartbeat")
    return {
        "runtime": runtime,
        "archive_mode": config.archive_mode,
        "accounts": reports,
        "degraded": top_degraded,
        "ok": all(report["ok"] for report in reports),
    }


def run_offline(
    config: Config, alias: str | None = None, *, readonly: bool = False
) -> dict:
    accounts = (
        [resolve_account(config, alias)] if alias else list(config.accounts.values())
    )
    now = datetime.now(UTC)
    daemon_info = status_cmd._daemon_summary()
    shared = _shared_env_checks()
    reports = []
    for account in accounts:
        report = _check_account_offline(account, shared=shared)
        listener_live = keep.listener_alive(keep.key(account.session, None))
        archive = status_cmd._archive_summary(
            account.alias, config, now, listener_live=listener_live
        )
        report["degraded"] = status_cmd.account_degraded(
            account.alias,
            archive,
            config,
            daemon_info,
            listener_live=listener_live,
            now=now,
        )
        reports.append(report)
    return _finalize_reports(reports, config, daemon_info)


async def run(
    config: Config,
    alias: str | None = None,
    *,
    connect: bool = False,
    readonly: bool = False,
) -> dict:
    if not connect:
        return run_offline(config, alias, readonly=readonly)
    accounts = (
        [resolve_account(config, alias)] if alias else list(config.accounts.values())
    )
    now = datetime.now(UTC)
    daemon_info = status_cmd._daemon_summary()
    shared = _shared_env_checks()
    reports = []
    for account in accounts:
        report = await check_account(account, connect=True, shared=shared)
        listener_live = keep.listener_alive(keep.key(account.session, None))
        archive = status_cmd._archive_summary(
            account.alias, config, now, listener_live=listener_live
        )
        report["degraded"] = status_cmd.account_degraded(
            account.alias,
            archive,
            config,
            daemon_info,
            listener_live=listener_live,
            now=now,
        )
        reports.append(report)
    return _finalize_reports(reports, config, daemon_info)
