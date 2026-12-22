"""How long since anyone touched this PC's keyboard or mouse.

Uses the Win32 call screensavers use, so it covers the whole desktop (including
the game's own window) without this package importing any GUI toolkit. It reports
only *when* the last input was, never what it was.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Optional


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]


def elapsed_ms(now: int, last: int) -> int:
    """Milliseconds between two 32-bit tick counts, which wrap every 49.7 days."""
    return (now - last) & 0xFFFFFFFF


def idle_seconds() -> Optional[float]:
    """Seconds since the last input, or None when Windows cannot say."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32")
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetTickCount.restype = ctypes.c_uint32
        info = _LastInputInfo(ctypes.sizeof(_LastInputInfo), 0)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        return elapsed_ms(kernel32.GetTickCount(), info.dwTime) / 1000.0
    except (OSError, AttributeError):
        return None
