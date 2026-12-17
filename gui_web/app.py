"""MaestroLauncher's web frontend, hosted in a native window.

M8 slice 1 was the static shell, nothing wired to ``core``. Slice 5 wired the
version selector to ``core.installer``. This slice adds About (reads
``core.__version__``, nothing else) and Content -- Modrinth search, install,
and local file import via ``core.mods``/``core.imports``. Everything here is
read-only against ``core``: it calls what is already there and changes
nothing about how it works.

Content's drag-and-drop needs a real filesystem path, not just bytes, since a
dropped mod jar or resource pack can be far larger than the background image
the earlier bytes-over-the-bridge approach was built for. WebView2 only hands
out a real path through pywebview's ``window.dom`` event API rather than the
plain js_api bridge, so that one interaction is wired differently from
everything else here -- see ``_register_content_dropzone``.

It replaced the CustomTkinter app (``gui/``), which was retired at the end of M8.

    python gui_web/app.py
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import dataclasses
import io
import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Callable, Optional

# ``core`` is a package at the project root, one level above this file. Run
# directly (``python gui_web/app.py``), Python puts gui_web/ on sys.path, not
# the root, so ``import core`` would fail without this -- main.py avoids the
# problem by living at the root itself, but this module's own docstring says
# to run it standalone, so it has to add the root back itself.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import requests
import webview
from PIL import Image, UnidentifiedImageError

from core import __version__ as APP_VERSION
from core import auth, imports, installer, launch, migration, mods, singleton, update, worlds
from core.auth import Account, AuthError, LoginCancelled, LoginRequired
from core.installer import InstallError, Progress
from core.launch import LaunchError
from core.mods import ModError
from gui_web import dialogs


def _web_root() -> Path:
    """Where the frontend's files are, running from source or frozen.

    PyInstaller unpacks a one-file build into a temp directory and points
    ``sys._MEIPASS`` at it; MaestroLauncher.spec puts ``gui_web/web`` in
    there. Deriving it from ``__file__`` instead happens to land in the same
    place, but only because PyInstaller fabricates a ``__file__`` under that
    same directory for a module that no longer exists on disk. Saying which
    one is meant costs nothing and does not depend on that staying true.
    """
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        return Path(bundled) / "gui_web" / "web"
    return Path(__file__).resolve().parent / "web"


WEB_ROOT = _web_root()
INDEX = WEB_ROOT / "index.html"

WINDOW_TITLE = "MaestroLauncher"
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 760
MIN_SIZE = (1024, 640)

# Matches --bg in styles.css. Set on the window too so the native frame does not
# flash white before the first paint.
BACKGROUND = "#0a0a0a"

# The one mod loader Content searches and installs for. Vanilla can be
# played too, but it loads no mods, so there is nothing else to filter by --
# core.mods drops this filter by itself for the project types that have no
# loader.
MOD_LOADER = "fabric"

# What the version selector offers per Minecraft version: plain Fabric,
# Fabric plus the optimization pack, and the unmodded game.
VARIANTS = ("fabric", "optimized", "vanilla")
VARIANT_LABELS = {"fabric": "Fabric", "optimized": "Fabric · Optimized", "vanilla": "Vanilla"}

# Enough to fill the list without a scrollbar marathon.
CONTENT_SEARCH_LIMIT = 10

# Same treatment as the bundled screenshot: cap the long edge and re-encode
# as JPEG so a phone photo dropped in here doesn't ship at multiple megabytes.
MAX_BACKGROUND_DIM = 1920
BACKGROUND_JPEG_QUALITY = 85


def data_dir() -> Path:
    """Where the launcher keeps its own files. Never the game directory --
    that is a caller-supplied argument everywhere in ``core``, not this."""
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / ".maestrolauncher"
    directory = base / "MaestroLauncher"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def custom_background_path() -> Path:
    return data_dir() / "background.jpg"


def settings_path() -> Path:
    """The launcher's own settings that Python needs before the page has
    loaded -- the game folder, so far. The page keeps its own copy in
    localStorage too; this one is what survives that being cleared."""
    return data_dir() / "settings.json"


def webview_storage_path() -> Path:
    """WebView2's profile: localStorage, cache, cookies. Kept beside the
    launcher's other files so it survives a restart -- see start_options()."""
    return data_dir() / "webview"


def start_options() -> dict:
    """Keyword arguments for ``webview.start()``.

    pywebview defaults to private mode, which gives WebView2 a throwaway
    InPrivate profile deleted on close -- every setting the page keeps in
    localStorage (game folder, memory, keep-open) was wiped on every launch.
    A persistent profile also makes pywebview serve the page from its fixed
    default port rather than a random one, so the page's origin -- which
    localStorage is keyed by -- is the same from one launch to the next.
    """
    options: dict = {"private_mode": False, "storage_path": str(webview_storage_path())}
    if not _port_free(STABLE_HTTP_PORT):
        # Something else holds the usual port. A free one still gives a
        # working window; only the page's localStorage starts empty this
        # session (the game folder is safe in settings.json).
        LOG.warning("Port %s is in use; serving the page on a free port.", STABLE_HTTP_PORT)
        options["http_port"] = _free_port()
    return options


# pywebview's DEFAULT_HTTP_PORT, which it uses whenever private mode is off.
STABLE_HTTP_PORT = 42001


