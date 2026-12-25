"""Where the window goes: remembered, always on a screen that exists, never too big.

Sizes are logical pixels (what pywebview takes), screen edges are what Windows
reports. At 200% scaling a Full HD screen is only 960x540 logical pixels, less
than the page is laid out for, so there the page is zoomed out to fit.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from typing import Callable, Optional, Sequence

LOG = logging.getLogger("maestro")

SIZE = (1280, 760)
MIN_SIZE = (1024, 640)
# What is left inside a MIN_SIZE window once Windows has drawn its title bar and edges.
PAGE_SIZE = (1008, 600)
# This much of the title bar has to be on a screen for someone to take hold of it.
_GRIP = (120, 24)

Edges = tuple[int, int, int, int]  # left, top, right, bottom, without the taskbar


def fit(saved: object, screens: Sequence[Edges], scale: float = 1.0) -> dict:
    """``create_window`` arguments for a window that is all on one of ``screens``.

    ``screens`` starts with the main one. ``saved`` is what ``read`` returned
    last time, or anything at all.
    """
    old = saved if isinstance(saved, dict) else {}

    def number(key: str, low: int, high: int) -> Optional[int]:
        value = old.get(key)
        return int(value) if type(value) in (int, float) and low <= value <= high else None

    size = [number("width", 200, 20000) or SIZE[0], number("height", 200, 20000) or SIZE[1]]
    x, y = number("x", -100000, 100000), number("y", -100000, 100000)
    result: dict = {"width": size[0], "height": size[1], "min_size": MIN_SIZE}
    if old.get("maximized") is True:
        result["maximized"] = True
    if not screens:
        return result

    screen = None
    if x is not None and y is not None:
        def grip(edges: Edges) -> tuple[int, int]:
            left, top, right, bottom = edges
            return (min(x + round(size[0] * scale), right) - max(x, left),
                    min(y + round(40 * scale), bottom) - max(y, top))

        reachable = [edges for edges in screens if grip(edges)[0] >= _GRIP[0] and grip(edges)[1] >= _GRIP[1]]
        screen = max(reachable, key=lambda edges: grip(edges)[0], default=None)
    placed = screen is not None
    left, top, right, bottom = screen or screens[0]
    room = (int((right - left) / scale), int((bottom - top) / scale))
    result["min_size"] = (min(MIN_SIZE[0], room[0]), min(MIN_SIZE[1], room[1]))
    result["width"] = max(result["min_size"][0], min(size[0], room[0]))
    result["height"] = max(result["min_size"][1], min(size[1], room[1]))
    if placed:
        assert x is not None and y is not None
        result["x"] = round(max(left, min(x, right - round(result["width"] * scale))) / scale)
        result["y"] = round(max(top, min(y, bottom - round(result["height"] * scale))) / scale)
    return result


def zoom(width: float, height: float) -> float:
    """How far to zoom out so a page area this small still holds the whole layout."""
    if width <= 0 or height <= 0:
        return 1.0
    return round(max(0.5, min(1.0, width / PAGE_SIZE[0], height / PAGE_SIZE[1])), 3)


# --- Windows ------------------------------------------------------------------


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT), ("work", wintypes.RECT),
                ("flags", wintypes.DWORD)]


class _Placement(ctypes.Structure):
    _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("show", wintypes.UINT),
                ("minimum", wintypes.POINT), ("maximum", wintypes.POINT), ("normal", wintypes.RECT)]


def screens() -> tuple[list[Edges], float]:
    """Every screen without its taskbar, the main one first, and Windows' scaling."""
    if sys.platform != "win32":
        return [], 1.0
    try:
        user32 = ctypes.WinDLL("user32")
        user32.SetProcessDPIAware()  # pywebview does this later; the numbers must match its.
        found: list[tuple[bool, Edges]] = []
        kind = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                  ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
        user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), kind, wintypes.LPARAM]

        def visit(handle: int, _dc: object, _rect: object, _data: int) -> bool:
            info = _MonitorInfo(size=ctypes.sizeof(_MonitorInfo))
            if user32.GetMonitorInfoW(handle, ctypes.byref(info)):
                work = info.work
                if work.right > work.left and work.bottom > work.top:
                    found.append((bool(info.flags & 1), (work.left, work.top, work.right, work.bottom)))
            return True

        user32.EnumDisplayMonitors(None, None, kind(visit), 0)
        scale = max(1.0, user32.GetDpiForSystem() / 96)
        return [edges for main, edges in sorted(found, key=lambda entry: not entry[0])], scale
    except (OSError, AttributeError):
        LOG.exception("Could not look at the screens")
        return [], 1.0


