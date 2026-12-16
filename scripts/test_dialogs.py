"""Manual test for gui_web/dialogs.py: is the confirm box owned by the launcher?

Opens a real pywebview window, calls ``dialogs.confirm`` from a worker thread
and, while the box is open, checks with Win32 that it is owned by the launcher
HWND, that the launcher is disabled, and that the box is in front of it. Then
presses OK / Cancel by posting WM_COMMAND to the box and checks the result.

The same checks run against pywebview's own ``create_confirmation_dialog`` as
a BASELINE (expected to show no owner -- the bug), and against the folder /
open-file pickers (``create_file_dialog``) to see whether they are owned.

    python scripts/test_dialogs.py

Windows only. Exits 0 when every check passes, 1 otherwise, 2 on watchdog.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import webview  # noqa: E402

from gui_web import dialogs  # noqa: E402

WATCHDOG_SECONDS = 8 * 60
TITLE = f"MaestroDialogTest-{os.getpid()}"

WM_COMMAND = 0x0111
WM_CLOSE = 0x0010
IDOK = 1
IDCANCEL = 2
GW_OWNER = 4
GW_HWNDNEXT = 2

user32 = ctypes.WinDLL("user32", use_last_error=True)
EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.IsWindowEnabled.argtypes = [wintypes.HWND]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

counts = {"pass": 0, "fail": 0}
baseline: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    counts["pass" if ok else "fail"] += 1
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  -- ' + detail) if detail else ''}", flush=True)


def observe(name: str, value: Any) -> None:
    line = f"  BASE  {name}: {value}"
    baseline.append(line)
    print(line, flush=True)


def text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def cls(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def dialog_windows() -> list[int]:
    """Visible #32770 dialog windows of this process."""
    pid = os.getpid()
    out: list[int] = []

    def visit(hwnd: int, _l: int) -> bool:
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd) and cls(hwnd) == "#32770":
            out.append(int(hwnd))
        return True

    user32.EnumWindows(EnumProc(visit), 0)
    return out


def wait_for_dialog(title: str | None, timeout: float = 15.0) -> int | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for h in dialog_windows():
            if title is None or text(h) == title:
                return h
        time.sleep(0.1)
    return None


def above_in_zorder(box: int, launcher: int) -> bool:
    h = user32.GetWindow(box, GW_HWNDNEXT)
    while h:
        if int(h) == launcher:
            return True
        h = user32.GetWindow(h, GW_HWNDNEXT)
    return False


def run_in_worker(fn: Callable[[], Any]) -> tuple[threading.Thread, dict]:
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, box


def owner_checks(label: str, box: int, launcher: int, record: Callable[..., None]) -> None:
    owner = int(user32.GetWindow(box, GW_OWNER) or 0)
    fg = int(user32.GetForegroundWindow() or 0)
    if record is check:
        check(f"{label}: owner is launcher", owner == launcher, f"owner={owner:#x} launcher={launcher:#x}")
        check(f"{label}: launcher disabled", not user32.IsWindowEnabled(launcher))
        check(
            f"{label}: box foreground or above launcher",
            fg == box or above_in_zorder(box, launcher),
            f"foreground={'box' if fg == box else hex(fg)}",
        )
    else:
        observe(f"{label}: owner", f"{owner:#x} (launcher {launcher:#x})")
        observe(f"{label}: launcher enabled", bool(user32.IsWindowEnabled(launcher)))
        observe(f"{label}: box is foreground", fg == box)
        observe(f"{label}: box above launcher", above_in_zorder(box, launcher))


def press(box: int, button: int) -> None:
    user32.PostMessageW(box, WM_COMMAND, button, 0)


def confirm_round(label: str, fn: Callable[[], Any], title: str, button: int,
                  expected: bool, launcher: int, record: Callable[..., None]) -> None:
    t, out = run_in_worker(fn)
    box = wait_for_dialog(title)
    if box is None:
        check(f"{label}: box appeared", False)
        return
    time.sleep(0.3)  # let activation settle
    owner_checks(label, box, launcher, record)
    press(box, button)
    t.join(10)
    if t.is_alive():
        check(f"{label}: returned after button", False)
        return
    if "error" in out:
        check(f"{label}: no exception", False, repr(out["error"]))
        return
    if record is check:
        check(f"{label}: returns {expected}", out.get("result") is expected, repr(out.get("result")))
        time.sleep(0.2)
        check(f"{label}: launcher re-enabled", bool(user32.IsWindowEnabled(launcher)))
    else:
        observe(f"{label}: returns", out.get("result"))


def file_dialog_round(label: str, window: webview.Window, dialog_type: int, launcher: int) -> None:
    before = set(dialog_windows())
    t, out = run_in_worker(lambda: window.create_file_dialog(dialog_type))
    end = time.monotonic() + 15
    box = None
    while time.monotonic() < end and box is None:
        new = [h for h in dialog_windows() if h not in before]
        box = new[0] if new else None
        time.sleep(0.1)
    if box is None:
        check(f"{label}: dialog appeared", False)
        return
    time.sleep(0.5)
    owner_checks(label, box, launcher, check)
    user32.PostMessageW(box, WM_COMMAND, IDCANCEL, 0)
    t.join(10)
    if t.is_alive():
        user32.PostMessageW(box, WM_CLOSE, 0, 0)
        t.join(5)
    check(f"{label}: cancel returns None", not t.is_alive() and out.get("result") is None,
          repr(out.get("result", out.get("error"))))


def scenario(window: webview.Window) -> None:
    try:
        window.events.shown.wait(30)
        time.sleep(1.0)
        launcher = dialogs.find_hwnd(window)
        check("find_hwnd locates launcher", launcher is not None and text(launcher) == TITLE,
              f"{launcher!r}")
        if launcher is None:
            return

        print("\nBASELINE: pywebview create_confirmation_dialog (expected: unowned)")
        confirm_round("baseline", lambda: window.create_confirmation_dialog("Base", "baseline"),
                      "Base", IDCANCEL, False, launcher, observe)

        print("\ndialogs.confirm")
        confirm_round("confirm/OK", lambda: dialogs.confirm(window, "Warn", "press OK"),
                      "Warn", IDOK, True, launcher, check)
        confirm_round("confirm/Cancel", lambda: dialogs.confirm(window, "Warn", "press Cancel"),
                      "Warn", IDCANCEL, False, launcher, check)

        print("\nfile dialogs (pywebview create_file_dialog)")
        file_dialog_round("folder picker", window, webview.FileDialog.FOLDER, launcher)
        file_dialog_round("open-file picker", window, webview.FileDialog.OPEN, launcher)
    except Exception as exc:  # noqa: BLE001
        check("scenario ran without exception", False, repr(exc))
    finally:
        for h in dialog_windows():
            user32.PostMessageW(h, WM_CLOSE, 0, 0)
        window.destroy()


def main() -> int:
    if sys.platform != "win32":
        print("Windows only.")
        return 1

    def watchdog() -> None:
        print(f"WATCHDOG: no finish after {WATCHDOG_SECONDS}s", flush=True)
        os._exit(2)

    timer = threading.Timer(WATCHDOG_SECONDS, watchdog)
    timer.daemon = True
    timer.start()

    window = webview.create_window(TITLE, html="<h1>dialog test</h1>", width=600, height=400)
    webview.start(scenario, window, private_mode=True)
    timer.cancel()

    print(f"\n{counts['pass']} passed, {counts['fail']} failed "
          f"({len(baseline)} baseline observations)")
    return 0 if counts["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
