"""Checks run before Play, so a launch that cannot work is stopped with a reason.

Every check reports one of three statuses:

* ``ok``    -- nothing to say beyond a short confirmation.
* ``warn``  -- the game will probably start, but something is worth fixing.
* ``block`` -- the game will not start (or will crash at once); Play should stop
  and show the fix.

Each check also says which button fixes it, if any: ``auto_fix_ram`` (set the
RAM slider to :func:`recommended_memory_mb`) or ``repair`` (run
:func:`core.repair.repair_instance`). Everything here is read-only and needs no
login and no network: Java is asked for its version, the installed version
JSON is read, and the rest is ``os`` and ``ctypes``.

The threshold rules are pure functions (:func:`evaluate_disk`,
:func:`evaluate_memory`, :func:`evaluate_java`, :func:`required_java_major`)
so tests can drive them with plain numbers.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional, Sequence

import minecraft_launcher_lib as mll
from minecraft_launcher_lib._helper import parse_rule_list

from core import dependencies, installer, launch, loaders, mods

OK = "ok"
WARN = "warn"
BLOCK = "block"

FIX_AUTO_RAM = "auto_fix_ram"
FIX_REPAIR = "repair"

MB = 1024 * 1024
GB = 1024 * MB

# Disk: below the first the game cannot even write its world and logs safely.
DISK_BLOCK_BYTES = 1 * GB
DISK_WARN_BYTES = 2 * GB

# RAM: what Windows itself needs to stay responsive while the game runs.
WINDOWS_COMFORT_MB = 2048
WINDOWS_MINIMUM_MB = 1024
# A 32-bit JVM cannot reserve a heap much past this, whatever the PC has.
JAVA_32BIT_MAX_MB = 1536
MIN_RECOMMENDED_MB = launch.MINIMUM_MEMORY_MB

JAVA_PROBE_TIMEOUT_S = 20.0
_CREATE_NO_WINDOW = 0x08000000



@dataclass(frozen=True)
class PreflightCheck:
    """One check's verdict, ready to show as a row in the GUI."""

    id: str
    status: str
    title: str
    detail: str
    fix: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class PreflightResult:
    checks: list[PreflightCheck] = field(default_factory=list)
    # What the "Auto-fix RAM" button should set the slider to.
    recommended_memory_mb: int = 2048
    profile_id: Optional[str] = None
    java_path: Optional[str] = None

    @property
    def blocked(self) -> bool:
        return any(check.status == BLOCK for check in self.checks)

    @property
    def warnings(self) -> list[PreflightCheck]:
        return [check for check in self.checks if check.status == WARN]

    @property
    def problems(self) -> list[PreflightCheck]:
        return [check for check in self.checks if check.status != OK]

    @property
    def status(self) -> str:
        if self.blocked:
            return BLOCK
        return WARN if self.warnings else OK

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "blocked": self.blocked,
            "recommendedMemoryMb": self.recommended_memory_mb,
            "profileId": self.profile_id,
            "javaPath": self.java_path,
            "checks": [check.to_dict() for check in self.checks],
        }


def _gb(value_mb: float) -> str:
    """Megabytes as a friendly GB figure: 1536 -> "1.5 GB", 4096 -> "4 GB"."""
    gigabytes = value_mb / 1024
    text = f"{gigabytes:.1f}".rstrip("0").rstrip(".")
    return f"{text} GB"


# --------------------------------------------------------------------- disk


def drive_label(path: Path | str) -> str:
    """ "drive C:" for a Windows path, or the mount point elsewhere."""
    anchor = Path(path).anchor
    drive = Path(path).drive
    if drive:
        return f"drive {drive.rstrip(chr(92)).rstrip('/')}"
    return anchor or str(path)


def _existing_ancestor(path: Path) -> Optional[Path]:
    """The nearest folder that exists, so a not-yet-created instance still has
    a drive to measure."""
    current = Path(path).expanduser()
    for candidate in (current, *current.parents):
        if candidate.exists():
            return candidate
    return None


