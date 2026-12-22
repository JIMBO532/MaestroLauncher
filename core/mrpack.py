"""Modrinth modpack (.mrpack) import for MaestroLauncher.

Follows Modrinth's format, formatVersion 1: a zip holding ``modrinth.index.json``
(the files to download, with hashes) plus ``overrides/`` and
``client-overrides/`` folders copied over the top. Spec:
https://support.modrinth.com/en/articles/8802351-modrinth-modpack-format-mrpack

Each pack gets its own instance folder, ``<game>/maestro-instances/pack-<slug>``.
It is built in a hidden staging folder and renamed into place only once every
file is down and verified, so a failed or cancelled import leaves nothing
behind. Every path a pack names is checked by :func:`safe_destination` before
anything is written: a pack is a file from the internet and gets no say over
where on disk it lands.

The game itself (and its mod loader) is installed through core.installer, which
goes through minecraft-launcher-lib. No GUI imports here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
import zlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from core import dependencies, disk, loaders, net
from core.installer import (
    INSTANCES_DIRNAME,
    InstallError,
    Progress,
    ProgressCallback,
    install_loader,
    install_version,
)
from core.modmanager import (
    ModManagerCancelled,
    ModManagerError,
    ModManagerUnavailable,
    download_verified,
)
from core.mods import ModError, ModUnavailable, _api_get, _safe_filename, _sha1, clear_abandoned

INDEX_NAME = "modrinth.index.json"
OVERRIDES = "overrides/"
CLIENT_OVERRIDES = "client-overrides/"
PACK_INFO_NAME = "maestro-pack.json"
FILES_NAME = "maestro-pack-files.json"  # what the pack brought, for core.packupdate
PACK_DIR_PREFIX = "pack-"
STAGING_PREFIX = ".staging-"
PACK_INFO_FORMAT = 1

DOWNLOAD_THREADS = 6

# The hosts Modrinth allows in a pack's downloads. Anything else is refused:
# a pack should not be able to point the launcher at an arbitrary server.
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {"cdn.modrinth.com", "github.com", "raw.githubusercontent.com", "gitlab.com"}
)

# Guards against a pack that unpacks into something enormous.
MAX_OVERRIDE_BYTES = 4 * 1024**3
MAX_ZIP_ENTRIES = 50_000
MAX_INDEX_BYTES = 32 * 1024**2

KINDS = {key: kind for kind, key in loaders.PACK_KEYS.items()}

_WINDOWS_RESERVED = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
    | {f"COM{c}" for c in "¹²³"}
    | {f"LPT{c}" for c in "¹²³"}
)
_FORBIDDEN_CHARS = set('<>:"|?*\\')
_STABILITY = {"release": 0, "beta": 1, "alpha": 2}


# What zipfile lets through when an entry's own bytes are wrong, besides BadZipFile.
_UNREADABLE = (zlib.error, EOFError, NotImplementedError)


class PackError(RuntimeError):
    """A pack could not be read or installed. The message is plain English."""


class UnsupportedPack(PackError):
    """The pack needs a mod loader MaestroLauncher does not run."""


class UnsafePath(PackError):
    """The pack tried to put a file somewhere it has no business writing."""


class PackUnavailable(PackError):
    """Modrinth or a download server could not be reached; worth retrying."""


class PackCancelled(PackError):
    """The caller set the cancel event; everything created was removed."""


@dataclass(frozen=True)
class PackFile:
    path: str
    sha1: str
    sha512: str
    downloads: tuple[str, ...]
    size: int
    client: str  # "required", "optional" or "unsupported"


@dataclass(frozen=True)
class PackIndex:
    name: str
    version_id: str
    summary: str
    dependencies: dict[str, str]
    files: tuple[PackFile, ...]

    @property
    def minecraft_version(self) -> str:
        return self.dependencies["minecraft"]

    @property
    def loader(self) -> str:
        """``vanilla`` or a name in ``loaders.NAMES``."""
        return next((kind for key, kind in KINDS.items() if key in self.dependencies), "vanilla")

    @property
    def loader_version(self) -> Optional[str]:
        return self.dependencies.get(loaders.PACK_KEYS.get(self.loader, ""))

    def client_files(self, include_optional: bool = True) -> list[PackFile]:
        wanted = {"required", "optional"} if include_optional else {"required"}
        return [f for f in self.files if f.client in wanted]


@dataclass(frozen=True)
class PackSource:
    """What resolve_pack_source made of the text someone pasted."""

    kind: str  # "file" or "project"
    path: Optional[Path] = None
    project_id: Optional[str] = None
    slug: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    icon_url: Optional[str] = None
    version_hint: Optional[str] = None  # from a .../version/<x> link


@dataclass(frozen=True)
class PackVersion:
    project_id: str
    version_id: str
    version_number: str
    name: str
    version_type: str
    featured: bool
    date_published: str
    game_versions: tuple[str, ...]
    loaders: tuple[str, ...]
    file_name: str
    file_url: str
    file_sha512: str
    file_sha1: str
    file_size: int


@dataclass(frozen=True)
class PackInstance:
    """An installed pack. Launch ``version_id_to_launch`` with game directory ``directory``."""

    name: str
    slug: str
    directory: Path
    minecraft_version: str
    loader_version: Optional[str]
    version_id_to_launch: str
    project_id: Optional[str] = None
    version_id: Optional[str] = None
    pack_version: str = ""
    installed_at: str = ""
    loader: str = "vanilla"


# --------------------------------------------------------------------------- path safety


def _check_relative_path(relpath: Any) -> list[str]:
    """Lexical checks; returns the path's segments or raises UnsafePath."""
    if not isinstance(relpath, str) or not relpath:
        raise UnsafePath("The pack contains a file with no name.")
    shown = relpath[:120].encode("unicode_escape").decode("ascii")
    bad = UnsafePath(
        f"This pack is unsafe: it tries to write '{shown}', which is outside its own "
        "folder or not a valid file name. It was not installed."
    )
    if len(relpath) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in relpath):
        raise bad
    if "\\" in relpath or relpath.startswith("/") or re.match(r"^[A-Za-z]:", relpath):
        raise bad
    parts = relpath.split("/")
    for part in parts:
        if part in ("", ".", "..") or len(part) > 255:
            raise bad
        if any(c in _FORBIDDEN_CHARS for c in part):
            raise bad
        if part[-1] in " .":  # Windows silently strips these, which aliases names
            raise bad
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED:
            raise bad
    return parts


