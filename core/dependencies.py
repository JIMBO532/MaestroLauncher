"""Mods that need other mods.

Two sources say what a mod needs. Modrinth's version record names projects and
is known before anything is downloaded, so it drives the preview. The jar's own
``fabric.mod.json`` names mod IDs and is what the loader enforces, so it decides
what is missing. ``install`` goes by both: everything is downloaded beside the
mods folder first, checked, and then moved in together or not at all.
"""

from __future__ import annotations

import io
import json
import re
import tempfile
import threading
import zipfile
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from core import disk, modmanager, mods
from core.installer import Progress, ProgressCallback
from core.mods import ModError, ModFile

DISABLED = ".disabled"
# The game and the loader bring these themselves.
BUILT_IN = frozenset({"minecraft", "java", "fabricloader", "fabric-loader", "quilt_loader", "mixinextras"})
# Mod IDs whose Modrinth page goes by another name.
PAGES = {
    "fabric": "fabric-api", "cloth-config2": "cloth-config", "architectury": "architectury-api",
    "yet_another_config_lib_v3": "yacl", "yet_another_config_lib": "yacl", "owo": "owo-lib",
    "forgeconfigapiport": "forge-config-api-port", "puzzleslib": "puzzles-lib", "libipn": "libipn",
    "cardinal-components-base": "cardinal-components-api", "midnightlib": "midnightlib",
    "bookshelf": "bookshelf-lib", "resourcefullib": "resourceful-lib", "resourcefulconfig": "resourceful-config",
}
_MOD_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
MAX_MODS = 80  # More than any mod really pulls in; a wrong record must not fetch half of Modrinth.
_NESTED_MAX_BYTES = 48 * 1024 * 1024
_NESTED_MAX_DEPTH = 3


@dataclass(frozen=True)
class Jar:
    """What one mod file brings and needs."""

    path: Path
    mod_id: str
    name: str
    provides: frozenset[str]  # its own ID, the aliases it declares, and everything packed inside it
    needs: tuple[str, ...]
    client: bool = True


@dataclass(frozen=True)
class MissingMod:
    mod_id: str
    needed_by: tuple[str, ...]


@dataclass(frozen=True)
class Need:
    """One file to download because of another mod."""

    file: ModFile
    title: str
    needed_by: str


@dataclass(frozen=True)
class Plan:
    """What installing one mod takes. ``wanted`` is None when only its needs are."""

    wanted: ModFile
    needs: tuple[Need, ...] = ()
    enable: tuple[str, ...] = ()  # files that are there but switched off

    @property
    def extra_projects(self) -> list[str]:
        return [need.file.project_id for need in self.needs]


@dataclass
class Report:
    installed: list[str] = field(default_factory=list)
    enabled: list[str] = field(default_factory=list)
    unknown: list[MissingMod] = field(default_factory=list)


# --- reading jars ---------------------------------------------------------------

_cache: "OrderedDict[tuple, Optional[Jar]]" = OrderedDict()
_cache_lock = threading.Lock()
_BAD_JAR = (OSError, KeyError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error,
            NotImplementedError, RecursionError)


def _manifest(archive: zipfile.ZipFile) -> dict:
    if archive.getinfo("fabric.mod.json").file_size > 1024 * 1024:
        raise ValueError
    data = json.loads(archive.read("fabric.mod.json").decode("utf-8", errors="replace"), strict=False)
    if not isinstance(data, dict):
        raise ValueError
    return data


def _names(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, dict)) else []


def _provided(archive: zipfile.ZipFile, data: dict, depth: int = 0) -> set[str]:
    found = {str(data.get("id") or ""), *_names(data.get("provides"))}
    for entry in data.get("jars") or () if isinstance(data.get("jars"), list) else ():
        name = entry.get("file") if isinstance(entry, dict) else None
        if not isinstance(name, str) or depth >= _NESTED_MAX_DEPTH:
            continue
        try:
            if archive.getinfo(name).file_size > _NESTED_MAX_BYTES:
                continue
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
                found |= _provided(inner, _manifest(inner), depth + 1)
        except _BAD_JAR:
            continue
    return found - {""}


