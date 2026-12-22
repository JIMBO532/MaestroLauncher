"""The Worlds tab: everything about the worlds of the selected instance.

A world is named by where it is ("own", "shared" or "game") and its folder, a
backup by its file name. All of them are looked up again in a fresh list here.
"""

from __future__ import annotations

import logging
from pathlib import Path

from core import backups, launch, worldfiles
from core.instances import InstanceError, Source
from core.launch import LaunchError
from gui_web.api_extra import BUSY_MESSAGE
from gui_web.api_instances import IO_MESSAGE

LOG = logging.getLogger("maestro.worlds")
STATUS = {
    "backup": "Backing up the world…", "duplicate": "Copying the world…",
    "delete": "Moving the world to the Recycle Bin…", "restore": "Restoring the world…",
}


class WorldsApi:
    """Mixed into app.Api."""

    def _worlds_running(self, directory: Path, source: Source) -> bool:
        return self._shared_data_running(directory) if source.shared else self._instance_running(source.folder)

    def worlds_list(self, version: str, variant: str) -> dict:
        """Sizes of big worlds take a moment, so the list arrives as worlds.onList."""
        directory = self._x_game_dir()
        try:
            source = self._instance_source(directory, version, variant)
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        return self._spawn("maestro-worlds", self._worlds_worker, directory, source, version, variant)

    def _worlds_worker(self, directory: Path, source: Source, version: str, variant: str) -> None:
        payload = {"version": version, "variant": variant}
        try:
            payload |= {
                "worlds": [{
                    "root": item.root, "folder": item.folder, "name": item.name, "size": item.size, "version": item.version,
                    "lastPlayed": item.last_played, "readable": item.readable,
                    "opens": item.readable and launch.can_open_world(version, directory, item.folder),
                } for item in worldfiles.list_worlds(source)],
                "backups": [{
                    "name": item.name, "created": item.created, "size": item.size,
                    "worlds": [{"folder": folder, "name": name, "version": made} for folder, name, made in item.worlds],
                } for item in worldfiles.list_archives(directory)],
                "running": self._worlds_running(directory, source),
            }
        except InstanceError as exc:
            payload["error"] = str(exc)
        except Exception:  # noqa: BLE001 -- the page must still hear back
            LOG.exception("Listing worlds failed")
            payload["error"] = IO_MESSAGE
        self._push("worlds", "onList", payload)

    def world_action(
        self, action: str, version: str, variant: str, root: str, folder: str, backup: str = "", as_copy: bool = False,
    ) -> dict:
        """backup, duplicate, delete or restore. The outcome arrives as worlds.onComplete."""
        if action not in STATUS or not isinstance(folder, str):
            return {"ok": False, "error": "Pick a world from the list first."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job("maestro-world", self._world_worker, self._x_game_dir(), action, version, variant, root,
                               folder, backup, bool(as_copy))

    def _world_worker(self, directory: Path, action: str, version: str, variant: str, root: str, folder: str, backup: str,
                      as_copy: bool) -> None:
        self._status(STATUS[action])
        try:
            source = self._instance_source(directory, version, variant)
            if self._worlds_running(directory, source):
                raise InstanceError("Close Minecraft first, then try again.")
            result = {"ok": True, "message": self._change_world(directory, source, action, root, folder, backup, as_copy)}
        except (InstanceError, LaunchError) as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("World action failed: %s", action)
            result = {"ok": False, "error": IO_MESSAGE}
        self._push("worlds", "onComplete", {**result, "version": version, "variant": variant})
        (self._result if result["ok"] else self._failed)(result.get("message") or result["error"])

    def _change_world(self, directory: Path, source: Source, action: str, root: str, folder: str, backup: str,
                      as_copy: bool) -> str:
        if action == "restore":
            done = worldfiles.restore(source, backup, folder, as_copy=as_copy, on_progress=self._reporter())
            if done.folder != folder:
                return f"Restored next to the current world, in the folder {done.folder}."
            return "World restored." + (" The one it replaced is the newest backup in the list." if done.safety else "")
        if action == "duplicate":
            return f"Copied to the folder {worldfiles.duplicate(source, root, folder, self._reporter())}."
        if action == "delete":
            worldfiles.delete(source, root, folder)
            return "The world is in the Recycle Bin."
        saves, _ = worldfiles.locate(source, root, folder)
        backups.save(directory, saves, [folder], on_progress=self._reporter())
        return "World backed up and verified."
