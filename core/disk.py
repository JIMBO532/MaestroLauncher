"""Files on real PCs: full drives, files held open by other programs, OneDrive.

No GUI and no login. ``explain`` turns an OSError into something a player can
act on; ``replace`` and ``rename`` wait out a virus scanner or OneDrive that
holds a file for a moment.
"""

from __future__ import annotations

import errno
import os
import time
from typing import Callable, Optional, Union

import requests

StrPath = Union[str, "os.PathLike[str]"]

_FULL = "The drive is full. Free up some space, then try again."
_IN_USE = "Another program has the file open. Close Minecraft and anything using this folder, then try again."
_REFUSED = (
    "Windows didn't allow it. Close Minecraft and anything using this folder, then try again. "
    "If it keeps happening, check that the folder isn't read-only and that antivirus isn't guarding it."
)
_ONEDRIVE = (
    "The file is in OneDrive and couldn't be fetched. Start OneDrive and check your internet "
    "connection, or choose a game folder outside OneDrive."
)
_GONE = "The drive isn't answering. Check that it is connected, then try again."
_LONG = "The folder's path is too long for Windows. Choose a game folder with a shorter path."
_DAMAGED = "Windows can't read or write this drive properly. Check the drive for errors, then try again."
_ANTIVIRUS = "Antivirus blocked the file. Check its history if you trust the file, then try again."

_WINDOWS = {
    39: _FULL, 112: _FULL, 1295: _FULL,
    32: _IN_USE, 33: _IN_USE, 1224: _IN_USE,
    5: _REFUSED, 19: _REFUSED,
    404: _ONEDRIVE, 426: _ONEDRIVE, **{code: _ONEDRIVE for code in range(362, 399)},
    15: _GONE, 21: _GONE, 55: _GONE, 64: _GONE, 433: _GONE, 1006: _GONE, 1117: _GONE, 1167: _GONE,
    206: _LONG,
    23: _DAMAGED, 1392: _DAMAGED, 1393: _DAMAGED,
    225: _ANTIVIRUS, 226: _ANTIVIRUS,
}
_POSIX = {
    errno.ENOSPC: _FULL, errno.EDQUOT: _FULL, errno.EACCES: _REFUSED, errno.EPERM: _REFUSED,
    errno.EROFS: _REFUSED, errno.ENAMETOOLONG: _LONG, errno.ENODEV: _GONE, errno.EIO: _DAMAGED,
}


def explain(exc: Optional[BaseException]) -> str:
    """What went wrong with a file and what to do, in one or two sentences."""
    seen: set[int] = set()
    first: Optional[OSError] = None
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and not isinstance(exc, requests.RequestException):
            known = _WINDOWS.get(getattr(exc, "winerror", None) or 0) or _POSIX.get(exc.errno or 0)
            if known:
                return known
            first = first or exc
        exc = exc.__cause__ or exc.__context__
    if first is not None and first.strerror:
        return f"Windows said: {first.strerror.rstrip('.')}."
    return "Close Minecraft and anything using this folder, then try again."


def is_full(exc: BaseException) -> bool:
    return explain(exc) == _FULL


def _patiently(action: Callable[[StrPath, StrPath], object], source: StrPath, target: StrPath, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    pause = 0.05
    while True:
        try:
            action(source, target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(pause)
        pause = min(0.25, pause * 1.5)


def replace(source: StrPath, target: StrPath, seconds: float = 1.0) -> None:
    """``os.replace`` that rides out a scanner, an indexer or OneDrive holding a file briefly."""
    _patiently(os.replace, source, target, seconds)


def rename(source: StrPath, target: StrPath, seconds: float = 1.0) -> None:
    """``os.rename`` with the same patience. Never replaces an existing ``target``."""
    _patiently(os.rename, source, target, seconds)
