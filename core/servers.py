"""Saved multiplayer servers for MaestroLauncher.

Three jobs, all without a GUI:

* a saved-server list in ``<data_directory>/servers.json``, written atomically
  and never lost to a corrupt file (a bad file is renamed aside, not deleted);
* reading the server list the vanilla game keeps in ``servers.dat``, so a
  player's existing servers can be imported;
* asking a server how it is doing (the Server List Ping the game's own
  multiplayer screen uses), and turning "join this server" into the options
  ``minecraft_launcher_lib`` needs.

Every error a caller sees is a :class:`ServerError` whose message is plain
English that says what to do next. :func:`ping` never raises for network
trouble at all: an unreachable server is a normal answer, reported in
``ServerStatus.error``.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import io
import ipaddress
import json
import os
import random
import re
import socket
import struct
import tempfile
import functools
import threading
import time
import zlib
import uuid as uuid_module
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Any, Iterable, Optional, Sequence, Union

from core import disk

DEFAULT_PORT = 25565
SERVERS_FILENAME = "servers.json"
STORE_FORMAT = 1

NAME_MAX_LENGTH = 64
HOST_MAX_LENGTH = 253
VERSION_MAX_LENGTH = 64

VARIANTS = ("vanilla", "fabric", "optimized")
PACK_PREFIX = "pack:"

# The Server List Ping reply is a JSON document plus, often, a base64 PNG
# favicon. Real ones are well under 100 KB; anything this big is not a
# Minecraft server talking.
MAX_PACKET_BYTES = 2 * 1024 * 1024

# servers.dat is a handful of small strings plus icons. Refuse to read
# anything absurd rather than trying.
MAX_SERVERS_DAT_BYTES = 16 * 1024 * 1024
_NBT_MAX_DEPTH = 64

# Any protocol number works for a status request; this is 1.21.4's.
_STATUS_PROTOCOL = 769

_FAVICON_PREFIX = "data:image/png;base64,"


class ServerError(RuntimeError):
    """Anything that went wrong with saved servers, servers.dat or joining.

    The message is meant to be shown to the player as it is.
    """


# --- addresses --------------------------------------------------------------

_HOST_FORBIDDEN = re.compile(r"[\s/\\@?#\"'<>`|]")


def _is_ipv6(text: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False


def _is_ip_literal(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _check_host(host: str) -> str:
    """A cleaned-up host name or IP, or a ServerError saying what is wrong."""
    if not isinstance(host, str):
        raise ServerError("The server address must be text.")
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host:
        raise ServerError("Type the server's address, for example play.example.com.")
    if len(host) > HOST_MAX_LENGTH:
        raise ServerError("That server address is too long. Check it was pasted correctly.")
    if _HOST_FORBIDDEN.search(host) or any(ord(ch) < 32 for ch in host):
        raise ServerError(
            "A server address can't contain spaces or symbols like / or @. "
            "Type just the address, for example play.example.com."
        )
    if host.startswith("-"):
        # The host becomes a command-line argument: "--demo" would be read as one.
        raise ServerError("A server address can't start with a dash. Check it was copied fully.")
    if ":" in host:
        if not _is_ipv6(host):
            raise ServerError(
                "That server address isn't valid. Put the port after the address "
                "like play.example.com:25565."
            )
        return str(ipaddress.ip_address(host))
    if host.startswith(".") or host.endswith("..") or ".." in host:
        raise ServerError("That server address isn't valid. Check it for extra dots.")
    return host.rstrip(".") or host


def _check_port(port: Any) -> int:
    if isinstance(port, bool):
        raise ServerError("The port must be a number between 1 and 65535.")
    if isinstance(port, str):
        text = port.strip()
        if not text.isdigit():
            raise ServerError("The port must be a number between 1 and 65535.")
        port = int(text)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ServerError("The port must be a number between 1 and 65535.")
    return port


def parse_address(text: str, default_port: int = DEFAULT_PORT) -> tuple[str, int]:
    """Split what a player typed into ``(host, port)``.

    Accepts ``host``, ``host:port``, ``[ipv6]``, ``[ipv6]:port`` and a bare
    IPv6 address such as ``::1``. A missing port becomes ``default_port``.
    IPv6 hosts come back without brackets.
    """
    if not isinstance(text, str):
        raise ServerError("The server address must be text.")
    raw = text.strip()
    if not raw:
        raise ServerError("Type the server's address, for example play.example.com.")

    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            raise ServerError("That address is missing its closing ]. Check it was copied fully.")
        host_part = raw[1:end]
        rest = raw[end + 1:]
        if not _is_ipv6(host_part.strip()):
            raise ServerError("The part inside [ ] must be an IPv6 address.")
        if rest == "":
            return _check_host(host_part), _check_port(default_port)
        if not rest.startswith(":"):
            raise ServerError("Put the port after the address like [::1]:25565.")
        return _check_host(host_part), _check_port(rest[1:])

    colons = raw.count(":")
    if colons > 1:
        if not _is_ipv6(raw):
            raise ServerError(
                "That server address isn't valid. An IPv6 address with a port "
                "is written like [2001:db8::1]:25565."
            )
        return _check_host(raw), _check_port(default_port)
    if colons == 1:
        host_part, port_part = raw.split(":", 1)
        if not port_part.strip():
            raise ServerError("There's a : at the end of the address but no port number after it.")
        return _check_host(host_part), _check_port(port_part)
    return _check_host(raw), _check_port(default_port)


def format_address(host: str, port: int) -> str:
    """``host:port``, with IPv6 hosts bracketed: ``[::1]:25565``."""
    clean = _check_host(host)
    number = _check_port(port)
    if ":" in clean:
        return f"[{clean}]:{number}"
    return f"{clean}:{number}"


# --- joining ----------------------------------------------------------------

_RELEASE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")
_WEEKLY_SNAPSHOT_RE = re.compile(r"^(\d{2})w(\d{2})[a-z]")
# Quick Play arrived in snapshot 23w14a, the first 1.20 snapshot to have it.
_QUICK_PLAY_SNAPSHOT = (23, 14)


def supports_quick_play(minecraft_version: str) -> bool:
    """True when this Minecraft version joins servers with ``--quickPlayMultiplayer``
    rather than ``--server``/``--port``: 1.20 and every later release,
    pre-release and snapshot, including year-numbered versions such as 26.2.

    Anything unrecognised (alpha, beta, very old snapshots) is treated as old.
    """
    text = (minecraft_version or "").strip().lower()
    snapshot = _WEEKLY_SNAPSHOT_RE.match(text)
    if snapshot:
        return (int(snapshot.group(1)), int(snapshot.group(2))) >= _QUICK_PLAY_SNAPSHOT
    release = _RELEASE_RE.match(text)
    if not release:
        return False
    major, minor = int(release.group(1)), int(release.group(2))
    if major == 1:
        return minor >= 20
    # Year-numbered versions (26.1, 26.2, ...) all postdate 1.20.
    return major >= 2


def join_options(minecraft_version: str, host: str, port: int) -> dict[str, str]:
    """The ``minecraft_launcher_lib`` options that make the game join a server
    as soon as it starts.

    ``minecraft_version`` is the vanilla version underneath, "1.21.1" rather
    than a Fabric profile ID.
    """
    clean_host = _check_host(host)
    number = _check_port(port)
    if supports_quick_play(minecraft_version):
        return {"quickPlayMultiplayer": format_address(clean_host, number)}
    return {"server": clean_host, "port": str(number)}


# --- the saved-server store ---------------------------------------------------


def _check_name(name: Any) -> str:
    if not isinstance(name, str):
        raise ServerError("The server name must be text.")
    clean = "".join(ch for ch in name.strip() if ord(ch) >= 32)
    if not clean:
        raise ServerError("Give the server a name so you can find it in the list.")
    if len(clean) > NAME_MAX_LENGTH:
        raise ServerError(f"Server names can be at most {NAME_MAX_LENGTH} characters. Pick a shorter name.")
    return clean


def _check_version(version: Any) -> str:
    if not isinstance(version, str) or not version.strip():
        raise ServerError("Pick which Minecraft version to play this server on.")
    clean = version.strip()
    if len(clean) > VERSION_MAX_LENGTH or any(ord(ch) < 32 for ch in clean):
        raise ServerError("That Minecraft version name isn't valid. Pick one from the list.")
    return clean


def _check_variant(variant: Any) -> str:
    if not isinstance(variant, str):
        raise ServerError("Pick Vanilla, Fabric, Optimized or a modpack for this server.")
    clean = variant.strip()
    if clean in VARIANTS or re.fullmatch(r"instance:[0-9a-f]{32}", clean):
        return clean
    if clean.startswith(PACK_PREFIX):
        pack = clean[len(PACK_PREFIX):].strip()
        if (
            pack
            and pack not in (".", "..")
            and len(pack) <= 128
            and not any(ch in pack for ch in '/\\:*?"<>|')
            and all(ord(ch) >= 32 for ch in pack)
        ):
            return PACK_PREFIX + pack
        raise ServerError("That modpack name isn't valid. Pick the modpack again from the list.")
    raise ServerError("Pick Vanilla, Fabric, Optimized or a modpack for this server.")


@dataclass
class ServerEntry:
    """One saved server.

    ``version`` is the launcher version id the player picked ("1.21.11");
    ``variant`` is a built-in variant, "pack:<folder name>" or "instance:<id>".
    """

    name: str
    host: str
    port: int = DEFAULT_PORT
    version: str = ""
    variant: str = "vanilla"
    id: str = field(default_factory=lambda: uuid_module.uuid4().hex)

    @property
    def address(self) -> str:
        """``host:port``, IPv6 bracketed, as a player would type it."""
        return format_address(self.host, self.port)

    def validated(self) -> "ServerEntry":
        """A cleaned-up copy, or a ServerError naming the first problem."""
        if not isinstance(self.id, str) or not re.fullmatch(r"[0-9a-f]{32}", self.id):
            raise ServerError("This saved server has a damaged id. Remove it and add it again.")
        return ServerEntry(
            name=_check_name(self.name),
            host=_check_host(self.host),
            port=_check_port(self.port),
            version=_check_version(self.version),
            variant=_check_variant(self.variant),
            id=self.id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "version": self.version,
            "variant": self.variant,
            "address": self.address,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ServerEntry":
        if not isinstance(data, dict):
            raise ServerError("A saved server entry is damaged.")
        entry = cls(
            name=data.get("name"),  # type: ignore[arg-type]
            host=data.get("host"),  # type: ignore[arg-type]
            port=data.get("port", DEFAULT_PORT),  # type: ignore[arg-type]
            version=data.get("version"),  # type: ignore[arg-type]
            variant=data.get("variant", "vanilla"),  # type: ignore[arg-type]
            id=data.get("id"),  # type: ignore[arg-type]
        )
        return entry.validated()


def servers_path(data_directory: Path | str) -> Path:
    """Where the saved-server list lives."""
    return Path(data_directory).expanduser() / SERVERS_FILENAME


def _set_aside(path: Path, label: str) -> Path:
    """Rename ``path`` to a unique ``<name>.<label>-<stamp>`` beside it."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for attempt in range(100):
        suffix = f".{label}-{stamp}" + (f"-{attempt}" if attempt else "")
        target = path.with_name(path.name + suffix)
        if not target.exists():
            os.replace(path, target)
            return target
    raise OSError(f"no free name to set {path.name} aside")


