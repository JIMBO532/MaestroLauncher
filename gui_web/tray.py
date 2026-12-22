"""The launcher's icon beside the Windows clock: notifications, and a way back to a hidden window.

Everything here touches WinForms, so it runs on the window's own thread. Off
Windows, or when WinForms refuses, nothing is shown and nothing fails.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    import webview

LOG = logging.getLogger("maestro.tray")
TITLE = "MaestroLauncher"
SHOWN_MS = 20_000  # How long a borrowed icon stays after its notification.
_ICON_FILE = Path(__file__).resolve().parents[1] / "installer" / "MaestroLauncher.ico"


class Tray:
    """``open`` and ``quit`` are called on a thread of their own; ``status`` is asked when the menu opens.
    ``say`` translates what is shown."""

    def __init__(self, window: "webview.Window", open: Callable[[], None], quit: Callable[[], None], status: Callable[[], str],
                 say: Callable[[str], str] = str) -> None:
        self._window, self._open, self._quit, self._status = window, open, quit, status
        self._say = say
        self._icon = self._timer = None
        self._kept = False

    @property
    def kept(self) -> bool:
        """Whether the icon is really there. Without it a hidden window could not be brought back."""
        return self._kept and self._icon is not None

    def keep(self, on: bool) -> None:
        """Show the icon for good, or take it away."""
        self._kept = on
        self._run(lambda: self._show() if on else self._remove())

    def notify(self, title: str, text: str) -> None:
        self._run(lambda: self._balloon(title, text))

    def close(self) -> None:
        """Take the icon away at once: Windows leaves a dead one behind when a program just ends."""
        self._kept = False
        self._run(self._remove, wait=True)

    # -- on the window's thread ----------------------------------------------------

    def _run(self, action: Callable[[], None], wait: bool = False) -> None:
        def safely() -> None:
            try:
                action()
            except Exception:  # noqa: BLE001 -- .NET raises its own kinds; an icon is never worth a crash
                LOG.warning("The notification area icon failed", exc_info=True)

        try:
            from System import Action

            form = self._window.native
            if form.InvokeRequired:
                (form.Invoke if wait else form.BeginInvoke)(Action(safely))
            else:
                safely()
        except Exception:  # noqa: BLE001 -- not Windows, or the window is already gone
            LOG.debug("No notification area", exc_info=True)

    def _show(self) -> None:
        if self._icon is not None:
            return
        import System.Windows.Forms as Forms
        from System.Drawing import Icon

        icon = Forms.NotifyIcon()
        icon.Icon = Icon.ExtractAssociatedIcon(sys.executable) if getattr(sys, "frozen", False) else Icon(str(_ICON_FILE))
        icon.Text = TITLE
        menu = Forms.ContextMenuStrip()
        menu.Items.Add(self._say("Open")).Click += lambda _s, _e: self._later(self._open)
        status = menu.Items.Add("")
        status.Enabled = False
        menu.Items.Add(Forms.ToolStripSeparator())
        menu.Items.Add(self._say("Quit")).Click += lambda _s, _e: self._later(self._quit)

        def opening(_sender, _event) -> None:
            status.Text = self._say(self._status())

        menu.Opening += opening
        icon.ContextMenuStrip = menu
        icon.DoubleClick += lambda _s, _e: self._later(self._open)
        icon.BalloonTipClicked += lambda _s, _e: self._later(self._open)
        icon.Visible = True
        self._icon = icon

    def _balloon(self, title: str, text: str) -> None:
        import System.Windows.Forms as Forms

        self._show()
        self._icon.ShowBalloonTip(5000, self._say(title)[:60], self._say(text)[:200], getattr(Forms.ToolTipIcon, "None"))
        if self._kept:
            return
        if self._timer is None:
            self._timer = Forms.Timer()
            self._timer.Interval = SHOWN_MS

            def over(_sender, _event) -> None:
                self._timer.Stop()
                if not self._kept:
                    self._remove()

            self._timer.Tick += over
        self._timer.Stop()
        self._timer.Start()

    def _remove(self) -> None:
        icon: Optional[object] = self._icon
        self._icon = None
        if icon is not None:
            icon.Visible = False
            if icon.ContextMenuStrip is not None:
                icon.ContextMenuStrip.Dispose()
            icon.Dispose()

    @staticmethod
    def _later(action: Callable[[], None]) -> None:
        import threading

        threading.Thread(target=action, name="maestro-tray", daemon=True).start()
