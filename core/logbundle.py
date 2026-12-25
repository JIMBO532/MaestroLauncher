"""One text file with everything needed to help someone whose game will not start.

:func:`build_bundle` collects the launcher's and the game's logs plus a short
description of the PC; :func:`write_bundle` saves it atomically as a single
``.txt`` the person can attach to a message. Everything goes through
:func:`redact` first -- tokens, session IDs, Microsoft codes and the Windows
user name never leave the PC in a bundle.
"""

from __future__ import annotations

import ipaddress
import os
import platform
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

from core import __version__, disk, installer, launch, loaders, preflight
from core.mods import read_fabric_metadata

LAUNCHER_LOG_LINES = 400
GAME_LOG_LINES = 400
CRASH_REPORT_LINES = 400
HS_ERR_LINES = 200
_TAIL_BYTES = 4 * 1024 * 1024

REDACTED = "<redacted>"
USER_PLACEHOLDER = "<user>"


class LogBundleError(RuntimeError):
    """The bundle could not be written. The message is plain English."""


# ------------------------------------------------------------------- redact

# Command-line flags whose next argument is a secret.
_SECRET_FLAGS = (
    "accessToken",
    "session",
    "xuid",
    "clientId",
    "uuid_token",
    "auth_access_token",
    "auth_session",
    "auth_xuid",
)
_FLAG_RE = re.compile(
    r"(--(?:" + "|".join(_SECRET_FLAGS) + r")\b[ \t=]+)(?!<redacted>)(\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)

# key = value / key: value / "key": "value" / ?key=value, for secret-ish keys.
_SECRET_KEYS = (
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|user[_-]?token|"
    r"xsts[_-]?token|session[_-]?id|sessionid|session|xuid|client[_-]?secret|password|"
    r"passwd|token|authorization|api[_-]?key|secret|cookie|uhs|signature"
)
_KEY_VALUE_RE = re.compile(
    r"([\"']?\b(?:" + _SECRET_KEYS + r")\b[\"']?\s*[:=]\s*)"
    r"(?!<redacted>)"
    r"(\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s,;&}\]\)\"']+)",
    re.IGNORECASE,
)
# OAuth "code" only in query/form style or as a JSON string, so "exit code: 1" survives.
_CODE_QUERY_RE = re.compile(r"([?&#]code=)(?!<redacted>)([^&\s\"'#]+)", re.IGNORECASE)
_CODE_JSON_RE = re.compile(r"(\"code\"\s*:\s*)\"[^\"]*\"", re.IGNORECASE)
_BEARER_RE = re.compile(r"\b(Bearer|XBL3\.0)\s+(?!<redacted>)[^\s\"',;]+", re.IGNORECASE)
# JSON Web Tokens (Minecraft access tokens are JWTs): header.payload[.signature].
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{6,}(?:\.[A-Za-z0-9_\-+/=]*){1,2}")
_LONG_EYJ_RE = re.compile(r"eyJ[A-Za-z0-9_\-+/=]{16,}")
# Microsoft account refresh tokens and codes: M.C507_BAY.0.U.-Cq..., M.R3_BL2...
_MS_TOKEN_RE = re.compile(r"\bM\.[A-Z]{1,2}\d*_[A-Za-z0-9]+\.[A-Za-z0-9!*$.\-_~+/=]+")
# Pre-1.20 game logs: "(Session ID is token:<access token>:<uuid>)".
_SESSION_ID_RE = re.compile(r"(token:)(?!<redacted>)[^:\s)]+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# C:\Users\<name>, C:/Users/<name>, C:\\Users\\<name> (JSON), /c/Users/<name>.
_USER_PATH_RE = re.compile(
    r"((?:\b[A-Za-z]:|/[A-Za-z])(?:\\\\|\\|/)+Users(?:\\\\|\\|/)+)"
    r"(?!<user>)(?!Public\b|Default\b|All Users\b)([^\\/\s\"'<>|:*?]+)",
    re.IGNORECASE,
)
# Friends: this account's identity secret, and anyone's friend code.
_FRIENDS_SECRET_RE = re.compile(r"\bmfs_[A-Za-z0-9_\-]{16,}")
_FRIEND_CODE_RE = re.compile(r"\bMF-[0-9A-Z]{5}-[0-9A-Z]{5}\b", re.IGNORECASE)
# Every way a server's address gets into our log or the game's. It may be a
# friend's home connection, so it is not ours to hand to whoever reads the file.
# "Can't ping" is written for each saved server that is off when the game lists them.
_SERVER_RE = re.compile(
    r"(?:--quickPlayMultiplayer[ =]\"?|--server[ =]\"?|\bjoin=\{'host': '|\bjoin=\('"
    r"|\]: Connecting to |\]: Can't ping |\bCouldn't resolve server )(\[[0-9A-Fa-f:.]+\]|[0-9A-Fa-f]*:[0-9A-Fa-f]*:[0-9A-Fa-f:.]*[0-9A-Fa-f]|[^\s\"',:<]+)",
)
SERVER_PLACEHOLDER = "<server>"
_RESOLVED_RE = re.compile(re.escape(SERVER_PLACEHOLDER) + r"\.?/[0-9A-Fa-f.:\[\]]*[0-9A-Fa-f\]]")
_THIS_PC = ("localhost", "127.0.0.1", "[::1]")
# How Java writes where it was connecting: "name/1.2.3.4:25565", or "/1.2.3.4:25565".
# (The look behind keeps one endless word from being tried from each of its letters.)
_SOCKET_RE = re.compile(r"((?<![A-Za-z0-9_.\-])[A-Za-z0-9_.\-]*)/(\d{1,3}(?:\.\d{1,3}){3}|\[[0-9A-Fa-f:.]+\]):(\d{1,5})\b")
_WEB_PORTS = ("80", "443")
_UNKNOWN_HOST_RE = re.compile(r"\bUnknownHostException: ([A-Za-z0-9_.\-]+)")
# Services the game and the launcher need: not being able to reach one is the clue.
_KNOWN_SERVICES = (
    "mojang.com", "minecraft.net", "minecraftservices.com", "modrinth.com", "fabricmc.net",
    "microsoft.com", "microsoftonline.com", "live.com", "xboxlive.com", "github.com", "githubusercontent.com",
)


def _game_socket(match: re.Match) -> bool:
    """Whether a "name/address:port" is a game server's rather than a website's."""
    try:
        address = ipaddress.ip_address(match.group(2).strip("[]"))
    except ValueError:
        return False
    return not address.is_loopback and match.group(3) not in _WEB_PORTS


def _hide_servers(text: str, known: Optional[set[str]] = None) -> str:
    """Replace each server's address everywhere in ``text``. ``known`` gathers them for the next part of a log."""
    found = {match.group(1) for match in _SERVER_RE.finditer(text)}
    for match in filter(_game_socket, _SOCKET_RE.finditer(text)):
        found.update((match.group(1).rstrip("."), match.group(2)))
    for match in _UNKNOWN_HOST_RE.finditer(text):
        name = match.group(1).lower().rstrip(".")
        if "." in name and not any(name == known or name.endswith("." + known) for known in _KNOWN_SERVICES):
            found.add(name)
    if known is not None:
        known.update(found)
        found = set(known)
    for host in sorted(found - {""}, key=len, reverse=True):
        if host.lower() in _THIS_PC:
            continue
        whole = r"(?<![A-Za-z0-9.\-])" + re.escape(host) + r"(?![A-Za-z0-9\-])"
        text = re.sub(whole, SERVER_PLACEHOLDER, text, flags=re.IGNORECASE)
    return _RESOLVED_RE.sub(SERVER_PLACEHOLDER, text)


# Java's own crash report lists these; so does anyone's "set" output.
_WHO_RE = re.compile(
    r"((?:^[ \t]*(?:USERNAME|USERDOMAIN|USERDOMAIN_ROAMINGPROFILE|COMPUTERNAME|LOGONSERVER)|(?:\b|-D)user\.name)[ \t]*=[ \t]*)"
    r"(?!<user>)[^\r\n]+?(?=[ \t]+-|[ \t]*\r?$)",
    re.IGNORECASE | re.MULTILINE,
)


def _current_user_names() -> list[str]:
    names = {os.environ.get("USERNAME", ""), Path.home().name}
    return sorted((name for name in names if len(name) >= 2), key=len, reverse=True)


def redact(text: str, extra_secrets: Iterable[str] = (), *, servers: Optional[set[str]] = None) -> str:
    """Remove secrets and the Windows user name from ``text``.

    Exact strings in ``extra_secrets`` (the account's tokens, say) go first, so
    they disappear whatever shape they appear in; then the patterns: secret
    command-line flags, key=value / JSON pairs, Bearer headers, JWTs, Microsoft
    refresh tokens, OAuth codes, old "Session ID is token:..." lines, friend
    codes, addresses of servers, e-mail addresses, and
    ``C:\\Users\\<name>``. Player UUIDs are left alone. Pass the same ``servers``
    with each part of one log, so an address named in one is hidden in the next.
    """
    for secret in sorted({s for s in extra_secrets if s and len(s) >= 6}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)

    text = _FLAG_RE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _LONG_EYJ_RE.sub(REDACTED, text)
    text = _MS_TOKEN_RE.sub(REDACTED, text)
    text = _CODE_QUERY_RE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _CODE_JSON_RE.sub(lambda m: f'{m.group(1)}"{REDACTED}"', text)
    text = _SESSION_ID_RE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _FRIENDS_SECRET_RE.sub(REDACTED, text)
    text = _FRIEND_CODE_RE.sub("<friend code>", text)
    text = _hide_servers(text, servers)

    def _key_value(match: re.Match) -> str:
        value = match.group(2)
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            return f'{match.group(1)}"{REDACTED}"'
        if value.startswith("'") and value.endswith("'") and len(value) >= 2:
            return f"{match.group(1)}'{REDACTED}'"
        return match.group(1) + REDACTED

    text = _KEY_VALUE_RE.sub(_key_value, text)
    text = _EMAIL_RE.sub("<email>", text)

    text = _WHO_RE.sub(lambda m: m.group(1) + USER_PLACEHOLDER, text)
    # User names with spaces ("John Smith") are replaced whole before the
    # generic path rule, which stops at the first space.
    for name in _current_user_names():
        for separator in ("\\\\", "\\", "/"):
            pattern = re.compile(
                r"((?:\b[A-Za-z]:|/[A-Za-z])(?:\\\\|\\|/)+Users"
                + re.escape(separator)
                + r")"
                + re.escape(name)
                + r"(?=[\\/\s\"']|$)",
                re.IGNORECASE | re.MULTILINE,
            )
            text = pattern.sub(lambda m: m.group(1) + USER_PLACEHOLDER, text)
    text = _USER_PATH_RE.sub(lambda m: m.group(1) + USER_PLACEHOLDER, text)
    return text


# ------------------------------------------------------------------ gather


def _tail(path: Path, lines: int) -> Optional[str]:
    """The last ``lines`` lines of a text file, or None if it cannot be read."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _TAIL_BYTES))
            data = handle.read()
    except OSError:
        return None
    text = data.decode("utf-8", errors="replace")
    kept = text.splitlines()[-lines:]
    return "\n".join(kept)


def _head(path: Path, lines: int) -> Optional[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            collected = []
            for number, line in enumerate(handle):
                if number >= lines:
                    collected.append(f"... (cut after {lines} lines)")
                    break
                collected.append(line.rstrip("\r\n"))
    except OSError:
        return None
    return "\n".join(collected)


def _newest(paths: Iterable[Path]) -> Optional[Path]:
    best: Optional[tuple[float, Path]] = None
    for path in paths:
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if best is None or modified > best[0]:
            best = (modified, path)
    return best[1] if best else None


def _glob(folder: Path, pattern: str) -> list[Path]:
    try:
        return [p for p in folder.glob(pattern) if p.is_file()]
    except OSError:
        return []


def windows_version() -> str:
    if sys.platform == "win32":
        build = sys.getwindowsversion()
        name = "Windows 11" if build.build >= 22000 else f"Windows {platform.release()}"
        return f"{name} (build {build.build}, {platform.machine()})"
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


def cpu_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            ) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                return f"{str(value).strip()} ({os.cpu_count()} threads)"
        except OSError as exc:
            return f"{platform.processor() or 'unknown'} (registry unreadable: {exc.strerror or exc})"
    return f"{platform.processor() or platform.machine()} ({os.cpu_count()} threads)"


def mod_list(instance_directory: Path | str) -> list[str]:
    """One line per *.jar / *.jar.disabled in the instance's mods folder."""
    folder = Path(instance_directory).expanduser() / "mods"
    entries = sorted(
        _glob(folder, "*.jar") + _glob(folder, "*.jar.disabled"), key=lambda p: p.name.lower()
    )
    lines = []
    for jar in entries:
        enabled = jar.name.endswith(".jar")
        meta = read_fabric_metadata(jar, None)
        described = f"{meta.mod_id} {meta.version}" if meta and meta.mod_id else "does not say what it is"
        lines.append(f"  [{'on ' if enabled else 'off'}] {jar.name}  ({described})")
    return lines


def _section(title: str, body: Optional[str], source: Optional[Path] = None) -> str:
    where = f"  ({source})" if source else ""
    content = body if body else "(none found)"
    return f"\n===== {title}{where} =====\n{content}\n"


def _loader_line(game: Path, version_id: str, variant: str) -> str:
    minecraft = installer.base_game_version(version_id, game)
    if minecraft == version_id:
        profile = preflight.find_profile_id(minecraft, variant, game)
    else:
        profile = version_id
    if variant == "vanilla" or profile is None:
        loader = "none" if variant == "vanilla" else "not installed yet"
    else:
        loader = f"{loaders.label(loaders.of_profile(profile) or 'fabric')} {preflight.loader_version(profile, game) or 'unknown'}"
    return f"Minecraft {minecraft} ({variant}), profile {profile or 'not installed'}, loader {loader}"


def build_bundle(
    game_directory: Path | str,
    instance_directory: Path | str,
    version_id: str,
    variant: str,
    memory_mb: int,
    launcher_log: Optional[Path | str],
    java_path: Optional[str],
    account_tokens: Sequence[str] = (),
    include_preflight: bool = True,
) -> str:
    """The whole bundle as text, already redacted."""
    game = Path(game_directory).expanduser()
    instance = Path(instance_directory).expanduser()
    parts: list[str] = []

    status = preflight.memory_status()
    ram = f"{preflight._gb(status[0])} installed, {preflight._gb(status[1])} free" if status else "unknown"
    java_line = "not found"
    if java_path:
        info = preflight.probe_java(java_path)
        java_line = (
            f"{info.version_text or 'unknown'} -- {java_path}"
            + (f" (problem: {info.error})" if info.error else "")
        )

    parts.append(
        "MaestroLauncher support bundle\n"
        f"Created:        {datetime.now().isoformat(timespec='seconds')}\n"
        f"Launcher:       MaestroLauncher {__version__}\n"
        f"Windows:        {windows_version()}\n"
        f"CPU:            {cpu_name()}\n"
        f"RAM:            {ram}\n"
        f"Minecraft RAM:  {preflight._gb(memory_mb)} ({memory_mb} MB)\n"
        f"Java:           {java_line}\n"
        f"Game:           {_loader_line(game, version_id, variant)}\n"
        f"Game folder:    {game}\n"
        f"Instance:       {instance}\n"
    )

    mods_lines = mod_list(instance)
    parts.append(_section(f"Mods ({len(mods_lines)})", "\n".join(mods_lines) or None))

    if include_preflight:
        try:
            result = preflight.run_preflight(
                game, version_id, variant, memory_mb, instance, java_executable=java_path
            )
            parts.append(_section("Pre-launch checks", preflight.summarize(result.checks)))
        except Exception as exc:  # noqa: BLE001 -- a bundle must still be produced
            parts.append(_section("Pre-launch checks", f"could not run: {exc}"))

    if launcher_log:
        path = Path(launcher_log)
        parts.append(_section("Launcher log (last lines)", _tail(path, LAUNCHER_LOG_LINES), path))

    latest = instance / "logs" / "latest.log"
    parts.append(_section("Game log latest.log (last lines)", _tail(latest, GAME_LOG_LINES), latest))

    crash = _newest(_glob(instance / "crash-reports", "crash-*.txt") + _glob(game / "crash-reports", "crash-*.txt"))
    parts.append(
        _section("Newest crash report", _head(crash, CRASH_REPORT_LINES) if crash else None, crash)
    )

    hs_err = _newest(_glob(instance, "hs_err_pid*.log") + _glob(game, "hs_err_pid*.log"))
    parts.append(
        _section("Newest Java crash (hs_err)", _head(hs_err, HS_ERR_LINES) if hs_err else None, hs_err)
    )

    logs_folder = launch.default_log_path(version_id, game).parent
    safe_version = version_id.replace(os.sep, "_").replace("/", "_")
    game_log = _newest(_glob(logs_folder, f"{safe_version}-*.log")) or _newest(_glob(logs_folder, "*.log"))
    parts.append(
        _section("Launcher's game output log (last lines)", _tail(game_log, GAME_LOG_LINES) if game_log else None, game_log)
    )

    return redact("".join(parts), account_tokens)


def write_bundle(
    output_directory: Path | str,
    game_directory: Path | str,
    instance_directory: Path | str,
    version_id: str,
    variant: str,
    memory_mb: int,
    launcher_log: Optional[Path | str],
    java_path: Optional[str],
    account_tokens: Sequence[str] = (),
    include_preflight: bool = True,
) -> Path:
    """Write :func:`build_bundle` to ``<output_directory>/maestro-support-<time>.txt``.

    Written to a temporary file and moved into place, so a half-written bundle
    is never left behind. Raises ``LogBundleError`` with a plain-English reason.
    """
    text = build_bundle(
        game_directory,
        instance_directory,
        version_id,
        variant,
        memory_mb,
        launcher_log,
        java_path,
        account_tokens,
        include_preflight,
    )
    folder = Path(output_directory).expanduser()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = folder / f"maestro-support-{stamp}.txt"
    counter = 1
    while target.exists():
        target = folder / f"maestro-support-{stamp}-{counter}.txt"
        counter += 1
    temp = target.with_name(target.name + ".tmp")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        temp.write_text(text, encoding="utf-8")
        disk.replace(temp, target)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise LogBundleError(
            f"The support file could not be saved in {folder} ({exc.strerror or exc}). "
            "Check there is free disk space and try again."
        ) from exc
    return target