def _copy_aside(path: Path, data: bytes, label: str) -> None:
    # load_servers() runs on every list, ping and import scan; without this a
    # damaged entry left a fresh identical backup behind every single time.
    for existing in path.parent.glob(f"{path.name}.{label}-*"):
        try:
            if existing.is_file() and existing.read_bytes() == data:
                return
        except OSError:
            continue
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for attempt in range(100):
        suffix = f".{label}-{stamp}" + (f"-{attempt}" if attempt else "")
        target = path.with_name(path.name + suffix)
        if not target.exists():
            target.write_bytes(data)
            return


def load_servers(data_directory: Path | str) -> list[ServerEntry]:
    """The saved servers, in the player's order.

    A missing file is an empty list. A file that cannot be understood is
    renamed aside (``servers.json.corrupt-<time>``) and an empty list returned,
    so the player can start again without losing the old file. Entries that are
    individually damaged are skipped, after a copy of the whole file has been
    kept beside it.
    """
    path = servers_path(data_directory)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ServerError(
            f"Couldn't read your saved servers ({exc.strerror or exc}). "
            "Close anything that might be using the file and try again."
        ) from exc

    try:
        payload = json.loads(raw.decode("utf-8-sig"))
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict) and isinstance(payload.get("servers"), list):
            items = payload["servers"]
        else:
            raise ValueError("no server list")
    except (ValueError, UnicodeDecodeError):
        try:
            _set_aside(path, "corrupt")
        except OSError as exc:
            raise ServerError(
                "Your saved server list is damaged and couldn't be moved out of the way "
                f"({exc}). Rename or delete {path} and try again."
            ) from exc
        return []

    servers: list[ServerEntry] = []
    seen: set[str] = set()
    damaged = False
    for item in items:
        try:
            entry = ServerEntry.from_dict(item)
        except ServerError:
            damaged = True
            continue
        if entry.id in seen:
            damaged = True
            continue
        seen.add(entry.id)
        servers.append(entry)

    if damaged:
        try:
            _copy_aside(path, raw, "damaged")
        except OSError as exc:
            raise ServerError(
                "Some saved servers are damaged and a backup of the list couldn't be "
                f"made. {disk.explain(exc)}"
            ) from exc
    return servers


