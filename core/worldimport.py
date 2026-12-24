"""Inspect a ZIP and bring one new world into saves in a single move."""

from __future__ import annotations

import hashlib
import io
import re
import struct
import tempfile
import threading
import zipfile
import zlib
from contextlib import nullcontext
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from core import backups, disk, mods, mrpack, worldfiles, worlds
from core.installer import Progress, ProgressCallback
from core.instances import InstanceError, Source, checked_path

MAX_ENTRIES = 100_000
MAX_BYTES = 8 * 1024**3
_UNSAFE = "This ZIP contains unsafe or conflicting file names. Choose another world ZIP."
_LOCKED = "This ZIP has a password. Extract it, then make a new ZIP without one."
_DAMAGED = "This world ZIP is damaged or unsupported. Try another copy."
_CHANGED = "The ZIP changed since you picked it. Choose it again."
_BAD_LEVEL = "Could not read level.dat. Try another copy of the world."


class ImportCancelled(InstanceError):
    """The player stopped the import."""


@dataclass(frozen=True)
class FoundWorld:
    name: str
    folder: str
    version: str
    data_version: Optional[int]
    size: int
    files: int
    stamp: tuple[int, int]
    digest: str = ""  # of every name and checksum: the same size and time can hide another file


def _folder(wanted: str, name: str) -> str:
    for value in (wanted, name):
        clean = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]', "", value).lstrip(" -")[:64].rstrip(" .")
        if clean and clean.split(".", 1)[0].rstrip().upper() not in mrpack._WINDOWS_RESERVED:
            return clean
    return "Imported world"


def _entries(saved: zipfile.ZipFile) -> tuple[str, dict[str, zipfile.ZipInfo]]:
    infos = saved.infolist()
    if len(infos) > MAX_ENTRIES or sum(info.file_size for info in infos) > MAX_BYTES:
        raise InstanceError("This ZIP is too large to import. Choose a smaller world ZIP.")

    files, directories, candidates = set(), {}, []
    seen = set()
    for info in infos:
        path = info.orig_filename.removesuffix("/")
        if (not path or len(path) > 4096 or path.startswith("/") or "\\" in path or "\0" in path
                or re.search(r"(^|/)([a-zA-Z]:|\.\.(/|$))", path)
                or mrpack._is_symlink_entry(info)):
            raise InstanceError(_UNSAFE)
        if info.flag_bits & 0x41:
            raise InstanceError(_LOCKED)
        key = path.casefold()
        if key in seen or (not info.is_dir() and key in directories):
            raise InstanceError(_UNSAFE)
        seen.add(key)
        parent, _, name = path.rpartition("/")
        current = path if info.is_dir() else parent
        while current:
            lower = current.casefold()
            if lower in files or directories.get(lower, current) != current:
                raise InstanceError(_UNSAFE)
            if lower in directories:
                break
            directories[lower] = current
            current = current.rpartition("/")[0]
        if info.is_dir():
            continue
        files.add(key)
        if key.startswith("__macosx/") or name.startswith("._"):
            continue
        if name.casefold() == "level.dat":
            candidates.append(parent + "/" if parent else "")

    if not candidates:
        raise InstanceError("No world found. Choose a ZIP containing level.dat.")
    prefix = min(candidates, key=len)
    # A level.dat deeper down is a leftover, unless it has land of its own.
    if any(not candidate.startswith(prefix) or candidate != prefix and candidate.casefold() + "region" in directories
           for candidate in candidates):
        raise InstanceError("This ZIP contains more than one world. Choose a ZIP with just one world.")

    selected = {}
    for info in infos:
        path = info.orig_filename
        if not path.startswith(prefix) or path == prefix or path.casefold().startswith("__macosx/"):
            continue
        relative = path[len(prefix):].removesuffix("/")
        if not info.is_dir() and relative.rsplit("/", 1)[-1].startswith("._"):
            continue
        name = mrpack._check_relative_path(relative)[-1]
        if info.is_dir() or name.casefold() == "session.lock":
            continue
        if backups._private_file(name):
            raise InstanceError("This world contains a private file. Remove it from the ZIP and try again.")
        # zipfile's other decompressors may expand a whole stream in one read.
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise InstanceError(_DAMAGED)
        if name.casefold() == "level.dat":
            if info.file_size > worldfiles.LEVEL_LIMIT:
                raise InstanceError("This level.dat is too large to read. Try another copy of the world.")
            relative = relative[:-len(name)] + "level.dat"
        selected[relative] = info
    return prefix.rstrip("/").rsplit("/", 1)[-1], selected


def _cancel(event: Optional[threading.Event]) -> None:
    if event is not None and event.is_set():
        raise ImportCancelled("World import cancelled.")


