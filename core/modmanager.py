"""Per-instance mod management: list, enable/disable, delete and update mods.

Works on one instance directory at a time -- the folder whose ``mods/`` the game
reads (``<game>/maestro-instances/<version>`` and friends). Enabled mods are
``*.jar``; disabled ones are ``*.jar.disabled``, the convention Prism, MultiMC
and the Modrinth app share, so Fabric skips them and other launchers agree.

Talks to Modrinth through ``core.mods``' session (same User-Agent, same error
handling) and nothing else. No GUI imports.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import random
import threading
import time
from collections import OrderedDict
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from core import disk, net
from core.installer import Progress, ProgressCallback
from core.mods import (
    CHUNK_SIZE,
    TIMEOUT,
    ModError,
    ModUnavailable,
    _api_get,
    _api_post,
    _get_session,
    _safe_filename,
)

MODS_DIRNAME = "mods"
ENABLED_SUFFIX = ".jar"
DISABLED_SUFFIX = ".jar.disabled"

# Old jars replaced by an update wait here (not ending in .jar, and in a
# subfolder Fabric never scans) until they are in the Recycle Bin.
REPLACED_DIRNAME = ".maestro-replaced"

# An icon bigger than this is not worth inlining into the GUI as a data: URL.
ICON_MAX_BYTES = 64 * 1024
ICON_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}

# Lookup states for InstalledMod.modrinth_status.
IDENTIFIED = "identified"
UNKNOWN = "unknown"  # Modrinth answered and does not know this file.
UNREACHABLE = "unreachable"  # Modrinth could not be asked.
NOT_CHECKED = "not_checked"  # list_mods(identify=False).

# Update states for ModUpdate.status.
UPDATE_AVAILABLE = "update_available"
UP_TO_DATE = "up_to_date"
UNTRACKED = "untracked"

DOWNLOAD_ATTEMPTS = 5


class ModManagerError(RuntimeError):
    """Something a person should be told about, already in plain English."""


class ModManagerUnavailable(ModManagerError):
    """Modrinth or the download server could not be reached; worth retrying later."""


class ModManagerCancelled(ModManagerError):
    """The caller set the cancel event."""


@dataclass(frozen=True)
class InstalledMod:
    """One jar in an instance's mods folder."""

    file_name: str
    enabled: bool
    size: int
    sha1: str
    sha512: str
    mod_id: str = ""
    name: str = ""
    version: str = ""
    description: str = ""
    icon_data_url: Optional[str] = None
    project_id: Optional[str] = None
    project_title: Optional[str] = None
    project_icon_url: Optional[str] = None
    modrinth_version_id: Optional[str] = None
    modrinth_version_number: Optional[str] = None
    modrinth_status: str = NOT_CHECKED

    @property
    def identified(self) -> bool:
        return self.modrinth_status == IDENTIFIED

    @property
    def display_name(self) -> str:
        return self.project_title or self.name or self.file_name


@dataclass(frozen=True)
class ModUpdate:
    """What Modrinth says about one installed mod's newest compatible build."""

    file_name: str
    enabled: bool
    status: str
    sha512: str
    project_id: Optional[str] = None
    current_version_id: Optional[str] = None
    new_version_id: Optional[str] = None
    new_version_number: Optional[str] = None
    new_file_name: Optional[str] = None
    new_file_url: Optional[str] = None
    new_file_sha512: Optional[str] = None
    new_file_sha1: Optional[str] = None
    new_file_size: int = 0

    @property
    def update_available(self) -> bool:
        return self.status == UPDATE_AVAILABLE


@dataclass
class UpdateSummary:
    """What update_all did, file name by file name."""

    updated: list[tuple[str, str]] = field(default_factory=list)  # (old name, new name)
    up_to_date: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # untracked, or cancelled before reached
    failed: list[tuple[str, str]] = field(default_factory=list)  # (name, plain message)
    cancelled: bool = False


# --------------------------------------------------------------------------- paths


