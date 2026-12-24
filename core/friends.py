"""Friends and presence: who is online, what they are playing, how to join them.

Talks to a small service (``backend/worker.js``) that knows nothing about
Microsoft or Minecraft logins. Each Minecraft account gets its own random secret,
made here and kept with DPAPI in ``<data>/friends.json``; the service stores only
a hash of it. No Microsoft, Xbox or Minecraft token, and no player UUID, is ever
sent.

Everything the service returns is treated as untrusted: names, versions and
above all server addresses are checked here before anything else sees them.

:class:`FriendsService` runs the whole thing on one background thread. Nothing
that changes accounts, starts the launcher or launches the game ever waits for it.
"""

from __future__ import annotations

import binascii
import ipaddress
import json
import logging
import random
import re
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlsplit

import requests

from core import __version__, accounts, auth, idle, loaders, modshare
from core.connections import Connection
from core.servers import DEFAULT_PORT, ServerError, format_address, parse_address

LOG = logging.getLogger("maestro")

STORE_FILENAME = "friends.json"
STORE_FORMAT = 1

# How often to check. Quickly while someone is using the launcher, so a request or an
# invite shows up soon; otherwise less often, and less still with nobody at the PC or
# no friend online to see or invite us. Every check counts against the service's daily
# allowance of 100,000: these numbers fit 200 people who leave it open for eight hours.
WATCHING_SECONDS = 10.0
WATCHING_IDLE_SECONDS = 120.0
HEARTBEAT_SECONDS = 60.0
QUIET_FACTOR = 1.6
# The service calls anyone unseen this long offline; a cached list this old is
# no longer believed here either, so neither side can show a ghost.
PRESENCE_TTL_SECONDS = 150.0
AWAY_AFTER_SECONDS = 600.0
TICK_SECONDS = 2.0
CHANGE_GAP_SECONDS = 10.0
MAX_RETRY_SECONDS = 600.0
# Up to this much is added to each wait, so launchers don't all return at once and
# bring the service down again.
RETRY_SPREAD = 0.25
TIMEOUT = (4.0, 8.0)
FAREWELL_TIMEOUT = (1.5, 1.5)
MAX_REPLY_BYTES = 512 * 1024
MAX_LISTED = 200

NICKNAME_LENGTH = 32
ONLINE_GAP_SECONDS = 600.0  # A friend on a bad connection comes online many times.

MODES = ("auto", "online", "away", "hidden")
STATUSES = ("online", "away", "offline")
LOADER_LABELS = {"vanilla": "Vanilla", "optimized": "Optimized", "modpack": "Modpack", **loaders.NAMES}
LOADERS = tuple(LOADER_LABELS)

LAUNCHER = "launcher"
PLAYING = "playing"
SINGLEPLAYER = "singleplayer"
MULTIPLAYER = "multiplayer"
_KINDS = (LAUNCHER, PLAYING, SINGLEPLAYER, MULTIPLAYER)

SECRET_PREFIX = "mfs_"

_ID_RE = re.compile(r"[0-9a-f]{64}")
_CODE_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{10}")
_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,16}")
_UNSEEN_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")  # controls and text-direction marks
_VERSION_RE = re.compile(r"[0-9][A-Za-z0-9_+. \-]{0,30}[A-Za-z0-9]")
_PACK_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")


class FriendsError(RuntimeError):
    """Something about friends went wrong. The message is plain English."""


class FriendsUnavailable(FriendsError):
    """The service could not be reached or is not answering properly."""


class FriendsUnauthorized(FriendsError):
    """The service does not know this identity (never registered, or deleted)."""


# --- checking what comes in and goes out -------------------------------------

_LABEL_RE = re.compile(r"[a-z0-9_](?:[a-z0-9_\-]{0,61}[a-z0-9_])?")
# A real top-level domain. Refusing numeric ones also refuses the shorthand
# spellings of loopback addresses, such as "127.1" and "0x7f.1".
_TLD_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9\-]{1,58}[a-z0-9]")
_LOCAL_SUFFIXES = (
    "local", "localhost", "localdomain", "lan", "internal", "intranet", "home", "corp", "private", "home.arpa",
    "fritz.box",  # What the most common home router in Europe calls everything behind it.
)
_GLOBAL_IPV6 = ipaddress.ip_network("2000::/3")


def public_address(host: object, port: object) -> Optional[tuple[str, int]]:
    """``(host, port)`` when it is safe to share and to join, else None.

    Only ordinary public host names and public IP addresses pass. Loopback,
    private and link-local addresses, home-network names, and anything that could
    be mistaken for a command-line option or markup do not.
    """
    if not isinstance(host, str) or isinstance(port, bool) or not isinstance(port, int):
        return None
    if not 1 <= port <= 65535 or not 1 <= len(host) <= 253:
        return None
    text = host.lower()
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        if "%" in text or not address.is_global or address.is_multicast:
            return None
        if isinstance(address, ipaddress.IPv6Address) and (
            address not in _GLOBAL_IPV6 or address.sixtofour or address.teredo
        ):
            return None
        return str(address), port

    text = text[:-1] if text.endswith(".") else text
    labels = text.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.fullmatch(label) for label in labels):
        return None
    if not _TLD_RE.fullmatch(labels[-1]):
        return None
    if any(text == suffix or text.endswith("." + suffix) for suffix in _LOCAL_SUFFIXES):
        return None
    return text, port


def clean_code(text: object) -> str:
    """A typed friend code as the service stores it. Raises FriendsError."""
    raw = re.sub(r"[\s\-]", "", text).upper() if isinstance(text, str) else ""
    if len(raw) == 12 and raw.startswith("MF"):
        raw = raw[2:]
    # The code alphabet leaves out look-alikes, so these can only be misreadings.
    raw = raw.replace("O", "0").replace("I", "1").replace("L", "1")
    if not _CODE_RE.fullmatch(raw):
        raise FriendsError("That isn't a friend code. It looks like MF-ABCDE-12345.")
    return raw


def format_code(code: object) -> str:
    """``MF-ABCDE-12345`` for display, or "" for anything that is not a code."""
    if not isinstance(code, str) or not _CODE_RE.fullmatch(code):
        return ""
    return f"MF-{code[:5]}-{code[5:]}"


