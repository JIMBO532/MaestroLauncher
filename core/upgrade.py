"""Which mods of an instance have a build for a newer Minecraft, and a copy of the instance with those.

"Ready" is what the author says on Modrinth. The copy goes further: every file
is opened, and one that would keep the game from starting is left out. The
instance itself is only read.
"""

from __future__ import annotations

import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from core import backups, bundles, dependencies, instances, loaders, modmanager, mods, net, settingscopy, transfer, worldfiles
from core.installer import Progress, ProgressCallback
from core.instances import InstanceError, Source
from core.mods import ModError, ModFile

READY, BETA, MISSING, UNKNOWN = "ready", "beta", "missing", "unknown"


@dataclass(frozen=True)
class Row:
    file_name: str
    sha512: str
    name: str
    enabled: bool
    status: str
    file: Optional[ModFile] = None  # the build for the new version
    version: str = ""  # the one installed now


@dataclass(frozen=True)
class Upgraded:
    instance: instances.Instance
    mods: bundles.BundleReport
    worlds: int
    links: tuple[str, ...] = ()  # packs that are links to another folder; those stay behind


def _offered(hashes: Sequence[str], target: str, loader: str, kinds: Sequence[str]) -> dict[str, ModFile]:
    """hash -> the newest build for the target. Checked here too: the server's filters are loose."""
    if not hashes:
        return {}
    answer = mods._api_post("/version_files/update", {
        "hashes": list(hashes), "algorithm": "sha512", "loaders": loaders.modrinth(loader),
        "game_versions": [target], "version_types": list(kinds),
    })
    if not isinstance(answer, dict):
        raise mods.ModUnavailable("Modrinth sent an unexpected answer to an update check.")
    found = {}
    for digest, version in answer.items():
        if (not isinstance(version, dict) or version.get("version_type") not in kinds
                or target not in (version.get("game_versions") or ()) or not loaders.fits(loader, version.get("loaders"))):
            continue
        try:
            file = mods.mod_file(version, "mod", str(version.get("project_id") or ""))
        except ModError:
            continue
        if file.project_id and file.filename.lower().endswith(".jar"):
            found[digest] = file
    return found


def check(source: Source, target: str) -> list[Row]:
    """Every mod of the instance and what there is of it for ``target``. Changes nothing."""
    instances.checked_version(target)
    if transfer.compare(target, source.version) in (0, -1):
        raise InstanceError("Choose a newer Minecraft than the one this instance has.")
    if source.loader not in loaders.NAMES:
        raise InstanceError("This is a Vanilla instance, so there are no mods to check.")
    try:
        supported = loaders.supports(source.loader, target)
    except Exception as exc:  # noqa: BLE001 -- the loader's site is down, or the PC is offline
        raise InstanceError(f"Could not check the mod loader for {target}. {net.explain(exc)}") from exc
    if not supported:
        raise InstanceError(f"{loaders.label(source.loader)} has no version for Minecraft {target} yet.")
    try:
        installed = modmanager.list_mods(source.folder)
        if not installed and not modmanager._scan(source.folder):
            raise InstanceError("There are no mods in this instance yet.")
        if len(installed) != len(modmanager._scan(source.folder)):
            raise InstanceError("Another program is using one of your mods. Close it, then check again.")
        if modmanager.modrinth_unreachable(installed):
            raise InstanceError("Couldn't reach Modrinth to look up your mods. Check your internet connection and try again.")
        known = sorted({mod.sha512 for mod in installed if mod.identified})
        ready = _offered(known, target, source.loader, ("release",))
        beta = _offered([digest for digest in known if digest not in ready], target, source.loader, ("beta", "alpha"))
    except (ModError, modmanager.ModManagerError) as exc:
        raise InstanceError(str(exc)) from exc
    rows = []
    for mod in installed:
        status = (UNKNOWN if not mod.identified else READY if mod.sha512 in ready
                  else BETA if mod.sha512 in beta else MISSING)
        rows.append(Row(mod.file_name, mod.sha512, mod.display_name, mod.enabled, status,
                        ready.get(mod.sha512) or beta.get(mod.sha512), mod.version))
    order = (READY, BETA, MISSING, UNKNOWN)
    return sorted(rows, key=lambda row: (order.index(row.status), row.name.casefold()))


