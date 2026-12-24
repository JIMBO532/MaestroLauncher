"""One-time split of plain Fabric and Fabric · Optimized into separate instances.

Up to launcher 1.3.3 every profile of one Minecraft version ran in
``maestro-instances/<version>``, so the optimization pack installed for
``<version>-optimized`` was loaded by plain Fabric too, and plain Fabric's
Sodium went to the root ``mods`` folder, which nothing reads any more. The
optimized profile now has ``maestro-instances/<version>-optimized`` (see
``core.installer.instance_directory``); this moves existing installs over.

Rules, per Minecraft version:

* A folder already called ``<version>-optimized`` without our marker comes
  from an older naming scheme. It is renamed aside, never reused or deleted.
* If the optimized profile is installed and the shared folder holds the pack,
  the optimized instance gets a copy of that whole mods folder (plus config,
  server list and skip list) -- it is what was played as Optimized.
* Plain Fabric keeps one Sodium and everything not known to be from the
  pack. A jar counts as "from the pack" only when Modrinth identifies it by
  hash as one of the collection's projects (or one on the skip list); anything
  else may have been added by hand and is kept in both. A pack jar leaves the
  plain folder only once a byte-identical copy is in the optimized one, so
  nothing is ever lost. If Modrinth cannot be reached, the plain folder is left
  as it was and the split finishes on a later run.
* Sodium for this version in the root ``mods`` folder is moved into the plain
  instance when that has none.

Safe to interrupt: every step can be repeated, and progress is recorded per
version in ``maestro-instances/maestro-layout.json``. Never needs a GUI.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from core import installer
from core.installer import INSTANCES_DIRNAME, InstallError

STATE_FILENAME = "maestro-layout.json"
LAYOUT = 2

# Where a plain-instance pack jar goes when the optimized instance already has
# a different file by that name. Not read by the game.
LEFTOVER_DIRNAME = "maestro-moved-mods"

# Given the plain instance's non-Sodium jars and the project IDs already known
# to be the pack's, return the jars that are from the pack, or None when that
# cannot be decided right now (Modrinth unreachable).
Classifier = Callable[[Sequence[Path], set[str]], Optional[set[Path]]]

_thread_lock = threading.Lock()


def _instances(directory: Path) -> Path:
    return directory / INSTANCES_DIRNAME


def _load_state(directory: Path) -> dict:
    try:
        payload = json.loads((_instances(directory) / STATE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_state(directory: Path, state: dict) -> None:
    path = _instances(directory) / STATE_FILENAME
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        raise InstallError(f"Could not record the instance layout in {path}: {exc}") from exc


@contextmanager
def _locked(instances: Path) -> Iterator[None]:
    """One migration at a time, across threads and launcher processes."""
    with _thread_lock:
        lock_path = instances / ".migrate.lock"
        try:
            handle = open(lock_path, "a+b")
        except OSError as exc:
            raise InstallError(f"Could not open {lock_path}: {exc}") from exc
        try:
            if os.name == "nt":
                import msvcrt

                deadline = time.monotonic() + 300
                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() > deadline:
                            raise InstallError(
                                "Another MaestroLauncher is still reorganising "
                                f"{instances}. Try again in a moment."
                            )
                        time.sleep(0.2)
            try:
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
        finally:
            handle.close()


def is_complete(directory: Path | str) -> bool:
    """True when this game folder needs no migration work at all."""
    state = _load_state(Path(directory).expanduser())
    return state.get("layout") == LAYOUT and not state.get("pending")


def migrate_version(
    version: str, directory: Path | str, classify: Optional[Classifier] = None
) -> list[str]:
    """Make sure ``version`` uses the split layout. Returns notes, empty if
    there was nothing to do. The first call for a game folder migrates every
    version in it; after that this only reads one small file."""
    game = Path(directory).expanduser()
    state = _load_state(game)
    if state.get("layout") == LAYOUT and version not in (state.get("pending") or []):
        return []
    return migrate_all(game, classify=classify)


def migrate_all(directory: Path | str, classify: Optional[Classifier] = None) -> list[str]:
    """Migrate every version in a game folder that still needs it. Returns notes."""
    game = Path(directory).expanduser()
    instances = _instances(game)
    try:
        instances.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError(f"Could not create {instances}: {exc}") from exc

    notes: list[str] = []
    with _locked(instances):
        state = _load_state(game)
        done, pending = (
            {v for v in listed if isinstance(v, str)} if isinstance(listed := state.get(key), list) else set()
            for key in ("done", "pending")
        )
        if state.get("layout") == LAYOUT:
            todo = sorted(v for v in pending if Path(v).name == v)  # The file can be damaged.
        else:
            todo = [v for v in _candidate_versions(game) if v not in done]

        classifier = classify or _modrinth_classifier()
        for version in todo:
            finished, version_notes = _migrate_one(version, game, classifier)
            notes.extend(version_notes)
            if finished:
                done.add(version)
                pending.discard(version)
            else:
                pending.add(version)
            # Recorded after every version, so an interrupted run picks up
            # where it stopped rather than starting over.
            _save_state(game, {**state, "done": sorted(done), "pending": sorted(pending)})

        _save_state(game, {"layout": LAYOUT, "done": sorted(done), "pending": sorted(pending)})
    return notes


def _modrinth_classifier() -> Classifier:
    """Identify pack jars by asking Modrinth which project each file is."""
    collection: list[set[str]] = []

    def classify(jars: Sequence[Path], known: set[str]) -> Optional[set[Path]]:
        from core import mods

        try:
            if not collection:
                found = mods.fetch_collection(mods.OPTIMIZATION_COLLECTION)
                collection.append(set(found.project_ids))
            projects = mods.identify_files(jars)
        except mods.ModError:
            return None
        pack_ids = collection[0] | known
        return {jar for jar in jars if projects.get(jar) in pack_ids}

    return classify


def _fabric_installed(version: str, game: Path) -> bool:
    try:
        ids = installer.installed_versions(game)
    except Exception:  # noqa: BLE001 -- a malformed profile is not a reason to stop
        return False
    return any(
        vid.startswith("fabric-loader-") and installer.base_game_version(vid, game) == version
        for vid in ids
    )


_SODIUM_TARGET = re.compile(r"\+mc(\d[0-9A-Za-z.\-]*?)\.jar$")


def _sodium_target(jar: Path) -> Optional[str]:
    """The Minecraft version a Sodium jar is for, from its file name."""
    match = _SODIUM_TARGET.search(jar.name)
    return match.group(1) if match else None


def _candidate_versions(game: Path) -> list[str]:
    found: set[str] = set()
    try:
        for version_id in installer.installed_versions(game):
            found.add(installer.base_game_version(version_id, game))
    except Exception:  # noqa: BLE001
        pass
    suffix = f"-{installer.OPTIMIZED_SUFFIX}"
    try:
        for entry in _instances(game).iterdir():
            name = entry.name
            if name.startswith((".", "instance-", "pack-")) or "maestro-moved" in name or not entry.is_dir():
                continue
            found.add(name[: -len(suffix)] if name.endswith(suffix) else name)
    except OSError:
        pass
    for jar in installer.sodium_jars(game / "mods"):
        target = _sodium_target(jar)
        if target:
            found.add(target)
    return sorted(found)


def _jars(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.glob("*.jar") if p.is_file())
    except OSError:
        return []


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _identical(first: Path, second: Path) -> bool:
    try:
        return first.stat().st_size == second.stat().st_size and _sha1(first) == _sha1(second)
    except OSError:
        return False


def _copy_file(source: Path, target: Path) -> None:
    """Copy unless the target exists. Via a temporary name, so an interrupted
    copy never leaves a half-written file under the real one."""
    if os.path.lexists(str(target)):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".maestro-part")
    shutil.copy2(source, partial)
    os.replace(partial, target)


def _copy_tree(source: Path, target: Path) -> None:
    """Copy a folder's files into another, never overwriting."""
    if not source.is_dir():
        return
    for item in source.rglob("*"):
        if item.is_file():
            _copy_file(item, target / item.relative_to(source))