def clean_name(name: object) -> str:
    return name if isinstance(name, str) and _NAME_RE.fullmatch(name) else "Player"


def clean_nickname(text: object) -> str:
    """A name the player made up for a friend: any language, one line, no tricks."""
    if not isinstance(text, str):
        return ""
    return " ".join(_UNSEEN_RE.sub("", text[:500]).split())[:NICKNAME_LENGTH].strip()


def _matching(pattern: re.Pattern, value: object) -> str:
    return value if isinstance(value, str) and pattern.fullmatch(value) else ""


@dataclass(frozen=True)
class Activity:
    """What someone is doing. ``host``/``port`` are set together or not at all."""

    kind: str = LAUNCHER
    version: str = ""
    loader: str = ""
    pack: str = ""  # Modrinth project id of a modpack
    host: Optional[str] = None
    port: Optional[int] = None

    @classmethod
    def from_payload(cls, data: object) -> "Activity":
        """Whatever of ``data`` is valid; every bad field is simply dropped."""
        if not isinstance(data, dict) or data.get("kind") not in _KINDS:
            return cls()
        kind = data["kind"]
        if kind == LAUNCHER:
            return cls()
        loader = data.get("loader") if data.get("loader") in LOADERS else ""
        address = public_address(data.get("host"), data.get("port")) if kind == MULTIPLAYER else None
        return cls(
            kind=kind,
            version=_matching(_VERSION_RE, data.get("version")),
            loader=loader,
            pack=_matching(_PACK_RE, data.get("pack")) if loader == "modpack" else "",
            host=address[0] if address else None,
            port=address[1] if address else None,
        )

    def to_payload(self, share_server: bool) -> dict[str, Any]:
        """What friends may know. Goes back through the same checks as input."""
        checked = Activity.from_payload(self.__dict__)
        if not share_server:
            checked = replace(checked, host=None, port=None)
        return dict(checked.__dict__)

    def describe(self) -> str:
        if self.kind == LAUNCHER:
            return "In launcher"
        game = self.version
        if self.loader and self.loader != "vanilla":
            game = f"{game} ({LOADER_LABELS[self.loader]})".strip()
        if self.kind == SINGLEPLAYER:
            return "Playing single-player" + (f" · {game}" if game else "")
        if self.kind == MULTIPLAYER:
            where = "a server"
            if self.host and self.port:
                where = format_address(self.host, self.port).removesuffix(f":{DEFAULT_PORT}")
            return f"Playing on {where}" + (f" · {game}" if game else "")
        return f"Playing {game}" if game else "Playing Minecraft"


@dataclass(frozen=True)
class Friend:
    id: str
    name: str
    status: str = "offline"
    activity: Activity = field(default_factory=Activity)

    @classmethod
    def from_payload(cls, data: object) -> Optional["Friend"]:
        if not isinstance(data, dict):
            return None
        identifier = _matching(_ID_RE, data.get("id"))
        if not identifier:
            return None
        status = data.get("status") if data.get("status") in STATUSES else "offline"
        activity = Activity() if status == "offline" else Activity.from_payload(data.get("activity"))
        return cls(identifier, clean_name(data.get("name")), status, activity)

    def to_dict(self) -> dict[str, Any]:
        offline = self.status == "offline"
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "activity": "" if offline else self.activity.describe(),
            "kind": "" if offline else self.activity.kind,
            "joinable": not offline and self.activity.host is not None,
        }


def _people(data: object) -> list[Friend]:
    if not isinstance(data, list):
        return []
    return [person for person in map(Friend.from_payload, data[:MAX_LISTED]) if person]


@dataclass(frozen=True)
class Invite:
    """A friend asking this player to join them. ``activity`` always has a server."""

    id: str  # The friend's
    name: str
    sent_at: int  # The service's clock: only tells one invite from the next.
    activity: Activity

    @classmethod
    def from_payload(cls, data: object) -> Optional["Invite"]:
        if not isinstance(data, dict):
            return None
        identifier, sent_at = _matching(_ID_RE, data.get("id")), data.get("at")
        activity = Activity.from_payload(data.get("activity"))
        if not identifier or activity.host is None or type(sent_at) is not int or not 0 < sent_at < 2**53:
            return None
        return cls(identifier, clean_name(data.get("name")), sent_at, activity)

    @property
    def key(self) -> tuple[str, int]:
        return self.id, self.sent_at

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "at": self.sent_at, "activity": self.activity.describe()}


def _invites(data: object) -> list[Invite]:
    if not isinstance(data, list):
        return []
    return [invite for invite in map(Invite.from_payload, data[:MAX_LISTED]) if invite]


def _mod_lists(data: object) -> list[dict[str, Any]]:
    """Who sent a list of mods, and when. The list itself is only fetched when asked for."""
    if not isinstance(data, list):
        return []
    return [
        {"id": row["id"], "name": clean_name(row.get("name")), "at": row["at"]} for row in data[:MAX_LISTED]
        if isinstance(row, dict) and _matching(_ID_RE, row.get("id")) and type(row.get("at")) is int and 0 < row["at"] < 2**53
    ]


def decide_status(mode: str, idle_for: Optional[float]) -> str:
    """The status to publish: "online", "away" or "hidden"."""
    if mode in ("online", "away", "hidden"):
        return mode
    return "away" if idle_for is not None and idle_for >= AWAY_AFTER_SECONDS else "online"


def build_presence(status: str, activity: Activity, share_server: bool) -> dict[str, Any]:
    """The part of a heartbeat friends can see. Appear Offline carries nothing."""
    return {
        "status": status,
        "activity": None if status == "hidden" else activity.to_payload(share_server),
    }


# --- which server the running game is on --------------------------------------