def evaluate_disk(free_bytes: int, label: str, check_id: str = "disk") -> PreflightCheck:
    """The disk rule: < 1 GB blocks, < 2 GB warns."""
    free_text = _gb(free_bytes / MB)
    if free_bytes < DISK_BLOCK_BYTES:
        need = _gb((DISK_WARN_BYTES - free_bytes) / MB)
        return PreflightCheck(
            check_id,
            BLOCK,
            f"Not enough free space on {label}",
            f"Only {free_text} is free on {label}. Minecraft needs at least 1 GB to "
            f"save worlds and download files. Free up about {need} (empty the Recycle "
            "Bin or delete old downloads), then press Play again.",
        )
    if free_bytes < DISK_WARN_BYTES:
        need = _gb((DISK_WARN_BYTES - free_bytes) / MB)
        return PreflightCheck(
            check_id,
            WARN,
            f"{label[0].upper()}{label[1:]} is almost full",
            f"Only {free_text} is free on {label}. The game should start, but an update "
            f"or a big world could fill it. Freeing about {need} more is a good idea.",
        )
    return PreflightCheck(check_id, OK, "Disk space", f"{free_text} free on {label}.")


def check_disk(game_directory: Path | str, instance_directory: Path | str) -> list[PreflightCheck]:
    """Disk checks for the game folder's drive and, if different, the instance's."""
    results: list[PreflightCheck] = []
    seen: set[str] = set()
    for check_id, folder in (("disk", game_directory), ("disk_instance", instance_directory)):
        existing = _existing_ancestor(Path(folder))
        if existing is None:
            results.append(
                PreflightCheck(
                    check_id,
                    WARN,
                    "Could not find the game folder's drive",
                    f"{folder} is on a drive that is not connected. Plug it in, or pick "
                    "another game folder in Settings.",
                )
            )
            continue
        key = (existing.drive or existing.anchor).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            usage = shutil.disk_usage(existing)
        except OSError as exc:
            results.append(
                PreflightCheck(
                    check_id,
                    WARN,
                    "Could not check free space",
                    f"Windows would not say how much space is free on "
                    f"{drive_label(existing)} ({exc}). Make sure the drive is connected.",
                )
            )
            continue
        results.append(evaluate_disk(usage.free, drive_label(existing), check_id))
    return results


# ---------------------------------------------------------------------- RAM


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def memory_status() -> Optional[tuple[int, int]]:
    """(total_mb, available_mb) of physical RAM, or None if Windows won't say."""
    if os.name != "nt":
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            available = os.sysconf("SC_AVPHYS_PAGES")
            size = os.sysconf("SC_PAGE_SIZE")
        except (ValueError, OSError, AttributeError):
            return None
        return pages * size // MB, available * size // MB
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.ullTotalPhys // MB), int(status.ullAvailPhys // MB)


def recommended_memory_mb(
    total_mb: int, variant: str = "fabric", java_64bit: Optional[bool] = True
) -> int:
    """What the "Auto-fix RAM" button sets: 2 GB on small PCs, 4 GB from 8 GB
    of RAM, 6 GB from 16 GB (vanilla stops at 4 GB, it does not use more),
    never leaving Windows less than 2 GB and never below 1 GB. A 32-bit Java
    cannot use more than 1.5 GB at all."""
    if total_mb >= 16 * 1024:
        value = 6144
    elif total_mb >= 8 * 1024:
        value = 4096
    else:
        value = 2048
    if variant == "vanilla":
        value = min(value, 4096)
    value = min(value, total_mb - WINDOWS_COMFORT_MB)
    if java_64bit is False:
        value = min(value, JAVA_32BIT_MAX_MB)
    value = max(value, MIN_RECOMMENDED_MB)
    # Round down to a multiple of 256 MB so the slider lands on a clean step.
    return max(MIN_RECOMMENDED_MB, value - value % 256)


