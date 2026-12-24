"""Repair a version's game files, Java and mods without touching anything personal.

Game files are repaired by running the normal install again through
``minecraft_launcher_lib``: it re-hashes the client jar, libraries, natives,
asset objects and the Java runtime against Mojang's published SHA-1s and
re-downloads only what does not match. Nothing here parses a manifest or
fetches a game file itself. To say how much was checked and fixed, the
``versions/``, ``libraries/``, ``assets/`` and ``runtime/`` folders are
snapshotted (path -> size, modification time) before and after.

Mods are repaired only when a jar no longer opens as a zip and Modrinth can say
exactly which file it was -- either from the index this module keeps of healthy
Modrinth mods (``maestro-mod-index.json`` in the instance), or from a Modrinth
version carrying the very same file name. The replacement is downloaded to a
temporary file, its SHA-1 checked, and only then moved into place. Unknown or
hand-made mods are never touched, and neither are configs, worlds,
``options.txt``, screenshots, resource packs or shader packs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import minecraft_launcher_lib as mll
import requests

from core import disk, installer, loaders, mods, net, preflight
from core.installer import InstallError, Progress, ProgressCallback

SNAPSHOT_FOLDERS = ("versions", "libraries", "assets", "runtime")
MOD_INDEX_NAME = "maestro-mod-index.json"
_SEARCH_CANDIDATES = 5
# Words in jar names that describe the loader, not the mod ("lithium-fabric-...").
_LOADER_WORDS = frozenset({"fabric", "forge", "neoforge", "quilt", "mc", "mod", "fabricmc"})


class RepairError(RuntimeError):
    """Repair could not finish. The message is plain English for the user."""


class RepairCancelled(RepairError):
    """The user pressed Cancel. Files already fixed stay fixed."""


@dataclass
class RepairSummary:
    checked_files: int = 0
    repaired_files: int = 0
    mods_checked: int = 0
    mods_repaired: list[str] = field(default_factory=list)
    mods_unrepairable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    profile_id: Optional[str] = None

    @property
    def ready(self) -> bool:
        return not self.mods_unrepairable

    @property
    def text(self) -> str:
        checked = self.checked_files + self.mods_checked
        repaired = self.repaired_files + len(self.mods_repaired)
        head = f"Checked {checked:,} files, repaired {repaired:,}."
        if self.ready:
            return f"{head} Ready to play."
        names = ", ".join(self.mods_unrepairable)
        return (
            f"{head} {len(self.mods_unrepairable)} mod(s) are damaged and could not be "
            f"downloaded again: {names}. Delete them from the mods folder or download "
            "them again from where you got them, then press Play."
        )

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "ready": self.ready,
            "checkedFiles": self.checked_files,
            "repairedFiles": self.repaired_files,
            "modsChecked": self.mods_checked,
            "modsRepaired": list(self.mods_repaired),
            "modsUnrepairable": list(self.mods_unrepairable),
            "notes": list(self.notes),
            "profileId": self.profile_id,
        }


# ------------------------------------------------------------------ helpers


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RepairCancelled("Repair was cancelled. Anything already fixed stays fixed.")


def _emit(on_progress: Optional[ProgressCallback], status: str, current: int = 0, total: int = 0) -> None:
    if on_progress is not None:
        on_progress(Progress(status, current, total))


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Version JSONs are rewritten by the installers on every run, usually with the
# same content, so they are compared by hash rather than by timestamp.
def _hash_tracked(relative: str) -> bool:
    lowered = relative.replace("\\", "/").lower()
    return lowered.startswith("versions/") and lowered.endswith(".json")


# mll's runtime bookkeeping (a file list written in thread-completion order, and
# a version stamp) changes on every run without anything having been repaired.
def _bookkeeping(relative: str) -> bool:
    lowered = relative.replace("\\", "/").lower()
    if not lowered.startswith("runtime/"):
        return False
    parts = lowered.split("/")
    return len(parts) == 4 and (parts[3].endswith(".sha1") or parts[3] == ".version")


Snapshot = dict[str, tuple[int, int, Optional[str]]]


def snapshot_files(game_directory: Path | str, hash_also: frozenset[str] = frozenset()) -> Snapshot:
    """relative path -> (size, mtime_ns, sha1 or None).

    The SHA-1 is taken for version JSONs and for the relative paths in
    ``hash_also`` -- files an installer re-downloads unconditionally (Fabric's
    libraries), which would otherwise all look repaired.
    """
    root = Path(game_directory)
    hash_also = frozenset(os.path.normcase(p) for p in hash_also)
    files: Snapshot = {}
    for folder in SNAPSHOT_FOLDERS:
        base = root / folder
        if not base.is_dir():
            continue
        for current, _dirs, names in os.walk(base):
            for name in names:
                full = Path(current) / name
                relative = str(full.relative_to(root))
                if _bookkeeping(relative):
                    continue
                try:
                    stat = full.stat()
                except OSError:
                    continue
                digest = None
                if _hash_tracked(relative) or os.path.normcase(relative) in hash_also:
                    try:
                        digest = _sha1(full)
                    except OSError:
                        digest = None
                files[relative] = (stat.st_size, stat.st_mtime_ns, digest)
    return files


def changed_files(before: Snapshot, after: Snapshot) -> list[str]:
    """Files that are new or whose content changed between two snapshots."""
    changed: list[str] = []
    for relative, (size, mtime, digest) in after.items():
        old = before.get(relative)
        if old is None:
            changed.append(relative)
            continue
        if (size, mtime) == old[:2]:
            continue
        if digest is not None and old[2] is not None and digest == old[2]:
            continue  # rewritten with identical content
        changed.append(relative)
    return sorted(changed)


class _MllCallback:
    """mll's three-callback dict, counting what it verifies and honouring Cancel."""

    def __init__(
        self,
        on_progress: Optional[ProgressCallback],
        cancel_event: Optional[threading.Event],
        label: str,
    ) -> None:
        self._on_progress = on_progress
        self._cancel = cancel_event
        self._label = label
        self._lock = threading.Lock()
        self.total = 0
        self.current = 0
        self.checked = 0

    def set_status(self, text: str) -> None:
        _check_cancel(self._cancel)

    def set_max(self, value: int) -> None:
        _check_cancel(self._cancel)
        with self._lock:
            # mll passes len(list) - 1.
            self.total = max(value, 0) + 1
            self.checked += self.total
            self.current = 0

    def set_progress(self, value: int) -> None:
        _check_cancel(self._cancel)
        with self._lock:
            self.current = value
            current, total = self.current, self.total
        _emit(self._on_progress, self._label, current, total)

    def as_dict(self) -> dict:
        return {
            "setStatus": self.set_status,
            "setProgress": self.set_progress,
            "setMax": self.set_max,
        }