def _inside(child: str, root: str) -> bool:
    child_n = os.path.normcase(child)
    root_n = os.path.normcase(root)
    try:
        return os.path.commonpath([child_n, root_n]) == root_n
    except ValueError:  # different drives
        return False


def safe_destination(root: Path | str, relpath: str) -> Path:
    """Where ``relpath`` (a pack's '/'-separated path) lands under ``root``, or UnsafePath.

    Refuses absolute paths, drive letters, UNC paths, '..' and '.' segments,
    backslashes, NUL and control characters, ':' (which also blocks NTFS
    alternate streams), Windows reserved device names (CON, NUL, AUX, COM1...),
    names ending in a dot or space, and anything that -- after following
    symlinks and junctions that already exist -- resolves outside ``root``.
    ``root`` must exist.
    """
    parts = _check_relative_path(relpath)
    root_real = os.path.realpath(Path(root))
    if not os.path.isdir(root_real):
        raise PackError(f"The folder {root} does not exist.")
    candidate = Path(root_real).joinpath(*parts)
    resolved = os.path.realpath(candidate)
    if not _inside(resolved, root_real) or os.path.normcase(resolved) == os.path.normcase(root_real):
        raise _check_failed(relpath)
    # Belt and braces: no existing component under root may be a link at all.
    current = Path(root_real)
    for part in parts:
        current = current / part
        if current.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(current)):
            raise _check_failed(relpath)
        if not current.exists():
            break
    return Path(resolved)


def _check_failed(relpath: str) -> UnsafePath:
    shown = relpath[:120].encode("unicode_escape").decode("ascii")
    return UnsafePath(
        f"This pack is unsafe: it tries to write '{shown}', which is outside its own "
        "folder. It was not installed."
    )


