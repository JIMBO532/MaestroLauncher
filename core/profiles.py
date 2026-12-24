"""Per-selection launch preferences and local play history, outside game folders."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Optional

from core import launch
from core import disk, gameoptions
from core.instances import InstanceError, checked_path, write_json

_LOCK = threading.RLock()
MAX_MEMORY_MB = 16384


def _file(data: Path, game: Path) -> Path:
    key = os.path.normcase(os.path.realpath(game))
    name = hashlib.sha256(os.fsencode(key)).hexdigest() + ".json"
    return checked_path(data, data / "profiles" / name)


def _key(version: str, variant: str) -> str:
    return json.dumps([version, variant], separators=(",", ":"))


def _load(path: Path) -> dict:
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError
        records = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(records, dict) or not all(isinstance(v, dict) for v in records.values()):
            raise ValueError
        return records
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise InstanceError(
            "Could not read the launcher’s instance settings. Check the profiles folder in launcher data."
        ) from exc


def _store(path: Path, records: dict) -> None:
    try:
        write_json(path, records)
    except OSError as exc:
        raise InstanceError(f"Could not save your settings. {disk.explain(exc)}") from exc


def _count(value: object) -> int:
    return value if type(value) is int and 0 <= value < 10**12 else 0


def _memory(value: object) -> int:
    amount = _count(value)
    return amount if launch.MINIMUM_MEMORY_MB <= amount <= MAX_MEMORY_MB else 0


def _java(value: object) -> Optional[str]:
    if not value:
        return None
    if isinstance(value, str) and "\0" not in value:
        path = Path(value)
        if path.is_absolute() and path.name.lower() in ("java.exe", "javaw.exe"):
            return str(path)
    raise InstanceError("This Java choice is invalid. Open Instances and reset Java to Automatic.")


def settings(data: Path, game: Path, version: str, variant: str) -> dict:
    """Only these fields may cross the bridge. Zero RAM means inherit."""
    with _LOCK:
        record = _load(_file(data, game)).get(_key(version, variant), {})
    result: dict = {
        "memoryMb": _memory(record.get("memoryMb")),
        "java": None,
        "window": "",
        "javaOptions": "",
        "lastPlayed": _count(record.get("lastPlayed")),
        "seconds": _count(record.get("seconds")),
    }
    try:
        result["java"] = _java(record.get("java"))
    except InstanceError:
        result["invalidJava"] = True
    try:
        result["window"] = gameoptions.window(record.get("window", ""))
        result["javaOptions"] = " ".join(gameoptions.java_options(record.get("javaOptions", "")))
    except InstanceError:
        pass  # Edited by hand or damaged. The game starts the usual way.
    return result


def _set(data: Path, game: Path, version: str, variant: str, name: str, value: object) -> None:
    with _LOCK:
        path = _file(data, game)
        records = _load(path)
        records.setdefault(_key(version, variant), {})[name] = value
        _store(path, records)


def set_window(data: Path, game: Path, version: str, variant: str, value: str) -> None:
    _set(data, game, version, variant, "window", gameoptions.window(value))


def set_java_options(data: Path, game: Path, version: str, variant: str, text: str) -> None:
    _set(data, game, version, variant, "javaOptions", " ".join(gameoptions.java_options(text)))


def set_memory(data: Path, game: Path, version: str, variant: str, memory_mb: int) -> None:
    if type(memory_mb) is not int or _memory(memory_mb) != memory_mb:
        raise InstanceError("Choose a memory amount from the list, or use the launcher default.")
    _set(data, game, version, variant, "memoryMb", memory_mb)


def set_java(data: Path, game: Path, version: str, variant: str, selected: Optional[str]) -> None:
    """Only the native file chooser can supply a path. None restores Automatic."""
    java = _java(selected)
    if java and not Path(java).is_file():
        raise InstanceError("Choose java.exe or javaw.exe from the bin folder of your Java installation.")
    _set(data, game, version, variant, "java", java)


def javas(data: Path, game: Path) -> list[str]:
    """Every java.exe an instance here was told to use."""
    with _LOCK:
        records = _load(_file(data, game))
    return [record["java"] for record in records.values() if isinstance(record.get("java"), str)]


def forget(data: Path, game: Path, version: str, variant: str) -> None:
    """The settings and play history of an instance that was deleted."""
    with _LOCK:
        path = _file(data, game)
        records = _load(path)
        if records.pop(_key(version, variant), None) is not None:
            _store(path, records)


def move(data: Path, game: Path, old: str, new: str, variant: str) -> None:
    """Keep the settings and play history of a modpack that is on another Minecraft version now."""
    with _LOCK:
        path = _file(data, game)
        records = _load(path)
        record = records.pop(_key(old, variant), None)
        if record is not None:
            records[_key(new, variant)] = record
            _store(path, records)


def recent(data: Path, game: Path) -> list[dict]:
    result = []
    with _LOCK:
        for key, record in _load(_file(data, game)).items():
            last = _count(record.get("lastPlayed"))
            if not last:
                continue
            try:
                pair = json.loads(key)
            except (ValueError, RecursionError):
                continue
            if isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) for v in pair):
                result.append({"version": pair[0], "variant": pair[1], "lastPlayed": last,
                               "seconds": _count(record.get("seconds"))})
    return sorted(result, key=lambda row: row["lastPlayed"], reverse=True)


# Longer than any pause between two checkpoints of a game that is running.
ASLEEP_SECONDS = 300


@dataclass
class Session:
    """Track only games that reached the main menu. Wall clock for dates, monotonic for duration."""
    data: Path
    game: Path
    version: str
    variant: str
    started: float
    date: int
    saved: int = -1
    seen: float = -1.0

    def checkpoint(self, *, final: bool = False) -> None:
        with _LOCK:
            now = time.monotonic()
            # Asked every other second, so a long gap is the PC having slept.
            gap = now - (self.seen if self.seen >= 0 else self.started)
            if self.seen >= 0 and gap > ASLEEP_SECONDS:
                self.started += gap
            self.seen = now
            elapsed = max(0, int(now - self.started))
            if self.saved >= 0 and (elapsed <= self.saved or (not final and elapsed - self.saved < 60)):
                return
            path = _file(self.data, self.game)
            records = _load(path)
            record = records.setdefault(_key(self.version, self.variant), {})
            record["seconds"] = _count(record.get("seconds")) + elapsed - max(0, self.saved)
            record["lastPlayed"] = max(self.date, _count(record.get("lastPlayed")))
            _store(path, records)
            self.saved = elapsed