def _network_words(exc: BaseException) -> str:
    return (
        net.explain(exc)
        if isinstance(exc, (*net.NETWORK_ERRORS, OSError))
        else "Click Repair again; if it keeps failing, send the log bundle to whoever "
        "set up the launcher."
    )


def _verify_vanilla(
    minecraft_version: str,
    game: Path,
    on_progress: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
) -> int:
    """Re-run mll's vanilla install (jar, libraries, natives, assets, Java).
    Returns how many files mll checked."""
    callback = _MllCallback(
        on_progress, cancel_event, f"Checking Minecraft {minecraft_version} files..."
    )
    _emit(on_progress, callback._label)
    try:
        installer.fetch_minecraft(minecraft_version, game, callback.as_dict())
    except RepairCancelled:
        raise
    except mll.exceptions.VersionNotFound as exc:
        raise RepairError(
            f"Minecraft {minecraft_version} could not be found on Mojang's servers, so it "
            "cannot be repaired. Pick another version and press Play."
        ) from exc
    except mll.exceptions.InvalidChecksum as exc:
        raise RepairError(
            "A file downloaded during the repair arrived damaged. This is usually a "
            "flaky connection; click Repair again."
        ) from exc
    except net.NETWORK_ERRORS as exc:
        raise RepairError(
            f"The repair could not download Minecraft {minecraft_version}'s files "
            f"({exc.__class__.__name__}). {_network_words(exc)}"
        ) from exc
    except OSError as exc:
        raise RepairError(f"The repair could not save Minecraft {minecraft_version}'s files. {disk.explain(exc)}") from exc
    except Exception as exc:  # noqa: BLE001 -- the GUI must never see an mll traceback
        raise RepairError(
            f"The repair of Minecraft {minecraft_version} stopped unexpectedly ({exc}). "
            f"{_network_words(exc)}"
        ) from exc
    # The version JSON and client jar are checked too, outside mll's counters.
    return callback.checked + 2


