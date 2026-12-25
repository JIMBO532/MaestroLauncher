"""Where the disk space goes, and what can safely go.

Only four kinds of things are ever offered: Minecraft versions nothing here
uses, Java that no installed version uses, logs, and backups beyond the newest
few of each world. Anything unfamiliar counts as in use. Worlds, instances,
settings and accounts are measured, never offered.
"""

from __future__ import annotations

import json
import re
import shutil
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

from core import backups, disk, installer, instances, mrpack, worldfiles
from core.instances import InstanceError, checked_path

MOJANG_HOSTS = {"piston-data.mojang.com", "launcher.mojang.com"}
DELETING = ".deleting"  # A Java whose removal was cut short keeps this name, and can go.
RUNTIME = re.compile(r"(java-runtime-[a-z][a-z-]{0,30}|jre-legacy)(\.deleting)?")
OUR_PROFILE = re.compile(r"fabric-loader-[0-9A-Za-z.+_-]+|[0-9A-Za-z.+_ -]+-optimized")
LOG_FILE = re.compile(r".+\.(log|log\.gz|txt)", re.IGNORECASE)
LOG_FOLDERS = ("logs", "crash-reports")
KEEP_CHOICES = (1, 3, 5, 10)


@dataclass(frozen=True)
class Item:
    id: str  # "version:1.20.1", "java:jre-legacy", "logs", "backups"
    label: str
    size: int
    used_by: str = ""  # why it stays; empty when it can go
    count: int = 1