def _is_symlink_entry(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


# --------------------------------------------------------------------------- reading


def _check_dependencies(dependencies: dict[str, str]) -> None:
    if "minecraft" not in dependencies or not dependencies["minecraft"]:
        raise PackError("This pack doesn't say which Minecraft version it is for.")
    for key, version in dependencies.items():
        if key == "minecraft":
            continue
        if key not in KINDS:
            raise UnsupportedPack(f"This pack needs {key}, which MaestroLauncher can't install.")
        if not loaders.is_number(version):
            raise PackError(f"This pack doesn't say which version of {loaders.label(KINDS[key])} it needs.")
    if len(dependencies) > 2:
        raise UnsupportedPack("This pack asks for more than one mod loader, so it can't be installed.")


def check_loader(index: PackIndex) -> None:
    """Refuse a pack whose loader can't be installed, before anything of it is downloaded."""
    if index.loader in ("vanilla", "fabric"):
        return
    try:
        fits = loaders.supports(index.loader, index.minecraft_version)
    except Exception:  # noqa: BLE001 -- their site is down: the install itself says so
        return
    if not fits:
        raise UnsupportedPack(f"This pack needs {loaders.label(index.loader)} for Minecraft {index.minecraft_version}, "
                              "which MaestroLauncher can't install yet.")


def _parse_index(raw: bytes) -> PackIndex:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PackError("This pack's index file is damaged, so it can't be installed.") from exc
    if not isinstance(data, dict):
        raise PackError("This pack's index file is damaged, so it can't be installed.")
    if data.get("formatVersion") != 1:
        raise PackError(
            "This pack uses a newer pack format than MaestroLauncher understands. "
            "Update the launcher and try again."
        )
    if data.get("game") != "minecraft":
        raise PackError("This pack isn't for Minecraft.")

    name = data.get("name")
    version_id = data.get("versionId")
    if not isinstance(name, str) or not name.strip():
        raise PackError("This pack has no name, so it looks damaged.")
    if not isinstance(version_id, str):
        raise PackError("This pack has no version, so it looks damaged.")
    summary = data.get("summary")
    summary = summary if isinstance(summary, str) else ""

    deps_raw = data.get("dependencies")
    if not isinstance(deps_raw, dict):
        raise PackError("This pack doesn't list what it needs, so it looks damaged.")
    dependencies = {str(k): str(v) for k, v in deps_raw.items()}
    _check_dependencies(dependencies)

    files_raw = data.get("files")
    if not isinstance(files_raw, list):
        raise PackError("This pack's file list is damaged.")
    files: list[PackFile] = []
    seen: set[str] = set()
    for entry in files_raw:
        if not isinstance(entry, dict):
            raise PackError("This pack's file list is damaged.")
        path = entry.get("path")
        _check_relative_path(path)
        key = str(path).lower()
        if key in seen:
            raise PackError(f"This pack lists '{path}' twice, so it looks damaged.")
        seen.add(key)
        hashes = entry.get("hashes") if isinstance(entry.get("hashes"), dict) else {}
        sha1 = str(hashes.get("sha1") or "").lower()
        sha512 = str(hashes.get("sha512") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{128}", sha512) and not re.fullmatch(r"[0-9a-f]{40}", sha1):
            raise PackError(f"This pack has no checksum for '{path}', so it can't be trusted.")
        downloads = entry.get("downloads")
        if not isinstance(downloads, list) or not downloads:
            raise PackError(f"This pack has no download link for '{path}'.")
        env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        client = str(env.get("client") or "required")
        if client not in ("required", "optional", "unsupported"):
            client = "required"
        try:
            size = int(entry.get("fileSize") or 0)
        except (TypeError, ValueError):
            size = 0
        files.append(
            PackFile(
                path=str(path),
                sha1=sha1 if re.fullmatch(r"[0-9a-f]{40}", sha1) else "",
                sha512=sha512 if re.fullmatch(r"[0-9a-f]{128}", sha512) else "",
                downloads=tuple(str(u) for u in downloads),
                size=size,
                client=client,
            )
        )
    return PackIndex(
        name=name.strip(),
        version_id=version_id,
        summary=summary,
        dependencies=dependencies,
        files=tuple(files),
    )


def read_pack(path: Path | str) -> PackIndex:
    """Read and validate a .mrpack's index. Raises PackError / UnsupportedPack / UnsafePath."""
    pack = Path(path).expanduser()
    if not pack.is_file():
        raise PackError(f"Couldn't find the pack file {pack}.")
    try:
        with zipfile.ZipFile(pack) as archive:
            try:
                info = archive.getinfo(INDEX_NAME)
            except KeyError as exc:
                raise PackError(
                    "This isn't a Modrinth pack (it has no modrinth.index.json inside)."
                ) from exc
            if info.file_size > MAX_INDEX_BYTES:
                raise PackError("This pack's index file is far too large; it looks damaged.")
            raw = archive.read(info)
    except zipfile.BadZipFile as exc:
        raise PackError("This file isn't a valid .mrpack (it's not a zip file).") from exc
    except _UNREADABLE as exc:
        raise PackError("This pack file is damaged and can't be read. Download it again.") from exc
    except OSError as exc:
        raise PackError(f"Couldn't read the pack file. {disk.explain(exc)}") from exc
    return _parse_index(raw)


# --------------------------------------------------------------------------- finding packs on Modrinth


def _wrap_modrinth(exc: ModError, what: str) -> PackError:
    if isinstance(exc, ModUnavailable):
        if "rate limit" in str(exc).lower():
            return PackUnavailable("Modrinth is asking us to slow down. Wait a minute and try again.")
        return PackUnavailable(f"Couldn't reach Modrinth. {net.explain(exc)}")
    if "no such project" in str(exc).lower():
        return PackError(f"Couldn't find {what} on Modrinth.")
    return PackError(f"Modrinth refused the request for {what}: {exc}")


_SLUG_RE = re.compile(r"^[A-Za-z0-9!@$()`.+,_\"'-]{1,64}$")


def resolve_pack_source(text: str) -> PackSource:
    """Turn what someone pasted into a pack source.

    Accepts a path to a local ``.mrpack``, a modrinth.com modpack link (with or
    without ``/version/<x>``), a slug, or a project id. Projects are looked up
    on Modrinth and must be modpacks. Follow a ``project`` result with
    :func:`list_pack_versions` and :func:`download_pack_version`.
    """
    cleaned = (text or "").strip().strip('"').strip("'").strip()
    if not cleaned:
        raise PackError("Paste a Modrinth modpack link or choose a .mrpack file.")

    lowered = cleaned.lower()
    if not lowered.startswith(("http://", "https://", "modrinth.com/", "www.modrinth.com/")):
        candidate = Path(cleaned).expanduser()
        looks_like_path = lowered.endswith(".mrpack") or any(s in cleaned for s in ("\\", "/", ":"))
        if candidate.is_file():
            return PackSource(kind="file", path=candidate.resolve(), title=candidate.stem)
        if looks_like_path:
            raise PackError(f"Couldn't find the file {cleaned}.")

    project = cleaned
    version_hint: Optional[str] = None
    if "/" in cleaned:
        url = cleaned if "://" in cleaned else "https://" + cleaned
        parsed = urlparse(url)
        if (parsed.hostname or "").lower() not in ("modrinth.com", "www.modrinth.com"):
            raise PackError("That link isn't a Modrinth link. Paste a link from modrinth.com.")
        segments = [s for s in parsed.path.split("/") if s]
        if len(segments) < 2:
            raise PackError("That Modrinth link doesn't point to a modpack.")
        kind, project = segments[0].lower(), segments[1]
        if kind in ("mod", "resourcepack", "shader", "datapack", "plugin"):
            raise PackError(f"That link is to a {kind}, not a modpack.")
        if kind not in ("modpack", "project"):
            raise PackError("That Modrinth link doesn't point to a modpack.")
        if len(segments) >= 4 and segments[2].lower() == "version":
            version_hint = segments[3]

    if not _SLUG_RE.match(project):
        raise PackError("That doesn't look like a Modrinth modpack name or link.")
    try:
        payload = _api_get(f"/project/{project}")
    except ModError as exc:
        raise _wrap_modrinth(exc, f"a modpack called '{project}'") from exc
    if not isinstance(payload, dict):
        raise PackUnavailable("Modrinth sent an unexpected answer. Try again later.")
    project_type = str(payload.get("project_type") or "")
    if project_type != "modpack":
        raise PackError(
            f"'{payload.get('title') or project}' is a {project_type or 'project'}, not a modpack."
        )
    return PackSource(
        kind="project",
        project_id=str(payload.get("id") or project),
        slug=str(payload.get("slug") or project),
        title=str(payload.get("title") or project),
        description=str(payload.get("description") or ""),
        icon_url=payload.get("icon_url") or None,
        version_hint=version_hint,
    )


def list_pack_versions(project: str) -> list[PackVersion]:
    """The versions of a modpack this launcher can run, best first.

    Order: releases newest first, then betas, then alphas, so the first entry
    is the sensible default. Raises UnsupportedPack if the pack only comes for
    other loaders.
    """
    try:
        payload = _api_get(f"/project/{project}/version")
    except ModError as exc:
        raise _wrap_modrinth(exc, f"the modpack '{project}'") from exc
    if not isinstance(payload, list):
        raise PackUnavailable("Modrinth sent an unexpected answer. Try again later.")

    versions: list[PackVersion] = []
    other_loaders: set[str] = set()
    for version in payload:
        if not isinstance(version, dict):
            continue
        files = [f for f in (version.get("files") or []) if isinstance(f, dict)]
        packs = [f for f in files if str(f.get("filename", "")).lower().endswith(".mrpack")]
        chosen = next((f for f in packs if f.get("primary")), packs[0] if packs else None)
        if chosen is None or not chosen.get("url"):
            continue
        offered = tuple(str(x) for x in (version.get("loaders") or ()))
        mod_loaders = {x for x in offered if x not in ("minecraft", "mrpack")}
        if mod_loaders and not mod_loaders & loaders.NAMES.keys():
            other_loaders |= mod_loaders
            continue
        hashes = chosen.get("hashes") or {}
        try:
            file_name = _safe_filename(str(chosen.get("filename")))
        except ModError:
            continue
        versions.append(
            PackVersion(
                project_id=str(version.get("project_id") or project),
                version_id=str(version.get("id") or ""),
                version_number=str(version.get("version_number") or ""),
                name=str(version.get("name") or ""),
                version_type=str(version.get("version_type") or ""),
                featured=bool(version.get("featured")),
                date_published=str(version.get("date_published") or ""),
                game_versions=tuple(str(x) for x in (version.get("game_versions") or ())),
                loaders=offered,
                file_name=file_name,
                file_url=str(chosen["url"]),
                file_sha512=str(hashes.get("sha512") or ""),
                file_sha1=str(hashes.get("sha1") or ""),
                file_size=int(chosen.get("size") or 0),
            )
        )
    if not versions and other_loaders:
        names = " / ".join(sorted(x.title() for x in other_loaders))
        raise UnsupportedPack(f"This pack needs {names}, which MaestroLauncher can't install.")
    if not versions:
        raise PackError("This modpack has no downloadable versions on Modrinth.")

    versions.sort(key=lambda v: v.date_published, reverse=True)
    versions.sort(key=lambda v: _STABILITY.get(v.version_type, 9))
    return versions


def download_pack_version(
    version: PackVersion,
    directory: Path | str,
    on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """Download a version's .mrpack into ``directory`` (created) and verify its sha512."""
    folder = Path(directory).expanduser()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PackError(f"Couldn't create {folder}. {disk.explain(exc)}") from exc
    destination = folder / version.file_name
    partial = folder / (version.file_name + ".part")

    def on_bytes(done: int, total: int) -> None:
        if on_progress:
            on_progress(Progress(f"Downloading {version.file_name}", done, total or version.file_size,
                                 unit="bytes"))

    try:
        download_verified(
            version.file_url,
            partial,
            sha512=version.file_sha512 or None,
            sha1=version.file_sha1 or None,
            cancel_event=cancel_event,
            on_bytes=on_bytes,
        )
        disk.replace(partial, destination)
    except ModManagerCancelled as exc:
        raise PackCancelled("Cancelled.") from exc
    except ModManagerUnavailable as exc:
        raise PackUnavailable(str(exc)) from exc
    except ModManagerError as exc:
        raise PackError(str(exc)) from exc
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise PackError(f"Couldn't save the pack. {disk.explain(exc)}") from exc
    return destination


# --------------------------------------------------------------------------- installing


def _safe_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40].strip("-") or "pack"


def _allowed_urls(file: PackFile) -> list[str]:
    allowed = []
    for url in file.downloads:
        parsed = urlparse(url)
        if parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_DOWNLOAD_HOSTS:
            allowed.append(url)
    return allowed


def _download_one(file: PackFile, destination: Path, stop: threading.Event) -> None:
    urls = _allowed_urls(file)
    if not urls:
        raise PackError(
            f"This pack wants to download '{file.path}' from a site MaestroLauncher "
            "doesn't trust, so it was not installed."
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    last: Optional[ModManagerError] = None
    for url in urls:
        try:
            download_verified(
                url, partial, sha512=file.sha512 or None, sha1=file.sha1 or None, cancel_event=stop
            )
            disk.replace(partial, destination)
            return
        except ModManagerCancelled:
            raise
        except ModManagerError as exc:
            last = exc
    if isinstance(last, ModManagerUnavailable):
        raise PackUnavailable(f"Couldn't download '{file.path}'. {last}")
    raise PackError(f"Couldn't download '{file.path}': {last}")


def _download_all(
    files: list[PackFile],
    destinations: list[Path],
    on_progress: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
) -> None:
    stop = threading.Event()
    total = len(files)
    done = 0
    if on_progress:
        on_progress(Progress("Downloading mods", 0, total))
    if not files:
        return
    error: Optional[BaseException] = None
    with ThreadPoolExecutor(max_workers=DOWNLOAD_THREADS, thread_name_prefix="mrpack") as pool:
        pending: set[Future] = {
            pool.submit(_download_one, f, d, stop) for f, d in zip(files, destinations)
        }
        while pending:
            finished, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            if cancel_event is not None and cancel_event.is_set():
                stop.set()
            for future in finished:
                exc = future.exception()
                if exc is None:
                    done += 1
                    if on_progress:
                        on_progress(Progress(f"Downloading mods ({done}/{total})", done, total))
                else:
                    # Keep the first real failure; the cancels it causes in
                    # the other workers are not news.
                    if error is None or (
                        isinstance(error, ModManagerCancelled)
                        and not isinstance(exc, ModManagerCancelled)
                    ):
                        error = exc
                    stop.set()
    if cancel_event is not None and cancel_event.is_set():
        raise PackCancelled("Pack import cancelled.")
    if error is not None:
        if isinstance(error, PackError):
            raise error
        if isinstance(error, ModManagerCancelled):
            raise PackCancelled("Pack import cancelled.")
        if isinstance(error, OSError):
            raise PackError(f"Couldn't save a pack file: {error.strerror or error}")
        raise PackError(f"The pack download failed: {error}")


def _overrides_plan(archive: zipfile.ZipFile, root: Path) -> list[tuple[zipfile.ZipInfo, Path, bool]]:
    """Validate every override entry and return (entry, destination, is_dir), overrides first."""
    infos = archive.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise PackError("This pack contains far too many files; it looks damaged.")
    plan: list[tuple[zipfile.ZipInfo, Path, bool]] = []
    total = 0
    for prefix in (OVERRIDES, CLIENT_OVERRIDES):
        for info in infos:
            name = info.filename
            if not name.startswith(prefix):
                continue
            relative = name[len(prefix):]
            if not relative:
                continue
            if _is_symlink_entry(info):
                raise UnsafePath(
                    f"This pack is unsafe: '{name[:120]}' is a link, which packs may not "
                    "contain. It was not installed."
                )
            is_dir = relative.endswith("/")
            relative = relative.rstrip("/") if is_dir else relative
            plan.append((info, safe_destination(root, relative), is_dir))
            total += info.file_size
    if total > MAX_OVERRIDE_BYTES:
        raise PackError("This pack unpacks to an unreasonable size; it looks damaged.")
    return plan


def _extract(
    archive: zipfile.ZipFile,
    plan: list[tuple[zipfile.ZipInfo, Path, bool]],
    cancel_event: Optional[threading.Event],
) -> None:
    budget = MAX_OVERRIDE_BYTES
    for info, destination, is_dir in plan:
        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled("Pack import cancelled.")
        if is_dir:
            destination.mkdir(parents=True, exist_ok=True)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_dir():
            raise PackError(f"This pack has both a file and a folder named '{info.filename}'.")
        with archive.open(info) as source, destination.open("wb") as target:
            while True:
                chunk = source.read(1 << 16)
                if not chunk:
                    break
                budget -= len(chunk)
                if budget < 0:
                    raise PackError("This pack unpacks to an unreasonable size; it looks damaged.")
                target.write(chunk)


def _remove_tree(path: Path) -> None:
    """Delete a staging folder we created. Retries briefly for antivirus locks."""
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.2 * (attempt + 1))
    shutil.rmtree(path, ignore_errors=True)


def install_pack(
    pack_path: Path | str,
    game_directory: Path | str,
    on_progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    include_optional: bool = True,
    project_id: Optional[str] = None,
    version_id: Optional[str] = None,
    slug: Optional[str] = None,
) -> PackInstance:
    """Install a .mrpack as a new instance under ``<game>/maestro-instances/pack-<slug>``.

    Everything is built in a hidden staging folder and renamed into place only
    once all files are downloaded, verified and the game is provisioned; on any
    error or cancel the staging folder is removed and nothing else is changed
    (game versions/libraries already downloaded into the shared game folder
    stay, as they would for any install). ``project_id``/``version_id``/``slug``
    are recorded when the pack came from Modrinth.

    Raises UnsupportedPack (before creating anything), UnsafePath, PackCancelled,
    PackUnavailable or PackError.
    """
    index = read_pack(pack_path)  # validates dependencies before anything is made
    check_loader(index)
    game = Path(game_directory).expanduser()
    instances = game / INSTANCES_DIRNAME
    try:
        instances.mkdir(parents=True, exist_ok=True)
        clear_abandoned(instances, STAGING_PREFIX)
        staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=instances))
    except OSError as exc:
        raise PackError(f"Couldn't create a folder in {instances}. {disk.explain(exc)}") from exc

    def emit(status: str, current: int, total: int) -> None:
        if on_progress:
            on_progress(Progress(status, current, total))

    try:
        files = index.client_files(include_optional)
        destinations = [safe_destination(staging, f.path) for f in files]
        with zipfile.ZipFile(pack_path) as archive:
            plan = _overrides_plan(archive, staging)  # validate before any download
            _download_all(files, destinations, on_progress, cancel_event)
            emit("Copying pack settings", 0, len(plan))
            _extract(archive, plan, cancel_event)

        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled("Pack import cancelled.")
        minecraft = index.minecraft_version
        loader = index.loader_version
        emit(f"Installing Minecraft {minecraft}", 0, 0)
        try:
            install_version(minecraft, game, on_progress)
            if cancel_event is not None and cancel_event.is_set():
                raise PackCancelled("Pack import cancelled.")
            if loader:
                emit(f"Installing {loaders.label(index.loader)} {loader}", 0, 0)
                launch_id = install_loader(
                    index.loader, minecraft, game, loader_version=loader, on_progress=on_progress
                )
            else:
                launch_id = minecraft
        except InstallError as exc:
            raise PackError(f"The pack's files are ready, but installing the game failed: {exc}") from exc
        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled("Pack import cancelled.")

        final_slug = _safe_slug(slug or index.name)
        disk.write_json(staging / FILES_NAME, {"optional": include_optional, "files": describe_files(staging)})
        installed_at = write_info(staging, index, slug=final_slug, launch_id=launch_id,
                                  project_id=project_id, version_id=version_id)

        final: Optional[Path] = None
        for number in range(1, 1000):
            name = f"{PACK_DIR_PREFIX}{final_slug}" + ("" if number == 1 else f"-{number}")
            candidate = instances / name
            if candidate.exists():
                continue
            try:
                disk.rename(staging, candidate)
            except FileExistsError:
                continue
            except OSError as exc:
                if candidate.exists():
                    continue
                raise PackError(f"Couldn't move the pack into place. {disk.explain(exc)}") from exc
            final = candidate
            break
        if final is None:
            raise PackError("There are too many copies of this pack installed already.")
    except BaseException as exc:
        _remove_tree(staging)
        if isinstance(exc, ModManagerCancelled):
            raise PackCancelled("Pack import cancelled.") from exc
        if isinstance(exc, OSError):
            raise PackError(f"Couldn't write the pack's files. {disk.explain(exc)}") from exc
        if isinstance(exc, (zipfile.BadZipFile, *_UNREADABLE)):
            raise PackError("This pack file is damaged and can't be unpacked.") from exc
        raise

    emit(f"Installed {index.name}", 1, 1)
    return PackInstance(
        name=index.name,
        slug=final_slug,
        directory=final,
        minecraft_version=minecraft,
        loader_version=loader,
        version_id_to_launch=launch_id,
        project_id=project_id,
        version_id=version_id,
        pack_version=index.version_id,
        installed_at=installed_at,
        loader=index.loader,
    )