def save_servers(data_directory: Path | str, servers: Sequence[ServerEntry]) -> None:
    """Write the saved-server list, replacing the old one in a single step so a
    crash or power cut never leaves half a file."""
    checked = [entry.validated() for entry in servers]
    ids = [entry.id for entry in checked]
    if len(set(ids)) != len(ids):
        raise ServerError("The same server appears twice in the list. Remove one copy and try again.")

    path = servers_path(data_directory)
    payload = {
        "format": STORE_FORMAT,
        "servers": [
            {k: v for k, v in entry.to_dict().items() if k != "address"} for entry in checked
        ],
    }
    data = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{SERVERS_FILENAME}.", suffix=".tmp", dir=str(path.parent)
        )
    except OSError as exc:
        raise ServerError(
            f"Couldn't save your servers. {disk.explain(exc)}"
        ) from exc

    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # Antivirus and indexers briefly lock freshly written files on Windows.
        disk.replace(temp_path, path, seconds=2.0)
    except OSError as exc:
        try:
            temp_path.unlink()
        except OSError:
            pass  # The temp file is hidden and harmless; the real error is below.
        raise ServerError(
            f"Couldn't save your servers. {disk.explain(exc)}"
        ) from exc


# add/update/remove/move read the file, change it and write it back. Two of them
# at once (a quick double click) would otherwise lose one change.
_STORE_LOCK = threading.RLock()


