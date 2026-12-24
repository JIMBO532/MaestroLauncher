"""Moving an imported modpack to another version of itself, in place.

A pack records which files it brought (``mrpack.FILES_NAME``: path, SHA-1 and mod
ID), so an update knows its own files from the player's:

* worlds are never touched, not even when the pack ships one;
* mods the player added stay; one the pack now brings itself makes way for it;
* a mod switched off or deleted stays that way in its new version;
* a settings file the player (or the game) changed stays, an untouched one follows the pack.

Everything is downloaded into a work folder first. The swap itself is a list of
moves with a journal: if one fails they are all taken back, and if the launcher
is killed the next look at the pack takes them back.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from core import dependencies, disk, loaders, modundo, mrpack
from core.installer import InstallError, Progress, ProgressCallback, install_loader, install_version
from core.modmanager import ModManagerCancelled
from core.mods import _sha1
from core.mrpack import PackCancelled, PackError, PackIndex, PackInstance, PackVersion

LOG = logging.getLogger("maestro.packupdate")
WORK = ".maestro-pack-update"
JOURNAL = "journal.json"
OFF = ".disabled"

_updating: set[str] = set()
_lock = threading.Lock()


@dataclass
class Report:
    pack: PackInstance
    changed: int = 0
    removed: int = 0
    kept: list[str] = field(default_factory=list)  # settings the player had changed
    replaced: list[str] = field(default_factory=list)  # the player's own copies the pack now brings


@dataclass
class _Plan:
    """Paths are relative, with forward slashes."""

    put: dict[str, str] = field(default_factory=dict)  # staged path -> where it goes
    take: list[str] = field(default_factory=list)  # what leaves the instance
    kept: list[str] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)


def newer_versions(pack: PackInstance) -> list[PackVersion]:
    """Versions published after the installed one, stable ones first. Needs the internet."""
    if not pack.project_id:
        raise PackError("This modpack came from a file, so there is nowhere to look for updates. Use Update from file.")
    versions = mrpack.list_pack_versions(pack.project_id)
    current = next((v for v in versions if v.version_id == pack.version_id), None)
    if current is None:
        # Taken down since: everything there is may be newer.
        try:  # Written down in this PC's time; Modrinth's is UTC.
            since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.mktime(time.strptime(pack.installed_at, "%Y-%m-%dT%H:%M:%S"))))
        except (ValueError, OverflowError):
            since = pack.installed_at
        return [v for v in versions if v.date_published[:19] > since]
    return [v for v in versions if v.date_published > current.date_published]


def recorded_files(pack: PackInstance, work: Path, on_progress: Optional[ProgressCallback] = None,
                   cancel_event: Optional[threading.Event] = None) -> dict:
    """What the installed version brought. A pack from an older launcher has no record: read it off its own .mrpack."""
    record = mrpack.read_files(pack.directory)
    if record:
        return record
    unknown = PackError("The launcher doesn't know which files belong to this modpack, because it was imported by an "
                        "older version from a file. Import the new version as its own instance instead.")
    if not pack.project_id or not pack.version_id:
        raise unknown
    version = next((v for v in mrpack.list_pack_versions(pack.project_id) if v.version_id == pack.version_id), None)
    if version is None:
        raise unknown
    path = mrpack.download_pack_version(version, work / "previous", on_progress, cancel_event)
    index = mrpack.read_pack(path)
    files = {f.path: {"sha1": f.sha1, "mod": ""} for f in index.client_files(True)}
    unpacked = work / "previous-files"
    unpacked.mkdir()
    with zipfile.ZipFile(path) as archive:
        mrpack._extract(archive, mrpack._overrides_plan(archive, unpacked), cancel_event)
    files.update(mrpack.describe_files(unpacked))
    optional = [f for f in index.client_files(True) if f.client == "optional"]
    took_optional = not optional or any(_present(pack.directory, f.path) for f in optional)
    return {"optional": took_optional, "files": files}


def _present(root: Path, relative: str) -> Optional[str]:
    """Where a file is now: under its name, or switched off."""
    return next((name for name in (relative, relative + OFF) if (root / name).is_file()), None)


def _is_mod(relative: str) -> bool:
    return relative.lower().startswith("mods/") and relative.lower().endswith(".jar")


def _plan(root: Path, old: dict[str, dict], new: dict[str, dict]) -> _Plan:
    """What has to move. ``new`` holds every file of the new version that may be wanted, already hashed."""
    plan = _Plan()
    on_disk: dict[str, str] = {}  # mod ID -> the jar there now, on or off
    for path in sorted((root / "mods").glob("*")):
        name = path.name.lower()
        if name.endswith((".jar", ".jar" + OFF)) and path.is_file():
            jar = dependencies.read_jar(path)
            if jar and jar.mod_id:
                on_disk.setdefault(jar.mod_id, f"mods/{path.name}")
    old_mods = {entry["mod"] for entry in old.values() if entry.get("mod")}
    # Windows sees Demo.jar and demo.jar as one file, so they are one here too.
    brought = {relative.lower(): entry for relative, entry in old.items()}
    staying = {relative.lower() for relative in new}

    taken: set[str] = set()

    def take(relative: str) -> None:
        if relative.lower() not in taken:
            taken.add(relative.lower())
            plan.take.append(relative)

    for relative, entry in new.items():
        if relative.lower().startswith("saves/"):
            continue
        before = brought.get(relative.lower())
        here = _present(root, relative)
        same_file = here and _sha1(root / here) == entry["sha1"]
        if same_file:
            continue
        if _is_mod(relative):
            here = here or on_disk.get(entry.get("mod") or "")
            if here is None:
                # Gone from the folder although the installed version brought it: deleted on purpose.
                if (before and before["sha1"] == entry["sha1"]) or entry.get("mod") in old_mods:
                    continue
                plan.put[relative] = relative
                continue
            installed = brought.get(here.removesuffix(OFF).lower())
            if not installed or _sha1(root / here) != installed["sha1"]:
                plan.replaced.append(Path(here).name)
            take(here)
            plan.put[relative] = relative + (OFF if here.endswith(OFF) else "")
        elif here is None:
            if not (before and before["sha1"] == entry["sha1"]):
                plan.put[relative] = relative
        elif before and _sha1(root / here) == before["sha1"]:
            take(here)
            plan.put[relative] = here
        else:
            plan.kept.append(relative)

    for relative, entry in old.items():
        if relative.lower() in staying or relative.lower().startswith("saves/"):
            continue
        here = _present(root, relative)
        if here and here.lower() not in taken and _sha1(root / here) == entry["sha1"]:
            take(here)
    return plan


def roll_back(instance: Path) -> bool:
    """Take an unfinished update back. True when the pack is whole again (or always was)."""
    work = instance / WORK
    journal = work / JOURNAL
    try:
        data = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        shutil.rmtree(work, ignore_errors=True)
        return True
    except (OSError, ValueError):
        return False  # The journal is written before the first move, whole or not at all.
    whole = True
    for staged, target in reversed(list(data["put"].items())):
        try:
            place = mrpack.safe_destination(instance, target)
            if not (work / "new" / staged).exists() and place.is_file():
                disk.rename(place, work / "new" / staged)
        except (OSError, PackError):
            whole = False
    for relative in reversed(data["take"]):
        kept = work / "old" / relative
        try:
            place = mrpack.safe_destination(instance, relative)
            if kept.exists():
                place.parent.mkdir(parents=True, exist_ok=True)
                disk.rename(kept, place)
        except (OSError, PackError):
            whole = False
    if whole:
        journal.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
    LOG.warning("An unfinished modpack update was taken back%s.", "" if whole else ", but not completely")
    return whole


def recover(instance: Path) -> None:
    """Called whenever a pack is read: finish undoing an update the launcher did not survive."""
    if not (instance / WORK).is_dir():
        return
    with _lock:
        if str(instance) in _updating:
            return
        roll_back(instance)


def _apply(instance: Path, work: Path, plan: _Plan) -> None:
    disk.write_json(work / JOURNAL, {"put": plan.put, "take": plan.take})
    try:
        for relative in plan.take:
            kept = work / "old" / relative
            kept.parent.mkdir(parents=True, exist_ok=True)
            disk.rename(instance / relative, kept)
        for staged, target in plan.put.items():
            place = mrpack.safe_destination(instance, target)
            place.parent.mkdir(parents=True, exist_ok=True)
            disk.rename(work / "new" / staged, place)
        (work / JOURNAL).unlink()  # From here on it has happened.
    except OSError as exc:
        whole = roll_back(instance)
        raise PackError(
            ("The modpack was not updated and is as it was. " if whole else
             "The modpack was not updated. Close Minecraft and restart the launcher to put it back as it was. ")
            + disk.explain(exc)
        ) from exc


def update_pack(
    pack: PackInstance, pack_path: Path | str, game_directory: Path | str,
    on_progress: Optional[ProgressCallback] = None, cancel_event: Optional[threading.Event] = None,
    version_id: Optional[str] = None,
) -> Report:
    """Turn ``pack`` into the version in ``pack_path``. On any error or cancel it stays as it was."""
    instance = pack.directory
    with _lock:
        if str(instance) in _updating:
            raise PackError("This modpack is already being updated.")
        _updating.add(str(instance))
    try:
        return _update(pack, Path(pack_path), Path(game_directory), on_progress, cancel_event, version_id)
    except ModManagerCancelled as exc:
        raise PackCancelled("Pack update cancelled.") from exc
    except OSError as exc:
        raise PackError(f"The modpack was not updated. {disk.explain(exc)}") from exc
    except (zipfile.BadZipFile, *mrpack._UNREADABLE) as exc:
        raise PackError("This pack file is damaged and can't be unpacked.") from exc
    finally:
        # A journal still there means moves that could not be taken back yet; recover() tries again.
        if not (instance / WORK / JOURNAL).exists():
            shutil.rmtree(instance / WORK, ignore_errors=True)
        with _lock:
            _updating.discard(str(instance))


def _update(pack: PackInstance, pack_path: Path, game: Path, on_progress: Optional[ProgressCallback],
            cancel_event: Optional[threading.Event], version_id: Optional[str]) -> Report:
    instance, work = pack.directory, pack.directory / WORK
    if work.exists() and not roll_back(instance):
        raise PackError("An earlier update could not be taken back yet. Close Minecraft, restart the launcher and try again.")
    index: PackIndex = mrpack.read_pack(pack_path)
    mrpack.check_loader(index)
    stage = work / "new"
    stage.mkdir(parents=True)

    def emit(status: str, current: int = 0, total: int = 0) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled("Pack update cancelled.")
        if on_progress:
            on_progress(Progress(status, current, total))

    emit("Looking at the installed files")
    record = recorded_files(pack, work, on_progress, cancel_event)
    old: dict[str, dict] = record["files"]
    files = [f for f in index.client_files(record["optional"]) if not f.path.lower().startswith("saves/")]
    # What is here already, byte for byte, is not downloaded again.
    fetch, same = [], {}
    for file in files:
        here = _present(instance, file.path)
        if here and file.sha1 and _sha1(instance / here) == file.sha1:
            same[file.path] = {"sha1": file.sha1, "mod": _mod_id(instance / here)}
        else:
            fetch.append(file)
    destinations = [mrpack.safe_destination(stage, f.path) for f in fetch]
    with zipfile.ZipFile(pack_path) as archive:
        overrides = [entry for entry in mrpack._overrides_plan(archive, stage)
                     if entry[0].filename.split("/")[1].lower() != "saves"]
        mrpack._download_all(fetch, destinations, on_progress, cancel_event)
        emit("Copying pack settings")
        mrpack._extract(archive, overrides, cancel_event)

    emit(f"Installing Minecraft {index.minecraft_version}")
    launch_id = index.minecraft_version
    try:
        install_version(index.minecraft_version, game, on_progress)
        if index.loader_version:
            emit(f"Installing {loaders.label(index.loader)} {index.loader_version}")
            launch_id = install_loader(index.loader, index.minecraft_version, game, loader_version=index.loader_version,
                                       on_progress=on_progress)
    except InstallError as exc:
        raise PackError(f"The modpack was not updated: installing the game failed. {exc}") from exc

    emit("Updating the modpack")
    new = {**same, **mrpack.describe_files(stage)}
    plan = _plan(instance, old, new)
    mrpack.write_info(stage, index, slug=pack.slug, launch_id=launch_id,
                      project_id=pack.project_id if version_id else None, version_id=version_id)
    disk.write_json(stage / mrpack.FILES_NAME, {"optional": record["optional"], "files": new})
    for name in (mrpack.FILES_NAME, mrpack.PACK_INFO_NAME):
        if (instance / name).exists():
            plan.take.append(name)
        plan.put[name] = name
    emit("Updating the modpack")
    _apply(instance, work, plan)

    disk.recycle(work / "old")
    try:
        modundo.forget(instance)  # Those jars belong to the version that is gone.
    except OSError:
        pass
    updated = mrpack.read_pack_instance(instance)
    if updated is None:
        raise PackError("The modpack was updated, but its record can't be read. Import it again.")
    return Report(updated, len(plan.put) - 2, len(plan.take) - 2, plan.kept, plan.replaced)


def _mod_id(path: Path) -> str:
    jar = dependencies.read_jar(path)
    return jar.mod_id if jar else ""
