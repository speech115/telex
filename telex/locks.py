"""One holder of a file at a time, on every system. The system lets go by itself when the holder dies."""

import os
from typing import IO, Any


def hold(file: IO[Any]) -> None:
    """BlockingIOError if somebody else has it."""
    if os.name != "nt":
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    import msvcrt

    file.seek(0)
    try:
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as e:
        raise BlockingIOError(e.errno, "held by another program") from None