def write_info(
    folder: Path, index: PackIndex, *, slug: str, launch_id: str, project_id: Optional[str], version_id: Optional[str],
) -> str:
    """Record in ``folder`` which pack it holds. Returns the time written down."""
    installed_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    disk.write_json(folder / PACK_INFO_NAME, {
        "format": PACK_INFO_FORMAT,
        "name": index.name,
        "slug": slug,
        "project_id": project_id,
        "version_id": version_id,
        "pack_version": index.version_id,
        "minecraft": index.minecraft_version,
        "loader": index.loader,
        "loader_version": index.loader_version,
        "launch_version_id": launch_id,
        "installed_at": installed_at,
    })
    return installed_at


def describe_files(folder: Path) -> dict[str, dict]:
    """``{relative path: {"sha1", "mod"}}`` for everything a pack put in ``folder``."""
    found = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            jar = dependencies.read_jar(path) if path.suffix.lower() == ".jar" else None
            found[path.relative_to(folder).as_posix()] = {"sha1": _sha1(path), "mod": jar.mod_id if jar else ""}
    return found


def read_files(folder: Path) -> Optional[dict]:
    """The record ``describe_files`` made at import, or None for a pack from before there was one."""
    try:
        data = json.loads((folder / FILES_NAME).read_text(encoding="utf-8"))
        files = data["files"]
        for relative, entry in files.items():
            _check_relative_path(relative)  # The names become paths again.
            if not isinstance(entry["sha1"], str) or not isinstance(entry["mod"], str):
                return None
        return {"optional": bool(data["optional"]), "files": files}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnsafePath):
        return None


