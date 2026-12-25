"""MaestroLauncher's web frontend, hosted in a native window.

The window, the launcher's own settings, the background picture, and the
bookkeeping every long job shares. What the page can ask for is spread over the
``api_*.py`` files by topic, and ``Api`` puts them together. Those files reach
the helpers here through ``self._x_app()``, never by importing them: this module
imports theirs, it is ``__main__`` when run directly, and the tests replace
helpers here.

Content's drag-and-drop needs a real filesystem path, not just bytes, since a
dropped mod jar or resource pack can be far larger than the background image
the earlier bytes-over-the-bridge approach was built for. WebView2 only hands
out a real path through pywebview's ``window.dom`` event API rather than the
plain js_api bridge, so that one interaction is wired differently from
everything else here -- see ``_register_content_dropzone``.

    python gui_web/app.py
"""

from __future__ import annotations

import base64
import binascii
import ctypes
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

import webview
from PIL import Image, UnidentifiedImageError
from webview.http import BottleServer

from core import __version__ as APP_VERSION
from core import (
    auth,
    disk,
    instances,
    installer,
    launch,
    loaders,
    net,
    profiles,
    singleton,
    update,
)
from core.auth import Account
from core.installer import InstallError, Progress
from gui_web import dialogs, language, placement, tray
from gui_web.api_accounts import AccountsApi
from gui_web.api_autobackup import AutoBackupApi
from gui_web.api_bundles import BundlesApi
from gui_web.api_content import ContentApi
from gui_web.api_extra import ExtraApi
from gui_web.api_friends import FriendsApi
from gui_web.api_gamelog import GameLogApi
from gui_web.api_instances import InstanceApi
from gui_web.api_mods import ModsApi
from gui_web.api_options import OptionsApi
from gui_web.api_play import PlayApi
from gui_web.api_screenshots import ScreenshotsApi
from gui_web.api_skins import SkinsApi
from gui_web.api_storage import StorageApi
from gui_web.api_support import SupportApi
from gui_web.api_transfer import TransferApi
from gui_web.api_update import UpdateApi
from gui_web.api_versions import VersionsApi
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


class Api(
    PlayApi, AutoBackupApi, GameLogApi, VersionsApi, AccountsApi, ContentApi, SupportApi, UpdateApi, ModsApi, BundlesApi, ExtraApi, InstanceApi,
    TransferApi, WorldsApi, StorageApi, ScreenshotsApi, SkinsApi, OptionsApi, FriendsApi,
):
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
        self._backup_idle = threading.Event()  # See AutoBackupApi.
        self._backup_idle.set()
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
                self._backup_idle.wait(60)  # An automatic backup lets go of the worlds within a file or two.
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

    # -- about ----------------------------------------------------------------

    def get_about_info(self) -> dict:
        return {"ok": True, "appName": WINDOW_TITLE, "version": APP_VERSION}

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