def mods_directory(instance_directory: Path | str) -> Path:
    """The mods folder of an instance (not created)."""
    return Path(instance_directory).expanduser() / MODS_DIRNAME


def _is_mod_file_name(name: str) -> bool:
    lower = name.lower()
    return lower.endswith(ENABLED_SUFFIX) or lower.endswith(DISABLED_SUFFIX)


def _is_enabled_name(name: str) -> bool:
    return name.lower().endswith(ENABLED_SUFFIX)


def _mod_path(instance_directory: Path | str, file_name: str) -> Path:
    """Resolve a mod file name to its path, refusing anything outside mods/.

    ``file_name`` must be a bare file name as list_mods reports it -- no folders,
    no drive, no '..' -- ending in .jar or .jar.disabled.
    """
    if not isinstance(file_name, str) or not file_name or "\x00" in file_name:
        raise ModManagerError("That isn't a valid mod file name.")
    if any(sep in file_name for sep in ("/", "\\", ":")) or file_name in (".", ".."):
        raise ModManagerError(f"'{file_name}' isn't a file in the mods folder.")
    if not _is_mod_file_name(file_name):
        raise ModManagerError(f"'{file_name}' isn't a mod (.jar) file.")
    folder = mods_directory(instance_directory).resolve()
    path = (folder / file_name).resolve()
    if path.parent != folder:
        raise ModManagerError(f"'{file_name}' isn't a file in the mods folder.")
    return folder / file_name


# --------------------------------------------------------------------------- hashing / metadata


def _hashes(path: Path) -> tuple[str, str]:
    sha1 = hashlib.sha1()
    sha512 = hashlib.sha512()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            sha1.update(chunk)
            sha512.update(chunk)
    return sha1.hexdigest(), sha512.hexdigest()


# What a jar holds, so a big mods folder is read once and not at every switch.
_facts: "OrderedDict[tuple, tuple[str, str, dict[str, Any]]]" = OrderedDict()
_facts_lock = threading.Lock()
FACTS_KEPT = 1000


def _jar_facts(path: Path, info: os.stat_result) -> tuple[str, str, dict[str, Any]]:
    """``(sha1, sha512, metadata)``, remembered for as long as the file is the same one."""
    key = (str(path).removesuffix(".disabled"), info.st_ino, info.st_size, info.st_mtime_ns)
    with _facts_lock:
        if key in _facts:
            _facts.move_to_end(key)
            return _facts[key]
    facts = (*_hashes(path), _read_jar_metadata(path))
    after = path.stat()
    if (after.st_ino, after.st_size, after.st_mtime_ns) == key[1:]:
        with _facts_lock:
            _facts[key] = facts
            while len(_facts) > FACTS_KEPT:
                _facts.popitem(last=False)
    return facts


def _pick_icon_path(icon: Any) -> Optional[str]:
    if isinstance(icon, str):
        return icon
    if isinstance(icon, dict) and icon:
        sized: list[tuple[int, str]] = []
        for key, value in icon.items():
            try:
                sized.append((int(key), str(value)))
            except (TypeError, ValueError):
                continue
        if not sized:
            return None
        sized.sort()
        # Smallest one that still looks sharp in a list row, else the biggest.
        for size, value in sized:
            if size >= 64:
                return value
        return sized[-1][1]
    return None


def _read_jar_metadata(path: Path) -> dict[str, Any]:
    """name/version/description/id/icon from fabric.mod.json; {} if unreadable."""
    try:
        with zipfile.ZipFile(path) as archive:
            try:
                raw = archive.read("fabric.mod.json").decode("utf-8", errors="replace")
            except KeyError:
                return {}
            try:
                # strict=False tolerates raw control characters some mods ship.
                data = json.loads(raw, strict=False)
            except ValueError:
                return {}
            if not isinstance(data, dict):
                return {}
            result: dict[str, Any] = {
                "mod_id": str(data.get("id") or ""),
                "name": str(data.get("name") or ""),
                "version": str(data.get("version") or ""),
                "description": str(data.get("description") or ""),
            }
            icon_path = _pick_icon_path(data.get("icon"))
            if icon_path:
                icon_path = icon_path.lstrip("/")
                mime = ICON_MIME.get(Path(icon_path).suffix.lower())
                try:
                    info = archive.getinfo(icon_path)
                except KeyError:
                    info = None
                if mime and info is not None and info.file_size <= ICON_MAX_BYTES:
                    blob = archive.read(info)
                    if len(blob) <= ICON_MAX_BYTES:
                        encoded = base64.b64encode(blob).decode("ascii")
                        result["icon_data_url"] = f"data:{mime};base64,{encoded}"
            return result
    except (OSError, zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError):
        # RuntimeError: encrypted entry; NotImplementedError: odd compression.
        return {}