# Whole lines only, from the game's own threads. Chat is logged on the same
# threads but always behind a "[CHAT]" marker, so it can never match.
# Forge and NeoForge write "[24Dec2026 20:41:48.123] [Render thread/INFO] [some.Class/]: ".
_LOG_THREAD = r"\[(?:[^\s\[\]]{5,16} )?\d\d:\d\d:\d\d(?:\.\d+)?\] \[(?:Render thread|Client thread|main|Server Connector #\d+|Server thread)/"
_LOG_SAYS = r"\](?: \[[^\s\[\]]*\])?: "
_LOG_PREFIX = _LOG_THREAD + r"INFO" + _LOG_SAYS
_CONNECTING_RE = re.compile(_LOG_PREFIX + r"Connecting to (\S{1,255}), (\d{1,5})")
_WORLD_OPEN_RE = re.compile(_LOG_PREFIX + r"Starting integrated minecraft server version .*")
_WORLD_CLOSED_RE = re.compile(_LOG_PREFIX + r"Stopping singleplayer server as player logged out")
# Every version logs a server that could not be reached; only 1.20.2 and newer log
# being disconnected by one.
_SERVER_LOST_RE = re.compile(
    _LOG_THREAD + rf"(?:ERROR{_LOG_SAYS}Couldn't connect to server|WARN{_LOG_SAYS}Client disconnected with reason: .*)"
)
_QUITTING_RE = re.compile(_LOG_PREFIX + r"Stopping!")
_LOG_CHUNK = 1024 * 1024
# Minecraft gives up connecting after 30 seconds.
CONNECT_SECONDS = 45.0
_WEB_PORTS = (80, 443)


