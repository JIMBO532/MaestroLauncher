"""The Game log panel. The page asks for news while it is open; nothing runs while it is not."""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Optional

from core import gamelog

LOG = logging.getLogger("maestro.gamelog")
_NAME = re.compile(r"(.+)-\d{8}-\d{6}\.log")


class GameLogApi:
    """Mixed into app.Api."""

    _log_lock = threading.Lock()
    _log_reader: Optional[gamelog.Reader] = None
    _log_turn = 0
    _log_secrets: tuple[str, ...] = ()

    def _shown_log(self) -> Optional[Path]:
        """Of the game that runs, or else of the last one."""
        launched = self._last_launch.get("game") if self._last_launch else None
        game = self._game or (None if self._earlier else launched)
        return game.log_path if game is not None else gamelog.newest(self._directory)

    def game_log_read(self, turn: int = 0) -> dict:
        """What is new since the answer called ``turn``; everything for a panel that has just opened."""
        try:
            with self._log_lock:
                running = self._game_running()  # Before the read, so that a last line is not missed.
                path = self._shown_log()
                if path is None:
                    self._log_reader = None
                    return {"ok": True, "turn": 0, "fresh": True, "name": "", "running": running, "skipped": False, "lines": []}
                reader = self._log_reader
                fresh = reader is None or turn != self._log_turn or reader.path != path
                if fresh:
                    reader = self._log_reader = gamelog.Reader(path)
                    self._log_secrets = tuple(self._known_tokens(self._directory))
                self._log_turn += 1
                with self._folder_lock:
                    secrets = {*self._log_secrets, *self._session_tokens}
                news = reader.read(secrets, finished=not running)
                name = _NAME.fullmatch(path.name)
                return {"ok": True, "turn": self._log_turn, "fresh": fresh, "name": name[1] if name else path.stem,
                        "running": running, "skipped": news.skipped,
                        "lines": [[line.level, line.head, line.text] for line in news.lines]}
        except Exception:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Reading the game's log failed")
            return {"ok": False, "error": "The game log could not be read. Close this and try again."}

    def game_log_copy(self, text: str) -> dict:
        """The lines on screen, which are without secrets already."""
        if not isinstance(text, str) or not text or not self._x_app().copy_text_to_clipboard(text):
            return {"ok": False, "error": "Another program is using the clipboard. Try again."}
        return {"ok": True}

    def game_log_folder(self) -> dict:
        path = self._shown_log()
        if path is None or not path.parent.is_dir():
            return {"ok": False, "error": "There is no game log yet."}
        try:
            self._x_app()._open_path(path.parent)
        except OSError as exc:
            LOG.exception("Could not open the logs folder")
            return {"ok": False, "error": f"Could not open the folder: {exc}"}
        return {"ok": True}