# --------------------------------------------------------------------------- Modrinth


def _plain_modrinth_error(exc: ModError) -> ModManagerError:
    if isinstance(exc, ModUnavailable):
        if "rate limit" in str(exc).lower():
            return ModManagerUnavailable(
                "Modrinth is asking us to slow down. Wait a minute and try again."
            )
        return ModManagerUnavailable(
            f"Couldn't reach Modrinth. {net.explain(exc)}"
        )
    return ModManagerError(f"Modrinth refused the request: {exc}")


def _lookup_versions(sha512s: list[str], sha1s: list[str]) -> tuple[dict[str, dict], str]:
    """One POST /version_files. Returns (hash -> version, algorithm used).

    Tries sha512 first; only when Modrinth rejects that request outright (not
    when it is unreachable) does it ask again by sha1.
    """
    try:
        payload = _api_post("/version_files", {"hashes": sha512s, "algorithm": "sha512"})
        algorithm = "sha512"
    except ModUnavailable:
        raise
    except ModError:
        payload = _api_post("/version_files", {"hashes": sha1s, "algorithm": "sha1"})
        algorithm = "sha1"
    if not isinstance(payload, dict):
        raise ModUnavailable("Modrinth sent an unexpected answer to a file lookup.")
    return {str(k): v for k, v in payload.items() if isinstance(v, dict)}, algorithm


def _lookup_projects(project_ids: list[str]) -> dict[str, dict]:
    if not project_ids:
        return {}
    payload = _api_get("/projects", {"ids": json.dumps(project_ids)})
    if not isinstance(payload, list):
        return {}
    return {str(p["id"]): p for p in payload if isinstance(p, dict) and p.get("id")}


# --------------------------------------------------------------------------- listing


def _scan(instance_directory: Path | str) -> list[Path]:
    folder = mods_directory(instance_directory)
    if not folder.is_dir():
        return []
    try:
        entries = list(folder.iterdir())
    except OSError as exc:
        raise ModManagerError(f"Couldn't read the mods folder {folder}. {disk.explain(exc)}") from exc
    return sorted(
        (p for p in entries if p.is_file() and _is_mod_file_name(p.name)),
        key=lambda p: p.name.lower(),
    )


# Modrinth's answers by sha512. Which mod a file is never changes, so turning one
# mod off does not have to ask about the other 299 again.
_identified: dict[str, tuple[float, Optional[dict], Optional[dict]]] = {}
IDENTIFIED_FOR_SECONDS = 600.0


def _identify(rows: list[dict[str, Any]]) -> tuple[dict[str, dict], dict[str, dict]]:
    """``({sha512: version}, {project id: project})`` for these files."""
    now = time.monotonic()
    known = {digest: entry for digest, entry in list(_identified.items()) if now - entry[0] < IDENTIFIED_FOR_SECONDS}
    missing = [row for row in rows if row["sha512"] not in known]
    if missing:
        found, algorithm = _lookup_versions([r["sha512"] for r in missing], [r["sha1"] for r in missing])
        ids = sorted({str(v["project_id"]) for v in found.values() if v.get("project_id")})
        titled = True
        try:
            projects = _lookup_projects(ids)
        except ModError:
            projects, titled = {}, False  # titles are a nicety; the identification stands
        for row in missing:
            version = found.get(row[algorithm])
            project = projects.get(str(version.get("project_id"))) if version else None
            known[row["sha512"]] = (now if titled else float("-inf"), version, project)
    _identified.clear()
    _identified.update(entry for entry in list(known.items())[-FACTS_KEPT:] if entry[1][0] > 0)
    answers = [known[row["sha512"]] for row in rows]
    return (
        {row["sha512"]: version for row, (_, version, _project) in zip(rows, answers) if version},
        {str(version["project_id"]): project for _, version, project in answers if version and project},
    )