def _port_free(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _read_settings() -> dict:
    try:
        raw = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_saved_game_folder() -> Optional[Path]:
    """The game folder chosen last session, if it is still a folder.

    A saved folder that is not there right now (an unplugged drive, say)
    is ignored rather than forgotten: the default is used this time, and
    the choice comes back once the folder does.
    """
    saved = _read_settings().get("gameFolder")
    if not isinstance(saved, str) or not saved.strip():
        return None
    directory = Path(saved)
    if not directory.is_dir():
        LOG.warning("Saved game folder %s is not available; using the default.", directory)
        return None
    return directory


def save_game_folder(directory: Path) -> None:
    """Remember ``directory`` as the game folder. Best-effort: failing to
    write this costs a restart's memory of the choice, nothing more."""
    settings = _read_settings()
    settings["gameFolder"] = str(directory)
    path = settings_path()
    temp = path.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        LOG.exception("Could not save the game folder to %s", path)


def _configure_logging() -> logging.Logger:
    """The launcher's own log, separate from the per-game logs core.launch
    writes under the game directory.

    Those only exist once a game process actually spawns. A Play press that
    fails earlier -- install check, sign-in check, building the launch
    command -- used to leave nothing behind at all. This is what a future
    occurrence of that gets to point at instead.
    """
    logger = logging.getLogger("maestro")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(
        data_dir() / "launcher.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


LOG = _configure_logging()


def _compress_to_jpeg(raw: bytes) -> bytes:
    """Re-encode arbitrary PNG/JPEG bytes to a size-capped JPEG.

    Raises ``ValueError`` for anything that isn't PNG/JPEG and
    ``UnidentifiedImageError``/``OSError`` for bytes Pillow can't read at all
    -- the caller turns both into a plain ``{"ok": False}`` for the frontend.
    """
    with Image.open(io.BytesIO(raw)) as image:
        if image.format not in ("PNG", "JPEG"):
            raise ValueError(f"unsupported image format: {image.format}")
        image.load()
        rgb = image.convert("RGB")
    if rgb.width > MAX_BACKGROUND_DIM or rgb.height > MAX_BACKGROUND_DIM:
        rgb.thumbnail((MAX_BACKGROUND_DIM, MAX_BACKGROUND_DIM), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    rgb.save(buffer, format="JPEG", quality=BACKGROUND_JPEG_QUALITY)
    return buffer.getvalue()


def _as_data_url(jpeg_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


# The one mod loader this launcher installs. mll's Fabric installer always names
# its profile this way -- see mod_loader's own source -- so this is reading
# a stable convention, not guessing at one.
FABRIC_PROFILE_PREFIX = "fabric-loader-"

# How long a finished-job message stays up before the status line goes quiet
# again. Must match RESULT_DWELL_MS in web/app.js. Errors ignore this and stay.
RESULT_DWELL_MS = 6000

# An install fires progress ticks in the thousands and each one crossing into
# the page costs a real round trip, so they are coalesced: at most one update
# per interval, with the last one always delivered.
PROGRESS_INTERVAL_S = 0.1

# core.launch.RunningGame.wait() returning 0 is not a success signal -- the
# game exits 0 even when it never created a window, a fact this launcher
# already knew and forgot the moment Play grew a real implementation. It
# reported the process as "running" the instant it spawned, which is also
# true one line before a crash. scripts/test_launch.py verifies a real
# launch by reading the log instead, so this reuses its definition of
# "reached the main menu" rather than inventing a second one.
#
# The sound engine and the GUI texture atlas are both built while the main
# menu is constructed, so either arriving in the log is enough on its own.
MENU_MARKERS = ("Sound engine started", "OpenAL initialized", "textures/atlas")

# Generous on purpose: assets are already on disk by the time Play calls
# this (installing happens first), but a cold JVM, shader compilation or a
# slow machine can still take real time to get from spawn to menu.
PLAY_MENU_TIMEOUT_S = 90.0

# Minecraft writes this exact line, split across two "#@!@#" markers, when it
# crashes during startup -- the path after it is the crash report to point
# someone at instead of a bare "it didn't start".
_CRASH_REPORT_RE = re.compile(r"Crash report saved to:\s*#@!@#\s*(.+)")

# A Minecraft access token lasts about a day. A launcher left open past that
# used to launch with a dead one, and multiplayer then said "Invalid session".
# Renewed before Play once it is older than this.
ACCESS_TOKEN_MAX_AGE_S = 12 * 60 * 60

# What the game gets as its access token when Microsoft cannot be reached.
# Single-player starts with any token; multiplayer needs a real one. Long and
# unlike anything else in the command, because launch.redact() replaces the
# token wherever it appears in the logged command line.
OFFLINE_ACCESS_TOKEN = "maestro-offline-session"


def _is_network_failure(exc: BaseException) -> bool:
    """True when ``exc`` (or what it wraps) is the network, not the account."""
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    offline_type = getattr(auth, "AuthOffline", None)
    while current is not None and id(current) not in seen:
        if isinstance(current, requests.RequestException):
            return True
        if offline_type is not None and isinstance(current, offline_type):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


# The Azure application this launcher signs in as.
#
# Shipped in the clear on purpose. This is a PKCE public client -- the OAuth
# flow built precisely for apps that cannot keep a secret, which is every
# desktop app, since anything compiled into one can be read back out of it.
# The ID names the application; it authorises nothing on its own. Microsoft
# expects public clients to ship it, and the redirect URI plus PKCE are what
# actually stop someone else's app from using it to get tokens.
#
# The alternative was asking every person who installs this to register their
# own Azure app and then wait for Mojang to approve it, which is not a thing
# anyone would do.
#
# A .env beside the launcher still wins, so a development build can point at
# a different app registration without touching this.
CLIENT_ID = "acf0e9ef-541e-45e6-8e50-7c5b09250dcc"


def _env_file_candidates() -> list[Path]:
    """Where the Azure client ID might live: the project root, beside the exe,
    then the folder above it."""
    beside_exe = Path(sys.executable).resolve().parent
    return [_PROJECT_ROOT / ".env", beside_exe / ".env", beside_exe.parent / ".env"]


def _client_id() -> Optional[str]:
    """The client ID to sign in with: a local override, else the shipped one.

    auth.load_client_id checks MAESTRO_CLIENT_ID/AZURE_CLIENT_ID in the
    environment before it reads any file, so an environment variable beats a
    .env, which in turn beats the bundled default.
    """
    for candidate in _env_file_candidates():
        found = auth.load_client_id(candidate)
        if found:
            return found
    return CLIENT_ID or None


def _open_path(path: Path) -> None:
    """Open a file or folder with its default app. A seam the tests replace."""
    os.startfile(str(path))  # noqa: S606 -- Windows-only build


def _read_log(path: Path) -> str:
    """The game's log so far. Empty if it has not been created yet -- a race
    at the very start of a launch, not a reason to blow up watching it."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _close_game_log(game: launch.RunningGame) -> None:
    """Make sure the launcher's own handle on a finished game's log is
    closed. Nothing here ever wait()s on the game, and a handle left open
    per launch adds up over a long session."""
    try:
        game.wait(timeout=1.0)
    except Exception:  # noqa: BLE001 -- a still-running game or a closed handle: nothing to do
        pass


def _installed_fabric_profile(version: str, directory: Path) -> Optional[str]:
    """The Fabric profile already on disk for a Minecraft version, if any.

    Fabric's installer names its own profile and offers no way to predict the
    loader number in it, so the only honest way to find one already installed
    is to look at what inherits from this version.
    """
    for version_id in installer.installed_versions(directory):
        if not version_id.startswith(FABRIC_PROFILE_PREFIX):
            continue
        if installer.base_game_version(version_id, directory) == version:
            return version_id
    return None


class _Throttle:
    """Rate-limit progress ticks on their way to the page.

    100% is always let through, so the bar never stops one tick short of
    finished just because the last tick arrived too soon after the one before.
    """

    def __init__(self, emit: Callable[[Progress], None]) -> None:
        self._emit = emit
        self._last = 0.0

    def __call__(self, progress: Progress) -> None:
        now = time.monotonic()
        if progress.percent < 100 and now - self._last < PROGRESS_INTERVAL_S:
            return
        self._last = now
        self._emit(progress)


def _classify_installed(directory: Path) -> dict[str, dict[str, bool]]:
    """Group installed profiles by the Minecraft release they belong to.

    A Fabric profile, an optimized profile and a plain vanilla version each
    count as one of the three variants the selector offers. Vanilla is a
    version that inherits from nothing; anything else (a profile another
    launcher left, say) is still noted so the release sorts to the front,
    but starts every variant unchecked.
    """
    result: dict[str, dict[str, bool]] = {}

    def entry(version: str) -> dict[str, bool]:
        return result.setdefault(version, {variant: False for variant in VARIANTS})

    for version_id in installer.installed_versions(directory):
        if installer.is_optimized_profile(version_id):
            # Only once its pack finished: until then Play installs it again,
            # so the menu must not call it installed.
            base = installer.base_game_version(version_id, directory)
            complete = installer.optimized_pack_complete(
                installer.instance_directory(version_id, directory)
            )
            entry(base)["optimized"] = entry(base)["optimized"] or complete
        elif version_id.startswith(FABRIC_PROFILE_PREFIX):
            entry(installer.base_game_version(version_id, directory))["fabric"] = True
        elif installer.base_game_version(version_id, directory) == version_id:
            entry(version_id)["vanilla"] = True
        else:
            entry(version_id)
    return result


def _ordered_versions(directory: Path) -> tuple[list[dict], Optional[str]]:
    """Every version the selector should list, installed ones first.

    Offline is survivable: what is already on disk still has something to
    show even when Mojang cannot be reached, and only a token empty of
    *both* is a real failure.
    """
    classified = _classify_installed(directory)

    warning: Optional[str] = None
    try:
        releases = installer.list_releases()
    except InstallError as exc:
        if not classified:
            raise
        releases = []
        warning = f"{exc} Showing installed versions only."

    front = [v for v in releases if v in classified]
    orphans = [v for v in classified if v not in releases]
    back = [v for v in releases if v not in classified]
    order = front + orphans + back

    versions = [
        {
            "version": v,
            "fabricInstalled": classified.get(v, {}).get("fabric", False),
            "optimizedInstalled": classified.get(v, {}).get("optimized", False),
            "vanillaInstalled": classified.get(v, {}).get("vanilla", False),
        }
        for v in order
    ]
    return versions, warning


class Api:
    """Exposed to the page as ``window.pywebview.api``.

    Every method returns a plain dict instead of raising, so a cancelled
    dialog or a corrupt file is a JS-side ``{"ok": False}`` rather than an
    unhandled promise rejection with a Python traceback in it.
    """

    def __init__(self) -> None:
        self._window: Optional["webview.Window"] = None
        self._account: Optional[Account] = None
        # When the account's access token was issued (time.monotonic()), or
        # None when not known -- see _session_for_play().
        self._account_obtained: Optional[float] = None
        # A saved login is being renewed on a background thread. Sign in
        # waits for it rather than renewing the same refresh token twice.
        self._restoring = False
        self._game: Optional[launch.RunningGame] = None
        # One long job at a time, guarded by a busy flag: the inputs
        # are locked while one runs, and a second press must not start a
        # parallel install over the top of the first.
        self._busy = False
        self._busy_lock = threading.Lock()
        # The page only ever names a version; what gets downloaded and run
        # comes from here, never from anything the page passes in.
        self._update_info: Optional[update.UpdateInfo] = None
        # The game folder every job works in: last session's choice, saved
        # beside the custom background, else the default. The page also
        # pushes its remembered choice in at startup through
        # set_game_folder(). Every worker reads this once, at its start, so
        # a change mid-job cannot split one job across two folders.
        self._directory: Path = load_saved_game_folder() or installer.default_directory()
        # Bumped every time the folder actually changes. A worker that reads
        # the folder (version list, login restore) notes the generation it
        # started in and drops its results if it no longer matches, so a
        # slow answer for the old folder cannot land on top of the new one.
        # The lock makes "still current?" and the push that follows one step.
        self._folder_generation = 0
        self._folder_lock = threading.Lock()
        # Once per (folder, version) per session: the
        # skipped-mods re-check is a network round trip per mod, and the
        # world warning is only useful on the first Play, not the fifth.
        self._skipped_checked: set[tuple[str, str]] = set()
        self._world_warned: set[tuple[str, str]] = set()
        # The version the page last said is selected, so a skipped-mods
        # re-check that finishes after they moved on does not ambush them.
        self._selected_version: Optional[str] = None
        self._selected_variant: Optional[str] = None

    def bind(self, window: "webview.Window") -> None:
        self._window = window

    def _folder_snapshot(self) -> tuple[Path, int]:
        """The game folder and its generation, read together."""
        with self._folder_lock:
            return self._directory, self._folder_generation

    def _while_current(self, generation: int, send: Callable[[], None]) -> bool:
        """Run ``send`` only if the folder has not changed since ``generation``.

        Held under the folder lock, so set_game_folder() cannot change the
        folder between the check and the push: a stale result either lands
        before the change (and the page's reload after it replaces it) or
        not at all. Returns False when the result was dropped.
        """
        with self._folder_lock:
            if generation != self._folder_generation:
                return False
            send()
            return True

    # -- job bookkeeping: busy state, status line, progress bar --------------

    def _claim(self) -> bool:
        """Take the busy flag, or report that something else already has it."""
        with self._busy_lock:
            if self._busy:
                return False
            self._busy = True
        self._push("job", "onBusy", True)
        return True

    def _release(self) -> None:
        with self._busy_lock:
            self._busy = False
        self._push("job", "onBusy", False)

    def _status(self, text: str) -> None:
        """Say what is happening. Stays up until something replaces it."""
        LOG.info(text)
        self._push("job", "onStatus", text)

    def _result(self, text: str) -> None:
        """Report a finished job. Clears itself after a few seconds."""
        LOG.info(text)
        self._push("job", "onResult", text)

    def _failed(self, text: str) -> None:
        """Report a problem. Stays up until the next action."""
        LOG.error(text)
        self._push("job", "onError", text)

    def _notice(self, text: str) -> None:
        """Say something that must be read but is not a failure. Stays up
        until the next job starts, like an error, without the error tone."""
        LOG.warning(text)
        self._push("job", "onNotice", text)

    def _confirm(self, title: str, message: str) -> bool:
        """Ask OK/Cancel in a native dialog owned by the launcher window.

        Blocks the calling thread until answered, so only ever call this
        from a worker or a js_api call, never anything the page is waiting
        on to paint. No window means nobody to ask, which counts as yes:
        a warning must never be the thing that stops a job by itself.
        """
        if self._window is None:
            return True
        try:
            return dialogs.confirm(self._window, title, message)
        except Exception:  # noqa: BLE001 -- a dialog failing is not a reason to refuse
            LOG.exception("Confirmation dialog failed: %s", title)
            return True

    def _show_report(self, title: str, summary: str, sections: list[dict]) -> None:
        """Open the report dialog in the page. Stays until dismissed.

        ``sections`` is ``[{"heading": str, "items": [str, ...]}, ...]``.
        """
        LOG.info("%s: %s %s", title, summary, sections)
        self._push("report", "onShow", {"title": title, "summary": summary, "sections": sections})

    def _reporter(self) -> Callable[[Progress], None]:
        """A throttled progress callback to hand to any core function."""

        def emit(progress: Progress) -> None:
            self._push(
                "job",
                "onProgress",
                {"status": progress.status, "percent": progress.percent},
            )

        return _Throttle(emit)

    # -- background image --------------------------------------------------

    def pick_background(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=("Images (*.png;*.jpg;*.jpeg)",),
            )
        except Exception as exc:  # native dialog can fail for reasons outside our control
            return {"ok": False, "error": str(exc)}
        if not selection:
            return {"ok": False, "cancelled": True}
        try:
            raw = Path(selection[0]).read_bytes()
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return self._import(raw)

    def import_background_data(self, data_url: str) -> dict:
        """Used for drag-and-drop: the browser reads the dropped file into a
        data URL client-side since a dropped ``File`` carries no real path in
        a WebView2/Chromium sandbox, then hands the bytes over here."""
        try:
            _, encoded = data_url.split(",", 1)
            raw = base64.b64decode(encoded)
        except (ValueError, binascii.Error):
            return {"ok": False, "error": "malformed image data"}
        return self._import(raw)

    def _import(self, raw: bytes) -> dict:
        try:
            jpeg_bytes = _compress_to_jpeg(raw)
        except (UnidentifiedImageError, ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        path = custom_background_path()
        temp = path.with_name(path.name + ".tmp")
        try:
            temp.write_bytes(jpeg_bytes)
            os.replace(temp, path)
        except OSError as exc:
            return {"ok": False, "error": f"Could not save the background: {exc}"}
        return {"ok": True, "dataUrl": _as_data_url(jpeg_bytes)}

    def reset_background(self) -> dict:
        try:
            custom_background_path().unlink(missing_ok=True)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def get_custom_background(self) -> dict:
        path = custom_background_path()
        if not path.is_file():
            return {"ok": True, "dataUrl": None}
        try:
            return {"ok": True, "dataUrl": _as_data_url(path.read_bytes())}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    # -- versions ------------------------------------------------------------
    #
    # Work that can take a network round trip runs on a plain background
    # thread, off the thread that has to keep drawing, and status/progress/
    # results are delivered back through ``window.evaluate_js`` (documented
    # safe from any thread) rather than returned, so the call that kicks a
    # job off returns immediately.

    def list_versions(self) -> dict:
        """Kick off the version fetch. Results arrive via window.__maestro.versions."""
        threading.Thread(
            target=self._list_versions_worker, daemon=True, name="maestro-versions"
        ).start()
        return {"ok": True}

    def _list_versions_worker(self) -> None:
        # Everything this pushes is about one folder. If the folder changes
        # while the Mojang round trip is in flight, the page has already
        # asked for the new folder's list, and this one is dropped --
        # status, error and notice included -- rather than racing it.
        directory, generation = self._folder_snapshot()

        def send(send_now: Callable[[], None]) -> bool:
            dropped = not self._while_current(generation, send_now)
            if dropped:
                LOG.info("Dropping the version list for %s: the game folder changed.", directory)
            return not dropped

        def starting() -> None:
            self._push("versions", "onStatus", "Checking installed versions...")
            self._status("Fetching the version list from Mojang...")
            self._push("versions", "onStatus", "Fetching the release list from Mojang...")

        def failed(menu_message: str, status_message: str) -> Callable[[], None]:
            def push() -> None:
                self._push("versions", "onError", menu_message)
                self._failed(status_message)

            return push

        if not send(starting):
            return
        # Before listing: the menu reads the optimized instances' pack markers,
        # which a migration may be about to write.
        migrated = self._run_migration(directory)
        try:
            versions, warning = _ordered_versions(directory)
        except InstallError as exc:
            send(failed(str(exc), f"Could not load versions: {exc}"))
            return
        except Exception as exc:  # noqa: BLE001 -- e.g. a malformed profile in a chosen folder
            LOG.exception("Listing versions in %s failed unexpectedly", directory)
            send(failed(f"could not read {directory}", f"Could not load versions from {directory}: {exc!r}"))
            return

        def loaded() -> None:
            # The folder rides along so the page can tell, too, which folder
            # a list belongs to.
            self._push(
                "versions",
                "onLoaded",
                {"versions": versions, "warning": warning, "directory": str(directory)},
            )
            # Nothing to report: the version menu is the result.
            self._status(warning or "")

        if not send(loaded):
            return
        if migrated:
            send(lambda: self._notice(migrated))
        # A shared mods folder holding several versions is the exception,
        # because that is what stops a launch, and it stays up rather than
        # clearing.
        mixed = self._shared_mods_warning(directory)
        if mixed:
            send(lambda: self._notice(mixed))

    @staticmethod
    def _shared_mods_warning(directory: Path) -> Optional[str]:
        """Say so when the old shared mods folder holds builds for several
        versions.

        Not touched and not migrated -- that folder was filled by hand and is
        not ours to empty. But it is exactly what stops Fabric from starting,
        so leaving it unmentioned would be unhelpful.
        """
        try:
            groups = installer.mixed_version_mods(directory)
        except Exception:  # noqa: BLE001 -- a heads-up must never break the version list
            LOG.exception("Could not inspect the shared mods folder in %s", directory)
            return None
        declared = {key: names for key, names in groups.items() if key != "unknown"}
        if len(declared) < 2:
            return None
        summary = "; ".join(f"{key} ({len(names)})" for key, names in sorted(declared.items()))
        return (
            f"Heads up: {installer.shared_mods_directory(directory)} holds mods for "
            f"several Minecraft versions -- {summary}. Nothing here uses that folder "
            "any more (each version has its own), but the old launcher profiles do, "
            "and Fabric will refuse to start with mixed versions in it."
        )

    def _run_migration(self, directory: Path, version: Optional[str] = None) -> Optional[str]:
        """Move older installs to separate Fabric / Optimized instances.

        Returns one short line to show, or None. Every detail goes to the
        log. Never raises: a migration that cannot finish leaves things as
        they were and is retried next time.
        """
        try:
            if version is None:
                notes = migration.migrate_all(directory)
            else:
                notes = migration.migrate_version(version, directory)
        except Exception:  # noqa: BLE001 -- must never stop the launcher
            LOG.exception("Separating instances in %s failed", directory)
            return None
        if not notes:
            return None
        for note in notes:
            LOG.warning("Instance migration: %s", note)
        return (
            "Plain Fabric and Fabric · Optimized now have separate folders "
            f"({len(notes)} change(s); details in launcher.log)."
        )

    def _migrate_for(self, version: str, directory: Path) -> None:
        """The per-version migration, for jobs that resolve an instance."""
        if not version:
            return
        line = self._run_migration(directory, version)
        if line:
            self._show_report("Instances separated", line, [])

    def install_variant(self, version: str, variant: str) -> dict:
        """Install the Fabric, Fabric+Optimized or vanilla profile for ``version``.

        Fire-and-forget like :meth:`list_versions`: progress and the outcome
        arrive through window.__maestro.versions so a slow install cannot
        block the page waiting on this call to return.
        """
        if variant not in VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        threading.Thread(
            target=self._install_variant_worker,
            args=(version, variant),
            daemon=True,
            name="maestro-install",
        ).start()
        return {"ok": True}

    def _install_variant_worker(self, version: str, variant: str) -> None:
        directory = self._directory
        report = self._reporter()

        def on_progress(progress: Progress) -> None:
            # Two audiences for the same tick: the row in the version menu
            # draws its own inline bar, and the shared status line below Play
            # reports whatever is happening anywhere.
            self._push(
                "versions",
                "onInstallProgress",
                {
                    "version": version,
                    "variant": variant,
                    "status": progress.status,
                    "percent": progress.percent,
                },
            )
            report(progress)

        try:
            self._ensure_profile(version, variant, directory, on_progress)
        except Exception as exc:  # noqa: BLE001 -- anything else would keep the launcher locked
            if not isinstance(exc, (InstallError, ModError)):
                LOG.exception("Installing %s/%s failed unexpectedly", version, variant)
            self._push(
                "versions",
                "onInstallError",
                {"version": version, "variant": variant, "error": str(exc)},
            )
            self._failed(f"Could not install {version}: {exc}")
            self._release()
            return
        self._push("versions", "onInstallComplete", {"version": version, "variant": variant})
        self._result(f"{version} {VARIANT_LABELS[variant]} is ready -- press Play.")
        self._release()

    # -- account -------------------------------------------------------------

    def restore_account(self) -> dict:
        """Bring back a saved login on startup, without opening a browser.

        Deliberately ``auth.refresh`` rather than ``auth.login_or_refresh``,
        because the latter falls through to an interactive login when the
        saved token is dead, and a browser opening by itself because the
        launcher started is not something anyone asked for. A token that will not renew just leaves
        the panel signed out, with Sign in right there.
        """
        self._restoring = True
        threading.Thread(
            target=self._restore_account_worker, daemon=True, name="maestro-restore"
        ).start()
        return {"ok": True}

    def _restore_account_worker(self) -> None:
        try:
            self._restore_account()
        except Exception:  # noqa: BLE001 -- a restore must never leave Sign in blocked
            LOG.exception("Restoring the saved login failed unexpectedly")
            self._push("account", "onSignedOut", {"message": None})
        finally:
            self._restoring = False

    def _restore_account(self) -> None:
        # The saved login lives inside the game folder, alongside versions
        # and mods, so a login restored for a folder that is no longer the
        # current one is dropped rather than signing the new folder in.
        directory, generation = self._folder_snapshot()

        def push(event: str, payload: dict) -> bool:
            return self._while_current(generation, lambda: self._push("account", event, payload))

        saved = auth.load_account(directory)
        if saved is None or not saved.refresh_token:
            push("onSignedOut", {"message": None})
            return

        client_id = _client_id()
        if client_id is None:
            push(
                "onSignedOut",
                {
                    "username": saved.username,
                    "message": (
                        f"Signed in as {saved.username} last time, but there is no Azure "
                        "client ID to renew it with. See PLAN.md M0."
                    ),
                },
            )
            return

        if not push("onRestoring", {"username": saved.username}):
            return
        try:
            account = auth.refresh(client_id, saved.refresh_token)
            auth.save_account(account, directory)
        except LoginRequired:
            # The normal end of a token's life, not an error worth shouting
            # about. Say it once and leave the panel signed out.
            push(
                "onSignedOut",
                {
                    "username": saved.username,
                    "message": "Your saved login expired. Sign in again to play.",
                },
            )
            return
        except AuthError as exc:
            if _is_network_failure(exc):
                # Offline. Keep the saved login so single-player still works;
                # Play tries to renew it again, and goes online if it can.
                def offline() -> None:
                    self._account = saved
                    self._account_obtained = None
                    self._push(
                        "account",
                        "onSignedIn",
                        {"username": saved.username or "Player", "uuid": saved.uuid, "offline": True},
                    )
                    self._notice(
                        "Could not reach Microsoft to check your login, so you are signed in "
                        "offline: single-player works, multiplayer needs the internet."
                    )

                if not self._while_current(generation, offline):
                    LOG.info("Dropping the offline login for %s: the game folder changed.", directory)
                return
            push(
                "onSignedOut",
                {
                    "username": saved.username,
                    "message": f"Could not restore your login: {exc} Click Sign in to try again.",
                },
            )
            return

        def signed_in() -> None:
            self._account = account
            self._account_obtained = time.monotonic()
            self._push("account", "onSignedIn", {"username": account.username, "uuid": account.uuid})

        if not self._while_current(generation, signed_in):
            LOG.info("Dropping the login restored for %s: the game folder changed.", directory)

    def sign_in(self) -> dict:
        """Interactive Microsoft login, browser and all, off the UI thread."""
        client_id = _client_id()
        if client_id is None:
            return {
                "ok": False,
                "error": (
                    "No Azure client ID. Put MAESTRO_CLIENT_ID=<the id> in a .env file "
                    "beside the launcher. See PLAN.md M0."
                ),
            }
        if self._restoring:
            # Renewing the same refresh token twice at once can burn it, and
            # the restore is about to sign them in anyway.
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        threading.Thread(
            target=self._sign_in_worker, args=(client_id,), daemon=True, name="maestro-login"
        ).start()
        return {"ok": True}

    def _sign_in_worker(self, client_id: str) -> None:
        directory = self._directory
        self._status("Opening your browser to sign in with Microsoft...")
        try:
            # login_or_refresh here, unlike restore: this one was asked for, so
            # falling through to a browser is exactly what was wanted.
            account = auth.login_or_refresh(client_id, directory, on_status=self._status)
        except LoginCancelled:
            self._failed("Sign in was cancelled.")
            self._push("account", "onSignedOut", {"message": None})
            self._release()
            return
        except Exception as exc:  # noqa: BLE001 -- AuthError, or anything that would keep the lock
            if not isinstance(exc, AuthError):
                LOG.exception("Sign in failed unexpectedly")
            self._failed(f"Sign in failed: {exc} Click Sign in to try again.")
            self._push("account", "onSignedOut", {"message": None})
            self._release()
            return

        self._account = account
        self._account_obtained = time.monotonic()
        self._push("account", "onSignedIn", {"username": account.username, "uuid": account.uuid})
        self._result(f"Signed in as {account.username}.")
        self._release()

    def sign_out(self) -> dict:
        """Forget the saved login. A game already running is left alone."""
        try:
            auth.clear_account(self._directory)
        except AuthError as exc:
            return {"ok": False, "error": str(exc)}
        self._account = None
        self._account_obtained = None
        self._push("account", "onSignedOut", {"message": None})
        self._result("Signed out.")
        return {"ok": True}

    # -- play ----------------------------------------------------------------

    def _signed_in(self) -> bool:
        """An account Play can use: a live session, or a saved login kept
        while offline (see _restore_account) that Play renews first."""
        account = self._account
        return account is not None and bool(account.access_token or account.refresh_token)

    def _session_for_play(self, account: Account, directory: Path) -> Optional[Account]:
        """The account to launch with, renewed first if its token is old.

        Returns None, having said why, when they have to sign in again.
        Offline is not that: a token that cannot be renewed for lack of a
        network still starts single-player.
        """
        obtained = self._account_obtained
        stale = obtained is not None and time.monotonic() - obtained > ACCESS_TOKEN_MAX_AGE_S
        if account.access_token and not stale:
            return account
        client_id = _client_id()
        if client_id is None or not account.refresh_token:
            return account if account.access_token else self._offline(account)

        self._status("Checking your Minecraft login...")
        try:
            renewed = auth.refresh(client_id, account.refresh_token)
        except LoginRequired:
            with self._folder_lock:
                if self._account is account:
                    self._account = None
                    self._account_obtained = None
            self._push("account", "onSignedOut", {"message": None})
            self._failed(
                "Your Minecraft login has expired. Click Sign in at the top, then press Play again."
            )
            return None
        except AuthError as exc:
            if account.access_token:
                LOG.warning("Could not renew the login before Play; using the current one: %s", exc)
                return account
            if _is_network_failure(exc):
                return self._offline(account)
            self._failed(f"Could not check your Minecraft login: {exc} Click Sign in, then press Play again.")
            return None

        with self._folder_lock:
            # Not if they signed out (or changed folder) meanwhile: that would
            # sign them back in behind their back.
            if self._account is account:
                self._account = renewed
                self._account_obtained = time.monotonic()
                try:
                    auth.save_account(renewed, directory)
                except AuthError:
                    LOG.exception("Could not save the renewed login")
        return renewed

    def _offline(self, account: Account) -> Account:
        self._status("Microsoft cannot be reached -- starting offline. Multiplayer needs the internet.")
        return dataclasses.replace(account, access_token=OFFLINE_ACCESS_TOKEN)

    def play(self, version: str, variant: str, memory_mb: int) -> dict:
        """Install the chosen version if it is missing, then launch it.

        One press for the whole thing: whether the files happen to be on
        disk already is not a decision worth making anyone take.
        """
        # This entry is logged unconditionally, before any of the checks
        # below, so a press that produces no visible result at all still
        # proves the call reached Python and shows exactly which check (if
        # any) turned it away.
        LOG.info("play() called: version=%r variant=%r memory_mb=%r", version, variant, memory_mb)
        if not version:
            LOG.warning("play() refused: no version selected.")
            return {"ok": False, "error": "Pick a version first."}
        if variant not in VARIANTS:
            LOG.warning("play() refused: unknown variant %r.", variant)
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._signed_in():
            LOG.warning("play() refused: not signed in (account=%r).", self._account)
            return {
                "ok": False,
                "error": "Sign in first -- Minecraft will not start without an account.",
            }
        game = self._game
        if game is not None and game.is_running():
            # The button reads LAUNCHING... while a slow start is still being
            # watched; a second press used to start a second copy of the game
            # on the same worlds.
            LOG.warning("play() refused: the game (pid %s) is still running.", game.pid)
            return {
                "ok": False,
                "error": "Minecraft is already running. Close it before starting it again.",
            }
        try:
            memory = int(memory_mb or launch.DEFAULT_MEMORY_MB)
        except (TypeError, ValueError):
            memory = launch.DEFAULT_MEMORY_MB
        memory = max(memory, launch.MINIMUM_MEMORY_MB)
        if not self._claim():
            LOG.warning("play() refused: another job is already running.")
            return {"ok": False, "error": "Something else is still running."}
        # Checked again now the flag is held: a folder change that landed
        # between the check above and the claim signed the old login out,
        # and from here on nothing can change folder (or account) under it.
        if not self._signed_in():
            LOG.warning("play() refused: the game folder changed and signed out first.")
            self._release()
            return {
                "ok": False,
                "error": "Sign in first -- Minecraft will not start without an account.",
            }
        threading.Thread(
            target=self._play_worker,
            args=(version, variant, memory),
            daemon=True,
            name="maestro-play",
        ).start()
        return {"ok": True}

    def _play_worker(self, version: str, variant: str, memory_mb: int) -> None:
        LOG.info(
            "Play worker started: version=%s variant=%s memory_mb=%s", version, variant, memory_mb
        )
        account = self._account
        directory = self._directory
        report = self._reporter()

        try:
            profile_id = self._ensure_profile(version, variant, directory, report)

            # After the install rather than before it: the world format
            # comes from the client jar, so a
            # version being installed by this very press would otherwise
            # never get its warning.
            if not self._confirm_world_state(profile_id, directory):
                LOG.info("Play cancelled at the world warning for %s.", profile_id)
                self._result("Launch cancelled.")
                self._release()
                return

            account = self._session_for_play(account, directory)
            if account is None:
                self._release()
                return

            self._status(f"Starting Minecraft {profile_id}...")

            # Every version launches in its own directory. Mods belong to a
            # game version, and two versions sharing one mods folder is what
            # makes Fabric refuse to start. Vanilla uses the same one: it
            # ignores mods/, and the shared worlds and settings come along.
            game_directory = installer.instance_directory(profile_id, directory)

            # Worlds, settings and packs are shared across versions; only mods
            # are not. Relinking before every launch keeps an instance made
            # before this existed in step with one made after. It also creates
            # the instance folder, repairing whatever is in the way first -- a
            # plain mkdir here would fail on a stray file before it could.
            for note in installer.link_shared_data(game_directory, directory):
                self._status(note)

            # Logged (not shown as status) because this is the exact call that
            # either produces a game log or doesn't -- the detail a bare
            # exception message below would otherwise lose.
            LOG.info(
                "Constructing launch command: profile=%s directory=%s game_directory=%s "
                "memory_mb=%s",
                profile_id,
                directory,
                game_directory,
                memory_mb,
            )
            game = launch.launch(
                profile_id,
                directory,
                account.username,
                account.uuid,
                account.access_token,
                memory_mb=memory_mb,
                game_directory=game_directory,
            )
        except (InstallError, ModError, LaunchError) as exc:
            LOG.exception("Play failed for %s/%s", version, variant)
            self._failed(f"Could not start the game: {exc}")
            self._release()
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Play failed unexpectedly for %s/%s", version, variant)
            self._failed(f"Could not start the game: {exc}")
            self._release()
            return

        self._game = game
        self._push("play", "onLaunching", {"profile": profile_id, "pid": game.pid})
        self._status(f"Waiting for {profile_id} to reach the main menu...")
        try:
            outcome, detail = self._await_game_start(game)
        except Exception:  # noqa: BLE001 -- keep watching in the background instead
            LOG.exception("Watching %s start failed", profile_id)
            outcome, detail = "timeout", None

        if outcome == "menu":
            self._push(
                "job",
                "onPlayStarted",
                {"profile": profile_id, "pid": game.pid, "logPath": str(game.log_path)},
            )
            self._result(f"Minecraft {profile_id} is running (pid {game.pid}).")
            self._push("play", "onPlaying", {"profile": profile_id, "pid": game.pid})
            self._watch_until_exit(game, profile_id, game_directory)
        elif outcome in ("crashed", "exited"):
            report = self._report_game_death(
                game, profile_id, game_directory, outcome, detail, started=False
            )
            _close_game_log(game)
            self._push("play", "onExited", {"profile": profile_id, "pid": game.pid})
            # Released before the dialog, which blocks this thread until
            # answered: the launcher is usable again whatever they pick.
            self._release()
            self._offer_crash_report(report)
            return
        else:  # "timeout" -- still running, genuinely unknown either way
            self._status(
                f"Minecraft {profile_id} (pid {game.pid}) is taking a while to start. "
                f"Log: {game.log_path}"
            )
            # The job itself gives up here (the busy lock releases below like
            # any other finished job), but the Play button still needs an
            # answer eventually -- keep reading the log in the background,
            # unbounded this time, purely to resolve that.
            self._watch_after_timeout(game, profile_id, game_directory)
        self._release()

    def _watch_after_timeout(
        self, game: launch.RunningGame, profile_id: str, game_directory: Path
    ) -> None:
        """Background continuation of _await_game_start() past its own
        deadline, for the Play button's benefit -- and, if the game dies
        instead of reaching the menu, to still say so."""

        def run() -> None:
            report: Optional[Path] = None
            try:
                outcome, detail = self._await_game_start(game, timeout_s=None)
                if outcome == "menu":
                    self._push("play", "onPlaying", {"profile": profile_id, "pid": game.pid})
                    self._watch_until_exit(game, profile_id, game_directory)
                    return
                # "crashed" or "exited" -- either way, not running any more
                report = self._report_game_death(
                    game, profile_id, game_directory, outcome, detail, started=False
                )
            except Exception:  # noqa: BLE001 -- the Play button must still hear back
                LOG.exception("Watching %s past its start timeout failed", profile_id)
                while game.is_running():
                    time.sleep(2.0)
            _close_game_log(game)
            self._push("play", "onExited", {"profile": profile_id, "pid": game.pid})
            self._offer_crash_report(report)

        threading.Thread(target=run, daemon=True, name="maestro-play-watch").start()

    def _watch_until_exit(
        self, game: launch.RunningGame, profile_id: str, game_directory: Path
    ) -> None:
        """Once a launch has reached the main menu, this is the only thing
        left to track: tell the Play button when the game actually closes,
        and say so if it crashed rather than being quit."""

        def run() -> None:
            while game.is_running():
                time.sleep(2.0)
            report = None
            try:
                code = game.process.poll()
                if code != 0 or launch.find_crash_report(game_directory, game.started_at):
                    report = self._report_game_death(
                        game, profile_id, game_directory, "exited", str(code), started=True
                    )
            except Exception:  # noqa: BLE001 -- the Play button must still hear back
                LOG.exception("Reporting how %s exited failed", profile_id)
            # The launcher's copy of the log handle; the game had its own.
            _close_game_log(game)
            self._push("play", "onExited", {"profile": profile_id, "pid": game.pid})
            self._offer_crash_report(report)

        threading.Thread(target=run, daemon=True, name="maestro-play-watch").start()

    def _report_game_death(
        self,
        game: launch.RunningGame,
        profile_id: str,
        game_directory: Path,
        outcome: str,
        detail: Optional[str],
        started: bool,
    ) -> Optional[Path]:
        """Put why the game died in the status line, as an error. Returns the
        crash report it found, if any.

        ``detail`` is the report path the log named (``outcome="crashed"``)
        or the exit code (``"exited"``). A game that exits without logging
        the crash line may still have written a report, so the game folder
        is checked for one newer than the launch either way.
        """
        try:
            return self._describe_game_death(
                game, profile_id, game_directory, outcome, detail, started
            )
        except Exception:  # noqa: BLE001 -- saying something beats saying nothing
            LOG.exception("Describing how %s stopped failed", profile_id)
            self._failed(f"Minecraft {profile_id} stopped. Log: {game.log_path}")
            return None

    def _describe_game_death(
        self,
        game: launch.RunningGame,
        profile_id: str,
        game_directory: Path,
        outcome: str,
        detail: Optional[str],
        started: bool,
    ) -> Optional[Path]:
        report: Optional[Path] = None
        if outcome == "crashed" and detail and Path(detail).is_file():
            report = Path(detail)
        if report is None:
            report = launch.find_crash_report(game_directory, game.started_at)

        when = "" if started else " while starting"
        if report is not None:
            reason = launch.summarize_crash_report(report)
            because = f": {reason}" if reason else ""
            because += "" if because.endswith(".") else "."
            self._failed(f"Minecraft {profile_id} crashed{when}{because} Crash report: {report}")
        elif outcome == "crashed":
            self._failed(f"Minecraft {profile_id} crashed{when}. Log: {game.log_path}")
        elif started:
            self._failed(
                f"Minecraft {profile_id} closed unexpectedly (exit code {detail}). "
                f"Log: {game.log_path}"
            )
        else:
            self._failed(
                f"Minecraft {profile_id} exited before reaching the main menu "
                f"(exit code {detail}). Log: {game.log_path}"
            )
        return report

    def _offer_crash_report(self, report: Optional[Path]) -> None:
        """Ask whether to open the crash report, and open it if so. Blocks
        until answered, so never call it while holding the busy flag."""
        if report is None or self._window is None:
            return
        try:
            wanted = bool(
                dialogs.confirm(
                    self._window, "Minecraft crashed", f"Open the crash report?\n\n{report}"
                )
            )
        except Exception:  # noqa: BLE001 -- the path is already in the status line
            LOG.exception("Crash report dialog failed")
            return
        if wanted:
            try:
                _open_path(report)
            except OSError:
                LOG.exception("Could not open %s", report)
                self._failed(f"Could not open the crash report: {report}")

    def focus_game(self) -> dict:
        """Bring the running game's window to the front, best-effort.

        Windows normally refuses to let a background process steal focus,
        but this only ever runs from a click inside our own window, which
        the OS already treats as the foreground process -- exactly the case
        SetForegroundWindow is allowed to act on, no extra tricks needed.
        """
        game = self._game
        if game is None or not game.is_running():
            return {"ok": False, "error": "Minecraft is not running."}

        user32 = ctypes.windll.user32
        target_pid = game.pid
        hwnds: list[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) or user32.GetWindowTextLengthW(hwnd) == 0:
                return True
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == target_pid:
                hwnds.append(hwnd)
            return True

        user32.EnumWindows(_enum, 0)
        if not hwnds:
            return {"ok": False, "error": "Could not find the game window."}

        SW_RESTORE = 9
        user32.ShowWindow(hwnds[0], SW_RESTORE)
        user32.SetForegroundWindow(hwnds[0])
        return {"ok": True}

    def _await_game_start(
        self, game: launch.RunningGame, timeout_s: Optional[float] = PLAY_MENU_TIMEOUT_S
    ) -> tuple[str, Optional[str]]:
        """Wait for the log to say the game actually got somewhere.

        Returns ``("menu", None)``, ``("crashed", <report path or None>)``,
        ``("exited", <exit code as str>)`` or, only when ``timeout_s`` is not
        ``None``, ``("timeout", None)``. Reading the log rather than trusting
        the exit code is the whole point -- see the comment on MENU_MARKERS
        above.

        ``timeout_s=None`` waits as long as the process runs -- used to keep
        tracking a launch for the Play button's sake after the bounded job
        status wait above has already given up on it.
        """
        deadline = time.monotonic() + timeout_s if timeout_s is not None else float("inf")
        while time.monotonic() < deadline:
            text = _read_log(game.log_path)

            if any(marker in text for marker in MENU_MARKERS):
                return "menu", None

            match = _CRASH_REPORT_RE.search(text)
            if match:
                return "crashed", match.group(1).strip()

            if not game.is_running():
                # The crash line can land a beat after the process handle
                # already reports gone; one more read before calling it a
                # bare exit avoids blaming a plain exit on what was actually
                # a crash.
                time.sleep(0.5)
                text = _read_log(game.log_path)
                match = _CRASH_REPORT_RE.search(text)
                if match:
                    return "crashed", match.group(1).strip()
                if any(marker in text for marker in MENU_MARKERS):
                    return "menu", None
                return "exited", str(game.process.poll())

            time.sleep(1.0)

        return "timeout", None

    @staticmethod
    def _world_listing(affected: list[worlds.World]) -> str:
        """A short bulleted list of worlds, with the version each was made in."""
        shown = "\n".join(
            f"  - {world.name}"
            + (f" (made in {world.version_name})" if world.version_name else "")
            for world in affected[:8]
        )
        if len(affected) > 8:
            shown += f"\n  ... and {len(affected) - 8} more"
        return shown

    def _confirm_world_state(self, profile_id: str, directory: Path) -> bool:
        """Warn once about what this version will do to the shared worlds.

        Sharing saves across versions means a launch reaches worlds a
        different version made, and
        the two directions go wrong in opposite ways: an older world opened
        in a newer game is upgraded for good, and a newer world is silently
        left out of an older game's list -- which looks exactly like a
        deleted world. Neither blocks; this returns False only if they
        actively cancel. Once per version per session -- but only once they
        have said OK to everything: a Cancel means the warning was heeded,
        and the next Play for that version warns again.
        """
        key = (str(directory), profile_id)
        if key in self._world_warned:
            return True

        try:
            base = installer.base_game_version(profile_id, directory)
            saves = installer.shared_data_directory(directory) / "saves"
            upgrading = worlds.worlds_needing_upgrade(saves, base, directory)
            hidden = worlds.worlds_too_new(saves, base, directory)
        except Exception:  # noqa: BLE001 -- a warning must never stop a launch
            LOG.exception("World check failed for %s", profile_id)
            return True

        # Hidden worlds first: that is the one that gets mistaken for data
        # loss, and the one where cancelling and picking a newer version is
        # the fix.
        if hidden:
            proceed = self._confirm(
                "Some worlds will not appear",
                f"{len(hidden)} world(s) were made in a version newer than {base}:\n\n"
                f"{self._world_listing(hidden)}\n\n"
                "Minecraft cannot open a world that is newer than the game, so "
                "these will be missing from the world list.\n\n"
                "Nothing is deleted or damaged -- they come back as soon as you "
                "launch the newer version again. Continue?",
            )
            if not proceed:
                return False

        if upgrading:
            proceed = self._confirm(
                "World format will be upgraded",
                f"{len(upgrading)} world(s) were made in an older version than {base}:\n\n"
                f"{self._world_listing(upgrading)}\n\n"
                "Opening one in this version upgrades its format permanently. It will "
                "not open in the older version afterwards.\n\n"
                "Worlds you do not open are untouched. Continue?",
            )
            if not proceed:
                return False

        self._world_warned.add(key)
        return True

    def _ensure_profile(
        self,
        version: str,
        variant: str,
        directory: Path,
        report: Callable[[Progress], None],
    ) -> str:
        """The profile ID to launch, installing it first if it is missing.

        Fabric, Fabric+Optimized and Vanilla are the three the version
        selector offers, and they install by different routes: the optimized
        one additionally installs the Modrinth pack into the instance, and
        vanilla installs the plain version only -- no loader, no mods, and
        the Java runtime is mll's own, set up with the version.
        """
        self._migrate_for(version, directory)

        # An install cut short (offline, closed mid-download) leaves the
        # version listed as installed without its files, and every Play
        # after that failed the same way. mll's install repairs it.
        if installer.is_installed(version, directory) and not installer.version_files_complete(
            version, directory
        ):
            self._status(f"Minecraft {version} did not finish downloading last time -- repairing it...")
            installer.install_version(version, directory, on_progress=report)

        if variant == "vanilla":
            if installer.is_installed(version, directory):
                self._status(f"{version} is already installed.")
                return version
            self._status(f"Installing Minecraft {version}...")
            installer.install_version(version, directory, on_progress=report)
            return version

        if variant == "optimized":
            profile_id = installer.optimized_profile_id(version)
            instance = installer.variant_instance(version, variant, directory)
            profile_present = installer.is_installed(profile_id, directory)
            if profile_present and installer.optimized_pack_complete(instance):
                self._status(f"{profile_id} is already installed.")
                return profile_id

            if profile_present:
                # The profile is there but its pack never finished (offline,
                # Modrinth down): finish it rather than launch without it.
                self._status(f"Finishing the optimization pack for {profile_id}...")
            else:
                self._status(f"Installing Minecraft {version} and Fabric...")
                profile_id = installer.install_optimized_profile(
                    version, directory, on_progress=report
                )
                self._status("Installing the optimization pack from Modrinth...")
            # Sodium goes in first, so it wins any declared conflict (VulkanMod)
            # whatever order the collection lists things in. Where Sodium has no
            # build yet, the collection's own renderer stands in.
            entries = installer.install_optimization_pack(version, directory, on_progress=report)
            retry = mods.retryable_failures(entries)
            if retry:
                raise ModError(
                    f"{len(retry)} mod(s) of the optimization pack could not be downloaded "
                    f"({'; '.join(f'{e.title}: {e.error}' for e in retry)}). "
                    "Press Play again to finish installing it."
                )
            # Just installed, so the skip list it wrote is current: no point
            # re-asking Modrinth about it the moment this version is selected.
            self._skipped_checked.add((str(directory), version, "optimized"))
            self._report_optimization(profile_id, instance, entries)
            return profile_id

        existing = _installed_fabric_profile(version, directory)
        if existing is not None:
            self._status(f"{existing} is already installed.")
            self._recheck_sodium(version, installer.instance_directory(existing, directory), report)
            return existing

        self._status(f"Installing Minecraft {version} with Fabric and Sodium...")
        notes: list[str] = []
        profile_id = installer.install_fabric_with_sodium(
            version, directory, on_progress=report, notes=notes
        )
        if notes:
            self._show_report("Sodium not installed", " ".join(notes), [])
        return profile_id

    def _recheck_sodium(
        self, version: str, instance: Path, report: Callable[[Progress], None]
    ) -> None:
        """Plain Fabric without the Sodium it was meant to have: try again.

        Only when the skip list says Sodium could not be added before -- a
        Sodium someone removed on purpose is left removed.
        """
        if installer.sodium_jars(instance / "mods"):
            return
        if not any(item.project_id == installer.SODIUM_PROJECT for item in mods.load_skipped(instance)):
            return
        self._status(f"Checking for a Sodium build for {version}...")
        note = installer.add_sodium(version, instance, on_progress=report)
        if note:
            self._status(note)
        else:
            self._status(f"Sodium is now available for {version} and was added.")

    def _report_optimization(self, profile_id: str, instance: Path, entries: list) -> None:
        """Report what the optimization pack install did: how many mods went
        in, which came from a prerelease, every skipped mod with its reason, and any
        version-ranged conflicts between the jars.

        A clean install says so on the status line and moves on. One that
        skipped something, or has a conflict to report, opens a dialog that
        stays until dismissed -- the next status line (a launch starting,
        say) would otherwise overwrite it before anyone read it.
        """
        try:
            conflicts = mods.ranged_conflict_warnings(instance)
        except Exception:  # noqa: BLE001 -- a report must never fail the install
            LOG.exception("Could not read conflict warnings in %s", instance)
            conflicts = []

        installed = [entry for entry in entries if entry.installed]
        failed = [entry for entry in entries if not entry.installed]
        prerelease = [entry for entry in installed if not entry.stable]

        summary = f"'{profile_id}' is ready. {len(installed)} mods installed into {instance.name}/mods."
        if not failed and not conflicts:
            parts = [summary.rstrip(".")]
            if prerelease:
                parts.append(
                    f"{len(prerelease)} came from a prerelease "
                    f"({', '.join(entry.title for entry in prerelease)})"
                )
            self._status(". ".join(parts) + ".")
            return

        sections: list[dict] = []
        if failed:
            # Naming the reason matters more than the count: "no build for
            # this version" and "conflicts with something else" are different
            # problems, and only one of them is worth changing version over.
            sections.append(
                {
                    "heading": f"{len(failed)} skipped",
                    "items": [f"{entry.title} ({entry.error})" for entry in failed],
                }
            )
        if prerelease:
            sections.append(
                {
                    "heading": f"{len(prerelease)} came from a prerelease",
                    "items": [entry.title for entry in prerelease],
                }
            )
        if conflicts:
            sections.append({"heading": "Possible conflicts", "items": list(conflicts)})
        self._show_report("Optimization pack installed", summary, sections)

    # -- settings ------------------------------------------------------------
    #
    # These back the Settings controls with real values and real OS actions
    # (a folder dialog, opening Explorer). The chosen game folder is held in
    # self._directory and every job reads it from there.

    def get_launch_settings_bounds(self) -> dict:
        """The RAM slider's range, read from core.launch rather than
        duplicated as a second set of numbers that could drift from it."""
        return {
            "ok": True,
            "minMemoryMb": launch.MINIMUM_MEMORY_MB,
            "defaultMemoryMb": launch.DEFAULT_MEMORY_MB,
        }

    def get_default_game_folder(self) -> dict:
        return {"ok": True, "path": str(installer.default_directory())}

    def get_game_folder(self) -> dict:
        """The folder jobs currently run in."""
        return {"ok": True, "path": str(self._directory)}

    def set_game_folder(self, path: str) -> dict:
        """Make ``path`` the game folder every job uses from now on.

        Called by the page at startup with the remembered choice, and after
        Browse. It must be a directory or somewhere one can be created --
        a fresh folder is fine, Minecraft's own install fills it -- and is
        refused while a job runs, so nothing changes folder under it.

        The saved login lives in the game folder, so the account follows
        it: an actual change signs the launcher out here and tells the page,
        and ``changed`` in the result is the page's cue to restore_account()
        from the new folder. Saved to settings.json as well, so the choice
        survives even if the page's own copy does not.
        """
        if not isinstance(path, str) or not path.strip():
            return {"ok": False, "error": "No folder given."}
        try:
            directory = Path(path.strip()).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": f"Not a usable folder: {exc}"}
        if directory.exists() and not directory.is_dir():
            return {"ok": False, "error": f"{directory} is a file, not a folder."}
        with self._busy_lock:
            if self._busy:
                return {"ok": False, "error": "Something else is still running."}
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "error": f"Could not create {directory}: {exc}"}
        # The busy check is repeated and held through the switch: a job
        # claiming the flag between a check and the switch would otherwise
        # start in one folder, with one account, and have both changed
        # under it.
        with self._busy_lock:
            if self._busy:
                return {"ok": False, "error": "Something else is still running."}
            with self._folder_lock:
                changed = directory != self._directory
                if changed:
                    LOG.info("Game folder set to %s", directory)
                    self._directory = directory
                    self._folder_generation += 1
                    # Inside the lock, so a restore for the old folder that
                    # finishes now cannot slip its sign-in in after this.
                    self._account = None
                    self._account_obtained = None
                    self._push("account", "onSignedOut", {"message": None})
        if changed:
            save_game_folder(directory)
        return {"ok": True, "path": str(directory), "changed": changed}

    # -- catching up on mods that were skipped --------------------------------

    def check_skipped(self, version: str, variant: str = "fabric") -> dict:
        """Re-check Modrinth for mods this version had to skip, and offer them.

        The page calls this whenever the selected version changes; it does real work once per
        version per session, since a mod with no build for a brand-new
        Minecraft version usually gets one within weeks and nothing else
        would ever notice. Fire-and-forget: the re-check is a network call.

        Vanilla loads no mods, so selecting it offers none -- and clears the
        selection here, so a re-check already in flight does not ask either.
        """
        self._selected_version = version if version and variant != "vanilla" else None
        self._selected_variant = variant
        if not version or variant == "vanilla":
            return {"ok": True}
        if variant not in VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        with self._busy_lock:
            if self._busy:
                return {"ok": True}
        directory = self._directory
        key = (str(directory), version, variant)
        if key in self._skipped_checked:
            return {"ok": True}
        self._skipped_checked.add(key)
        threading.Thread(
            target=self._check_skipped_worker,
            args=(version, directory, variant),
            daemon=True,
            name="maestro-skipped-check",
        ).start()
        return {"ok": True}

    def _check_skipped_worker(self, version: str, directory: Path, variant: str = "fabric") -> None:
        try:
            line = self._run_migration(directory, version)
            if line:
                self._notice(line)
            instance = installer.variant_instance(version, variant, directory)
            if not mods.load_skipped(instance):
                return
            game_version = installer.base_game_version(version, directory)
            available = mods.recheck_skipped(instance, game_version)
        except Exception:  # noqa: BLE001 -- a failed re-check is not worth a banner
            LOG.exception("Re-checking skipped mods for %s failed", version)
            return

        if not available or self._busy:
            return
        if (
            self._selected_version != version
            or self._selected_variant != variant
            or self._directory != directory
        ):
            # They moved on while the check was in flight; do not ambush them.
            return

        names = ", ".join(item.title for item in available)
        wanted = self._confirm(
            "Mods now available",
            f"{len(available)} mod(s) skipped earlier now have a build for "
            f"{game_version}:\n\n{names}\n\nInstall them now?",
        )
        if not wanted:
            self._result(f"Left {len(available)} newly available mod(s) uninstalled.")
            return
        if not self._claim():
            self._failed("Something else started first -- the newly available mods were not installed.")
            return

        self._status(f"Installing {len(available)} newly available mod(s)...")
        projects = [item.project_id for item in available]
        try:
            entries = mods.install_skipped(
                instance, game_version, projects, on_progress=self._reporter()
            )
        except ModError as exc:
            self._failed(f"Could not install the newly available mods: {exc}")
            self._release()
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Installing skipped mods for %s failed unexpectedly", version)
            self._failed(f"Could not install the newly available mods: {exc}")
            self._release()
            return

        installed = [entry for entry in entries if entry.installed]
        failed = [entry for entry in entries if not entry.installed]
        parts = [f"{len(installed)} newly available mod(s) installed"]
        if failed:
            parts.append(
                "still skipped: "
                + "; ".join(f"{entry.title} ({entry.error})" for entry in failed)
            )
            # Released first: a job starting is what releases a held
            # message, so the notice must go up after this one has ended.
            self._release()
            self._notice(". ".join(parts) + ".")
            return
        self._result(". ".join(parts) + ".")
        self._release()

    def pick_game_folder(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            selection = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not selection:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": selection[0]}

    def open_instance_folder(self, version: str, variant: str = "fabric") -> dict:
        """Open the selected version's mods/ folder in Explorer -- the
        optimized instance's for Fabric · Optimized, the shared one otherwise.

        Created if it does not exist yet -- opening a path that is not there
        would just fail, and an empty mods/ is exactly what installing
        something into this version would create anyway.
        """
        if not version:
            return {"ok": False, "error": "no version selected"}
        if variant not in VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        directory = self._directory
        self._run_migration(directory, version)
        instance = installer.variant_instance(version, variant, directory)
        if variant == "optimized":
            try:
                installer.mark_optimized_instance(instance, version, "install")
            except InstallError as exc:
                return {"ok": False, "error": str(exc)}
        mods_path = instance / "mods"
        try:
            mods_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "error": f"Could not create {mods_path}: {exc}"}
        try:
            os.startfile(str(mods_path))  # noqa: S606 -- opening a folder, Windows-only build
        except OSError as exc:
            return {"ok": False, "error": f"Could not open {mods_path}: {exc}"}
        return {"ok": True, "path": str(mods_path)}

    # -- content: Modrinth search, install, local file import ---------------
    #
    # Same fire-and-forget-then-push shape as the version methods above:
    # search and install are both network calls, so both run on a background
    # thread and report back through window.__maestro.content rather than
    # making the page wait on this call's return value.

    def search_content(self, query: str, project_type: str, version: str) -> dict:
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        threading.Thread(
            target=self._search_content_worker,
            args=(query, project_type, version),
            daemon=True,
            name="maestro-content-search",
        ).start()
        return {"ok": True}

    def _search_content_worker(self, query: str, project_type: str, version: str) -> None:
        self._push("content", "onStatus", f'Searching Modrinth for "{query}"...')
        self._status(f'Searching Modrinth for "{query}" ({project_type}, {version})...')
        try:
            results = mods.search_projects(
                query,
                game_version=version or None,
                loader=MOD_LOADER,
                project_type=project_type,
                limit=CONTENT_SEARCH_LIMIT,
            )
        except Exception as exc:  # noqa: BLE001 -- ModError, or anything that would keep the lock
            if not isinstance(exc, ModError):
                LOG.exception("Searching Modrinth failed unexpectedly")
            self._push("content", "onError", str(exc))
            self._failed(f"Search failed: {exc}")
            self._release()
            return
        payload = [
            {
                "projectId": r.project_id,
                "slug": r.slug,
                "title": r.title,
                "description": r.description,
                "author": r.author,
                "projectType": r.project_type,
                "downloads": r.downloads,
                "iconUrl": r.icon_url,
            }
            for r in results
        ]
        self._push("content", "onResults", {"results": payload})
        self._result(f"{len(payload)} result(s) for “{query}”.")
        self._release()

    def install_content(
        self, project: str, project_type: str, version: str, variant: str = "fabric"
    ) -> dict:
        if not version:
            return {"ok": False, "error": "no version selected"}
        if variant not in VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        threading.Thread(
            target=self._install_content_worker,
            args=(project, project_type, version, variant),
            daemon=True,
            name="maestro-content-install",
        ).start()
        return {"ok": True}

    def _content_instance(self, version: str, variant: str, directory: Path) -> Path:
        """Where Content installs for the selected variant, migrated first."""
        self._migrate_for(version, directory)
        instance = installer.variant_instance(version, variant, directory)
        if variant == "optimized":
            installer.mark_optimized_instance(instance, version, "install")
        return instance

    def _install_content_worker(
        self, project: str, project_type: str, version: str, variant: str = "fabric"
    ) -> None:
        directory = self._directory
        try:
            instance = self._content_instance(version, variant, directory)
        except Exception as exc:  # noqa: BLE001 -- InstallError, or anything that would keep the lock
            LOG.exception("Preparing %s/%s for a content install failed", version, variant)
            self._push("content", "onInstallError", {"project": project, "error": str(exc)})
            self._failed(f"Install failed: {exc}")
            self._release()
            return
        report = self._reporter()
        self._status(f"Installing {project} for {version}...")

        def on_progress(progress: Progress) -> None:
            self._push(
                "content",
                "onInstallProgress",
                {"project": project, "status": progress.status, "percent": progress.percent},
            )
            report(progress)

        try:
            path = mods.install_project(
                project,
                version,
                instance,
                loader=MOD_LOADER,
                project_type=project_type,
                on_progress=on_progress,
            )
        except Exception as exc:  # noqa: BLE001 -- ModError, or anything that would keep the lock
            if not isinstance(exc, ModError):
                LOG.exception("Installing %s failed unexpectedly", project)
            self._push("content", "onInstallError", {"project": project, "error": str(exc)})
            self._failed(f"Install failed: {exc}")
            self._release()
            return
        self._push(
            "content",
            "onInstallComplete",
            {"project": project, "path": str(path), "folder": path.parent.name},
        )
        self._result(f"{path.name} installed into {path.parent.name}/.")
        self._release()

    def pick_content_files(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=True,
                file_types=("Mods and packs (*.jar;*.zip)", "All files (*.*)"),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not selection:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "paths": list(selection)}

    def import_content_files(self, paths: list, version: str, variant: str = "fabric") -> dict:
        """Shared by "Add files" (paths from :meth:`pick_content_files`) and
        drag-and-drop (paths from :meth:`on_content_files_dropped`) -- both
        end up with real filesystem paths, so both funnel through here."""
        if not version:
            return {"ok": False, "error": "no version selected"}
        if not paths:
            return {"ok": False, "error": "no files given"}
        if variant not in VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        threading.Thread(
            target=self._import_content_worker,
            args=(list(paths), version, variant),
            daemon=True,
            name="maestro-content-import",
        ).start()
        return {"ok": True}

    def _import_content_worker(self, paths: list, version: str, variant: str = "fabric") -> None:
        directory = self._directory
        try:
            instance = self._content_instance(version, variant, directory)
        except Exception as exc:  # noqa: BLE001 -- InstallError, or anything that would keep the lock
            LOG.exception("Preparing %s/%s for an import failed", version, variant)
            self._failed(f"Import failed: {exc}")
            self._release()
            return
        report = self._reporter()
        self._status(f"Importing {len(paths)} file(s)...")

        def on_progress(progress: Progress) -> None:
            self._push("content", "onImportProgress", {"status": progress.status, "percent": progress.percent})
            report(progress)

        try:
            results = imports.import_files(paths, instance, on_progress=on_progress)
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Importing %s failed unexpectedly", paths)
            self._push("content", "onImportComplete", {"results": [], "summary": str(exc)})
            self._failed(f"Import failed: {exc}")
            self._release()
            return
        payload = [
            {
                "source": result.source.name,
                "ok": result.ok,
                "skipped": result.skipped,
                "error": result.error,
                "summary": result.summary,
            }
            for result in results
        ]
        summary = imports.describe(results)
        self._push("content", "onImportComplete", {"results": payload, "summary": summary})
        # A failure in here is per-file and already in the summary, so it goes
        # up as an error that stays rather than a result that clears itself.
        if any(result.error for result in results):
            self._failed(summary)
        else:
            self._result(summary)
        self._release()

    def on_content_files_dropped(self, event: dict) -> None:
        """Registered on #content-dropzone through ``window.dom`` in
        :func:`create_window`, not through the plain js_api bridge every
        other method here uses -- that is the one place a real filesystem
        path is available for a drop rather than just the file's bytes. See
        the module docstring.
        """
        files = ((event or {}).get("dataTransfer") or {}).get("files") or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if paths:
            self._push("content", "onFilesDropped", {"paths": paths})

    # -- about ----------------------------------------------------------------

    def get_about_info(self) -> dict:
        return {"ok": True, "appName": WINDOW_TITLE, "version": APP_VERSION}

    # -- update check ----------------------------------------------------------
    #
    # A courtesy notice, not a job: it never touches the busy lock, so it
    # cannot be blocked by (or block) anything else running, and a slow or
    # failed check has nothing to show for it rather than an error anyone
    # has to deal with. See core/update.py for why it can never raise.

    def check_for_update(self) -> dict:
        """Kick off a background check. The page hears back through
        window.__maestro.update.onAvailable, or not at all -- silence means
        already up to date or the check could not complete, and those are
        deliberately indistinguishable to the caller.
        """
        threading.Thread(
            target=self._check_for_update_worker,
            daemon=True,
            name="maestro-update-check",
        ).start()
        return {"ok": True}

    def _check_for_update_worker(self) -> None:
        info = update.check_for_update()
        if info is None:
            return
        self._update_info = info
        LOG.info(
            "Update available: %s -> %s (one-click install %s)",
            info.current_version,
            info.latest_version,
            "available" if info.installable else "unavailable: no installer+checksum assets",
        )
        self._push(
            "update",
            "onAvailable",
            {"version": info.latest_version, "url": info.url, "installable": info.installable},
        )

    def open_release_page(self, url: str) -> dict:
        """Open the release page in the system browser.

        Restricted to github.com so this can only ever open what our own
        update check handed back, never an arbitrary page.
        """
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != "github.com":
            return {"ok": False, "error": "Refusing to open a non-GitHub link."}
        webbrowser.open(url)
        return {"ok": True}

    def install_update(self, version: str) -> dict:
        """Confirm, then download, verify, and silently install ``version``.

        Only ever reached from the Update button. ``version`` must match
        what our own check found, so a stale page cannot install something
        other than what it showed.
        """
        info = self._update_info
        if info is None or info.latest_version != version:
            return {"ok": False, "error": "That update is no longer available -- check again."}
        if not info.installable:
            return {"ok": False, "error": "This release can't be installed from here."}
        if self._window is None:
            return {"ok": False, "error": "No window to confirm the update in."}

        size = f" ({info.download_size / 1_048_576:.1f} MB)" if info.download_size else ""
        confirmed = dialogs.confirm(
            self._window,
            "Update MaestroLauncher",
            f"Install MaestroLauncher {info.latest_version}? You have {info.current_version}.\n\n"
            f"The installer{size} will be downloaded from GitHub and checked against its "
            "published SHA-256 before it runs. MaestroLauncher will close while it "
            "installs and reopen when it's done. A running game is not affected.",
        )
        if not confirmed:
            return {"ok": False, "cancelled": True}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        threading.Thread(
            target=self._install_update_worker,
            args=(info,),
            daemon=True,
            name="maestro-update-install",
        ).start()
        return {"ok": True}

    def _install_update_worker(self, info: update.UpdateInfo) -> None:
        workdir = data_dir() / "updates"
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            self._status(f"Fetching the checksum for {info.latest_version}...")
            expected = update.fetch_expected_sha256(info.checksum_url)
            path = update.download_installer(
                info.download_url,
                workdir / update.INSTALLER_ASSET_NAME,
                on_progress=self._reporter(),
            )
            self._status(
                f"Starting the {info.latest_version} installer -- Windows may take a moment to check it..."
            )
            update.run_installer(
                info, path, expected, workdir=workdir, wait_pids=update.launcher_pids()
            )
        except update.UpdateError as exc:
            LOG.exception("Update to %s failed", info.latest_version)
            self._update_failed(str(exc), info.url)
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Update to %s failed unexpectedly", info.latest_version)
            self._update_failed(f"The update failed: {exc}", info.url)
            return

        LOG.info("Installer for %s is running; closing so it can replace the exe.", info.latest_version)
        self._status(f"Installing {info.latest_version} -- MaestroLauncher will reopen when it's done.")
        self._release()
        if self._window is not None:
            self._window.destroy()

    def _update_failed(self, message: str, release_url: str) -> None:
        self._failed(message)
        self._push("update", "onFailed", {"message": message, "url": release_url})
        self._release()

    def take_update_outcome(self) -> dict:
        """Report, once, how the install started before the last restart
        went -- the installer relaunches us whether it succeeded or not."""
        outcome = update.take_install_outcome(data_dir() / "updates")
        if outcome is None:
            return {"ok": True, "outcome": None}
        if outcome.succeeded:
            LOG.info("Updated to %s", outcome.target_version)
            return {"ok": True, "outcome": {"succeeded": True, "version": outcome.target_version}}
        if outcome.log_path and Path(outcome.log_path).is_file():
            message = (
                f"The update to {outcome.target_version} did not install. "
                f"Details are in {outcome.log_path}."
            )
        else:
            message = (
                f"The update to {outcome.target_version} did not install: the installer never "
                "started. Smart App Control or antivirus most likely blocked it."
            )
        LOG.error(message)
        return {
            "ok": True,
            "outcome": {"succeeded": False, "message": message, "url": outcome.release_url},
        }

    def _push(self, channel: str, event: str, payload) -> None:
        """Call ``window.__maestro.<channel>.<event>(payload)`` in the page.

        Silently drops the event if the window is gone or the page has not
        defined the handler yet -- there is nobody left to show it to, and
        this runs on a worker thread with no good way to surface an error
        about failing to report an error.
        """
        if self._window is None:
            return
        script = (
            f"window.__maestro && window.__maestro.{channel} "
            f"&& window.__maestro.{channel}.{event}({json.dumps(payload)})"
        )
        try:
            self._window.evaluate_js(script)
        except Exception:
            pass


def _register_content_dropzone(window: "webview.Window", api: Api) -> None:
    """Give #content-dropzone real filesystem paths on drop.

    window.dom is pywebview's own DOM API, separate from the js_api bridge
    every other method on Api goes through -- see the module docstring for
    why this one interaction needs it. The element does not exist until the
    page has loaded, so this waits for that event rather than running once at
    window-creation time.
    """

    def attach() -> None:
        element = window.dom.get_element("#content-dropzone")
        if element is None:
            return
        element.events.drop += webview.dom.DOMEventHandler(
            api.on_content_files_dropped, prevent_default=True, stop_propagation=True
        )

    window.events.loaded += attach


def create_window() -> "webview.Window":
    """Build the launcher window without starting the event loop.

    Separate from :func:`main` so the window can be created and inspected
    without blocking on ``webview.start()``.
    """
    if not INDEX.is_file():
        raise FileNotFoundError(f"Frontend missing: {INDEX}")

    api = Api()
    window = webview.create_window(
        WINDOW_TITLE,
        str(INDEX),
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        min_size=MIN_SIZE,
        resizable=True,
        background_color=BACKGROUND,
        js_api=api,
    )
    api.bind(window)
    _register_content_dropzone(window, api)
    return window


def main() -> int:
    if not singleton.acquire():
        LOG.warning("Refusing to start: another MaestroLauncher instance is already running.")
        ctypes.windll.user32.MessageBoxW(
            None,
            "MaestroLauncher is already running.",
            WINDOW_TITLE,
            0x40,  # MB_ICONINFORMATION
        )
        return 0
    create_window()
    webview.start(**start_options())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
