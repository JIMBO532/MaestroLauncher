"""Mods that need other mods.

Two sources say what a mod needs. Modrinth's version record names projects and
is known before anything is downloaded, so it drives the preview. The jar's own
description (``modfile``) names mod IDs and is what the loader enforces, so it decides
what is missing. ``install`` goes by both: everything is downloaded beside the
mods folder first, checked, and then moved in together or not at all.
"""

from __future__ import annotations

import ast
import io
import operator
import re
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from core import disk, loaders, modfile, modmanager, mods
from core.installer import Progress, ProgressCallback
from core.mods import ModError, ModFile

DISABLED = ".disabled"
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
    version: str = ""
    minecraft: str = ""
    breaks: dict[str, str] = field(default_factory=dict, hash=False)
    ranges: dict[str, str] = field(default_factory=dict, hash=False)
    aliases: frozenset[str] = frozenset()  # the other names it goes by, without what is packed inside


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


def _manifest(archive: zipfile.ZipFile, loader: Optional[str]) -> modfile.Manifest:
    try:
        return modfile.read(archive, loader)
    except KeyError:  # Kotlin for Forge is only a shell around the mods packed inside it.
        packed = modfile._packed(archive) if loader in ("forge", "neoforge", None) else ()
        if not packed:
            raise
        return modfile.Manifest("", packed=packed)


def _inside(
    archive: zipfile.ZipFile, data: modfile.Manifest, loader: Optional[str], depth: int = 0,
) -> tuple[set[str], list[str]]:
    """Every mod ID in this file, and what those mods need. Fabric just leaves out a packed mod that misses something."""
    found, needs = {data.mod_id, *data.provides}, list(data.needs)
    for name in data.packed if depth < _NESTED_MAX_DEPTH else ():
        try:
            if archive.getinfo(name).file_size > _NESTED_MAX_BYTES:
                continue
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
                names, more = _inside(inner, _manifest(inner, loader), loader, depth + 1)
            found |= names
            if loader in ("forge", "neoforge"):
                needs += more
        except modfile.BAD_JAR:
            continue
    return found - {""}, needs


def read_jar(path: Path, loader: Optional[str] = None) -> Optional[Jar]:
    """What a mod file brings and needs, or None when it is not a mod (for ``loader``, if one is given)."""
    try:
        info = path.stat()
        key = (str(path), loader, info.st_ino, info.st_size, info.st_mtime_ns)
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        with zipfile.ZipFile(path) as archive:
            data = _manifest(archive, loader)
            names, needs = _inside(archive, data, loader)
            jar: Optional[Jar] = Jar(path, data.mod_id, data.name or data.mod_id or path.name,
                                     frozenset(names), tuple(dict.fromkeys(needs)), data.client,
                                     data.version, data.minecraft, data.breaks, data.ranges,
                                     frozenset(data.provides) - {data.mod_id, ""})
    except modfile.BAD_JAR:
        return None
    with _cache_lock:
        _cache[key] = jar
        while len(_cache) > 1000:
            _cache.popitem(last=False)
    return jar


def _jars(folder: Path, disabled: bool = False, loader: Optional[str] = mods.MOD_LOADER_DEFAULT) -> list[Jar]:
    try:
        paths = sorted(p for p in folder.iterdir()
                       if p.name.lower().endswith(".jar" + (DISABLED if disabled else "")) and p.is_file())
    except OSError:
        return []
    return [jar for path in paths if (jar := read_jar(path, loader))]


def _missing(jars: Sequence[Jar], existing: Sequence[Jar] = ()) -> list[MissingMod]:
    present = {name for jar in (*existing, *jars) if jar.client for name in jar.provides}
    wanted: dict[str, list[str]] = {}
    for jar in jars:
        if jar.client:
            for name in jar.needs:
                if name not in present and jar.name not in wanted.setdefault(name, []):
                    wanted[name].append(jar.name)
    return [MissingMod(name, tuple(by)) for name, by in sorted(wanted.items()) if by]