class LogFollower:
    """Reads a running game's log as it grows and says where the player is.

    The game logs joining a server and opening or closing a world, but not
    *leaving* a server from its menu. ``connections`` fills that gap: it returns
    the game's open connections (see ``core.connections``), and a server whose
    connection closed is over. When it cannot tell, a server stays current until
    the player goes somewhere else or closes the game.
    """

    def __init__(
        self, path: Path | str, join: Optional[tuple[str, int]] = None,
        connections: Callable[[], Optional[frozenset[Connection]]] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = Path(path)
        self._offset = 0
        self._partial = b""
        # The heartbeat and a friend action can both ask at once.
        self._lock = threading.Lock()
        self.kind = MULTIPLAYER if join else PLAYING
        self.server: Optional[tuple[str, int]] = join
        self._connections, self._clock = connections, clock
        self._joined_at: Optional[float] = None  # When a join was last read in the log.
        self._port = 0
        self._open: frozenset[Connection] = frozenset()
        self._ignored: frozenset[Connection] = frozenset()  # Open before that join.
        self._held: frozenset[Connection] = frozenset()  # The server's, as far as known.
        self._online = False

    def poll(self) -> None:
        """Read whatever is new. A missing or locked log changes nothing."""
        with self._lock:
            # Looked at before the log is read, so a join found below is newer.
            now_open = self._connections()
            joined_at = self._joined_at
            self._read()
            if now_open is None:
                return
            if self._joined_at == joined_at:
                self._check_connection(now_open)
            self._open = now_open

    def _check_connection(self, now_open: frozenset[Connection]) -> None:
        self._online = self._online or bool(now_open)
        if self.kind != MULTIPLAYER or self._joined_at is None:
            return
        if self._held and not self._held & now_open:
            self.kind, self.server = PLAYING, None
            return
        new = now_open - self._ignored
        waited = self._clock() - self._joined_at > CONNECT_SECONDS
        if self._held and waited:
            self._held &= now_open
            return
        # A server can really be on another port than the one that was typed.
        exact = frozenset(c for c in new if c[2] == self._port)
        self._held = self._held & exact or exact or frozenset(c for c in new if c[2] not in _WEB_PORTS)
        if waited and self._online and not new:
            self.kind, self.server = PLAYING, None

    def _read(self) -> None:
        try:
            with self._path.open("rb") as handle:
                handle.seek(self._offset)
                while chunk := handle.read(_LOG_CHUNK):
                    self._offset += len(chunk)
                    lines = (self._partial + chunk).split(b"\n")
                    # An endless line is not one of ours; do not hoard it.
                    self._partial = lines.pop()[-_LOG_CHUNK:]
                    for line in lines:
                        self._line(line.decode("utf-8", errors="replace").rstrip("\r"))
        except OSError:
            return

    def _line(self, line: str) -> None:
        connecting = _CONNECTING_RE.fullmatch(line)
        if connecting:
            self.kind = MULTIPLAYER
            self._joined_at, self._port = self._clock(), int(connecting.group(2))
            self._ignored, self._held = self._open, frozenset()
            try:
                self.server = parse_address(connecting.group(1))[0], int(connecting.group(2))
            except ServerError:
                self.server = None
        elif _WORLD_OPEN_RE.fullmatch(line):
            self.kind, self.server = SINGLEPLAYER, None
        elif _WORLD_CLOSED_RE.fullmatch(line) or _QUITTING_RE.fullmatch(line):
            self.kind, self.server = PLAYING, None
        elif self.kind == MULTIPLAYER and _SERVER_LOST_RE.fullmatch(line):
            self.kind, self.server = PLAYING, None


# --- matching a friend's game to an installed one -----------------------------


def match_version(
    activity: Activity, choices: Sequence[dict[str, Any]], selected: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """How to join ``activity`` with what is installed here.

    ``choices`` and ``selected`` are ``{"version", "variant", "label", "loader",
    "pack"}``. Returns ``{"exact": bool, "message": str, "options": [...]}``; each
    option also has ``"installed"``. ``exact`` means the selected version already
    matches and there is nothing to ask.
    """
    theirs = f"{LOADER_LABELS.get(activity.loader, '')} {activity.version}".strip()

    def fits(choice: dict[str, Any]) -> bool:
        if choice["version"] != activity.version or choice["loader"] != activity.loader:
            return False
        return activity.loader != "modpack" or (bool(activity.pack) and choice.get("pack") == activity.pack)

    def option(choice: dict[str, Any], installed: bool = True) -> dict[str, Any]:
        return {
            "version": choice["version"], "variant": choice["variant"],
            "label": choice["label"], "installed": installed,
        }

    current = [option(selected)] if selected else []
    if not activity.version or not activity.loader:
        return {
            "exact": False,
            "message": "The launcher couldn't tell which Minecraft version your friend is using. "
            "You can try the version you have selected.",
            "options": current,
        }
    if selected and fits(selected):
        return {"exact": True, "message": "", "options": current}

    options = [option(choice) for choice in choices if fits(choice)]
    same_version = selected if selected and selected["version"] == activity.version else None
    if options:
        message = f"Your friend is playing {theirs}. You have a matching version installed."
    elif activity.loader == "modpack":
        message = (
            f"Your friend is playing a modpack for Minecraft {activity.version} that you don't have. "
            "Ask which one, then add it with Mods > Import modpack."
        )
        if same_version:
            message += " The version you have selected may not work on this server."
    elif activity.loader in loaders.NAMES and activity.loader != "fabric":
        message = f"Your friend is playing {theirs}. Make a version like it with New instance in Instances."
    else:
        message = f"Your friend is playing {theirs}, which isn't installed yet."
        options = [option(
            {"version": activity.version, "variant": activity.loader, "label": theirs}, installed=False
        )]
    if same_version:
        options.append(option(same_version))
    return {"exact": False, "message": message, "options": options}


# --- the saved identity -------------------------------------------------------

_STORE_LOCK = threading.RLock()


@dataclass(frozen=True)
class Note:
    """What the player keeps about one friend. Stays on this PC: nothing here is ever sent."""

    nickname: str = ""
    favourite: bool = False
    muted: bool = False

    @classmethod
    def from_saved(cls, data: object) -> "Note":
        data = data if isinstance(data, dict) else {}
        return cls(clean_nickname(data.get("nickname")), data.get("favourite") is True, data.get("muted") is True)


def _notes(data: object) -> dict[str, Note]:
    if not isinstance(data, dict):
        return {}
    notes = {key: Note.from_saved(value) for key, value in data.items() if _matching(_ID_RE, key)}
    return {key: note for key, note in notes.items() if note != Note()}


@dataclass(frozen=True)
class Profile:
    """One Minecraft account's friends identity and choices on this PC."""

    enabled: bool = False
    mode: str = "auto"
    share_server: bool = False
    registered: bool = False
    code: str = ""
    secret: str = field(default="", repr=False)
    invite_sound: bool = True
    online_notice: bool = False
    notes: dict[str, Note] = field(default_factory=dict, repr=False)


def store_path(data_directory: Path | str) -> Path:
    return Path(data_directory) / STORE_FILENAME


def _read_store(data_directory: Path | str) -> dict[str, Any]:
    path = store_path(data_directory)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        records = payload["accounts"]
        if not isinstance(records, dict) or not all(isinstance(r, dict) for r in records.values()):
            raise ValueError
        if payload["format"] != STORE_FORMAT:
            raise FriendsError("Your friends settings were saved by a newer MaestroLauncher. Update to use them.")
        return records
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise FriendsError(f"Couldn't read your friends settings ({exc.strerror or type(exc).__name__}).") from exc
    except (ValueError, KeyError, TypeError, RecursionError):
        aside = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S-%f}")
        try:
            path.replace(aside)
        except OSError as exc:
            raise FriendsError("Your friends settings are damaged. Close other programs and try again.") from exc
        return {}


def load_profile(data_directory: Path | str, uuid: str) -> Profile:
    """The saved identity for one Minecraft account, or the defaults (off)."""
    with _STORE_LOCK:
        record = _read_store(data_directory).get(uuid)
    if record is None:
        return Profile()
    secret = ""
    if record.get("secret_protected"):
        try:
            secret = accounts.unprotect_token(record["secret_protected"], str(record.get("protection")))
        except (ValueError, OSError, AttributeError, binascii.Error) as exc:
            raise FriendsError(
                "Your friends identity can't be used on this PC or Windows user. "
                "Choose Delete my friends data to start again."
            ) from exc
    return Profile(
        enabled=record.get("enabled") is True and bool(secret),
        mode=record.get("mode") if record.get("mode") in MODES else "auto",
        share_server=record.get("share_server") is True,
        registered=record.get("registered") is True,
        code=_matching(_CODE_RE, record.get("code")),
        secret=secret,
        invite_sound=record.get("invite_sound") is not False,
        online_notice=record.get("online_notice") is True,
        notes=_notes(record.get("notes")),
    )


def save_profile(data_directory: Path | str, uuid: str, profile: Optional[Profile]) -> None:
    """Save one account's identity, or forget it when ``profile`` is None."""
    with _STORE_LOCK:
        records = _read_store(data_directory)
        if profile is None:
            records.pop(uuid, None)
        else:
            record: dict[str, Any] = {
                "enabled": profile.enabled, "mode": profile.mode,
                "share_server": profile.share_server, "registered": profile.registered,
                "code": profile.code, "invite_sound": profile.invite_sound,
                "online_notice": profile.online_notice,
                "notes": {key: dict(note.__dict__) for key, note in profile.notes.items()},
            }
            if profile.secret:
                try:
                    record["secret_protected"], record["protection"] = accounts.protect_token(profile.secret)
                except auth.AuthError as exc:
                    raise FriendsError("Windows would not protect your friends identity. Try again.") from exc
            records[uuid] = record
        path = store_path(data_directory)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            auth.atomic_write_bytes(
                path, json.dumps({"format": STORE_FORMAT, "accounts": records}, indent=2).encode("utf-8")
            )
        except OSError as exc:
            raise FriendsError(
                f"Couldn't save your friends settings ({exc.strerror or type(exc).__name__}). "
                "Check free disk space and try again."
            ) from exc


def new_secret() -> str:
    return SECRET_PREFIX + secrets.token_urlsafe(32)


# --- talking to the service ---------------------------------------------------

# The service answers with one of these words, never with text to show.
_REFUSALS = {
    "no_such_code": "Nobody has that friend code. Ask your friend to copy it again.",
    "self": "That's your own friend code. Send it to a friend, or paste theirs.",
    "already": "You're already friends.",
    "blocked": "You blocked this player. Unblock them first.",
    "too_many_friends": "One of you has reached the limit of 100 friends.",
    "too_many_requests": "You have too many unanswered requests. Cancel some, then try again.",
    "inbox_full": "This player has too many unanswered requests. Try again later.",
    "gone": "That request is no longer there.",
    "not_friends": "You're not friends any more, so nothing was sent.",
    "not_found": "The friends service can't pass on mods yet. Use Copy mod list instead and send it in a chat.",
}
_UNREACHABLE = "Can't reach the friends service. Playing Minecraft isn't affected."


_LEFT_BEHIND = ("Deleted from this PC. Your key to the friends service couldn't be read, so your old friends may still see "
                "your name there, always offline.")


class _Bearer(requests.auth.AuthBase):
    # Passed as auth= because a plain header can be replaced by a .netrc entry.
    def __init__(self, secret: str) -> None:
        self._secret = secret

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.headers["Authorization"] = f"Bearer {self._secret}"
        return request


def valid_service_url(url: object) -> bool:
    """HTTPS anywhere, or plain HTTP to this PC (tests and local development)."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(parts.hostname) and (
        parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1")
    )


def call(
    url: str, secret: str, action: str, payload: Optional[dict[str, Any]] = None,
    timeout: tuple[float, float] = TIMEOUT,
) -> dict[str, Any]:
    """One request to the service. Raises only FriendsError and its subclasses."""
    if not valid_service_url(url):
        raise FriendsUnavailable("Friends isn't set up in this version of the launcher.")
    try:
        with requests.post(
            f"{url.rstrip('/')}/v1/{action}", json=payload or {}, auth=_Bearer(secret),
            headers={"User-Agent": f"MaestroLauncher/{__version__}"},
            timeout=timeout, stream=True, allow_redirects=False,
        ) as response:
            status = response.status_code
            body = response.raw.read(MAX_REPLY_BYTES + 1, decode_content=True)
    except Exception as exc:  # noqa: BLE001 -- requests and urllib3 raise unrelated types here
        # "from None" and only the type: the original can quote the request's headers.
        LOG.info("The friends service did not answer (%s).", type(exc).__name__)
        raise FriendsUnavailable(_UNREACHABLE) from None
    try:
        if len(body) > MAX_REPLY_BYTES:
            raise ValueError
        reply = json.loads(body)
        if not isinstance(reply, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise FriendsUnavailable(_UNREACHABLE) from None
    if status == 200:
        return reply
    reason = reply.get("error")
    if status == 401:
        raise FriendsUnauthorized("The friends service doesn't recognise this account.")
    if status == 429:
        raise FriendsUnavailable("Too many requests. Wait a minute, then try again.")
    if isinstance(reason, str) and reason in _REFUSALS:
        raise FriendsError(_REFUSALS[reason])
    raise FriendsUnavailable(_UNREACHABLE)


# --- the background service ---------------------------------------------------


@dataclass(eq=False)
class _Session:
    """One signed-in account's friends, for as long as it stays the active one."""

    uuid: str
    name: str
    profile: Profile
    error: str = ""
    people: dict[str, list[Friend]] = field(default_factory=dict)
    invites: list[Invite] = field(default_factory=list)
    answered: set[tuple[str, int]] = field(default_factory=set)
    mod_lists: list[dict[str, Any]] = field(default_factory=list)
    absent: set[str] = field(default_factory=set)  # Friends seen offline, so coming online is news.
    announced: dict[str, float] = field(default_factory=dict)
    arrived: list[Friend] = field(default_factory=list)  # Not told yet.
    status: str = ""
    last_sent: Optional[dict[str, Any]] = None
    last_try: Optional[float] = None
    last_ok: Optional[float] = None
    next_at: float = 0.0
    failures: int = 0


_LISTS = ("friends", "requests", "sent", "blocked")


class FriendsService:
    """Heartbeats, the friends list and friend actions for the active account.

    ``activity(uuid)`` says what that account is doing; ``on_change(state)`` hears
    about every visible change, ``on_online(names)`` about friends who just came
    online, when the player asked for that. All are called without any lock held, from the
    background thread or from whichever thread called an action.
    """

    def __init__(
        self,
        data_directory: Callable[[], Path],
        url: str,
        activity: Callable[[str], Activity],
        on_change: Callable[[dict[str, Any]], None],
        idle_seconds: Callable[[], Optional[float]] = idle.idle_seconds,
        watching: Callable[[], bool] = idle.in_front,
        heartbeat: float = HEARTBEAT_SECONDS,
        tick: float = TICK_SECONDS,
        change_gap: float = CHANGE_GAP_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = random.random,
        on_online: Callable[[list[str]], None] = lambda _names: None,
    ) -> None:
        self._data = data_directory
        self._url = url
        self._activity = activity
        self._on_change = on_change
        self._on_online = on_online
        self._idle = idle_seconds
        self._watching = watching
        self._heartbeat, self._tick, self._change_gap = heartbeat, tick, change_gap
        self._clock, self._jitter = clock, jitter
        self._cond = threading.Condition(threading.RLock())
        # Held around network calls so a goodbye can never overtake a heartbeat.
        # Always taken before _cond, never while holding it.
        self._net = threading.RLock()
        self._session: Optional[_Session] = None
        self._farewells: list[str] = []
        self._thread: Optional[threading.Thread] = None
        self._wake = False
        self._stopped = False
        # Keeps updates in order, so an older list never lands on a newer one.
        self._push = threading.Lock()
        self._last_state: Optional[dict[str, Any]] = None

    # -- called by the launcher; none of these touch the network --

    def set_account(self, uuid: Optional[str], name: str = "") -> None:
        """Follow the active account. Friends of the previous one are dropped at once."""
        with self._cond:
            current = self._session
            if current is not None and current.uuid == uuid:
                current.name = clean_name(name)
                return
            if current is None and uuid is None:
                return
            self._retire(current)
            self._session = None
            if uuid:
                try:
                    self._session = _Session(uuid, clean_name(name), load_profile(self._data(), uuid))
                except FriendsError as exc:
                    self._session = _Session(uuid, clean_name(name), Profile(), error=str(exc))
            self._nudge()

    def refresh(self) -> None:
        """Check again soon, for example because the tab was opened."""
        with self._cond:
            session = self._session
            if session is None or not session.profile.enabled:
                return
            if session.last_try is None or self._clock() - session.last_try >= self._change_gap:
                session.next_at = 0.0
                self._nudge()

    def stop(self, wait: float = 3.0) -> None:
        """Say goodbye if that is quick, then stop for good."""
        with self._cond:
            self._retire(self._session)
            self._session = None
            self._stopped = True
            self._wake = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(wait)

    def state(self) -> dict[str, Any]:
        """Everything the page shows. Holds no secret."""
        with self._cond:
            session = self._session
            state: dict[str, Any] = {
                "configured": valid_service_url(self._url),
                "account": None, "enabled": False, "mode": "auto", "shareServer": False, "inviteSound": True,
                "onlineNotice": False, "status": "offline", "code": "", "connected": False, "message": "",
                **{name: [] for name in _LISTS}, "invites": [], "modLists": [],
            }
            if session is None:
                return state
            profile = session.profile
            fresh = session.last_ok is not None and self._clock() - session.last_ok < PRESENCE_TTL_SECONDS
            people = {name: list(session.people.get(name, [])) for name in _LISTS}
            if not fresh:
                people["friends"] = [replace(f, status="offline", activity=Activity()) for f in people["friends"]]
            order = {"online": 0, "away": 1, "offline": 2}
            notes = profile.notes
            people["friends"].sort(key=lambda f: (
                not notes.get(f.id, Note()).favourite, order[f.status], (notes.get(f.id, Note()).nickname or f.name).casefold()
            ))
            state.update({
                "account": {"uuid": session.uuid, "name": session.name},
                "enabled": profile.enabled,
                "mode": profile.mode,
                "shareServer": profile.share_server,
                "inviteSound": profile.invite_sound,
                "onlineNotice": profile.online_notice,
                "status": "offline" if not fresh or session.status == "hidden" else session.status,
                "code": format_code(profile.code),
                "connected": fresh,
                "message": session.error,
                "friends": [{**friend.to_dict(), **notes.get(friend.id, Note()).__dict__} for friend in people["friends"]],
                **{name: [{"id": p.id, "name": p.name} for p in people[name]] for name in _LISTS[1:]},
                "invites": [{**i.to_dict(), "nickname": notes.get(i.id, Note()).nickname} for i in session.invites if fresh and i.key not in session.answered],
                "modLists": [{**row, "nickname": notes.get(row["id"], Note()).nickname} for row in session.mod_lists if fresh],
            })
            return state

    def friend(self, uuid: str, friend_id: str) -> Friend:
        """A friend as last seen, for joining. Raises FriendsError if not current."""
        with self._cond:
            session = self._require(uuid)
            fresh = session.last_ok is not None and self._clock() - session.last_ok < PRESENCE_TTL_SECONDS
            for friend in session.people.get("friends", []) if fresh else []:
                if friend.id == friend_id:
                    return friend
        raise FriendsError("That friend's status isn't available right now. Try again in a moment.")

    def invitation(self, uuid: str, friend_id: str, sent_at: int) -> Invite:
        """An invite that can still be accepted. Raises FriendsError if it is over."""
        with self._cond:
            session = self._require(uuid)
            fresh = session.last_ok is not None and self._clock() - session.last_ok < PRESENCE_TTL_SECONDS
            for invite in session.invites if fresh else []:
                if invite.key == (friend_id, sent_at):
                    return invite
        raise FriendsError("That invite is over. Ask your friend to send another.")

    def dismiss_invite(self, uuid: str, friend_id: str, sent_at: int) -> dict[str, Any]:
        """Stop showing one invite. The friend is not told."""
        with self._cond:
            session = self._require(uuid)
            session.answered.update(i.key for i in session.invites if i.key == (friend_id, sent_at))
        return self._changed()

    # -- choices saved on this PC --

    def set_enabled(self, uuid: str, enabled: bool) -> dict[str, Any]:
        """Turn Friends on or off for one account. Off means no network at all."""
        with self._cond:
            session = self._require(uuid, enabled=False)
            if enabled and not valid_service_url(self._url):
                raise FriendsError("Friends isn't set up in this version of the launcher.")
            if session.error and not session.profile.secret:
                # An identity that could not be read must not be overwritten by accident.
                session.profile = load_profile(self._data(), uuid)
            if not enabled:
                self._retire(session)
            secret = session.profile.secret or (new_secret() if enabled else "")
            self._save(session, enabled=enabled, secret=secret)
            session.error, session.next_at, session.failures = "", 0.0, 0
            session.last_ok = session.last_try = session.last_sent = None
            session.people, session.invites, session.absent = {}, [], set()
            self._nudge()
        return self._changed()

    def set_mode(self, uuid: str, mode: str) -> dict[str, Any]:
        if mode not in MODES:
            raise FriendsError("Pick a status from the list.")
        return self._choose(uuid, mode=mode)

    def set_share_server(self, uuid: str, share: bool) -> dict[str, Any]:
        return self._choose(uuid, share_server=bool(share))

    def set_invite_sound(self, uuid: str, on: bool) -> dict[str, Any]:
        """Only about this PC, so unlike the others nothing has to be sent."""
        with self._cond:
            self._save(self._require(uuid), invite_sound=bool(on))
        return self._changed()

    def set_online_notice(self, uuid: str, on: bool) -> dict[str, Any]:
        """Only about this PC too."""
        with self._cond:
            self._save(self._require(uuid), online_notice=bool(on))
        return self._changed()

    def set_note(self, uuid: str, friend_id: str, note: Note) -> dict[str, Any]:
        """Keep a nickname, favourite or mute for one friend, on this PC only."""
        with self._cond:
            session = self._require(uuid)
            if not any(friend.id == friend_id for friend in session.people.get("friends", [])):
                raise FriendsError("That player isn't in your list any more.")
            self._save(session, notes=_notes({
                **{key: kept.__dict__ for key, kept in session.profile.notes.items()}, friend_id: note.__dict__,
            }))
        return self._changed()

    def _forget_note(self, uuid: str, friend_id: str) -> dict[str, Any]:
        with self._cond:
            session = self._session
            if session is not None and session.uuid == uuid and friend_id in session.profile.notes:
                self._save(session, notes={key: note for key, note in session.profile.notes.items() if key != friend_id})
        return self._changed()

    def _choose(self, uuid: str, **changes: Any) -> dict[str, Any]:
        with self._cond:
            session = self._require(uuid)
            self._save(session, **changes)
            # Privacy choices go out now, not at the next heartbeat.
            session.next_at = 0.0
            self._nudge()
        return self._changed()

    # -- friend actions; these wait for the service --

    def add(self, uuid: str, code: str) -> dict[str, Any]:
        return self._act(uuid, "request", {"code": clean_code(code)})

    def respond(self, uuid: str, friend_id: str, accept: bool) -> dict[str, Any]:
        return self._act(uuid, "respond", {"id": self._id(friend_id), "accept": bool(accept)})

    def remove(self, uuid: str, friend_id: str) -> dict[str, Any]:
        """Unfriend, or take back a request that was not answered yet."""
        self._act(uuid, "remove", {"id": self._id(friend_id)})
        return self._forget_note(uuid, friend_id)

    def block(self, uuid: str, friend_id: str) -> dict[str, Any]:
        self._act(uuid, "block", {"id": self._id(friend_id)})
        return self._forget_note(uuid, friend_id)

    def unblock(self, uuid: str, friend_id: str) -> dict[str, Any]:
        return self._act(uuid, "unblock", {"id": self._id(friend_id)})

    def invite(self, uuid: str, friend_id: str, activity: Activity) -> dict[str, Any]:
        """Ask one friend to join ``activity``'s server, which only they get to see."""
        payload = activity.to_payload(share_server=True)
        if payload["host"] is None:
            raise FriendsError("Your friend can't reach the server you're on.")
        return self._act(uuid, "invite", {"id": self._id(friend_id), "activity": payload})

    def send_mods(self, uuid: str, friend_id: str, code: str) -> dict[str, Any]:
        """Give one friend a list of mods, as core.modshare writes it."""
        try:
            modshare.read(code)
        except modshare.ShareError as exc:
            raise FriendsError(str(exc)) from exc
        return self._act(uuid, "mods", {"id": self._id(friend_id), "list": code})

    def take_mods(self, uuid: str, friend_id: str) -> str:
        """The list a friend sent. The service forgets it now, so this works once."""
        reply: dict[str, Any] = {}
        try:
            self._act(uuid, "takemods", {"id": self._id(friend_id)}, reply)
        except FriendsError:
            if "list" not in reply:
                raise  # Otherwise it is here, and only the refresh after it failed.
        code = reply.get("list")
        try:
            modshare.read(code)
        except modshare.ShareError as exc:
            raise FriendsError(str(exc)) from exc
        return code

    def replace_code(self, uuid: str) -> dict[str, Any]:
        """A new friend code; the old one stops working. Friends are kept."""
        return self._act(uuid, "code", {})

    def delete_identity(self, uuid: str) -> dict[str, Any]:
        """Erase this account from the service, then from this PC."""
        with self._net:
            with self._cond:
                session = self._require(uuid, enabled=False)
                locked = ""
                if session.error and not session.profile.secret:
                    try:
                        session.profile = load_profile(self._data(), uuid)
                    except FriendsError:
                        locked = _LEFT_BEHIND
                secret = session.profile.secret
                registered = session.profile.registered
            if secret and registered:
                try:
                    call(self._url, secret, "delete")
                except FriendsUnauthorized:
                    pass  # Already gone there.
            with self._cond:
                save_profile(self._data(), uuid, None)
                if self._session is not None and self._session.uuid == uuid:  # Maybe a newer one, with the old key.
                    self._session = _Session(uuid, session.name, Profile(), error=locked)
        return self._changed()

    @staticmethod
    def _id(friend_id: object) -> str:
        identifier = _matching(_ID_RE, friend_id)
        if not identifier:
            raise FriendsError("That player isn't in your list any more.")
        return identifier

    def _act(self, uuid: str, action: str, payload: dict[str, Any], answer: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._cond:
            session = self._require(uuid)
        activity, idle_for = self._observe(session)
        with self._net:
            with self._cond:
                if self._require(uuid) is not session:
                    raise FriendsError("The active account changed. Try again.")
            try:
                self._ensure_registered(session)
                reply = call(self._url, session.profile.secret, action, payload)
                if answer is not None:
                    answer.update(reply)
                if action == "code":
                    self._keep_code(session, reply)
                try:
                    self._heartbeat_now(session, activity, idle_for)
                except FriendsUnavailable as exc:
                    with self._cond:  # What was asked for is done; only the new list is late.
                        self._failed(session, str(exc))
            except FriendsUnauthorized:
                self._forgotten(session)
                raise FriendsUnavailable(_UNREACHABLE) from None
        return self._changed()

    # -- internals --

    def _require(self, uuid: str, enabled: bool = True) -> _Session:
        session = self._session
        if session is None or session.uuid != uuid:
            raise FriendsError("The active account changed. Try again.")
        if enabled and not session.profile.enabled:
            raise FriendsError("Turn on Friends first.")
        return session

    def _save(self, session: _Session, **changes: Any) -> None:
        profile = replace(session.profile, **changes)
        save_profile(self._data(), session.uuid, profile)
        session.profile = profile

    def _retire(self, session: Optional[_Session]) -> None:
        if session is not None and session.profile.enabled and session.profile.registered:
            self._farewells.append(session.profile.secret)

    def _nudge(self) -> None:
        """Wake the thread, starting it the first time there is anything to do."""
        if self._stopped:
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="maestro-friends")
            try:
                self._thread.start()
            except RuntimeError:
                self._thread = None
                LOG.warning("Could not start the friends thread.")
        self._wake = True
        self._cond.notify_all()

    def _changed(self) -> dict[str, Any]:
        with self._push:
            state = self.state()
            if state != self._last_state:
                self._last_state = state
                try:
                    self._on_change(state)
                except Exception as exc:  # noqa: BLE001 -- a page problem must not stop the heartbeat
                    LOG.warning("Showing the friends list failed (%s).", type(exc).__name__)
            with self._cond:
                session = self._session
                names = []
                if session is not None:
                    notes = session.profile.notes
                    names = [notes.get(friend.id, Note()).nickname or friend.name for friend in session.arrived]
                    session.arrived = []
            if names:
                try:
                    self._on_online(names)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("Saying who came online failed (%s).", type(exc).__name__)
        return state

    def _run(self) -> None:
        while True:
            with self._cond:
                if not self._wake:
                    active = self._session is not None and self._session.profile.enabled
                    self._cond.wait(self._tick if active else None)
                self._wake = False
                stopped = self._stopped
            self._say_goodbyes()
            if stopped:
                return
            try:
                self._cycle()
                self._changed()
            except Exception as exc:  # noqa: BLE001 -- one bad cycle must not end presence
                LOG.warning("A friends update failed (%s).", type(exc).__name__)

    def _say_goodbyes(self) -> None:
        with self._net:
            with self._cond:
                # Chosen with _net held: after switching away and straight back,
                # a goodbye picked earlier would land after the new hello.
                active = self._session.profile if self._session is not None else Profile()
                waiting = [s for s in dict.fromkeys(self._farewells) if not (active.enabled and s == active.secret)]
                self._farewells = []
            for secret in waiting:
                try:
                    call(self._url, secret, "sync", {"status": "offline"}, timeout=FAREWELL_TIMEOUT)
                except FriendsError:
                    pass  # The service notices the missing heartbeat by itself.

    def _observe(self, session: _Session) -> tuple[Activity, Optional[float]]:
        try:
            activity = self._activity(session.uuid)
        except Exception as exc:  # noqa: BLE001 -- unknown activity is only "in launcher"
            LOG.warning("Reading the current activity failed (%s).", type(exc).__name__)
            activity = Activity()
        return activity, self._idle()

    @staticmethod
    def _presence(session: _Session, activity: Activity, idle_for: Optional[float]) -> dict[str, Any]:
        """Call with _cond held: always from the choices as they are right now."""
        status = decide_status(session.profile.mode, idle_for)
        return build_presence(status, activity, session.profile.share_server)

    def _cycle(self) -> None:
        with self._cond:
            session = self._session
            if session is None or not session.profile.enabled:
                return
        activity, idle_for = self._observe(session)
        now = self._clock()
        with self._cond:
            presence = self._presence(session, activity, idle_for)
            changed = (
                presence != session.last_sent
                and not session.failures
                and session.last_try is not None
                and now - session.last_try >= self._change_gap
            )
            watched = (
                not session.failures
                and session.last_ok is not None
                and now - session.last_ok >= WATCHING_SECONDS
                and (idle_for is None or idle_for < WATCHING_IDLE_SECONDS)
                and self._watching()
            )
            if now < session.next_at and not changed and not watched:
                return
        with self._net:
            try:
                self._ensure_registered(session)
                self._heartbeat_now(session, activity, idle_for)
            except FriendsUnauthorized:
                self._forgotten(session)
            except FriendsError as exc:
                with self._cond:
                    self._failed(session, str(exc))

    def _note_arrivals(self, session: _Session) -> None:
        """Call with _cond held. Someone already online at the first look is no news."""
        now, profile = self._clock(), session.profile
        listed = {friend.id: friend for friend in session.people["friends"]}
        came = [friend for friend in listed.values() if friend.status == "online" and friend.id in session.absent]
        session.absent = {
            key for key, friend in listed.items()
            if friend.status == "offline" or (friend.status == "away" and key in session.absent)
        }
        for friend in came:
            if not profile.online_notice or profile.mode == "hidden" or profile.notes.get(friend.id, Note()).muted:
                continue
            if now - session.announced.get(friend.id, -ONLINE_GAP_SECONDS) >= ONLINE_GAP_SECONDS:
                session.announced[friend.id] = now
                session.arrived.append(friend)

    @staticmethod
    def _deserted(idle_for: Optional[float]) -> bool:
        return idle_for is not None and idle_for >= AWAY_AFTER_SECONDS

    def _forgotten(self, session: _Session) -> None:
        """The service does not know us. The next try registers again, and the
        same secret gives the same identity."""
        with self._cond:
            self._failed(session, _UNREACHABLE)
            if self._session is session:
                self._save(session, registered=False)

    def _failed(self, session: _Session, message: str) -> None:
        """Call with _cond held."""
        if self._session is not session or not session.profile.enabled:
            return  # Switched or turned off meanwhile; nobody is waiting for it.
        session.failures += 1
        session.error = message
        session.last_try = self._clock()
        # The first retry is quick: one lost check must not make us look offline.
        delay = min(self._heartbeat / 2 * 2 ** min(session.failures - 1, 6), MAX_RETRY_SECONDS)
        session.next_at = session.last_try + delay * (1 + RETRY_SPREAD * self._jitter())

    def _ensure_registered(self, session: _Session) -> None:
        """Call with _net held."""
        with self._cond:
            if self._session is not session or not session.profile.enabled or session.profile.registered:
                return
            secret, name = session.profile.secret, session.name
        reply = call(self._url, secret, "register", {"name": name})
        self._keep_code(session, reply)

    def _keep_code(self, session: _Session, reply: dict[str, Any]) -> None:
        code = _matching(_CODE_RE, reply.get("code"))
        if not code:
            raise FriendsUnavailable(_UNREACHABLE)
        with self._cond:
            # A switch meanwhile is fine: this saves under the session's own account.
            self._save(session, registered=True, code=code)

    def _heartbeat_now(self, session: _Session, activity: Activity, idle_for: Optional[float]) -> None:
        """Call with _net held. Drops the answer if the account changed meanwhile."""
        with self._cond:
            if self._session is not session or not session.profile.enabled:
                return
            presence = self._presence(session, activity, idle_for)
            secret, name = session.profile.secret, session.name
            session.last_try = self._clock()
        reply = call(self._url, secret, "sync", {"name": name, **presence})
        with self._cond:
            if self._session is not session or not session.profile.enabled:
                return
            session.people = {key: _people(reply.get(key)) for key in _LISTS}
            session.invites = _invites(reply.get("invites"))
            session.mod_lists = _mod_lists(reply.get("mods"))
            self._note_arrivals(session)
            session.answered &= {invite.key for invite in session.invites}
            session.status = presence["status"]
            session.last_sent = presence
            session.last_ok = self._clock()
            session.failures, session.error = 0, ""
            # A choice made while this was in flight still has to go out.
            settled = self._presence(session, activity, idle_for) == presence
            quiet = self._deserted(idle_for) or all(f.status == "offline" for f in session.people["friends"])
            pause = self._heartbeat * (QUIET_FACTOR if quiet else 1)
            session.next_at = session.last_ok + (pause if settled else 0.0)
            if not settled:
                self._wake = True
                self._cond.notify_all()
