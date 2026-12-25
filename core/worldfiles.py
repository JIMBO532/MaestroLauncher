"""Worlds as files: list, duplicate, delete, and restore from a backup ZIP.

Nothing here writes into a world. A new one is built completely in the backups
folder and then moved into place; one that is replaced is saved to a verified
ZIP first and goes to the Recycle Bin after.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from core import backups, disk, installer, mods, mrpack, worlds
from core.instances import InstanceError, Source, checked_path

ARCHIVE = re.compile(r"Worlds-(\d{8}-\d{6})-[0-9a-f]{8}-[0-9a-f]{20}(?:\.auto)?\.zip")
LEVEL_LIMIT = worlds.LEVEL_LIMIT
SPARE_BYTES = 256 * 1024 * 1024  # left free on the drive after unpacking


@dataclass(frozen=True)
class WorldInfo:
    root: str  # "own", "shared" or "game", see roots()
    folder: str
    name: str
    size: int
    version: str  # "" when the world does not say
    last_played: int  # seconds, 0 when unknown
    readable: bool


@dataclass(frozen=True)
class Archive:
    name: str
    created: int
    size: int
    worlds: tuple[tuple[str, str, str], ...]  # folder, name, version
    origin: bytes = b""  # the saves folder it came from; empty in backups made before this was written down

    @property
    def automatic(self) -> bool:
        return self.name.endswith(backups.ROLLING)


def roots(source: Source) -> dict[str, Path]:
    """Every folder this selection's worlds can be in. Built-in versions gather theirs on the next Play."""
    if not source.shared:
        return {"own": source.content("saves")}
    shared, *others = backups.shared_saves(source.game, source.folder)
    found = {"shared": shared}
    for path in others:
        found["game" if path == source.game / "saves" else "own"] = path
    return found


def home(source: Source) -> Path:
    """Where a new world goes so that the game shows it."""
    if source.shared and not installer._links_supported(source.game, source.game):
        return checked_path(source.game, source.folder / "saves")  # exFAT, FAT32: a version only sees its own folder.
    return next(iter(roots(source).values()))


def _described(level: Path, folder: str) -> tuple[str, str, int, bool]:
    try:
        if level.stat().st_size > LEVEL_LIMIT:
            raise worlds.WorldError("too large")
        data = worlds.read_level_dat(level).get("Data")
        if not isinstance(data, dict):
            raise worlds.WorldError("no Data")
    except (worlds.WorldError, OSError, AttributeError, MemoryError):
        return folder, "", 0, False
    version = data.get("Version")
    version = version.get("Name") if isinstance(version, dict) else ""
    name, played = data.get("LevelName"), data.get("LastPlayed")
    return (
        name[:200] if isinstance(name, str) and name.strip() else folder,
        version[:40] if isinstance(version, str) else "",
        played // 1000 if isinstance(played, int) and 0 < played < 10**14 else 0,
        True,
    )


