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
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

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
from webview.http import BottleServer

from core import __version__ as APP_VERSION
from core import (
    accounts,
    auth,
    backups,
    badmod,
    browse,
    crashhelp,
    dependencies,
    disk,
    gameoptions,
    imports,
    instances,
    installer,
    launch,
    loaders,
    logbundle,
    migration,
    mods,
    mrpack,
    net,
    preflight,
    removal,
    profiles,
    repair,
    singleton,
    skinlibrary,
    skins,
    update,
    winpath,
    worlds,
)
from core.accounts import AccountNeedsSignIn
from core.auth import Account, AuthError, LoginCancelled, LoginRequired
from core.installer import InstallError, Progress
from core.launch import LaunchError
from core.mods import ModError
from gui_web import dialogs, language, placement, tray
from gui_web.api_bundles import BundlesApi
from gui_web.api_extra import ExtraApi
from gui_web.api_friends import FriendsApi
from gui_web.api_instances import InstanceApi
from gui_web.api_mods import ModsApi
from gui_web.api_options import OptionsApi
from gui_web.api_screenshots import ScreenshotsApi
from gui_web.api_skins import SkinsApi
from gui_web.api_storage import StorageApi
from gui_web.api_transfer import TransferApi
from gui_web.api_worlds import WorldsApi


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
LANGUAGE = language.Language(WEB_ROOT / "i18n")

WINDOW_TITLE = "MaestroLauncher"

# Where the page's own links go. Only here: the page asks for one by name and never sends an address.
DISCORD_URL = "https://discord.gg/6XG4ANYKCg"
MINECRAFT_NEWS_URL = "https://www.minecraft.net/en-us/article"
BUG_REPORT_URL = "https://discord.com/users/1428753747718176941"

# Matches --bg in styles.css. Set on the window too so the native frame does not
# flash white before the first paint.
BACKGROUND = "#0a0a0a"

# The mod loader the built-in versions run on, and what Content searches and installs for. Vanilla can be
# played too, but it loads no mods. Instances and modpacks can have another one --
# core.mods drops this filter by itself for the project types that have no
# loader.
MOD_LOADER = "fabric"

# What the version selector offers per Minecraft version: plain Fabric,
# Fabric plus the optimization pack, and the unmodded game.
# Beside the settings: which process is the game, for a launcher that is closed and opened again.
RUNNING_FILE = "running-game.json"

VARIANTS = ("fabric", "optimized", "vanilla")
VARIANT_LABELS = {"fabric": "Fabric", "optimized": "Fabric · Optimized", "vanilla": "Vanilla"}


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


def _earlier_game() -> Optional[launch.EarlierGame]:
    """The game that is still open from before the launcher was closed."""
    try:
        return launch.earlier_game(data_dir() / RUNNING_FILE)
    except Exception:  # noqa: BLE001 -- must never keep the launcher from opening
        LOG.warning("Could not check for a game that is still open.", exc_info=True)
        return None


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


_START_FOLDER_RE = re.compile(r"\Astart-[0-9a-f]{16}/")


class _PageServer(BottleServer):
    """Opens the page in a folder that only exists for this one start.

    WebView2 may still hold files that an older launcher let it keep, and shows
    those without asking anyone. It has none under a new address. The folder is
    taken off again in ``_never_cache_page_files``; localStorage goes by the
    host and port alone, so the player's settings stay.
    """

    @classmethod
    def start_server(cls, *args, **kwargs):
        _never_cache_page_files()  # Without it the folder would lead nowhere.
        _address, common_path, server = super().start_server(*args, **kwargs)
        server.address += f"start-{secrets.token_hex(8)}/"
        return server.address, common_path, server


def start_options() -> dict:
    """Keyword arguments for ``webview.start()``.

    pywebview defaults to private mode, which gives WebView2 a throwaway
    InPrivate profile deleted on close -- every setting the page keeps in
    localStorage (game folder, memory, keep-open) was wiped on every launch.
    A persistent profile also makes pywebview serve the page from its fixed
    default port rather than a random one, so the page's origin -- which
    localStorage is keyed by -- is the same from one launch to the next.
    """
    options: dict = {
        "private_mode": False, "storage_path": str(webview_storage_path()), "server": _PageServer,
    }
    if not _port_free(STABLE_HTTP_PORT):
        # Something else holds the usual port. A free one still gives a
        # working window; only the page's localStorage starts empty this
        # session (the game folder is safe in settings.json).
        LOG.warning("Port %s is in use; serving the page on a free port.", STABLE_HTTP_PORT)
        options["http_port"] = _free_port()
    return options


def _never_cache_page_files() -> None:
    """Keep WebView2 from showing an older copy of the page's own files.

    pywebview means to turn caching off, but Bottle's ``static_file`` answers with
    headers of its own and pywebview's never go out. The profile persists, and the
    installed launcher and one run from source share it, so one could show the
    other's styles for hours. Going by dates does not help: the installed one
    unpacks its files at every start, which makes an old version's look newer.
    """
    import bottle

    serve = bottle.static_file
    if getattr(serve, "never_cached", False):
        return

    def static_file(filename, *args, **kwargs):
        # Without these Bottle can't answer "yours is still good" to a wrong copy.
        for asked in ("HTTP_IF_MODIFIED_SINCE", "HTTP_IF_NONE_MATCH"):
            bottle.request.environ.pop(asked, None)
        response = serve(_START_FOLDER_RE.sub("", filename), *args, **kwargs)
        response.set_header("Cache-Control", "no-store")
        return response

    static_file.never_cached = True
    bottle.static_file = static_file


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


_SETTINGS_LOCK = threading.Lock()


def _write_setting(name: str, value: object) -> bool:
    """Save one of the launcher's own settings. False if it could not be written."""
    path = settings_path()
    temp = path.with_suffix(".tmp")
    with _SETTINGS_LOCK:
        try:
            try:
                settings = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                settings = {}
            # Any other error: what is in it is not known, so writing would lose the rest.
            settings = settings if isinstance(settings, dict) else {}
            settings[name] = value
            temp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
            disk.replace(temp, path)
            return True
        except OSError:
            LOG.exception("Could not save %s to %s", name, path)
            return False


def _known_snapshots() -> list[str]:
    """The snapshots whose warning about worlds was read."""
    saved = _read_settings().get("snapshotsKnown")
    return [item for item in saved if isinstance(item, str)] if isinstance(saved, list) else []


def save_game_folder(directory: Path) -> None:
    """Remember ``directory`` as the game folder. Best-effort: failing to
    write this costs a restart's memory of the choice, nothing more."""
    _write_setting("gameFolder", str(directory))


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
    try:
        handler: logging.Handler = logging.handlers.RotatingFileHandler(
            data_dir() / "launcher.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
    except OSError:
        # Read-only or held by another program. No log is better than no launcher.
        handler = logging.NullHandler()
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
        if isinstance(current, net.NETWORK_ERRORS):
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


def support_dir() -> Path:
    """Where "Copy logs for help" saves its bundles."""
    return data_dir() / "support"


def skins_cache_dir() -> Path:
    """Skin PNGs per account, so the viewer still has something offline."""
    return data_dir() / "skins"


def skins_library_dir() -> Path:
    """The saved skins, the same ones for every account and game folder."""
    return data_dir() / "skins_library"


def _reveal_in_explorer(path: Path) -> None:
    """Open Explorer with ``path`` selected. A seam the tests replace.

    explorer.exe returns 1 even when it worked, so its exit code says nothing.
    """
    import subprocess

    subprocess.Popen(["explorer", f"/select,{path}"])  # noqa: S603,S607 -- fixed program, our own path


# Variants beyond the three built-in ones: an imported modpack, named by its
# instance folder under <game>/maestro-instances.
PACK_VARIANT_PREFIX = "pack:"


def _is_pack(variant: object) -> bool:
    return (
        isinstance(variant, str)
        and variant.startswith(PACK_VARIANT_PREFIX)
        and len(variant) > len(PACK_VARIANT_PREFIX)
    )


def _known_variant(variant: object) -> bool:
    return variant in VARIANTS or _private_variant(variant)


def _private_variant(variant: object) -> bool:
    return _is_pack(variant) or instances.is_named(variant)


def _png_data_url(data: Optional[bytes]) -> Optional[str]:
    if not data:
        return None
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def _same_path(first: Path, second: Path) -> bool:
    try:
        return os.path.normcase(str(Path(first).resolve())) == os.path.normcase(str(Path(second).resolve()))
    except OSError:
        return os.path.normcase(str(first)) == os.path.normcase(str(second))


# -- clipboard -----------------------------------------------------------------
#
# A support bundle is put on the clipboard as a *file* (CF_HDROP, what Explorer
# puts there on Ctrl+C), so pasting into Discord attaches it rather than
# pasting a path nobody can open. Own WinDLL handles, so the argtypes set here
# cannot leak into the shared ctypes.windll objects other code uses.

CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
_GMEM_MOVEABLE = 0x0002
_DROPEFFECT_COPY = 1


def _clipboard_set(items: list[tuple[int, bytes]]) -> bool:
    """Replace the clipboard with ``items`` ((format, bytes) pairs). True if
    every item was placed. A seam the tests replace."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p

    # Another program can hold the clipboard for a moment; that is normal.
    for _attempt in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        LOG.warning("Could not open the clipboard (error %s)", ctypes.get_last_error())
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        for fmt, data in items:
            handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not handle:
                return False
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                kernel32.GlobalFree(handle)
                return False
            ctypes.memmove(pointer, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(fmt, handle):
                # Still ours to free: the clipboard only owns it on success.
                kernel32.GlobalFree(handle)
                LOG.warning("SetClipboardData(%s) failed (error %s)", fmt, ctypes.get_last_error())
                return False
        return True
    finally:
        user32.CloseClipboard()


def copy_file_to_clipboard(path: Path) -> bool:
    """Put one file on the clipboard the way Explorer's Copy does."""
    import struct

    # DROPFILES: offset of the file list, a POINT, fNC, fWide -- 20 bytes,
    # then the wide path list ending in an empty string.
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    files = (str(path) + "\0\0").encode("utf-16-le")
    effect_format = ctypes.WinDLL("user32").RegisterClipboardFormatW("Preferred DropEffect")
    items = [(CF_HDROP, header + files)]
    if effect_format:
        items.append((effect_format, struct.pack("<I", _DROPEFFECT_COPY)))
    try:
        return _clipboard_set(items)
    except Exception:  # noqa: BLE001 -- a clipboard failure has a fallback
        LOG.exception("Putting %s on the clipboard failed", path)
        return False


def copy_image_to_clipboard(bitmap: bytes, png: bytes) -> bool:
    """A picture, as the bitmap every program takes and the PNG that chat programs prefer."""
    items = [(CF_DIB, bitmap)]
    png_format = ctypes.WinDLL("user32").RegisterClipboardFormatW("PNG")
    if png_format:
        items.append((png_format, png))
    try:
        return _clipboard_set(items)
    except Exception:  # noqa: BLE001 -- reported to the user by the caller
        LOG.exception("Putting a picture on the clipboard failed")
        return False


def copy_text_to_clipboard(text: str) -> bool:
    try:
        return _clipboard_set([(CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))])
    except Exception:  # noqa: BLE001 -- reported to the user by the caller
        LOG.exception("Putting text on the clipboard failed")
        return False


