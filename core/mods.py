"""Modrinth integration for MaestroLauncher.

Search projects, resolve one to a concrete downloadable file, and put that file
on disk. Talks to the Modrinth v2 API over HTTPS and nothing else -- no accounts,
no launching, no GUI, so it stays testable on its own.

API reference: https://docs.modrinth.com/api/

Two quirks of the v2 API that this module papers over:

* In *search*, mod loaders are not their own facet -- they are lumped in with
  ``categories``, so a Fabric filter is ``categories:fabric``. In the *version*
  listing they are a real ``loaders`` parameter. The two are not interchangeable.
* Resource packs, shaders and data packs have no loader in the modding sense;
  Modrinth reports their loader as ``minecraft``. Filtering those by "fabric"
  silently returns nothing, so we drop the loader filter for them instead.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import requests

from core import __version__, disk, net
from core.installer import Progress, ProgressCallback

API_ROOT = "https://api.modrinth.com/v2"

# Collections exist only on v3, which Modrinth still calls experimental. Every
# other call in this module stays on v2.
API_ROOT_V3 = "https://api.modrinth.com/v3"

# "Optimized Minecraft" -- the collection behind the launcher's one-click
# optimization button. Fetched live, so editing the collection on Modrinth
# changes what the button installs without a code change.
OPTIMIZATION_COLLECTION = "MzYTXwDl"

# Collections are mod lists, and Fabric is the only mod loader this launcher
# installs (vanilla can be played, but loads no mods).
MOD_LOADER_DEFAULT = "fabric"

# Modrinth's docs ask every client to identify itself and to include a contact.
# An anonymous or stock python-requests UA is rate limited harder and may be
# refused outright. Add a real contact URL here before this ships publicly.
USER_AGENT = (
    f"MaestroLauncher/{__version__} (custom Minecraft Java launcher; python-requests)"
)

# (connect, read) -- the CDN is usually quick, but a cold file can stall a while.
TIMEOUT = (10.0, 30.0)
CHUNK_SIZE = 1 << 16

# A failed download is tried this many times in all, waiting a little longer
# before each retry.
DOWNLOAD_ATTEMPTS = 5
DOWNLOAD_RETRY_DELAY_S = 1.5

# Where a project's file belongs inside the game directory, by project type.
# Anything unrecognised is treated as a mod, which is the common case.
SUBDIRECTORY: dict[str, str] = {
    "mod": "mods",
    "resourcepack": "resourcepacks",
    "shader": "shaderpacks",
    "datapack": "datapacks",
    "modpack": "modpacks",
    "plugin": "plugins",
}

# Project types that have no mod loader; Modrinth files them under "minecraft".
LOADERLESS_TYPES = frozenset({"resourcepack", "shader", "datapack"})

SORT_INDEXES = frozenset({"relevance", "downloads", "follows", "newest", "updated"})

# Lower is better, so a release always beats a beta of the same age.
_STABILITY = {"release": 0, "beta": 1, "alpha": 2}


class ModError(RuntimeError):
    """Anything that stopped a Modrinth search, lookup or download."""


class ModUnavailable(ModError):
    """Modrinth could not be asked at all: offline, rate limited, or down.

    Separate from a plain ModError because "Modrinth said there is no such
    build" is an answer, and this is the absence of one -- worth retrying,
    never worth recording as a mod that has no build.
    """


@dataclass(frozen=True)
class SearchResult:
    """One project from a search. Enough to render a row and then resolve it."""

    project_id: str
    slug: str
    title: str
    description: str
    author: str
    project_type: str
    downloads: int
    follows: int
    categories: tuple[str, ...]
    game_versions: tuple[str, ...]
    icon_url: Optional[str]


@dataclass(frozen=True)
class SearchPage:
    results: list[SearchResult]
    total: int  # how many there are in all, for "Load more"


@dataclass(frozen=True)
class ModFile:
    """A specific downloadable file: one version of one project."""

    project_id: str
    project_type: str
    slug: str
    version_id: str
    version_number: str
    name: str
    filename: str
    url: str
    size: int
    sha1: str
    version_type: str
    date_published: str
    game_versions: tuple[str, ...]
    loaders: tuple[str, ...]
    # Projects the author marked as required: (project ID, exact version ID or "").
    requires: tuple[tuple[str, str], ...] = ()
    optional: tuple[str, ...] = ()

    @property
    def is_stable(self) -> bool:
        return self.version_type == "release"


_session: Optional[requests.Session] = None
_session_used = 0.0
# An open connection left alone this long may have died without a word, most of all
# while the PC slept. A new one costs less than waiting for a dead one to time out.
IDLE_CONNECTION_SECONDS = 60.0


def _get_session() -> requests.Session:
    global _session, _session_used
    now = time.monotonic()
    if _session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        _session = session
    elif now - _session_used > IDLE_CONNECTION_SECONDS:
        _session.close()  # Only closes what is idle; the session itself stays usable.
    _session_used = now
    return _session


def _api_get(
    path: str,
    params: Optional[dict[str, Any]] = None,
    api_root: str = API_ROOT,
) -> Any:
    """GET a Modrinth endpoint and return parsed JSON, or raise ModError."""
    url = f"{api_root}{path}"
    try:
        response = _get_session().get(url, params=params, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise ModUnavailable(f"Could not reach Modrinth. {net.explain(exc)}") from exc
    return _parse_response(response, path)


def _api_post(path: str, body: Any, api_root: str = API_ROOT) -> Any:
    """POST JSON to a Modrinth endpoint and return parsed JSON, or raise ModError."""
    url = f"{api_root}{path}"
    try:
        response = _get_session().post(url, json=body, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise ModUnavailable(f"Could not reach Modrinth. {net.explain(exc)}") from exc
    return _parse_response(response, path)


def _parse_response(response: requests.Response, path: str) -> Any:
    if response.status_code == 404:
        raise ModError(f"Modrinth has no such project or version ({path}).")
    if response.status_code == 429:
        reset = response.headers.get("X-Ratelimit-Reset", "?")
        raise ModUnavailable(f"Modrinth rate limit hit. Try again in {reset}s.")
    if response.status_code == 511 or (response.ok and net.is_web_page(response)):
        page = net.WebPage(path)
        raise ModUnavailable(f"Could not reach Modrinth. {net.explain(page)}") from page
    if response.status_code >= 500:
        raise ModUnavailable(f"Modrinth returned {response.status_code} for {path}.")
    if not response.ok:
        raise ModError(f"Modrinth returned {response.status_code} for {path}.")

    try:
        return response.json()
    except ValueError as exc:
        raise ModUnavailable(f"Modrinth sent a malformed response for {path}.") from exc


def _prepare_directory(path: Path) -> Path:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ModError(f"Cannot create directory {path}. {disk.explain(exc)}") from exc
    return path


# No download or copy takes this long; an older work folder is from one that was killed.
WORK_FOLDER_MAX_AGE_SECONDS = 24 * 3600
CANDIDATE_PREFIX = ".candidate-"


def clear_abandoned(folder: Path, prefix: str) -> None:
    """Delete the temporary folders a killed job left in ``folder``. Best effort.

    Only names ``tempfile`` itself makes from ``prefix``, never a link, and
    never one young enough to belong to a job that is still running.
    """
    try:
        found = [p for p in folder.iterdir() if re.fullmatch(re.escape(prefix) + r"[a-z0-9_]{8}", p.name)]
    except OSError:
        return
    for path in found:
        try:
            abandoned = (path.is_dir() and not path.is_symlink() and not path.is_junction()
                         and time.time() - path.stat().st_mtime > WORK_FOLDER_MAX_AGE_SECONDS)
        except OSError:
            continue
        if abandoned:
            shutil.rmtree(path, ignore_errors=True)


def _safe_filename(name: str) -> str:
    """Strip any directory component from a server-supplied filename.

    The name comes from the API, so it is not ours to trust with a path.
    """
    cleaned = Path(name.replace("\\", "/")).name
    if not cleaned or cleaned in {".", ".."}:
        raise ModError(f"Modrinth returned an unusable filename: {name!r}")
    return cleaned


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def subdirectory_for(project_type: str) -> str:
    """The game-directory subfolder a project of this type installs into."""
    return SUBDIRECTORY.get(project_type, "mods")


def search_projects(
    query: str,
    game_version: Optional[str] = None,
    loader: Optional[str] = None,
    project_type: str = "mod",
    limit: int = 10,
    offset: int = 0,
    index: str = "relevance",
) -> list[SearchResult]:
    """The first projects :func:`search_page` finds."""
    return search_page(query, game_version, loader, project_type, limit, offset, index).results


def search_page(
    query: str,
    game_version: Optional[str] = None,
    loader: Optional[str] = None,
    project_type: str = "mod",
    limit: int = 10,
    offset: int = 0,
    index: str = "relevance",
    category: str = "",
) -> SearchPage:
    """Search Modrinth, optionally narrowed to a game version, loader and category.

    ``loader`` is ignored for project types that have none (resource packs and
    friends), where sending it would filter every result away.
    """
    if limit < 1 or limit > 100:
        raise ModError("limit must be between 1 and 100.")
    if index not in SORT_INDEXES:
        raise ModError(
            f"Unknown sort index '{index}'. Use one of: {', '.join(sorted(SORT_INDEXES))}."
        )

    # Each inner list is OR'd together; the outer list is AND'd.
    facets: list[list[str]] = []
    if project_type:
        facets.append([f"project_type:{project_type}"])
    if game_version:
        facets.append([f"versions:{game_version}"])
    if loader and project_type not in LOADERLESS_TYPES:
        facets.append([f"categories:{loader}"])
    if category:
        facets.append([f"categories:{category}"])

    params: dict[str, Any] = {
        "query": query,
        "limit": limit,
        "offset": offset,
        "index": index,
    }
    if facets:
        params["facets"] = json.dumps(facets)

    payload = _api_get("/search", params)
    hits = payload.get("hits") if isinstance(payload, dict) else None
    if hits is None:
        raise ModError("Modrinth search returned no result list.")

    results = [
        SearchResult(
            project_id=hit.get("project_id", ""),
            slug=hit.get("slug", ""),
            title=hit.get("title", ""),
            description=hit.get("description", ""),
            author=hit.get("author", ""),
            project_type=hit.get("project_type", ""),
            downloads=int(hit.get("downloads", 0)),
            follows=int(hit.get("follows", 0)),
            categories=tuple(hit.get("categories") or ()),
            game_versions=tuple(hit.get("versions") or ()),
            icon_url=hit.get("icon_url") or None,
        )
        for hit in hits
    ]
    return SearchPage(results, int(payload.get("total_hits") or offset + len(results)))


def get_project_type(project: str) -> str:
    """The project type ("mod", "resourcepack", ...) for a slug or project ID."""
    payload = _api_get(f"/project/{project}")
    project_type = payload.get("project_type") if isinstance(payload, dict) else None
    if not project_type:
        raise ModError(f"Modrinth did not report a project type for '{project}'.")
    return str(project_type)


def resolve_version(
    project: str,
    game_version: str,
    loader: Optional[str] = None,
    allow_unstable: bool = False,
    project_type: Optional[str] = None,
    prefer_newest: bool = False,
) -> ModFile:
    """Pick the file to download for a project on a given game version.

    ``project`` is a slug or a project ID. Prefers stable releases over betas and
    newer publish dates over older ones. Pass ``project_type`` when you already
    know it -- a search result carries one -- to save a request.

    ``prefer_newest`` drops the preference for the stable channel and takes the
    most recently published compatible build whatever it is labelled, which
    implies ``allow_unstable``. Mods that track a new Minecraft release often sit
    on beta for months while the stable build stays pinned to an older game
    version, so "newest" and "stable" genuinely disagree; this picks newest.
    """
    resolved_type = project_type or get_project_type(project)
    allow_unstable = allow_unstable or prefer_newest

    params: dict[str, Any] = {"game_versions": json.dumps([game_version])}
    if loader and resolved_type not in LOADERLESS_TYPES:
        params["loaders"] = json.dumps([loader])

    payload = _api_get(f"/project/{project}/version", params)
    if not isinstance(payload, list):
        raise ModError(f"Modrinth returned an unexpected version list for '{project}'.")

    # The server filters loosely, so confirm each match ourselves before trusting it.
    compatible = [
        version
        for version in payload
        if game_version in (version.get("game_versions") or ())
        and (
            not loader
            or resolved_type in LOADERLESS_TYPES
            or loader in (version.get("loaders") or ())
        )
    ]
    candidates = [
        version
        for version in compatible
        if allow_unstable or version.get("version_type") == "release"
    ]

    if not candidates:
        wanted = f"Minecraft {game_version}" + (f" + {loader}" if loader else "")
        # Only suggest the flag when a prerelease is genuinely what we filtered out.
        hint = " (only prereleases exist; try allow_unstable=True)" if compatible else ""
        raise ModError(f"'{project}' has no version for {wanted}{hint}.")

    # Two stable sorts: newest first, then stable-channel first wins over it.
    # ISO-8601 with a Z suffix compares correctly as a plain string. With
    # prefer_newest the second sort is skipped, so publish date decides alone.
    candidates.sort(key=lambda v: v.get("date_published") or "", reverse=True)
    if not prefer_newest:
        candidates.sort(key=lambda v: _STABILITY.get(v.get("version_type", ""), 9))
    return mod_file(candidates[0], resolved_type, project)


def mod_file(version: dict, project_type: str, project: str) -> ModFile:
    """The download and the requirements in one of Modrinth's version records."""
    files = version.get("files") or []
    chosen = next((f for f in files if f.get("primary")), files[0] if files else None)
    if not chosen or not chosen.get("url"):
        raise ModError(
            f"Version {version.get('version_number')} of '{project}' has no downloadable file."
        )

    return ModFile(
        project_id=version.get("project_id", ""),
        project_type=project_type,
        slug=project,
        version_id=version.get("id", ""),
        version_number=version.get("version_number", ""),
        name=version.get("name", ""),
        filename=_safe_filename(chosen.get("filename", "")),
        url=chosen["url"],
        size=int(chosen.get("size") or 0),
        sha1=str((chosen.get("hashes") or {}).get("sha1", "")),
        version_type=version.get("version_type", ""),
        date_published=version.get("date_published", ""),
        game_versions=tuple(version.get("game_versions") or ()),
        loaders=tuple(version.get("loaders") or ()),
        requires=tuple(
            (str(entry.get("project_id") or ""), str(entry.get("version_id") or ""))
            for entry in version.get("dependencies") or ()
            if isinstance(entry, dict) and entry.get("dependency_type") == "required"
            and (entry.get("project_id") or entry.get("version_id"))
        ),
        optional=tuple(
            str(entry["project_id"]) for entry in version.get("dependencies") or ()
            if isinstance(entry, dict) and entry.get("dependency_type") == "optional" and entry.get("project_id")
        ),
    )


