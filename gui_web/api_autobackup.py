"""Automatic world backups: after Minecraft closes, and out of the way of everything else."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from core import autobackup, backups, launch
from core.instances import InstanceError

LOG = logging.getLogger("maestro.autobackup")
IDLE_WAIT_S = 600.0  # for a download that is still going when the game closes


class AutoBackupApi:
    """Mixed into app.Api.

    This is not a job: it never takes the busy flag, so Play is never refused
    because of it. It stops as soon as there is a job, and _start_job waits
    for ``_backup_idle`` before that job touches anything.
    """

    def _backup_wanted_after(self, game: launch.RunningGame, game_directory: Path) -> tuple[Path, list[Path]] | None:
        """(game folder, saves folders) of the game that has just been started."""
        context = self._last_launch
        if not context or context.get("game") is not game or "history" not in context:
            return None
        directory = context["directory"]
        if self._x_app()._private_variant(context["history"][1]):
            return directory, [game_directory / "saves"]
        return directory, backups.shared_saves(directory, game_directory)

    def _back_up_played(self, directory: Path, sources: list[Path], since: float) -> None:
        """On the thread that watched the game, once it is gone."""
        if not self._option("backups"):
            return
        try:
            worlds = autobackup.played(directory, sources, since)
            done, failed = [], None
            for saves, folder in worlds:
                try:
                    if self._back_up_one(directory, saves, folder):
                        done.append(folder)
                except InstanceError as exc:  # The other worlds can still be fine.
                    LOG.warning("The automatic backup of %s failed", folder, exc_info=True)
                    failed = str(exc)
        except InstanceError as exc:
            self._notice(f"The automatic world backup was not made. {exc}")
            return
        except Exception:  # noqa: BLE001 -- nobody pressed anything, but they rely on it
            LOG.exception("The automatic world backup failed")
            self._notice("The automatic world backup was not made. Back up your world in Instances > Worlds.")
            return
        if done:
            self._push("worlds", "onBackedUp", {})
            self._result(f"Backed up {done[0]}." if len(done) == 1 else f"Backed up {len(done)} worlds.")
        if exc := failed:  # Last, so that it is what stays on the screen.
            self._notice(f"The automatic world backup was not made. {exc}")

    def _back_up_one(self, directory: Path, saves: Path, folder: str) -> bool:
        """False when a game was started: its worlds are not ours to read any more."""
        deadline = time.monotonic() + IDLE_WAIT_S
        while not self._game_running() and time.monotonic() < deadline:
            if self._busy:
                time.sleep(0.5)
                continue
            self._backup_idle.clear()  # Before the look at _busy in back_up(): _claim() and _start_job do it the other way round.
            try:
                autobackup.back_up(directory, saves, folder, lambda: self._busy or self._game_running())
                return True
            except autobackup.Stopped:
                LOG.info("The automatic backup of %s made way for something else.", folder)
            finally:
                self._backup_idle.set()
        return False