def missing_mods(instance: Path | str, loader: Optional[str] = mods.MOD_LOADER_DEFAULT) -> list[MissingMod]:
    """Mods the enabled ones require and nothing in the folder provides. Works offline."""
    return _missing(_jars(modmanager.mods_directory(instance), loader=loader))


# --- planning -------------------------------------------------------------------


def _best(project: str, game_version: str, loader: Optional[str], exact: str = "") -> ModFile:
    """The build of a required mod: the exact one its author asked for if it fits, else the best one."""
    if exact:
        try:
            version = mods._api_get(f"/version/{exact}")
        except mods.ModUnavailable:
            raise
        except ModError:
            version = None  # Taken down since.
        if isinstance(version, dict) and version.get("files"):
            project = project or str(version.get("project_id") or "")
            if game_version in (version.get("game_versions") or ()) and (
                    not loader or loaders.fits(loader, version.get("loaders"))):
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


class _NoBuild(ModError):
    def __init__(self, project: str, needed_by: str) -> None:
        super().__init__(project)
        self.project = project
        self.needed_by = needed_by


def _requirements(
    wanted: ModFile, game_version: str, loader: Optional[str],
    present: Callable[[str, str], bool], add: Callable[[ModFile, str], Optional[ModFile]],
    local: Optional[dict[str, ModFile]] = None,
) -> None:
    """Walk required projects once. Only follow the files the caller actually accepts."""
    queue = [(entry, wanted.project_id) for entry in wanted.requires]
    seen = {wanted.project_id}
    while queue:
        (needed, exact), by = queue.pop(0)
        if needed and (needed in seen or present(needed, exact)):  # present may switch a mod on
            continue
        try:
            file = (local or {}).get(needed) or _best(needed, game_version, loader, exact)
        except mods.ModUnavailable:
            raise
        except ModError as exc:
            raise _NoBuild(needed, by) from exc
        if file.project_id in seen or (file.project_id != needed and present(file.project_id, exact)):
            continue
        seen.add(file.project_id)
        if len(seen) > MAX_MODS + 1:
            raise ModError("This mod asks for too many other mods, so it was not installed.")
        accepted = add(file, by)
        if accepted:
            queue.extend((entry, accepted.project_id) for entry in accepted.requires)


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

    found: list[tuple[ModFile, str]] = []
    enable: list[str] = []

    def present(needed: str, exact: str) -> bool:
        if needed == project or needed in on:
            return True
        if needed in off:
            on.add(needed)
            enable.append(off[needed])
            return True
        return False

    def add(file: ModFile, by: str) -> ModFile:
        found.append((file, by))
        return file

    try:
        _requirements(wanted, game_version, loader, present, add)
    except _NoBuild as exc:
        needed, by = exc.project, exc.needed_by
        titles = _titles([needed, by])
        raise ModError(
            f"{titles.get(by, 'This mod')} needs {titles.get(needed, 'another mod')}, which has no version for "
            f"Minecraft {game_version}. Minecraft would not start with it."
        ) from exc

    titles = _titles([wanted.project_id, *(file.project_id for file, _ in found), *(by for _, by in found)])
    needs = tuple(Need(file, titles.get(file.project_id, file.filename), titles.get(by, by)) for file, by in found)
    return Plan(wanted, needs, tuple(enable))


def _titles(ids: Iterable[str]) -> dict[str, str]:
    try:
        return mods.project_titles([entry for entry in dict.fromkeys(ids) if entry])
    except ModError:
        return {}  # File names will do.


# --- installing -----------------------------------------------------------------


_COMPARISONS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "=": operator.eq}
_NUMBER = r"[0-9]{1,10}(?:\.[0-9]{1,10})*(?:\+[A-Za-z0-9.-]+)?"
_INTERVAL = r"([\[(])([^\[\]()'\"]*)([\])])"


def _parts(value: str) -> tuple[int, ...]:
    numbers = [int(n) for n in value.partition("+")[0].split(".")]
    while numbers and not numbers[-1]:
        numbers.pop()
    return tuple(numbers)