def list_mods(instance_directory: Path | str, identify: bool = True) -> list[InstalledMod]:
    """Every mod in the instance's mods folder, enabled and disabled.

    With ``identify`` (the default) the files are looked up on Modrinth in one
    request, plus one for project titles and icons. If Modrinth can't be
    reached the list still comes back, every mod marked ``unreachable``; see
    :func:`modrinth_unreachable`. Mods Modrinth doesn't know are ``unknown``.
    """
    rows: list[dict[str, Any]] = []
    for path in _scan(instance_directory):
        try:
            info = path.stat()
            sha1, sha512, metadata = _jar_facts(path, info)
        except OSError:
            # Vanished or locked between the scan and now; list what we can.
            continue
        row: dict[str, Any] = {
            "file_name": path.name,
            "enabled": _is_enabled_name(path.name),
            "size": info.st_size,
            "sha1": sha1,
            "sha512": sha512,
        }
        row.update(metadata)
        rows.append(row)

    if identify and rows:
        try:
            versions, projects = _identify(rows)
        except ModError:
            # Offline, rate limited, or Modrinth refused both lookups: the
            # listing itself must still work, so mark and carry on.
            for row in rows:
                row["modrinth_status"] = UNREACHABLE
        else:
            for row in rows:
                version = versions.get(row["sha512"])
                if not version or not version.get("project_id"):
                    row["modrinth_status"] = UNKNOWN
                    continue
                project_id = str(version["project_id"])
                project = projects.get(project_id, {})
                row.update(
                    modrinth_status=IDENTIFIED,
                    project_id=project_id,
                    project_title=project.get("title") or None,
                    project_icon_url=project.get("icon_url") or None,
                    modrinth_version_id=str(version.get("id") or "") or None,
                    modrinth_version_number=str(version.get("version_number") or "") or None,
                )

    mods = [InstalledMod(**row) for row in rows]
    mods.sort(key=lambda m: m.display_name.lower())
    return mods


def modrinth_unreachable(mods: list[InstalledMod]) -> bool:
    """True when list_mods could not ask Modrinth about these mods."""
    return any(m.modrinth_status == UNREACHABLE for m in mods)


# --------------------------------------------------------------------------- enable / disable


def _locked_message(name: str) -> str:
    return (
        f"Couldn't change '{name}' because another program is using it. "
        "Close Minecraft first, then try again."
    )


def set_enabled(instance_directory: Path | str, file_name: str, enabled: bool) -> str:
    """Enable (``.jar``) or disable (``.jar.disabled``) a mod. Returns its new file name.

    Already in the wanted state: nothing happens and the name comes back as-is.
    If a file with the target name already exists, nothing is renamed or
    deleted -- a ModManagerError explains which two files clash.
    """
    path = _mod_path(instance_directory, file_name)
    if not path.is_file():
        raise ModManagerError(f"'{file_name}' is no longer in the mods folder.")

    currently_enabled = _is_enabled_name(file_name)
    if currently_enabled == enabled:
        return file_name

    if enabled:
        new_name = file_name[: -len(".disabled")]
    else:
        new_name = file_name + ".disabled"
    target = path.with_name(new_name)

    if target.exists():
        state = "enabled" if enabled else "disabled"
        raise ModManagerError(
            f"Can't turn '{file_name}' {'on' if enabled else 'off'}: there is already an "
            f"{state} copy named '{new_name}' in the mods folder. Delete one of the two "
            "and try again."
        )
    try:
        # os.rename (not replace) refuses to overwrite on Windows, so a file
        # appearing between the check and here is never clobbered.
        disk.rename(path, target)
    except FileExistsError as exc:
        raise ModManagerError(
            f"Can't rename '{file_name}': '{new_name}' already exists in the mods folder."
        ) from exc
    except PermissionError as exc:
        raise ModManagerError(_locked_message(file_name)) from exc
    except OSError as exc:
        raise ModManagerError(f"Couldn't rename '{file_name}'. {disk.explain(exc)}") from exc
    return new_name


