"""Undo last update: the jars an update replaced, kept beside the mods folder.

Only the last update is kept, so at most one extra copy of the replaced mods is
on disk. Each swap is written down before it happens: a launcher that is killed
halfway leaves a record that still puts everything back.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from core import disk

FOLDER = ".maestro-undo"  # In the instance, not in mods/: the game never looks here.
RECORD = "undo.json"
KEPT_DAYS = 30
_DISABLED = ".disabled"
_NAME = re.compile(r'[^<>:"/\\|?*\x00-\x1f]{1,240}\.jar(\.disabled)?', re.IGNORECASE)


class UndoError(RuntimeError):
    """Nothing was changed; the message says why in plain words."""


@dataclass(frozen=True)
class LastUpdate:
    at: float
    mods: tuple[str, ...]  # the old file names


class Recorder:
    """What one run of Update all replaced. The previous update is let go once the first new file is there."""

    def __init__(self, mods_folder: Path) -> None:
        self._mods = mods_folder
        self._folder = mods_folder.parent / FOLDER
        self._previous = mods_folder.parent / (FOLDER + "-previous")
        self._entries: list[dict] = []

    def keep(self, old: Path, new_name: str) -> None:
        """Move ``old`` out of the mods folder, remembering that ``new_name`` takes its place."""
        if not self._entries and self._folder.is_dir():
            _let_go(self._previous)
            disk.rename(self._folder, self._previous)
        entry = {"old": old.name, "new": new_name, "arrived": False}
        self._entries.append(entry)
        try:
            self._save()
            disk.rename(old, _kept(self._folder, len(self._entries) - 1))
        except OSError:
            self._entries.pop()
            self._drop_or_save()
            raise

    def put_back(self) -> None:
        """The new file never arrived: undo the last ``keep``."""
        entry = self._entries.pop()
        try:
            disk.rename(_kept(self._folder, len(self._entries)), self._mods / entry["old"])
        except OSError:
            self._entries.append(entry)  # Still on record, so Undo can put it back later.
        self._drop_or_save()

    def arrived(self) -> None:
        self._entries[-1]["arrived"] = True
        try:
            self._save()
        except OSError:
            pass  # Undo then treats it as never arrived, and still replaces the new file.
        try:
            _let_go(self._previous)
        except OSError:
            pass  # The next update tries again.

    def _save(self) -> None:
        disk.write_json(self._folder / RECORD, {"at": time.time(), "mods": self._entries})

    def _drop_or_save(self) -> None:
        try:
            if self._entries:
                self._save()
            else:
                forget(self._mods.parent)
                if self._previous.is_dir():  # Nothing was replaced, so the update before this one can still be undone.
                    disk.rename(self._previous, self._folder)
        except OSError:
            pass


def _kept(folder: Path, number: int) -> Path:
    return folder / f"{number}.old"


def _taken(folder: Path, number: int) -> Path:
    return folder / f"{number}.new"


def _read(folder: Path) -> tuple[float, list[dict]]:
    try:
        data = json.loads((folder / RECORD).read_text(encoding="utf-8"))
        entries = data["mods"]
        # The names become paths, so a record someone edited is not trusted.
        if not all(isinstance(e, dict) and _NAME.fullmatch(e["old"]) and _NAME.fullmatch(e["new"]) for e in entries):
            return 0.0, []
        return float(data["at"]), entries
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0, []


def last_update(instance: Path | str) -> Optional[LastUpdate]:
    """The update that can be undone, if there is one."""
    folder = Path(instance) / FOLDER
    at, entries = _read(folder)
    names = tuple(entry["old"] for number, entry in enumerate(entries) if _kept(folder, number).is_file())
    if not names:
        return None
    if time.time() - at > KEPT_DAYS * 86400:
        try:
            forget(instance)
        except OSError:
            pass
        return None
    return LastUpdate(at, names)


def forget(instance: Path | str) -> None:
    """Let the kept jars go to the Recycle Bin. A file that is held open stays."""
    _let_go(Path(instance) / FOLDER)


def _let_go(folder: Path) -> None:
    if not folder.is_dir():
        return
    if disk.recycle(folder):
        return
    for item in folder.iterdir():
        item.unlink(missing_ok=True)
    folder.rmdir()


def undo(instance: Path | str) -> list[str]:
    """Put the previous jars back. All of them, or the mods folder stays as it is.

    A mod switched off since stays off. One deleted since stays deleted. Returns
    the names that are back.
    """
    root = Path(instance)
    folder, mods = root / FOLDER, root / "mods"
    if not last_update(root):
        raise UndoError("There is no mod update to undo.")
    done: list[tuple[Path, Path]] = []
    back: list[str] = []

    def move(source: Path, target: Path) -> None:
        disk.rename(source, target)
        done.append((source, target))

    try:
        entries = _read(folder)[1]
        for number, entry in enumerate(entries):
            others = {other["new"].lower() for other in entries if other is not entry}  # A switched-off copy has its own entry.
            kept, taken = _kept(folder, number), _taken(folder, number)
            if not kept.is_file():
                continue
            bare = entry["new"].removesuffix(_DISABLED)
            current = next((mods / name for name in (entry["new"], bare, bare + _DISABLED)
                            if (name == entry["new"] or name.lower() not in others) and (mods / name).is_file()), None)
            if current is None and entry.get("arrived") and not taken.exists():
                continue
            off = current.name.endswith(_DISABLED) if current else entry["old"].endswith(_DISABLED)
            name = entry["old"].removesuffix(_DISABLED) + (_DISABLED if off else "")
            if current is not None:
                move(current, taken)
            if (mods / name).exists():
                raise UndoError(f"There is already another file called {name} in Mods. Delete it first, then try again.")
            move(kept, mods / name)
            back.append(name)
    except BaseException as exc:
        for source, target in reversed(done):
            try:
                disk.rename(target, source)
            except OSError:
                continue
        if isinstance(exc, PermissionError):
            raise UndoError("A mod is in use. Close Minecraft first, then try again.") from exc
        if isinstance(exc, OSError):
            raise UndoError(f"The update was not undone. {disk.explain(exc)}") from exc
        raise
    try:
        forget(root)
    except OSError:
        pass  # Nothing in it counts any more.
    return back
