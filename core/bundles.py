"""Suggested mods for one instance. Check each choice with its requirements before publishing any changes."""

from __future__ import annotations

import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from core import dependencies, disk, installer, loaders, modmanager, mods, mrpack
from core.dependencies import Jar
from core.installer import Progress, ProgressCallback
from core.instances import InstanceError, checked_path
from core.mods import ModError, ModFile

FPS, PRETTY, QOL = "fps", "pretty", "qol"
BUNDLES: tuple[str, ...] = (FPS, PRETTY, QOL)
_LISTS = {
    PRETTY: (
        ("iris", "YL57xq9U"), ("lambdynamiclights", "yBW8D80W"), ("fallingleaves", "WhbRG4iK"),
        ("3dskinlayers", "zV5r3pPn"), ("subtle-effects", "4q8UOK1d"), ("not-enough-animations", "MPCX6s5C"),
        ("sound-physics-remastered", "qyVF9oeo"),
    ),
    QOL: (
        ("appleskin", "EsAfCjCV"), ("jade", "nvQzSEkH"), ("mouse-tweaks", "aC3cM3Vq"),
        ("ok-zoomer", "aXf2OSFU"), ("shulkerboxtooltip", "2M01OLQq"), ("controlling", "xv94TkTM"),
        ("chat-heads", "Wb5oqrBJ"), ("status-effect-bars", "x02cBj9Y"),
    ),
}


@dataclass(frozen=True)
class BundleMod:
    project_id: str
    slug: str
    title: str
    description: str


@dataclass(frozen=True)
class Skipped:
    project_id: str
    title: str
    reason: str


@dataclass(frozen=True)
class BundleReport:
    installed: tuple[str, ...]
    needed: tuple[str, ...]
    enabled: tuple[str, ...]
    already: tuple[str, ...]
    skipped: tuple[Skipped, ...]


class BundleCancelled(ModError):
    """The player stopped the install."""


def contents(bundle: str) -> list[BundleMod]:
    if bundle == FPS:
        collection = mods.fetch_collection(mods.OPTIMIZATION_COLLECTION)
        keys = list(dict.fromkeys((installer.SODIUM_PROJECT, *collection.project_ids)))
    elif bundle in _LISTS:
        keys = [project for _, project in _LISTS[bundle]]
    else:
        raise ModError("Pick a mod bundle from the list.")

    projects = modmanager._lookup_projects(keys)
    # Sodium is named by slug. It may also be in the collection under its ID.
    by_slug = {p.get("slug"): p for p in projects.values()}
    found = {}
    for key in keys:
        project = projects.get(key) or by_slug.get(key)
        if project:
            identifier = str(project["id"])
            slug = str(project.get("slug") or identifier)
            found[identifier] = BundleMod(identifier, slug, str(project.get("title") or slug),
                                          str(project.get("description") or ""))
    return list(found.values())


class _Skip(Exception):
    """One choice cannot go in. Other choices can still use the staged downloads."""


@dataclass(frozen=True)
class _Ready:
    jar: Jar
    project: str
    build: Optional[ModFile]  # None for a local jar Modrinth does not know


