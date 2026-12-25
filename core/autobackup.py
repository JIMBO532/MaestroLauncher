"""World backups that make themselves, and the only backups that are ever deleted by themselves.

They are ordinary backups with ``.auto`` in their name. Those made by hand or
before a world changes format never have it, so nothing here can reach them.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable, Iterable

from core import backups, disk, installer, worldfiles
from core.instances import InstanceError, checked_path

KEEP = 3  # of each world
SPARE_BYTES = 2 * 1024 * 1024 * 1024  # nobody asked for this one now, so it leaves more room than others
_CLOCK_SLACK_S = 2.0


class Stopped(Exception):
    """Something more important wants the world or the drive."""


def played(game: Path, sources: Iterable[Path], since: float) -> list[tuple[Path, str]]:
    """(saves, folder) of every world Minecraft has saved after ``since``."""
    found = []
    for saves in sources:
        for folder in backups.world_names(game, saves):
            try:
                if (saves / folder / "level.dat").stat().st_mtime >= since - _CLOCK_SLACK_S:
                    found.append((saves, folder))
            except OSError:
                continue  # Deleted while looking.
    return found


def back_up(game: Path, saves: Path, folder: str, stop: Callable[[], bool]) -> Path:
    """One verified backup of one world, then the oldest automatic ones of it go.

    ``stop`` is asked before every file. ``Stopped`` leaves nothing behind.
    """
    def tick(progress: installer.Progress) -> None:
        if progress.current < progress.total and stop():  # At its end the backup is already in the folder.
            raise Stopped

    if stop():
        raise Stopped
    try:
        free = shutil.disk_usage(game).free
        size = worldfiles._size(checked_path(game, saves / folder))
    except OSError as exc:
        raise InstanceError(f"Could not finish the world backup. {disk.explain(exc)}") from exc
    if free < size + SPARE_BYTES:
        raise InstanceError("The drive is almost full.")
    made = backups.save(game, saves, [folder], automatic=True, rolling=True, on_progress=tick)
    _prune(game, saves, folder, made.name)
    return made


def _prune(game: Path, saves: Path, folder: str, made: str) -> None:
    """For good, not to the Recycle Bin: that would keep every world there over and over."""
    origin = backups.origin(game, saves)
    mine = [archive for archive in worldfiles.list_archives(game)  # newest first
            if archive.automatic and archive.origin == origin
            and [world.casefold() for world, _, _ in archive.worlds] == [folder.casefold()]]
    # The one just made comes first whatever its name says: this PC's clock may have been ahead before.
    mine.sort(key=lambda archive: archive.name != made)
    for archive in mine[KEEP:]:
        try:
            checked_path(game, game / backups.FOLDER / archive.name).unlink()
        except OSError:
            pass  # Open somewhere. The next backup tries again.