def read_jar(path: Path) -> Optional[Jar]:
    """What a mod file brings and needs, or None when it is not a Fabric mod."""
    try:
        info = path.stat()
        key = (str(path), info.st_ino, info.st_size, info.st_mtime_ns)
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        with zipfile.ZipFile(path) as archive:
            data = _manifest(archive)
            jar: Optional[Jar] = Jar(
                path, str(data.get("id") or ""), str(data.get("name") or data.get("id") or path.name),
                frozenset(_provided(archive, data)),
                tuple(name for name in _names(data.get("depends")) if name not in BUILT_IN),
                data.get("environment") != "server",
            )
    except _BAD_JAR:
        return None
    with _cache_lock:
        _cache[key] = jar
        while len(_cache) > 1000:
            _cache.popitem(last=False)
    return jar


def _jars(folder: Path, disabled: bool = False) -> list[Jar]:
    try:
        paths = sorted(p for p in folder.iterdir()
                       if p.name.lower().endswith(".jar" + (DISABLED if disabled else "")) and p.is_file())
    except OSError:
        return []
    return [jar for path in paths if (jar := read_jar(path))]


def _missing(jars: Sequence[Jar]) -> list[MissingMod]:
    present = {name for jar in jars if jar.client for name in jar.provides}
    wanted: dict[str, list[str]] = {}
    for jar in jars:
        if jar.client:
            for name in jar.needs:
                if name not in present and jar.name not in wanted.setdefault(name, []):
                    wanted[name].append(jar.name)
    return [MissingMod(name, tuple(by)) for name, by in sorted(wanted.items()) if by]


def missing_mods(instance: Path | str) -> list[MissingMod]:
    """Mods the enabled ones require and nothing in the folder provides. Works offline."""
    return _missing(_jars(modmanager.mods_directory(instance)))


# --- planning -------------------------------------------------------------------


def _best(project: str, game_version: str, loader: Optional[str], exact: str = "") -> ModFile:
    """The build of a required mod: the exact one its author asked for if it fits, else the best one."""
    if exact:
        version = mods._api_get(f"/version/{exact}")
        if isinstance(version, dict) and version.get("files"):
            project = project or str(version.get("project_id") or "")
            if game_version in (version.get("game_versions") or ()) and (
                    not loader or loader in (version.get("loaders") or ())):
                return mods.mod_file(version, "mod", project)
    if not project:
        raise ModError("it asks for a mod Modrinth no longer has")
    kind = mods.get_project_type(project)
    try:
        return mods.resolve_version(project, game_version, loader=loader, project_type=kind)
    except mods.ModUnavailable:
        raise
    except ModError:
        return mods.resolve_version(project, game_version, loader=loader, project_type=kind, allow_unstable=True)


def plan_install(
    project: str, game_version: str, instance: Path | str, loader: Optional[str] = mods.MOD_LOADER_DEFAULT,
    project_type: Optional[str] = None,
) -> Plan:
    """Everything one project needs that is not there yet. Downloads nothing.

    Raises ModError when a required mod has no build for this version: the game
    would refuse to start with the mod that needs it.
    """
    wanted = mods.resolve_version(project, game_version, loader=loader, project_type=project_type)
    if wanted.project_type != "mod" or not wanted.requires:
        return Plan(wanted)
    try:
        listed = modmanager.list_mods(instance)
    except modmanager.ModManagerError as exc:
        raise ModError(str(exc)) from exc
    on = {mod.project_id for mod in listed if mod.enabled and mod.project_id}
    off = {mod.project_id: mod.file_name for mod in listed if not mod.enabled and mod.project_id}

    seen = {wanted.project_id, project}
    found: list[tuple[ModFile, str]] = []
    enable: list[str] = []
    queue = [(entry, wanted.project_id) for entry in wanted.requires]
    while queue:
        (needed, exact), by = queue.pop(0)
        if needed and (needed in seen or needed in on):
            continue
        if needed in off:
            seen.add(needed)
            enable.append(off[needed])
            continue
        try:
            file = _best(needed, game_version, loader, exact)
        except mods.ModUnavailable:
            raise
        except ModError as exc:
            titles = _titles([needed, by])
            raise ModError(
                f"{titles.get(by, 'This mod')} needs {titles.get(needed, 'another mod')}, which has no version for "
                f"Minecraft {game_version}. Minecraft would not start with it."
            ) from exc
        if file.project_id in seen or file.project_id in on:
            continue
        seen.update({needed, file.project_id})
        found.append((file, by))
        if len(found) > MAX_MODS:
            raise ModError("This mod asks for too many other mods, so it was not installed.")
        queue.extend((entry, file.project_id) for entry in file.requires)

    titles = _titles([wanted.project_id, *(file.project_id for file, _ in found), *(by for _, by in found)])
    needs = tuple(Need(file, titles.get(file.project_id, file.filename), titles.get(by, by)) for file, by in found)
    return Plan(wanted, needs, tuple(enable))


