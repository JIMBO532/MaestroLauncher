"""The Worlds tab: everything about the worlds of the selected instance.

A world is named by where it is ("own", "shared" or "game") and its folder, a
backup by its file name. All of them are looked up again in a fresh list here.

A world to import is a zip the player chose or dropped. Its path stays here: the
page gets a number for it, with what is inside.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

import webview

from core import backups, launch, worldfiles, worldimport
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

    # The world waiting for its Import button: (number, zip, what is inside).
    _found_world: Optional[tuple[int, Path, worldimport.FoundWorld]] = None
    _found_turn = 0
    _import_cancel: Optional[threading.Event] = None

    def _worlds_running(self, directory: Path, source: Source) -> bool:
        return self._shared_data_running(directory) if source.shared else self._instance_running(source.folder)

    def worlds_list(self, version: str, variant: str) -> dict:
        """Sizes of big worlds take a moment, so the list arrives as worlds.onList."""
        directory, generation = self._folder_snapshot()
        try:
            source = self._instance_source(directory, version, variant)
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        return self._spawn("maestro-worlds", self._worlds_worker, directory, generation, source, version, variant)

    def _worlds_worker(self, directory: Path, generation: int, source: Source, version: str, variant: str) -> None:
        payload = {"version": version, "variant": variant}
        try:
            payload |= {
                "worlds": [{
                    "root": item.root, "folder": item.folder, "name": item.name, "size": item.size, "version": item.version,
                    "lastPlayed": item.last_played, "readable": item.readable,
                    "opens": item.readable and launch.can_open_world(version, directory, item.folder),
                } for item in worldfiles.list_worlds(source)],
                "backups": [{
                    "name": item.name, "created": item.created, "size": item.size, "automatic": item.automatic,
                    "worlds": [{"folder": folder, "name": name, "version": made} for folder, name, made in item.worlds],
                } for item in worldfiles.list_archives(directory)],
                "running": self._worlds_running(directory, source),
            }
        except InstanceError as exc:
            payload["error"] = str(exc)
        except Exception:  # noqa: BLE001 -- the page must still hear back
            LOG.exception("Listing worlds failed")
            payload["error"] = IO_MESSAGE
        # The buttons in the list act on the current folder, so a list of the one before must not arrive.
        self._while_current(generation, lambda: self._push("worlds", "onList", payload))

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

    # -- import ---------------------------------------------------------------

    def world_pick(self) -> dict:
        """Choose a zip. What is inside arrives as worlds.onFound."""
        if self._window is None:
            return {"ok": False, "error": "The launcher window isn't ready yet. Try again in a moment."}
        text = self._x_app().LANGUAGE.text
        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN, allow_multiple=False,
                file_types=(text("Minecraft worlds (*.zip)"), text("All files (*.*)")),
            )
        except Exception as exc:  # noqa: BLE001 -- the native dialog can fail on its own
            LOG.exception("The world file dialog failed")
            return {"ok": False, "error": f"Couldn't open the file picker: {exc}"}
        if not selection:
            return {"ok": False, "cancelled": True}
        return self._look_into(Path(selection[0]))

    def worlds_attach_dropzone(self) -> dict:
        """Give #worlds-drop the paths of dropped files, like the drop area for modpacks."""
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            from webview.dom import DOMEventHandler

            element = self._window.dom.get_element("#worlds-drop")
            if element is None:
                return {"ok": False, "error": "drop area not found"}
            element.events.drop += DOMEventHandler(self._world_dropped, prevent_default=True, stop_propagation=True)
        except Exception as exc:  # noqa: BLE001 -- dropping is a convenience; Choose file still works
            LOG.exception("Attaching the drop area for worlds failed")
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def _world_dropped(self, event: dict) -> None:
        files = ((event or {}).get("dataTransfer") or {}).get("files") or []
        paths = [Path(file["pywebviewFullPath"]) for file in files if file.get("pywebviewFullPath")]
        if len(paths) != 1 or paths[0].suffix.lower() != ".zip":
            self._push("worlds", "onFound", {"ok": False, "error": "Drop one .zip file with a world in it."})
            return
        self._look_into(paths[0])

    def _look_into(self, archive: Path) -> dict:
        if self._import_cancel is not None:  # The one being imported may be needed for another try.
            return {"ok": False, "error": BUSY_MESSAGE}
        with self._folder_lock:
            self._found_turn += 1
            turn, self._found_world = self._found_turn, None
        self._push("worlds", "onLooking", {"name": archive.name})
        return self._spawn("maestro-world-look", self._look_worker, archive, turn)

    def _look_worker(self, archive: Path, turn: int) -> None:
        found = None
        try:
            found = worldimport.inspect(archive)
            answer = {"ok": True, "id": turn, "name": found.name, "version": found.version, "size": found.size,
                      "file": archive.name}
        except InstanceError as exc:
            answer = {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the page must still hear back
            LOG.exception("Looking into a zip failed")
            answer = {"ok": False, "error": "That file could not be read. Choose another one."}
        with self._folder_lock:
            if turn != self._found_turn:
                return  # Another file was chosen since, or this one was put away.
            self._found_world = (turn, archive, found) if found else None
            self._push("worlds", "onFound", answer)

    def _found(self, number: int) -> tuple[Path, worldimport.FoundWorld]:
        with self._folder_lock:
            kept = self._found_world
        if kept is None or kept[0] != number:
            raise InstanceError("Choose the world's .zip again.")
        return kept[1], kept[2]

    def world_import_check(self, number: int, version: str, variant: str) -> dict:
        """How the chosen world fits an instance: same, newer, older or unknown."""
        try:
            directory = self._x_game_dir()
            source = self._instance_source(directory, version, variant)
            return {"ok": True, "fits": worldimport.compare(self._found(number)[1], source.version, directory)}
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- only the warning is lost, and that is said
            LOG.exception("Comparing a world with an instance failed")
            return {"ok": True, "fits": "unknown"}

    def world_import(self, number: int, version: str, variant: str) -> dict:
        """Add the chosen world to an instance. The outcome arrives as worlds.onImported."""
        try:
            archive, found = self._found(number)
        except InstanceError as exc:
            return {"ok": False, "error": str(exc)}
        cancel = threading.Event()
        if not self._claim(lambda: self._import_can_stop(cancel)):
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job("maestro-world-import", self._import_worker, self._x_game_dir(), archive, found, version, variant, cancel,
                               finish=lambda: self._import_can_stop(None))

    def _import_can_stop(self, cancel: Optional[threading.Event]) -> None:
        self._import_cancel = cancel

    def _import_worker(self, directory: Path, archive: Path, found: worldimport.FoundWorld, version: str, variant: str,
                       cancel: threading.Event) -> None:
        self._status("Importing the world…")
        where = {"version": version, "variant": variant}
        try:
            source = self._instance_source(directory, version, variant)
            if self._worlds_running(directory, source):
                raise InstanceError("Close Minecraft first, then try again.")
            folder = worldimport.import_world(source, archive, found, self._reporter(), cancel)
        except worldimport.ImportCancelled:
            self._push("worlds", "onImported", {**where, "ok": False, "cancelled": True})
            self._result("Import cancelled. Nothing was added.")
            return
        except (InstanceError, LaunchError) as exc:
            error = str(exc)
        except Exception:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Importing a world failed")
            error = IO_MESSAGE
        else:
            self._forget_found()
            message = f"World imported into {source.name}, in the folder {folder}."
            self._push("worlds", "onImported", {**where, "ok": True, "message": message})
            self._result(f"World imported into {source.name}.")  # This one is logged, so not what the zip was called.
            return
        self._push("worlds", "onImported", {**where, "ok": False, "error": error})
        self._failed(error)

    def _forget_found(self) -> None:
        with self._folder_lock:
            self._found_turn += 1
            self._found_world = None

    def world_import_cancel(self) -> dict:
        """Stop the import that is running, or put the chosen zip away."""
        cancel = self._import_cancel
        if cancel is not None:
            cancel.set()
        else:
            self._forget_found()
        return {"ok": True}