def _repair_loader(
    minecraft_version: str,
    variant: str,
    profile_id: Optional[str],
    game: Path,
    on_progress: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
    loader_version: Optional[str] = None,
) -> tuple[str, int]:
    """Re-run the mod loader's install (and rewrite the Optimized profile). Returns
    (profile ID, files checked)."""
    loader = loader_version or (preflight.loader_version(profile_id, game) if profile_id else None)
    kind = "fabric" if variant == "optimized" else variant
    name = loaders.label(kind)

    def report(progress: Progress) -> None:
        _check_cancel(cancel_event)
        _emit(on_progress, f"Checking {name}...", progress.current, progress.total)

    _emit(on_progress, f"Checking {name}...")
    try:
        if variant == "optimized":
            new_id = installer.install_optimized_profile(
                minecraft_version, game, loader_version=loader, on_progress=report
            )
        else:
            new_id = installer.install_loader(
                kind, minecraft_version, game, loader_version=loader, on_progress=report
            )
    except RepairCancelled:
        raise
    except InstallError as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise RepairCancelled(
                "Repair was cancelled. Anything already fixed stays fixed."
            ) from exc
        raise RepairError(f"{name} could not be repaired: {exc}") from exc

    fabric_id = new_id
    data, _ = preflight._read_json(game / "versions" / new_id / f"{new_id}.json")
    if data and isinstance(data.get("jar"), str):
        fabric_id = data["jar"]
    fabric_data, _ = preflight._read_json(game / "versions" / fabric_id / f"{fabric_id}.json")
    checked = len((fabric_data or {}).get("libraries") or []) + 2
    return new_id, checked


def _loader_library_paths(variant: str, profile_id: Optional[str], game: Path) -> frozenset[str]:
    """libraries/ paths (relative to the game folder) a mod loader's profile lists."""
    if variant == "vanilla" or not profile_id:
        return frozenset()
    data, _ = preflight._read_json(game / "versions" / profile_id / f"{profile_id}.json")
    if data and isinstance(data.get("jar"), str) and data["jar"] != profile_id:
        jar_data, _ = preflight._read_json(game / "versions" / data["jar"] / f"{data['jar']}.json")
        data = jar_data or data
    found = {str(Path("libraries") / path) for path in preflight._library_paths(data or {})}
    # A loader's own libraries live under these groups; hashing them too keeps
    # the count right when the profile JSON itself was the damaged file, or when
    # the installer (Forge, NeoForge) builds the same jars again.
    for group in (Path("libraries") / part for part in (
            "net/fabricmc", "org/quiltmc", "org/ow2/asm", "net/minecraftforge", "net/neoforged", "net/minecraft")):
        for current, _dirs, names in os.walk(game / group):
            for name in names:
                found.add(str((Path(current) / name).relative_to(game)))
    return frozenset(found)


# --------------------------------------------------------------------- mods