def evaluate_memory(
    memory_mb: int,
    total_mb: Optional[int],
    available_mb: Optional[int],
    java_64bit: Optional[bool] = True,
) -> list[PreflightCheck]:
    """The RAM rules, as pure arithmetic.

    Blocks: below the launcher's minimum; at or above the PC's installed RAM;
    leaving Windows under 1 GB (the PC freezes or Java cannot reserve the heap).
    Warns: leaving Windows under 2 GB; 32-bit Java asked for more than 1.5 GB;
    less RAM free right now than the game is allowed to use.
    """
    checks: list[PreflightCheck] = []
    asked = _gb(memory_mb)

    if memory_mb < launch.MINIMUM_MEMORY_MB:
        return [
            PreflightCheck(
                "memory",
                BLOCK,
                "Too little memory for Minecraft",
                f"Minecraft is set to use only {memory_mb} MB, and it needs at least "
                f"{launch.MINIMUM_MEMORY_MB} MB to start. Click Auto-fix RAM.",
                FIX_AUTO_RAM,
            )
        ]

    if total_mb is None:
        return [
            PreflightCheck(
                "memory",
                WARN,
                "Could not check this PC's memory",
                f"Windows would not say how much memory this PC has, so the {asked} "
                "setting could not be checked. If the game will not start, click "
                "Auto-fix RAM.",
                FIX_AUTO_RAM,
            )
        ]

    installed = _gb(total_mb)
    left = total_mb - memory_mb
    if memory_mb >= total_mb:
        checks.append(
            PreflightCheck(
                "memory",
                BLOCK,
                "Minecraft is set to use more memory than this PC has",
                f"Minecraft is set to use {asked}, but this PC only has {installed} of "
                "memory in total. Click Auto-fix RAM to pick a setting that fits.",
                FIX_AUTO_RAM,
            )
        )
    elif left < WINDOWS_MINIMUM_MB:
        checks.append(
            PreflightCheck(
                "memory",
                BLOCK,
                "Not enough memory left for Windows",
                f"Minecraft is set to use {asked} of this PC's {installed}, leaving "
                f"Windows only {_gb(left)}. The game would fail to start or freeze the "
                "PC. Click Auto-fix RAM.",
                FIX_AUTO_RAM,
            )
        )
    elif left < WINDOWS_COMFORT_MB:
        checks.append(
            PreflightCheck(
                "memory",
                WARN,
                "Memory setting is a bit high for this PC",
                f"Minecraft is set to use {asked} of this PC's {installed}, leaving "
                f"Windows only {_gb(left)}. Things may get slow. Click Auto-fix RAM for "
                "a safer setting.",
                FIX_AUTO_RAM,
            )
        )
    else:
        checks.append(
            PreflightCheck("memory", OK, "Memory", f"Minecraft can use {asked} of {installed}.")
        )

    if java_64bit is False and memory_mb > JAVA_32BIT_MAX_MB:
        checks.append(
            PreflightCheck(
                "memory_java32",
                WARN,
                "This Java can only use 1.5 GB",
                f"The Java on this PC is the 32-bit kind, which cannot use more than "
                f"1.5 GB, but Minecraft is set to {asked}. Click Auto-fix RAM, or click "
                "Repair to download Minecraft's own 64-bit Java.",
                FIX_AUTO_RAM,
            )
        )

    if available_mb is not None and available_mb < memory_mb and not any(
        check.status == BLOCK for check in checks
    ):
        checks.append(
            PreflightCheck(
                "memory_free",
                WARN,
                "Other programs are using a lot of memory",
                f"Only {_gb(available_mb)} of memory is free right now and Minecraft may "
                f"use up to {asked}. Close browsers and other big programs for a smoother "
                "game.",
            )
        )
    return checks


# --------------------------------------------------------------------- Java


@dataclass(frozen=True)
class JavaInfo:
    path: str
    major: Optional[int]
    is_64bit: Optional[bool]
    version_text: str
    error: Optional[str] = None


_JAVA_VERSION_RE = re.compile(r'version\s+"(\d+)(?:\.(\d+))?[^"]*"')