def download_file(
    file: ModFile,
    directory: Path | str,
    on_progress: Optional[ProgressCallback] = None,
    overwrite: bool = False,
) -> Path:
    """Download a resolved file into the right subfolder of the game directory.

    Mods land in ``<directory>/mods/``, resource packs in
    ``<directory>/resourcepacks/``. Returns the path to the installed file.
    """
    root = Path(directory).expanduser().resolve()
    target_dir = _prepare_directory(root / subdirectory_for(file.project_type))
    destination = target_dir / file.filename

    def emit(status: str, current: int, total: int) -> None:
        if on_progress:
            on_progress(Progress(status, current, total, unit="bytes"))

    if destination.exists() and not overwrite:
        try:
            intact = not file.sha1 or _sha1(destination) == file.sha1
        except OSError:
            intact = False  # unreadable counts as corrupt: fetch it again
        if intact:
            size = destination.stat().st_size
            emit(f"Already installed: {file.filename}", size, size)
            return destination
        # Present but stale or corrupt -- fall through and fetch it again.

    partial = destination.with_name(destination.name + ".part")
    status = f"Downloading {file.filename}"

    # A dropped connection or a corrupt transfer is usually gone on the next
    # try; one blip should not fail a 30-mod pack install.
    written = 0
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            written = _download_once(file, partial, status, emit)
            break
        except _TransientDownloadError as exc:
            partial.unlink(missing_ok=True)
            if attempt == DOWNLOAD_ATTEMPTS:
                raise ModUnavailable(str(exc)) from exc
            time.sleep(DOWNLOAD_RETRY_DELAY_S * 2 ** (attempt - 1))

    try:
        disk.replace(partial, destination)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise ModError(f"Could not move {file.filename} into {target_dir}. {disk.explain(exc)}") from exc

    emit(f"Installed {file.filename}", written, written)
    return destination


