"""Native dialogs owned by the launcher window.

pywebview's winforms ``create_confirmation_dialog`` calls
``MessageBox.Show`` with no owner from whatever thread asked. From a worker
that means the box belongs to nothing: it can open behind the launcher and
does not block clicks on it. :func:`confirm` shows the same OK/Cancel box
through Win32 ``MessageBoxW`` with the launcher's HWND as owner, so the
launcher is disabled while it is open and the box sits above it.

The HWND is found with ``EnumWindows`` (our pid + window title), never by
touching the WinForms form, so nothing is marshalled onto the UI thread and
this is safe to call from any thread, including during window creation.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import webview

LOG = logging.getLogger(__name__)

_IS_WINDOWS = sys.platform == "win32"

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

MB_OKCANCEL = 0x00000001
MB_ICONWARNING = 0x00000030
MB_SETFOREGROUND = 0x00010000
IDOK = 1
FLASHW_TRAY = 0x00000002
FLASHW_TIMERNOFG = 0x0000000C
GW_OWNER = 4

# How long to wait for the window to be shown before giving up on an owner.
_SHOWN_TIMEOUT = 15.0

_hwnd_cache: dict[str, int] = {}

if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_EnumWindowsProc, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    _user32.MessageBoxW.restype = ctypes.c_int

    class _FlashInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
            ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD),
        ]

    _user32.FlashWindowEx.argtypes = [ctypes.POINTER(_FlashInfo)]
    _user32.FlashWindowEx.restype = wintypes.BOOL


def _window_text(hwnd: int) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _top_level_windows() -> list[int]:
    """Visible, unowned top-level windows belonging to this process."""
    pid = os.getpid()
    found: list[int] = []

    def visit(hwnd: int, _lparam: int) -> bool:
        owner_pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if (
            owner_pid.value == pid
            and _user32.IsWindowVisible(hwnd)
            and not _user32.GetWindow(hwnd, GW_OWNER)
        ):
            found.append(int(hwnd))
        return True

    _user32.EnumWindows(_EnumWindowsProc(visit), 0)
    return found


def find_hwnd(window: "webview.Window") -> int | None:
    """The launcher's top-level HWND, or None if it cannot be identified.

    Pure Win32: matches our pid and the window's title, falling back to the
    only WinForms top-level window we own. Cached per window uid while the
    handle stays valid.
    """
    if not _IS_WINDOWS:
        return None
    uid = getattr(window, "uid", "") or ""
    cached = _hwnd_cache.get(uid)
    if cached and _user32.IsWindow(cached):
        return cached

    candidates = _top_level_windows()
    title = getattr(window, "title", None)
    hwnd: int | None = None
    if title:
        titled = [h for h in candidates if _window_text(h) == title]
        if titled:
            hwnd = titled[0]
    if hwnd is None:
        forms = [h for h in candidates if _class_name(h).startswith("WindowsForms10.")]
        if len(forms) == 1:
            hwnd = forms[0]
    if hwnd is not None:
        _hwnd_cache[uid] = hwnd
    return hwnd


def flash(window: "webview.Window") -> None:
    """Blink the launcher's taskbar button until it is looked at.

    Never takes the focus: whoever is typing or playing is not interrupted.
    """
    hwnd = find_hwnd(window)
    if hwnd is not None:
        info = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, FLASHW_TRAY | FLASHW_TIMERNOFG, 0, 0)
        _user32.FlashWindowEx(ctypes.byref(info))


def chime() -> None:
    """Play Windows' own notification sound once, without waiting for it.

    A game in fullscreen covers everything else, the taskbar and Windows'
    notifications included. Silent when the player's sound scheme is.
    """
    if winsound is None:
        return
    try:
        winsound.PlaySound("Notification.Default", winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except RuntimeError:
        LOG.info("The notification sound could not be played.")


def confirm(window: "webview.Window", title: str, message: str) -> bool:
    """Ask OK/Cancel in a box owned by ``window``. True only for OK.

    Blocks the calling thread until answered; call it from a worker or a
    js_api call. Falls back to pywebview's own (unowned) dialog off Windows
    or when the launcher's HWND cannot be found.
    """
    hwnd: int | None = None
    if _IS_WINDOWS:
        shown = getattr(getattr(window, "events", None), "shown", None)
        if shown is not None:
            shown.wait(_SHOWN_TIMEOUT)
        hwnd = find_hwnd(window)
    if hwnd is None:
        if _IS_WINDOWS:
            LOG.warning("Launcher HWND not found; using pywebview's unowned dialog")
        return bool(window.create_confirmation_dialog(title, message))
    flags = MB_OKCANCEL | MB_ICONWARNING | MB_SETFOREGROUND
    result = _user32.MessageBoxW(hwnd, message, title, flags)
    if result == 0:
        raise OSError(ctypes.get_last_error(), "MessageBoxW failed")
    return result == IDOK