def _bring_mods(
    rows: Sequence[Row], target: str, loader: str, folder: Path,
    on_progress: Optional[ProgressCallback], cancel: Optional[threading.Event],
) -> bundles.BundleReport:
    changes = dependencies._Changes()
    with tempfile.TemporaryDirectory(prefix=mods.CANDIDATE_PREFIX, dir=folder) as work:
        batch = bundles._Batch(folder, Path(work), target, loader, on_progress, cancel)
        batch.limit += len(rows)
        # A mod that asks for one exact build of another goes first, so that build is the one that comes.
        wanted = sorted((row for row in rows if row.enabled),
                        key=lambda row: (not any(exact for _, exact in row.file.requires), row.name.casefold()))
        for number, row in enumerate(wanted):
            batch.progress(Progress(f"Checking {row.name}", number, len(rows)))
            batch.choose(bundles.BundleMod(row.file.project_id, row.file.project_id, row.name, ""), row.file)
        off = []
        for row in rows:
            if row.enabled or batch.present(row.file.project_id, ""):
                continue
            try:
                off.append((row, batch.download(row.file)))
            except bundles._Skip as exc:
                batch.skipped.append(bundles.Skipped(row.file.project_id, row.name, str(exc)))
        report = batch.publish({row.file.project_id: row.name for row in rows}, changes)
        modmanager.mods_directory(folder).mkdir(exist_ok=True)
        taken = {path.name.casefold() for path in modmanager.mods_directory(folder).iterdir()}
        extra = []
        for row, jar in off:
            name = jar.path.name + dependencies.DISABLED
            if jar.path.exists() and not {name.casefold(), jar.path.name.casefold()} & taken:
                changes.add(jar.path, modmanager.mods_directory(folder) / name)
                taken.add(name.casefold())
                extra.append(row.name)
    return bundles.BundleReport(report.installed + tuple(extra), report.needed, report.enabled, report.already, report.skipped)


def _bring_worlds(source: Source, folder: Path, on_progress: Optional[ProgressCallback], cancel: Optional[threading.Event]) -> int:
    taken: set[str] = set()
    for saves in worldfiles.roots(source).values():
        names = backups.world_names(source.game, saves)
        if not names:
            continue
        # Shared worlds and this version's own can have the same name.
        places = {}
        for name in names:
            place, number = name, 2
            while place.casefold() in taken:
                place, number = f"{name} ({number})", number + 1
            taken.add(place.casefold())
            places[name] = place
        files = backups._scan(source.game, saves, names)
        worldfiles._room_for(folder, sum(file.size for file in files))
        moved = []
        for file in files:
            world, slash, rest = file.name.partition("/")
            moved.append(transfer.File(file.path, "saves/" + places[world] + slash + rest, file.size, file.modified))
        transfer.copy(moved, folder, "Copying the worlds…", on_progress, cancel)
        if files != backups._scan(source.game, saves, names):
            raise InstanceError("The world changed while it was copied. Close Minecraft and try again.")
    return len(taken)


def _unpacked(source: Source) -> tuple[list[transfer.File], tuple[str, ...]]:
    """The resource packs and shaders that are folders, also the hidden ones, and the names of linked ones."""
    files, links = [], []
    for group in instances.PACK_TYPES:
        root = source.content(group)
        for folder in (root, root / instances.DISABLED):
            if not folder.is_dir() or transfer.is_link(folder):
                continue
            names = [item.name for item in folder.iterdir() if item.name != instances.DISABLED
                     and (transfer.is_link(item) or item.is_dir())]
            found, linked = transfer.scan(folder, names)
            place = (Path(group) / folder.relative_to(root)).as_posix()
            files += [transfer.File(file.path, f"{place}/{file.name}", file.size, file.modified) for file in found]
            links += linked
    return files, tuple(links)


def make(
    source: Source, rows: Sequence[Row], target: str, name: str, *, betas: bool = False, settings: bool = True,
    with_worlds: bool = False, on_progress: Optional[ProgressCallback] = None, cancel: Optional[threading.Event] = None,
) -> Upgraded:
    """A new instance for ``target`` with the mods that are ready. It appears complete or not at all."""
    if {(row.file_name, row.sha512) for row in rows} != {
            (mod.file_name, mod.sha512) for mod in modmanager.list_mods(source.folder, identify=False)}:
        raise InstanceError("Your mods changed since the check. Check them again.")
    chosen = [row for row in rows if row.file and (row.status == READY or betas and row.status == BETA)]
    if not chosen:
        raise InstanceError("None of these mods is ready for that version yet.")
    outcome: list = [None, 0, ()]

    def fill(folder: Path) -> None:
        outcome[0] = _bring_mods(chosen, target, source.loader, folder, on_progress, cancel)
        if not outcome[0].installed:
            raise InstanceError("None of these mods can run together on that version yet. Try again in a few weeks.")
        packs = [transfer.File(path, relative, path.stat().st_size, 0) for path, relative in source.files()
                 if not relative.startswith("mods/")]
        unpacked, outcome[2] = _unpacked(source)
        packs += unpacked
        worldfiles._room_for(folder, sum(file.size for file in packs))
        transfer.copy(packs, folder, "Copying resource packs and shaders…", on_progress, cancel)
        if settings and (there := settingscopy.available(source)):
            settingscopy.gather(source, there, folder)
        if with_worlds:
            outcome[1] = _bring_worlds(source, folder, on_progress, cancel)
        transfer.stop_if(cancel)

    try:
        item = instances.create(source.game, name, target, source.loader, fill=fill)
    except bundles.BundleCancelled as exc:
        raise transfer.TransferCancelled("Cancelled. Nothing was changed.") from exc
    except (ModError, modmanager.ModManagerError) as exc:
        raise InstanceError(str(exc)) from exc
    return Upgraded(item, outcome[0], outcome[1], outcome[2])