class _TransientDownloadError(ModError):
    """A download failure worth trying again: network, server-side or corrupt."""


def _download_once(
    file: ModFile,
    partial: Path,
    status: str,
    emit: Callable[[str, int, int], None],
) -> int:
    """One attempt at fetching ``file`` into ``partial``. Returns bytes written.

    Raises ``_TransientDownloadError`` for what a retry could fix and
    ``ModError`` for what it could not. Never leaves ``partial`` behind on a
    failure.
    """
    digest = hashlib.sha1()
    written = 0
    try:
        with _get_session().get(file.url, stream=True, timeout=TIMEOUT) as response:
            if response.status_code == 429 or response.status_code >= 500:
                raise _TransientDownloadError(
                    f"Could not download {file.filename}: Modrinth answered "
                    f"HTTP {response.status_code}. Try again in a minute."
                )
            if not response.ok:
                raise ModError(
                    f"Download failed with HTTP {response.status_code}: {file.url}"
                )

            page = net.is_web_page(response)
            total = int(response.headers.get("Content-Length") or file.size or 0)
            emit(status, 0, total)

            with partial.open("wb") as handle:
                for chunk in response.iter_content(CHUNK_SIZE):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
                    emit(status, written, total)
    except requests.RequestException as exc:
        partial.unlink(missing_ok=True)
        raise _TransientDownloadError(
            f"Could not download {file.filename}. {net.explain(exc)}"
        ) from exc
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise ModError(f"Failed writing {partial}. {disk.explain(exc)}") from exc
    except BaseException:
        # Ctrl-C included: never leave a half-written .part behind.
        partial.unlink(missing_ok=True)
        raise

    if written == 0:
        partial.unlink(missing_ok=True)
        raise _TransientDownloadError(f"{file.filename} downloaded as an empty file.")

    if page and (not file.sha1 or digest.hexdigest() != file.sha1):
        partial.unlink(missing_ok=True)
        raise ModUnavailable(f"Could not download {file.filename}. {net.explain(net.WebPage())}")
    if file.sha1 and digest.hexdigest() != file.sha1:
        partial.unlink(missing_ok=True)
        raise _TransientDownloadError(
            f"{file.filename} failed its SHA-1 check; the download was corrupt."
        )
    return written