def _unique(path: Path) -> Path:
    candidate, counter = path, 1
    while os.path.lexists(str(candidate)):
        candidate = path.with_name(f"{path.stem}-{counter}{path.suffix}")
        counter += 1
    return candidate


def _real_worlds(instance: Path) -> list[str]:
    saves = instance / "saves"
    if not saves.is_dir() or os.path.isjunction(str(saves)) or saves.is_symlink():
        return []
    try:
        return sorted(entry.name for entry in saves.iterdir() if entry.is_dir())
    except OSError:
        return []


def _migrate_one(version: str, game: Path, classify: Classifier) -> tuple[bool, list[str]]:
    """Returns (finished, notes). Not finished means: try again later."""
    from core import mods  # core.mods imports core.installer; kept lazy like it

    notes: list[str] = []
    instances = _instances(game)
    profile_id = installer.optimized_profile_id(version)
    plain = instances / version
    optimized = instances / profile_id
    plain_mods = plain / "mods"
    if any(map(installer._is_directory_link, (plain, plain_mods))):
        return True, []  # A link the player made. What is behind it isn't only this version's.
    optimized_mods = optimized / "mods"

    try:
        # 1. A same-named folder from an older naming scheme.
        if os.path.lexists(str(optimized)) and installer.read_instance_marker(optimized) is None:
            worlds = _real_worlds(optimized)
            moved = installer._set_aside(optimized)
            note = f"{optimized.name}: an older folder with that name was kept as {moved.name}"
            if worlds:
                note += f" (it holds world(s): {', '.join(worlds)})"
            notes.append(note + ".")

        # 2. Split the pack out of the shared folder.
        profile_json = game / "versions" / profile_id / f"{profile_id}.json"
        jars = _jars(plain_mods)
        split = False
        if profile_json.is_file() and jars:
            sodium = sorted(
                (jar for jar in jars if installer.is_sodium_jar(jar)),
                key=lambda jar: jar.stat().st_mtime,
            )  # oldest first, so sodium[-1] is the newest
            others = [jar for jar in jars if jar not in sodium]
            known = {item.project_id for item in mods.load_skipped(plain)}
            pack = classify(others, known) if others else set()
            if pack is None or pack:
                installer.mark_optimized_instance(optimized, version, "split")
                marker = installer.read_instance_marker(optimized) or {}
                from_split = marker.get("origin") == "split"
                if from_split:
                    for item in sorted(plain_mods.iterdir()):
                        if item.is_file():
                            _copy_file(item, optimized_mods / item.name)
                    _copy_tree(plain / "config", optimized / "config")
                    for name in ("servers.dat", mods.SKIPPED_FILENAME):
                        if (plain / name).is_file():
                            _copy_file(plain / name, optimized / name)
                    # The skip list is written when a pack install finishes,
                    # so its presence means the pack did finish.
                    if mods.skipped_path(plain).is_file() and not installer.optimized_pack_complete(
                        optimized
                    ):
                        installer.record_optimized_pack(optimized, {"migrated_from": plain.name})

            if pack is None:
                notes.append(
                    f"{version}: Fabric · Optimized now has its own folder, but plain "
                    "Fabric still holds the pack until Modrinth can be reached to tell "
                    "its mods apart; this finishes on a later start."
                )
                return False, notes

            if pack:
                keep = sodium[-1] if sodium else None  # newest
                leaving = sorted(pack) + [jar for jar in sodium if jar != keep]
                leftovers: list[str] = []
                for jar in leaving:
                    target = optimized_mods / jar.name
                    if target.is_file() and _identical(jar, target):
                        jar.unlink()  # a byte-identical copy is in the optimized instance
                    elif not os.path.lexists(str(target)) and from_split:
                        optimized_mods.mkdir(parents=True, exist_ok=True)
                        os.replace(jar, target)
                    else:
                        aside = _unique(plain / LEFTOVER_DIRNAME / jar.name)
                        aside.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(jar, aside)
                        leftovers.append(jar.name)
                # The skip list is the pack's; plain Fabric has its own now.
                if mods.skipped_path(plain).is_file():
                    mods.record_skipped(plain, [])
                split = True

                hand = [jar.name for jar in others if jar not in pack]
                note = (
                    f"{version}: Fabric and Fabric · Optimized now use separate folders; "
                    f"the optimization pack is in {optimized.name}"
                )
                if hand:
                    note += (
                        f". Kept in both, as they may be yours: {', '.join(hand)}"
                    )
                if leftovers:
                    note += (
                        f". Moved to {plain.name}/{LEFTOVER_DIRNAME} (differed from "
                        f"Optimized's copy): {', '.join(leftovers)}"
                    )
                notes.append(note + ".")

        # 3. Sodium that an older launcher put in the root mods folder.
        fabric = _fabric_installed(version, game)
        root_sodium = [
            jar for jar in installer.sodium_jars(game / "mods") if _sodium_target(jar) == version
        ]
        if root_sodium and fabric and not installer.sodium_jars(plain_mods):
            jar = root_sodium[-1]
            target = plain_mods / jar.name
            if not os.path.lexists(str(target)):
                plain_mods.mkdir(parents=True, exist_ok=True)
                shutil.move(str(jar), str(target))
                notes.append(
                    f"{version}: moved {jar.name} from the shared mods folder into "
                    f"{plain.name}/mods, where plain Fabric reads it."
                )

        # 4. Plain Fabric left without Sodium: offer it on the next Play.
        if split and fabric and not installer.sodium_jars(plain_mods):
            mods.remember_skipped(
                plain, installer.SODIUM_PROJECT, "Sodium", "not installed for plain Fabric yet"
            )
    except (OSError, mods.ModError) as exc:
        notes.append(f"{version}: could not finish separating instances ({exc}); will retry.")
        return False, notes

    return True, notes
