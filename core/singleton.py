"""Keeps a second copy of the launcher from running alongside the first.

Two MaestroLauncher processes pointed at the same .minecraft, each racing
core.installer.link_shared_data() on the same instance directory, is one
concrete way the FileAlreadyExistsException in the 2026-09-12 crash report
could happen -- installer.py is now safe under that race regardless, but
never letting two copies run in the first place removes the precondition
outright, not just one of its symptoms.

A named OS mutex rather than a lock file: Windows releases it the instant
the owning process exits, crash or not, so there is no stale lock left
behind to clean up by hand -- a real risk for a launcher that starts a
long-running game and can be killed from outside.
"""

from __future__ import annotations

import ctypes
import json
import logging
import threading
from pathlib import Path
from typing import Callable, Optional

from core import disk
from core.shortcut import is_instance_id

LOG = logging.getLogger("maestro.singleton")
_MUTEX_NAME = "Local\\MaestroLauncher-SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_EVENT_NAME = "Local\\MaestroLauncher-HandOver"
_EVENT_MODIFY_STATE = 0x0002
_INFINITE = 0xFFFFFFFF
REQUEST_FILE = "hand-over.json"

_handle: int | None = None  # kept alive for the process lifetime


def acquire() -> bool:
    """True if this process is the only one running.

    False means another instance already holds the mutex. Safe to call more
    than once -- only the first call does anything, and later calls just
    report that this process still holds it.
    """
    global _handle
    if _handle is not None:
        return True

    try:
        # use_last_error: ctypes saves GetLastError() right after the call.
        # Calling kernel32.GetLastError() separately afterwards reads whatever
        # the interpreter did in between, which can miss ALREADY_EXISTS and
        # let a second copy start.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        # Not Windows -- nothing here is enforceable, so don't pretend it is.
        return True

    from ctypes import wintypes

    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    last_error = ctypes.get_last_error()
    if not handle:
        # Could not even ask. Startup should not block over that.
        return True

    if last_error == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False

    _handle = handle
    return True


# -- handing a second start over to the first --------------------------------------


def _kernel32() -> ctypes.WinDLL:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    return kernel32


def hand_over(folder: Path, instance: Optional[str]) -> bool:
    """Ask the launcher that is already open to show itself, and to play ``instance``.

    False when nobody is listening: an older version, or one that is just closing.
    """
    try:
        kernel32 = _kernel32()
        event = kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, _EVENT_NAME)
        if not event:
            return False
        try:
            disk.write_json(folder / REQUEST_FILE, {"instance": instance})
            # This start came from a click, so only this process may hand the foreground on.
            ctypes.WinDLL("user32").AllowSetForegroundWindow(-1)
            return bool(kernel32.SetEvent(event))
        finally:
            kernel32.CloseHandle(event)
    except (AttributeError, OSError):
        return False


def listen(folder: Path, answer: Callable[[Optional[str]], None]) -> bool:
    """Call ``answer(instance or None)`` for every later start, for as long as this process lives."""
    if _handle is None:
        return False  # Only the launcher that holds the mutex answers.
    try:
        kernel32 = _kernel32()
        event = kernel32.CreateEventW(None, False, False, _EVENT_NAME)
    except (AttributeError, OSError):
        return False
    if not event:
        return False

    def wait() -> None:
        while kernel32.WaitForSingleObject(event, _INFINITE) == 0:
            try:
                answer(_take(folder / REQUEST_FILE))
            except Exception:  # noqa: BLE001 -- one bad request must not end the listening
                LOG.exception("Answering a second start failed")

    threading.Thread(target=wait, name="maestro-hand-over", daemon=True).start()
    return True


def _take(path: Path) -> Optional[str]:
    try:
        instance = json.loads(path.read_text(encoding="utf-8")).get("instance") if path.stat().st_size < 4096 else None
        path.unlink()
    except (OSError, ValueError, AttributeError):
        return None
    return instance if is_instance_id(instance) else None