@dataclass
class ModRepairResult:
    checked: int = 0
    repaired: list[str] = field(default_factory=list)
    unrepairable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _real_name(path: Path) -> str:
    """The jar's name as Modrinth knows it (".disabled" dropped)."""
    name = path.name
    return name[: -len(".disabled")] if name.endswith(".disabled") else name


def jar_is_damaged(path: Path) -> bool:
    """True when a mod file does not open as a zip (or its contents fail CRC).

    False for one that can't be read right now: in use is not damaged.
    """
    try:
        with path.open("rb") as handle, zipfile.ZipFile(handle) as archive:
            return archive.testzip() is not None
    except (PermissionError, FileNotFoundError):
        return False
    except (zipfile.BadZipFile, zlib.error, OSError, ValueError, EOFError, RuntimeError):
        return True


def _load_index(instance: Path) -> dict:
    try:
        data = json.loads((instance / MOD_INDEX_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return {}  # rebuilt below from what Modrinth says about healthy jars
    return data if isinstance(data, dict) else {}


def _save_index(instance: Path, index: dict) -> None:
    target = instance / MOD_INDEX_NAME
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(index, indent=2, sort_keys=True), encoding="utf-8")
    disk.replace(temp, target)


def forget(instance: Path | str, name: str) -> None:
    """A mod changed under the same file name: what is on record would bring the old one back."""
    index = _load_index(Path(instance))
    if index.pop(name.removesuffix(".disabled"), None) is not None:
        try:
            _save_index(Path(instance), index)
        except OSError:
            pass


def _primary_file(version: dict, filename: Optional[str] = None) -> Optional[dict]:
    files = [f for f in version.get("files") or [] if isinstance(f, dict)]
    if filename is not None:
        return next((f for f in files if f.get("filename") == filename), None)
    return next((f for f in files if f.get("primary")), files[0] if files else None)


def _lookup_by_name(filename: str, minecraft_version: str, loader: str = "fabric") -> Optional[dict]:
    """A Modrinth file with exactly this name for this game version, or None.

    Used for a damaged jar Modrinth cannot recognise by hash (its bytes are
    gone). Only an exact file-name match counts, and the download is still
    checked against Modrinth's SHA-1 before it replaces anything.
    """
    stem = re.split(r"[-_+ ]v?\d", filename[: -len(".jar")] if filename.endswith(".jar") else filename)[0]
    words = [w for w in re.split(r"[-_ .]+", stem) if w and w.lower() not in _LOADER_WORDS]
    queries = list(dict.fromkeys(q for q in (" ".join(words), words[0] if words else "") if q))
    seen: set[str] = set()
    for query in queries:
        hits = mods.search_projects(
            query, game_version=minecraft_version, loader=loader, limit=_SEARCH_CANDIDATES
        )
        for hit in hits:
            if hit.project_id in seen:
                continue
            seen.add(hit.project_id)
            payload = mods._api_get(
                f"/project/{hit.project_id}/version",
                {"game_versions": json.dumps([minecraft_version])},
            )
            for version in payload if isinstance(payload, list) else []:
                found = _primary_file(version, filename)
                if found and found.get("url") and (found.get("hashes") or {}).get("sha1"):
                    return {
                        "url": found["url"],
                        "sha1": found["hashes"]["sha1"],
                        "project_id": version.get("project_id", hit.project_id),
                        "version_id": version.get("id", ""),
                        "size": found.get("size", 0),
                    }
    return None


def _download_atomic(url: str, destination: Path, sha1: str) -> None:
    """Download beside the destination, verify SHA-1, then swap it in."""
    temp = destination.with_name(destination.name + ".maestro-repair.part")
    digest = hashlib.sha1()
    try:
        with mods._get_session().get(url, stream=True, timeout=mods.TIMEOUT) as response:
            if not response.ok:
                raise RepairError(
                    f"Modrinth refused the download of {destination.name} "
                    f"(HTTP {response.status_code}). Try Repair again later."
                )
            page = net.is_web_page(response)
            with temp.open("wb") as handle:
                for chunk in response.iter_content(mods.CHUNK_SIZE):
                    if chunk:
                        handle.write(chunk)
                        digest.update(chunk)
        if digest.hexdigest() != sha1.lower():
            if page:
                raise RepairError(f"Could not download {destination.name}. {net.explain(net.WebPage())}")
            raise RepairError(
                f"The new copy of {destination.name} arrived damaged. Click Repair again."
            )
        disk.replace(temp, destination)
    except requests.RequestException as exc:
        raise RepairError(
            f"Could not download {destination.name} from Modrinth. {net.explain(exc)}"
        ) from exc
    except OSError as exc:
        raise RepairError(
            f"Could not replace {destination.name} ({exc.strerror or exc}). Close "
            "Minecraft if it is running and click Repair again."
        ) from exc
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def repair_mods(
    instance_directory: Path | str,
    minecraft_version: str,
    on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    loader: str = "fabric",
) -> ModRepairResult:
    """Check every jar in ``<instance>/mods`` and re-download damaged Modrinth ones.

    Healthy jars Modrinth recognises (POST /v2/version_files by SHA-1) are
    recorded in the instance's mod index so a later repair knows exactly where
    to fetch them from. Never raises for a Modrinth outage: what could not be
    fixed is reported in the result instead.
    """
    instance = Path(instance_directory).expanduser()
    folder = instance / "mods"
    result = ModRepairResult()
    try:
        jars = sorted(
            p for p in folder.iterdir() if p.is_file() and (p.name.endswith(".jar") or p.name.endswith(".jar.disabled"))
        )
    except FileNotFoundError:
        return result
    except OSError as exc:
        result.notes.append(f"The mods folder could not be read. {disk.explain(exc)}")
        return result

    result.checked = len(jars)
    damaged: list[Path] = []
    healthy: dict[str, Path] = {}
    for position, jar in enumerate(jars, 1):
        _check_cancel(cancel_event)
        _emit(on_progress, "Checking mods...", position, len(jars))
        if jar_is_damaged(jar):
            damaged.append(jar)
            continue
        try:
            healthy[_sha1(jar)] = jar
        except OSError as exc:
            result.notes.append(f"{jar.name} could not be read. {disk.explain(exc)}")

    index = _load_index(instance)
    if healthy:
        _check_cancel(cancel_event)
        try:
            payload = mods._api_post(
                "/version_files", {"hashes": list(healthy), "algorithm": "sha1"}
            )
        except mods.ModError as exc:
            payload = None
            result.notes.append(
                f"Modrinth could not be asked about the mods ({exc}); they were checked "
                "on this PC only."
            )
        if isinstance(payload, dict):
            for digest, version in payload.items():
                jar = healthy.get(str(digest))
                if jar is None or not isinstance(version, dict):
                    continue
                file_info = next(
                    (
                        f
                        for f in version.get("files") or []
                        if isinstance(f, dict) and (f.get("hashes") or {}).get("sha1") == digest
                    ),
                    None,
                )
                if file_info and file_info.get("url"):
                    index[_real_name(jar)] = {
                        "url": file_info["url"],
                        "sha1": digest,
                        "project_id": version.get("project_id", ""),
                        "version_id": version.get("id", ""),
                        "size": file_info.get("size", 0),
                    }
            try:
                _save_index(instance, index)
            except OSError as exc:
                result.notes.append(
                    f"The list of known mods could not be saved. {disk.explain(exc)}"
                )

    for position, jar in enumerate(damaged, 1):
        _check_cancel(cancel_event)
        _emit(on_progress, f"Repairing {jar.name}...", position, len(damaged))
        name = _real_name(jar)
        source = index.get(name) if isinstance(index.get(name), dict) else None
        try:
            if source is None:
                source = _lookup_by_name(name, minecraft_version, loader)
            if source is None:
                result.unrepairable.append(jar.name)
                result.notes.append(
                    f"{jar.name} is damaged and is not a Modrinth download, so it was left "
                    "as it is."
                )
                continue
            _download_atomic(str(source["url"]), jar, str(source["sha1"]))
        except mods.ModError as exc:
            result.unrepairable.append(jar.name)
            result.notes.append(f"{jar.name} could not be looked up on Modrinth ({exc}).")
            continue
        except RepairError as exc:
            result.unrepairable.append(jar.name)
            result.notes.append(str(exc))
            continue
        result.repaired.append(jar.name)
        index[name] = source
    if damaged and result.repaired:
        try:
            _save_index(instance, index)
        except OSError as exc:
            result.notes.append(
                f"The list of known mods could not be saved. {disk.explain(exc)}"
            )
    return result


# --------------------------------------------------------------------- main


def repair_instance(
    game_directory: Path | str,
    version_id: str,
    variant: str,
    instance_directory: Path | str,
    on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    loader_version: Optional[str] = None,
    base_version: Optional[str] = None,
) -> RepairSummary:
    """Repair one version + variant. Safe on a healthy install (it only checks).

    ``version_id`` is the Minecraft version ("1.21.1") or an installed profile
    ID; ``variant`` is "vanilla", "optimized" or a name in ``loaders.NAMES``. Raises
    ``RepairCancelled`` when ``cancel_event`` is set, ``RepairError`` (plain
    English) for anything else that stops it.
    """
    game = Path(game_directory).expanduser()
    instance = Path(instance_directory).expanduser()
    minecraft_version = base_version or installer.base_game_version(version_id, game)
    if minecraft_version == version_id:
        profile_id = preflight.find_profile_id(minecraft_version, variant, game)
    else:
        profile_id = version_id
    summary = RepairSummary(profile_id=profile_id)

    try:
        game.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RepairError(
            f"The game folder {game} cannot be opened ({exc.strerror or exc}). Check the "
            "drive is connected and pick the game folder again in Settings."
        ) from exc

    _check_cancel(cancel_event)
    _emit(on_progress, "Looking at what is installed...")
    before = snapshot_files(game, _loader_library_paths(variant, profile_id, game))
    # Forge builds the same jars again with new dates in them. That is not a repair if they were fine.
    fine = {name for name in before if variant in ("forge", "neoforge")
            and re.match(r"libraries.(net.minecraft|net.minecraftforge|net.neoforged|de.oceanlabs)\b", name)
            and not (name.endswith(".jar") and preflight._zip_problem(game / name))}

    summary.checked_files += _verify_vanilla(minecraft_version, game, on_progress, cancel_event)
    _check_cancel(cancel_event)

    if variant != "vanilla":
        profile_id, checked = _repair_loader(
            minecraft_version, variant, profile_id, game, on_progress, cancel_event,
            **({"loader_version": loader_version} if loader_version else {}),
        )
        summary.profile_id = profile_id
        summary.checked_files += checked
        _check_cancel(cancel_event)
    else:
        summary.profile_id = minecraft_version

    after = snapshot_files(game, _loader_library_paths(variant, summary.profile_id, game))
    summary.repaired_files = len(set(changed_files(before, after)) - fine)

    leftover = preflight.integrity_problems(summary.profile_id, game)
    if leftover:
        raise RepairError(
            "Some game files still could not be downloaded ("
            + "; ".join(leftover)
            + "). Check the internet connection and click Repair again."
        )

    if variant != "vanilla":
        mod_result = repair_mods(instance, minecraft_version, on_progress, cancel_event,
                                 "fabric" if variant == "optimized" else variant)
        summary.mods_checked = mod_result.checked
        summary.mods_repaired = mod_result.repaired
        summary.mods_unrepairable = mod_result.unrepairable
        summary.notes.extend(mod_result.notes)

    _emit(on_progress, summary.text, 1, 1)
    return summary