# --------------------------------------------------------------------------- delete


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


_FO_DELETE = 0x0003
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400


def _recycle(path: Path) -> bool:
    """Send one file to the Recycle Bin. True if it is gone afterwards."""
    if os.name != "nt":
        return False
    try:
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = _FO_DELETE
    # pFrom is a list of NUL-terminated paths ending in an extra NUL; ctypes adds one.
    op.pFrom = str(path.resolve()) + "\0"
    op.pTo = None
    op.fFlags = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI
    try:
        result = shell32.SHFileOperationW(ctypes.byref(op))
    except OSError:
        return False
    return result == 0 and not op.fAnyOperationsAborted and not path.exists()


def _remove(path: Path, use_recycle_bin: bool) -> bool:
    """Recycle, else unlink. Returns True if it went to the Recycle Bin."""
    if use_recycle_bin and _recycle(path):
        return True
    path.unlink()
    return False


def delete_mod(
    instance_directory: Path | str, file_name: str, use_recycle_bin: bool = True
) -> bool:
    """Remove a mod. Returns True if it went to the Recycle Bin, False if deleted outright.

    ``file_name`` must be a plain name from list_mods; anything that would reach
    outside the mods folder is refused.
    """
    path = _mod_path(instance_directory, file_name)
    if not path.is_file():
        raise ModManagerError(f"'{file_name}' is no longer in the mods folder.")
    try:
        return _remove(path, use_recycle_bin)
    except PermissionError as exc:
        raise ModManagerError(_locked_message(file_name)) from exc
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ModManagerError(f"Couldn't delete '{file_name}'. {disk.explain(exc)}") from exc


# --------------------------------------------------------------------------- downloads (shared with core.mrpack)

_thread_sessions = threading.local()


