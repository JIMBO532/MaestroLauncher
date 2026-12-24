"""Game file installation for MaestroLauncher.

Owns everything to do with getting Minecraft onto disk: vanilla versions and the
Fabric loader. Knows nothing about accounts, mods, or the GUI -- keep it that way
so it stays testable without a login.
"""

from __future__ import annotations

import json
import logging
import re
import os
import shutil
import time
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import minecraft_launcher_lib as mll

from core import disk, loaders, net, winpath
from core.winpath import JavaPathError, is_java_encodable, java_safe_path, java_temp_directory

LOG = logging.getLogger("maestro.installer")
RETRY_AFTER_S = 2.0
DAMAGED_ATTEMPTS = 3


@dataclass(frozen=True)
class Progress:
    """A single progress tick reported during an install."""

    status: str
    current: int
    total: int
    unit: str = "steps"

    def to_dict(self) -> dict:
        return {"status": self.status, "percent": self.percent, "current": self.current,
                "total": self.total, "unit": self.unit}

    @property
    def fraction(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(self.current / self.total, 1.0)

    @property
    def percent(self) -> int:
        return int(self.fraction * 100)


ProgressCallback = Callable[[Progress], None]


class InstallError(RuntimeError):
    """Anything that stopped an install from finishing."""


def _build_callback(on_progress: ProgressCallback) -> dict:
    """Adapt our single-callback API to the library's three-callback dict."""
    state = {"status": "", "current": 0, "total": 0}

    def emit() -> None:
        on_progress(Progress(state["status"], state["current"], state["total"]))

    def set_status(text: str) -> None:
        state["status"] = text
        state["current"] = 0
        emit()

    def set_progress(value: int) -> None:
        state["current"] = value
        emit()

    def set_max(value: int) -> None:
        state["total"] = value

    return {"setStatus": set_status, "setProgress": set_progress, "setMax": set_max}


def _prepare_directory(directory: Path | str) -> Path:
    path = Path(directory).expanduser().resolve()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError(f"Cannot create game directory {path}. {disk.explain(exc)}") from exc
    return path


def default_directory() -> Path:
    """The standard .minecraft location for this OS."""
    return Path(mll.utils.get_minecraft_directory())


def _runtime_executable(runtime_name: str, directory: Path) -> Optional[str]:
    """The java binary for one of Mojang's runtimes, if it is really on disk."""
    try:
        executable = mll.runtime.get_executable_path(runtime_name, str(directory))
    except Exception:
        return None
    if executable and Path(executable).is_file():
        return executable
    return None


def _install_version_runtime(
    version_id: str,
    directory: Path,
    on_progress: Optional[ProgressCallback] = None,
) -> Optional[str]:
    """Download Mojang's runtime for ``version_id`` into ``<directory>/runtime``.

    Returns its java binary, or None when the version declares no runtime.
    """
    try:
        information = mll.runtime.get_version_runtime_information(version_id, str(directory))
    except Exception:
        return None
    if not information:
        return None
    callback = _build_callback(on_progress) if on_progress else None
    try:
        mll.runtime.install_jvm_runtime(information["name"], str(directory), callback=callback)
    except net.NETWORK_ERRORS as exc:
        raise InstallError(
            f"Could not download Java for Minecraft {version_id}. {net.explain(exc)}"
        ) from exc
    except Exception as exc:
        raise InstallError(
            f"Could not download the Java runtime ({information['name']}) for "
            f"Minecraft {version_id}: {exc}"
        ) from exc
    return _runtime_executable(information["name"], directory)


# What Mojang's runtimes are, for when their own note is missing.
_RUNTIME_JAVA = {"jre-legacy": 8, "java-runtime-alpha": 16, "java-runtime-beta": 17, "java-runtime-gamma": 17,
                 "java-runtime-gamma-snapshot": 17, "java-runtime-delta": 21, "java-runtime-epsilon": 25}


def _java_fits(executable: str, needed: Optional[int]) -> bool:
    """Whether this Java can run a game that needs ``needed``. A Java that doesn't say what it is gets a chance."""
    home = Path(executable).parent.parent
    try:
        found = re.search(r'^JAVA_VERSION="(?:1\.)?(\d+)', (home / "release").read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    except OSError:
        found = None
    major = int(found[1]) if found else _RUNTIME_JAVA.get(home.name)
    if major is None or not needed:
        return True
    return major == 8 if needed == 8 else major >= needed  # Old mod loaders only start on Java 8.


def find_java_executable(
    directory: Path | str,
    version_id: Optional[str] = None,
) -> Optional[str]:
    """Find a Java runtime to use for this game directory.

    Looked for in this order:

    1. The runtime Mojang ships for ``version_id``, which ``install_version()``
       has already downloaded into ``<directory>/runtime/``.
    2. Any other runtime installed in that directory.
    3. ``java`` or ``javaw`` on PATH.
    4. ``JAVA_HOME``.

    A Java known to be wrong for ``version_id`` is passed over, so that the right
    one is downloaded instead.

    Returns None when there is no Java anywhere, leaving the caller to raise the
    error that suits it. Preferring the bundled runtime matters: a machine can
    have a perfectly good JRE inside the game directory and nothing on PATH.
    """
    path = Path(directory).expanduser()
    needed = None

    if version_id:
        try:
            information = mll.runtime.get_version_runtime_information(version_id, str(path))
        except Exception:
            information = None
        if information:
            executable = _runtime_executable(information["name"], path)
            if executable:
                return executable
            needed = information.get("javaMajorVersion")

    try:
        installed = mll.runtime.get_installed_jvm_runtimes(str(path))
    except Exception:
        installed = []
    # There is no meaningful ordering between Mojang's runtime names.
    for name in installed:
        executable = _runtime_executable(name, path)
        if executable and _java_fits(executable, needed):
            return executable

    for candidate in ("java", "javaw"):
        found = shutil.which(candidate)
        if found and _java_fits(found, needed):
            return found

    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        for name in ("java.exe", "java", "javaw.exe", "javaw"):
            candidate_path = Path(java_home) / "bin" / name
            if candidate_path.is_file() and _java_fits(str(candidate_path), needed):
                return str(candidate_path)

    return None


def list_releases() -> list[str]:
    """Every released (non-snapshot) version, newest first."""
    try:
        return [v["id"] for v in mll.utils.get_version_list() if v["type"] == "release"]
    except Exception as exc:  # network, malformed manifest
        raise InstallError(f"Could not fetch the version list. {net.explain(exc)}") from exc


_SNAPSHOT_NAME = re.compile(r"\d\dw\d\d[a-z].*|.+-(snapshot|pre|rc)-?\d+", re.IGNORECASE)


def is_snapshot(version: str) -> bool:
    """Whether a version is one of Mojang's test versions, by its name. Works offline."""
    return bool(_SNAPSHOT_NAME.fullmatch(version))


def list_with_snapshots() -> list[str]:
    """Releases and snapshots together, newest first. The oldest snapshots, with
    spaces in their names, are left out: nothing else in the launcher takes those."""
    try:
        return [v["id"] for v in mll.utils.get_version_list()
                if v["type"] == "release" or (v["type"] == "snapshot" and is_snapshot(v["id"]))]
    except Exception as exc:  # network, malformed manifest
        raise InstallError(f"Could not fetch the version list. {net.explain(exc)}") from exc


def latest_release() -> str:
    try:
        return mll.utils.get_latest_version()["release"]
    except Exception as exc:
        raise InstallError(f"Could not fetch the latest version. {net.explain(exc)}") from exc


def is_installed(version_id: str, directory: Path | str) -> bool:
    """True if this version is really present in this directory.

    Deliberately not ``mll.utils.is_version_valid``, which answers a different
    question: it is True for any version Mojang offers for download, installed
    here or not, so it can never tell you whether a launch would work.
    """
    return version_id in installed_versions(directory)


def installed_versions(directory: Path | str) -> list[str]:
    path = Path(directory).expanduser()
    if not path.exists():
        return []
    try:
        return [v["id"] for v in mll.utils.get_installed_versions(str(path))]
    except (OSError, ValueError, KeyError, TypeError):
        # mll reads every versions/<id>/<id>.json and gives up on the first
        # one it cannot parse -- a download cut short is enough -- which
        # took the whole version list (and Play) down with it. Same listing,
        # skipping what cannot be read; the broken one is reinstalled when
        # it is next played.
        return _readable_versions(path)


def _readable_versions(path: Path) -> list[str]:
    """installed_versions() without the versions whose JSON cannot be read."""
    found: list[str] = []
    try:
        entries = sorted(os.listdir(path / "versions"))
    except OSError:
        return []
    for name in entries:
        try:
            data = json.loads((path / "versions" / name / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("id"), str):
            found.append(data["id"])
    return found


def version_files_complete(version_id: str, directory: Path | str) -> bool:
    """False when a version's install visibly did not finish.

    mll writes ``versions/<id>/<id>.json`` first and the client jar last but
    one, so an install cut short (offline, closed mid-download) leaves a
    version that is "installed" by :func:`is_installed` but cannot start.
    The jar being there at the size Mojang published is a cheap sign the
    rest was done; re-running :func:`install_version` repairs it either way.
    A profile with no client download of its own (Fabric's, which inherits)
    has nothing to check here -- check the version it inherits from.
    """
    folder = Path(directory).expanduser() / "versions" / version_id
    if loaders.of_profile(version_id) in ("forge", "neoforge"):
        # Its version file is written first and its programs run after that. The jar comes last.
        return (folder / f"{version_id}.json").is_file() and (folder / f"{version_id}.jar").is_file()
    try:
        data = json.loads((folder / f"{version_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    downloads = data.get("downloads") if isinstance(data, dict) else None
    client = downloads.get("client") if isinstance(downloads, dict) else None
    if not isinstance(client, dict):
        return True
    try:
        actual = (folder / f"{version_id}.jar").stat().st_size
    except OSError:
        return False
    expected = client.get("size")
    return not (isinstance(expected, int) and expected > 0 and actual != expected)


def base_game_version(version_id: str, directory: Path | str) -> str:
    """The Minecraft version a profile is built on -- "1.21.1" for a Fabric profile.

    A modded profile is a thin JSON that inherits from a vanilla version, and its
    ID is whatever the loader's installer chose to call it. Modrinth only knows
    the vanilla number, so anything asking Modrinth "which game version is this?"
    has to resolve the profile first.

    The answer is read out of the profile's own ``inheritsFrom`` rather than
    parsed out of its ID, because the ID is the loader's to name and not ours to
    pattern-match. A vanilla version inherits from nothing and is its own answer,
    as is a profile we cannot read.
    """
    path = Path(directory).expanduser() / "versions" / version_id / f"{version_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return version_id

    inherits = payload.get("inheritsFrom") if isinstance(payload, dict) else None
    return str(inherits) if inherits else version_id


def fetch_minecraft(version_id: str, path: Path | str, callback: Optional[dict] = None) -> None:
    """The library's install, tried again when a file arrives damaged.

    It stops at the first such file. Whatever is already right is not fetched again.
    """
    version_file = Path(path) / "versions" / version_id / f"{version_id}.json"
    try:
        readable = isinstance(json.loads(version_file.read_text(encoding="utf-8")), dict)
    except ValueError:
        readable = False
    except OSError:
        readable = True  # Missing or in use: the library deals with that.
    if not readable:
        # The library never fetches one again that is there, so nothing would ever repair it.
        os.replace(version_file, version_file.with_name(version_file.name + ".damaged"))
    for left in reversed(range(DAMAGED_ATTEMPTS)):
        try:
            mll.install.install_minecraft_version(version_id, str(path), callback=callback)
            return
        except mll.exceptions.InvalidChecksum as exc:
            size = os.path.getsize(exc.path) if os.path.isfile(exc.path) else 0
            LOG.warning("%s arrived damaged (%d bytes, SHA-1 %s instead of %s), tries left: %d",
                        exc.url, size, exc.actual_checksum, exc.expected_checksum, left)
            if not left:
                raise
            time.sleep(RETRY_AFTER_S)


def install_version(
    version_id: str,
    directory: Path | str,
    on_progress: Optional[ProgressCallback] = None,
) -> Path:
    """Download and install a vanilla version. Safe to call if already installed.

    Returns the resolved game directory.
    """
    path = _prepare_directory(directory)
    callback = _build_callback(on_progress) if on_progress else None

    try:
        fetch_minecraft(version_id, path, callback)
    except mll.exceptions.VersionNotFound as exc:
        raise InstallError(f"Minecraft version '{version_id}' does not exist.") from exc
    except net.NETWORK_ERRORS as exc:
        # Checked before OSError, which requests' errors subclass: "failed writing game
        # files" sent people looking at their disk when the network dropped.
        raise InstallError(
            f"Could not download Minecraft {version_id}. {net.explain(exc)}"
        ) from exc
    except mll.exceptions.InvalidChecksum as exc:
        raise InstallError(
            f"A Minecraft {version_id} file arrived damaged. Press Play again to "
            "download it once more."
        ) from exc
    except OSError as exc:
        raise InstallError(f"Failed writing game files to {path}. {disk.explain(exc)}") from exc
    except Exception as exc:  # noqa: BLE001 -- the GUI must never see a library traceback
        raise InstallError(f"Installing Minecraft {version_id} failed unexpectedly: {exc}") from exc

    # The library goes on when a server refuses a file, so look whether everything is there.
    from core import preflight  # imports this module

    problems = preflight.integrity_problems(version_id, path)
    if problems:
        raise InstallError(f"Minecraft {version_id} did not download completely: {'; '.join(problems)}. {net.explain(None)}")
    return path


def install_fabric_loader(
    minecraft_version: str,
    directory: Path | str,
    loader_version: Optional[str] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> str:
    """:func:`install_loader` for Fabric, which the built-in versions run on."""
    return install_loader("fabric", minecraft_version, directory, loader_version, on_progress)


def install_loader(
    kind: str,
    minecraft_version: str,
    directory: Path | str,
    loader_version: Optional[str] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> str:
    """Install a mod loader for a version. Returns the profile ID to launch.

    ``kind`` is one of ``loaders.NAMES``. Uses ``mll.mod_loader``, which reports the
    profile ID itself, so we neither guess a naming scheme nor go looking for it
    afterwards. Calling this for an already-installed profile re-runs the installer
    and returns the same ID, so a launcher can call it on every press of play.

    Every one of them runs a Java program, so this needs a runtime -- see
    :func:`find_java_executable`. The vanilla version must already be installed:
    mod_loader's docstring says it will install a missing one, but its code
    raises VersionNotFound before reaching that point. install_fabric_with_sodium
    installs vanilla first for exactly this reason.
    """
    name = loaders.label(kind)
    if kind not in loaders.NAMES or (loader_version is not None and not loaders.is_number(loader_version)):
        raise InstallError("This mod loader is not one MaestroLauncher can install.")
    path = _prepare_directory(directory)

    # The runtime downloaded with the game beats anything on PATH -- a machine
    # can easily have the former and not the latter.
    java = find_java_executable(path, minecraft_version)
    if java is None:
        # The game can be on disk without its runtime -- a folder the official
        # launcher filled keeps its runtimes elsewhere -- so fetch Mojang's
        # runtime for this version rather than fail on a machine with no Java.
        java = _install_version_runtime(minecraft_version, path, on_progress)
    if java is None:
        raise InstallError(
            "No Java runtime found, and Mojang's runtime for Minecraft "
            f"{minecraft_version} could not be set up. Put a JRE on PATH or in "
            "JAVA_HOME and try again."
        )

    try:
        loader = mll.mod_loader.get_mod_loader(kind)
    except Exception as exc:
        raise InstallError(f"Could not load {name} support: {exc}") from exc

    try:
        supported = loaders.supports(kind, minecraft_version)
    except net.NETWORK_ERRORS as exc:
        raise InstallError(
            f"Could not check whether {name} supports {minecraft_version}. {net.explain(exc)}"
        ) from exc
    except Exception as exc:
        raise InstallError(
            f"Could not check whether {name} supports {minecraft_version}: {exc}"
        ) from exc
    if not supported:
        raise InstallError(f"{name} does not support Minecraft {minecraft_version}.")

    callback = _build_callback(on_progress) if on_progress else None

    # Java reads its command line in the ANSI code page, so a folder name it
    # cannot spell there (a Greek user name on English Windows) reaches it as
    # "???". Route those through an ASCII junction -- a no-op otherwise.
    try:
        safe_java = java_safe_path(java)
        safe_path = java_safe_path(path)
        # mll downloads the loader's installer into tempfile's folder and passes
        # it to -jar; %TEMP% lives under that same user name.
        if not is_java_encodable(tempfile.gettempdir()):
            tempfile.tempdir = java_temp_directory()
    except JavaPathError as exc:
        raise InstallError(str(exc)) from exc

    def fetch() -> str:
        number = loader_version
        if number is not None:
            number = loaders.listed(kind, minecraft_version, number)
        elif kind != "fabric":
            number = loaders.newest(kind, minecraft_version)
        return loader.install(minecraft_version, safe_path, loader_version=number, callback=callback, java=safe_java)

    try:
        try:
            profile_id = fetch()
        except net.NETWORK_ERRORS as exc:
            # The library gives up at the first dropped connection. What arrived is not fetched again.
            LOG.warning("Installing %s broke off, trying once more: %s: %s", name, type(exc).__name__, exc)
            time.sleep(RETRY_AFTER_S)
            profile_id = fetch()
        if _drop_broken_libraries(profile_id, path):
            # Only what was dropped is fetched again.
            fetch_minecraft(profile_id, path, callback)
            broken = _drop_broken_libraries(profile_id, path)
            if broken:
                raise InstallError(
                    f"{len(broken)} {name} file(s) did not arrive properly ({', '.join(broken[:3])}). "
                    f"{net.explain(None)}"
                )
        return profile_id
    except InstallError:
        raise
    except mll.exceptions.VersionNotFound as exc:
        raise InstallError(
            f"Minecraft {minecraft_version} must be installed before {name} can be "
            "added on top of it."
        ) from exc
    except mll.exceptions.UnsupportedVersion as exc:
        raise InstallError(f"{name} rejected version '{minecraft_version}'.") from exc
    except subprocess.CalledProcessError as exc:
        # mod_loader runs the installer with check=True, so a non-zero exit
        # arrives as CalledProcessError rather than the old ExternalProgramError.
        # It carries no captured output; the installer writes to our own stderr.
        raise InstallError(
            f"The {name} installer stopped with code {exc.returncode}. Close Minecraft, check that "
            "the drive has free space and that you are online, then try again."
        ) from exc
    except net.NETWORK_ERRORS as exc:
        raise InstallError(f"Could not download {name}. {net.explain(exc)}") from exc
    except OSError as exc:
        raise InstallError(f"Failed writing {name} files to {path}. {disk.explain(exc)}") from exc
    except Exception as exc:
        raise InstallError(f"Installing {name} failed unexpectedly: {exc}") from exc


def _drop_broken_libraries(profile_id: str, directory: Path) -> list[str]:
    """Delete libraries that are not real jars. Returns their names, missing ones included.

    Fabric publishes its libraries without a checksum, and minecraft-launcher-lib
    ignores an error while fetching those and never looks at the file again. A
    dropped connection, or a web page saved under a jar's name, would otherwise
    break every later start.
    """
    from core import preflight  # imports this module

    broken = []
    for relative in preflight.unverified_libraries(profile_id, directory):
        path = directory / "libraries" / relative
        if preflight._zip_problem(path):
            broken.append(path.name)
            path.unlink(missing_ok=True)
    return broken


# What a generated profile is called: "1.21.1-optimized". The suffix is in the
# ID because the ID is what the version list shows, and telling an optimized
# profile apart from plain Fabric at a glance is the whole point of making one.
OPTIMIZED_SUFFIX = "optimized"


# Generated profiles get their own game directory under here, one per profile.
# Prism and MultiMC call these instances; the idea is the same and so is the
# reason for it.
INSTANCES_DIRNAME = "maestro-instances"


def optimized_profile_id(minecraft_version: str) -> str:
    """The profile ID :func:`install_optimized_profile` creates for a version."""
    return f"{minecraft_version}-{OPTIMIZED_SUFFIX}"


def instance_directory(version_id: str, directory: Path | str) -> Path:
    """The private game directory a version runs in.

    Keyed by the *Minecraft* version, so ``26.2`` and
    ``fabric-loader-0.19.5-26.2`` share one folder while ``1.21.11`` gets its
    own. The one exception is the optimized profile: ``26.2-optimized`` gets
    ``maestro-instances/26.2-optimized``. Its pack lives in its own mods
    folder, so picking plain Fabric really is plain Fabric (plus Sodium), and
    vanilla shares plain Fabric's folder, where it ignores mods/ anyway.

    ``mods/`` is read from the *game* directory, not from the version, so every
    profile sharing one ``.minecraft`` also shares one mods folder. Install for
    two Minecraft versions and both sets of jars sit in it at once; Fabric then
    finds a build for the wrong version and refuses to start the game. Giving
    each profile its own directory is what makes "install optimizations for
    26.2" unable to touch what 1.21.11 is using.

    Versions, libraries and assets stay in the shared directory -- those are
    keyed by version already and are far too big to duplicate per profile.
    """
    base = base_game_version(version_id, directory)
    key = base
    if is_optimized_profile(version_id) and base != version_id:
        # base == version_id means the profile is not on disk to say what it
        # inherits from; its ID is then already the key it would resolve to.
        key = optimized_profile_id(base)
    return Path(directory).expanduser() / INSTANCES_DIRNAME / key


def variant_instance(minecraft_version: str, variant: str, directory: Path | str) -> Path:
    """The instance a version-menu variant plays in: "fabric", "optimized" or
    "vanilla". Only "optimized" has a folder of its own."""
    if variant == "optimized":
        return instance_directory(optimized_profile_id(minecraft_version), directory)
    return instance_directory(minecraft_version, directory)


# Written into an optimized instance when it is made, so a folder left by an
# older naming scheme (one that happens to have the same name) can be told
# apart from ours.
INSTANCE_MARKER = "maestro-instance.json"

# Written into an optimized instance once its pack finished installing. Until
# then, Play treats the variant as not installed and installs the pack again.
PACK_MARKER = "maestro-pack.json"


def _write_json_atomic(path: Path, payload: object) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    disk.replace(temp, path)


def read_instance_marker(instance: Path | str) -> Optional[dict]:
    """The instance's marker, or None if it has none (or it is unreadable)."""
    try:
        payload = json.loads((Path(instance) / INSTANCE_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def mark_optimized_instance(instance: Path | str, minecraft_version: str, origin: str) -> None:
    """Create the optimized instance folder with its marker, if it has none yet.

    ``origin`` is "install" for a fresh pack install and "split" for one made
    out of the shared folder an older launcher used (see core.migration).
    """
    path = Path(instance)
    if read_instance_marker(path) is not None:
        return
    try:
        path.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(
            path / INSTANCE_MARKER,
            {"variant": "optimized", "version": minecraft_version, "origin": origin},
        )
    except OSError as exc:
        raise InstallError(f"Could not set up the instance folder {path}. {disk.explain(exc)}") from exc


def optimized_pack_complete(instance: Path | str) -> bool:
    """True once the optimization pack finished installing into this instance."""
    return (Path(instance) / PACK_MARKER).is_file()


def record_optimized_pack(instance: Path | str, details: dict) -> None:
    """Mark the pack as finished. Call only after it really is."""
    path = Path(instance)
    try:
        path.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(
            path / PACK_MARKER, {"completed": time.strftime("%Y-%m-%dT%H:%M:%S"), **details}
        )
    except OSError as exc:
        raise InstallError(f"Could not record the finished pack in {path}. {disk.explain(exc)}") from exc


SODIUM_PROJECT = "sodium"
SODIUM_MOD_ID = "sodium"


def is_sodium_jar(jar: Path | str) -> bool:
    """True for a Sodium jar, by what the jar says about itself."""
    from core.mods import read_fabric_metadata  # core.mods imports this module

    meta = read_fabric_metadata(jar)
    return meta is not None and meta.mod_id == SODIUM_MOD_ID


def sodium_jars(mods_folder: Path | str) -> list[Path]:
    """The Sodium jars in a mods folder, oldest first."""
    folder = Path(mods_folder)
    try:
        jars = [jar for jar in folder.glob("*.jar") if is_sodium_jar(jar)]
    except OSError:
        return []
    return sorted(jars, key=lambda jar: jar.stat().st_mtime)


def add_sodium(
    minecraft_version: str,
    instance: Path | str,
    on_progress: Optional[ProgressCallback] = None,
) -> Optional[str]:
    """Put Sodium into an instance's mods folder. Returns a note if it could not.

    Never raises for Sodium itself: plain Fabric still plays without it. What
    could not be added goes on the instance's skip list, which is how a later
    session notices a build appearing and offers it.
    """
    from core import mods  # core.mods imports this module

    path = Path(instance)
    if sodium_jars(path / "mods"):
        return None
    for jar in (path / "mods").glob("*.jar.disabled"):
        if is_sodium_jar(jar):
            return "Sodium is disabled in Mods. Your setting was kept."
    for jar in (path / "mods").glob("*.jar"):
        meta = mods.read_fabric_metadata(jar)
        if meta and (meta.mod_id == "vulkanmod" or SODIUM_MOD_ID in meta.hard_breaks):
            return f"Sodium was skipped because it conflicts with {meta.mod_id}."
    try:
        sodium = mods.resolve_version(
            SODIUM_PROJECT, minecraft_version, loader="fabric", project_type="mod"
        )
        mods.download_file(sodium, path, on_progress=on_progress)
    except mods.ModError as exc:
        reason = (
            str(exc)
            if isinstance(exc, mods.ModUnavailable)
            else f"no build for Minecraft {minecraft_version}"
        )
        try:
            mods.remember_skipped(path, SODIUM_PROJECT, "Sodium", reason)
        except mods.ModError:
            pass
        return (
            f"Fabric {minecraft_version} is installed without Sodium ({reason}). "
            "It will be offered when it can be added."
        )
    try:
        mods.forget_skipped(path, SODIUM_PROJECT)
    except mods.ModError:
        pass
    return None


def shared_mods_directory(directory: Path | str) -> Path:
    """The old ``.minecraft/mods`` that every profile used to share."""
    return Path(directory).expanduser() / "mods"


# Everything under an instance that should NOT be per-version. Worlds are the
# reason this exists: a world that vanishes because someone changed version is
# not an acceptable way to lose a build. Settings and packs follow the same
# logic -- nobody expects their keybinds to reset because they launched 1.21.11.
#
# mods/ is deliberately absent and must stay absent. It is the one folder that
# genuinely is per-version, and sharing it is the bug all of this came from.
SHARED_DIRNAME = "maestro-shared"
SHARED_DIRECTORIES = ("saves", "resourcepacks", "shaderpacks", "screenshots")
SHARED_FILES = ("options.txt",)


def shared_data_directory(directory: Path | str) -> Path:
    """Where the data that every version shares actually lives."""
    return Path(directory).expanduser() / SHARED_DIRNAME


def _is_link_to(path: Path, target: Path) -> bool:
    """True when path is a link already pointing at target."""
    if not path.exists() and not path.is_symlink():
        return False
    try:
        return Path(os.path.realpath(path)) == Path(os.path.realpath(target))
    except OSError:
        return False


def _is_directory_link(path: Path) -> bool:
    """True for a junction or symlink, including one whose target is gone.

    ``Path.exists()`` and ``Path.is_symlink()`` are both False for a
    junction whose target no longer exists, so they cannot be used to find
    one. A ``.minecraft`` copied from another PC or user is the usual way to
    get such a junction: it still points at the old ``C:\\Users\\<name>``.
    """
    try:
        return os.path.isjunction(str(path)) or path.is_symlink()
    except OSError:
        return False


def _set_aside(path: Path) -> Path:
    """Rename ``path`` out of the way, never deleting it. Returns the new name."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.maestro-moved-{stamp}")
    counter = 1
    while os.path.lexists(str(candidate)):
        candidate = path.with_name(f"{path.name}.maestro-moved-{stamp}-{counter}")
        counter += 1
    path.rename(candidate)
    return candidate


def _make_directory_link(link: Path, target: Path) -> None:
    """Point link at target, by junction on Windows and symlink elsewhere.

    A junction rather than a symlink on Windows because a symlink needs either
    administrator rights or developer mode, and a junction needs neither. The
    game cannot tell the difference.
    """
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _links_supported(folder: Path, target: Path) -> bool:
    """True if a directory link to ``target`` can be made inside ``folder``."""
    probe = folder / ".maestro-link-probe"
    try:
        if _is_directory_link(probe):
            os.unlink(str(probe))
        _make_directory_link(probe, target)
    except OSError:
        return False
    try:
        os.unlink(str(probe))
    except OSError:
        pass
    return True


def _hard_links_supported(folder: Path, shared: Path, notes: list[str]) -> bool:
    """Whether a file can be shared at all. If not, each version keeps its own settings.

    Found out before anything is moved: exFAT and FAT32 have no such links, and the
    settings would be set aside on every launch.
    """
    source, probe = shared / ".maestro-link-source", folder / ".maestro-link-probe"
    try:
        probe.unlink(missing_ok=True)
        source.touch()
        os.link(source, probe)
        return True
    except OSError as exc:
        notes.append(f"Could not share {', '.join(SHARED_FILES)}. {disk.explain(exc)}")
        for name in SHARED_FILES:  # An older launcher may have moved the only copy to the shared folder.
            try:
                if not (folder / name).exists() and (shared / name).is_file() and (shared / name).stat().st_size:
                    shutil.copyfile(shared / name, folder / name)
            except OSError:
                pass
        return False
    finally:
        for path in (probe, source):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _acquire_link_lock(shared: Path):
    """Exclusive lock scoped to one shared-data directory's linking.

    ``link_shared_data`` reads a reparse point, then maybe unlinks and
    recreates it -- a check-then-act sequence that is not safe under
    concurrent callers. Two launches racing (two threads in one process, or
    two MaestroLauncher processes pointed at the same .minecraft) can both
    see "not linked yet" and both act on it. The in-process busy lock in
    gui_web/app.py cannot help here -- it says nothing about a second
    process -- so this has to be a real lock this function owns itself.

    A lock file next to the shared data, not a ``threading.Lock``: a
    ``Lock`` only ever protects threads inside this one process.
    """
    path = shared / ".link.lock"
    try:
        handle = open(path, "a+b")
    except OSError as exc:
        raise InstallError(
            f"Could not open {path}: {exc}. Check that the game folder is not "
            "read-only; if that path is a folder, delete it."
        ) from exc
    if os.name == "nt":
        import msvcrt

        # LK_LOCK retries for ~10s before raising -- ample margin for a
        # section that only ever touches the filesystem, never the network.
        # Byte 0 explicitly: "a+b" opens at the end of the file, and release
        # unlocks byte 0, so a lock file with anything in it must not be
        # locked anywhere else.
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        except OSError as exc:
            handle.close()
            raise InstallError(
                f"{shared} is busy: another launch is still setting up this game "
                "folder. Wait a moment and press Play again."
            ) from exc
    return handle


def _release_link_lock(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass  # closing the handle releases the lock anyway
    finally:
        handle.close()


def _merge_into(source: Path, target: Path) -> list[str]:
    """Move source's entries into target without overwriting. Returns collisions.

    Used when an instance already has real worlds in it from before sharing.
    Moving them is the whole point -- leaving them behind would strand exactly
    the worlds this change exists to protect -- but a name that already exists in
    the shared folder is never overwritten, because one of the two would be lost
    and no rule here can say which.
    """
    collisions: list[str] = []
    try:
        entries = sorted(source.iterdir())
    except OSError:
        return collisions

    for entry in entries:
        destination = target / entry.name
        if destination.exists():
            collisions.append(entry.name)
            continue
        try:
            # Never a copy: with one file in use, half a world would arrive and hide the whole one for good.
            disk.rename(entry, destination)
        except OSError:
            collisions.append(entry.name)
    return collisions


def _migrate_root_content(directory: Path, shared: Path) -> list[str]:
    """Fold whatever the traditional root-level folders already hold into
    the shared copy, the first time this .minecraft gets a shared-data
    directory at all.

    Someone who played vanilla -- or used any other launcher -- against this
    same .minecraft before ever opening MaestroLauncher has real resource
    packs, worlds and shader packs sitting at ``directory/resourcepacks``,
    ``directory/saves`` and so on: the paths Minecraft has always used.
    Once per-version instances take over, that root is never ``--gameDir``
    again, so leaving this where it is would make it quietly unreachable --
    not deleted, just never seen by the game again. This is the same merge
    ``_merge_into`` already does for a populated *instance* folder, aimed at
    the root instead; cheap and a no-op once everything has moved across,
    so it is safe to run before every launch rather than only the first.

    ``mods`` is deliberately not handled here: it is not a shared folder
    (see ``instance_directory``'s docstring) precisely because jars only
    suit one game version, and a root ``mods`` folder inherited from
    whatever was last played cannot be assumed compatible with whatever is
    about to be installed. Moving it in unasked would risk reintroducing the
    exact "two versions' jars in one folder" failure the per-instance split
    exists to prevent. It is left alone and just mentioned, so existing jars
    are not silently lost -- they are exactly where they always were.
    """
    notes: list[str] = []

    for name in SHARED_DIRECTORIES:
        root_folder = directory / name
        if (
            not root_folder.is_dir()
            or os.path.isjunction(str(root_folder))
            or root_folder.is_symlink()
        ):
            continue  # nothing there, or this is already our own junction

        target = shared / name
        target.mkdir(parents=True, exist_ok=True)
        collisions = _merge_into(root_folder, target)
        if collisions:
            notes.append(
                f"{root_folder} still holds {', '.join(collisions)} that could not "
                f"be shared (same name already in {target}); move them in yourself "
                "if you want them shared across versions"
            )

    root_options = directory / "options.txt"
    shared_options = shared / "options.txt"
    if root_options.is_file() and not shared_options.exists():
        # The same "first one in donates its settings" rule the per-instance
        # options.txt already follows, aimed at the root's copy instead.
        try:
            shutil.move(str(root_options), str(shared_options))
        except OSError:
            pass

    root_mods = directory / "mods"
    try:
        # Sodium is left out: older versions of this launcher put it here
        # themselves, and it is not something the person brought with them.
        has_mods = root_mods.is_dir() and any(
            not (entry.suffix == ".jar" and is_sodium_jar(entry))
            for entry in root_mods.iterdir()
        )
    except OSError:
        has_mods = False
    if has_mods:
        notes.append(
            f"{root_mods} has mods in it from before -- left untouched, since a "
            "shared mods folder is what let one version's jars break another. "
            "Add anything still needed to the version it belongs to instead."
        )

    return notes


def _require_directory(path: Path, notes: list[str]) -> None:
    """Make ``path`` a real folder, creating it if missing.

    For the folders everything else lives in (``maestro-instances``, the
    instance, ``maestro-shared`` and its subfolders), where ``mkdir`` would
    otherwise fail with a bare ``FileExistsError``. A file in the way is
    renamed aside. A link to a folder that is gone is *not* replaced: it may
    point at a drive that is only unplugged, and an empty folder in its place
    would hide whatever lives there -- so refuse, and say what to do.
    """
    if os.path.isdir(str(path)):
        return
    if _is_directory_link(path):
        _refuse_if_guarded(path)
        raise InstallError(
            f"{path} is a link to {os.path.realpath(str(path))}, which does not "
            "exist (a drive that is not connected, or a folder copied from "
            "another PC). Reconnect it, or delete the link, and press Play again."
        )
    try:
        try:
            # Create first, then look: a concurrent caller may have made the
            # folder since the check above, and it must not be taken for a
            # stray file and moved away from under that caller.
            path.mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            if os.path.isdir(str(path)):
                return
            moved_to = _set_aside(path)
            notes.append(f"{path} was a file, not a folder; moved it to {moved_to.name}")
            path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if os.path.isdir(str(path)):
            return  # a concurrent caller fixed it first
        raise InstallError(f"Could not create the folder {path}. {disk.explain(exc)}") from exc


def _refuse_if_guarded(link: Path) -> None:
    """Stop before a working link is taken for a broken one and replaced.

    Under RedirectionGuard every link looks dead, and an empty folder in its
    place would hide the player's worlds.
    """
    try:
        link.stat()
    except OSError as exc:
        if getattr(exc, "winerror", None) == 448 and winpath.redirection_guarded():
            raise InstallError(winpath.LINKS_BLOCKED) from exc


def _ensure_usable_directory(path: Path, notes: list[str]) -> None:
    """Leave ``path`` as a folder the game can open.

    The last line of defence before launch: a dangling link or a stray file
    here is not a warning, it stops Minecraft from starting -- and so does a
    folder that cannot be created at all. If it cannot be cleared, refuse to
    launch with a message that says what to remove.
    """
    if os.path.isdir(str(path)):
        return
    if not os.path.lexists(str(path)):
        # Linking failed. The game would create the folder itself; if we
        # cannot, neither can it, and it crashes on start.
        try:
            path.mkdir()
        except OSError as exc:
            if os.path.isdir(str(path)):
                return
            raise InstallError(
                f"Could not create {path}: {exc}. Minecraft needs to write there; "
                "check the folder is not read-only or blocked by antivirus."
            ) from exc
        return
    _refuse_if_guarded(path)
    try:
        if _is_directory_link(path):
            os.unlink(str(path))
            note = f"{path} pointed at a folder that no longer exists; gave it an empty one"
        else:
            moved_to = _set_aside(path)
            note = f"{path} was not a folder; moved it to {moved_to.name}"
        path.mkdir()
    except OSError as exc:
        raise InstallError(
            f"{path} is broken (not a folder) and could not be repaired. {disk.explain(exc)} "
            "Or delete it and press Play again."
        ) from exc
    notes.append(note)


def _repair_blocked_link(link: Path, target: Path) -> str:
    """Rebuild only a verified launcher junction, without following its old target."""
    if winpath.redirection_guarded():
        raise InstallError(winpath.LINKS_BLOCKED)  # A new link would be blocked just the same.
    message = (
        f"Windows blocked the {link.name} folder link for {link.parent.name} (error 448). "
        "Check that the game folder is on a local drive owned by your Windows user. "
        "Do not delete your worlds or shared folders."
    )
    try:
        game = target.parent.parent
        if (link.parent.parent != game / INSTANCES_DIRNAME or link.name != target.name
                or link.name not in SHARED_DIRECTORIES or target.parent != shared_data_directory(game)):
            raise InstallError(message)
        for folder in (game, link.parent.parent, link.parent, target.parent, target):
            if _is_directory_link(folder) or not folder.is_dir():
                raise InstallError(message)
        if os.name == "nt" and not os.path.isjunction(link):
            raise InstallError(message)
        raw = os.readlink(link)
        if os.name == "nt":
            raw = raw.removeprefix("\\\\?\\").removeprefix("\\??\\")
        if Path(raw) != target.absolute():
            raise InstallError(message)
        # Test a new junction before moving the unusable one. Never replace
        # the link with an empty folder that would hide the player's saves.
        with tempfile.TemporaryDirectory(dir=link.parent, prefix=".link-repair-") as tmp:
            candidate = Path(tmp) / link.name
            _make_directory_link(candidate, target)
            if not candidate.samefile(target):
                raise InstallError(message)
            saved = _set_aside(link)
            try:
                candidate.rename(link)
            except OSError:
                if not os.path.lexists(link):
                    saved.rename(link)
                raise
        if not link.samefile(target):
            raise InstallError(message)
        return f"Repaired the {link.name} link. The previous link was kept as {saved.name}."
    except OSError as exc:
        raise InstallError(message) from exc


def link_shared_data(instance: Path | str, directory: Path | str) -> list[str]:
    """Point an instance's shared folders at the one copy everyone uses.

    Returns notes worth showing someone -- what was migrated, what could not be.
    An empty list means it did what it was asked and there is nothing to say.

    Safe to call before every launch: an instance already linked is left alone,
    so this is how a newly created instance and a long-standing one end up in the
    same state.

    Safe to call concurrently, too -- from two threads or two separate
    MaestroLauncher processes pointed at the same .minecraft. The whole body
    runs under a lock scoped to this ``.minecraft``'s shared-data directory
    (see ``_acquire_link_lock``), and creating something that turns out to
    already be there -- the other side of the same race -- is treated as
    success, not failure.
    """
    instance_path = Path(instance).expanduser()
    shared = shared_data_directory(directory)
    notes: list[str] = []

    _require_directory(instance_path.parent, notes)
    _require_directory(instance_path, notes)
    _require_directory(shared, notes)

    lock = _acquire_link_lock(shared)
    try:
        for name in SHARED_DIRECTORIES:
            _require_directory(shared / name, notes)

        # Before this instance gets its own junctions, fold in whatever the
        # traditional root-level folders already hold -- content from before
        # this .minecraft ever had a shared-data directory at all. Otherwise
        # a new instance's junction points at an empty shared folder while
        # someone's real resource packs and worlds sit at the root, never
        # seen by the game again. Without links nothing in there would be seen.
        if _links_supported(instance_path, shared):
            notes.extend(_migrate_root_content(Path(directory).expanduser(), shared))

        for name in SHARED_DIRECTORIES:
            target = shared / name
            link = instance_path / name

            if _is_directory_link(link):
                try:
                    link.stat()
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 448:
                        notes.append(_repair_blocked_link(link, target))
                        continue
                    # The normal dangling-link checks below handle missing targets.
            if _is_link_to(link, target):
                continue

            if _is_directory_link(link):
                # A link to somewhere else, or to nothing at all -- a junction
                # left dangling is exactly what crashed the game on start
                # ("FileAlreadyExistsException ... saves"). Removing a link
                # never touches what it points at.
                try:
                    previous = os.path.realpath(str(link))
                except OSError as exc:
                    if getattr(exc, "winerror", None) != 448:
                        raise
                    notes.append(_repair_blocked_link(link, target))
                    continue
                try:
                    os.unlink(str(link))
                except OSError as exc:
                    notes.append(f"Could not replace {link}. {disk.explain(exc)}")
                    continue
                if os.path.isdir(previous):
                    notes.append(
                        f"{link} pointed at {previous}; it now uses {target}. "
                        "Nothing in the old folder was touched."
                    )
            elif link.is_dir():
                # A real folder already here, possibly with worlds in it.
                # Only empty it if a link can replace it: on a drive without
                # junctions (exFAT/FAT32, some network shares) the worlds
                # would move to the shared folder and the game, left with an
                # empty folder here, would never show them again.
                if not _links_supported(instance_path, target):
                    notes.append(
                        f"{name} is not shared across versions: a folder link "
                        f"could not be made in {instance_path} (exFAT/FAT32 "
                        "drives and some network shares do not support them)"
                    )
                    continue
                collisions = _merge_into(link, target)
                moved = not collisions
                try:
                    link.rmdir()
                except OSError:
                    # Not empty, so something stayed behind. Leave it exactly as
                    # it is rather than deleting anything, and say so.
                    notes.append(
                        f"{link} still holds {', '.join(collisions) or 'files'} that "
                        f"could not be merged into {target} (same name already "
                        "there); it is not shared until you move them yourself"
                    )
                    continue
                if moved and collisions == []:
                    pass
            elif os.path.lexists(str(link)):
                # A file where a folder should be. The game cannot start with
                # that in place, so move it aside -- renamed, not deleted.
                try:
                    moved_to = _set_aside(link)
                except OSError as exc:
                    notes.append(f"Could not move {link} out of the way. {disk.explain(exc)}")
                    continue
                notes.append(f"{link} was a file, not a folder; moved it to {moved_to.name}")

            try:
                _make_directory_link(link, target)
            except OSError as exc:
                # Someone else -- another thread, another process, the lock
                # above only helps against callers that also take it -- may
                # have created the exact same link between our check above
                # and this attempt. That is the outcome we wanted; only a
                # link to something else is a real problem.
                if not _is_link_to(link, target):
                    notes.append(f"Could not share {name}. {disk.explain(exc)}")

        # Whatever happened above, the game must find a usable folder (or
        # nothing, which it creates itself) at each of these paths: anything
        # else makes it crash while "Initializing game".
        for name in SHARED_DIRECTORIES:
            _ensure_usable_directory(instance_path / name, notes)

        for name in SHARED_FILES if _hard_links_supported(instance_path, shared, notes) else ():
            target = shared / name
            link = instance_path / name

            try:
                if link.exists() and target.exists() and link.samefile(target):
                    continue
            except OSError:
                pass

            try:
                if link.is_file() and not target.exists():
                    # First instance to be linked donates its settings to everyone.
                    shutil.move(str(link), str(target))
                elif _is_directory_link(link) or (
                    os.path.lexists(str(link)) and not os.path.exists(str(link))
                ):
                    os.unlink(str(link))  # a link to elsewhere or to nothing
                elif os.path.lexists(str(link)):
                    # This version's own settings, or a folder by that name:
                    # renamed aside, never deleted.
                    moved_to = _set_aside(link)
                    notes.append(
                        f"{link} was replaced by the shared {name}; the old one "
                        f"is kept as {moved_to.name}"
                    )

                if not target.exists():
                    # The game writes this on first run; the link has to exist
                    # before then or the game simply makes its own and shares
                    # nothing.
                    target.touch()

                os.link(target, link)
            except OSError as exc:
                try:
                    already_shared = link.samefile(target)
                except OSError:
                    already_shared = False
                if not already_shared:
                    notes.append(f"Could not share {name}. {disk.explain(exc)}")
    finally:
        _release_link_lock(lock)

    return notes


def _declared_release(constraint: str) -> str:
    """The Minecraft release a dependency string is about, e.g. "26.2".

    Fabric constraints come in many shapes -- ``"1.21.11"``, ``">=1.21.11-
    <1.21.12-"``, ``"~26.2"``, a list of several -- and grouping on the raw text
    would file ``~26.2`` and ``~26.2-`` as two different versions when they are
    plainly one. Every version-looking number is reduced to its major.minor and
    the lowest is taken, which is the release the jar was built against.

    Returns "" when nothing version-shaped is in there, which is a jar that
    declares no game version and so cannot be the one causing a mismatch.
    """
    numbers = re.findall(r"\d+\.\d+(?:\.\d+)?", constraint or "")
    releases = {".".join(number.split(".")[:2]) for number in numbers}
    if not releases:
        return ""
    return sorted(releases, key=lambda v: [int(part) for part in v.split(".")])[0]


def mixed_version_mods(directory: Path | str) -> dict[str, list[str]]:
    """Group a shared mods folder's jars by the Minecraft release they declare.

    Only interesting when it finds more than one group: that is the folder that
    stops Fabric from starting, because a build for the wrong version is an error
    and not something it skips over. Reported rather than touched -- what to
    delete out of a folder someone filled by hand is their call.

    Jars declaring no game version at all are left out entirely rather than
    lumped together, since they are compatible with whatever is running and can
    never be the cause of a mismatch.
    """
    # core.mods imports from this module, so this import is deferred to call
    # time for the same reason install_fabric_with_sodium's is.
    from core.mods import read_fabric_metadata

    folder = shared_mods_directory(directory)
    try:
        jars = sorted(folder.glob("*.jar"))
    except OSError:
        return {}

    groups: dict[str, list[str]] = {}
    for jar in jars:
        meta = read_fabric_metadata(jar)
        if meta and meta.mod_id == SODIUM_MOD_ID:
            # Older versions of this launcher put Sodium here for every version
            # played; core.migration moves it into the instances.
            continue
        release = _declared_release(meta.minecraft if meta else "")
        if release:
            groups.setdefault(release, []).append(jar.name)
    return groups


def is_optimized_profile(version_id: str) -> bool:
    """True for a profile this launcher generated."""
    return version_id.endswith(f"-{OPTIMIZED_SUFFIX}")


def install_optimized_profile(
    minecraft_version: str,
    directory: Path | str,
    loader_version: Optional[str] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> str:
    """Install vanilla and Fabric, then add a clearly named profile beside them.

    Returns the new profile's ID, e.g. ``1.21.1-optimized``.

    Fabric's installer names its profile ``fabric-loader-<loader>-<version>``
    and offers no way to call it anything else, so a launcher that wants a
    recognisable entry in the version list has to add one. This writes a version
    JSON, which is as close to the launch protocol as this module gets, so it
    does the least it possibly can: it copies the profile Fabric just generated
    and changes exactly two keys.

    * ``id`` becomes the new name, because that is what the version list shows.
    * ``jar`` is pointed at Fabric's profile, because the classpath takes the
      client jar from ``versions/<jar or id>/<...>.jar`` and the new profile has
      no jar of its own. Setting it avoids copying Fabric's 26 MB jar per
      profile.

    Everything else -- libraries, main class, arguments, ``inheritsFrom`` -- is
    Fabric's, untouched. No manifest is parsed, no assets are fetched, no JVM
    arguments are built; ``minecraft_launcher_lib`` still resolves and launches
    the result exactly as it does the profile it was copied from. Inheritance is
    deliberately kept one level deep, pointing at the vanilla version, because
    the library resolves ``inheritsFrom`` once rather than recursively -- a
    profile inheriting from Fabric's would silently lose vanilla's libraries.

    Re-running replaces the profile, so this is safe to call repeatedly.
    """
    path = _prepare_directory(directory)

    if not is_installed(minecraft_version, path) or not version_files_complete(
        minecraft_version, path
    ):
        install_version(minecraft_version, path, on_progress=on_progress)

    fabric_id = install_fabric_loader(
        minecraft_version, path, loader_version=loader_version, on_progress=on_progress
    )

    source = path / "versions" / fabric_id / f"{fabric_id}.json"
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(
            f"Could not read the Fabric profile at {source}: {exc}"
        ) from exc

    profile_id = optimized_profile_id(minecraft_version)
    data["id"] = profile_id
    data["jar"] = fabric_id

    target = path / "versions" / profile_id
    try:
        target.mkdir(parents=True, exist_ok=True)
        # Atomic: a half-written profile JSON makes mll's version listing
        # fail outright.
        _write_json_atomic(target / f"{profile_id}.json", data)
    except OSError as exc:
        raise InstallError(f"Could not write the profile {profile_id}. {disk.explain(exc)}") from exc

    return profile_id


def install_optimization_pack(
    minecraft_version: str,
    directory: Path | str,
    on_progress: Optional[ProgressCallback] = None,
) -> list:
    """Install the optimization pack into the version's optimized instance.

    Returns the per-mod ``CollectionEntry`` list. The pack is recorded as
    finished only when nothing failed for a reason a retry could fix (Modrinth
    or the network); mods with no build for this version are a normal outcome
    and go on the skip list instead. Until it is recorded, the optimized
    variant counts as not installed, so the next Play tries again -- files
    already downloaded are kept and not fetched twice.

    Raises ``core.mods.ModError`` when the collection itself cannot be fetched.
    """
    from core import mods  # core.mods imports this module

    path = _prepare_directory(directory)
    instance = instance_directory(optimized_profile_id(minecraft_version), path)
    mark_optimized_instance(instance, minecraft_version, "install")
    # Sodium goes in first, so it wins any declared conflict (VulkanMod)
    # whatever order the collection lists things in.
    entries = mods.install_collection(
        mods.OPTIMIZATION_COLLECTION,
        minecraft_version,
        instance,
        preferred_projects=(SODIUM_PROJECT,),
        on_progress=on_progress,
    )
    if not mods.retryable_failures(entries):
        record_optimized_pack(
            instance,
            {
                "collection": mods.OPTIMIZATION_COLLECTION,
                "version": minecraft_version,
                "installed": sorted(entry.filename for entry in entries if entry.installed),
            },
        )
    return entries


def install_fabric_with_sodium(
    minecraft_version: str,
    directory: Path | str,
    loader_version: Optional[str] = None,
    on_progress: Optional[ProgressCallback] = None,
    notes: Optional[list[str]] = None,
) -> str:
    """Produce a ready-to-play Fabric profile with Sodium in place.

    Installs the vanilla version if it is missing, adds the Fabric loader on top,
    then resolves Sodium from Modrinth for this game version and drops the jar
    into the version's instance, ``maestro-instances/<version>/mods/`` -- the
    folder the game actually reads. Returns the Fabric profile ID to launch.

    If Sodium cannot be added (no build yet, or Modrinth unreachable) the
    profile is still installed and usable: a note saying so is appended to
    ``notes``, and Sodium goes on the instance's skip list to be offered later.
    """
    path = _prepare_directory(directory)

    if not is_installed(minecraft_version, path) or not version_files_complete(
        minecraft_version, path
    ):
        install_version(minecraft_version, path, on_progress=on_progress)

    profile_id = install_fabric_loader(
        minecraft_version,
        path,
        loader_version=loader_version,
        on_progress=on_progress,
    )

    note = add_sodium(
        minecraft_version, instance_directory(profile_id, path), on_progress=on_progress
    )
    if note and notes is not None:
        notes.append(note)

    return profile_id