class _Batch:
    def __init__(
        self, root: Path, stage: Path, version: str, loader: Optional[str],
        on_progress: Optional[ProgressCallback], cancel_event: Optional[threading.Event],
    ) -> None:
        self.folder = checked_path(root, modmanager.mods_directory(root))
        self.stage, self.version, self.loader = stage, version, loader
        self.limit = dependencies.MAX_MODS
        self.on_progress, self.cancel_event = on_progress, cancel_event
        self.downloads: dict[ModFile, Jar] = {}
        self.enabled: list[Jar] = []
        self.disabled: list[Jar] = []
        self.local: dict[Path, ModFile] = {}
        self.off: dict[str, ModFile] = {}
        self.accepted: dict[Path, _Ready] = {}
        self.skipped: list[Skipped] = []
        self.already: list[str] = []
        paths = [checked_path(root, path) for path in modmanager._scan(root)]
        if paths:
            hashes = {}
            for path in paths:
                self.check_cancel()
                hashes[path] = modmanager._hashes(path)
            versions, algorithm = modmanager._lookup_versions([h[1] for h in hashes.values()], [h[0] for h in hashes.values()])
            for path, pair in hashes.items():
                record = versions.get(pair[1 if algorithm == "sha512" else 0])
                jar = dependencies.read_jar(path, loader)
                if record and record.get("project_id"):
                    file = mods.mod_file(record, "mod", record["project_id"])
                    if not jar and loader and not loaders.fits(loader, file.loaders):
                        continue  # The same mod for another loader does nothing here.
                    self.local[path] = file
                    if not modmanager._is_enabled_name(path.name):
                        self.off[file.project_id] = file
                if jar:
                    (self.enabled if modmanager._is_enabled_name(path.name) else self.disabled).append(jar)

    def check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise BundleCancelled("Mod installation cancelled.")

    def progress(self, tick: Progress) -> None:
        # A download into the temporary folder is not an installation yet.
        if self.on_progress and not tick.status.startswith("Installed "):
            self.on_progress(tick)
        self.check_cancel()

    def download(self, file: ModFile) -> Jar:
        self.check_cancel()
        if file not in self.downloads:
            if file.project_type != "mod" or not file.filename.lower().endswith(".jar"):
                raise _Skip("This file is not a mod for this loader.")
            mrpack._check_relative_path(file.filename)
            path = mods.download_file(file, self.stage / str(len(self.downloads)), on_progress=self.progress)
            jar = dependencies.read_jar(path, self.loader)
            if not jar or not jar.provides:
                raise _Skip("This file is not a mod for this loader.")
            self.downloads[file] = jar
        return self.downloads[file]

    def present(self, project: str, exact: str) -> bool:
        """Whether it goes in or is there. In another version than ``exact`` is fine unless a jar says no, see include."""
        self.check_cancel()
        return (any(file.project_id == project and modmanager._is_enabled_name(path.name) for path, file in self.local.items())
                or any(item.project == project for item in self.accepted.values()))

    def include(self, jar: Jar, project: str, file: Optional[ModFile]) -> Optional[ModFile]:
        if not jar.client:
            raise _Skip("This mod is for servers only.")
        if file and (self.version not in file.game_versions or self.loader and not loaders.fits(self.loader, file.loaders)):
            raise _Skip(f"{jar.name} has no compatible build in Mods. Check for updates there.")
        minecraft = jar.minecraft or jar.ranges.get("minecraft", "")
        if mods._wrong_game_version(jar.minecraft, self.version) or dependencies._matches(
                jar.ranges.get("minecraft", ""), self.version) is False:
            raise _Skip(f"{jar.name} is built for Minecraft {minecraft}.")
        beside = [(other, self.local.get(other.path)) for other in self.enabled]
        beside += [(item.jar, item.build) for item in self.accepted.values()]
        for other, build in beside:
            if jar.mod_id in other.provides:
                return None
            if dependencies._conflict(jar, other) or (file and build and (
                    build.project_id in file.incompatible or file.project_id in build.incompatible)):
                raise _Skip(f"{jar.name} can't run together with {other.name}.")
            for one, needed in ((jar, other), (other, jar)):
                if dependencies._wrong_version(one, needed):
                    raise _Skip(f"{one.name} needs another version of {needed.name}.")
        if len(self.accepted) >= self.limit:
            raise ModError("This mod asks for too many other mods, so it was not installed.")
        self.accepted[jar.path] = _Ready(jar, project, file)
        return file

    def add(self, file: ModFile, by: str = "") -> Optional[ModFile]:
        project = file.project_id
        if project in self.off:
            local = self.off[project]
            for jar in self.disabled:
                if self.local.get(jar.path) == local:
                    return self.include(jar, project, local)
            raise _Skip("This file is not a mod for this loader.")
        jar = self.download(file)
        if any(jar.mod_id in current.provides for current in self.enabled):
            return None
        for other in self.disabled:
            if jar.mod_id in other.provides:
                return self.include(other, project, self.local.get(other.path))
        return self.include(jar, project, file)

    def follow(self, file: Optional[ModFile]) -> None:
        if file:
            try:
                dependencies._requirements(file, self.version, self.loader, self.present, self.add, self.off)
            except dependencies._NoBuild as exc:
                raise _Skip("A required mod has no compatible version yet.") from exc

    def complete(self) -> None:
        """Check requirements that only the jars mention, leaving unrelated old mods alone."""
        hopeless: set[str] = set()
        while missing := [need for need in dependencies._missing(self.involved(), self.enabled)
                          if need.mod_id not in hopeless or self.asks(need.mod_id)]:
            self.check_cancel()
            need, before = missing[0], self.accepted.copy()
            try:
                self.find(need)
            except _Skip:
                self.accepted = before
                if self.asks(need.mod_id):
                    raise
                # An old mod missed this before too. That is no reason to refuse the new one.
                hopeless.add(need.mod_id)

    def asks(self, mod_id: str) -> bool:
        return any(mod_id in item.jar.needs for item in self.accepted.values())

    def involved(self) -> list[Jar]:
        """What goes in, and the mods already there that it leans on."""
        found = [item.jar for item in self.accepted.values()]
        for jar in found:
            found += [other for other in self.enabled if other not in found and other.provides.intersection(jar.needs)]
        return found

    def find(self, need: dependencies.MissingMod) -> None:
        disabled = next((jar for jar in self.disabled if need.mod_id in jar.provides), None)
        if disabled:
            local = self.local.get(disabled.path)
            self.follow(self.include(disabled, local.project_id if local else "", local))
        else:
            for file in dependencies._candidates(need, None, self.version, self.loader):
                jar = self.download(file)
                if need.mod_id in jar.provides:
                    self.follow(self.add(file))
                    break
        if not any(need.mod_id in item.jar.provides for item in self.accepted.values()):
            raise _Skip(f"Requires {need.mod_id}, which has no compatible version yet.")

    def choose(self, mod: BundleMod, file: Optional[ModFile] = None) -> None:
        """Take a mod in, with all it needs, or note why not. ``file`` is the build, when it is known already."""
        if self.present(mod.project_id, ""):
            if not any(item.project == mod.project_id for item in self.accepted.values()):
                self.already.append(mod.title)
            return
        before = self.accepted.copy()
        try:
            file = self.off.get(mod.project_id) or file
            if not file:
                try:
                    file = mods.resolve_version(mod.project_id, self.version, loader=self.loader,
                                                project_type="mod", allow_unstable=True)
                except mods.ModUnavailable:
                    raise
                except ModError as exc:
                    label = loaders.label(self.loader) if self.loader else "this loader"
                    raise _Skip(f"No version for Minecraft {self.version} with {label} yet.") from exc
            self.follow(self.add(file))
            if len(self.accepted) == len(before):
                self.already.append(mod.title)
                return
            self.complete()
        except _Skip as exc:
            self.accepted = before
            self.skipped.append(Skipped(mod.project_id, mod.title, str(exc)))

    def publish(self, titles: dict[str, str], changes: dependencies._Changes) -> BundleReport:
        installed, needed, enabled = [], [], []
        extras = [item.project for item in self.accepted.values() if item.project and item.project not in titles]
        names = mods.project_titles(extras)
        for item in self.accepted.values():
            self.check_cancel()
            path = item.jar.path
            turning_on = path.parent == self.folder
            name = path.name[:-len(dependencies.DISABLED)] if turning_on else path.name
            target = self.folder / name
            if target.exists() or (not turning_on and (self.folder / (name + dependencies.DISABLED)).exists()):
                raise ModError(f"There is already a different file called {name} in Mods. Delete it first, then try again.")
            self.folder.mkdir(exist_ok=True)
            if turning_on:
                changes.rename(path, target)
                enabled.append(item.jar.name)
            else:
                changes.add(path, target)
                if item.project in titles:
                    installed.append(titles[item.project])
                else:
                    needed.append(names.get(item.project, item.jar.name))
        self.check_cancel()
        there = {item.project for item in self.accepted.values()}  # Another choice may have brought one after all.
        return BundleReport(tuple(installed), tuple(needed), tuple(enabled), tuple(self.already),
                            tuple(mod for mod in self.skipped if mod.project_id not in there))