def _all(answers: Sequence[Optional[bool]]) -> Optional[bool]:
    return False if False in answers else None if None in answers or not answers else True


def _any(answers: Sequence[Optional[bool]]) -> Optional[bool]:
    return True if True in answers else None if None in answers or not answers else False


def _within(opening: str, body: str, closing: str, version: str) -> Optional[bool]:
    """One interval of Forge's and NeoForge's: ``[1.0,2.0)``, ``[1.0]``, ``(,2.0]``."""
    low, comma, high = body.partition(",")
    if not comma:
        if not low:
            return None
        opening, closing, high = "[", "]", low

    def side(bound: str, sign: str) -> Optional[bool]:
        if not bound:
            return True
        if not re.fullmatch(_NUMBER, bound) or not re.fullmatch(_NUMBER, version):
            return None
        return _COMPARISONS[sign](_parts(version), _parts(bound))

    return _all([side(low, ">=" if opening == "[" else ">"), side(high, "<=" if closing == "]" else "<")])


def _matches(constraint: str, version: str) -> Optional[bool]:
    """None when it can't be told for sure. Fabric lists, || and intervals are alternatives, spaces mean AND."""
    if not constraint or len(constraint) > 1024:
        return None
    packed = "".join(constraint.split())
    if re.fullmatch(f"(?:{_INTERVAL},?)+", packed):
        return _any([_within(*found, version) for found in re.findall(_INTERVAL, packed)])
    ranges = [constraint]
    if constraint.startswith("["):
        try:
            ranges = ast.literal_eval(constraint)  # modfile stores Fabric lists as their string representation.
        except (ValueError, SyntaxError, RecursionError):
            return None
        if not isinstance(ranges, list) or not all(isinstance(item, str) for item in ranges):
            return None

    def matches(term: str) -> Optional[bool]:
        if term == "*":
            return True
        if not re.fullmatch(_NUMBER, version):
            return None
        family = re.fullmatch(r"([0-9]{1,10}(?:\.[0-9]{1,10})*)\.[xX*]", term)
        if family:
            wanted = [int(n) for n in family[1].split(".")]
            have = [int(n) for n in version.partition("+")[0].split(".")]
            return (have + [0] * len(wanted))[:len(wanted)] == wanted
        match = re.fullmatch(rf"(<=|>=|=|<|>)?({_NUMBER})", term)
        return _COMPARISONS[match[1] or "="](_parts(version), _parts(match[2])) if match else None

    return _any([_all([matches(term) for term in group.split()]) for item in ranges for group in item.split("||")])


def _conflict(left: Jar, right: Jar) -> bool:
    if {left.mod_id, right.mod_id} == {"sodium", "vulkanmod"}:
        return True  # Two renderers. Builds for older Minecraft don't say so.
    return left.mod_id != right.mod_id and any(
        _matches(one.breaks.get(other.mod_id, ""), other.version)
        or any(one.breaks.get(name) == "*" for name in other.aliases - {one.mod_id} - one.aliases)
        for one, other in ((left, right), (right, left)))


def _wrong_version(jar: Jar, needed: Jar) -> bool:
    """``jar`` needs that mod, but surely not in this version."""
    return _matches(jar.ranges.get(needed.mod_id, ""), needed.version) is False


