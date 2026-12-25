"""Local, append-only ZIP backups of world folders. Only core/autobackup.py deletes any, and only its own."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import os
from pathlib import Path
import tempfile
from typing import Optional
import uuid
import zipfile
import zlib

from core import disk, installer, mods
from core.instances import InstanceError, checked_path

FOLDER = "maestro-backups"
ROLLING = ".auto.zip"


def shared_saves(game: Path, instance: Path) -> list[Path]:
    """The sources that link_shared_data can merge on the next launch."""
    result = [installer.shared_data_directory(game) / "saves"]
    for folder in (instance / "saves", game / "saves"):
        if not installer._is_directory_link(folder) and folder.is_dir():
            result.append(folder)
    return result


def world_names(game: Path, saves: Path) -> list[str]:
    """Include a world with unreadable NBT in manual backups too."""
    checked_path(game, saves)
    if not saves.is_dir():
        return []
    result = []
    for folder in sorted(saves.iterdir()):
        if not folder.is_dir():
            continue
        if checked_path(game, folder / "level.dat").is_file():
            result.append(folder.name)
    return result


def _no_links(game: Path, folder: Path) -> None:
    """Moving a folder away must not reach anything outside it."""
    stack = [folder]
    while stack:
        for item in checked_path(game, stack.pop()).iterdir():
            if checked_path(game, item).is_dir():
                stack.append(item)


@dataclass(frozen=True)
class _File:
    path: Path
    name: str
    size: int
    modified: int


def _private_file(name: str) -> bool:
    lower = name.casefold()
    return lower.startswith((".env", "maestro_account", "launcher_account")) or lower.endswith(
        (".key", ".pem", ".pfx", ".dpapi"))


def is_open(world: Path) -> bool:
    """Minecraft holds a lock in each world it has open, and Windows then refuses to read that file."""
    try:
        with (world / "session.lock").open("rb") as handle:
            handle.read(1)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _scan(game: Path, saves: Path, names: list[str]) -> list[_File]:
    checked_path(game, saves)
    if saves.name != "saves" or not names:
        raise InstanceError("There are no worlds to back up here yet. Pick another instance.")
    files = []
    for name in sorted(set(names)):
        if not name or Path(name).name != name or name in (".", "..") or ":" in name:
            raise InstanceError("This world folder has an invalid name. Check your saves folder.")
        folder = checked_path(game, saves / name)
        if not checked_path(game, folder / "level.dat").is_file():
            raise InstanceError("A world changed since the last check. Close Minecraft and try again.")
        if is_open(folder):
            raise InstanceError("One of its worlds is open. Close Minecraft first, then try again.")
        stack = [folder]
        while stack:
            current = stack.pop()
            for item in sorted(current.iterdir()):
                checked_path(game, item)
                if item.is_dir():
                    stack.append(item)
                    continue
                if item.name.casefold() == "session.lock":
                    continue
                if not item.is_file() or _private_file(item.name):
                    raise InstanceError("A world contains an unexpected private file. Check your saves folder.")
                info = item.stat()
                if info.st_nlink > 1:
                    raise InstanceError("A world contains linked files. Use a regular world folder for backups.")
                files.append(_File(item, item.relative_to(saves).as_posix(), info.st_size, info.st_mtime_ns))
    return files


def _matches(archive: Path, files: list[_File]) -> bool:
    """Confirm content as well as file dates before reusing a previous backup."""
    try:
        with zipfile.ZipFile(archive) as saved:
            if len(saved.infolist()) != len(files):
                return False
            for file in files:
                info = saved.getinfo(file.name)
                if info.file_size != file.size:
                    return False
                crc = 0
                with file.path.open("rb") as stream:
                    for part in iter(lambda: stream.read(1024 * 1024), b""):
                        crc = zlib.crc32(part, crc)
                if crc != info.CRC:
                    return False
            return saved.testzip() is None
    except (KeyError, OSError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error):
        return False


def _reads_well(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    """What ZipFile.testzip does for all of them at once, which nobody could stop."""
    try:
        with archive.open(info) as stream:
            while stream.read(1024 * 1024):  # Its end checks the CRC.
                pass
        return True
    except zipfile.BadZipFile:
        return False


def origin(game: Path, saves: Path) -> bytes:
    """What a backup says about where its worlds were."""
    return saves.relative_to(game).as_posix().encode("utf-8", "replace")[:1000]


def save(
    game: Path, saves: Path, names: list[str], *,
    automatic: bool = False, rolling: bool = False, on_progress: Optional[installer.ProgressCallback] = None,
) -> Path:
    """Never replace a previous ZIP. Only publish after verifying every entry.

    ``automatic`` settles for an earlier backup with the same content. ``rolling``
    marks this one as core/autobackup.py's, which deletes it when newer ones are
    there; so only a rolling backup may settle for a rolling one.
    """
    def report(text: str, done: int, total: int) -> None:
        if on_progress:
            on_progress(installer.Progress(text, done, total))

    try:
        files = _scan(game, saves, names)
        directory = checked_path(game, game / FOLDER)
        directory.mkdir(parents=True, exist_ok=True)
        fingerprint = hashlib.sha256(os.fsencode(saves.relative_to(game)))
        for file in files:
            fingerprint.update(os.fsencode(f"{file.name}:{file.size}:{file.modified}\n"))
        suffix = fingerprint.hexdigest()[:20]
        if automatic:
            earlier = [*directory.glob(f"Worlds-*-{suffix}.zip"), *(directory.glob(f"Worlds-*-{suffix}{ROLLING}") if rolling else ())]
            for candidate in earlier:
                report("Checking the previous world backup…", 0, len(files))
                if _matches(checked_path(game, candidate), files) and files == _scan(game, saves, names):
                    report("World backup verified.", len(files), len(files))
                    return candidate
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        final = directory / f"Worlds-{stamp}-{uuid.uuid4().hex[:8]}-{suffix}{ROLLING if rolling else '.zip'}"
        mods.clear_abandoned(directory, ".writing-")
        with tempfile.TemporaryDirectory(dir=directory, prefix=".writing-") as stage:
            partial = Path(stage) / "worlds.zip"
            with zipfile.ZipFile(partial, "x", zipfile.ZIP_DEFLATED, compresslevel=1,
                                 strict_timestamps=False) as archive:
                for i, file in enumerate(files):
                    report("Backing up worlds…", i, len(files) + 1)
                    archive.write(file.path, file.name)
                # Two instances can each have a "New World": storage.py must not count them as one.
                archive.comment = origin(game, saves)
            with zipfile.ZipFile(partial) as archive:
                for info in archive.infolist():
                    report("Verifying world backup…", len(files), len(files) + 1)
                    if not _reads_well(archive, info):
                        raise InstanceError("The world backup failed verification. Check your drive and try again.")
            if files != _scan(game, saves, names):
                raise InstanceError("A world changed during backup. Close Minecraft and try again.")
            disk.rename(partial, final)
        report("World backup verified.", 1, 1)
        return final
    except InstanceError:
        raise
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError, EOFError, zlib.error) as exc:
        raise InstanceError(
            f"Could not finish the world backup. {disk.explain(exc)}"
        ) from exc