def install_bundle(
    bundle: str, chosen: Sequence[str], game_version: str, instance: Path | str,
    loader: Optional[str] = mods.MOD_LOADER_DEFAULT, on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> BundleReport:
    if cancel_event is not None and cancel_event.is_set():
        raise BundleCancelled("Mod installation cancelled.")
    if not chosen:
        raise ModError("Pick at least one mod to install.")
    selected = [item for item in contents(bundle) if item.project_id in chosen]
    titles = {item.project_id: item.title for item in selected}
    if any(key not in titles for key in chosen):
        raise ModError("Pick mods from this bundle only. Refresh the list and try again.")

    root = mods._prepare_directory(Path(instance).expanduser())
    mods.clear_abandoned(root, mods.CANDIDATE_PREFIX)
    folder = modmanager.mods_directory(root)
    existed = folder.exists()
    changes = dependencies._Changes()
    try:
        with tempfile.TemporaryDirectory(prefix=mods.CANDIDATE_PREFIX, dir=root) as work:
            batch = _Batch(root, Path(work), game_version, loader, on_progress, cancel_event)
            for number, item in enumerate(selected):
                batch.progress(Progress(f"Checking {item.title}", number, len(selected)))
                batch.choose(item)
            return batch.publish(titles, changes)
    except BaseException as exc:
        try:
            changes.undo()
        finally:
            if not existed:
                try:
                    folder.rmdir()
                except OSError:
                    pass
        if isinstance(exc, OSError):
            raise ModError(f"Could not add the mods. {disk.explain(exc)}") from exc
        if isinstance(exc, (InstanceError, modmanager.ModManagerError)):
            raise ModError(str(exc)) from exc
        if isinstance(exc, mrpack.PackError):
            raise ModError("Modrinth sent an invalid file name. Refresh the list and try again.") from exc
        raise