class _LogTail:
    """Follows the game's log. Each part is read once, whatever its size: a game
    that logs an error every frame writes gigabytes over an evening."""

    CHUNK = 1024 * 1024
    OVERLAP = 4096  # A line cut in two by the last read is still found whole.

    def __init__(self, path: Path) -> None:
        self.path = path
        self._position = 0
        self._end = b""

    def read(self) -> Iterator[str]:
        """What came in since last time, in pieces. Nothing while there is no log yet."""
        while True:
            try:
                with self.path.open("rb") as handle:
                    handle.seek(self._position)
                    data = handle.read(self.CHUNK)
            except OSError:
                return
            if not data:
                return
            self._position += len(data)
            text = self._end + data
            self._end = text[-self.OVERLAP:]
            yield text.decode("utf-8", errors="replace")


def _close_game_log(game: launch.RunningGame) -> None:
    """Make sure the launcher's own handle on a finished game's log is
    closed. Nothing here ever wait()s on the game, and a handle left open
    per launch adds up over a long session."""
    try:
        game.wait(timeout=1.0)
    except Exception:  # noqa: BLE001 -- a still-running game or a closed handle: nothing to do
        pass


def _is_crash_report(path: Path, game_directory: Path) -> bool:
    """Whether a path the log named is a report of this game's. Anyone on a server can write such a line."""
    try:
        return (path.suffix.lower() == ".txt" and path.is_file()
                and path.resolve().parent == (game_directory / "crash-reports").resolve())
    except (OSError, ValueError):
        return False


def _installed_fabric_profile(version: str, directory: Path) -> Optional[str]:
    """The Fabric profile already on disk for a Minecraft version, if any.

    Fabric's installer names its own profile and offers no way to predict the
    loader number in it, so the only honest way to find one already installed
    is to look at what inherits from this version. The newest loader wins.
    """
    found = [version_id for version_id in installer.installed_versions(directory)
             if version_id.startswith(FABRIC_PROFILE_PREFIX) and installer.base_game_version(version_id, directory) == version]
    return max(found, key=lambda name: loaders.profile_order(name, version)) if found else None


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


def _ordered_versions(directory: Path, snapshots: bool = False) -> tuple[list[dict], Optional[str]]:
    """Every version the selector should list, installed ones first.

    Offline is survivable: what is already on disk still has something to
    show even when Mojang cannot be reached, and only a token empty of
    *both* is a real failure.
    """
    classified = _classify_installed(directory)

    warning: Optional[str] = None
    try:
        releases = installer.list_with_snapshots() if snapshots else installer.list_releases()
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
            "snapshot": installer.is_snapshot(v),
        }
        for v in order
    ]
    return versions, warning