def _size(folder: Path) -> int:
    total, stack = 0, [folder]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if getattr(info, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(Path(entry.path))
                    else:
                        total += info.st_size
        except OSError:
            continue  # Vanished or locked while looking: a size is not worth failing over.
    return total


def list_worlds(source: Source) -> list[WorldInfo]:
    """Most recently played first. A world that cannot be read is listed too, by its folder."""
    found = []
    for root, saves in roots(source).items():
        try:
            names = backups.world_names(source.game, saves)
        except OSError as exc:
            raise InstanceError(f"Could not read the worlds. {disk.explain(exc)}") from exc
        for folder in names:
            name, version, played, readable = _described(saves / folder / "level.dat", folder)
            found.append(WorldInfo(root, folder, name, _size(saves / folder), version, played, readable))
    return sorted(found, key=lambda item: (-item.last_played, item.name.casefold()))


def locate(source: Source, root: str, folder: str) -> tuple[Path, Path]:
    """(saves, world) for something the page named, if it is really in the list."""
    saves = roots(source).get(root)
    if saves is None or folder not in backups.world_names(source.game, saves):
        raise InstanceError("That world is not there any more. Refresh the list.")
    return saves, checked_path(source.game, saves / folder)


def _free_name(saves: Path, wanted: str) -> str:
    taken = {item.name.casefold() for item in saves.iterdir()} if saves.is_dir() else set()
    name, number = wanted, 2
    while name.casefold() in taken:
        name, number = f"{wanted} {number}", number + 1
    return name


def _room_for(folder: Path, size: int) -> None:
    if shutil.disk_usage(folder).free < size + SPARE_BYTES:
        raise InstanceError("There is not enough free space on this drive. Free some space, then try again.")


def duplicate(source: Source, root: str, folder: str, on_progress: Optional[installer.ProgressCallback] = None) -> str:
    """A second, separate copy next to the first. Returns its folder name."""
    saves, _ = locate(source, root, folder)
    try:
        files = backups._scan(source.game, saves, [folder])
        work = checked_path(source.game, source.game / backups.FOLDER)
        work.mkdir(parents=True, exist_ok=True)
        _room_for(work, sum(file.size for file in files))
        mods.clear_abandoned(work, ".writing-")
        with tempfile.TemporaryDirectory(dir=work, prefix=".writing-") as stage:
            for number, file in enumerate(files):
                if on_progress:
                    on_progress(installer.Progress("Copying the world…", number, len(files)))
                target = Path(stage) / file.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file.path, target)
            if files != backups._scan(source.game, saves, [folder]):
                raise InstanceError("The world changed while it was copied. Close Minecraft and try again.")
            name = _free_name(saves, f"{folder} - copy")
            disk.rename(Path(stage) / folder, saves / name)
        return name
    except OSError as exc:
        raise InstanceError(f"Could not copy the world. {disk.explain(exc)}") from exc


def delete(source: Source, root: str, folder: str) -> None:
    """To the Recycle Bin, whole or not at all."""
    saves, world = locate(source, root, folder)
    backups._no_links(source.game, world)
    try:
        aside = saves / _free_name(saves, f"{folder} - deleting")
        disk.rename(world, aside)  # Fails while anything in it is open.
        disk.rename(aside, world, seconds=10)  # A virus scanner may be looking at it.
    except OSError as exc:
        raise InstanceError(f"Could not delete the world. {disk.explain(exc)}") from exc
    if not disk.recycle(world, ask_before_erasing=True):
        raise InstanceError("Windows could not move the world to the Recycle Bin. It was not deleted.")


# -- backups -------------------------------------------------------------------------


def _entries(archive: zipfile.ZipFile) -> dict[str, list[zipfile.ZipInfo]]:
    """The files of each world in a backup. Anything odd about one entry spoils the file."""
    found: dict[str, list[zipfile.ZipInfo]] = {}
    seen = set()
    for info in archive.infolist():
        if info.is_dir():
            continue
        parts = mrpack._check_relative_path(info.filename)
        if len(parts) < 2 or mrpack._is_symlink_entry(info) or info.flag_bits & 1 or info.filename.casefold() in seen:
            raise InstanceError("This backup is damaged or was not made by this launcher.")
        seen.add(info.filename.casefold())
        found.setdefault(parts[0], []).append(info)
    return {world: infos for world, infos in found.items() if any(info.filename == f"{world}/level.dat" for info in infos)}


def _archive_path(game: Path, name: str) -> Path:
    if not isinstance(name, str) or not ARCHIVE.fullmatch(name):
        raise InstanceError("Pick a backup from the list.")
    path = checked_path(game, game / backups.FOLDER / name)
    if not path.is_file():
        raise InstanceError("That backup is not there any more. Refresh the list.")
    return path


def _origin(archive: Path) -> bytes:
    try:
        with zipfile.ZipFile(archive) as saved:
            return saved.comment
    except (OSError, zipfile.BadZipFile, NotImplementedError):
        return b""