def _titles(ids: Iterable[str]) -> dict[str, str]:
    try:
        return mods.project_titles([entry for entry in dict.fromkeys(ids) if entry])
    except ModError:
        return {}  # File names will do.


# --- installing -----------------------------------------------------------------


def _check(jar: Optional[Jar], path: Path, folder: Path, game_version: str) -> None:
    """Refuse a downloaded jar the loader would refuse, before it is in the mods folder."""
    meta = mods.read_fabric_metadata(path)
    if not jar or not meta:
        return
    if mods._wrong_game_version(meta.minecraft, game_version):
        raise ModError(f"{jar.name} is built for Minecraft {meta.minecraft}, not {game_version}.")
    for current in mods._enabled_mods(folder.parent):
        if current.mod_id != meta.mod_id and (current.breaks.get(meta.mod_id) == "*" or meta.breaks.get(current.mod_id) == "*"):
            raise ModError(f"{jar.name} can't run together with {current.mod_id}. Turn one of them off in Mods first.")


class _Changes:
    """Moves files into the mods folder and can take every move back."""

    def __init__(self) -> None:
        self._undo: list[Callable[[], object]] = []

    def add(self, source: Path, target: Path) -> None:
        disk.rename(source, target)
        self._undo.append(lambda: target.unlink(missing_ok=True))

    def rename(self, source: Path, target: Path) -> None:
        disk.rename(source, target)
        self._undo.append(lambda: disk.rename(target, source))

    def undo(self) -> None:
        while self._undo:
            try:
                self._undo.pop()()
            except OSError:
                continue


def _fetch(file: ModFile, stage: Path, folder: Path, on_progress: Optional[ProgressCallback]) -> Optional[Path]:
    """Download beside the mods folder. None when the very same file is there already."""
    target = folder / file.filename
    if target.exists():
        if file.sha1 and mods._sha1(target) == file.sha1:
            return None
        raise ModError(f"There is already a different file called {file.filename} in Mods. Delete it first, then try again.")
    return mods.download_file(file, stage, on_progress=on_progress)


def install(
    plan: Plan, instance: Path | str, game_version: str, on_progress: Optional[ProgressCallback] = None,
) -> Path:
    """Carry out a plan: every file arrives, or the mods folder stays as it was.

    Returns where the mod itself is.
    """
    root = Path(instance).expanduser()
    if plan.wanted.project_type != "mod":
        return mods.download_file(plan.wanted, root, on_progress=on_progress)
    folder = mods._prepare_directory(modmanager.mods_directory(root))
    mods.clear_abandoned(root, mods.CANDIDATE_PREFIX)
    target = folder / plan.wanted.filename
    changes = _Changes()
    with tempfile.TemporaryDirectory(prefix=mods.CANDIDATE_PREFIX, dir=root) as work:
        try:
            stage = Path(work)
            arrived: list[Path] = []
            here = _jars(folder)
            present = {name for jar in here for name in jar.provides}
            for file in (*(need.file for need in plan.needs), plan.wanted):
                path = _fetch(file, stage, folder, on_progress)
                if path is None:
                    continue
                jar = read_jar(path)
                if file is not plan.wanted and jar and jar.mod_id in present:
                    continue  # Someone's own build of it, which Modrinth does not know.
                twin = next((other for other in here if jar and jar.mod_id and other.mod_id == jar.mod_id), None)
                if twin:
                    raise ModError(f"{twin.name} is already in Mods ({twin.path.name}). Use Check for updates there to get a newer one.")
                _check(jar, path, folder, game_version)
                arrived.append(path)
            for name in plan.enable:
                if (folder / name).exists():
                    changes.rename(folder / name, folder / name[: -len(DISABLED)])
            for path in arrived:
                changes.add(path, folder / path.name)
        except BaseException as exc:
            changes.undo()
            if isinstance(exc, OSError):
                raise ModError(f"Could not add the mods. {disk.explain(exc)}") from exc
            raise
    return target