class Api(ModsApi, BundlesApi, ExtraApi, InstanceApi, TransferApi, WorldsApi, StorageApi, ScreenshotsApi, SkinsApi, OptionsApi, FriendsApi):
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
        self._play_sessions: dict[int, profiles.Session] = {}
        # One long job at a time, guarded by a busy flag: the inputs
        # are locked while one runs, and a second press must not start a
        # parallel install over the top of the first.
        self._busy = False
        self._busy_lock = threading.RLock()
        self._busy_events = threading.Lock()
        # The page only ever names a version; what gets downloaded and run
        # comes from here, never from anything the page passes in.
        self._update_info: Optional[update.UpdateInfo] = None
        self._checking_update = False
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
        self._skipped_checked: set[tuple[str, str, str]] = set()
        self._world_warned: set[tuple] = set()
        # The version the page last said is selected, so a skipped-mods
        # re-check that finishes after they moved on does not ambush them.
        self._selected_version: Optional[str] = None
        self._selected_variant: Optional[str] = None
        # The game_directory of the game that is running, set at launch and
        # cleared when it exits. Repair (and the mod manager) refuse to touch
        # an instance while its game is open.
        self._running_instance: Optional[Path] = None
        # The same for a game that was still open when this launcher started.
        self._earlier: Optional[launch.EarlierGame] = _earlier_game()
        # What the last launch used, for "Copy logs for help" on its crash.
        self._last_launch: Optional[dict] = None
        # The crash report of the last game that died, for "Open crash report".
        self._crash_report: Optional[Path] = None
        self._crash_config: Optional[Path] = None
        # The icon beside the clock; none before there is a window.
        self._tray: Optional[tray.Tray] = None
        # The instance a desktop shortcut asked for, until the page takes it.
        self._launch_request: Optional[str] = None
        # Set by Cancel while a repair runs.
        self._repair_cancel: Optional[threading.Event] = None
        # A support bundle is being written; one at a time.
        self._copying = False
        # The last bundle written: the only file "Open folder" will show.
        self._last_bundle: Optional[Path] = None
        # A skin picked and validated but not uploaded yet. The page only
        # ever sees a preview of it, never a path it could swap.
        self._pending_skin: Optional[bytes] = None
        self._pending_skin_name = ""
        # Exact redaction for launches and skin requests, including after a
        # switch or renewal. Never persist this set or send it to the page.
        self._session_tokens: set[str] = set()
        self._friends_init()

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

    def _claim(self, before: Optional[Callable[[], None]] = None) -> bool:
        """Take the busy flag, or report that something else already has it.

        ``before`` runs once it is taken and before the page hears of it, so
        that a Cancel that answers at once finds something to cancel.
        """
        # Keep the page's transitions in order without holding the state
        # lock across a call to WebView.
        with self._busy_events:
            with self._busy_lock:
                if self._busy:
                    return False
                self._busy = True
            if before is not None:
                before()
            self._push("job", "onBusy", True)
        return True

    def _release(self) -> None:
        with self._busy_events:
            with self._busy_lock:
                self._busy = False
            self._push("job", "onBusy", False)

    @staticmethod
    def _spawn(name: str, worker: Callable[..., None], *args: object) -> dict:
        """A thread that fails to start cannot send a completion event."""
        try:
            threading.Thread(target=worker, args=args, daemon=True, name=name).start()
        except Exception:
            LOG.exception("Could not start %s", name)
            return {"ok": False, "error": "Could not start this task. Close other apps and try again."}
        return {"ok": True}

    def _start_job(
        self, name: str, worker: Callable[..., None], *args: object,
        finish: Optional[Callable[[], None]] = None,
    ) -> dict:
        """Take ownership of an existing claim. Only this wrapper releases it."""
        def complete() -> None:
            try:
                if finish is not None:
                    finish()
            finally:
                self._release()

        def run() -> None:
            try:
                worker(*args)
            except Exception:
                LOG.exception("Unexpected failure in %s", name)
                self._failed("The task stopped unexpectedly. Try again or click Copy logs in Settings.")
            finally:
                complete()

        result = self._spawn(name, run)
        if not result["ok"]:
            complete()
        return result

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

    def _tray_status(self) -> str:
        """The grey line in the menu of the icon beside the clock."""
        if self._game_running():
            return "Minecraft is running"
        state = self._friends.state()
        if not state["enabled"]:
            return "Friends is off"
        if state["mode"] == "hidden":
            return "Appearing offline"
        online = sum(1 for friend in state["friends"] if friend["status"] != "offline")
        return f"{online} friend{'' if online == 1 else 's'} online" if state["connected"] else "Friends: not connected"

    def _notice(self, text: str) -> None:
        """Say something that must be read but is not a failure. Stays up
        until the next job starts, like an error, without the error tone."""
        LOG.warning(text)
        self._push("job", "onNotice", text)

    def _confirm(self, title: str, message: str, *, needed: bool = False) -> bool:
        """Ask OK/Cancel in a native dialog owned by the launcher window.

        Blocks the calling thread until answered, so only ever call this
        from a worker or a js_api call, never anything the page is waiting
        on to paint. No window means nobody to ask, which counts as yes:
        a warning must never be the thing that stops a job by itself.
        ``needed`` is for what can't be taken back: without an answer it is no.
        """
        if self._window is None:
            return not needed
        try:
            return dialogs.confirm(self._window, LANGUAGE.text(title), LANGUAGE.text(message))
        except Exception:  # noqa: BLE001 -- a dialog failing is not a reason to refuse a job
            LOG.exception("Confirmation dialog failed: %s", title)
            return not needed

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
                progress.to_dict(),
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
                file_types=(LANGUAGE.text("Images (*.png;*.jpg;*.jpeg)"),),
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
        except (SyntaxError, Image.DecompressionBombError):  # Pillow's, for a broken PNG and a gigantic one
            return {"ok": False, "error": "That picture is damaged or far too large. Choose another PNG or JPEG."}
        except (UnidentifiedImageError, ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        path = custom_background_path()
        temp = path.with_name(path.name + ".tmp")
        try:
            temp.write_bytes(jpeg_bytes)
            disk.replace(temp, path)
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
        return self._spawn("maestro-versions", self._list_versions_worker)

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
            versions, warning = _ordered_versions(directory, self._option("snapshots"))
            packs = self._pack_entries(directory)
            named = [self._with_icon(item.entry(), item.directory) for item in instances.list_instances(directory)]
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
                {
                    "versions": versions,
                    "packs": packs,
                    "instances": named,
                    "warning": warning,
                    "directory": str(directory),
                },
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
            # A layout migration can touch both Fabric and Optimized, even
            # when only one variant was selected. Defer it until game exit.
            if self._game_running():
                return None
            if version is None and self._busy:
                return None  # A job is at work in these folders. The next look at the versions does it.
            if version is None:
                removal.recover(directory)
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
        return self._start_job("maestro-install", self._install_variant_worker, version, variant)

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
            self._require_idle(installer.variant_instance(version, variant, directory))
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
            return
        self._push("versions", "onInstallComplete", {"version": version, "variant": variant})
        self._result(f"{version} {VARIANT_LABELS[variant]} is ready -- press Play.")

    # -- accounts --------------------------------------------------------------
    #
    # Several Microsoft accounts, one active, stored by core.accounts beside
    # the game folder (it migrates the old single maestro_account.json the
    # first time it is read). self._account is the active one's live session:
    # its access token, or an empty one while offline. Tokens never reach the
    # page -- it gets uuids, names, flags and cached skin images only.

    def _accounts_payload(self, directory: Path) -> list[dict]:
        try:
            stored = accounts.list_accounts(directory)
        except AuthError:
            LOG.exception("Could not read the saved accounts in %s", directory)
            return []
        payload = []
        for entry in stored:
            try:
                head = skins.load_cached_skin(skins_cache_dir(), entry.uuid)
            except skins.SkinError:
                head = None
            payload.append(
                {
                    "uuid": entry.uuid,
                    "username": entry.username or "Player",
                    "active": entry.is_active,
                    "needsSignIn": entry.needs_sign_in,
                    "skin": _png_data_url(head),
                }
            )
        return payload

    def _push_accounts(self, directory: Path) -> None:
        self._push("account", "onAccounts", {"accounts": self._accounts_payload(directory)})

    def get_accounts(self) -> dict:
        """The saved accounts, for the account panel. No tokens."""
        return {"ok": True, "accounts": self._accounts_payload(self._directory)}

    def _set_account(self, account: Optional[Account]) -> None:
        """Replace the live session under _folder_lock. Previews belong to one identity."""
        if account is None or self._account is None or account.uuid != self._account.uuid:
            self._pending_skin = None
        self._account = account
        self._friends.set_account(account.uuid if account else None, account.username if account else "")
        self._account_obtained = time.monotonic() if account and account.access_token else None
        if account and account.access_token and account.access_token != OFFLINE_ACCESS_TOKEN:
            self._session_tokens.add(account.access_token)

    def restore_account(self) -> dict:
        """Bring back the active saved account on startup, without a browser.

        ``accounts.ensure_fresh`` renews the saved token and never falls
        through to an interactive login, so a dead one just leaves the panel
        saying "Sign in again" rather than opening a browser nobody asked for.
        """
        with self._busy_lock:
            if self._restoring:
                return {"ok": True}
            if self._busy:
                return {"ok": False, "error": "Wait for the current job to finish, then try again."}
            directory, generation = self._folder_snapshot()
            self._restoring = True
            result = self._spawn("maestro-restore", self._restore_account_worker, directory, generation)
            if not result["ok"]:
                self._restoring = False
        return result

    def _restore_account_worker(self, directory: Path, generation: int) -> None:
        try:
            self._restore_account(directory, generation)
        except Exception:  # noqa: BLE001 -- a restore must never leave Sign in blocked
            LOG.exception("Restoring the saved login failed unexpectedly")
            self._while_current(generation, lambda: self._push("account", "onSignedOut", {"message": None}))
        finally:
            with self._busy_lock:
                if self._folder_generation == generation:
                    self._restoring = False

    def _restore_account(self, directory: Path, generation: int) -> None:
        # The saved accounts live inside the game folder, alongside versions
        # and mods, so a login restored for a folder that is no longer the
        # current one is dropped rather than signing the new folder in.
        def push(event: str, payload: dict) -> bool:
            def send() -> None:
                if event == "onSignedOut":
                    self._set_account(None)
                self._push("account", event, payload)

            return self._while_current(generation, send)

        try:
            active = accounts.get_active(directory)
        except AuthError as exc:
            push(
                "onSignedOut",
                {"message": f"Could not read your saved accounts: {exc} Click Sign in to add your account again."},
            )
            return
        self._while_current(generation, lambda: self._push_accounts(directory))
        if active is None:
            push("onSignedOut", {"message": None})
            return
        if active.needs_sign_in:
            push(
                "onSignedOut",
                {
                    "username": active.username,
                    "message": (
                        f"The saved login for {active.username} has expired. Click Sign in at "
                        "the top right, then Sign in again next to your name."
                    ),
                },
            )
            return

        client_id = _client_id()
        if client_id is None:
            push(
                "onSignedOut",
                {
                    "username": active.username,
                    "message": (
                        f"Signed in as {active.username} last time, but there is no Azure "
                        "client ID to renew it with. See PLAN.md M0."
                    ),
                },
            )
            return

        if not push("onRestoring", {"username": active.username}):
            return
        try:
            account = accounts.ensure_fresh(client_id, directory, active.uuid)
        except AccountNeedsSignIn as exc:
            # The normal end of a token's life, not an error worth shouting
            # about. The account stays listed, marked "Sign in again".
            push(
                "onSignedOut",
                {
                    "username": exc.username or active.username,
                    "message": f"{exc} Click Sign in at the top right, then Sign in again next to your name.",
                },
            )
            self._while_current(generation, lambda: self._push_accounts(directory))
            return
        except AuthError as exc:
            if _is_network_failure(exc):
                # Offline. Keep the account so single-player still works;
                # Play tries to renew it again, and goes online if it can.
                def offline() -> None:
                    self._set_account(Account(
                        username=active.username or "Player",
                        uuid=active.uuid,
                        access_token="",
                        refresh_token="",
                    ))
                    self._push(
                        "account",
                        "onSignedIn",
                        {"username": active.username or "Player", "uuid": active.uuid, "offline": True},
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
                    "username": active.username,
                    "message": f"Could not restore your login: {exc} Click Sign in to try again.",
                },
            )
            return

        def signed_in() -> None:
            self._set_account(account)
            self._push("account", "onSignedIn", {"username": account.username, "uuid": account.uuid})
            self._push_accounts(directory)

        if not self._while_current(generation, signed_in):
            LOG.info("Dropping the login restored for %s: the game folder changed.", directory)

    def sign_in(self) -> dict:
        """Add an account (or sign one in again): Microsoft's account picker
        in the browser, off the UI thread. The new login becomes active."""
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
        if self._restoring:
            self._release()
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        return self._start_job("maestro-login", self._sign_in_worker, client_id)

    def _sign_in_worker(self, client_id: str) -> None:
        directory = self._directory
        self._status("Opening your browser to sign in with Microsoft...")
        try:
            # select_account so "Add account" can pick a different Microsoft
            # account rather than silently reusing the one already signed in.
            account = accounts.sign_in(
                client_id, directory, select_account=True, on_status=self._status
            )
        except LoginCancelled:
            # Whoever was signed in before stays signed in.
            self._failed("Sign in was cancelled.")
            self._push_accounts(directory)
            return
        except Exception as exc:  # noqa: BLE001 -- AuthError, or anything that would keep the lock
            if not isinstance(exc, AuthError):
                LOG.exception("Sign in failed unexpectedly")
            self._failed(f"Sign in failed: {exc} Click Sign in to try again.")
            self._push_accounts(directory)
            return

        with self._folder_lock:
            self._set_account(account)
        self._push("account", "onSignedIn", {"username": account.username, "uuid": account.uuid})
        self._push_accounts(directory)
        self._result(f"Signed in as {account.username}.")

    def switch_account(self, uuid: str) -> dict:
        """Make another saved account the active one and renew its login."""
        if not isinstance(uuid, str) or not uuid:
            return {"ok": False, "error": "No account given."}
        if self._restoring:
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        # Held through the switch, like set_game_folder(): a Play claiming the
        # flag between a bare check and the switch would start with one
        # account and have it swapped (or emptied) under its worker.
        with self._busy_lock:
            if self._busy or self._restoring:
                return {"ok": False, "error": "Wait for the current job to finish, then switch accounts."}
            directory = self._directory
            try:
                chosen = accounts.set_active(directory, uuid)
            except AuthError as exc:
                self._push_accounts(directory)
                return {"ok": False, "error": str(exc)}
            with self._folder_lock:
                self._set_account(None)
            LOG.info("Switched the active account to %s", chosen.username)
            return self.restore_account()

    def remove_account(self, uuid: str) -> dict:
        """Forget a saved account, after asking. A running game is left alone.

        If it was the active one, the most recently used account left takes
        over; with none left the panel goes back to "Sign in".
        """
        if not isinstance(uuid, str) or not uuid:
            return {"ok": False, "error": "No account given."}
        if self._restoring:
            # A restore still in flight for the account being removed would
            # sign it back in after the removal (and race the takeover's own
            # restore below).
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        with self._busy_lock:
            if self._busy:
                return {"ok": False, "error": "Wait for the current job to finish, then remove the account."}
        directory, generation = self._folder_snapshot()
        try:
            known = {entry.uuid: entry for entry in accounts.list_accounts(directory)}
        except AuthError as exc:
            return {"ok": False, "error": str(exc)}
        entry = known.get(uuid)
        if entry is None:
            self._push_accounts(directory)
            return {"ok": False, "error": "That account is no longer saved."}
        if not self._confirm(
            "Remove account",
            f"Remove {entry.username or 'this account'} from MaestroLauncher?\n\n"
            "Its saved login is deleted from this PC. Your worlds, mods and the "
            "Minecraft account itself are not touched, and you can add it again "
            "any time with Add account.",
            needed=True,
        ):
            return {"ok": False, "cancelled": True}
        # Asked again under the flag: a Play (or a restore) may have started
        # while the box was open, and its worker holds the account.
        with self._busy_lock:
            if generation != self._folder_generation:
                return {"ok": False, "error": "The game folder changed. Reopen Accounts and try again."}
            if self._busy or self._restoring:
                return {"ok": False, "error": "Wait for the current job to finish, then remove the account."}
            try:
                new_active = accounts.remove(directory, uuid)
            except AuthError as exc:
                return {"ok": False, "error": f"Could not remove the account: {exc}"}
            was_active = self._account.uuid == uuid if self._account is not None else entry.is_active
            if was_active:
                with self._folder_lock:
                    self._set_account(None)
                if new_active is not None:
                    self._result(f"Removed {entry.username}. Switching to {new_active.username}...")
                    return self.restore_account()

        if was_active:
            self._push("account", "onSignedOut", {"message": None})
        self._push_accounts(directory)
        self._result(f"Removed {entry.username}.")
        return {"ok": True}

    # -- play ----------------------------------------------------------------

    def _signed_in(self) -> bool:
        """An account Play can use: a live session, or the active saved
        account kept while offline (see _restore_account) that Play renews
        first."""
        return self._account is not None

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
        if client_id is None:
            return account if account.access_token else self._offline(account)

        self._status("Checking your Minecraft login...")
        try:
            renewed = accounts.ensure_fresh(client_id, directory, account.uuid)
        except (AccountNeedsSignIn, accounts.AccountNotFound):
            with self._folder_lock:
                if self._account is account:
                    self._set_account(None)
            self._push("account", "onSignedOut", {"message": None})
            self._push_accounts(directory)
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
            # Not if they switched account (or changed folder) meanwhile:
            # that would swap the account back behind their back.
            if self._account is account:
                self._set_account(renewed)
        return renewed

    def _offline(self, account: Account) -> Account:
        self._status("Microsoft cannot be reached -- starting offline. Multiplayer needs the internet.")
        return dataclasses.replace(account, access_token=OFFLINE_ACCESS_TOKEN)

    @staticmethod
    def _parse_join(join: object) -> tuple[Optional[tuple[str, int]], Optional[str]]:
        """``{"host": str, "port": int}`` -> ``(host, port)``, or an error."""
        if join is None:
            return None, None
        if not isinstance(join, dict):
            return None, "That server address could not be read. Check it and click Join again."
        host = join.get("host")
        port = join.get("port")
        if isinstance(port, str) and port.strip().isdigit():
            port = int(port.strip())
        if not isinstance(host, str) or not host.strip():
            return None, "The server has no address. Edit it and add one, then click Join again."
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return None, "The server's port must be a number from 1 to 65535. Edit it and click Join again."
        return (host.strip(), port), None

    def play(
        self,
        version: str,
        variant: str,
        memory_mb: int,
        join: Optional[dict] = None,
        accept_warnings: bool = False,
    ) -> dict:
        """Install the chosen version if it is missing, check it, then launch it.

        One press for the whole thing: whether the files happen to be on
        disk already is not a decision worth making anyone take.

        ``variant`` is "fabric", "optimized", "vanilla" or "pack:<instance
        folder>" for an imported modpack. ``join`` is None or ``{"host": str,
        "port": int}`` to join that server once the game has loaded. The
        pre-flight check runs first; warnings stop the launch unless
        ``accept_warnings`` (the checklist's "Launch anyway"), blockers always.
        """
        # Only whether it is a Join: the address may be a friend's, and this log
        # goes into support bundles.
        # This entry is logged unconditionally, before any of the checks
        # below, so a press that produces no visible result at all still
        # proves the call reached Python and shows exactly which check (if
        # any) turned it away.
        LOG.info(
            "play() called: version=%r variant=%r memory_mb=%r join=%r accept_warnings=%r",
            version, variant, memory_mb, join is not None, accept_warnings,
        )
        if not _known_variant(variant):
            LOG.warning("play() refused: unknown variant %r.", variant)
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not version and not _is_pack(variant):
            LOG.warning("play() refused: no version selected.")
            return {"ok": False, "error": "Pick a version first."}
        world = join.get("world") if isinstance(join, dict) else None
        if world is not None:
            if not isinstance(world, str) or not world or Path(world).name != world or len(world) > 255:
                return {"ok": False, "error": "Refresh the list of worlds, then try again."}
            join = None
        join_target, join_error = self._parse_join(join)
        if join_error:
            LOG.warning("play() refused: %s", join_error)
            return {"ok": False, "error": join_error}
        if not self._signed_in():
            LOG.warning("play() refused: not signed in (account=%r).", self._account)
            return {
                "wait": self._restoring,
                "ok": False,
                "error": "Sign in first -- Minecraft will not start without an account.",
            }
        try:
            memory = int(memory_mb or launch.DEFAULT_MEMORY_MB)
        except (TypeError, ValueError):
            memory = launch.DEFAULT_MEMORY_MB
        if memory < launch.MINIMUM_MEMORY_MB:
            memory = launch.DEFAULT_MEMORY_MB
        if not self._claim():
            LOG.warning("play() refused: another job is already running.")
            return {"ok": False, "error": "Something else is still running."}
        if self._restoring:
            self._release()
            return {"ok": False, "wait": True, "error": "Still checking your saved login. Try Play again in a moment."}
        if self._game_running():
            self._release()
            return {
                "ok": False,
                "error": "Minecraft is already running. Close it before starting it again." if self._game else
                         "Minecraft is still open from before. Close it first. If you can't see it, end Java in Windows' Task Manager.",
            }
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
        return self._start_job(
            "maestro-play", self._play_worker, version, variant, memory, join_target, bool(accept_warnings), world
        )

    # -- modpacks as versions ------------------------------------------------

    def _find_pack(self, variant: str, directory: Path) -> mrpack.PackInstance:
        """The installed pack a "pack:<folder>" variant names."""
        folder = variant[len(PACK_VARIANT_PREFIX):]
        for pack in mrpack.list_packs(directory):
            if pack.directory.name == folder:
                return pack
        raise LaunchError(
            "That modpack is not installed in this game folder any more. Pick another "
            "version, or import the pack again."
        )

    def _pack_entries(self, directory: Path) -> list[dict]:
        """Installed packs for the version selector."""
        try:
            packs = mrpack.list_packs(directory)
        except Exception:  # noqa: BLE001 -- a broken pack must not hide the version list
            LOG.exception("Listing modpacks in %s failed", directory)
            return []
        return [self._with_icon(self._pack_entry(pack), pack.directory) for pack in packs]

    @staticmethod
    def _pack_entry(pack: mrpack.PackInstance) -> dict:
        return {
            "variant": PACK_VARIANT_PREFIX + pack.directory.name,
            "label": f"{pack.name} · {pack.minecraft_version}",
            "name": pack.name,
            "version": pack.minecraft_version,
            "loader": pack.loader,
        }

    def _ensure_pack_profile(
        self, pack: mrpack.PackInstance, directory: Path, report: Callable[[Progress], None]
    ) -> str:
        """The profile a pack launches, installed again if the game folder
        lost it (or never finished downloading it)."""
        minecraft = pack.minecraft_version
        if not installer.is_installed(minecraft, directory) or not installer.version_files_complete(
            minecraft, directory
        ):
            self._status(f"Installing Minecraft {minecraft} for {pack.name}...")
            installer.install_version(minecraft, directory, on_progress=report)
        profile = pack.version_id_to_launch
        if installer.is_installed(profile, directory) and (
                profile == minecraft or installer.version_files_complete(profile, directory)):
            self._status(f"{pack.name} is ready.")
            return pack.version_id_to_launch
        if pack.loader_version:
            self._status(f"Installing {loaders.label(pack.loader)} for {pack.name}...")
            return installer.install_loader(
                pack.loader, minecraft, directory, loader_version=pack.loader_version, on_progress=report
            )
        return minecraft

    def _game_running(self) -> bool:
        game = self._game or self._earlier
        if game is None:
            return False
        try:
            running = game.is_running()
            if not running and game is self._earlier:
                self._earlier = None
            return running
        except Exception:
            # A failed poll is not proof of exit. Protect the game until
            # the watcher or a later poll can confirm that it has closed.
            LOG.warning("Could not check the Minecraft process", exc_info=True)
            return True

    def _open_instance(self) -> Optional[Path]:
        earlier = self._earlier
        return self._running_instance or (earlier.instance if earlier and self._game is None else None)

    def _instance_running(self, path: Path) -> bool:
        """Vanilla and Fabric can name the same instance, including through a junction."""
        running = self._open_instance()
        return (running is None or _same_path(running, path)) and self._game_running()

    def _require_idle(self, instance: Path) -> None:
        if self._instance_running(instance):
            raise InstallError("Close Minecraft first, then try changing this instance again.")
        if badmod.active(instance):
            raise InstallError(badmod.BUSY)

    def _shared_data_running(self, directory: Path) -> bool:
        """A different built-in version can still be using the same packs or saves."""
        running = self._open_instance()
        if running is None:
            return self._game_running()
        return (not running.name.startswith((instances.FOLDER_PREFIX, mrpack.PACK_DIR_PREFIX))
                and _same_path(running.parent, directory / installer.INSTANCES_DIRNAME)
                and self._game_running())

    # -- pre-flight -----------------------------------------------------------

    def _preflight_passes(
        self,
        request: dict,
        directory: Path,
        profile_id: str,
        variant: str,
        memory_mb: int,
        instance: Path,
        accept_warnings: bool,
        java: Optional[str] = None,
        first: Optional[preflight.PreflightCheck] = None,
    ) -> bool:
        """Run the pre-flight checks. True to go on launching.

        Anything to show goes to the page as a checklist, and the launch
        stops there: the page offers the fixes, "Launch anyway" for warnings
        only, and calls play() again. All-ok shows nothing at all.
        """
        self._status("Checking everything is ready to play...")
        try:
            result = preflight.run_preflight(
                directory, profile_id, variant, memory_mb, instance,
                **({"java_executable": java} if java else {}),
            )
        except Exception:  # noqa: BLE001 -- the checks failing must not be what stops a launch
            LOG.exception("Pre-flight checks failed to run for %s", profile_id)
            return True
        if first is not None:
            result.checks.insert(0, first)
        LOG.info("Pre-flight for %s: %s", profile_id, preflight.summarize(result.checks))
        if result.status == preflight.OK:
            return True
        if result.status == preflight.WARN and accept_warnings:
            LOG.info("Launching %s despite pre-flight warnings, as asked.", profile_id)
            return True
        self._push("preflight", "onResult", {**result.to_dict(), "request": request})
        return False

    @staticmethod
    def _snapshot_warning(version: str, sources: Sequence[Path]) -> Optional[preflight.PreflightCheck]:
        """Said once for each snapshot, and only when there is a world to lose."""
        if not installer.is_snapshot(version) or version in _known_snapshots():
            return None
        if not any((world / "level.dat").is_file() for saves in sources if saves.is_dir() for world in saves.iterdir()):
            return None
        return preflight.PreflightCheck(
            "snapshot", preflight.WARN, "This is a snapshot",
            f"{version} is a test version. A world opened in it can break, and older versions can't open it "
            "afterwards. Back up your worlds first: Instances > Worlds > Back up.",
        )

    @staticmethod
    def _remember_snapshot(version: str) -> None:
        _write_setting("snapshotsKnown", [*_known_snapshots(), version][-200:])

    def _play_worker(
        self,
        version: str,
        variant: str,
        memory_mb: int,
        join: Optional[tuple[str, int]] = None,
        accept_warnings: bool = False,
        world: Optional[str] = None,
    ) -> None:
        LOG.info(
            "Play worker started: version=%s variant=%s memory_mb=%s join=%s",
            version, variant, memory_mb, join is not None,
        )
        account = self._account
        directory = self._directory
        if account is None:
            # play() checked under the busy flag, but never trust it blindly:
            # a None here used to surface as "'NoneType' has no attribute".
            self._failed("Sign in first -- Minecraft will not start without an account.")
            return
        report = self._reporter()
        request = {
            "version": version,
            "variant": variant,
            "memoryMb": memory_mb,
            "join": {"host": join[0], "port": join[1]} if join else {"world": world} if world else None,
        }

        try:
            prefs = profiles.settings(data_dir(), directory, version, variant)
            if prefs["memoryMb"]:
                memory_mb = request["memoryMb"] = prefs["memoryMb"]
                request["instanceMemory"] = True
            java = prefs["java"]
            if prefs.get("invalidJava") or (java and not Path(java).is_file()):
                raise LaunchError("Your selected Java is missing. Open Instances and reset Java to Automatic.")
            pack: Optional[mrpack.PackInstance] = None
            if instances.is_named(variant):
                item = instances.get(directory, variant)
                if item.version != version:
                    raise LaunchError("This instance changed. Select it again beside Play.")
                profile_id = self._ensure_instance_profile(item, directory, report)
                game_directory, check_variant = item.directory, item.loader
            elif _is_pack(variant):
                pack = self._find_pack(variant, directory)
                profile_id = self._ensure_pack_profile(pack, directory, report)
                # A pack is its own world: its saves, options and screenshots
                # stay inside its folder. Linking the shared ones in would set
                # aside what the pack shipped (its options.txt, its own
                # resource packs), which is exactly what not to lose.
                game_directory = pack.directory
                check_variant = pack.loader
            else:
                profile_id = self._ensure_profile(version, variant, directory, report)
                # Every version launches in its own directory. Mods belong to
                # a game version, and two versions sharing one mods folder is
                # what makes Fabric refuse to start. Vanilla uses the same
                # one: it ignores mods/, and the shared worlds come along.
                game_directory = installer.instance_directory(profile_id, directory)
                check_variant = variant

            # After the install, so the checks that read the installed version
            # (Java, integrity) see what is actually about to run.
            sources = ([game_directory / "saves"] if _private_variant(variant)
                       else backups.shared_saves(directory, game_directory))
            snapshot = self._snapshot_warning(version, sources)
            if not self._preflight_passes(
                request, directory, profile_id, check_variant, memory_mb, game_directory, accept_warnings, java, snapshot
            ):
                LOG.info("Play stopped at the pre-flight checklist for %s.", profile_id)
                self._status("")
                return
            if snapshot is not None and accept_warnings:
                self._remember_snapshot(version)

            # After the install rather than before it: the world format
            # comes from the client jar, so a
            # version being installed by this very press would otherwise
            # never get its warning.
            if not all(self._confirm_world_state(profile_id, directory, saves) for saves in sources):
                LOG.info("Play cancelled at the world warning for %s.", profile_id)
                self._result("Launch cancelled.")
                return

            account = self._session_for_play(account, directory)
            if account is None:
                return

            self._status(f"Starting {pack.name if pack else 'Minecraft ' + profile_id}...")

            if _private_variant(variant):
                game_directory.mkdir(parents=True, exist_ok=True)
            else:
                # Worlds, settings and packs are shared across versions; only
                # mods are not. Relinking before every launch keeps an
                # instance made before this existed in step with one made
                # after. It also creates the instance folder, repairing
                # whatever is in the way first -- a plain mkdir here would
                # fail on a stray file before it could.
                for note in installer.link_shared_data(game_directory, directory):
                    self._status(note)

            if world and not (launch.can_open_world(profile_id, directory, world)
                              and (game_directory / "saves" / world / "level.dat").is_file()):
                self._notice("Minecraft can't open this world by itself here. Pick it under Singleplayer.")
                world = None

            if prefs["window"]:
                try:
                    gameoptions.set_fullscreen(game_directory, prefs["window"] == gameoptions.FULLSCREEN)
                except instances.InstanceError as exc:
                    self._notice(str(exc))  # Not worth keeping anyone from playing.
            size = gameoptions.size(prefs["window"])
            java_options = prefs["javaOptions"].split()

            # Logged (not shown as status) because this is the exact call that
            # either produces a game log or doesn't -- the detail a bare
            # exception message below would otherwise lose.
            LOG.info(
                "Constructing launch command: profile=%s directory=%s game_directory=%s "
                "memory_mb=%s join=%s",
                profile_id,
                directory,
                game_directory,
                memory_mb,
                join is not None,
            )
            # Record before launch, since even a failed launch can write logs.
            if account.access_token and account.access_token != OFFLINE_ACCESS_TOKEN:
                with self._folder_lock:
                    self._session_tokens.add(account.access_token)
            game = launch.launch(
                profile_id,
                directory,
                account.username,
                account.uuid,
                account.access_token,
                memory_mb=memory_mb,
                game_directory=game_directory,
                join=join,
                **({"world": world} if world else {}),
                **({"resolution": size} if size else {}),
                **({"jvm_arguments": java_options} if java_options else {}),
                **({"java_executable": java} if java else {}),
            )
        except (InstallError, ModError, LaunchError, instances.InstanceError) as exc:
            LOG.exception("Play failed for %s/%s", version, variant)
            self._failed(f"Could not start the game: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Play failed unexpectedly for %s/%s", version, variant)
            if getattr(exc, "winerror", None) == 448:
                self._failed(
                    winpath.LINKS_BLOCKED if winpath.redirection_guarded() else
                    "Windows blocked a folder link in this installation (error 448). "
                    "Check the selected game folder and use the Windows account that created it. "
                    "Keep your saves and backups in place."
                )
                return
            self._failed(f"Could not start the game: {exc}")
            return

        self._friends_launched(game, account.uuid, version, variant, directory, join)
        with self._busy_lock:
            self._game = game
            self._running_instance = game_directory
        try:
            launch.remember_game(data_dir() / RUNNING_FILE, game, game_directory)
        except Exception:  # noqa: BLE001 -- only a launcher that is closed and opened again misses it
            LOG.warning("Could not note which game is running.", exc_info=True)
        self._crash_report = None
        self._last_launch = {
            "directory": directory,
            "version": profile_id,
            "variant": check_variant,
            "gameDirectory": game_directory,
            "memoryMb": memory_mb,
            "history": (version, variant),
            "java": java,
            "game": game,
        }
        self._push("play", "onLaunching", {"profile": profile_id, "pid": game.pid})
        self._status(f"Waiting for {profile_id} to reach the main menu...")
        try:
            outcome, detail = self._await_game_start(game)
        except Exception:  # noqa: BLE001 -- keep watching in the background instead
            LOG.exception("Watching %s start failed", profile_id)
            outcome, detail = "timeout", None

        if outcome == "menu":
            self._mark_playing(game)
            self._push(
                "job",
                "onPlayStarted",
                {"profile": profile_id, "pid": game.pid, "logPath": str(game.log_path)},
            )
            self._result(f"Minecraft {profile_id} is running (pid {game.pid}).")
            self._push("play", "onPlaying", {"profile": profile_id, "pid": game.pid})
            self._watch_until_exit(game, profile_id, game_directory)
        elif outcome in ("crashed", "exited"):
            crash = self._report_game_death(
                game, profile_id, game_directory, outcome, detail, started=False
            )
            self._after_death(game, profile_id, crash)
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

    def _game_exited(self, game: launch.RunningGame, profile_id: str) -> None:
        """Tell the Play button, and stop calling the instance busy."""
        with self._busy_lock:
            session = self._play_sessions.pop(id(game), None)
            current = self._game is None or self._game is game
            if self._game is game:
                self._running_instance = None
                self._game = None
        if session:
            self._save_playtime(session, final=True)
        if current:
            self._push("play", "onExited", {"profile": profile_id, "pid": game.pid})

    def _mark_playing(self, game: launch.RunningGame) -> None:
        with self._busy_lock:
            context = self._last_launch
            if self._game is not game or not context or "history" not in context:
                return
            try:
                session = profiles.Session(
                    data_dir(), context["directory"], *context["history"], time.monotonic(), int(time.time())
                )
            except OSError:
                LOG.warning("Launcher data unavailable. Skipping play history for this game.")
                return
            self._play_sessions[id(game)] = session
        self._save_playtime(session)

    @staticmethod
    def _save_playtime(session: profiles.Session, *, final: bool = False) -> None:
        try:
            session.checkpoint(final=final)
        except Exception:
            # Unwritable launcher data must never interfere with the game watcher.
            LOG.warning("Could not save play history.", exc_info=True)

    def _after_death(self, game: launch.RunningGame, profile_id: str, crash: dict) -> None:
        """Free the instance and offer help, but only once the game is really gone.

        Some mods catch a crash and play on after the report is written.
        """
        def end() -> None:
            self._wait_for_exit(game)
            _close_game_log(game)
            self._game_exited(game, profile_id)
            self._offer_help(crash)

        if not self._game_running():
            end()
        elif not self._spawn("maestro-play-watch", end)["ok"]:
            self._watch_failed(game, profile_id)

    def _wait_for_exit(self, game: launch.RunningGame) -> None:
        while self._game is game and self._game_running():
            session = self._play_sessions.get(id(game))
            if session:
                self._save_playtime(session)
            time.sleep(2.0)

    def _watch_after_timeout(
        self, game: launch.RunningGame, profile_id: str, game_directory: Path
    ) -> None:
        """Background continuation of _await_game_start() past its own
        deadline, for the Play button's benefit -- and, if the game dies
        instead of reaching the menu, to still say so."""

        def run() -> None:
            crash: Optional[dict] = None
            try:
                outcome, detail = self._await_game_start(game, timeout_s=None)
                if outcome == "menu":
                    self._mark_playing(game)
                    self._push("play", "onPlaying", {"profile": profile_id, "pid": game.pid})
                    self._watch_until_exit(game, profile_id, game_directory)
                    return
                # "crashed" or "exited" -- either way, not running any more
                crash = self._report_game_death(
                    game, profile_id, game_directory, outcome, detail, started=False
                )
            except Exception:  # noqa: BLE001 -- the Play button must still hear back
                LOG.exception("Watching %s past its start timeout failed", profile_id)
            self._wait_for_exit(game)  # A mod can catch a crash and play on.
            _close_game_log(game)
            self._game_exited(game, profile_id)
            self._offer_help(crash)

        if not self._spawn("maestro-play-watch", run)["ok"]:
            self._watch_failed(game, profile_id)

    def _watch_until_exit(
        self, game: launch.RunningGame, profile_id: str, game_directory: Path
    ) -> None:
        """Once a launch has reached the main menu, this is the only thing
        left to track: tell the Play button when the game actually closes,
        and say so if it crashed rather than being quit."""

        def run() -> None:
            self._wait_for_exit(game)
            crash: Optional[dict] = None
            try:
                code = game.process.poll()
                if code != 0 or launch.find_crash_report(game_directory, game.started_at):
                    crash = self._report_game_death(
                        game, profile_id, game_directory, "exited", str(code), started=True
                    )
            except Exception:  # noqa: BLE001 -- the Play button must still hear back
                LOG.exception("Reporting how %s exited failed", profile_id)
            # The launcher's copy of the log handle; the game had its own.
            _close_game_log(game)
            self._game_exited(game, profile_id)
            self._offer_help(crash)

        if not self._spawn("maestro-play-watch", run)["ok"]:
            self._watch_failed(game, profile_id)

    def _watch_failed(self, game: launch.RunningGame, profile_id: str) -> None:
        # Restore the button without discarding the process. A subsequent
        # Play or write must still poll it before accessing the instance.
        with self._busy_lock:
            self._play_sessions.pop(id(game), None)
        self._push("play", "onWatchFailed", {"profile": profile_id, "pid": game.pid})
        self._failed("Could not monitor Minecraft. Close the game before pressing Play again.")

    def _report_game_death(
        self,
        game: launch.RunningGame,
        profile_id: str,
        game_directory: Path,
        outcome: str,
        detail: Optional[str],
        started: bool,
    ) -> dict:
        """Put why the game died in the status line, as an error. Returns
        ``{"message": str, "report": Optional[Path], "game": game}`` for the help card.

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
            message = f"Minecraft {profile_id} stopped. Log: {game.log_path}"
            self._failed(message)
            return {"message": message, "report": None, "game": game}

    def _describe_game_death(
        self,
        game: launch.RunningGame,
        profile_id: str,
        game_directory: Path,
        outcome: str,
        detail: Optional[str],
        started: bool,
    ) -> dict:
        report: Optional[Path] = None
        if outcome == "crashed" and detail and _is_crash_report(Path(detail), game_directory):
            report = Path(detail)
        if report is None:
            report = launch.find_crash_report(game_directory, game.started_at)

        when = "" if started else " while starting"
        if report is not None:
            reason = logbundle.redact(launch.summarize_crash_report(report) or "", self._session_tokens)
            because = f": {reason}" if reason else ""
            because += "" if because.endswith(".") else "."
            message = f"Minecraft {profile_id} crashed{when}{because} Crash report: {report}"
        elif outcome == "crashed":
            message = f"Minecraft {profile_id} crashed{when}. Log: {game.log_path}"
        elif started:
            message = (
                f"Minecraft {profile_id} closed unexpectedly (exit code {detail}). "
                f"Log: {game.log_path}"
            )
        else:
            message = (
                f"Minecraft {profile_id} exited before reaching the main menu "
                f"(exit code {detail}). Log: {game.log_path}"
            )
        self._failed(message)
        return {"message": message, "report": report, "game": game}

    def _offer_help(self, crash: Optional[dict]) -> None:
        """Show the crash card: what happened, "Copy logs for help" and, when
        there is one, "Open crash report". Nothing when the game was quit."""
        if self._ask_about_test(crash is not None):
            return
        if crash is None:
            return
        report = crash.get("report")
        self._crash_report = report
        self._push(
            "play",
            "onCrashed",
            {"message": crash.get("message") or "Minecraft stopped unexpectedly.", "hasReport": report is not None,
             "findBadMod": self._can_find_bad_mod(), **self._crash_help(crash)},
        )

    def _crash_help(self, crash: dict) -> dict:
        """What the crash card says in plain words, and the button that goes with it."""
        self._crash_config = None
        context = self._last_launch
        if not context or "history" not in context or crash.get("game") is None:
            return {}
        if context.get("game", crash["game"]) is not crash["game"]:
            return {}  # Another one was started meanwhile. Its settings are not this game's.
        version, variant = context["history"]
        game = crash["game"]
        try:
            prefs = profiles.settings(data_dir(), context["directory"], version, variant)
            found = crashhelp.diagnose(
                game.log_path, crash.get("report"), context["gameDirectory"], game.pid,
                own_java=bool(context.get("java")), java_options=bool(prefs["javaOptions"]), modded=context["variant"] != "vanilla",
            )
        except Exception:  # noqa: BLE001 -- the card without it still helps
            LOG.exception("Reading why the game stopped failed")
            return {}
        if found is None:
            return {}
        LOG.info("The game stopped because: %s", found.id)
        fix, memory = found.fix, 0
        if fix == crashhelp.MEMORY:
            memory = self._more_memory(context["memoryMb"])
            fix = fix if memory else ""
        self._crash_config = found.config
        text = found.text if fix or found.fix != crashhelp.MEMORY else f"{found.text} This PC has no more to give it. Lower the render distance, or use fewer mods."
        return {"why": text, "fix": fix, "memoryMb": memory,
                "request": {"version": version, "variant": variant, "instanceMemory": bool(prefs["memoryMb"])}}

    @staticmethod
    def _more_memory(current: int) -> int:
        """2 GB more than it had, as long as Windows keeps enough. 0 when there is no more."""
        status = preflight.memory_status()
        if status is None:
            return 0
        most = min(status[0] - preflight.WINDOWS_COMFORT_MB, profiles.MAX_MEMORY_MB)
        wanted = min(current + 2048, most - most % 512)
        return wanted if wanted >= current + 512 else 0

    def crash_reset_config(self) -> dict:
        """Move the damaged settings file the crash card named out of the way, and only that."""
        config = self._crash_config
        if config is None:
            return {"ok": False, "error": "Nothing to reset any more."}
        if self._game_running():
            return {"ok": False, "error": "Close Minecraft first."}
        try:
            crashhelp.set_aside(config)
        except OSError as exc:
            return {"ok": False, "error": f"Could not move {config.name}. {disk.explain(exc)}"}
        self._crash_config = None
        return {"ok": True, "text": f"Moved {config.name} out of the way. Press Play to try again."}

    def open_crash_report(self) -> dict:
        """Open the last crash report the launcher found, and only that."""
        report = self._crash_report
        if report is None or not report.is_file():
            return {"ok": False, "error": "That crash report is not there any more."}
        try:
            _open_path(report)
        except OSError as exc:
            LOG.exception("Could not open %s", report)
            return {"ok": False, "error": f"Could not open the crash report ({exc}). It is at {report}"}
        return {"ok": True}

    def focus_game(self) -> dict:
        """Bring the running game's window to the front, best-effort.

        Windows normally refuses to let a background process steal focus,
        but this only ever runs from a click inside our own window, which
        the OS already treats as the foreground process -- exactly the case
        SetForegroundWindow is allowed to act on, no extra tricks needed.
        """
        game = self._game
        if game is None or not self._game_running():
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

        if user32.IsIconic(hwnds[0]):
            user32.ShowWindow(hwnds[0], 9)  # SW_RESTORE, which would make a maximized window smaller.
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
        log = _LogTail(game.log_path)
        cut_off = ""  # A crash line whose end had not been written yet.

        def news() -> Optional[tuple[str, Optional[str]]]:
            nonlocal cut_off
            for text in log.read():
                if any(marker in text for marker in MENU_MARKERS):
                    return "menu", None
                match = _CRASH_REPORT_RE.search(text)
                if match and match.end() < len(text):
                    return "crashed", match.group(1).strip()
                cut_off = match.group(1).strip() if match else ""
            return None

        while time.monotonic() < deadline:
            found = news()
            if found:
                return found

            if not game.is_running():
                # The crash line can land a beat after the process handle
                # already reports gone; one more read before calling it a
                # bare exit avoids blaming a plain exit on what was actually
                # a crash.
                time.sleep(0.5)
                found = news()
                if found:
                    return found
                return ("crashed", cut_off) if cut_off else ("exited", str(game.process.poll()))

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

    def _confirm_world_state(
        self, profile_id: str, directory: Path, saves: Optional[Path] = None
    ) -> bool:
        """Warn once about what this version will do to the shared worlds.

        Sharing saves across versions means a launch reaches worlds a
        different version made, and
        the two directions go wrong in opposite ways: an older world opened
        in a newer game is upgraded for good, and a newer world is silently
        left out of an older game's list -- which looks exactly like a
        deleted world. Remember consent only for the same set of worlds.
        Recheck backups on every launch even when the prompt is suppressed.
        """
        if saves is None:
            saves = installer.shared_data_directory(directory) / "saves"
        backups.world_names(directory, saves)  # Reject linked world folders before inspecting NBT.
        try:
            base = installer.base_game_version(profile_id, directory)
            upgrading = worlds.worlds_needing_upgrade(saves, base, directory)
        except Exception:  # noqa: BLE001 -- a warning must never stop a launch
            LOG.exception("World check failed for %s", profile_id)
            return True
        try:
            hidden = worlds.worlds_too_new(saves, base, directory)
        except Exception:  # noqa: BLE001 -- the backup of the others still has to be made
            LOG.exception("Looking for newer worlds failed for %s", profile_id)
            hidden = []

        # Hidden worlds first: that is the one that gets mistaken for data
        # loss, and the one where cancelling and picking a newer version is
        # the fix.
        key = (str(saves), profile_id, tuple((world.folder, world.data_version)
                                            for world in hidden + upgrading))
        if hidden and key not in self._world_warned:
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

        if upgrading and key not in self._world_warned:
            proceed = self._confirm(
                "World format will be upgraded",
                f"{len(upgrading)} world(s) were made in an older version than {base}:\n\n"
                f"{self._world_listing(upgrading)}\n\n"
                "Opening one in this version upgrades its format permanently. It will "
                "not open in the older version afterwards.\n\n"
                "MaestroLauncher will save and verify a local ZIP in maestro-backups "
                "before starting Minecraft. Back up and continue?",
            )
            if not proceed:
                return False

        if upgrading:
            backups.save(directory, saves, [world.folder for world in upgrading],
                         automatic=True, on_progress=self._reporter())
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
        if installer.sodium_jars(instance / "mods") or badmod.active(instance):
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
                    self._restoring = False
                    # Inside the lock, so a restore for the old folder that
                    # finishes now cannot slip its sign-in in after this.
                    self._set_account(None)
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
        # Packs bring their own mods: nothing of ours was skipped in them.
        no_offer = not version or variant == "vanilla" or _private_variant(variant)
        self._selected_version = None if no_offer else version
        self._selected_variant = variant
        if no_offer:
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
        result = self._spawn("maestro-skipped-check", self._check_skipped_worker, version, directory, variant)
        if not result["ok"]:
            self._skipped_checked.discard(key)
        return result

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

        if not available or self._busy or self._instance_running(instance):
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

        try:
            if (self._directory != directory or self._selected_version != version
                    or self._selected_variant != variant):
                self._notice("The selected instance changed. Select it again to check for mods.")
                return
            self._require_idle(instance)
            self._status(f"Installing {len(available)} newly available mod(s)...")
            projects = [item.project_id for item in available]
            entries = mods.install_skipped(
                instance, game_version, projects, on_progress=self._reporter()
            )
        except (ModError, InstallError) as exc:
            self._failed(f"Could not install the newly available mods: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Installing skipped mods for %s failed unexpectedly", version)
            self._failed(f"Could not install the newly available mods: {exc}")
            return
        finally:
            self._release()

        installed = [entry for entry in entries if entry.installed]
        failed = [entry for entry in entries if not entry.installed]
        parts = [f"{len(installed)} newly available mod(s) installed"]
        if failed:
            parts.append(
                "still skipped: "
                + "; ".join(f"{entry.title} ({entry.error})" for entry in failed)
            )
            self._notice(". ".join(parts) + ".")
            return
        self._result(". ".join(parts) + ".")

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
        if not version and not _is_pack(variant):
            return {"ok": False, "error": "no version selected"}
        if not _known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Wait for the current job to finish, then open the folder."}
        try:
            mods_path = self._content_instance(version, variant, self._directory, browse=True) / "mods"
            if not mods_path.is_dir():
                mods_path.mkdir(parents=True, exist_ok=True)
        except (InstallError, LaunchError, instances.InstanceError) as exc:
            return {"ok": False, "error": str(exc)}
        except OSError as exc:
            return {"ok": False, "error": f"Could not prepare the mods folder. Check the game folder and try again. {exc}"}
        finally:
            self._release()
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

    def search_content(
        self, query: str, project_type: str, version: str, sort: str = "relevance", category: str = "", offset: int = 0,
        variant: str = "fabric",
    ) -> dict:
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job(
            "maestro-content-search", self._search_content_worker, str(query), project_type, version,
            sort, category, offset if isinstance(offset, int) else 0, variant,
        )

    def _search_content_worker(
        self, query: str, project_type: str, version: str, sort: str = "relevance", category: str = "", offset: int = 0,
        variant: str = "fabric",
    ) -> None:
        self._status(f'Searching Modrinth for "{query}" ({project_type}, {version})...' if query.strip()
                     else f"Asking Modrinth ({project_type}, {version})...")
        try:
            page = browse.search(query, project_type, version, self._loader_for(version, variant), sort, category, offset)
        except Exception as exc:  # noqa: BLE001 -- ModError, or anything that would keep the lock
            if not isinstance(exc, ModError):
                LOG.exception("Searching Modrinth failed unexpectedly")
            self._push("content", "onError", str(exc))
            self._failed(f"Search failed: {exc}")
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
            for r in page.results
        ]
        self._push("content", "onResults", {"results": payload, "offset": offset, "total": page.total})
        self._result(f"{page.total:,} result(s)" + (f" for “{query}”." if query.strip() else "."))

    def install_content(
        self, project: str, project_type: str, version: str, variant: str = "fabric",
        accepted: Optional[list] = None,
    ) -> dict:
        """Install one project. When it needs other mods too, the page is told which
        (content.onInstallNeeds) and calls again with them in ``accepted``."""
        if not version:
            return {"ok": False, "error": "no version selected"}
        if not _known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job(
            "maestro-content-install", self._install_content_worker, project, project_type, version, variant,
            [item for item in accepted if isinstance(item, str)] if isinstance(accepted, list) else [],
        )

    def _loader_for(self, version: str, variant: str) -> str:
        """Which loader's mods belong in a selection."""
        if not _private_variant(variant):
            return MOD_LOADER
        loader = self._target_details(version, variant, self._directory)[1]
        return loader if loader in loaders.NAMES else MOD_LOADER

    def _content_instance(
        self, version: str, variant: str, directory: Path, *, browse: bool = False, packs: bool = False,
    ) -> Path:
        """Check the target before even migrating or creating a marker."""
        _, _, instance = self._repair_target(version, variant, directory)
        if browse and (instance / "mods").is_dir() and self._instance_running(instance):
            return instance
        self._require_idle(instance)
        if not _private_variant(variant):
            if packs and self._shared_data_running(directory):
                raise InstallError("Close Minecraft first. Built-in versions share resource packs and shaders.")
            self._migrate_for(version, directory)
        if variant == "optimized":
            installer.mark_optimized_instance(instance, version, "install")
        return instance

    def _install_content_worker(
        self, project: str, project_type: str, version: str, variant: str = "fabric", accepted: Sequence[str] = (),
    ) -> None:
        directory = self._directory
        try:
            instance = self._content_instance(
                version, variant, directory, packs=project_type in ("resourcepack", "shader")
            )
        except Exception as exc:  # noqa: BLE001 -- InstallError, or anything that would keep the lock
            LOG.exception("Preparing %s/%s for a content install failed", version, variant)
            self._push("content", "onInstallError", {"project": project, "error": str(exc)})
            self._failed(f"Install failed: {exc}")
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
            loader = self._loader_for(version, variant)
            plan = dependencies.plan_install(
                project, version, instance, loader=loader, project_type=project_type,
            )
            along = [*plan.extra_projects, *plan.enable]
            if set(along) - set(accepted):
                self._push("content", "onInstallNeeds", {
                    "project": project, "accept": along, "needs": [need.title for need in plan.needs],
                    "enable": [name.removesuffix(".jar.disabled") for name in plan.enable],
                })
                self._status("")
                return
            path = dependencies.install(plan, instance, version, on_progress=on_progress, loader=loader)
        except Exception as exc:  # noqa: BLE001 -- ModError, or anything that would keep the lock
            if not isinstance(exc, ModError):
                LOG.exception("Installing %s failed unexpectedly", project)
            self._push("content", "onInstallError", {"project": project, "error": str(exc)})
            self._failed(f"Install failed: {exc}")
            return
        self._push(
            "content",
            "onInstallComplete",
            {"project": project, "path": str(path), "folder": path.parent.name},
        )
        extra = len(along)
        self._result(f"{path.name} installed into {path.parent.name}/"
                     + (f" with {extra} mod{'s' if extra > 1 else ''} it needs." if extra else "."))

    def pick_content_files(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=True,
                file_types=(LANGUAGE.text("Mods and packs (*.jar;*.zip)"), LANGUAGE.text("All files (*.*)")),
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
        if not isinstance(paths, list) or not paths:
            return {"ok": False, "error": "no files given"}
        if not _known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job(
            "maestro-content-import", self._import_content_worker, list(paths), version, variant
        )

    def _import_content_worker(self, paths: list, version: str, variant: str = "fabric") -> None:
        directory = self._directory
        try:
            instance = self._content_instance(
                version, variant, directory, packs=any(str(p).lower().endswith(".zip") for p in paths)
            )
        except Exception as exc:  # noqa: BLE001 -- InstallError, or anything that would keep the lock
            LOG.exception("Preparing %s/%s for an import failed", version, variant)
            self._failed(f"Import failed: {exc}")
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

    # -- repair ---------------------------------------------------------------

    def _target_details(
        self, version: str, variant: str, directory: Path,
    ) -> tuple[str, str, Path, Optional[str], Optional[str]]:
        """Profile, variant, instance and any known release and loader pin.

        A private instance can outlive a removed Fabric profile. Its marker
        still knows the base version and loader required to restore it.
        """
        if instances.is_named(variant):
            item = instances.get(directory, variant)
            if item.version != version:
                raise LaunchError("This instance changed. Select it again beside Play.")
            return (item.profile_id(directory) or item.version, item.loader, item.directory,
                    item.version, item.pinned)
        if _is_pack(variant):
            pack = self._find_pack(variant, directory)
            return (
                pack.version_id_to_launch,
                pack.loader,
                pack.directory,
                pack.minecraft_version,
                pack.loader_version,
            )
        return version, variant, installer.variant_instance(version, variant, directory), None, None

    def _repair_target(self, version: str, variant: str, directory: Path) -> tuple[str, str, Path]:
        """(version id, plain variant, instance folder) for a selection."""
        return self._target_details(version, variant, directory)[:3]

    def repair_game(self, version: str, variant: str) -> dict:
        """Re-check and re-download one version + variant's game files, Java
        and mods. Worlds, settings and screenshots are never touched."""
        if not _known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not version and not _is_pack(variant):
            return {"ok": False, "error": "Pick a version first, then click Repair again."}
        if not self._claim():
            return {
                "ok": False,
                "error": "Something else is still running. Wait for it to finish, then click Repair again.",
            }
        directory = self._directory
        try:
            version_id, plain_variant, instance, base, pinned = self._target_details(version, variant, directory)
            if self._instance_running(instance):
                raise LaunchError("Close Minecraft first, then click Repair again.")
            if badmod.active(instance):
                raise LaunchError(badmod.BUSY)
        except LaunchError as exc:
            self._release()
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- e.g. a folder that cannot be read
            self._release()
            LOG.exception("Could not work out what to repair for %s/%s", version, variant)
            return {"ok": False, "error": f"Could not find that version's files: {exc}"}
        cancel = threading.Event()
        self._repair_cancel = cancel
        self._push("repair", "onStarted", {"version": version, "variant": variant})
        return self._start_job(
            "maestro-repair", self._repair_worker, version_id, plain_variant, instance, directory,
            cancel, None if _private_variant(variant) else version, base, pinned, finish=self._finish_repair,
        )

    def _finish_repair(self) -> None:
        self._repair_cancel = None
        self._push("repair", "onFinished", {})

    def cancel_repair(self) -> dict:
        cancel = self._repair_cancel
        if cancel is None:
            return {"ok": False, "error": "No repair is running."}
        cancel.set()
        self._status("Cancelling the repair after the current file...")
        return {"ok": True}

    def _repair_worker(
        self,
        version_id: str,
        variant: str,
        instance: Path,
        directory: Path,
        cancel: threading.Event,
        migrate_version: Optional[str],
        base: Optional[str] = None,
        pinned: Optional[str] = None,
    ) -> None:
        self._status(f"Checking the files of {version_id}...")
        try:
            if migrate_version and not cancel.is_set():
                line = self._run_migration(directory, migrate_version)
                if line:
                    self._notice(line)
            summary = repair.repair_instance(
                directory,
                version_id,
                variant,
                instance,
                on_progress=self._reporter(),
                cancel_event=cancel,
                **({"base_version": base, "loader_version": pinned} if base else {}),
            )
        except repair.RepairCancelled:
            self._result("Repair cancelled. Anything already fixed stays fixed.")
        except repair.RepairError as exc:
            self._failed(str(exc))
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Repairing %s failed unexpectedly", version_id)
            self._failed(
                f"The repair stopped unexpectedly ({exc}). Click Repair again; if it keeps "
                "happening, click Copy logs for help in Settings and send the file to whoever helps you."
            )
        else:
            sections = []
            if summary.mods_repaired:
                sections.append({"heading": "Mods downloaded again", "items": list(summary.mods_repaired)})
            if summary.mods_unrepairable:
                sections.append(
                    {"heading": "Damaged mods that need you", "items": list(summary.mods_unrepairable)}
                )
            if summary.notes:
                sections.append({"heading": "Notes", "items": list(summary.notes)})
            self._show_report("Repair finished", summary.text, sections)
            if summary.ready:
                self._result(summary.text)
            else:
                self._notice(summary.text)

    # -- copy logs for help ---------------------------------------------------

    def _known_tokens(self, directory: Path) -> list[str]:
        """Every login secret this launcher knows of, for the bundle's redaction."""
        with self._folder_lock:
            found = list(self._session_tokens)
            account = self._account
        if account is not None:
            found += [account.access_token, account.refresh_token]
        try:
            for entry in accounts.list_accounts(directory):
                try:
                    found.append(accounts.load_token(directory, entry.uuid))
                except AuthError:
                    continue
        except AuthError:
            LOG.warning("Could not read the saved accounts for redaction; the patterns still apply.")
        return [token for token in dict.fromkeys(found) if token and token != OFFLINE_ACCESS_TOKEN]

    def copy_logs(
        self,
        version: Optional[str] = None,
        variant: Optional[str] = None,
        memory_mb: Optional[int] = None,
    ) -> dict:
        """Save a redacted support bundle and put the file on the clipboard.

        With no version, describes the last launch (the crash card's case);
        Settings and About pass the current selection. Not a job: it must work
        while the game runs, and right after it crashed.
        """
        context: dict
        if version or _is_pack(variant):
            if not _known_variant(variant):
                return {"ok": False, "error": f"unknown variant: {variant}"}
            context = {"selection": (version or "", variant)}
        elif self._last_launch is not None:
            context = dict(self._last_launch)
        else:
            return {"ok": False, "error": "Pick a version first, then click Copy logs again."}
        try:
            memory = int(memory_mb) if memory_mb else int(context.get("memoryMb") or launch.DEFAULT_MEMORY_MB)
        except (TypeError, ValueError):
            memory = launch.DEFAULT_MEMORY_MB
        with self._busy_lock:
            if self._copying:
                return {"ok": False, "error": "Still saving the last one -- give it a moment."}
            self._copying = True
            context.setdefault("directory", self._directory)
        result = self._spawn("maestro-logs", self._copy_logs_worker, context, memory)
        if not result["ok"]:
            self._copying = False
        return result

    def _copy_logs_worker(self, context: dict, memory_mb: int) -> None:
        try:
            self._save_and_copy_logs(context, memory_mb)
        except Exception:
            LOG.exception("Finishing the support bundle failed")
            message = "Could not finish copying logs. Click Copy logs to try again."
            self._push("support", "onFailed", {"message": message})
            self._failed(message)
        finally:
            with self._busy_lock:
                self._copying = False

    def _save_and_copy_logs(self, context: dict, memory_mb: int) -> None:
        directory = context["directory"]
        try:
            self._push("support", "onSaving", {})
            if "selection" in context:
                version, variant = context["selection"]
                if _private_variant(variant):
                    version_id, plain_variant, instance = self._repair_target(version, variant, directory)
                else:
                    plain_variant = variant
                    version_id = preflight.find_profile_id(version, variant, directory) or version
                    instance = installer.variant_instance(version, variant, directory)
                prefs = profiles.settings(data_dir(), directory, version, variant)
                memory_mb = prefs["memoryMb"] or memory_mb
                context["java"] = prefs["java"]
            else:
                version_id = context["version"]
                plain_variant = context["variant"]
                instance = Path(context["gameDirectory"])
            try:
                java_path = context.get("java") or installer.find_java_executable(directory, version_id)
            except Exception:  # noqa: BLE001 -- the bundle says "not found" instead
                LOG.exception("Looking for Java for the support bundle failed")
                java_path = None
            path = logbundle.write_bundle(
                support_dir(),
                directory,
                instance,
                version_id,
                plain_variant,
                memory_mb,
                data_dir() / "launcher.log",
                java_path,
                account_tokens=self._known_tokens(directory),
            )
        except logbundle.LogBundleError as exc:
            self._push("support", "onFailed", {"message": str(exc)})
            self._failed(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Writing the support bundle failed")
            message = f"Could not save the support file ({exc}). Try again in a moment."
            self._push("support", "onFailed", {"message": message})
            self._failed(message)
            return
        self._last_bundle = path
        tail = "Login tokens were removed automatically."
        if copy_file_to_clipboard(path):
            copied = "file"
            message = f"Saved and copied -- paste it into Discord. {tail}"
        elif copy_text_to_clipboard(str(path)):
            copied = "path"
            message = (
                "Saved, but Windows would not take the file itself, so its location was "
                "copied instead. Click Open folder and drag the file into Discord. " + tail
            )
        else:
            copied = None
            message = (
                f"Saved as {path.name}, but nothing could be copied to the clipboard. "
                "Click Open folder and drag the file into Discord. " + tail
            )
        LOG.info("Support bundle saved to %s (clipboard: %s)", path, copied)
        self._push("support", "onSaved", {"message": message, "copied": copied, "fileName": path.name})

    def open_support_folder(self) -> dict:
        """Show the last support bundle in Explorer, selected."""
        path = self._last_bundle
        if path is None or not path.is_file():
            return {"ok": False, "error": "The support file is not there any more. Click Copy logs again."}
        try:
            _reveal_in_explorer(path)
        except OSError as exc:
            return {"ok": False, "error": f"Could not open Explorer ({exc}). The file is {path}"}
        return {"ok": True}

    # -- skins ----------------------------------------------------------------

    def _renew_for(self, uuid: str, generation: int) -> Account:
        """A fresh login for ``uuid``, kept as the live session if it still is."""
        client_id = _client_id()
        if client_id is None:
            raise AuthError("There is no Azure client ID to renew the login with. See PLAN.md M0.")
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                raise AuthError("The account changed. Reopen Skin and try again.")
            directory = self._directory
        fresh = accounts.ensure_fresh(client_id, directory, uuid)
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                raise AuthError("The account changed. Reopen Skin and try again.")
            self._set_account(fresh)
        return fresh

    def _skin_current(self, uuid: str, generation: int) -> bool:
        return (generation == self._folder_generation and self._account is not None
                and self._account.uuid == uuid)

    def _live_token(self, uuid: str, generation: int) -> str:
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                raise AuthError("The account changed. Reopen Skin and try again.")
            account = self._account
            obtained = self._account_obtained
        if (
            account is not None
            and account.uuid == uuid
            and account.access_token
            and account.access_token != OFFLINE_ACCESS_TOKEN
        ):
            if obtained is None or time.monotonic() - obtained <= ACCESS_TOKEN_MAX_AGE_S:
                return account.access_token
        return self._renew_for(uuid, generation).access_token

    def get_skin(self) -> dict:
        """Load the active account's skin and cape for the Skin panel."""
        with self._folder_lock:
            account = self._account
            generation = self._folder_generation
            self._skin_turn += 1
            turn = self._skin_turn
        if account is None:
            return {"ok": False, "error": "Sign in first to see your skin."}
        return self._spawn("maestro-skin", self._skin_worker, account.uuid, account.username, generation, turn)

    def _skin_worker(self, uuid: str, username: str, generation: int, turn: int) -> None:
        capes: tuple[skins.Cape, ...] = ()
        try:
            event = "onProfile"
            payload, capes = self._load_skin(uuid, username, generation)
        except Exception:
            LOG.exception("Loading the skin failed unexpectedly")
            event = "onError"
            payload = "Could not load your skin. Close the panel and try again."
        with self._folder_lock:
            if self._skin_current(uuid, generation) and turn == self._skin_turn:
                if event == "onProfile":
                    picture = payload["skin"] and base64.b64decode(payload["skin"].partition(",")[2])
                    self._worn = (uuid, picture, payload["variant"])
                self._push("skins", event, payload)
                self._push_accounts(self._directory)
        self._send_capes(uuid, generation, turn, capes)

    def _load_skin(self, uuid: str, username: str, generation: int) -> tuple[dict, tuple[skins.Cape, ...]]:
        """What the panel shows, and the capes the account owns (none when Minecraft could not be asked)."""
        cache = skins_cache_dir()

        def cached(note: str, offline: bool = True) -> tuple[dict, tuple[skins.Cape, ...]]:
            png = skins.load_cached_skin(cache, uuid)
            cape = skins.load_cached_skin(cache / "capes", uuid)
            if png is None:
                note += " There is no copy of your skin saved on this PC yet."
            return {
                "uuid": uuid,
                "username": username,
                "variant": None,
                "skin": _png_data_url(png),
                "cape": _png_data_url(cape),
                "offline": offline,
                "note": note,
            }, ()

        offline_note = "You're offline, so this is the copy saved on this PC."
        try:
            token = self._live_token(uuid, generation)
            try:
                profile = skins.get_profile(token)
            except skins.SkinAuthExpired:
                profile = skins.get_profile(self._renew_for(uuid, generation).access_token)
            if not skins.same_player(profile.uuid, uuid):
                raise AuthError("This is a different Minecraft account. Sign in to the selected account and try again.")
        except AccountNeedsSignIn as exc:
            return cached(f"{exc} Click your name at the top right to sign in again.", offline=False)
        except skins.SkinOffline:
            return cached(offline_note)
        except AuthError as exc:
            if _is_network_failure(exc):
                return cached(offline_note)
            return cached(str(exc), offline=False)

        skin_png: Optional[bytes] = None
        note: Optional[str] = None
        if profile.active_skin_url:
            try:
                skin_png = skins.fetch_skin_png(profile.active_skin_url, cache, uuid)
            except skins.SkinError as exc:
                note = f"Could not download your skin image: {exc}"
        else:
            note = "You are using Minecraft's default skin."
        cape_png: Optional[bytes] = None
        if profile.active_cape_url:
            try:
                cape_png = skins.fetch_skin_png(profile.active_cape_url, cache / "capes", uuid)
            except skins.SkinError:
                LOG.warning("Could not download the cape for %s", profile.name)
        else:
            skins.forget_cached_skin(cache / "capes", uuid)  # Or it would come back when offline.
        return {
            "uuid": uuid,
            "username": profile.name or username,
            "variant": (profile.active_variant or "CLASSIC").lower(),
            "skin": _png_data_url(skin_png),
            "cape": _png_data_url(cape_png),
            "offline": False,
            "note": note,
        }, profile.capes

    def pick_skin_file(self) -> dict:
        """Choose a skin PNG, check it, and hand back a preview. Nothing is
        uploaded until Upload; the picked bytes stay here, not in the page."""
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        with self._folder_lock:
            if self._account is None:
                return {"ok": False, "error": "Sign in first, then choose your skin."}
            uuid, generation = self._account.uuid, self._folder_generation
        refusal, name, data = self._pick_skin()
        if refusal:
            return refusal
        width, height = skins.validate_skin_png(data)
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                return {"ok": False, "error": "The account changed. Choose your skin again."}
            self._pending_skin, self._pending_skin_name = data, skinlibrary.name_from_file(name)
        return {"ok": True, "name": name, "width": width, "height": height, "dataUrl": _png_data_url(data)}

    def upload_skin(self, variant: str) -> dict:
        """Upload the picked skin to the active account as Classic or Slim."""
        if variant not in skins.VARIANTS:
            return {"ok": False, "error": 'Pick a model first: "Classic" or "Slim".'}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running. Wait for it, then click Upload again."}
        with self._folder_lock:
            png, name = self._pending_skin, self._pending_skin_name
            account, generation = self._account, self._folder_generation
        if account is None or png is None or self._restoring:
            self._release()
            return {"ok": False, "error": "Check the active account and choose a skin file first."}
        return self._start_job(
            "maestro-skin-upload", self._upload_skin_worker, account.uuid, generation, png, variant, "", name
        )

    def _upload_skin_worker(self, uuid: str, generation: int, png: bytes, variant: str, saved_id: str, name: str) -> None:
        """Put a skin on the account ``uuid`` and on no other. ``saved_id`` is set when it is a saved skin."""
        self._status("Uploading your skin to Minecraft...")
        try:
            profile = skins.upload_skin_with_refresh(
                lambda: self._live_token(uuid, generation),
                lambda: self._renew_for(uuid, generation).access_token,
                png,
                variant,
            )
        except Exception as exc:  # noqa: BLE001 -- sorted into plain words below
            message = self._skin_error(exc)
            self._push("skins", "onUploadFailed", message)
            self._failed(message)
            return
        with self._folder_lock:
            if self._pending_skin is png:
                self._pending_skin = None
        warning = self._keep_uploaded(uuid, generation, png, variant, saved_id, name, profile)
        self._result("Skin changed. It can take a minute to show up in game and for other players.")
        if warning:
            self._notice(warning)
        self._push("skins", "onUploaded", {"uuid": uuid})
        refreshed = self.get_skin()
        if not refreshed["ok"]:
            self._push("skins", "onError", refreshed["error"])

    @staticmethod
    def _skin_error(exc: BaseException) -> str:
        if isinstance(exc, skins.SkinRateLimited):
            return "Minecraft says too many skin changes. Wait a minute, then try again."
        if isinstance(exc, skins.InvalidSkin):
            return f"{exc} Choose another skin."
        if isinstance(exc, skins.SkinOffline) or (isinstance(exc, AuthError) and _is_network_failure(exc)):
            return "You're offline, so the skin could not be uploaded. Connect to the internet, then try again."
        if isinstance(exc, AccountNeedsSignIn):
            return f"{exc} Click your name at the top right to sign in again, then change your skin."
        if isinstance(exc, AuthError):
            return f"The skin could not be uploaded: {exc}"
        LOG.error("Uploading the skin failed unexpectedly: %r", exc)
        return f"The skin could not be uploaded ({exc}). Try again in a moment."

    # -- about ----------------------------------------------------------------

    def get_about_info(self) -> dict:
        return {"ok": True, "appName": WINDOW_TITLE, "version": APP_VERSION}

    # -- update check ----------------------------------------------------------
    #
    # Startup and manual checks share one request. The page can distinguish
    # a failed check from an up-to-date build without interrupting startup.

    def check_for_update(self) -> dict:
        """Check release notes and update availability outside the job queue."""
        with self._busy_lock:
            if self._checking_update:
                return {"ok": True}
            self._checking_update = True
        result = self._spawn("maestro-update-check", self._check_for_update_worker)
        if not result["ok"]:
            with self._busy_lock:
                self._checking_update = False
        return result

    def _check_for_update_worker(self) -> None:
        report = {"ok": False}
        try:
            release = update.latest_release()
            if release:
                info = release.available
                report = {"ok": True, "version": release.version, "published": release.published,
                          "notes": list(release.notes), "available": info is not None}
                self._update_info = info  # None too: one that was withdrawn must not be installed.
                if info:
                    self._push("update", "onAvailable", {
                        "version": info.latest_version, "url": info.url, "installable": info.installable,
                    })
        except Exception:
            LOG.warning("Release check could not complete.", exc_info=True)
        finally:
            with self._busy_lock:
                self._checking_update = False
            self._push("update", "onChecked", report)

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

    def open_discord(self) -> dict:
        """MaestroLauncher's Discord server, in the browser."""
        return self._open_page(DISCORD_URL)

    def open_minecraft_news(self) -> dict:
        """Minecraft's own news and updates, in the browser."""
        return self._open_page(MINECRAFT_NEWS_URL)

    def open_bug_report(self) -> dict:
        """The developer's Discord profile, to send a message to."""
        return self._open_page(BUG_REPORT_URL)

    @staticmethod
    def _open_page(url: str) -> dict:
        if not webbrowser.open(url):
            return {"ok": False, "error": "Your browser did not open. Try again."}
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
        confirmed = self._confirm(
            "Update MaestroLauncher",
            f"Install MaestroLauncher {info.latest_version}? You have {info.current_version}.\n\n"
            f"The installer{size} will be downloaded from GitHub and checked against its "
            "published SHA-256 before it runs. MaestroLauncher will close while it "
            "installs and reopen when it's done. A running game is not affected.",
            needed=True,
        )
        if not confirmed:
            return {"ok": False, "cancelled": True}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job("maestro-update-install", self._install_update_worker, info)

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
        self._quit()

    def _update_failed(self, message: str, release_url: str) -> None:
        self._failed(message)
        self._push("update", "onFailed", {"message": message, "url": release_url})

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
            f"&& window.__maestro.{channel}.{event}({json.dumps(LANGUAGE.payload(payload))})"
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


def _use_language() -> None:
    """The saved language, or the one of Windows. The sign-in page in the browser follows."""
    LANGUAGE.use(_read_settings().get(language.SETTING) or language.of_windows())
    auth.translate = LANGUAGE.text


def create_window(instance: Optional[str] = None) -> "webview.Window":
    """Build the launcher window without starting the event loop.

    Separate from :func:`main` so the window can be created and inspected
    without blocking on ``webview.start()``.
    """
    if not INDEX.is_file():
        raise FileNotFoundError(f"Frontend missing: {INDEX}")

    settings = _read_settings()
    _use_language()
    api = Api()
    window = webview.create_window(
        WINDOW_TITLE,
        f"{INDEX}#{LANGUAGE.code}",  # i18n.js needs it before there is an api to ask.
        **placement.fit(settings.get("window"), *placement.screens()),
        resizable=True,
        background_color=BACKGROUND,
        js_api=LANGUAGE.spoken(api),
    )
    api.bind(window)
    api._launch_request = instance
    api._tray = tray.Tray(window, lambda: _bring_forward(window), api._quit, api._tray_status, LANGUAGE.text)
    singleton.listen(data_dir(), api._second_start)
    window.events.closing += api._closing
    window.events.closed += api._friends_close
    window.events.closed += api._tray.close
    window.events.closed += api._options_stop
    window.events.shown += api._options_start  # The icon beside the clock needs the real window.
    placement.keep_frame(window, BACKGROUND)
    placement.keep_page_whole(window)
    placement.remember(window, lambda place: _write_setting("window", place))
    _register_content_dropzone(window, api)
    return window


def _bring_forward(window: "webview.Window") -> None:
    """Show the window, wherever it is, in front of the others."""
    window.show()
    try:
        user32, handle = ctypes.windll.user32, ctypes.c_void_p(window.native.Handle.ToInt64())
        if user32.IsIconic(handle):
            user32.ShowWindow(handle, 9)  # SW_RESTORE, which keeps a maximized window maximized.
        user32.SetForegroundWindow(handle)
    except (AttributeError, OSError):
        pass  # Windows flashes it in the taskbar instead.


def main(instance: Optional[str] = None) -> int:
    """Open the launcher. ``instance`` is what a desktop shortcut asked to play."""
    _use_language()
    if not singleton.acquire():
        if singleton.hand_over(data_dir(), instance):
            return 0
        LOG.warning("Refusing to start: another MaestroLauncher instance is already running.")
        ctypes.windll.user32.MessageBoxW(
            None,
            LANGUAGE.text("MaestroLauncher is already running."),
            WINDOW_TITLE,
            0x40,  # MB_ICONINFORMATION
        )
        return 0
    create_window(instance)
    _never_cache_page_files()
    webview.start(**start_options())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
