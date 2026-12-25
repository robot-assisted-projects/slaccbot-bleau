"""Coordinate a brief deployment handoff through the bot's private tmpfs."""

import fcntl
from pathlib import Path

LOCK = Path("/tmp/bleau-work.lock")
CONNECTED = Path("/tmp/bleau-connected")


def claim():
    """Each dispatch and queued job holds its own shared lock until finished."""
    handle = LOCK.open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_SH)
    except BaseException:
        handle.close()
        raise
    return handle


def connected(online):
    if online:
        CONNECTED.touch()
    else:
        CONNECTED.unlink(missing_ok=True)