def install_project(
    project: str,
    game_version: str,
    directory: Path | str,
    loader: Optional[str] = None,
    allow_unstable: bool = False,
    project_type: Optional[str] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> Path:
    """Resolve a project to a file and download it -- the two steps in one call."""
    file = resolve_version(
        project,
        game_version,
        loader=loader,
        allow_unstable=allow_unstable,
        project_type=project_type,
    )
    return download_file(file, directory, on_progress=on_progress)


@dataclass(frozen=True)
class Collection:
    """A Modrinth collection: a named, ordered bag of projects."""

    id: str
    name: str
    description: str
    project_ids: tuple[str, ...]


@dataclass(frozen=True)
class CollectionEntry:
    """What happened to one project when a collection was installed."""

    project_id: str
    title: str
    path: Optional[Path] = None
    filename: str = ""
    version_number: str = ""
    stable: bool = True
    error: str = ""
    # True when the failure was Modrinth or the network, not the mod: worth
    # retrying, and a reason not to call the install finished.
    retryable: bool = False

    @property
    def installed(self) -> bool:
        return self.path is not None


def retryable_failures(entries: Sequence[CollectionEntry]) -> list[CollectionEntry]:
    """The entries that failed for a reason a retry could fix.

    A pack install with none of these is finished, even if it skipped mods
    that have no build for this version -- those are recorded and re-offered.
    """
    return [entry for entry in entries if not entry.installed and entry.retryable]


def fetch_collection(collection: str) -> Collection:
    """Look up a Modrinth collection by its ID.

    Collections live only on the v3 API, which Modrinth still labels
    experimental, so this is the one call here that does not go through v2. A
    shape change there surfaces as ``ModError`` like any other failure.
    """
    payload = _api_get(f"/collection/{collection}", api_root=API_ROOT_V3)
    if not isinstance(payload, dict):
        raise ModError(f"Modrinth returned an unexpected collection '{collection}'.")

    projects = payload.get("projects")
    if not isinstance(projects, list):
        raise ModError(f"Modrinth collection '{collection}' listed no projects.")

    return Collection(
        id=str(payload.get("id", collection)),
        name=str(payload.get("name", collection)),
        description=str(payload.get("description", "")),
        project_ids=tuple(str(p) for p in projects),
    )


def project_titles(project_ids: Sequence[str]) -> dict[str, str]:
    """Human-readable names for a batch of project IDs, in one request.

    Used so a collection install can name what it is doing rather than reciting
    IDs. A project that cannot be looked up simply keeps its ID as its name.
    """
    if not project_ids:
        return {}

    payload = _api_get("/projects", {"ids": json.dumps(list(project_ids))})
    if not isinstance(payload, list):
        return {}

    titles: dict[str, str] = {}
    for project in payload:
        if not isinstance(project, dict):
            continue
        identifier = project.get("id")
        if identifier:
            titles[str(identifier)] = str(project.get("title") or identifier)
    return titles


def identify_files(paths: Sequence[Path | str]) -> dict[Path, str]:
    """Which Modrinth project each file came from, by its SHA-1, in one request.

    Files Modrinth does not know (made elsewhere, or edited) are simply absent
    from the result. Raises ModError when Modrinth cannot be asked.
    """
    by_hash: dict[str, list[Path]] = {}
    for item in paths:
        path = Path(item)
        try:
            by_hash.setdefault(_sha1(path), []).append(path)
        except OSError:
            continue
    if not by_hash:
        return {}

    payload = _api_post("/version_files", {"hashes": list(by_hash), "algorithm": "sha1"})
    if not isinstance(payload, dict):
        raise ModUnavailable("Modrinth sent an unexpected answer to a file lookup.")

    found: dict[Path, str] = {}
    for digest, version in payload.items():
        project_id = version.get("project_id") if isinstance(version, dict) else None
        if project_id:
            for path in by_hash.get(str(digest), []):
                found[path] = str(project_id)
    return found


@dataclass(frozen=True)
class FabricMod:
    """What a jar says about itself in its own ``fabric.mod.json``.

    This is the file Fabric reads at startup, so it is the only description of a
    mod that actually decides whether the game will boot. Modrinth's API is a
    catalogue on top of it and does not always agree: Sodium's jar has declared
    VulkanMod incompatible for years while Modrinth lists no dependencies for it
    at all. Anything that must match what the loader will do is read from here.
    """

    mod_id: str
    version: str
    minecraft: str
    breaks: dict[str, str]
    filename: str
    hard_breaks: tuple[str, ...] = ()


def read_fabric_metadata(jar: Path | str) -> Optional[FabricMod]:
    """Read a mod jar's own metadata, or None if it has none we understand."""
    path = Path(jar)
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo("fabric.mod.json").file_size > 1024 * 1024:
                return None
            raw = archive.read("fabric.mod.json").decode("utf-8")
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError, RuntimeError, EOFError, zlib.error):
        return None

    try:
        # Some mods ship a fabric.mod.json with trailing commas or comments;
        # those are not worth a parser, they are worth not crashing over.
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None

    depends = data.get("depends")
    depends = depends if isinstance(depends, dict) else {}
    declared_breaks: dict[str, str] = {}
    hard_breaks = []
    for key in ("breaks", "conflicts"):
        section = data.get(key)
        if isinstance(section, dict):
            for name, constraint in section.items():
                declared_breaks[str(name)] = str(constraint)
                if key == "breaks" and constraint == "*":
                    hard_breaks.append(str(name))

    return FabricMod(
        mod_id=str(data.get("id", "")),
        version=str(data.get("version", "")),
        minecraft=str(depends.get("minecraft", "")),
        breaks=declared_breaks,
        filename=path.name,
        hard_breaks=tuple(hard_breaks),
    )


