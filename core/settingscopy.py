"""Copy the game's settings from one instance to another, and take it back.

What was there before is kept in the instance until the next copy. The kept
files and a note about them are written first, so a launcher that is killed
halfway still leaves something Undo can use.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from core import backups, disk, installer, instances, mods, mrpack, transfer, worlds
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
    return transfer.scan(source.folder, [FILES[CONFIG]],
                         lambda path: backups._private_file(path.name) or transfer.holds_login(path))[0]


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
    order = transfer.compare(source.version, version)
    if order is None or source.shared:
        # Snapshots have no order in their names, and shared options come from whichever version ran last.
        # The settings and the game both carry a number.
        try:
            text = _place(source, OPTIONS).read_text(encoding="utf-8", errors="replace")
            made = int(next(line for line in text.splitlines() if line.startswith("version:"))[8:])
            there = worlds.client_world_version(version, source.game)
        except (OSError, ValueError, StopIteration):
            there = None
        if there is not None:
            order = (made > there) - (made < there)
    return {1: "newer", 0: "same", -1: "older", None: "unknown"}[order]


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


def _write(target: Source, item: str, new: Path) -> None:
    """Move ``new`` into place. Shared options go into the same file: another one would end the link between versions."""
    place = _place(target, item)
    if item != OPTIONS or not target.shared:
        disk.replace(new, place)
        return
    data = new.read_bytes()
    if place.is_file() and place.read_bytes() == data:
        return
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
    if (halfway := _record(kept)) and not halfway[1]:
        undo(target)  # The launcher was closed in the middle of the last copy.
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
            disk.write_json(before / RECORD, {"items": existed, "done": False})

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
                        _write(target, item, fresh / FILES[item])
                disk.write_json(kept / RECORD, {"items": existed, "done": True})
            except BaseException:
                if kept.exists():
                    _put_back(target, kept, dict(existed))
                    disk.rename(kept, Path(work) / "failed")
                if previous.exists():
                    disk.rename(previous, kept)
                raise
        if OPTIONS in wanted:
            _forget_shared_options(target)
    except OSError as exc:
        raise InstanceError(f"Could not copy the settings. {disk.explain(exc)}") from exc


def _forget_shared_options(target: Source) -> None:
    """The built-in versions share one options.txt, so only its last copy can be undone.

    An older copy, made through another version, would take this one away with it.
    """
    shared = installer.shared_data_directory(target.game) / FILES[OPTIONS]
    if not target.shared or _place(target, OPTIONS) != shared:
        return
    for folder in target.folder.parent.iterdir():
        if folder == target.folder or folder.name.startswith((instances.FOLDER_PREFIX, mrpack.PACK_DIR_PREFIX)):
            continue
        try:
            note = checked_path(target.game, folder / UNDO) / RECORD
            if (record := _record(note.parent)) and record[0].pop(OPTIONS, None) is not None:
                if record[0]:
                    disk.write_json(note, {"items": record[0], "done": record[1]})
                else:
                    note.unlink()
        except (OSError, InstanceError):
            continue  # The copy itself is fine.


def _record(kept: Path) -> Optional[tuple[dict[str, bool], bool]]:
    """What the last copy replaced, each with whether it was there before, and whether that copy got to its end."""
    try:
        note = json.loads((kept / RECORD).read_text(encoding="utf-8"))
        items = {item: note["items"][item] for item in FILES if type(note["items"].get(item)) is bool}
        return (items, note.get("done") is not False) if items else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def can_undo(target: Source) -> bool:
    return _record(checked_path(target.game, target.folder / UNDO)) is not None


def _put_back(target: Source, kept: Path, items: dict[str, bool], aside: Optional[Path] = None) -> None:
    """Takes each item that is back out of ``items``. One file that is in use does not keep the others from coming back.

    What was there goes to ``aside``, if that is given.
    """
    failure = None
    for item, existed in list(items.items()):
        try:
            _put_one_back(target, kept, item, existed, aside)
            del items[item]
        except OSError as exc:
            failure = exc
    if failure:
        raise failure


def _put_one_back(target: Source, kept: Path, item: str, existed: bool, aside: Optional[Path]) -> None:
    old, place = checked_path(target.game, kept / FILES[item]), _place(target, item)
    if existed and not old.exists():
        return  # It was never moved away, or is lost. ``undo`` tells the two apart.
    if item == CONFIG:
        away = (aside or kept) / "replaced"
        moved = place.exists()
        if moved:
            disk.rename(place, away)
        if existed:
            try:
                disk.rename(old, place)
            except OSError:
                if moved:
                    disk.rename(away, place)
                raise
        return
    if aside and place.is_file():
        shutil.copyfile(place, aside / FILES[item])
    if existed:
        _write(target, item, old)
    elif target.shared and item == OPTIONS:
        if place.exists():
            os.truncate(place, 0)  # The other versions are linked to it.
    else:
        place.unlink(missing_ok=True)


def undo(target: Source) -> None:
    """Put back what the last copy replaced. What is there now goes to the Recycle Bin."""
    kept = checked_path(target.game, target.folder / UNDO)
    if (record := _record(kept)) is None:
        raise InstanceError("There are no copied settings to undo.")
    items, done = record
    lost = [item for item, existed in items.items() if existed and not (kept / FILES[item]).exists()]
    try:
        aside = Path(tempfile.mkdtemp(dir=kept, prefix="replaced-"))
        try:
            _put_back(target, kept, items, aside)
        finally:
            if items:  # The next try leaves alone what is back already.
                disk.write_json(kept / RECORD, {"items": items, "done": done})
        (kept / RECORD).unlink()
    except OSError as exc:
        raise InstanceError(f"Could not undo it completely. {disk.explain(exc)}") from exc
    disk.recycle(kept)  # Without a Recycle Bin it stays there until the next copy.
    if lost and done:
        raise InstanceError("Some of the earlier settings were not there any more. The others are back.")