def parse_java_version(output: str) -> tuple[Optional[int], Optional[bool]]:
    """(major, is_64bit) from ``java -version`` output. "1.8.0_51" -> 8."""
    match = _JAVA_VERSION_RE.search(output)
    major: Optional[int] = None
    if match:
        first = int(match.group(1))
        if first == 1 and match.group(2) is not None:
            major = int(match.group(2))
        else:
            major = first
    is_64bit: Optional[bool] = None
    lowered = output.lower()
    if "64-bit" in lowered:
        is_64bit = True
    elif "client vm" in lowered or "server vm" in lowered:
        # HotSpot names the VM "64-Bit Server VM" on 64-bit; anything else is 32-bit.
        is_64bit = False
    return major, is_64bit


def _console_java(path: str) -> str:
    """java.exe beside a javaw.exe: same JVM, but its output can be captured."""
    candidate = Path(path)
    if candidate.name.lower() == "javaw.exe":
        sibling = candidate.with_name("java.exe")
        if sibling.is_file():
            return str(sibling)
    return path


def probe_java(path: str, timeout: float = JAVA_PROBE_TIMEOUT_S, options: Sequence[str] = ()) -> JavaInfo:
    """Run ``java -version`` (no console window) and read what it says."""
    executable = _console_java(path)
    arguments: dict = {
        "capture_output": True,
        "timeout": timeout,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        arguments["creationflags"] = _CREATE_NO_WINDOW
    try:
        completed = subprocess.run([executable, *options, "-version"], **arguments)
    except subprocess.TimeoutExpired:
        return JavaInfo(path, None, None, "", f"did not answer within {int(timeout)} seconds")
    except OSError as exc:
        return JavaInfo(path, None, None, "", f"could not be started ({exc.strerror or exc})")
    text = (completed.stderr or b"").decode("utf-8", "replace") + (
        completed.stdout or b""
    ).decode("utf-8", "replace")
    major, is_64bit = parse_java_version(text)
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    if completed.returncode != 0 or major is None:
        return JavaInfo(
            path, major, is_64bit, first_line, f"exited with code {completed.returncode}"
        )
    return JavaInfo(path, major, is_64bit, first_line)


def _version_numbers(version: str) -> Optional[tuple[int, ...]]:
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", version)
    if not match:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def fallback_java_major(minecraft_version: str) -> Optional[int]:
    """Java needed by a release, for when its JSON cannot be read.

    >= 1.20.5 -> 21, 1.18 - 1.20.4 -> 17, 1.17 -> 16, <= 1.16.5 -> 8. Year-style
    versions (26.1 onwards) need Java 25. None for names that are not version
    numbers (snapshots such as "24w14a"), where only the JSON can tell.
    """
    numbers = _version_numbers(minecraft_version)
    if numbers is None:
        return None
    major, minor = numbers[0], numbers[1]
    patch = numbers[2] if len(numbers) > 2 else 0
    if major >= 26:
        return 25
    if major != 1:
        return None
    if (minor, patch) >= (20, 5):
        return 21
    if minor >= 18:
        return 17
    if minor == 17:
        return 16
    return 8


def required_java_major(version_id: str, game_directory: Path | str) -> Optional[int]:
    """The Java major a version declares (via mll), else :func:`fallback_java_major`.

    Only asks mll when the version JSON is on disk: for anything else mll would
    go to the network, and preflight stays offline.
    """
    path = Path(game_directory).expanduser()
    json_path = path / "versions" / version_id / f"{version_id}.json"
    if json_path.is_file():
        try:
            information = mll.runtime.get_version_runtime_information(version_id, str(path))
        except Exception:  # noqa: BLE001 -- a broken JSON falls back to the table
            information = None
        if information and information.get("javaMajorVersion"):
            return int(information["javaMajorVersion"])
    return fallback_java_major(installer.base_game_version(version_id, path))


def evaluate_java(
    info: Optional[JavaInfo], required_major: Optional[int], minecraft_version: str
) -> PreflightCheck:
    """The Java rule: missing, broken or too old blocks with "repair"."""
    if info is None:
        return PreflightCheck(
            "java",
            BLOCK,
            "Java is missing",
            f"Minecraft {minecraft_version} needs Java to run and none was found. Click "
            "Repair to download the Java that Minecraft uses.",
            FIX_REPAIR,
        )
    if info.error is not None or info.major is None:
        return PreflightCheck(
            "java",
            BLOCK,
            "Java is broken",
            f"The Java Minecraft would use ({info.path}) {info.error or 'did not report a version'}. "
            "Click Repair to download a fresh copy.",
            FIX_REPAIR,
        )
    if required_major is not None and info.major < required_major:
        return PreflightCheck(
            "java",
            BLOCK,
            "Java is too old for this Minecraft version",
            f"Minecraft {minecraft_version} needs Java {required_major}, but the Java it "
            f"would use is Java {info.major}. Click Repair to download the right one.",
            FIX_REPAIR,
        )
    bits = {True: "64-bit", False: "32-bit"}.get(info.is_64bit, "")
    return PreflightCheck(
        "java", OK, "Java", f"Java {info.major}{' ' + bits if bits else ''} is ready."
    )


# ---------------------------------------------------------------- integrity


def _read_json(path: Path) -> tuple[Optional[dict], Optional[str]]:
    """(data, None) or (None, why-not)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"unreadable ({exc.strerror or exc})"
    except ValueError:
        return None, "damaged"
    if not isinstance(data, dict):
        return None, "damaged"
    return data, None


def _maven_path(name: str) -> Path:
    """libraries/ path for a Maven coordinate "group:artifact:version"."""
    parts = name.split("@")[0].split(":")
    group, artifact, version = parts[0], parts[1], parts[2]
    extra = "".join(f"-{part}" for part in parts[3:])
    return Path(*group.split(".")) / artifact / version / f"{artifact}-{version}{extra}.jar"


def _zip_problem(path: Path, expected_size: Optional[int] = None) -> Optional[str]:
    """Why a jar is unusable, or None if it opens as a zip."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"unreadable ({exc.strerror or exc})"
    if size == 0:
        return "empty"
    if expected_size and size != expected_size:
        return "the wrong size"
    try:
        with zipfile.ZipFile(path) as archive:
            if not archive.namelist():
                return "empty"
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        return "damaged"
    return None


def _applies(library: dict) -> bool:
    """Whether its rules let minecraft-launcher-lib download it here. One we can't read is not missed."""
    try:
        return parse_rule_list(library.get("rules") or [], {})
    except (KeyError, TypeError, AttributeError):
        return False


def _library_paths(data: dict) -> list[Path]:
    """Library files the version needs on this PC."""
    paths: list[Path] = []
    for library in data.get("libraries") or []:
        if not isinstance(library, dict) or not _applies(library):
            continue
        artifact = (library.get("downloads") or {}).get("artifact")
        if isinstance(artifact, dict) and artifact.get("path"):
            paths.append(Path(artifact["path"]))
        elif library.get("name") and library["name"].count(":") >= 2 and not library.get(
            "natives"
        ):
            paths.append(_maven_path(library["name"]))
    return paths


def unverified_libraries(profile_id: str, game_directory: Path | str) -> list[Path]:
    """libraries/ paths a profile lists without a checksum, so only a look can tell."""
    path = Path(game_directory).expanduser() / "versions" / profile_id / f"{profile_id}.json"
    data, _ = _read_json(path)
    libraries = [entry for entry in (data or {}).get("libraries") or []
                 if isinstance(entry, dict) and not entry.get("downloads")]
    return _library_paths({"libraries": libraries})


def find_profile_id(
    minecraft_version: str, variant: str, game_directory: Path | str
) -> Optional[str]:
    """The installed profile Play would launch for a version and variant, or None.

    ``variant`` may be any loader in ``loaders.NAMES``. Its profile is found by
    directory name, the one mll's installer gives it, so a damaged JSON still
    turns up here for the integrity check to report.
    """
    versions = Path(game_directory).expanduser() / "versions"
    if variant == "vanilla":
        candidate = minecraft_version
    elif variant == "optimized":
        candidate = installer.optimized_profile_id(minecraft_version)
    else:
        try:
            names = sorted(entry.name for entry in versions.iterdir() if entry.is_dir())
        except OSError:
            return None
        matches = [name for name in names if loaders.of_profile(name) == variant
                   and _is_for(name, variant, minecraft_version, game_directory)]
        return max(matches, key=lambda name: loaders.profile_order(name, minecraft_version)) if matches else None
    return candidate if (versions / candidate).is_dir() else None


def _is_for(profile_id: str, kind: str, minecraft_version: str, game_directory: Path | str) -> bool:
    if kind == "forge":
        return profile_id.startswith(f"{minecraft_version}-forge-")
    if kind == "neoforge":  # Only its version file says which Minecraft it is for.
        return installer.base_game_version(profile_id, game_directory) == minecraft_version
    return profile_id.endswith(f"-{minecraft_version}")


def loader_version(profile_id: str, game_directory: Path | str) -> Optional[str]:
    """The version of the mod loader a profile uses, from its JSON or its name."""
    kind = loaders.of_profile(profile_id)
    if kind == "neoforge":
        return profile_id.removeprefix("neoforge-")
    if kind == "forge":
        return profile_id.split("-forge-", 1)[1]
    path = Path(game_directory).expanduser() / "versions" / profile_id / f"{profile_id}.json"
    data, _ = _read_json(path)
    if data is not None:
        for library in data.get("libraries") or []:
            name = library.get("name", "") if isinstance(library, dict) else ""
            for library in loaders.LIBRARIES.values():
                if name.startswith(library):
                    return name[len(library):]
        jar = data.get("jar")
        if isinstance(jar, str) and jar != profile_id and loaders.of_profile(jar):
            return loader_version(jar, game_directory)
    if kind:
        base = installer.base_game_version(profile_id, game_directory)
        rest = profile_id[len(f"{kind}-loader-"):]
        if base != profile_id and rest.endswith(f"-{base}"):
            return rest[: -len(base) - 1]
        # JSON unreadable: the loader number is everything up to the first "-".
        return rest.split("-", 1)[0] or None
    return None


def _forge_problems(kind: str, profile_id: str, libraries: Path, base: str) -> list[str]:
    """Forge and NeoForge build part of the game on this PC while they install.

    Nothing on the internet lists those files, so what is checked is that they
    are there and whole. Repair runs the installer again, which builds them anew.
    """
    if kind == "neoforge":
        folder = libraries / "net" / "neoforged" / "neoforge" / profile_id.removeprefix("neoforge-")
    else:
        minecraft, version = profile_id.split("-forge-", 1)
        folder = libraries / "net" / "minecraftforge" / "forge" / f"{minecraft}-{version}"
    try:
        jars = [path for path in folder.iterdir() if path.suffix == ".jar"]
    except OSError:
        jars = []
    if not jars:
        return [f"{loaders.label(kind)} itself is missing"]
    built = libraries / "net" / "minecraft" / "client"
    jars += [path for path in built.glob(f"{base}-*/*.jar")] if base else []
    damaged = sorted(path.name for path in jars if _zip_problem(path))
    return [f"{len(damaged)} {loaders.label(kind)} file(s) are damaged ({', '.join(damaged[:3])})"] if damaged else []


def integrity_problems(profile_id: str, game_directory: Path | str) -> list[str]:
    """Plain-English list of what is missing or damaged for a profile. Empty = fine.

    A light sanity check of what is already on disk, not a re-download: the
    version JSON (and the one it inherits from) parses, the client jar is a
    real zip of the expected size, rule-free libraries and the asset index and
    its objects exist, and the mod loader is there.
    """
    root = Path(game_directory).expanduser()
    versions = root / "versions"
    problems: list[str] = []

    data, why = _read_json(versions / profile_id / f"{profile_id}.json")
    if data is None:
        return [f"the version file for {profile_id} is {why}"]

    parent: Optional[dict] = None
    parent_id = data.get("inheritsFrom")
    if parent_id:
        parent, why = _read_json(versions / parent_id / f"{parent_id}.json")
        if parent is None:
            return [f"the version file for Minecraft {parent_id} is {why}"]

    # The jar a launch puts on the classpath: versions/<jar or id>/<...>.jar.
    jar_id = data.get("jar") or profile_id
    if jar_id != profile_id:
        jar_data, why = _read_json(versions / jar_id / f"{jar_id}.json")
        if jar_data is None:
            problems.append(f"the version file for {jar_id} is {why}")
    client = ((parent or data).get("downloads") or {}).get("client") or {}
    expected_size = client.get("size") if isinstance(client.get("size"), int) else None
    jar_path = versions / jar_id / f"{jar_id}.jar"
    jar_problem = _zip_problem(jar_path, expected_size)
    if jar_problem:
        problems.append(f"the game file {jar_path.name} is {jar_problem}")

    libraries = root / "libraries"
    missing_libraries = [
        rel
        for rel in _library_paths(data) + (_library_paths(parent) if parent else [])
        if not (libraries / rel).is_file()
    ]
    if missing_libraries:
        names = ", ".join(sorted({path.name for path in missing_libraries})[:3])
        more = len(missing_libraries) - 3
        problems.append(
            f"{len(missing_libraries)} library file(s) are missing ({names}"
            f"{f' and {more} more' if more > 0 else ''})"
        )

    else:
        damaged = sorted(
            rel.name for rel in unverified_libraries(profile_id, root)
            if not rel.name.startswith(("fabric-loader-", "quilt-loader-")) and _zip_problem(libraries / rel)
        )  # The loader has its own message below.
        if damaged:
            problems.append(f"{len(damaged)} library file(s) are damaged ({', '.join(damaged[:3])})")

    own = loaders.of_profile(profile_id)
    kind = own or loaders.of_profile(data.get("jar", ""))
    if kind in ("forge", "neoforge"):
        problems.extend(_forge_problems(kind, profile_id, libraries, parent_id or ""))
    elif kind:
        loader_profile = data if own else None
        if loader_profile is None:
            loader_profile, why = _read_json(versions / jar_id / f"{jar_id}.json")
        loader = None
        for library in (loader_profile or {}).get("libraries") or []:
            name = library.get("name", "") if isinstance(library, dict) else ""
            if name.startswith(loaders.LIBRARIES[kind]):
                loader = name
        if loader_profile is not None and loader is None:
            problems.append(f"the {loaders.label(kind)} version file does not list the {loaders.label(kind)} loader")
        elif loader is not None:
            loader_problem = _zip_problem(libraries / _maven_path(loader))
            if loader_problem and not any("library file" in p for p in problems):
                problems.append(f"the {loaders.label(kind)} loader is {loader_problem}")

    assets_id = (parent or data).get("assets") or (
        ((parent or data).get("assetIndex") or {}).get("id")
    )
    if assets_id:
        index, why = _read_json(root / "assets" / "indexes" / f"{assets_id}.json")
        if index is None:
            problems.append(f"the sound and texture index is {why}")
        else:
            objects = root / "assets" / "objects"
            hashes = {
                entry.get("hash", "")
                for entry in (index.get("objects") or {}).values()
                if isinstance(entry, dict)
            }
            missing = sum(
                1 for digest in hashes if digest and not (objects / digest[:2] / digest).is_file()
            )
            if missing:
                problems.append(f"{missing} sound or texture file(s) are missing")
    return problems


def check_install(
    profile_id: Optional[str], minecraft_version: str, game_directory: Path | str
) -> PreflightCheck:
    if profile_id is None:
        return PreflightCheck(
            "install",
            OK,
            "Game files",
            f"Minecraft {minecraft_version} is not installed yet; it will be downloaded "
            "when you press Play.",
        )
    problems = integrity_problems(profile_id, game_directory)
    if not problems:
        return PreflightCheck("install", OK, "Game files", f"{profile_id} looks complete.")
    listed = "; ".join(problems)
    return PreflightCheck(
        "install",
        BLOCK,
        "Some game files are missing or damaged",
        f"Minecraft {minecraft_version} cannot start because {listed}. Click Repair to "
        "download the missing pieces. Your worlds and settings are not touched.",
        FIX_REPAIR,
    )


# --------------------------------------------------------------------- run


def evaluate_missing_mods(missing: Sequence[dependencies.MissingMod]) -> PreflightCheck:
    """A warning, not a block: a mod can ask for more than it needs, and the loader has the last word."""
    named = []
    for entry in missing[:6]:
        by = ", ".join(entry.needed_by[:3]) + (f" and {len(entry.needed_by) - 3} more" if len(entry.needed_by) > 3 else "")
        named.append(f"{entry.mod_id} (needed by {by})")
    more = f" and {len(missing) - 6} more" if len(missing) > 6 else ""
    return PreflightCheck(
        "missing_mods", WARN, "Missing mods" if len(missing) > 1 else "Missing mod",
        f"Not installed: {', '.join(named)}{more}. Minecraft will most likely refuse to start without "
        + ("them." if len(missing) > 1 else "it."), "install_missing",
    )


def run_preflight(
    game_directory: Path | str,
    version_id: str,
    variant: str,
    memory_mb: int,
    instance_directory: Path | str,
    java_executable: Optional[str] = None,
    memory: Optional[tuple[int, int]] = None,
) -> PreflightResult:
    """Run every check for one Play press. Never raises for what it finds.

    ``version_id`` is the Minecraft version from the version menu ("1.21.1")
    or an installed profile ID ("fabric-loader-0.16.5-1.21.1"); ``variant`` is
    "vanilla", "fabric" or "optimized". ``java_executable`` overrides the Java
    the launch would find (pass the same one if the launch is given one).
    ``memory`` lets a caller (or test) supply (total_mb, available_mb).
    """
    game = Path(game_directory).expanduser()
    minecraft_version = installer.base_game_version(version_id, game)
    if minecraft_version != version_id:
        profile_id: Optional[str] = version_id
    else:
        profile_id = find_profile_id(minecraft_version, variant, game)

    result = PreflightResult(profile_id=profile_id)
    result.checks.extend(check_disk(game, instance_directory))

    # Java first, so the RAM rules know whether it is 32-bit.
    java_info: Optional[JavaInfo] = None
    if profile_id is None:
        java_check = PreflightCheck(
            "java",
            OK,
            "Java",
            "Minecraft's own Java will be downloaded along with the game.",
        )
    else:
        java_path = java_executable or installer.find_java_executable(game, profile_id)
        result.java_path = java_path
        if java_path is not None:
            java_info = probe_java(java_path)
        java_check = evaluate_java(
            java_info, required_java_major(profile_id, game), minecraft_version
        )

    status = memory if memory is not None else memory_status()
    total_mb, available_mb = status if status else (None, None)
    is_64bit = java_info.is_64bit if java_info and java_info.error is None else True
    result.checks.extend(evaluate_memory(memory_mb, total_mb, available_mb, is_64bit))
    result.recommended_memory_mb = recommended_memory_mb(
        total_mb or 4096, variant, is_64bit
    )
    result.checks.append(java_check)
    result.checks.append(check_install(profile_id, minecraft_version, game))
    loader = "fabric" if variant == "optimized" else variant
    if variant != "vanilla":
        pair = mods.blocking_pair(instance_directory, loader)
        if pair:
            if set(pair) == {"sodium", "vulkanmod"}:
                detail = "Sodium and VulkanMod cannot run together. Disable VulkanMod in Mods to keep Sodium, then press Play again."
            else:
                detail = f"{pair[0]} and {pair[1]} cannot run together. Disable one in Mods, then press Play again."
            result.checks.append(PreflightCheck("mods", BLOCK, "Incompatible mods", detail, "open_mods"))
        missing = dependencies.missing_mods(instance_directory, loader)
        if missing:
            result.checks.append(evaluate_missing_mods(missing))
    return result


def summarize(checks: Sequence[PreflightCheck]) -> str:
    """One line per check, for logs and the support bundle."""
    return "\n".join(f"[{check.status.upper():5}] {check.title}: {check.detail}" for check in checks)
