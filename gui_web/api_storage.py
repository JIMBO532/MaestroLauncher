"""Settings > Storage. The page only sends IDs, and core/storage.py checks each again."""

from __future__ import annotations

import logging
from pathlib import Path

from core import profiles, storage
from core.instances import InstanceError
from gui_web.api_extra import BUSY_MESSAGE
from gui_web.api_instances import IO_MESSAGE

LOG = logging.getLogger("maestro.storage")


def _size(count: int) -> str:
    return f"{count / 1024 ** 3:.1f} GB" if count >= 1024 ** 3 else f"{max(count / 1024 ** 2, 0.1):.1f} MB"


class StorageApi:
    """Mixed into app.Api."""

    def storage_scan(self, keep_backups: int = 3, version: str = "") -> dict:
        """The answer arrives as storage.onReport. ``version`` is the one beside Play, which stays."""
        return self._spawn("maestro-storage", self._storage_scan_worker, *self._folder_snapshot(), keep_backups, str(version))

    def _storage_scan_worker(self, directory: Path, generation: int, keep: int, version: str) -> None:
        try:
            report = storage.scan(directory, keep, [version], profiles.javas(self._x_data_dir(), directory))
            payload = {
                "keep": keep, "totals": [{"label": label, "size": size} for label, size in report.totals],
                "items": [{"id": item.id, "label": item.label, "size": item.size, "count": item.count, "usedBy": item.used_by}
                          for item in report.items],
            }
        except InstanceError as exc:
            payload = {"error": str(exc)}
        except Exception:  # noqa: BLE001 -- the page must still hear back
            LOG.exception("Measuring the game folder failed")
            payload = {"error": IO_MESSAGE}
        self._while_current(generation, lambda: self._push("storage", "onReport", payload))

    def storage_clean(self, ids: list, keep_backups: int = 3, version: str = "") -> dict:
        if not isinstance(ids, list) or not ids or not all(isinstance(item, str) for item in ids):
            return {"ok": False, "error": "Pick something to clean up first."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job("maestro-storage-clean", self._storage_clean_worker, self._x_game_dir(), ids, keep_backups, str(version))

    def _storage_clean_worker(self, directory: Path, ids: list, keep: int, version: str) -> None:
        self._status("Cleaning up…")
        try:
            if self._game_running():
                raise InstanceError("Close Minecraft first, then clean up.")
            done = storage.clean(directory, ids, keep, [version], on_progress=self._reporter(),
                                 javas=profiles.javas(self._x_data_dir(), directory))
            parts = []
            if done.freed:
                parts.append(f"{_size(done.freed)} freed.")
            if done.binned:
                parts.append(f"{_size(done.binned)} moved to the Recycle Bin. Empty it to get the space back.")
            if done.failed:
                parts.append(f"Still in use, so not deleted: {', '.join(done.failed)}.")
            if done.kept:
                parts.append("Some older world backups stay, because a newer one is damaged.")
            result = {"ok": True, "message": " ".join(parts)}
        except InstanceError as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Cleaning up failed")
            result = {"ok": False, "error": IO_MESSAGE}
        self._push("storage", "onCleaned", result)
        (self._result if result["ok"] else self._failed)(result["message" if result["ok"] else "error"])