def _candidates(missing: MissingMod, folder: Path, game_version: str, loader: Optional[str]) -> Iterable[ModFile]:
    """Builds that may be the missing mod, the likeliest first. Only its jar can tell."""
    tried: set[str] = set()

    def build(project: str, exact: str = "") -> Optional[ModFile]:
        if (project or exact) in tried:
            return None
        tried.add(project or exact)
        try:
            return _best(project, game_version, loader, exact)
        except mods.ModUnavailable:
            raise
        except ModError:
            return None

    if _MOD_ID.fullmatch(missing.mod_id):  # It comes out of a jar and goes into an address.
        slug = missing.mod_id.replace("_", "-")
        for project in dict.fromkeys(filter(None, (PAGES.get(missing.mod_id), slug, missing.mod_id))):
            if file := build(project):
                yield file
    # Its page has another name: ask what the mods that need it say on Modrinth.
    needing = [jar.path for jar in _jars(folder) if missing.mod_id in jar.needs]
    if needing:
        versions, _ = modmanager._lookup_versions(
            [modmanager._hashes(path)[1] for path in needing], [mods._sha1(path) for path in needing])
        for version in versions.values():
            for project, exact in mods.mod_file(version, "mod", "").requires:
                if file := build(project, exact):
                    yield file


def install_missing(
    instance: Path | str, game_version: str, loader: Optional[str] = mods.MOD_LOADER_DEFAULT,
    on_progress: Optional[ProgressCallback] = None,
) -> Report:
    """Fetch or switch on what ``missing_mods`` names, and what those need in turn.

    All of it goes in together. What Modrinth does not have is in ``unknown``.
    """
    root = Path(instance).expanduser()
    folder = mods._prepare_directory(modmanager.mods_directory(root))
    mods.clear_abandoned(root, mods.CANDIDATE_PREFIX)
    report = Report()
    enabled = _jars(folder)
    switched_off = _jars(folder, disabled=True)
    enable: list[Jar] = []
    arrived: list[Jar] = []
    hopeless: dict[str, MissingMod] = {}
    changes = _Changes()

    with tempfile.TemporaryDirectory(prefix=mods.CANDIDATE_PREFIX, dir=root) as work:
        stage = Path(work)
        try:
            while True:
                missing = [entry for entry in _missing([*enabled, *enable, *arrived]) if entry.mod_id not in hopeless]
                if not missing or len(arrived) >= MAX_MODS:
                    break
                entry = missing[0]
                there = next((jar for jar in switched_off if entry.mod_id in jar.provides), None)
                if there:
                    switched_off.remove(there)
                    enable.append(there)
                    continue
                if on_progress:
                    on_progress(Progress(f"Looking for {entry.mod_id}", len(arrived), len(arrived) + len(missing)))
                hopeless[entry.mod_id] = entry
                for file in _candidates(entry, folder, game_version, loader):
                    if (folder / file.filename).exists() or (stage / "mods" / file.filename).exists():
                        continue
                    path = mods.download_file(file, stage, on_progress=on_progress)
                    jar = read_jar(path)
                    if jar and entry.mod_id in jar.provides:
                        _check(jar, path, folder, game_version)
                        arrived.append(jar)
                        del hopeless[entry.mod_id]
                        break
                    path.unlink(missing_ok=True)
            for jar in enable:
                changes.rename(jar.path, jar.path.with_name(jar.path.name[: -len(DISABLED)]))
                report.enabled.append(jar.name)
            for jar in arrived:
                changes.add(jar.path, folder / jar.path.name)
                report.installed.append(jar.name)
        except BaseException as exc:
            changes.undo()
            if isinstance(exc, OSError):
                raise ModError(f"Could not add the missing mods. {disk.explain(exc)}") from exc
            raise
    report.unknown = list(hopeless.values())
    return report