def _stamp(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_size, info.st_mtime_ns


def _read(
    path: Path, stage: Optional[Path] = None, expected: Optional[FoundWorld] = None,
    on_progress: Optional[ProgressCallback] = None, cancel_event: Optional[threading.Event] = None,
) -> FoundWorld:
    try:
        stamp = _stamp(path)
        if expected and stamp != expected.stamp:
            raise InstanceError(_CHANGED)
        with zipfile.ZipFile(path) as saved:
            folder, entries = _entries(saved)
            size = sum(info.file_size for info in entries.values())
            if stage:
                worldfiles._room_for(stage, size)
            digest = hashlib.sha256(repr([(name, info.CRC, info.file_size) for name, info in entries.items()]).encode("utf-8", "replace"))
            level = io.BytesIO()
            total = 0
            for relative, info in entries.items():
                _cancel(cancel_event)
                target = None
                if stage:
                    target = mrpack.safe_destination(stage, relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                # ZipExtFile otherwise silently truncates at the declared length.
                probe = copy(info)
                probe.file_size += 1
                left = info.file_size
                with saved.open(probe) as source, (target.open("xb") if target else nullcontext()) as output:
                    while chunk := source.read(65536):
                        _cancel(cancel_event)
                        left -= len(chunk)
                        total += len(chunk)
                        if left < 0 or total > MAX_BYTES:
                            raise InstanceError(_DAMAGED)
                        if relative == "level.dat":
                            level.write(chunk)
                        if output:
                            output.write(chunk)
                        if on_progress:
                            on_progress(Progress("Importing the world…", total, size, unit="bytes"))
                    if left:
                        raise InstanceError(_DAMAGED)
        if stamp != _stamp(path):
            raise InstanceError(_CHANGED)
        data = worlds._parse_level(level.getvalue(), worldfiles.LEVEL_LIMIT).get("Data")
        if not isinstance(data, dict):
            raise InstanceError(_BAD_LEVEL)
        name = data.get("LevelName")
        name = re.sub("§.", "", name, flags=re.DOTALL).strip()[:200] if isinstance(name, str) else ""
        folder = _folder(folder or path.stem, name)
        version = data.get("Version")
        version = version.get("Name") if isinstance(version, dict) else ""
        number = data.get("DataVersion")
        found = FoundWorld(name or folder, folder, version if isinstance(version, str) else "",
                           number if isinstance(number, int) else None, size, len(entries), stamp, digest.hexdigest())
        if expected and found != expected:
            raise InstanceError(_CHANGED)
        return found
    except InstanceError:
        raise
    except worlds.WorldError as exc:
        raise InstanceError(_BAD_LEVEL) from exc
    except mrpack.PackError as exc:
        raise InstanceError(_UNSAFE) from exc
    except OSError as exc:
        raise InstanceError(f"Could not import the world. {disk.explain(exc)}") from exc
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, zlib.error, struct.error,
            ValueError, OverflowError, MemoryError) as exc:
        raise InstanceError(_DAMAGED) from exc


def inspect(archive: Path | str) -> FoundWorld:
    return _read(Path(archive))


def compare(found: FoundWorld, version: str, game: Path | str) -> str:
    target = worlds.client_world_version(version, game)
    if target is None:
        return "same" if found.version == version else "unknown"
    if found.data_version is None or found.data_version < target:
        return "older"
    return "same" if found.data_version == target else "newer"


def _place(source: Source, stage: Path, wanted: str, cancel_event: Optional[threading.Event]) -> str:
    roots = [checked_path(source.game, root) for root in worldfiles.roots(source).values()]
    saves = checked_path(source.game, worldfiles.home(source))
    taken = {item.name.casefold() for root in roots if root.is_dir() for item in root.iterdir()}
    created = False
    try:
        if not saves.exists():
            saves.mkdir(parents=True)
            created = True
        number = 1
        while number <= len(taken) + MAX_ENTRIES:
            suffix = f" {number}" if number > 1 else ""
            name = wanted[:64 - len(suffix)].rstrip(" .") + suffix
            number += 1
            if name.casefold() in taken:
                continue
            _cancel(cancel_event)
            try:
                disk.rename(stage, saves / name)
                return name
            except FileExistsError:
                continue  # Another program got there first.
        raise InstanceError("Could not find a free world name. Rename the ZIP and try again.")
    except BaseException:
        if created:
            try:
                saves.rmdir()
            except OSError:
                pass  # Another program may now be using it.
        raise


def import_world(
    source: Source, archive: Path | str, found: FoundWorld, on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    _cancel(cancel_event)
    try:
        work = checked_path(source.game, source.game / backups.FOLDER)
        work.mkdir(parents=True, exist_ok=True)
        mods.clear_abandoned(work, ".writing-")
        stage = Path(tempfile.mkdtemp(dir=work, prefix=".writing-"))
        try:
            checked = _read(Path(archive), stage, found, on_progress, cancel_event)
            return _place(source, stage, checked.folder, cancel_event)
        except BaseException:
            mrpack._remove_tree(stage)
            raise
    except OSError as exc:
        raise InstanceError(f"Could not import the world. {disk.explain(exc)}") from exc