def _enabled_mods(directory: Path | str) -> list[FabricMod]:
    folder = Path(directory).expanduser() / SUBDIRECTORY["mod"]
    return [meta for path in sorted(folder.glob("*.jar"))
            if (meta := read_fabric_metadata(path)) and meta.mod_id]


def blocking_pair(directory: Path | str) -> Optional[tuple[str, str]]:
    """Only unconditional Fabric 'breaks' prevent Play. 'conflicts' is advisory."""
    enabled = _enabled_mods(directory)
    ids = {meta.mod_id for meta in enabled}
    for meta in enabled:
        for other in meta.hard_breaks:
            if other in ids and other != meta.mod_id:
                return meta.mod_id, other
    return None


def _wrong_game_version(constraint: str, game_version: str) -> bool:
    """Check literal versions and simple wildcard families, leaving ranges to Modrinth."""
    if not constraint or any(c in constraint for c in "<>~^| ,[]"):
        return False
    version = constraint.removeprefix("=")
    if version.lower() in ("x", "*"):
        return False
    if version.lower().endswith((".x", ".*")):
        family = version[:-2]
        return game_version != family and not game_version.startswith(family + ".")
    return version != game_version


def conflicts_between(metadata: Sequence[FabricMod]) -> list[tuple[str, str, str]]:
    """Find pairs that declare each other incompatible.

    Returns ``(mod_id, blocked_id, constraint)`` for every declared break where
    the blocked mod is actually present. Only ``"*"`` -- meaning every version --
    is treated as certain; a version-ranged break is reported by the caller as a
    possibility rather than acted on, because deciding it needs the version
    predicate parser this deliberately does not have.
    """
    present = {meta.mod_id: meta for meta in metadata if meta.mod_id}
    found: list[tuple[str, str, str]] = []
    for meta in metadata:
        for blocked_id, constraint in meta.breaks.items():
            if blocked_id in present:
                found.append((meta.mod_id, blocked_id, constraint))
    return found


