"""Copy the game's settings from one instance to another, and take it back.

What was there before is kept in the instance until the next copy. The kept
files and a note about them are written first, so a launcher that is killed
halfway still leaves something Undo can use.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from core import backups, disk, installer, mods, transfer, worlds
from core.instances import InstanceError, Source, checked_path

OPTIONS, SERVERS, CONFIG = "options", "servers", "config"
FILES = {OPTIONS: "options.txt", SERVERS: "servers.dat", CONFIG: "config"}
UNDO = ".maestro-settings-undo"
RECORD = "undo.json"
_STAGE = ".settings-"


def _place(source: Source, item: str) -> Path:
    """Where the game reads it. Built-in versions share one options.txt through hard links."""
    local = source.folder / FILES[item]
    if item == OPTIONS and source.shared:
        shared = checked_path(source.game, installer.shared_data_directory(source.game) / FILES[item])
        if shared.exists() or not local.exists():
            return shared
    return checked_path(source.game, local)


def _config(source: Source) -> list[transfer.File]:
    return transfer.scan(source.folder, [FILES[CONFIG]], lambda path: backups._private_file(path.name))[0]


def available(source: Source, target: Optional[Source] = None) -> list[str]:
    """What ``source`` has to give. Without what ``target`` shares with it anyway."""
    found = []
    for item in FILES:
        place = _place(source, item)
        if target is not None and place == _place(target, item):
            continue
        if _config(source) if item == CONFIG else place.is_file() and place.stat().st_size:
            found.append(item)
    return found


def compare(source: Source, version: str) -> str:
    """How the settings' Minecraft relates to ``version``: "newer", "older", "same" or "unknown"."""
    if source.version == version:
        return "same"
    order = transfer.compare(source.version, version)
    if order is None:
        # Snapshots have no order in their names, but the settings and the game both carry a number.
        try:
            text = _place(source, OPTIONS).read_text(encoding="utf-8", errors="replace")
            made = int(next(line for line in text.splitlines() if line.startswith("version:"))[8:])
        except (OSError, ValueError, StopIteration):
            return "unknown"
        there = worlds.client_world_version(version, source.game)
        if there is None:
            return "unknown"
        order = (made > there) - (made < there)
    return {1: "newer", 0: "same", -1: "older"}[order]


def _checked(source: Source, items: Sequence[str], target: Optional[Source] = None) -> list[str]:
    wanted = [item for item in FILES if item in items]
    if not wanted or len(wanted) != len(set(items)):
        raise InstanceError("Tick at least one kind of settings to copy.")
    there = available(source, target)
    if any(item not in there for item in wanted):
        raise InstanceError("These settings are not there any more. Choose the instance to copy from again.")
    return wanted


def gather(source: Source, items: Sequence[str], folder: Path) -> None:
    """Put the settings into ``folder``, over what is there. For an instance that is being made."""
    try:
        for item in _checked(source, items):
            if item == CONFIG:
                transfer.copy(_config(source), folder)
            else:
                shutil.copyfile(_place(source, item), folder / FILES[item])
    except OSError as exc:
        raise InstanceError(f"Could not copy the settings. {disk.explain(exc)}") from exc


def _write(source: Source, item: str, data: Optional[bytes]) -> None:
    """Into the same file, not over it: a new options.txt would end the link between built-in versions."""
    place = _place(source, item)
    if data is not None and place.is_file() and place.read_bytes() == data:
        return
    if data is None:
        if not source.shared:
            place.unlink(missing_ok=True)
            return
        data = b""
    place.parent.mkdir(parents=True, exist_ok=True)
    with open(place, "r+b" if place.exists() else "xb") as handle:
        handle.write(data)
        handle.truncate()