def read_pack_instance(directory: Path | str) -> Optional[PackInstance]:
    """The PackInstance recorded in a folder's maestro-pack.json, or None if it isn't one."""
    folder = Path(directory)
    from core import packupdate  # It needs this module; only an interrupted update needs it here.
    packupdate.recover(folder)
    try:
        data = json.loads((folder / PACK_INFO_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != PACK_INFO_FORMAT:
        return None
    launch = data.get("launch_version_id")
    minecraft = data.get("minecraft")
    if not isinstance(launch, str) or not launch or not isinstance(minecraft, str):
        return None
    # Packs from before there was more than one loader say ``fabric_loader``.
    old = data.get("fabric_loader")
    kind, loader = ("fabric", old) if old else (data.get("loader"), data.get("loader_version"))
    if kind not in loaders.NAMES or not loaders.is_number(loader):
        kind, loader = "vanilla", None
    return PackInstance(
        name=str(data.get("name") or folder.name),
        slug=str(data.get("slug") or folder.name),
        directory=folder,
        minecraft_version=minecraft,
        loader_version=loader,
        version_id_to_launch=launch,
        project_id=str(data["project_id"]) if data.get("project_id") else None,
        version_id=str(data["version_id"]) if data.get("version_id") else None,
        pack_version=str(data.get("pack_version") or ""),
        installed_at=str(data.get("installed_at") or ""),
        loader=kind,
    )


def list_packs(game_directory: Path | str) -> list[PackInstance]:
    """Every installed pack instance, sorted by name. Broken folders are skipped."""
    instances = Path(game_directory).expanduser() / INSTANCES_DIRNAME
    try:
        entries = list(instances.iterdir())
    except OSError:
        return []
    packs = []
    for entry in entries:
        if not entry.name.startswith(PACK_DIR_PREFIX):
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        pack = read_pack_instance(entry)
        if pack is not None:
            packs.append(pack)
    packs.sort(key=lambda p: (p.name.lower(), p.directory.name))
    return packs