def _install_projects(
    project_ids: Sequence[str],
    game_version: str,
    directory: Path | str,
    loader: Optional[str] = MOD_LOADER_DEFAULT,
    allow_unstable: bool = True,
    prefer_newest: bool = True,
    on_progress: Optional[ProgressCallback] = None,
) -> list[CollectionEntry]:
    """Install a list of projects into one directory under the pack's rules.

    Shared by the pack install and by catching up on mods that were skipped
    earlier, so a mod arriving late goes through exactly the same checks: the
    jar's own game-version pin, and the conflicts the jars declare.
    """
    wanted = list(project_ids)
    try:
        titles = project_titles(wanted)
    except ModError:
        # Names are a nicety; each mod's own lookup below reports Modrinth
        # being unreachable properly, per mod, as retryable.
        titles = {}

    total = len(wanted)
    results: list[CollectionEntry] = []
    instance = Path(directory).expanduser()
    folder = _prepare_directory(instance / SUBDIRECTORY["mod"])
    clear_abandoned(instance, CANDIDATE_PREFIX)
    enabled = _enabled_mods(instance)
    disabled = {meta.mod_id for path in folder.glob("*.jar.disabled")
                if (meta := read_fabric_metadata(path)) and meta.mod_id}

    for index, project_id in enumerate(wanted):
        title = titles.get(project_id, project_id)

        if on_progress:
            on_progress(Progress(f"Installing {title}", index, total))

        file = None
        last_error: Optional[ModError] = None
        for unstable in ((False, True) if not prefer_newest else (True,)):
            try:
                file = resolve_version(
                    project_id,
                    game_version,
                    loader=loader,
                    allow_unstable=unstable or allow_unstable,
                    project_type="mod",
                    prefer_newest=prefer_newest,
                )
                break
            except ModError as exc:
                last_error = exc

        if file is None:
            # "No build" is an answer from Modrinth; not reaching it is not,
            # and must not be recorded as if this mod had no build.
            unreachable = isinstance(last_error, ModUnavailable)
            results.append(
                CollectionEntry(
                    project_id=project_id,
                    title=title,
                    error=(
                        str(last_error)
                        if unreachable
                        else f"no build for Minecraft {game_version}"
                    ),
                    retryable=unreachable,
                )
            )
            continue

        entry = CollectionEntry(
            project_id=project_id, title=title, filename=file.filename,
            version_number=file.version_number, stable=file.is_stable,
        )
        target = folder / file.filename
        try:
            # A retry can reuse a verified download, but must never overwrite
            # or discard a file the player already had.
            if target.exists():
                if file.sha1 and _sha1(target) == file.sha1:
                    results.append(replace(entry, path=target))
                else:
                    results.append(replace(entry, error="already present with different contents"))
                continue
            with tempfile.TemporaryDirectory(prefix=CANDIDATE_PREFIX, dir=instance) as stage:
                path = download_file(file, stage)
                meta = read_fabric_metadata(path)
                if meta and _wrong_game_version(meta.minecraft, game_version):
                    results.append(replace(entry, error=f"built for Minecraft {meta.minecraft}, not {game_version}"))
                    continue
                results.append(_activate_mod(replace(entry, path=path), folder, enabled, disabled, meta))
        except (ModError, OSError) as exc:
            results.append(replace(entry, error=str(exc), retryable=True))

    if on_progress:
        on_progress(Progress("Finished", total, total))

    return results


