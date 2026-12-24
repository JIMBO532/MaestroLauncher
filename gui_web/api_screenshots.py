"""The Screenshots tab and its viewer. Pictures reach the page as data, never as paths."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from core import screenshots
from core.instances import InstanceError
from core.screenshots import ScreenshotError
from gui_web.api_extra import UNEXPECTED

LOG = logging.getLogger("maestro.screenshots")
PAGE = 24
THUMB, LARGE = 320, 1920


@lru_cache(maxsize=400)
def _thumb(path: Path, changed: int) -> bytes:
    return screenshots.picture(path, THUMB)


class ScreenshotsApi:
    """Mixed into app.Api."""

    def screenshots_list(self, offset: int = 0) -> dict:
        """One page of names as screenshots.onList, then each small picture as onThumb."""
        self._shots_asked = asked = object()
        start = offset if isinstance(offset, int) and offset > 0 else 0
        return self._spawn("maestro-screenshots", self._screenshots_worker, *self._folder_snapshot(), start, asked)

    def _screenshots_worker(self, directory: Path, generation: int, start: int, asked: object) -> None:
        try:
            shots = screenshots.list_shots(directory)
        except Exception as exc:  # noqa: BLE001 -- the page must still hear back
            LOG.exception("Listing screenshots failed")
            self._push("screenshots", "onList", {"error": UNEXPECTED.format(detail=exc)})
            return
        page = shots[start:start + PAGE]
        # Delete acts on the current folder, so names from the one before must not arrive.
        if not self._while_current(generation, lambda: self._push("screenshots", "onList", {
                "offset": start, "total": len(shots), "shots": [
                    {"place": shot.place, "name": shot.name, "taken": shot.taken, "where": shot.where} for shot in page]})):
            return
        for shot in page:
            if self._shots_asked is not asked:
                return  # Another page, or the tab was opened again.
            thumb = None
            try:
                path = screenshots.find(directory, shot.place, shot.name)
                thumb = self._x_app()._as_data_url(_thumb(path, path.stat().st_mtime_ns))
            except (ScreenshotError, InstanceError, OSError):
                pass  # The page shows it as damaged; it can still be opened in its folder or deleted.
            self._push("screenshots", "onThumb", {"place": shot.place, "name": shot.name, "image": thumb})

    def screenshot_do(self, action: str, place: str, name: str) -> dict:
        """view, copy, folder or delete one screenshot from the list."""
        app = self._x_app()
        try:
            path = screenshots.find(self._x_game_dir(), place, name)
            if action == "view":
                return {"ok": True, "image": app._as_data_url(screenshots.picture(path, LARGE))}
            if action == "copy":
                if not app.copy_image_to_clipboard(*screenshots.clipboard_formats(path)):
                    raise ScreenshotError("Another program is using the clipboard. Try again.")
                return {"ok": True}
            if action == "folder":
                app._reveal_in_explorer(path)
                return {"ok": True}
            if action == "delete":
                screenshots.delete(self._x_game_dir(), place, name)
                return {"ok": True}
            return {"ok": False, "error": "Choose what to do with the screenshot first."}
        except (ScreenshotError, InstanceError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Screenshot action %s failed", action)
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