def read(handle: int) -> Optional[dict]:
    """Where a window is now, for ``fit`` next time."""
    try:
        user32 = ctypes.WinDLL("user32")
        user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(_Placement)]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetDpiForWindow.argtypes = user32.IsZoomed.argtypes = user32.IsIconic.argtypes = [wintypes.HWND]
        placement = _Placement(length=ctypes.sizeof(_Placement))
        if not user32.GetWindowPlacement(handle, ctypes.byref(placement)):
            return None
        maximized = bool(user32.IsZoomed(handle)) or bool(user32.IsIconic(handle) and placement.flags & 2)
        rect = placement.normal
        if not maximized and not user32.IsIconic(handle):
            user32.GetWindowRect(handle, ctypes.byref(rect))
        scale = max(1.0, user32.GetDpiForWindow(handle) / 96)
        width, height = round((rect.right - rect.left) / scale), round((rect.bottom - rect.top) / scale)
        if width < 200 or height < 200:
            return None
        return {"x": rect.left, "y": rect.top, "width": width, "height": height, "maximized": maximized}
    except (OSError, AttributeError):
        return None


def paint_frame(handle: int, color: str) -> bool:
    """Give the title bar and the edge of a window ``color``. Windows 10 only knows a dark title bar."""
    try:
        paint = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
        paint.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.POINTER(ctypes.c_uint), wintypes.DWORD]
        red, green, blue = bytes.fromhex(color.lstrip("#"))
        done = [paint(handle, what, ctypes.byref(ctypes.c_uint(value)), 4) for what, value in (
            (20, 1),  # DWMWA_USE_IMMERSIVE_DARK_MODE: light text and buttons
            (34, blue << 16 | green << 8 | red),  # DWMWA_BORDER_COLOR
            (35, blue << 16 | green << 8 | red),  # DWMWA_CAPTION_COLOR
        )]
        return not any(done)
    except (OSError, AttributeError):
        return False


def keep_frame(window: object, color: str) -> None:
    """The page is always dark, so its frame is too, also when Windows is in light mode."""

    def apply() -> None:
        try:
            native = window.native  # type: ignore[attr-defined]
            handle = int(native.Handle.ToInt64())
            # pywebview goes back to Windows' colors whenever a Windows setting changes.
            native.update_title_bar_theme = lambda: paint_frame(handle, color)
            paint_frame(handle, color)
        except Exception:  # noqa: BLE001 -- only looks
            LOG.debug("Could not color the frame", exc_info=True)

    window.events.before_show += apply  # type: ignore[attr-defined]
    window.events.shown += apply  # type: ignore[attr-defined]


def keep_page_whole(window: object) -> None:
    """Zoom the page out whenever the window is smaller than its layout."""

    def apply() -> None:
        try:
            from System import Action  # pythonnet, there once the window is

            native = window.native  # type: ignore[attr-defined]
            view = native.browser.webview

            def on_ui_thread() -> None:
                size = view.ClientSize
                wanted = zoom(size.Width / native._scale, size.Height / native._scale)
                if abs(view.ZoomFactor - wanted) > 0.004 and (wanted < 1 or getattr(window, "_maestro_zoomed", False)):
                    view.ZoomFactor = wanted
                window._maestro_zoomed = wanted < 1  # type: ignore[attr-defined]

            native.BeginInvoke(Action(on_ui_thread))
        except Exception:  # noqa: BLE001 -- a page at its normal size is still usable
            LOG.debug("Could not zoom the page", exc_info=True)

    window.events.loaded += apply  # type: ignore[attr-defined]
    window.events.resized += lambda *_size: apply()  # type: ignore[attr-defined]


def remember(window: object, save: Callable[[dict], None]) -> None:
    """Call ``save`` with the window's place when it closes."""

    def closing() -> None:
        try:
            place = read(int(window.native.Handle.ToInt64()))  # type: ignore[attr-defined]
            if place:
                save(place)
        except Exception:  # noqa: BLE001 -- never a reason not to close
            LOG.debug("Could not remember the window", exc_info=True)

    window.events.closing += closing  # type: ignore[attr-defined]