def install_collection(
    collection: str,
    game_version: str,
    directory: Path | str,
    loader: Optional[str] = MOD_LOADER_DEFAULT,
    allow_unstable: bool = True,
    prefer_newest: bool = True,
    extra_projects: Sequence[str] = (),
    preferred_projects: Sequence[str] = (),
    on_progress: Optional[ProgressCallback] = None,
) -> list[CollectionEntry]:
    """Install a collection into one game directory, and report on every project.

    Three rules, each learned from a launch that failed:

    * **A mod with no build for this exact Minecraft version is skipped, never
      approximated.** Modrinth's per-version ``game_versions`` decides, not the
      filename. A jar that additionally pins one exact game version in its own
      ``fabric.mod.json`` is checked against that too and dropped if it
      disagrees, because that pin is what Fabric will enforce at startup.
    * **Mods that declare each other incompatible are never both kept.** The
      declaration is read from the jars, since Modrinth's dependency list does
      not carry it -- Sodium has broken VulkanMod for years with nothing on
      Modrinth to say so.
    * **``directory`` is expected to be per-version.** Builds for two Minecraft
      versions in one mods folder make Fabric refuse to start, so callers pass an
      isolated instance directory rather than a shared ``.minecraft``.

    ``extra_projects`` are installed after the collection and take part in the
    same checks, which is how an alternative renderer gets offered without
    risking it landing beside one it conflicts with.

    ``preferred_projects`` are installed *before* the collection, so they win any
    declared conflict whatever order the collection lists its mods in -- which
    is how Sodium is kept over VulkanMod. If a preferred mod has no build for
    this version, it is skipped and the collection's own pick stands.

    Whatever could not be installed is written to the instance's skip list, so a
    later session can re-check whether a build has appeared since.
    """
    found = fetch_collection(collection)
    wanted = list(dict.fromkeys((*preferred_projects, *found.project_ids, *extra_projects)))
    results = _install_projects(
        wanted, game_version, directory,
        loader=loader, allow_unstable=allow_unstable,
        prefer_newest=prefer_newest, on_progress=on_progress,
    )
    record_skipped(directory, results)
    return results

def ranged_conflict_warnings(directory: Path | str) -> list[str]:
    """Possible conflicts in a mods folder that need a version range to settle.

    Separate from the certain ones because these are not acted on. A mod saying
    it breaks *some* versions of another is common and usually already satisfied;
    reporting it is useful, silently deleting on a guess is not.
    """
    folder = Path(directory).expanduser() / SUBDIRECTORY["mod"]
    try:
        jars = sorted(folder.glob("*.jar"))
    except OSError:
        return []

    metas = [meta for meta in (read_fabric_metadata(jar) for jar in jars) if meta]
    by_id = {meta.mod_id: meta for meta in metas}

    warnings: list[str] = []
    for blocker, blocked, constraint in conflicts_between(metas):
        if constraint == "*":
            continue
        other = by_id.get(blocked)
        warnings.append(
            f"{blocker} declares it breaks {blocked} {constraint}"
            + (f" (you have {other.version})" if other else "")
        )
    return warnings

# Where an instance remembers what could not be installed for it.
SKIPPED_FILENAME = "maestro-skipped.json"


@dataclass(frozen=True)
class SkippedMod:
    """A project that had no usable build when the pack was installed."""

    project_id: str
    title: str
    reason: str