def _session() -> requests.Session:
    """A session per thread, same headers as core.mods' (requests sessions aren't thread-safe)."""
    if threading.current_thread() is threading.main_thread():
        return _get_session()
    session = getattr(_thread_sessions, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(_get_session().headers)
        _thread_sessions.session = session
    return session


class _Transient(Exception):
    pass


def download_verified(
    url: str,
    destination: Path,
    sha512: Optional[str] = None,
    sha1: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    on_bytes: Optional[Callable[[int, int], None]] = None,
    attempts: int = DOWNLOAD_ATTEMPTS,
) -> None:
    """Download ``url`` to ``destination`` and verify it (sha512, else sha1).

    Writes to ``destination`` directly; callers pass a temporary name and move
    it into place themselves. Transient failures (network, 429, 5xx) are
    retried with backoff. On any failure the partial file is removed and
    ModManagerError / ModManagerUnavailable / ModManagerCancelled is raised.
    """
    if not sha512 and not sha1:
        raise ModManagerError(f"Refusing to download {url}: no checksum to verify it with.")
    last_error = ""
    failure: Optional[BaseException] = None
    rate_limited = False
    for attempt in range(max(1, attempts)):
        if cancel_event is not None and cancel_event.is_set():
            raise ModManagerCancelled("Cancelled.")
        if attempt:
            pause = min(12.0, 1.5 * (2 ** (attempt - 1))) + random.random() * 0.5
            if cancel_event is None:
                time.sleep(pause)
            elif cancel_event.wait(pause):
                raise ModManagerCancelled("Cancelled.")
        digest = hashlib.sha512() if sha512 else hashlib.sha1()
        written = 0
        try:
            try:
                with _session().get(url, stream=True, timeout=TIMEOUT) as response:
                    if response.status_code == 429:
                        rate_limited = True
                        wait = response.headers.get("Retry-After") or response.headers.get(
                            "X-Ratelimit-Reset"
                        )
                        try:
                            time.sleep(min(10.0, float(wait or 2)))
                        except ValueError:
                            time.sleep(2)
                        raise _Transient("rate limited")
                    if response.status_code >= 500:
                        raise _Transient(f"HTTP {response.status_code}")
                    if not response.ok:
                        raise ModManagerError(
                            f"The download server answered {response.status_code} for {url}."
                        )
                    page = net.is_web_page(response)
                    total = int(response.headers.get("Content-Length") or 0)
                    with destination.open("wb") as handle:
                        for chunk in response.iter_content(CHUNK_SIZE):
                            if cancel_event is not None and cancel_event.is_set():
                                raise ModManagerCancelled("Cancelled.")
                            if not chunk:
                                continue
                            handle.write(chunk)
                            digest.update(chunk)
                            written += len(chunk)
                            if on_bytes:
                                on_bytes(written, total)
            except requests.RequestException as exc:
                raise _Transient(str(exc)) from exc
        except _Transient as exc:
            destination.unlink(missing_ok=True)
            last_error, failure = str(exc), exc
            continue
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise ModManagerError(
                f"Couldn't save {destination.name}. {disk.explain(exc)}"
            ) from exc
        except BaseException:
            destination.unlink(missing_ok=True)
            raise

        expected = sha512 or sha1
        if digest.hexdigest().lower() != str(expected).lower():
            destination.unlink(missing_ok=True)
            if page:
                raise ModManagerUnavailable(f"Couldn't download a file. {net.explain(net.WebPage())}")
            last_error = "checksum mismatch"
            continue
        return

    if rate_limited:
        raise ModManagerUnavailable(
            "The download server is asking us to slow down. Wait a minute and try again."
        )
    if last_error == "checksum mismatch":
        raise ModManagerError(
            f"{destination.name.removesuffix('.part')} kept arriving damaged "
            "(checksum didn't match). Try again later."
        )
    raise ModManagerUnavailable(
        f"Couldn't download a file. {net.explain(failure)}"
    ) from failure


# --------------------------------------------------------------------------- updates


# Which release channels a mod may move to, by the channel it is on now. A
# stable build never turns into a beta by itself.
_CHANNELS = {
    "release": ("release",),
    "beta": ("release", "beta"),
    "alpha": ("release", "beta", "alpha"),
}


def _newest_versions(
    current: dict[str, dict], hashes: list[str], minecraft_version: str, loader: str, allow_prerelease: bool,
) -> dict[str, dict]:
    """hash -> the version Modrinth offers for it, staying on its channel."""
    groups: dict[tuple[str, ...], list[str]] = {}
    for sha512 in hashes:
        kind = "alpha" if allow_prerelease else str(current.get(sha512, {}).get("version_type"))
        groups.setdefault(_CHANNELS.get(kind, _CHANNELS["release"]), []).append(sha512)
    offered: dict[str, dict] = {}
    for channels, group in groups.items():
        payload = _api_post("/version_files/update", {
            "hashes": group,
            "algorithm": "sha512",
            "loaders": [loader],
            "game_versions": [minecraft_version],
            "version_types": list(channels),
        })
        if not isinstance(payload, dict):
            raise ModUnavailable("Modrinth sent an unexpected answer to an update check.")
        # Checked here too: a server that ignored version_types must not be
        # what turns a stable mod into a beta.
        offered.update({str(key): version for key, version in payload.items()
                        if isinstance(version, dict) and version.get("version_type") in channels})
    return offered


def _is_older(offered: dict, current: Optional[dict], minecraft_version: str) -> bool:
    """True when taking ``offered`` would go back in time. A build that is not
    for this Minecraft version is worth replacing even by an older one."""
    if not current or minecraft_version not in (current.get("game_versions") or ()):
        return False
    return str(offered.get("date_published") or "") < str(current.get("date_published") or "")


def check_updates(
    instance_directory: Path | str, minecraft_version: str, loader: str = "fabric",
    allow_prerelease: bool = False,
) -> list[ModUpdate]:
    """Ask Modrinth for the newest compatible build of every mod.

    Each mod comes back as ``update_available`` (with the new file's details),
    ``up_to_date``, or ``untracked`` (not from Modrinth, or no build for this
    Minecraft version and loader). A stable build is only ever offered stable
    ones, and a beta also betas, unless ``allow_prerelease``. Raises
    ModManagerUnavailable when offline.
    """
    files: list[tuple[Path, str]] = []
    for path in _scan(instance_directory):
        try:
            files.append((path, _jar_facts(path, path.stat())[1]))
        except OSError:
            continue
    if not files:
        return []

    hashes = sorted({sha for _, sha in files})
    try:
        current = _api_post("/version_files", {"hashes": hashes, "algorithm": "sha512"})
        if not isinstance(current, dict):
            raise ModUnavailable("Modrinth sent an unexpected answer to a file lookup.")
        current = {str(key): version for key, version in current.items() if isinstance(version, dict)}
        # Asking about files Modrinth does not know would answer nothing.
        known = [sha for sha in hashes if sha in current]
        payload = _newest_versions(current, known, minecraft_version, loader, allow_prerelease)
    except ModError as exc:
        raise _plain_modrinth_error(exc) from exc

    results: list[ModUpdate] = []
    for path, sha512 in files:
        enabled = _is_enabled_name(path.name)
        installed = current.get(sha512)
        version = payload.get(sha512)
        if version is None:
            # Right for this game and loader, with nothing on its own channel
            # to move to, is up to date.
            fits = installed is not None and minecraft_version in (installed.get("game_versions") or ()) and (
                loader in (installed.get("loaders") or ()))
            results.append(ModUpdate(
                path.name, enabled, UP_TO_DATE if fits else UNTRACKED, sha512,
                project_id=str(installed.get("project_id") or "") or None if fits else None,
                current_version_id=str(installed.get("id") or "") or None if fits else None,
            ))
            continue
        version_files = [f for f in (version.get("files") or []) if isinstance(f, dict)]
        primary = next((f for f in version_files if f.get("primary")), None) or (
            version_files[0] if version_files else None
        )
        project_id = str(version.get("project_id") or "") or None
        same = any(
            str((f.get("hashes") or {}).get("sha512", "")).lower() == sha512
            for f in version_files
        )
        if same or primary is None or not primary.get("url") or _is_older(version, installed, minecraft_version):
            results.append(
                ModUpdate(
                    path.name,
                    enabled,
                    UP_TO_DATE,
                    sha512,
                    project_id=project_id,
                    current_version_id=str((installed or version).get("id") or "") or None,
                )
            )
            continue
        hashes = primary.get("hashes") or {}
        try:
            new_name = _safe_filename(str(primary.get("filename") or ""))
        except ModError:
            results.append(ModUpdate(path.name, enabled, UNTRACKED, sha512, project_id=project_id))
            continue
        results.append(
            ModUpdate(
                path.name,
                enabled,
                UPDATE_AVAILABLE,
                sha512,
                project_id=project_id,
                new_version_id=str(version.get("id") or "") or None,
                new_version_number=str(version.get("version_number") or "") or None,
                new_file_name=new_name,
                new_file_url=str(primary["url"]),
                new_file_sha512=str(hashes.get("sha512") or "") or None,
                new_file_sha1=str(hashes.get("sha1") or "") or None,
                new_file_size=int(primary.get("size") or 0),
            )
        )
    return results


def _apply_update(folder: Path, update: ModUpdate, cancel_event: Optional[threading.Event]) -> str:
    """Download, verify and swap one mod. Returns the new file name."""
    old_path = folder / update.file_name
    if not old_path.is_file():
        raise ModManagerError("it is no longer in the mods folder")
    new_name = str(update.new_file_name)
    if not new_name.lower().endswith(".jar"):
        raise ModManagerError(f"Modrinth's new file '{new_name}' isn't a .jar")
    if not update.enabled:
        new_name += ".disabled"
    target = folder / new_name
    if target.exists() and target.name.lower() != old_path.name.lower():
        raise ModManagerError(f"a different file named '{new_name}' is already in the mods folder")

    temp = folder / f".{new_name}.{os.getpid()}.{random.randrange(1 << 30)}.part"
    download_verified(
        str(update.new_file_url),
        temp,
        sha512=update.new_file_sha512,
        sha1=update.new_file_sha1,
        cancel_event=cancel_event,
    )

    aside_dir = folder / REPLACED_DIRNAME
    try:
        aside_dir.mkdir(exist_ok=True)
        aside = aside_dir / f"{update.file_name}.{int(time.time())}.{random.randrange(1 << 20)}.replaced"
        # Move the old jar out first: if Minecraft holds it open this fails
        # before anything has changed.
        disk.rename(old_path, aside)
    except PermissionError as exc:
        temp.unlink(missing_ok=True)
        raise ModManagerError("it is in use -- close Minecraft first, then try again") from exc
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise ModManagerError(f"couldn't move the old file aside. {disk.explain(exc)}") from exc

    try:
        disk.rename(temp, target)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        try:
            disk.rename(aside, old_path)
        except OSError:
            pass
        raise ModManagerError(f"couldn't put the new file in place. {disk.explain(exc)}") from exc

    try:
        _remove(aside, use_recycle_bin=True)
    except OSError:
        pass  # Parked in .maestro-replaced/, which Fabric never loads; harmless.
    try:
        aside_dir.rmdir()
    except OSError:
        pass
    return new_name


def update_all(
    instance_directory: Path | str,
    minecraft_version: str,
    loader: str = "fabric",
    on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    allow_prerelease: bool = False,
) -> UpdateSummary:
    """Update every Modrinth-tracked mod that has a newer compatible build.

    Each new jar is downloaded beside the old one, checked against Modrinth's
    sha512, then swapped in under its new name; a disabled mod stays disabled.
    The old jar goes to the Recycle Bin only after the new one is in place.
    Mods Modrinth doesn't know are never touched. One mod failing does not stop
    the others. Cancelling stops between (or during) downloads and leaves every
    mod not yet reached as it was. Raises ModManagerUnavailable if the update
    check itself can't reach Modrinth. Channels as in :func:`check_updates`.
    """
    folder = mods_directory(instance_directory)
    summary = UpdateSummary()

    def emit(status: str, current: int, total: int) -> None:
        if on_progress:
            on_progress(Progress(status, current, total))

    emit("Checking for mod updates", 0, 0)
    updates = check_updates(instance_directory, minecraft_version, loader, allow_prerelease)
    pending = [u for u in updates if u.update_available]
    for update in updates:
        if update.status == UP_TO_DATE:
            summary.up_to_date.append(update.file_name)
        elif update.status == UNTRACKED:
            summary.skipped.append(update.file_name)

    total = len(pending)
    for index, update in enumerate(pending):
        if cancel_event is not None and cancel_event.is_set():
            summary.cancelled = True
            summary.skipped.extend(u.file_name for u in pending[index:])
            break
        emit(f"Updating {update.file_name}", index, total)
        try:
            new_name = _apply_update(folder, update, cancel_event)
        except ModManagerCancelled:
            summary.cancelled = True
            summary.skipped.extend(u.file_name for u in pending[index:])
            break
        except ModManagerUnavailable as exc:
            summary.failed.append((update.file_name, str(exc)))
        except ModManagerError as exc:
            summary.failed.append(
                (update.file_name, f"Couldn't update '{update.file_name}': {str(exc).rstrip('.')}.")
            )
        else:
            summary.updated.append((update.file_name, new_name))
    emit("Cancelled" if summary.cancelled else "Mods updated", len(summary.updated), total)
    return summary