def _locked(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with _STORE_LOCK:
            return function(*args, **kwargs)

    return wrapper


def _index_of(servers: Sequence[ServerEntry], server_id: str) -> int:
    for index, entry in enumerate(servers):
        if entry.id == server_id:
            return index
    raise ServerError("That server is no longer in your list. It may have been removed already.")


def get_server(data_directory: Path | str, server_id: str) -> ServerEntry:
    """One saved server by id."""
    servers = load_servers(data_directory)
    return servers[_index_of(servers, server_id)]


@_locked
def add_server(
    data_directory: Path | str,
    name: str,
    host: str,
    port: int = DEFAULT_PORT,
    version: str = "",
    variant: str = "vanilla",
) -> ServerEntry:
    """Validate and append a server to the saved list. Returns the new entry."""
    entry = ServerEntry(name=name, host=host, port=port, version=version, variant=variant).validated()
    servers = load_servers(data_directory)
    servers.append(entry)
    save_servers(data_directory, servers)
    return entry


_UPDATABLE = ("name", "host", "port", "version", "variant")


@_locked
def update_server(data_directory: Path | str, server_id: str, **changes: Any) -> ServerEntry:
    """Change some of a saved server's fields (name, host, port, version,
    variant). Returns the updated entry."""
    unknown = set(changes) - set(_UPDATABLE)
    if unknown:
        raise ServerError(f"Can't change {', '.join(sorted(unknown))} on a saved server.")
    servers = load_servers(data_directory)
    index = _index_of(servers, server_id)
    current = servers[index]
    updated = ServerEntry(
        name=changes.get("name", current.name),
        host=changes.get("host", current.host),
        port=changes.get("port", current.port),
        version=changes.get("version", current.version),
        variant=changes.get("variant", current.variant),
        id=current.id,
    ).validated()
    servers[index] = updated
    save_servers(data_directory, servers)
    return updated


@_locked
def remove_server(data_directory: Path | str, server_id: str) -> None:
    """Delete a saved server from the list."""
    servers = load_servers(data_directory)
    del servers[_index_of(servers, server_id)]
    save_servers(data_directory, servers)


@_locked
def move_server(data_directory: Path | str, server_id: str, new_index: int) -> list[ServerEntry]:
    """Move a saved server to position ``new_index`` (clamped to the list).
    Returns the reordered list."""
    if isinstance(new_index, bool) or not isinstance(new_index, int):
        raise ServerError("The new position must be a whole number.")
    servers = load_servers(data_directory)
    entry = servers.pop(_index_of(servers, server_id))
    position = max(0, min(new_index, len(servers)))
    servers.insert(position, entry)
    save_servers(data_directory, servers)
    return servers


# --- servers.dat (vanilla's own server list) --------------------------------


class _NbtError(Exception):
    """Internal: the NBT is malformed. Turned into ServerError at the edge."""


class _NbtReader:
    """A strict, bounds-checked reader for uncompressed big-endian NBT."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def take(self, count: int) -> bytes:
        if count < 0 or self.offset + count > len(self.data):
            raise _NbtError("unexpected end of data")
        chunk = self.data[self.offset:self.offset + count]
        self.offset += count
        return chunk

    def unpack(self, fmt: str) -> Any:
        size = struct.calcsize(fmt)
        return struct.unpack(fmt, self.take(size))[0]

    def string(self) -> str:
        length = self.unpack(">H")
        raw = self.take(length)
        # Java's "modified UTF-8" writes NUL as C0 80; everything else a
        # server name or address will contain is plain UTF-8.
        raw = raw.replace(b"\xc0\x80", b"\x00")
        try:
            # It also writes an emoji as two halves, each encoded on its own.
            return raw.decode("utf-8", "surrogatepass").encode("utf-16", "surrogatepass").decode("utf-16")
        except UnicodeError:
            return raw.decode("utf-8", errors="replace")

    def array_length(self, element_size: int) -> int:
        length = self.unpack(">i")
        if length < 0 or length * element_size > len(self.data) - self.offset:
            raise _NbtError("array length out of range")
        return length

    def payload(self, tag: int, depth: int) -> Any:
        if depth > _NBT_MAX_DEPTH:
            raise _NbtError("nested too deeply")
        if tag == 1:
            return self.unpack(">b")
        if tag == 2:
            return self.unpack(">h")
        if tag == 3:
            return self.unpack(">i")
        if tag == 4:
            return self.unpack(">q")
        if tag == 5:
            return self.unpack(">f")
        if tag == 6:
            return self.unpack(">d")
        if tag == 7:
            return self.take(self.array_length(1))
        if tag == 8:
            return self.string()
        if tag == 9:
            element = self.unpack(">B")
            length = self.unpack(">i")
            if length < 0:
                raise _NbtError("negative list length")
            if length and element == 0:
                raise _NbtError("non-empty list of end tags")
            if element > 12:
                raise _NbtError(f"unknown tag type {element}")
            # Every element is at least one byte unless the list is of compounds
            # which may be a single end byte; either way at least one byte each.
            if element != 0 and length > len(self.data) - self.offset:
                raise _NbtError("list length out of range")
            return [self.payload(element, depth + 1) for _ in range(length)]
        if tag == 10:
            result: dict[str, Any] = {}
            while True:
                child = self.unpack(">B")
                if child == 0:
                    return result
                if child > 12:
                    raise _NbtError(f"unknown tag type {child}")
                name = self.string()
                result[name] = self.payload(child, depth + 1)
        if tag == 11:
            return [self.unpack(">i") for _ in range(self.array_length(4))]
        if tag == 12:
            return [self.unpack(">q") for _ in range(self.array_length(8))]
        raise _NbtError(f"unknown tag type {tag}")

    def root(self) -> dict[str, Any]:
        tag = self.unpack(">B")
        if tag != 10:
            raise _NbtError("root is not a compound")
        self.string()
        value = self.payload(10, 0)
        return value


def parse_servers_dat(data: bytes) -> list[tuple[str, str]]:
    """:func:`import_servers_dat` for bytes already in memory."""
    if len(data) > MAX_SERVERS_DAT_BYTES:
        raise ServerError("That servers.dat file is far too big to be a Minecraft server list.")
    if data[:2] == b"\x1f\x8b":
        # The game writes it uncompressed, but some tools gzip it.
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
                data = handle.read(MAX_SERVERS_DAT_BYTES + 1)
        except (OSError, EOFError, zlib.error) as exc:
            raise ServerError("That servers.dat file is damaged and can't be read.") from exc
        if len(data) > MAX_SERVERS_DAT_BYTES:
            raise ServerError("That servers.dat file is far too big to be a Minecraft server list.")

    try:
        root = _NbtReader(data).root()
    except (_NbtError, struct.error, RecursionError) as exc:
        raise ServerError(
            "That servers.dat file is damaged or isn't a Minecraft server list."
        ) from exc

    entries = root.get("servers", [])
    if not isinstance(entries, list):
        raise ServerError("That servers.dat file isn't a Minecraft server list.")

    result: list[tuple[str, str]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        address = item.get("ip")
        if not isinstance(address, str) or not address.strip():
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = address.strip()
        try:
            host, port = parse_address(address)
            address = format_address(host, port)
        except ServerError:
            address = address.strip()
        result.append((name.strip(), address))
    return result


def import_servers_dat(path: Path | str) -> list[tuple[str, str]]:
    """``(name, "host:port")`` for every server in a vanilla ``servers.dat``.

    An address that cannot be parsed is returned as stored, so the player can
    see it and fix it when adding it.
    """
    file = Path(path).expanduser()
    try:
        size = file.stat().st_size
        if size > MAX_SERVERS_DAT_BYTES:
            raise ServerError("That servers.dat file is far too big to be a Minecraft server list.")
        data = file.read_bytes()
    except FileNotFoundError as exc:
        raise ServerError(f"No servers.dat was found at {file}.") from exc
    except OSError as exc:
        raise ServerError(f"Couldn't read {file} ({exc.strerror or exc}).") from exc
    return parse_servers_dat(data)


# --- Server List Ping -------------------------------------------------------


@dataclass
class ServerStatus:
    """What a server said about itself, or why it said nothing.

    ``online`` is False when the server could not be reached or did not
    answer like a Minecraft server; ``error`` then says why in plain English.
    """

    host: str
    port: int
    online: bool = False
    players_online: Optional[int] = None
    players_max: Optional[int] = None
    motd: str = ""
    version_name: str = ""
    protocol: Optional[int] = None
    latency_ms: Optional[int] = None
    favicon: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _PingFailure(Exception):
    """Internal: carries the plain-English reason a ping failed."""


_SECTION_CODE_RE = re.compile("§.?", re.DOTALL)


def strip_formatting(text: str) -> str:
    """Remove Minecraft's ``§`` colour and style codes."""
    return _SECTION_CODE_RE.sub("", text)


def flatten_chat(component: Any, _depth: int = 0) -> str:
    """Plain text from a JSON chat component (string, dict with text/extra,
    or list), with ``§`` codes removed."""
    if _depth > 32:
        return ""
    if isinstance(component, str):
        return strip_formatting(component)
    if isinstance(component, list):
        return "".join(flatten_chat(part, _depth + 1) for part in component)
    if isinstance(component, dict):
        text = component.get("text")
        if not isinstance(text, str):
            text = component.get("translate") if isinstance(component.get("translate"), str) else ""
        parts = [strip_formatting(text)]
        extra = component.get("extra")
        if isinstance(extra, list):
            parts.extend(flatten_chat(part, _depth + 1) for part in extra)
        return "".join(parts)
    if isinstance(component, (int, float)) and not isinstance(component, bool):
        return str(component)
    return ""


def _varint(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _mc_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _varint(len(raw)) + raw


def _packet(packet_id: int, body: bytes = b"") -> bytes:
    payload = _varint(packet_id) + body
    return _varint(len(payload)) + payload


def _decode_varint(data: bytes, offset: int) -> tuple[int, int]:
    """(value, new offset) from a buffer, strict about length and bounds."""
    result = 0
    for index in range(5):
        if offset >= len(data):
            raise _PingFailure("The server sent a reply that was cut short.")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            if result & 0x80000000:
                result -= 1 << 32
            return result, offset
    raise _PingFailure(_NOT_MINECRAFT)


_NOT_MINECRAFT = (
    "The server answered, but not like a Minecraft Java server. "
    "Check the address and port."
)


class _Connection:
    """A socket with an overall deadline, so a slow server can't stall a ping
    longer than the caller asked for."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self.sock = sock
        self.deadline = deadline

    def _arm(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("deadline passed")
        self.sock.settimeout(remaining)

    def send(self, data: bytes) -> None:
        self._arm()
        self.sock.sendall(data)

    def recv_exact(self, count: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < count:
            self._arm()
            chunk = self.sock.recv(min(65536, count - len(chunks)))
            if not chunk:
                raise _PingFailure("The server closed the connection before it finished answering.")
            chunks.extend(chunk)
        return bytes(chunks)

    def read_varint(self, first: bytes = b"") -> int:
        result = 0
        for index in range(5):
            if index < len(first):
                byte = first[index]
            else:
                byte = self.recv_exact(1)[0]
            result |= (byte & 0x7F) << (7 * index)
            if not byte & 0x80:
                if result & 0x80000000:
                    result -= 1 << 32
                return result
        raise _PingFailure(_NOT_MINECRAFT)

    def read_packet(self) -> tuple[int, bytes]:
        first = self.recv_exact(1)
        if first == b"\xff":
            first += self.recv_exact(1)
        if first == b"\xff\x00":  # Then comes the length of a short text. A packet's own length never has this zero.
            raise _PingFailure(
                "This server runs a very old version of Minecraft, so its details "
                "can't be shown. You may still be able to join it."
            )
        length = self.read_varint(first)
        if length <= 0 or length > MAX_PACKET_BYTES:
            raise _PingFailure(_NOT_MINECRAFT)
        body = self.recv_exact(length)
        packet_id, offset = _decode_varint(body, 0)
        return packet_id, body[offset:]


# Far more than the game itself shows, and all the page has to draw.
_MOTD_MAX = 1000
_VERSION_NAME_MAX = 100


def _parse_status(document: Any, status: ServerStatus) -> None:
    if not isinstance(document, dict):
        raise _PingFailure(_NOT_MINECRAFT)

    def as_int(value: Any) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    players = document.get("players")
    if isinstance(players, dict):
        status.players_online = as_int(players.get("online"))
        status.players_max = as_int(players.get("max"))
    version = document.get("version")
    if isinstance(version, dict):
        name = version.get("name")
        status.version_name = strip_formatting(name)[:_VERSION_NAME_MAX] if isinstance(name, str) else ""
        status.protocol = as_int(version.get("protocol"))
    motd = flatten_chat(document.get("description", ""))
    status.motd = "\n".join(line.strip() for line in motd.splitlines()).strip()[:_MOTD_MAX]
    favicon = document.get("favicon")
    if isinstance(favicon, str) and favicon.startswith(_FAVICON_PREFIX):
        compact = favicon.replace("\n", "")
        try:
            base64.b64decode(compact[len(_FAVICON_PREFIX):], validate=True)
            status.favicon = compact
        except (binascii.Error, ValueError):
            status.favicon = None


def _status_exchange(conn: _Connection, host: str, port: int, status: ServerStatus) -> None:
    handshake = (
        _varint(_STATUS_PROTOCOL)
        + _mc_string(host)
        + struct.pack(">H", port)
        + _varint(1)
    )
    started = time.monotonic()
    conn.send(_packet(0x00, handshake) + _packet(0x00))
    packet_id, body = conn.read_packet()
    status_rtt = time.monotonic() - started
    if packet_id != 0x00:
        raise _PingFailure(_NOT_MINECRAFT)
    length, offset = _decode_varint(body, 0)
    if length < 0 or offset + length > len(body):
        raise _PingFailure(_NOT_MINECRAFT)
    try:
        document = json.loads(body[offset:offset + length].decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _PingFailure(_NOT_MINECRAFT) from exc
    _parse_status(document, status)
    status.online = True
    status.latency_ms = max(0, round(status_rtt * 1000))

    # The ping/pong gives a truer latency; some servers hang up instead of
    # answering it, which is fine -- the status round trip above stands.
    token = random.getrandbits(63)
    try:
        sent = time.monotonic()
        conn.send(_packet(0x01, struct.pack(">q", token)))
        pong_id, pong = conn.read_packet()
        if pong_id == 0x01 and len(pong) == 8 and struct.unpack(">q", pong)[0] == token:
            status.latency_ms = max(0, round((time.monotonic() - sent) * 1000))
    except (OSError, _PingFailure):
        pass  # Status already succeeded; latency keeps the status round-trip value.


def ping(host: str, port: int = DEFAULT_PORT, timeout: float = 3.0, srv: bool = True) -> ServerStatus:
    """Ask a server for its status the way the game's multiplayer screen does.

    Never raises for network or protocol trouble; the result's ``online`` and
    ``error`` say what happened. A ServerError is raised only for an address
    that is not valid at all.

    Like the game, an ``_minecraft._tcp`` SRV record is looked up when the port
    is the default 25565 and the host is a name, so a server reached through
    one shows the right status.
    """
    clean_host = _check_host(host)
    number = _check_port(port)
    status = ServerStatus(host=clean_host, port=number)
    deadline = time.monotonic() + max(0.1, float(timeout))

    connect_host, connect_port = clean_host, number
    if srv and number == DEFAULT_PORT and not _is_ip_literal(clean_host):
        remaining = deadline - time.monotonic()
        target = lookup_srv(clean_host, timeout=min(remaining, 2.0))
        if target is not None:
            connect_host, connect_port = target

    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("deadline passed")
        sock = socket.create_connection((connect_host, connect_port), timeout=remaining)
    except socket.gaierror:
        status.error = (
            f"Couldn't find a server called {clean_host}. Check the address for typos, "
            "and that you're connected to the internet."
        )
        return status
    except (socket.timeout, TimeoutError):
        status.error = "The server didn't answer in time. It may be offline or very slow."
        return status
    except ConnectionRefusedError:
        status.error = (
            "The server isn't accepting connections. It may be offline, "
            "or the port number may be wrong."
        )
        return status
    except UnicodeError:  # Not a name the internet can look up.
        status.error = "This isn't an address a server can have. Check it for typos."
        return status
    except OSError as exc:
        status.error = (
            f"Couldn't connect to the server ({exc.strerror or exc}). "
            "Check your internet connection and the address."
        )
        return status

    try:
        with sock:
            _status_exchange(_Connection(sock, deadline), connect_host, connect_port, status)
    except _PingFailure as exc:
        status.online = False
        status.error = str(exc)
    except (socket.timeout, TimeoutError):
        if not status.online:
            status.error = "The server didn't answer in time. It may be offline or very slow."
    except OSError as exc:
        if not status.online:
            status.error = (
                f"The connection to the server dropped ({exc.strerror or exc}). Try again in a moment."
            )
    return status


PingTarget = Union[ServerEntry, tuple[str, int]]


def ping_many(
    servers: Iterable[PingTarget], max_workers: int = 16, timeout: float = 3.0,
    on_result: Optional[Callable[[int, ServerStatus], None]] = None,
) -> list[ServerStatus]:
    """Ping several servers at once. Results come back in the same order.

    ``on_result(position, status)`` is called from a worker thread as each one
    answers, so a long list with servers that are off does not look stuck.
    Accepts ServerEntry objects or ``(host, port)`` tuples. An invalid address
    gives an offline status with the reason, rather than stopping the rest.
    """
    targets = list(servers)
    if not targets:
        return []

    def one(target: PingTarget) -> ServerStatus:
        if isinstance(target, ServerEntry):
            host, port = target.host, target.port
        else:
            host, port = target
        try:
            return ping(host, port, timeout=timeout)
        except ServerError as exc:
            return ServerStatus(host=str(host), port=port if isinstance(port, int) else 0, error=str(exc))

    workers = max(1, min(int(max_workers), len(targets)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="maestro-ping") as pool:
        def tell(pair: tuple[int, PingTarget]) -> ServerStatus:
            status = one(pair[1])
            if on_result is not None:
                on_result(pair[0], status)
            return status

        return list(pool.map(tell, enumerate(targets)))


# --- SRV lookup ---------------------------------------------------------------


def _pick_srv(records: Sequence[tuple[int, int, int, str]]) -> Optional[tuple[str, int]]:
    """The record to use from ``(priority, weight, port, target)``: lowest
    priority, then highest weight, as the game does."""
    usable = [r for r in records if r[3] and r[3] != "." and 1 <= r[2] <= 65535]
    if not usable:
        return None
    best = min(usable, key=lambda r: (r[0], -r[1]))
    return best[3].rstrip("."), best[2]


def _srv_with_dnspython(name: str, timeout: float) -> Optional[list[tuple[int, int, int, str]]]:
    try:
        import dns.resolver  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        answer = dns.resolver.resolve(name, "SRV", lifetime=timeout)
    except Exception:  # noqa: BLE001 -- any DNS failure just means "no SRV record"
        return []
    return [(r.priority, r.weight, r.port, str(r.target)) for r in answer]


def _srv_with_windows(name: str) -> Optional[list[tuple[int, int, int, str]]]:
    """SRV records via Windows' own resolver (DnsQuery_W), which honours the
    system's DNS settings, VPNs and hosts policies."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class SrvData(ctypes.Structure):
        _fields_ = [
            ("pNameTarget", wintypes.LPWSTR),
            ("wPriority", wintypes.WORD),
            ("wWeight", wintypes.WORD),
            ("wPort", wintypes.WORD),
            ("Pad", wintypes.WORD),
        ]

    class DnsRecord(ctypes.Structure):
        pass

    DnsRecord._fields_ = [
        ("pNext", ctypes.POINTER(DnsRecord)),
        ("pName", wintypes.LPWSTR),
        ("wType", wintypes.WORD),
        ("wDataLength", wintypes.WORD),
        ("Flags", wintypes.DWORD),
        ("dwTtl", wintypes.DWORD),
        ("dwReserved", wintypes.DWORD),
        ("Srv", SrvData),
    ]

    try:
        dnsapi = ctypes.WinDLL("dnsapi")
    except OSError:
        return None
    query = dnsapi.DnsQuery_W
    query.argtypes = [
        wintypes.LPCWSTR, wintypes.WORD, wintypes.DWORD, ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(DnsRecord)), ctypes.c_void_p,
    ]
    query.restype = ctypes.c_long
    free = dnsapi.DnsRecordListFree
    free.argtypes = [ctypes.POINTER(DnsRecord), ctypes.c_int]
    free.restype = None

    dns_type_srv = 33
    results = ctypes.POINTER(DnsRecord)()
    code = query(name, dns_type_srv, 0, None, ctypes.byref(results), None)
    if code != 0 or not results:
        return []
    records: list[tuple[int, int, int, str]] = []
    try:
        node = results
        count = 0
        while node and count < 64:
            record = node.contents
            if record.wType == dns_type_srv and record.Srv.pNameTarget:
                records.append(
                    (record.Srv.wPriority, record.Srv.wWeight, record.Srv.wPort,
                     record.Srv.pNameTarget)
                )
            node = record.pNext
            count += 1
    finally:
        free(results, 1)
    return records


def _encode_dns_name(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        raw = label.encode("idna") if any(ord(c) > 127 for c in label) else label.encode("ascii")
        if not 0 < len(raw) < 64:
            raise ValueError("bad DNS label")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def _read_dns_name(data: bytes, offset: int) -> tuple[str, int]:
    """A possibly-compressed DNS name and the offset just after it."""
    labels: list[str] = []
    jumps = 0
    end: Optional[int] = None
    while True:
        if offset >= len(data):
            raise ValueError("name runs past the packet")
        length = data[offset]
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise ValueError("truncated pointer")
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if end is None:
                end = offset + 2
            jumps += 1
            if jumps > 32 or pointer >= len(data):
                raise ValueError("bad pointer")
            offset = pointer
            continue
        if length & 0xC0:
            raise ValueError("bad label type")
        offset += 1
        if length == 0:
            break
        if offset + length > len(data):
            raise ValueError("label runs past the packet")
        labels.append(data[offset:offset + length].decode("ascii", errors="replace"))
        offset += length
    return ".".join(labels), (end if end is not None else offset)


def build_srv_query(name: str, query_id: int) -> bytes:
    """A DNS query packet asking for SRV records of ``name``."""
    header = struct.pack(">HHHHHH", query_id & 0xFFFF, 0x0100, 1, 0, 0, 0)
    return header + _encode_dns_name(name) + struct.pack(">HH", 33, 1)


def parse_srv_response(data: bytes, query_id: int) -> list[tuple[int, int, int, str]]:
    """``(priority, weight, port, target)`` records from a DNS reply. Raises
    ValueError on anything malformed."""
    if len(data) < 12:
        raise ValueError("reply too short")
    reply_id, flags, questions, answers, _ns, _ar = struct.unpack(">HHHHHH", data[:12])
    if reply_id != query_id & 0xFFFF or not flags & 0x8000:
        raise ValueError("not our reply")
    if flags & 0x000F:
        return []  # NXDOMAIN and friends: no record.
    offset = 12
    for _ in range(questions):
        _name, offset = _read_dns_name(data, offset)
        offset += 4
    records: list[tuple[int, int, int, str]] = []
    for _ in range(min(answers, 64)):
        _name, offset = _read_dns_name(data, offset)
        if offset + 10 > len(data):
            raise ValueError("answer runs past the packet")
        rtype, _rclass, _ttl, rdlength = struct.unpack(">HHIH", data[offset:offset + 10])
        offset += 10
        if offset + rdlength > len(data):
            raise ValueError("record data runs past the packet")
        if rtype == 33 and rdlength >= 7:
            priority, weight, port = struct.unpack(">HHH", data[offset:offset + 6])
            target, _ = _read_dns_name(data, offset + 6)
            records.append((priority, weight, port, target))
        offset += rdlength
    return records


def _system_nameservers() -> list[str]:
    servers: list[str] = []
    try:
        with open("/etc/resolv.conf", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver" and _is_ip_literal(parts[1].split("%")[0]):
                    servers.append(parts[1].split("%")[0])
    except OSError:
        return []
    return servers[:3]


def _srv_with_udp(name: str, timeout: float) -> list[tuple[int, int, int, str]]:
    deadline = time.monotonic() + timeout
    for server in _system_nameservers():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        query_id = random.getrandbits(16)
        family = socket.AF_INET6 if ":" in server else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.settimeout(remaining)
                sock.sendto(build_srv_query(name, query_id), (server, 53))
                data, _ = sock.recvfrom(4096)
            return parse_srv_response(data, query_id)
        except (OSError, ValueError):
            continue
    return []


def _bounded(function: Any, name: str, timeout: float) -> Optional[list[tuple[int, int, int, str]]]:
    """Run a blocking resolver call for at most ``timeout`` seconds.

    Windows' DnsQuery_W has no timeout of its own and can sit for several
    seconds on a bad network; the call is left to finish in a daemon thread
    and treated as "no record" here.
    """
    if os.name != "nt":
        return None
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(function(name))
        except (OSError, ValueError, UnicodeError, AttributeError) as exc:
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True, name="maestro-srv")
    worker.start()
    worker.join(timeout)
    if not outcome or isinstance(outcome[0], BaseException):
        return []
    return outcome[0]


def lookup_srv(host: str, timeout: float = 2.0) -> Optional[tuple[str, int]]:
    """``(target host, port)`` from the ``_minecraft._tcp.<host>`` SRV record,
    or None when there is none or DNS can't be asked. Never raises."""
    if not host or _is_ip_literal(host) or timeout <= 0:
        return None
    name = f"_minecraft._tcp.{host.rstrip('.')}"
    try:
        _encode_dns_name(name)
    except (ValueError, UnicodeError):
        return None
    try:
        records = _srv_with_dnspython(name, timeout)
        if records is None:
            records = _bounded(_srv_with_windows, name, timeout)
        if records is None:
            records = _srv_with_udp(name, timeout)
    except (OSError, ValueError, UnicodeError, AttributeError):
        return None
    return _pick_srv(records)
