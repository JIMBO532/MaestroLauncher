"""Settings > Extras: switches about the launcher itself, kept in settings.json."""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from typing import Any, Optional

from core import accounts, discord, installer

from gui_web import language

LOG = logging.getLogger("maestro.options")

# The number of MaestroLauncher's own application at discord.com/developers.
# Discord shows nothing without one, so the switch stays hidden until it is here.
DISCORD_CLIENT_ID = ""

NAMES = ("tray", "backups", "snapshots", "discord")
SM_SHUTTINGDOWN = 0x2000


def _windows_is_closing() -> bool:
    """Whether Windows, or an installer that has to replace this program, asks it to end.

    Nothing may hold that up. Such a request is sent by another process; the
    close button's comes from the window's own queue.
    """
    try:
        user32 = ctypes.windll.user32
        return bool(user32.GetSystemMetrics(SM_SHUTTINGDOWN) or user32.InSendMessage())
    except AttributeError:
        return False


class OptionsApi:
    """Mixed into app.Api."""

    _discord: Optional[discord.Status] = None
    _game_started = 0.0
    _quitting = False

    def _options_start(self) -> None:
        """Once there is a window."""
        self._discord = discord.Status(os.environ.get("MAESTRO_DISCORD_CLIENT_ID", "").strip() or DISCORD_CLIENT_ID, self._discord_activity)
        self._discord.set_enabled(self._option("discord"))
        if self._tray is not None:
            self._tray.keep(self._option("tray"))

    def _options_stop(self) -> None:
        if self._discord is not None:
            self._discord.stop()

    def _closing(self) -> Optional[bool]:
        """False keeps the launcher running, out of sight, when the player chose that."""
        if self._quitting or self._tray is None or not self._tray.kept or not self._option("tray") or _windows_is_closing():
            return None
        # From another thread: this one is the window's, and it is in the middle of closing.
        threading.Thread(target=self._hide_window, name="maestro-hide", daemon=True).start()
        return False

    def _hide_window(self) -> None:
        self._window.hide()
        if self._x_app()._read_settings().get("trayExplained") is not True:
            self._x_app()._write_setting("trayExplained", True)
            self._tray.notify("MaestroLauncher is still running", "It waits beside the clock. Right-click its icon to quit.")

    def _quit(self) -> None:
        """Close for real, whatever the tray setting says."""
        self._quitting = True
        if self._window is not None:
            self._window.destroy()

    def _option(self, name: str) -> bool:
        return self._x_app()._read_settings().get(name) is True

    def _discord_activity(self) -> Optional[dict[str, Any]]:
        launched = self._f_launched
        if launched is None or self._game is not launched.game or not self._game_running():
            return None
        if self._discord_game is not launched.game:
            self._discord_game, self._game_started = launched.game, time.time()
        return discord.activity(launched.version, launched.loader, self._game_started)

    _discord_game: Optional[object] = None

    # -- the first start -------------------------------------------------------

    def guide_state(self) -> dict:
        """Whether to show the three steps: a new install, until they are done or skipped."""
        saved = self._x_app()._read_settings()
        if "guide" in saved:
            return {"ok": True, "show": saved["guide"] == "open"}
        game = self._x_game_dir()
        try:
            new = not (saved or accounts.list_accounts(game) or any(
                (game / name).exists() for name in (installer.INSTANCES_DIRNAME, installer.SHARED_DIRNAME)))
        except Exception:  # noqa: BLE001 -- something is there, so this is not new
            LOG.warning("Could not tell whether this is the first start.", exc_info=True)
            new = False
        # Remembered at once, or a second start would no longer look new.
        self._x_app()._write_setting("guide", "open" if new else "done")
        return {"ok": True, "show": new}

    def guide_done(self) -> dict:
        self._x_app()._write_setting("guide", "done")
        return {"ok": True}

    # -- the language ----------------------------------------------------------

    def language_get(self) -> dict:
        words = self._x_app().LANGUAGE
        return {"ok": True, "language": words.code, "languages": words.available()}

    def language_set(self, code: str) -> dict:
        """Save the language. ``now`` tells the page that it may load again in it at once."""
        app = self._x_app()
        if not app.LANGUAGE.has(code):
            return {"ok": False, "error": "That language is not here."}
        if not app._write_setting(language.SETTING, code):
            return {"ok": False, "error": "Could not save the setting. Check free disk space and try again."}
        # A page that loads again forgets the job it was showing.
        if self._busy or self._restoring or self._game_running():
            return {"ok": True, "now": False, "message": "The language changes the next time the launcher starts."}
        app.LANGUAGE.use(code)
        return {"ok": True, "now": True}

    def options_get(self) -> dict:
        shown = {name: self._option(name) for name in NAMES}
        if self._discord is None or not self._discord.available:
            shown.pop("discord")
        return {"ok": True, "options": shown}

    def options_set(self, name: str, on: bool) -> dict:
        if name not in NAMES:
            return {"ok": False, "error": "That setting does not exist."}
        if not self._x_app()._write_setting(name, on is True):
            return {"ok": False, "error": "Could not save the setting. Check free disk space and try again."}
        if name == "tray" and self._tray is not None:
            self._tray.keep(on is True)
        if name == "discord" and self._discord is not None:
            self._discord.set_enabled(on is True)
        return self.options_get()
