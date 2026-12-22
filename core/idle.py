"""Whether anyone is at this PC, and whether they are looking at the launcher.

Plain Win32 calls, so this package still imports no GUI toolkit. The idle time is
the one screensavers use: it covers the whole desktop (including the game's own
window) and says only *when* the last input was, never what it was. Windows does
not count controllers there, so those are asked about separately.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from typing import Any, Callable, Optional


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]


def elapsed_ms(now: int, last: int) -> int:
    """Milliseconds between two 32-bit tick counts, which wrap every 49.7 days."""
    return (now - last) & 0xFFFFFFFF


def _desk_idle_seconds() -> Optional[float]:
    """Seconds since the last keyboard, mouse or touch input, or None."""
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


class _Gamepad(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_uint16), ("bLeftTrigger", ctypes.c_uint8), ("bRightTrigger", ctypes.c_uint8),
        ("sThumbLX", ctypes.c_int16), ("sThumbLY", ctypes.c_int16),
        ("sThumbRX", ctypes.c_int16), ("sThumbRY", ctypes.c_int16),
    ]

    def in_use(self) -> bool:
        """Anything pressed or pushed past the dead zones Microsoft documents.
        A worn stick reports small movements all by itself."""
        return bool(
            self.wButtons or max(self.bLeftTrigger, self.bRightTrigger) > 30
            or max(abs(self.sThumbLX), abs(self.sThumbLY)) > 7849
            or max(abs(self.sThumbRX), abs(self.sThumbRY)) > 8689
        )


class _GamepadState(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_uint32), ("Gamepad", _Gamepad)]


_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800


def _load_xinput(open_library: Optional[Callable[..., Any]] = None) -> Optional[Callable[..., int]]:
    """Windows' XInputGetState, or None where there is none."""
    if open_library is None:
        if sys.platform != "win32":
            return None
        open_library = ctypes.WinDLL
    for name in ("xinput1_4.dll", "xinput9_1_0.dll"):
        try:
            return open_library(name, winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32).XInputGetState
        except (OSError, AttributeError):
            continue
    return None


class Gamepads:
    """When an Xbox-style controller was last used, as far as repeated looks show.

    Windows keeps no such time, so this compares each look with the one before.
    """

    def __init__(
        self, load: Callable[[], Optional[Callable[..., int]]] = _load_xinput,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load, self._clock = load, clock
        self._lock = threading.Lock()
        self._loaded = False
        self._get_state: Optional[Callable[..., int]] = None
        self._packets: dict[int, int] = {}
        self._used_at: Optional[float] = None

    def idle_seconds(self) -> Optional[float]:
        """Seconds since a controller was seen in use, or None if none ever was."""
        with self._lock:
            if not self._loaded:
                self._loaded, self._get_state = True, self._load()
            if self._get_state is not None:
                try:
                    self._look(self._get_state)
                except (OSError, ctypes.ArgumentError):
                    self._get_state = None
            return None if self._used_at is None else self._clock() - self._used_at

    def _look(self, get_state: Callable[..., int]) -> None:
        for slot in range(4):
            state = _GamepadState()
            if get_state(slot, ctypes.byref(state)) != 0:
                self._packets.pop(slot, None)
                continue
            before = self._packets.get(slot)
            self._packets[slot] = state.dwPacketNumber
            # Changed as well as pressed: something resting on a button is nobody.
            if before is not None and before != state.dwPacketNumber and state.Gamepad.in_use():
                self._used_at = self._clock()


_GAMEPADS = Gamepads()


def idle_seconds() -> Optional[float]:
    """Seconds since anyone used this PC, or None when Windows cannot say."""
    desk, gamepad = _desk_idle_seconds(), _GAMEPADS.idle_seconds()
    return desk if desk is None or gamepad is None else min(desk, gamepad)


def in_front() -> bool:
    """Whether the window being used right now belongs to this process."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        owner = ctypes.c_uint32()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(user32.GetForegroundWindow()), ctypes.byref(owner))
        return owner.value == os.getpid()
    except (OSError, AttributeError):
        return False
