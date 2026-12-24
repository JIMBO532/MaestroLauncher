"""Named game folders and their portable content. No account or launch data.

A name is a display label. Only a random ID identifies a folder, a server
selection or a settings record. Imported packs never supply a Java path.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Callable, Optional
import uuid
import zipfile

from core import disk, installer, loaders, mods, mrpack, preflight

PREFIX = "instance:"
FOLDER_PREFIX = "instance-"
MARKER = "maestro-profile.json"
PACK_TYPES = ("resourcepacks", "shaderpacks")
DISABLED = ".maestro-disabled"
EXPORTS = "maestro-exports"
_ID = re.compile(r"[0-9a-f]{32}")
_RELEASE = re.compile(r"[0-9][a-zA-Z0-9_+.-]{0,62}[a-zA-Z0-9]")


class InstanceError(RuntimeError):
    """Something the player can fix without changing the source folder."""


def is_named(variant: object) -> bool:
    return isinstance(variant, str) and variant.startswith(PREFIX) and bool(
        _ID.fullmatch(variant[len(PREFIX):])
    )


def checked_version(value: str) -> str:
    if not isinstance(value, str) or not _RELEASE.fullmatch(value) or ".." in value:
        raise InstanceError("Pick a Minecraft release from the version list.")
    return value


def _label(name: str) -> str:
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > 48 or not name.isprintable():
        raise InstanceError("Give this instance a name with 1 to 48 visible characters.")
    return name


def _validate_loader(kind: str, pinned: Optional[str]) -> None:
    if kind != "vanilla" and kind not in loaders.NAMES:
        raise InstanceError("Choose Vanilla or a mod loader for the new instance.")
    if pinned is not None:
        if kind == "vanilla":
            raise InstanceError("Choose a mod loader to use this version of it.")
        if not loaders.is_number(pinned):
            raise InstanceError("That is not a version of a mod loader.")


def checked_path(root: Path, path: Path) -> Path:
    """Reject links, junctions and parent hops anywhere under the selected root."""
    if not path.is_relative_to(root) or ".." in path.relative_to(root).parts:
        raise InstanceError("This folder is outside the game folder. Pick another instance.")
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise InstanceError("A linked folder or file is in the way. Pick a regular folder instead.")
    return path


write_json = disk.write_json


@dataclass(frozen=True)
class Instance:
    name: str
    version: str
    loader: str
    variant: str
    directory: Path
    pinned: Optional[str] = None

    def entry(self) -> dict:
        return {
            "name": self.name, "version": self.version, "variant": self.variant,
            "loader": self.loader, "label": f"{self.name} · {self.version}",
        }

    def _save(self) -> None:
        write_json(self.directory / MARKER, {
            "name": self.name, "version": self.version, "loader": self.loader, "pinned": self.pinned,
        })

    def profile_id(self, game: Path) -> Optional[str]:
        if not self.pinned:
            return preflight.find_profile_id(self.version, self.loader, game)
        # Match an installed profile, never synthesize its launch ID.
        wanted = loaders.for_pack(self.loader, self.version, self.pinned)
        for profile in installer.installed_versions(game):
            if (loaders.of_profile(profile) == self.loader
                    and installer.base_game_version(profile, game) == self.version
                    and loaders.for_pack(self.loader, self.version, preflight.loader_version(profile, game) or "") == wanted):
                return profile
        return None


def get(game: Path, variant: str) -> Instance:
    if not is_named(variant):
        raise InstanceError("Pick a named instance first.")
    folder = game / installer.INSTANCES_DIRNAME / (FOLDER_PREFIX + variant[len(PREFIX):])
    marker = checked_path(game, folder / MARKER)
    for group in ("mods", "saves", *PACK_TYPES):
        checked_path(game, folder / group)
    try:
        if not marker.is_file() or marker.stat().st_size > 8192:
            raise ValueError
        data = json.loads(marker.read_text(encoding="utf-8"))
        name, version = _label(data["name"]), checked_version(data["version"])
        kind, pinned = data["loader"], data.get("pinned")
        _validate_loader(kind, pinned)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, InstanceError) as exc:
        raise InstanceError(
            "This instance is missing or damaged. Check the game folder and pick another instance."
        ) from exc
    return Instance(name, version, kind, variant, folder, pinned)


def list_instances(game: Path) -> list[Instance]:
    found = []
    try:
        folders = checked_path(game, game / installer.INSTANCES_DIRNAME)
        for folder in folders.iterdir():
            if not folder.name.startswith(FOLDER_PREFIX):
                continue
            try:
                found.append(get(game, PREFIX + folder.name[len(FOLDER_PREFIX):]))
            except (InstanceError, OSError):
                continue
    except (InstanceError, OSError):
        pass
    return sorted(found, key=lambda item: (item.name.casefold(), item.variant))


def _unique(game: Path, name: str, current: Optional[str] = None) -> str:
    name = _label(name)
    for existing in list_instances(game):
        if existing.variant != current and existing.name.casefold() == name.casefold():
            raise InstanceError("You already have an instance with that name. Try another name.")
    return name


def free_name(game: Path, wanted: str) -> str:
    """``wanted`` as a name an instance can have, with a number if there is one already."""
    base = " ".join("".join(c if c.isprintable() else " " for c in wanted).split())[:48].strip() or "Instance"
    taken = {item.name.casefold() for item in list_instances(game)}
    name, number = base, 2
    while name.casefold() in taken:
        name, number = f"{base[:48 - len(str(number)) - 1].rstrip()} {number}", number + 1
    return name


def rename(game: Path, variant: str, name: str) -> Instance:
    item = replace(get(game, variant), name=_unique(game, name, variant))
    try:
        item._save()
    except OSError as exc:
        raise InstanceError(f"Could not save this name. {disk.explain(exc)}") from exc
    return item


@dataclass(frozen=True)
class Source:
    """A selection resolved by the launcher, never a path from the page."""
    game: Path
    folder: Path
    name: str
    version: str
    loader: str
    shared: bool
    pinned: Optional[str] = None

    def __post_init__(self) -> None:
        checked_version(self.version)
        _validate_loader(self.loader, self.pinned)
        if self.folder.parent != self.game / installer.INSTANCES_DIRNAME:
            raise InstanceError("Pick an instance inside this game folder.")
        checked_path(self.game, self.folder)

    def content(self, group: str) -> Path:
        if group not in (*PACK_TYPES, "saves", "mods"):
            raise InstanceError("Pick resources or shaders and try again.")
        local = self.folder / group
        if self.shared and group != "mods":
            shared = checked_path(self.game, installer.shared_data_directory(self.game) / group)
            # Built-ins may have local data before the first shared-data link,
            # or when Windows does not permit junctions on this drive.
            if not local.exists() or installer._is_link_to(local, shared):
                return shared
        return checked_path(self.game, local)

    def files(self) -> list[tuple[Path, str]]:
        """Only local archives, never options, scripts, worlds or account files."""
        result = []
        groups = PACK_TYPES if self.loader == "vanilla" else ("mods", *PACK_TYPES)
        for group in groups:
            root = self.content(group)
            suffixes = (".jar", ".jar.disabled") if group == "mods" else (".zip",)
            folders = [root] if group == "mods" else [root, checked_path(self.game, root / DISABLED)]
            for folder in folders:
                if not folder.is_dir():
                    continue
                for item in sorted(folder.iterdir()):
                    if not item.name.lower().endswith(suffixes):
                        continue
                    checked_path(self.game, item)
                    if item.is_file():
                        relative = (Path(group) / item.relative_to(root)).as_posix()
                        mrpack.safe_destination(root, item.relative_to(root).as_posix())
                        result.append((item, relative))
        return result


def create(
    game: Path, name: str, version: str, loader: str, source: Optional[Source] = None,
    *, pinned: Optional[str] = None, fill: Optional[Callable[[Path], object]] = None,
) -> Instance:
    """Create fresh or copy portable content. Never move or overwrite an instance.

    ``fill`` puts files into the new folder before anyone can see it. If it raises, there is no instance.
    """
    if source is not None:
        if source.game != game:
            raise InstanceError("Pick a source in the current game folder.")
        version, loader = source.version, source.loader
    name, version = _unique(game, name), checked_version(version)
    pinned = source.pinned if source else pinned
    _validate_loader(loader, pinned)
    ident = uuid.uuid4().hex
    root = checked_path(game, game / installer.INSTANCES_DIRNAME)
    final = root / (FOLDER_PREFIX + ident)
    item = Instance(name, version, loader, PREFIX + ident, final, pinned)
    try:
        root.mkdir(parents=True, exist_ok=True)
        mods.clear_abandoned(root, ".new-")
        with tempfile.TemporaryDirectory(dir=root, prefix=".new-") as stage:
            staging = Path(stage)
            if source:
                for file, relative in source.files():
                    dest = mrpack.safe_destination(staging, relative)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, dest)
            if fill:
                fill(staging)
            replace(item, directory=staging)._save()
            disk.rename(staging, final)
    except (OSError, mrpack.PackError) as exc:
        raise InstanceError("Could not create the instance. Check free space and the source files.") from exc
    return item


def export_pack(source: Source) -> Path:
    """Make a private, local .mrpack with self-contained overrides, no network."""
    if source.loader != "vanilla" and not source.pinned:
        raise InstanceError(f"Install {loaders.label(source.loader)} for this version first, then export again.")
    deps = {"minecraft": source.version}
    if source.pinned:
        deps[loaders.PACK_KEYS[source.loader]] = loaders.for_pack(source.loader, source.version, source.pinned)
    index = {
        "formatVersion": 1, "game": "minecraft", "versionId": source.version,
        "name": source.name, "files": [], "dependencies": deps,
    }
    folder = checked_path(source.game, source.game / EXPORTS)
    try:
        files = source.files()
        if (len(files) + 1 > mrpack.MAX_ZIP_ENTRIES
                or sum(file.stat().st_size for file, _ in files) > mrpack.MAX_OVERRIDE_BYTES):
            raise InstanceError("This library is too large for a local .mrpack. Export a smaller instance.")
        folder.mkdir(parents=True, exist_ok=True)
        final = folder / f"Maestro-{source.version}-{uuid.uuid4().hex[:12]}.mrpack"
        mods.clear_abandoned(folder, ".export-")
        with tempfile.TemporaryDirectory(dir=folder, prefix=".export-") as stage:
            temp = Path(stage) / final.name
            with zipfile.ZipFile(temp, "x", strict_timestamps=False) as archive:
                archive.writestr(mrpack.INDEX_NAME, json.dumps(index))
                for file, relative in files:
                    archive.write(file, mrpack.OVERRIDES + relative)
            mrpack.read_pack(temp)
            with zipfile.ZipFile(temp) as archive:
                if archive.testzip() is not None:
                    raise InstanceError("Could not verify the export. Check the drive and try again.")
            disk.rename(temp, final)
    except (OSError, zipfile.BadZipFile, mrpack.PackError) as exc:
        raise InstanceError("Could not export. Check free space and the selected mod and pack files.") from exc
    return final


def packs(source: Source, group: str) -> list[dict]:
    """ZIPs and unpacked packs, including items hidden from Minecraft."""
    if group not in PACK_TYPES:
        raise InstanceError("Choose Resources or Shaders.")
    root = source.content(group)
    result = []
    for enabled, folder in [(True, root), (False, checked_path(source.game, root / DISABLED))]:
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            if item.name.startswith(".") or "maestro-moved" in item.name.lower():
                continue
            checked_path(source.game, item)
            is_dir = item.is_dir()
            if is_dir:
                marker = item / ("pack.mcmeta" if group == "resourcepacks" else "shaders")
                if not checked_path(source.game, marker).exists():
                    continue
            if is_dir or (item.is_file() and item.suffix.lower() == ".zip"):
                result.append({"name": item.name, "enabled": enabled, "folder": is_dir})
    return sorted(result, key=lambda entry: (not entry["enabled"], entry["name"].casefold()))


def toggle_pack(source: Source, group: str, name: str, enable: bool) -> None:
    """Move a listed pack between visible and hidden, without touching options.txt."""
    if type(enable) is not bool or not any(
        item["name"] == name and item["enabled"] != enable for item in packs(source, group)
    ):
        raise InstanceError("That pack changed. Refresh the list and try again.")
    root = source.content(group)
    shown, hidden = root / name, root / DISABLED / name
    original, new = (hidden, shown) if enable else (shown, hidden)
    try:
        checked_path(source.game, new)
        if new.exists():
            raise InstanceError("Another pack has the same name. Rename one in its folder first.")
        new.parent.mkdir(exist_ok=True)
        disk.rename(original, new)
    except OSError as exc:
        raise InstanceError(f"Could not move that pack. {disk.explain(exc)}") from exc