def _check(jar: Optional[Jar], path: Path, folder: Path, game_version: str, loader: Optional[str],
           there: Sequence[Jar] = (), beside: Sequence[Jar] = ()) -> None:
    """Refuse a downloaded jar the loader would refuse, before it is in the mods folder.

    ``there`` are the mods it will run with, ``beside`` those that arrive or are switched on together with it.
    """
    meta = mods.read_fabric_metadata(path, loader)
    if not jar or not meta:
        return
    if mods._wrong_game_version(meta.minecraft, game_version):
        raise ModError(f"{jar.name} is built for Minecraft {meta.minecraft}, not {game_version}.")
    for current in mods._enabled_mods(folder.parent, loader):
        if current.mod_id != meta.mod_id and (current.breaks.get(meta.mod_id) == "*" or meta.breaks.get(current.mod_id) == "*"):
            raise ModError(f"{jar.name} can't run together with {current.mod_id}. Turn one of them off in Mods first.")
    for other in beside:
        if other.mod_id != jar.mod_id and (jar.breaks.get(other.mod_id) == "*" or other.breaks.get(jar.mod_id) == "*"):
            raise ModError(f"{jar.name} can't run together with {other.name}, and both are needed here. Nothing was added.")
    for other in there:
        if _wrong_version(jar, other):
            raise ModError(f"{jar.name} needs another version of {other.name} than the one in Mods ({other.version}). "
                           "Update that one first, then try again.")


class _Changes:
    """Moves files into the mods folder and can take every move back."""

    def __init__(self) -> None:
        self._undo: list[tuple[Path, Callable[[], object]]] = []

    def add(self, source: Path, target: Path) -> None:
        disk.rename(source, target)
        self._undo.append((target, lambda: target.unlink(missing_ok=True)))

    def made(self, target: Path) -> None:
        self._undo.append((target, lambda: target.unlink(missing_ok=True)))

    def rename(self, source: Path, target: Path) -> None:
        disk.rename(source, target)
        self._undo.append((target, lambda: disk.rename(target, source)))

    def undo(self) -> None:
        """Take it all back. Says so when another program would not let go of a file."""
        left = []
        while self._undo:
            target, action = self._undo.pop()
            for attempt in range(5):  # A scanner may look at a new file for a moment.
                try:
                    action()
                    break
                except OSError:
                    time.sleep(0.2)
            else:
                left.append(target.name)
        if left:
            raise ModError(f"This stopped halfway, and another app is still using {', '.join(left)}. "
                           "Close Minecraft and that app, then delete it or switch it off in Mods.")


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
    loader: Optional[str] = mods.MOD_LOADER_DEFAULT,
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
            joining: list[Jar] = []
            here = _jars(folder, loader=loader)
            present = {name for jar in here for name in jar.provides}
            waking = [jar for name in plan.enable if (jar := read_jar(folder / name, loader))]
            for file in (*(need.file for need in plan.needs if need.file.project_type == "mod"), plan.wanted):
                path = _fetch(file, stage, folder, on_progress)
                if path is None:
                    continue
                jar = read_jar(path, loader)
                if file is not plan.wanted and jar and jar.mod_id in present:
                    continue  # Someone's own build of it, which Modrinth does not know.
                twin = next((other for other in here if jar and jar.mod_id and other.mod_id == jar.mod_id), None)
                if twin:
                    raise ModError(f"{twin.name} is already in Mods ({twin.path.name}). Use Check for updates there to get a newer one.")
                _check(jar, path, folder, game_version, loader, [*here, *waking], [*waking, *joining])
                arrived.append(path)
                if jar:
                    joining.append(jar)
            for need in plan.needs:
                if need.file.project_type != "mod":  # A resource pack some mod asks for.
                    new = not (root / mods.subdirectory_for(need.file.project_type) / need.file.filename).exists()
                    pack = mods.download_file(need.file, root, on_progress=on_progress)
                    if new:
                        changes.made(pack)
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


def _candidates(missing: MissingMod, around: Iterable[Jar], game_version: str, loader: Optional[str]) -> Iterable[ModFile]:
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
    needing = [jar.path for jar in around if missing.mod_id in jar.needs]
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
    enabled = _jars(folder, loader=loader)
    switched_off = _jars(folder, True, loader)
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
                for file in _candidates(entry, [*enabled, *enable, *arrived], game_version, loader):
                    if (folder / file.filename).exists() or (stage / "mods" / file.filename).exists():
                        continue
                    path = mods.download_file(file, stage, on_progress=on_progress)
                    jar = read_jar(path, loader)
                    if jar and entry.mod_id in jar.provides:
                        _check(jar, path, folder, game_version, loader, beside=[*enable, *arrived])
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