def copy(source: Source, target: Source, items: Sequence[str]) -> None:
    """All of the ticked settings arrive, or the target stays as it was. The caller sees to it that the game is closed."""
    if source.folder == target.folder:
        raise InstanceError("Choose another instance to copy from.")
    wanted = _checked(source, items, target)
    kept = checked_path(target.game, target.folder / UNDO)
    try:
        target.folder.mkdir(parents=True, exist_ok=True)
        mods.clear_abandoned(target.folder, _STAGE)
        with tempfile.TemporaryDirectory(dir=target.folder, prefix=_STAGE) as work:
            fresh, before = Path(work) / "new", Path(work) / "old"
            fresh.mkdir()
            before.mkdir()
            if CONFIG in wanted:
                # The settings of mods only the target has stay. A link in there would be lost, so that is refused.
                own, links = transfer.scan(target.folder, [FILES[CONFIG]])
                if links:
                    raise InstanceError("A linked folder or file is in the way. Pick a regular folder instead.")
                transfer.copy(own, fresh)
            gather(source, wanted, fresh)
            existed = {}
            for item in wanted:
                place = _place(target, item)
                existed[item] = place.exists()
                if item != CONFIG and existed[item]:
                    shutil.copyfile(place, before / FILES[item])
            disk.write_json(before / RECORD, {"items": existed})

            for item in wanted:  # A read-only file is better noticed before anything has changed.
                if item != CONFIG and existed[item]:
                    open(_place(target, item), "r+b").close()

            previous = Path(work) / "previous"
            if kept.exists():
                disk.rename(kept, previous)
            try:
                disk.rename(before, kept)
                if CONFIG in wanted:
                    place = _place(target, CONFIG)
                    if existed[CONFIG]:
                        disk.rename(place, kept / FILES[CONFIG])
                    disk.rename(fresh / FILES[CONFIG], place)
                for item in wanted:
                    if item != CONFIG:
                        _write(target, item, (fresh / FILES[item]).read_bytes())
            except BaseException:
                if kept.exists():
                    _put_back(target, kept)
                    disk.rename(kept, Path(work) / "failed")
                if previous.exists():
                    disk.rename(previous, kept)
                raise
    except OSError as exc:
        raise InstanceError(f"Could not copy the settings. {disk.explain(exc)}") from exc


def _record(kept: Path) -> dict[str, bool]:
    try:
        items = json.loads((kept / RECORD).read_text(encoding="utf-8"))["items"]
        return {item: items[item] for item in FILES if type(items.get(item)) is bool}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def can_undo(target: Source) -> bool:
    return bool(_record(checked_path(target.game, target.folder / UNDO)))


def _put_back(target: Source, kept: Path) -> None:
    """Can be done again after it broke off halfway. One file that is in use does not keep the others from coming back."""
    failure = None
    for item, existed in _record(kept).items():
        try:
            _put_one_back(target, kept, item, existed)
        except OSError as exc:
            failure = exc
    if failure:
        raise failure


def _put_one_back(target: Source, kept: Path, item: str, existed: bool) -> None:
    old, place = kept / FILES[item], _place(target, item)
    if item != CONFIG:
        if not existed or old.is_file():
            _write(target, item, old.read_bytes() if existed else None)
        return
    if existed and not old.exists():
        return  # It was never moved away, or is back already.
    if place.exists():
        number = 1
        while (aside := kept / f"replaced-{number}").exists():
            number += 1
        disk.rename(place, aside)
    if existed:
        disk.rename(old, place)


def undo(target: Source) -> None:
    """Put back what the last copy replaced. What is there now goes to the Recycle Bin."""
    kept = checked_path(target.game, target.folder / UNDO)
    if not _record(kept):
        raise InstanceError("There are no copied settings to undo.")
    try:
        for item in _record(kept):
            place = _place(target, item)
            if item != CONFIG and place.is_file():
                shutil.copyfile(place, kept / f"replaced-{FILES[item]}")
        _put_back(target, kept)
        (kept / RECORD).unlink()
    except OSError as exc:
        raise InstanceError(f"Could not undo it completely. {disk.explain(exc)}") from exc
    if not disk.recycle(kept):
        shutil.rmtree(kept, ignore_errors=True)