def list_archives(game: Path) -> list[Archive]:
    """Newest first. One that cannot be opened is left out, not hidden behind an error."""
    folder = checked_path(game, game / backups.FOLDER)
    found = []
    for path in sorted(folder.glob("Worlds-*.zip"), reverse=True) if folder.is_dir() else []:
        match = ARCHIVE.fullmatch(path.name)
        if not match:
            continue
        try:
            with zipfile.ZipFile(checked_path(game, path)) as archive, tempfile.TemporaryDirectory(prefix="maestro-level-") as temp:
                inside, origin = [], archive.comment
                for world in _entries(archive):
                    info = archive.getinfo(f"{world}/level.dat")
                    level = Path(temp) / "level.dat"
                    level.write_bytes(archive.read(info) if info.file_size <= LEVEL_LIMIT else b"")
                    name, version, _, _ = _described(level, world)
                    inside.append((world, name, version))
            created = int(datetime.strptime(match[1], "%Y%m%d-%H%M%S").timestamp())
            if inside:
                found.append(Archive(path.name, created, path.stat().st_size, tuple(inside), origin))
        except (OSError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
            continue
    return found


def _unpack(archive: Path, folder: str, stage: Path, on_progress: Optional[installer.ProgressCallback]) -> Path:
    with zipfile.ZipFile(archive) as saved:
        infos = _entries(saved).get(folder)
        if not infos:
            raise InstanceError("That world is not in this backup.")
        _room_for(stage, sum(info.file_size for info in infos))
        for number, info in enumerate(infos):
            if on_progress:
                on_progress(installer.Progress("Unpacking the backup…", number, len(infos)))
            target = mrpack.safe_destination(stage, info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with saved.open(info) as source, target.open("xb") as output:  # Checks each file's CRC at its end.
                left = info.file_size
                while part := source.read(io.DEFAULT_BUFFER_SIZE * 8):
                    left -= len(part)
                    if left < 0:
                        raise zipfile.BadZipFile("larger than it says")
                    output.write(part)
    return stage / folder


@dataclass(frozen=True)
class Restored:
    folder: str
    safety: Optional[str]  # the ZIP of the world that was replaced


def restore(
    source: Source, archive_name: str, folder: str, *, as_copy: bool = False,
    on_progress: Optional[installer.ProgressCallback] = None,
) -> Restored:
    """Put one world of a backup back. The world it replaces is saved first."""
    archive = _archive_path(source.game, archive_name)
    places = roots(source)
    with_it = [path for path in places.values() if (path / folder).exists()]
    if len(with_it) > 1:  # A world of this version and a shared one can have the same name.
        with_it.sort(key=lambda path: backups.origin(source.game, path) != _origin(archive))
    saves = with_it[0] if with_it else home(source)
    checked_path(source.game, saves)
    try:
        saves.mkdir(parents=True, exist_ok=True)
        mods.clear_abandoned(archive.parent, ".writing-")
        with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".writing-") as stage:
            fresh = _unpack(archive, folder, Path(stage), on_progress)
            name = _free_name(saves, folder + (" - restored" if as_copy else ""))
            if as_copy or name == folder:
                disk.rename(fresh, saves / name)
                return Restored(name, None)
            return Restored(folder, _swap(source, saves, folder, fresh, on_progress))
    except InstanceError:
        raise
    except mrpack.PackError as exc:
        raise InstanceError("This backup is damaged or was not made by this launcher.") from exc
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as exc:
        raise InstanceError("This backup is damaged. Your current world was not changed.") from exc
    except OSError as exc:
        raise InstanceError(f"Could not restore the world. {disk.explain(exc)}") from exc


def _swap(
    source: Source, saves: Path, folder: str, fresh: Path, on_progress: Optional[installer.ProgressCallback],
) -> Optional[str]:
    current = checked_path(source.game, saves / folder)
    backups._no_links(source.game, current)
    safety = None
    if (current / "level.dat").is_file():
        safety = backups.save(source.game, saves, [folder], on_progress=on_progress).name
    # Not in the temporary folder: if the PC stops right here, this is still the world, under a name that says so.
    aside = source.game / backups.FOLDER / f"Replaced-{datetime.now():%Y%m%d-%H%M%S}-{folder}"
    disk.rename(current, aside)
    try:
        disk.rename(fresh, current)
    except OSError:
        try:
            disk.rename(aside, current, seconds=10)
        except OSError as exc:
            raise InstanceError(f"Could not put your world back. It is safe in the folder {backups.FOLDER}, as {aside.name}.") from exc
        raise
    disk.recycle(aside, ask_before_erasing=safety is None)  # If it stays, it is in the backups folder, which is a fine place for it.
    return safety
