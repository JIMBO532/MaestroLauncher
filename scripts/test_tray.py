"""The icon beside the clock, with a real window: closing hides it, Open brings it back, Quit ends everything.

Run with python -B scripts/test_tray.py on Windows. A small window shows for a few seconds.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
_TEMP = tempfile.TemporaryDirectory(prefix="maestro-tray-", ignore_cleanup_errors=True)
os.environ["APPDATA"] = os.environ["LOCALAPPDATA"] = _TEMP.name
logging.getLogger("maestro").addHandler(logging.NullHandler())

import webview  # noqa: E402

from gui_web import api_options, app, tray  # noqa: E402

failures: list[str] = []


def check(label: str, condition: object) -> None:
    print(("PASS " if condition else "FAIL ") + label, flush=True)
    if not condition:
        failures.append(label)


def wait(condition, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    return bool(condition())


def main() -> int:
    if os.name != "nt":
        print("Windows only")
        return 0
    api = app.Api()
    window = webview.create_window("Tray test", html="<p>Tray test</p>", width=320, height=200)
    api._window = window
    told: list[tuple] = []
    icon = api._tray = tray.Tray(window, lambda: app._bring_forward(window), api._quit, api._tray_status)
    icon.notify = lambda *text: told.append(text)  # No real notification from a test run.
    window.events.closing += api._closing
    window.events.closed += icon.close
    window.events.closed += api._options_stop
    ended = threading.Event()

    def close_button() -> None:
        from System import Action
        window.native.BeginInvoke(Action(window.native.Close))

    def visible() -> bool:
        return bool(ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(window.native.Handle.ToInt64())))

    def scenario() -> None:
        try:
            window.events.loaded.wait(20)
            wait(visible)
            api._options_start()
            check("no icon until it is chosen", not icon.kept and api._closing() is None)
            check("chosen", api.options_set("tray", True)["options"]["tray"] and wait(lambda: icon.kept))
            menu = icon._icon.ContextMenuStrip.Items
            check("its menu", [str(menu[0].Text), str(menu[3].Text)] == ["Open", "Quit"] and not menu[1].Enabled)
            close_button()
            check("the close button hides the window", wait(lambda: not visible()) and wait(lambda: told))
            time.sleep(0.3)
            check("and the launcher lives on", not ended.is_set() and window in webview.windows)
            app._bring_forward(window)
            check("Open brings it back", wait(visible))
            close_button()
            check("again", wait(lambda: not visible()))
            check("explained only once", len(told) == 1)
            app._bring_forward(window)
            wait(visible)
            real, api_options._windows_is_closing = api_options._windows_is_closing, lambda: True
            check("Windows signing out is never held up", api._closing() is None)
            api_options._windows_is_closing = real
            check("which is not happening now", real() is False)
            send = ctypes.WinDLL("user32").SendMessageW
            send.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
            may_end = send(window.native.Handle.ToInt64(), 0x0011, 0, 1)  # WM_QUERYENDSESSION, as an installer sends it.
            time.sleep(0.3)
            check("an installer that asks is told yes", may_end == 1 and visible())
            icon._remove, broken = (lambda: None), icon._remove
            icon._icon, kept = None, icon._icon
            check("no icon, no hiding", api._closing() is None)
            icon._icon, icon._remove = kept, broken
            close_button()
            wait(lambda: not visible())
        except Exception as exc:  # noqa: BLE001
            check(f"the test itself: {exc!r}", False)
        finally:
            api._quit()

    webview.start(scenario)
    ended.set()
    check("Quit ends it, also while hidden", True)
    check("the icon is gone", icon._icon is None)
    time.sleep(0.3)
    left = [t.name for t in threading.enumerate() if not t.daemon and t is not threading.main_thread()]
    check(f"nothing is left running {left}", not left)
    print("FAILED" if failures else "PASSED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
