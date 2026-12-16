"""Account profile update command."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions

from tgcli import safety, transfer
from tgcli.errors import NotFoundError, PolicyError


async def set_profile(
    tg: Any,
    *,
    account: str,
    first_name: str | None = None,
    last_name: str | None = None,
    bio: str | None = None,
    username: str | None = None,
    clear_username: bool = False,
    photo: str | None = None,
) -> dict[str, Any]:
    """Update the active Telegram account's name, bio, username, or photo."""
    photo_path: Path | None = None
    if photo is not None:
        photo_path = Path(photo).expanduser()
        if not photo_path.is_file():
            raise NotFoundError(f"file not found: {photo}")
        photo_path = photo_path.resolve()

    fields = [
        name
        for name, value in (
            ("first_name", first_name),
            ("last_name", last_name),
            ("bio", bio),
            ("username", username),
            ("clear_username", clear_username or None),
            ("photo", photo),
        )
        if value is not None
    ]
    safety.append_audit("profile-set", account, {"fields": fields})

    async def _update_profile() -> list[str]:
        if first_name is None and last_name is None and bio is None:
            return []
        await tg(
            functions.account.UpdateProfileRequest(
                first_name=first_name, last_name=last_name, about=bio
            )
        )
        return [
            name
            for name, value in (
                ("first_name", first_name),
                ("last_name", last_name),
                ("bio", bio),
            )
            if value is not None
        ]

    async def _update_username() -> list[str]:
        if username is None and not clear_username:
            return []
        cleaned = "" if clear_username else (username or "").strip().lstrip("@")
        try:
            await tg(functions.account.UpdateUsernameRequest(username=cleaned))
            return ["username"]
        except telethon_errors.UsernameNotModifiedError:
            return []
        except (
            telethon_errors.UsernameOccupiedError,
            telethon_errors.UsernameInvalidError,
        ) as exc:
            raise PolicyError(str(exc)) from None

    async def _update_photo() -> list[str]:
        if photo_path is None:
            return []
        uploaded = await transfer.upload_parts(
            tg,
            photo_path,
            parallel=transfer.CLONE_TRANSFER_PARALLEL,
            file_name=photo_path.name,
        )
        await tg(functions.photos.UploadProfilePhotoRequest(file=uploaded))
        return ["photo"]

    profile_res, username_res, photo_res = await asyncio.gather(
        _update_profile(), _update_username(), _update_photo()
    )
    updated = [*profile_res, *username_res, *photo_res]
    safety.append_audit("profile-set-result", account, {"updated": updated})
    return {"updated": updated}
