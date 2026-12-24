"""Delete an instance: its own files go to the Recycle Bin, shared worlds and packs stay.

Built-in versions reach the shared worlds through links inside their folder.
Those links are taken away first, never followed, and anything else that leads
out of the folder stops the whole thing.
"""

from __future__ import annotations

import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from core import disk, installer
from core.instances import InstanceError, Source, checked_path


_TEST_PREFIX = ".deleting-"


_TESTING = threading.Lock()  # recover() must not take the name away in the middle of the test.


@dataclass(frozen=True)
class Contents:
    worlds: tuple[str, ...]  # its own ones, which would go too
    mods: int
    size: int


def _leads_away(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _walk(folder: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Everything below ``folder``. Links are named, not entered."""
    stack = [folder]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                yield Path(entry.path), info
                if stat.S_ISDIR(info.st_mode) and not _leads_away(info):
                    stack.append(Path(entry.path))


def _shared_links(source: Source) -> list[Path]:
    if not source.shared:
        return []
    shared = installer.shared_data_directory(source.game)
    found = []
    for name in (*installer.SHARED_DIRECTORIES, *installer.SHARED_FILES):
        path = source.folder / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        # A link whose target is gone still names our shared folder.
        if _leads_away(info) and (installer._is_link_to(path, shared / name) or not path.exists()):
            found.append(path)
    return found


def contents(source: Source) -> Contents:
    """What would go. Quick enough to ask before every delete."""
    worlds, mods, size = set(), 0, 0
    try:
        if source.folder.is_dir():
            for path, info in _walk(source.folder):
                size += info.st_size if stat.S_ISREG(info.st_mode) else 0
                parts = path.relative_to(source.folder).parts
                if len(parts) == 3 and parts[0].casefold() == "saves" and parts[2].casefold() == "level.dat":
                    worlds.add(parts[1])
                if len(parts) == 2 and parts[0].casefold() == "mods" and parts[1].lower().endswith((".jar", ".jar.disabled")):
                    mods += 1
    except OSError as exc:
        raise InstanceError(f"Could not read this instance. {disk.explain(exc)}") from exc
    return Contents(tuple(sorted(worlds, key=str.casefold)), mods, size)


def delete(source: Source) -> None:
    """All of it or none of it. The caller makes sure the game is closed."""
    folder = checked_path(source.game, source.folder)
    if not folder.is_dir():
        raise InstanceError("This instance has no files on this PC yet, so there is nothing to delete.")
    links = _shared_links(source)
    try:
        for path, info in _walk(folder):
            if _leads_away(info) and path not in links:
                raise InstanceError(f"{path.relative_to(folder)} leads to another folder. Remove that link yourself first, so nothing outside is deleted.")
        if source.shared and contents(source).worlds:
            raise InstanceError("This version still has worlds of its own. Press Play once so they move to the shared worlds, then try again.")
        if source.shared and _not_shared_yet(folder):
            raise InstanceError("This version still has packs or screenshots of its own. Press Play once so they move to the shared ones, then try again.")
        # Fails when anything in it is open, before anything has changed.
        probe = folder.with_name(_TEST_PREFIX + folder.name)
        with _TESTING:
            disk.rename(folder, probe)
            disk.rename(probe, folder, seconds=10)  # A virus scanner may be looking at it.
    except OSError as exc:
        raise InstanceError(f"Could not delete this instance. {disk.explain(exc)}") from exc
    removed = []
    try:
        for path in links:
            os.unlink(path)  # The link only, whatever it leads to. Works for junctions too.
            removed.append(path)
        done = disk.recycle(folder, ask_before_erasing=True)
    except OSError as exc:
        done = False
        reason = disk.explain(exc)
    else:
        reason = "Windows could not move it to the Recycle Bin."
    if not done:
        for path in removed:
            _put_back(path)
        raise InstanceError(f"The instance was not deleted. {reason}")


def _not_shared_yet(folder: Path) -> bool:
    places = {folder / name for name in installer.SHARED_DIRECTORIES}
    return any(not installer._is_directory_link(place) and place.is_dir() and any(place.iterdir()) for place in places)


def recover(game: Path) -> None:
    """An instance whose name was being tested when the launcher was closed gets it back."""
    with _TESTING:
        _recover(game)


def _recover(game: Path) -> None:
    try:
        for hidden in (game / installer.INSTANCES_DIRNAME).glob(_TEST_PREFIX + "*"):
            folder = hidden.with_name(hidden.name.removeprefix(_TEST_PREFIX))
            if not installer._is_directory_link(hidden) and not folder.exists():
                disk.rename(hidden, folder)
    except OSError:
        pass  # The next start tries again.


def _put_back(path: Path) -> None:
    """Play makes these again anyway, so this is a courtesy."""
    if path.name in installer.SHARED_DIRECTORIES and path.parent.is_dir() and not path.exists():
        try:
            installer._make_directory_link(path, installer.shared_data_directory(path.parents[2]) / path.name)
        except OSError:
            pass
