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

_MUTEX_NAME = "Local\\MaestroLauncher-SingleInstance"
_ERROR_ALREADY_EXISTS = 183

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