@dataclass(frozen=True)
class Report:
    totals: tuple[tuple[str, int], ...]
    items: tuple[Item, ...]


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _children(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def _regular(game: Path, path: Path) -> bool:
    try:
        checked_path(game, path)
        return True
    except InstanceError:
        return False


# -- Minecraft versions ----------------------------------------------------------------


def _replaceable(folder: Path, data: dict) -> bool:
    """Whether a press on Play downloads exactly this again. Nothing else may be deleted."""
    names = {folder.name + end for end in (".json", ".jar")} | {"natives"}
    if any(path.name not in names for path in _children(folder)):
        return False
    if data.get("inheritsFrom"):
        return bool(OUR_PROFILE.fullmatch(folder.name))
    downloads = data.get("downloads")
    client = downloads.get("client") if isinstance(downloads, dict) else None
    url = client.get("url") if isinstance(client, dict) else None
    return isinstance(url, str) and urlsplit(url).hostname in MOJANG_HOSTS


def _versions(game: Path) -> dict[str, list[tuple[Path, dict]]]:
    """Every folder in versions/ under the Minecraft version it is built on."""
    folders = {path.name: _read(path / f"{path.name}.json") for path in _children(game / "versions") if path.is_dir()}
    groups: dict[str, list[tuple[Path, dict]]] = {}
    for name, data in folders.items():
        base, seen = name, set()
        while base not in seen and isinstance(folders.get(base, {}).get("inheritsFrom"), str):
            seen.add(base)
            base = folders[base]["inheritsFrom"]
        groups.setdefault(base, []).append((game / "versions" / name, data))
    return groups


def _users(game: Path) -> dict[str, list[str]]:
    users: dict[str, list[str]] = {}
    for item in instances.list_instances(game):
        users.setdefault(item.version, []).append(item.name)
    for pack in mrpack.list_packs(game):
        users.setdefault(pack.minecraft_version, []).append(pack.name)
    return users


def _version_items(game: Path, selected: Iterable[str]) -> list[Item]:
    users, keep, found = _users(game), set(selected), []
    for base, members in _versions(game).items():
        size = sum(worldfiles._size(path) for path, _ in members)
        why = ""
        if users.get(base):
            why = "Used by " + ", ".join(users[base][:3])
        elif base in keep:
            why = "Selected beside Play"
        elif not all(_regular(game, path) and _replaceable(path, data) for path, data in members):
            why = "Has files from another launcher"
        found.append(Item(f"version:{base}", f"Minecraft {base}", size, why, len(members)))
    return sorted(found, key=lambda item: -item.size)


# -- Java ------------------------------------------------------------------------------


def _java_items(game: Path, javas: Iterable[str]) -> list[Item]:
    """``javas`` are the java.exe files that instances were told to use."""
    needed: dict[str, str] = {}
    unread = False
    for base, members in _versions(game).items():
        for _, data in members:
            if data.get("inheritsFrom"):
                continue
            unread = unread or not data
            java = data.get("javaVersion")
            component = java.get("component") if isinstance(java, dict) else None
            needed.setdefault(component if isinstance(component, str) else "jre-legacy", base)
    found = []
    for path in _children(game / "runtime"):
        if not path.is_dir():
            continue
        why = f"Used by Minecraft {needed[path.name]}" if path.name in needed else ""
        if not why and any(Path(java).is_relative_to(path) for java in javas):
            why = "Chosen for one of your instances"
        if not why and unread:
            why = "One of your versions could not be read"
        if not why and not (RUNTIME.fullmatch(path.name) and _regular(game, path)):
            why = "Not from Minecraft"
        found.append(Item(f"java:{path.name}", f"Java ({path.name.removesuffix(DELETING).removeprefix('java-runtime-')})", worldfiles._size(path), why))
    return found


# -- logs and backups --------------------------------------------------------------------


def _logs(game: Path) -> list[Path]:
    """Logs and crash reports of the game and of the launches here. Direct children only."""
    places = [game / "launcher_logs", *(game / name for name in LOG_FOLDERS)]
    for folder in _children(game / installer.INSTANCES_DIRNAME):
        places += [folder / name for name in LOG_FOLDERS]
    found = []
    for place in places:
        if place.is_dir() and _regular(game, place):
            found += [path for path in _children(place) if LOG_FILE.fullmatch(path.name) and path.is_file() and _regular(game, path)]
    return found


def _intact(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.testzip() is None
    except (OSError, RuntimeError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        return False


def _old_backups(game: Path, keep: int, *, check: bool = False) -> list[tuple[Path, int]]:
    """Backups that are not among the newest ``keep`` of any world in them.

    ``check`` reads those newest ones to the end, which takes a while: a damaged one does not count.
    """
    seen: dict[tuple[bytes, str, bool], int] = {}
    old = []
    for archive in worldfiles.list_archives(game):  # newest first; damaged ones are not in it, so they stay
        path = game / backups.FOLDER / archive.name
        # Apart: three automatic ones must not push out the one somebody made by hand.
        inside = [(archive.origin, folder.casefold(), archive.automatic) for folder, _, _ in archive.worlds]
        if not archive.origin:
            continue  # From before that was written down. Another instance's world can have the same name.
        if all(seen.get(world, 0) >= keep for world in inside):
            old.append((path, archive.size))
        elif not check or _intact(path):
            for world in inside:
                seen[world] = seen.get(world, 0) + 1
    return old


def _checked_keep(keep: int) -> int:
    if keep not in KEEP_CHOICES or isinstance(keep, bool):
        raise InstanceError("Choose how many backups to keep from the list.")
    return keep


def scan(game: Path, keep_backups: int = 3, selected: Iterable[str] = (), javas: Iterable[str] = ()) -> Report:
    """Measure everything. ``selected`` are Minecraft versions that stay whatever happens, ``javas`` java.exe files."""
    keep = _checked_keep(keep_backups)
    versions, java = _version_items(game, selected), _java_items(game, tuple(javas))
    logs, old = _logs(game), _old_backups(game, keep)
    log_size = sum(size for size in map(_file_size, logs))
    shared = installer.shared_data_directory(game)
    worlds = sum(worldfiles._size(path) for path in (shared / "saves", game / "saves"))
    in_instances = sum(_file_size(path) for path in logs if path.is_relative_to(game / installer.INSTANCES_DIRNAME))
    own_worlds = sum(worldfiles._size(path / "saves") for path in _children(game / installer.INSTANCES_DIRNAME)
                     if _regular(game, path / "saves"))
    totals = (
        ("Worlds", worlds + own_worlds),
        ("Mods, packs and settings", worldfiles._size(game / installer.INSTANCES_DIRNAME) - own_worlds - in_instances
         + worldfiles._size(shared) - worldfiles._size(shared / "saves")),
        ("Minecraft versions", sum(item.size for item in versions)),
        ("Shared game files", worldfiles._size(game / "assets") + worldfiles._size(game / "libraries")),
        ("Java", sum(item.size for item in java)),
        ("World backups", worldfiles._size(game / backups.FOLDER)),
        ("Logs", log_size),
    )
    items = [*versions, *java]
    if logs:
        items.append(Item("logs", "Logs and crash reports", log_size, count=len(logs)))
    if old:
        items.append(Item("backups", "Older world backups", sum(size for _, size in old), count=len(old)))
    return Report(totals, tuple(items))


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


@dataclass(frozen=True)
class Cleaned:
    freed: int  # gone from the drive now
    binned: int  # in the Recycle Bin
    failed: tuple[str, ...]
    kept: bool = False  # backups that were offered, but a newer one turned out to be damaged


def clean(
    game: Path, ids: Iterable[str], keep_backups: int = 3, selected: Iterable[str] = (),
    on_progress: Optional[installer.ProgressCallback] = None, javas: Iterable[str] = (),
) -> Cleaned:
    """Delete what was picked, if a fresh look still says it can go. The caller makes sure no game runs."""
    keep, picked = _checked_keep(keep_backups), set(ids)
    chosen = [item for item in scan(game, keep, selected, javas).items if item.id in picked and not item.used_by]
    if not chosen:
        raise InstanceError("Nothing to clean up any more. Look again.")
    freed = binned = 0
    kept = False
    failed = []
    for number, item in enumerate(chosen):
        if on_progress:
            on_progress(installer.Progress(f"Cleaning up {item.label}…", number, len(chosen)))
        kind, _, name = item.id.partition(":")
        if kind == "version":
            # Profiles before the version they need, so a stop halfway leaves nothing that cannot start.
            members = sorted(_versions(game)[name], key=lambda member: not member[1].get("inheritsFrom"))
            targets = [path for path, _ in members]
        elif kind == "backups":
            targets = [path for path, _ in _old_backups(game, keep, check=True)]
            kept = len(targets) < item.count
        else:
            targets = _logs(game) if kind == "logs" else [game / "runtime" / name]
        for path in targets:
            size = worldfiles._size(path) if path.is_dir() else _file_size(path)
            if kind in ("version", "backups"):
                done = _to_bin(game, path)
                binned += size if done else 0
            else:
                done = _erase(game, path)
                freed += size if done else 0
            if not done:
                failed.append(item.label)
                if kind == "version":
                    break  # Its base version has to stay for it.
    return Cleaned(freed, binned, tuple(dict.fromkeys(failed)), kept)


def _to_bin(game: Path, path: Path) -> bool:
    checked_path(game, path)
    return disk.recycle(path, ask_before_erasing=True)


def _erase(game: Path, path: Path) -> bool:
    """For logs and Java from Mojang, which nobody misses in the Recycle Bin."""
    checked_path(game, path)
    try:
        if path.is_dir():
            aside = path
            if not path.name.endswith(DELETING):
                aside = path.with_name(path.name + DELETING)
                if aside.exists():
                    shutil.rmtree(checked_path(game, aside))
                disk.rename(path, aside)  # In use: this fails, and all of it stays.
            shutil.rmtree(aside)
        else:
            path.unlink()
        return True
    except OSError:
        return False
