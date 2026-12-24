"""Settings from another instance, a copy for a newer Minecraft, and instances of other launchers.

What was found stays in Python: the page names a result by its number and never sends a path.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable, Optional

import webview

from core import badmod, icons, otherlaunchers, settingscopy, transfer, upgrade
from core.instances import InstanceError, Source
from core.launch import LaunchError
from core.modmanager import ModManagerError
from gui_web.api_extra import BUSY_MESSAGE

LOG = logging.getLogger("maestro.transfer")
IO_MESSAGE = "Could not access the selected files. Check the game folder and try again."


class TransferApi:
    """Mixed into app.Api."""

    _transfer_cancel: Optional[threading.Event] = None
    _checked_mods: Optional[tuple[int, Path, Source, str, list[upgrade.Row]]] = None
    _found_instances: Optional[tuple[int, list[otherlaunchers.Found]]] = None
    _transfer_turn = 0

    def _claim_transfer(self) -> Optional[threading.Event]:
        cancel = threading.Event()

        def ready() -> None:
            self._transfer_cancel = cancel

        return cancel if self._claim(ready) else None

    def _transfer_done(self) -> None:
        self._transfer_cancel = None

    def transfer_cancel(self) -> dict:
        cancel = self._transfer_cancel
        if cancel is not None:
            cancel.set()
        return {"ok": True}

    def _next_turn(self) -> int:
        with self._folder_lock:
            self._transfer_turn += 1
            return self._transfer_turn

    def _in_use(self, directory: Path, source: Source) -> bool:
        return self._instance_running(source.folder) or (source.shared and self._shared_data_running(directory))

    def _answer(self, what: str, action: Callable[[], dict]) -> dict:
        try:
            return {"ok": True, **action()}
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("%s failed", what)
            return {"ok": False, "error": IO_MESSAGE}

    # -- settings -----------------------------------------------------------------

    def _settings_source(self, directory: Path, chosen: dict) -> Source:
        if not isinstance(chosen, dict) or not isinstance(chosen.get("items"), list):
            raise InstanceError("Choose the instance to copy settings from.")
        source = self._instance_source(directory, chosen.get("version"), chosen.get("variant"))
        if self._in_use(directory, source):
            raise InstanceError("Close Minecraft first, then copy its settings.")
        return source

    def settings_look(self, version: str, variant: str, target_version: str, target_variant: str = "") -> dict:
        """What an instance has to give, and whether its Minecraft is newer. No target variant: a new instance."""
        def look() -> dict:
            directory = self._x_game_dir()
            source = self._instance_source(directory, version, variant)
            target = self._instance_source(directory, target_version, target_variant) if target_variant else None
            return {"items": settingscopy.available(source, target), "fits": settingscopy.compare(source, target_version)}

        return self._answer("settings_look", look)

    def settings_copy(self, version: str, variant: str, chosen: dict) -> dict:
        """``chosen`` as in instance_action: {version, variant, items}."""
        def run(directory: Path, target: Source) -> dict:
            source = self._settings_source(directory, chosen)
            settingscopy.copy(source, target, chosen["items"])
            return {"message": f"Copied the settings from {source.name}."}

        return self._settings_change(version, variant, run)

    def settings_undo(self, version: str, variant: str) -> dict:
        def run(directory: Path, target: Source) -> dict:
            settingscopy.undo(target)
            return {"message": "Your earlier settings are back."}

        return self._settings_change(version, variant, run)

    def _settings_change(self, version: str, variant: str, run: Callable[[Path, Source], dict]) -> dict:
        def change() -> dict:
            directory = self._x_game_dir()
            target = self._instance_source(directory, version, variant)
            if self._in_use(directory, target):
                raise InstanceError("Close Minecraft first, then change the settings.")
            return run(directory, target)

        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            return self._answer("settings_change", change)
        finally:
            self._release()

    # -- a newer Minecraft --------------------------------------------------------

    def upgrade_check(self, version: str, variant: str, target: str) -> dict:
        """Ask Modrinth about every mod. The answer arrives as upgrade.onChecked."""
        def start() -> dict:
            directory = self._x_game_dir()
            source = self._instance_source(directory, version, variant)
            number = self._next_turn()
            self._checked_mods = None
            return {"id": number, **self._spawn("maestro-upgrade-check", self._upgrade_check_worker, number, directory, source, target, variant)}

        return self._answer("upgrade_check", start)

    def _upgrade_check_worker(self, number: int, directory: Path, source: Source, target: str, variant: str) -> None:
        rows: list[upgrade.Row] = []

        def check() -> dict:
            rows.extend(upgrade.check(source, target))
            return {"mods": [{"name": row.name, "status": row.status, "enabled": row.enabled,
                              "alpha": bool(row.file and row.file.version_type == "alpha"),
                              "now": row.version, "then": row.file.version_number if row.file else ""} for row in rows]}

        answer = self._answer("upgrade_check", check)
        with self._folder_lock:
            if number != self._transfer_turn:
                return  # Another check was started since.
            self._checked_mods = (number, directory, source, target, rows) if answer["ok"] else None
        self._push("upgrade", "onChecked", {**answer, "id": number, "target": target, "version": source.version, "variant": variant})

    def upgrade_make(self, number: int, name: str, betas: bool, settings: bool, worlds: bool) -> dict:
        """Make the copy from the check with this number. The outcome arrives as upgrade.onComplete."""
        checked = self._checked_mods
        if checked is None or checked[0] != number or checked[1] != self._x_game_dir():
            return {"ok": False, "error": "Check the mods again first."}
        cancel = self._claim_transfer()
        if cancel is None:
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job("maestro-upgrade", self._upgrade_worker, checked, name, betas is True, settings is True, worlds is True,
                               cancel, finish=self._transfer_done)

    def _upgrade_worker(self, checked: tuple, name: str, betas: bool, settings: bool, worlds: bool, cancel: threading.Event) -> None:
        _, directory, source, target, rows = checked
        self._status(f"Making a copy for Minecraft {target}…")

        def make() -> dict:
            if self._in_use(directory, source):
                raise InstanceError("Close Minecraft first, then try again.")
            if badmod.active(source.folder):
                raise InstanceError(badmod.BUSY)
            try:
                done = upgrade.make(source, rows, target, name, betas=betas, settings=settings, with_worlds=worlds,
                                    on_progress=self._reporter(), cancel=cancel)
            except ModManagerError as exc:
                raise InstanceError(str(exc)) from exc
            return {
                "entry": done.instance.entry(), "name": done.instance.name, "installed": len(done.mods.installed),
                "needed": list(done.mods.needed), "worlds": done.worlds, "links": list(done.links),
                "skipped": [{"name": mod.title, "why": mod.reason} for mod in done.mods.skipped],
            }

        self._finish_transfer("upgrade", self._cancellable("upgrade_make", make), f"The copy for Minecraft {target} is ready.")

    def _cancellable(self, what: str, action: Callable[[], dict]) -> dict:
        def run() -> dict:
            try:
                return action()
            except transfer.TransferCancelled:
                return {"ok": False, "cancelled": True}

        return self._answer(what, run)

    def _finish_transfer(self, channel: str, answer: dict, text: str) -> None:
        self._push(channel, "onComplete", answer)
        if answer.get("cancelled"):
            self._result("Cancelled.")
        elif answer["ok"]:
            self._result(text)
        else:
            self._failed(answer["error"])

    # -- other launchers ----------------------------------------------------------

    def launchers_find(self) -> dict:
        """Look where these launchers usually are. The list arrives as launchers.onFound."""
        return self._launchers_look(None)

    def launchers_pick(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "Wait for the launcher to open, then try again."}
        try:
            picked = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        except Exception:  # noqa: BLE001
            LOG.exception("The folder dialog failed")
            return {"ok": False, "error": IO_MESSAGE}
        if not picked:
            return {"ok": False, "cancelled": True}
        return self._launchers_look(Path(picked[0] if isinstance(picked, (list, tuple)) else picked))

    def _launchers_look(self, folder: Optional[Path]) -> dict:
        number = self._next_turn()
        self._found_instances = None
        self._push("launchers", "onLooking", {})
        return self._spawn("maestro-launchers", self._launchers_worker, number, folder)

    def _launchers_worker(self, number: int, folder: Optional[Path]) -> None:
        found: list[otherlaunchers.Found] = []

        def look() -> dict:
            found.extend(otherlaunchers.look(folder) if folder else otherlaunchers.find())
            return {"chosen": folder is not None, "instances": [{
                "launcher": item.launcher, "name": item.name, "version": item.version, "loader": item.loader,
                "loaderVersion": item.pinned or "", "memoryMb": item.memory_mb, "mods": item.mods, "worlds": item.worlds,
                "size": item.size, "leftOut": list(item.left_out), "altered": item.altered, "problem": item.problem,
                "icon": self._x_app()._png_data_url(icons.preview(item.icon)) if item.icon else None,
            } for item in found]}

        answer = self._answer("launchers_look", look)
        with self._folder_lock:
            if number != self._transfer_turn:
                return
            self._found_instances = (number, found) if answer["ok"] else None
        self._push("launchers", "onFound", {**answer, "id": number})

    def launchers_import(self, number: int, chosen: list) -> dict:
        """Copy the instances at these places of the list. The outcome arrives as launchers.onComplete."""
        kept = self._found_instances
        if kept is None or kept[0] != number:
            return {"ok": False, "error": "Look for instances again first."}
        if not isinstance(chosen, list) or not chosen or not all(type(at) is int and 0 <= at < len(kept[1]) for at in chosen):
            return {"ok": False, "error": "Tick at least one instance first."}
        cancel = self._claim_transfer()
        if cancel is None:
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job("maestro-launchers-import", self._launchers_import_worker, self._x_game_dir(),
                               [kept[1][at] for at in dict.fromkeys(chosen)], cancel, finish=self._transfer_done)

    def _launchers_import_worker(self, directory: Path, chosen: list[otherlaunchers.Found], cancel: threading.Event) -> None:
        done, failed, stopped = [], [], False
        for found in chosen:
            self._status("Importing instances…")
            answer = self._cancellable("launchers_import", lambda: {
                "item": otherlaunchers.bring(directory, self._x_data_dir(), found, self._reporter(), cancel)})
            if answer.get("cancelled"):
                stopped = True
                break
            if answer["ok"]:
                done.append(answer["item"])
            else:
                failed.append({"name": found.name, "why": answer["error"]})
        self._finish_transfer("launchers", {
            "ok": bool(done) or stopped or not failed, "cancelled": stopped, "imported": [item.entry() for item in done], "failed": failed,
            **({} if done or not failed else {"error": "Nothing could be imported."}),
        }, "Import finished.")
