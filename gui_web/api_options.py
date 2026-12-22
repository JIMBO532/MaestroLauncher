"""Settings > Extras: switches about the launcher itself, kept in settings.json."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional

from core import discord

LOG = logging.getLogger("maestro.options")

# The number of MaestroLauncher's own application at discord.com/developers.
# Discord shows nothing without one, so the switch stays hidden until it is here.
DISCORD_CLIENT_ID = ""

NAMES = ("discord",)


class OptionsApi:
    """Mixed into app.Api."""

    _discord: Optional[discord.Status] = None
    _game_started = 0.0

    def _options_start(self) -> None:
        """Once there is a window."""
        self._discord = discord.Status(os.environ.get("MAESTRO_DISCORD_CLIENT_ID", "").strip() or DISCORD_CLIENT_ID, self._discord_activity)
        self._discord.set_enabled(self._option("discord"))

    def _options_stop(self) -> None:
        if self._discord is not None:
            self._discord.stop()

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
        if name == "discord" and self._discord is not None:
            self._discord.set_enabled(on is True)
        return self.options_get()