def _write_json_atomic(path: Path, payload: object) -> None:
    """Write JSON beside ``path`` and rename it into place, so a crash or a
    full disk mid-write leaves the old file rather than half of a new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    disk.replace(temp, path)


def skipped_path(directory: Path | str) -> Path:
    """Where the skip list for an instance directory lives."""
    return Path(directory).expanduser() / SKIPPED_FILENAME


def record_skipped(directory: Path | str, entries: Sequence[CollectionEntry]) -> Path:
    """Remember which projects were skipped, so they can be retried later.

    Written even when nothing was skipped, because an empty list is the
    difference between "nothing to catch up on" and "never installed here".
    """
    path = skipped_path(directory)
    payload = [
        {"project_id": entry.project_id, "title": entry.title, "reason": entry.error}
        for entry in entries
        if not entry.installed
    ]
    try:
        _write_json_atomic(path, payload)
    except OSError as exc:
        raise ModError(f"Could not record skipped mods in {path}. {disk.explain(exc)}") from exc
    return path


def load_skipped(directory: Path | str) -> list[SkippedMod]:
    """Read back what was skipped. Missing or unreadable means nothing known."""
    try:
        payload = json.loads(skipped_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, list):
        return []

    skipped: list[SkippedMod] = []
    for item in payload:
        if isinstance(item, dict) and item.get("project_id"):
            skipped.append(
                SkippedMod(
                    project_id=str(item["project_id"]),
                    title=str(item.get("title") or item["project_id"]),
                    reason=str(item.get("reason") or ""),
                )
            )
    return skipped


def _write_skipped(directory: Path | str, skipped: Sequence[SkippedMod]) -> None:
    path = skipped_path(directory)
    payload = [
        {"project_id": s.project_id, "title": s.title, "reason": s.reason} for s in skipped
    ]
    try:
        _write_json_atomic(path, payload)
    except OSError as exc:
        raise ModError(f"Could not record skipped mods in {path}. {disk.explain(exc)}") from exc


def remember_skipped(directory: Path | str, project_id: str, title: str, reason: str) -> None:
    """Add one project to an instance's skip list, keeping everything else on it."""
    kept = [item for item in load_skipped(directory) if item.project_id != project_id]
    _write_skipped(directory, kept + [SkippedMod(project_id, title, reason)])


def forget_skipped(directory: Path | str, project_id: str) -> None:
    """Take one project off an instance's skip list, if it is there."""
    current = load_skipped(directory)
    kept = [item for item in current if item.project_id != project_id]
    if len(kept) != len(current):
        _write_skipped(directory, kept)


def recheck_skipped(
    directory: Path | str,
    game_version: str,
    loader: Optional[str] = MOD_LOADER_DEFAULT,
    prefer_newest: bool = True,
) -> list[SkippedMod]:
    """Which previously skipped projects now have a build for this version.

    Asks Modrinth again for each one. A mod with no build for a brand-new
    Minecraft version usually gets one within weeks, and nothing else would ever
    notice -- the pack install already happened and will not run again by itself.

    Returns only the ones that would now install. Nothing is downloaded here;
    deciding to install is the caller's, and the caller is expected to ask first.
    """
    available: list[SkippedMod] = []
    for entry in load_skipped(directory):
        # Older skip lists also contain deliberate exclusions. A matching
        # Modrinth tag alone cannot overturn a conflict declared by the jar.
        if entry.reason.startswith(("conflicts with ", "built for Minecraft ", "already present")):
            continue
        try:
            resolve_version(
                entry.project_id,
                game_version,
                loader=loader,
                allow_unstable=True,
                project_type="mod",
                prefer_newest=prefer_newest,
            )
        except ModError:
            continue
        available.append(entry)
    return available


def _activate_mod(
    entry: CollectionEntry, folder: Path, enabled: list[FabricMod], disabled: set[str],
    meta: Optional[FabricMod],
) -> CollectionEntry:
    """Check a staged jar against the active instance before making it visible."""
    if entry.path is None:
        return entry
    target = folder / entry.filename
    reason = ""
    if (target.exists() or target.with_name(target.name + ".disabled").exists()
            or (meta and meta.mod_id in disabled)):
        reason = "already present in Mods"
    elif meta and meta.mod_id:
        for current in enabled:
            if current.mod_id == meta.mod_id:
                reason = "already present in Mods"
                break
            if current.breaks.get(meta.mod_id) == "*" or meta.breaks.get(current.mod_id) == "*":
                reason = f"conflicts with {current.mod_id}"
                break
    if reason:
        return replace(entry, path=None, error=reason)
    try:
        disk.rename(entry.path, target)
    except OSError as exc:
        return replace(entry, path=None, error=f"Could not add {entry.title} to Mods. {disk.explain(exc)}", retryable=True)
    if meta and meta.mod_id:
        enabled.append(meta)
    return replace(entry, path=target)


def install_skipped(
    directory: Path | str,
    game_version: str,
    projects: Sequence[str],
    loader: Optional[str] = MOD_LOADER_DEFAULT,
    on_progress: Optional[ProgressCallback] = None,
) -> list[CollectionEntry]:
    """Install specific projects into an instance and refresh its skip list.

    Goes through the same checks as a pack install -- the jar's own game-version
    pin and its declared conflicts -- because a mod arriving late is no more
    trustworthy than one that arrived on time.
    """
    results = _install_projects(
        projects, game_version, directory, loader=loader,
        prefer_newest=True, on_progress=on_progress,
    )

    # Anything still not installable stays on the list, and anything that made it
    # comes off; otherwise the same mod is offered every session forever.
    remaining = load_skipped(directory)
    checked_ids = {entry.project_id for entry in results}
    still_skipped = [item for item in remaining if item.project_id not in checked_ids]
    for entry in results:
        if not entry.installed and entry.project_id not in {s.project_id for s in still_skipped}:
            still_skipped.append(
                SkippedMod(entry.project_id, entry.title, entry.error)
            )

    _write_skipped(directory, still_skipped)
    return results
