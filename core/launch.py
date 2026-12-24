"""Launching the game for MaestroLauncher.

Builds the launch command with ``minecraft_launcher_lib.command`` and spawns it,
with the game's stdout and stderr going to a log file so a crash leaves evidence.

Account details arrive as plain strings. This module does not import ``core.auth``
and does not know how a token was obtained, which keeps it testable with dummy
credentials today and lets real login plug in unchanged later.

The access token appears inside the command line. Never print or log a command
without running it through :func:`redact` first.

``join=(host, port)`` makes the game connect to a server as soon as it starts.
The flags for that come from :func:`core.servers.join_options` and are handed to
``minecraft_launcher_lib`` as options like everything else.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Optional, Sequence

import minecraft_launcher_lib as mll

from core import __version__, disk
from core.installer import base_game_version, find_java_executable, is_installed
from core.servers import ServerError, join_options, supports_quick_play
from core.winpath import JavaPathError, is_java_encodable, java_safe_path, java_temp_directory

DEFAULT_MEMORY_MB = 2048

# The least the launcher offers. Below it the game is close to unplayable.
MINIMUM_MEMORY_MB = 1024

# Our own logs, kept away from <dir>/logs/ where the game writes its own.
LOG_DIRNAME = "launcher_logs"

REDACTED = "<redacted>"


class LaunchError(RuntimeError):
    """Anything that stopped the game from being built or started."""


@dataclass
class RunningGame:
    """A spawned game process and the log it is writing to.

    ``command`` is kept out of the repr because it contains the access token.
    """

    process: subprocess.Popen
    log_path: Path
    command: list[str] = field(repr=False)
    _log_handle: Optional[IO[bytes]] = field(default=None, repr=False)
    # Wall-clock spawn time, so a crash report can be told apart from older ones.
    started_at: float = field(default_factory=time.time)

    @property
    def pid(self) -> int:
        return self.process.pid

    def is_running(self) -> bool:
        """True while the game process is alive. Once it has exited, this also
        releases our copy of the log file, so a caller that only ever polls
        (as the GUI does) does not leak one open file per launch."""
        if self.process.poll() is None:
            return True
        self._close_log()
        return False

    def wait(self, timeout: Optional[float] = None) -> int:
        """Block until the game exits and return its exit code.

        Raises ``subprocess.TimeoutExpired`` if ``timeout`` passes first; the
        game keeps running and keeps logging in that case.
        """
        code = self.process.wait(timeout=timeout)
        self._close_log()
        return code

    def terminate(self, grace_seconds: float = 5.0) -> None:
        """Close the game: ask first, then force it if it has not gone within
        ``grace_seconds``. The process is always reaped, so nothing is left
        behind as a zombie. Safe to call after it has already exited."""
        if self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=max(0.0, grace_seconds))
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass  # Killed but not yet reaped; poll() will reap it later.
            except OSError:
                # Already exited between poll() and terminate(): reap it.
                self.process.poll()
        self._close_log()

    def _close_log(self) -> None:
        if self._log_handle is not None and not self._log_handle.closed:
            self._log_handle.close()


# -- a game that is still open when the launcher starts again ----------------


def _started(handle: int) -> Optional[int]:
    """When the process behind ``handle`` started, in Windows' own count. None if it is over."""
    from ctypes import wintypes

    get_times = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
    get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    started, ended, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not get_times(handle, *map(ctypes.byref, (started, ended, kernel, user))):
        return None
    if ended.dwHighDateTime or ended.dwLowDateTime:
        return None  # Over, but somebody still holds on to it.
    return started.dwHighDateTime << 32 | started.dwLowDateTime


def _pid_started(pid: int) -> Optional[int]:
    if os.name != "nt" or type(pid) is not int or not 0 < pid < 2**32:
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        return _started(handle)
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class EarlierGame:
    """A game that a launcher which is closed now has started."""

    pid: int
    started: int  # Windows gives a pid to another program later, but never with the same start
    instance: Path

    def is_running(self) -> bool:
        return _pid_started(self.pid) == self.started


def remember_game(note: Path, game: RunningGame, instance: Path) -> None:
    """Write down which process plays ``instance``. Never the command: it holds the login."""
    started = _started(int(game.process._handle)) if os.name == "nt" else None
    if started is not None:
        disk.write_json(note, {"pid": game.pid, "started": started, "instance": str(instance)})


def earlier_game(note: Path) -> Optional[EarlierGame]:
    """The game in ``note``, if it is still open."""
    try:
        data = json.loads(note.read_text(encoding="utf-8"))
        game = EarlierGame(data["pid"], data["started"], Path(data["instance"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return game if type(game.started) is int and game.is_running() else None


CRASH_REPORTS_DIRNAME = "crash-reports"

# Filesystem timestamps can trail the clock slightly; a report this much older
# than the spawn still counts as belonging to it.
_CRASH_REPORT_SLACK_S = 2.0

# The longest reason worth putting in one status line.
_CRASH_REASON_MAX = 240

_EXCEPTION_LINE_RE = re.compile(r"^[\w$.]+(?:Exception|Error|Throwable)\b.*")


def find_crash_report(game_directory: Path | str, since: float) -> Optional[Path]:
    """The newest ``crash-reports/crash-*.txt`` written at or after ``since``
    (a ``time.time()`` value), or None."""
    folder = Path(game_directory).expanduser() / CRASH_REPORTS_DIRNAME
    newest: Optional[tuple[float, Path]] = None
    try:
        candidates = list(folder.glob("crash-*.txt"))
    except OSError:
        return None
    for path in candidates:
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if modified >= since - _CRASH_REPORT_SLACK_S and (newest is None or modified > newest[0]):
            newest = (modified, path)
    return newest[1] if newest else None


def summarize_crash_report(path: Path | str) -> Optional[str]:
    """A one-line reason from a Minecraft crash report: its ``Description:``
    and the first exception line, e.g. ``"Initializing game:
    java.io.UncheckedIOException: ..."``. None if the file cannot be read or
    holds neither."""
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as handle:
            text = handle.read(1_000_000)  # The reason is at the top.
    except OSError:
        return None

    description: Optional[str] = None
    exception: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if description is None and line.startswith("Description:"):
            description = line[len("Description:"):].strip() or None
            continue
        if exception is None and _EXCEPTION_LINE_RE.match(line):
            exception = line
        if description is not None and exception is not None:
            break

    reason = ": ".join(part for part in (description, exception) if part)
    if not reason:
        return None
    if len(reason) > _CRASH_REASON_MAX:
        reason = reason[: _CRASH_REASON_MAX - 3].rstrip() + "..."
    return reason


_SERVER_FLAGS = ("--quickPlayMultiplayer", "--server")


def redact(command: Sequence[str], token: str) -> list[str]:
    """Copy a command with the access token and any joined server replaced, safe
    to print or log. The server may be a friend's home connection.

    Replaces the token wherever it appears, including inside a longer argument
    such as ``--accessToken=<token>``, not only when it is a whole argument.
    """
    safe: list[str] = []
    for part in command:
        if token:
            part = part.replace(token, REDACTED)
        flag, equals, _address = part.partition("=")
        if flag in _SERVER_FLAGS and equals:
            part = f"{flag}={REDACTED}"
        elif safe and safe[-1] in _SERVER_FLAGS:
            part = REDACTED
        safe.append(part)
    return safe


def _redact_text(text: str, token: str) -> str:
    return text.replace(token, REDACTED) if token else text


_MAX_PROFILE_DEPTH = 10


def minecraft_version_of(version_id: str, directory: Path | str) -> str:
    """The vanilla Minecraft version under a profile: "1.21.1" for
    ``fabric-loader-0.19.5-1.21.1`` or ``1.21.1-optimized``, following
    ``inheritsFrom`` as many levels as the profiles chain."""
    current = version_id
    seen = {current}
    for _ in range(_MAX_PROFILE_DEPTH):
        parent = base_game_version(current, directory)
        if parent == current or parent in seen:
            return current
        seen.add(parent)
        current = parent
    return current


def resolve_java_executable(version_id: str, directory: Path | str) -> str:
    """Find a Java runtime for this version, or raise ``LaunchError``.

    The search itself lives in ``installer.find_java_executable`` because the
    Fabric installer needs exactly the same lookup; this only turns "nothing
    found" into the error type launching callers expect.
    """
    executable = find_java_executable(directory, version_id)
    if executable is None:
        raise LaunchError(
            f"No Java runtime found for {version_id}. Reinstall the version so its "
            "bundled runtime is downloaded, or put a JRE on PATH or in JAVA_HOME."
        )
    return executable


def _memory_arguments(memory_mb: int, jvm_arguments: Sequence[str]) -> list[str]:
    """The -Xmx flag, unless the caller already set their own heap size."""
    if any(argument.startswith("-Xmx") for argument in jvm_arguments):
        return []
    return [f"-Xmx{memory_mb}M"]


def can_open_world(version_id: str, directory: Path | str, world: str) -> bool:
    """Whether the game can be told to open this world (a folder name) as it starts.

    Minecraft 1.20 and newer can. A name Java cannot read from its command line
    would open nothing, and one that looks like an option must not become one.
    """
    return (bool(world) and not world.startswith("-") and is_java_encodable(world)
            and supports_quick_play(minecraft_version_of(version_id, directory)))


def build_command(
    version_id: str,
    directory: Path | str,
    username: str,
    uuid: str,
    token: str,
    memory_mb: int = DEFAULT_MEMORY_MB,
    java_executable: Optional[str] = None,
    jvm_arguments: Optional[Sequence[str]] = None,
    game_directory: Path | str | None = None,
    resolution: Optional[tuple[int, int]] = None,
    demo: bool = False,
    launcher_name: str = "MaestroLauncher",
    launcher_version: str = __version__,
    join: Optional[tuple[str, int]] = None,
    world: Optional[str] = None,
) -> list[str]:
    """Build the full command line that starts the game.

    ``username``, ``uuid`` and ``token`` are passed through as given -- this
    module does not validate them against Mojang, so dummy values build a
    complete command for testing without a login.

    ``join=(host, port)`` adds the flags that connect straight to a server:
    ``--quickPlayMultiplayer host:port`` on 1.20 and newer, ``--server host
    --port port`` before that. ``None`` leaves the command exactly as it was.
    ``world`` is the folder name of a world to open, where :func:`can_open_world`.

    The returned list contains the access token; see :func:`redact`.
    """
    command, _java_temp = _build_command(
        version_id,
        directory,
        username,
        uuid,
        token,
        memory_mb=memory_mb,
        java_executable=java_executable,
        jvm_arguments=jvm_arguments,
        game_directory=game_directory,
        resolution=resolution,
        demo=demo,
        launcher_name=launcher_name,
        launcher_version=launcher_version,
        join=join,
        world=world,
    )
    return command


def _java_temp_arguments(folder: str) -> list[str]:
    """Point every temp/extract folder the game uses at ``folder``.

    The version's own arguments set jna.tmpdir and the LWJGL extract path to
    the natives folder later in the command, and the last -D wins, so those two
    only matter for versions that do not.
    """
    return [
        f"-Djava.io.tmpdir={folder}",
        f"-Djna.tmpdir={folder}",
        f"-Dorg.lwjgl.system.SharedLibraryExtractPath={folder}",
    ]


def _build_command(
    version_id: str,
    directory: Path | str,
    username: str,
    uuid: str,
    token: str,
    memory_mb: int = DEFAULT_MEMORY_MB,
    java_executable: Optional[str] = None,
    jvm_arguments: Optional[Sequence[str]] = None,
    game_directory: Path | str | None = None,
    resolution: Optional[tuple[int, int]] = None,
    demo: bool = False,
    launcher_name: str = "MaestroLauncher",
    launcher_version: str = __version__,
    join: Optional[tuple[str, int]] = None,
    world: Optional[str] = None,
) -> tuple[list[str], Optional[str]]:
    """:func:`build_command`, plus the plain-ASCII temp folder the game must
    also get as TEMP/TMP, or None when no path needed rescuing."""
    path = Path(directory).expanduser().resolve()

    if not username or not uuid or not token:
        raise LaunchError("You need to be signed in to play. Sign in and try again.")
    if isinstance(memory_mb, bool) or not isinstance(memory_mb, int) or memory_mb < MINIMUM_MEMORY_MB:
        raise LaunchError(
            f"The game needs at least {MINIMUM_MEMORY_MB} MB of memory. "
            "Raise the memory setting and try again."
        )
    if resolution is not None:
        try:
            width, height = (int(resolution[0]), int(resolution[1]))
        except (TypeError, ValueError, IndexError) as exc:
            raise LaunchError("The window size setting isn't valid. Reset it and try again.") from exc
        if width <= 0 or height <= 0:
            raise LaunchError("The window size setting isn't valid. Reset it and try again.")
    if not is_installed(version_id, path):
        raise LaunchError(
            f"Minecraft {version_id} is not installed in {path}. Install it first."
        )

    # Java reads its command line in the ANSI code page, so a folder name like
    # "Ανδρέας" on an English-locale PC arrives as "???????". Every path mll puts
    # in the command (classpath, natives, assets, log config, gameDir) is built
    # from the three below, so making these safe makes the whole command safe.
    # Each is unchanged when it is already readable -- the usual case.
    java = java_executable or resolve_java_executable(version_id, path)
    resolved_game_directory = (
        Path(game_directory).expanduser().resolve() if game_directory is not None else None
    )
    java_temp: Optional[str] = None
    try:
        safe_directory = java_safe_path(path)
        safe_java = java_safe_path(java) if os.path.isabs(java) else java
        safe_game_directory = (
            java_safe_path(resolved_game_directory)
            if resolved_game_directory is not None
            else None
        )
        # The same user name that breaks the game folder breaks %TEMP%, where
        # JNA and LWJGL would otherwise extract their DLLs.
        unreadable = [str(path), java, tempfile.gettempdir()]
        if resolved_game_directory is not None:
            unreadable.append(str(resolved_game_directory))
        if not all(is_java_encodable(text) for text in unreadable):
            java_temp = java_temp_directory()
    except JavaPathError as exc:
        raise LaunchError(str(exc)) from exc

    extra_jvm = list(jvm_arguments or [])
    if java_temp is not None:
        extra_jvm += _java_temp_arguments(java_temp)
    options: dict = {
        "username": username,
        "uuid": uuid,
        "token": token,
        "executablePath": safe_java,
        "jvmArguments": _memory_arguments(memory_mb, extra_jvm) + extra_jvm,
        "launcherName": launcher_name,
        "launcherVersion": launcher_version,
        "demo": demo,
    }

    if safe_game_directory is not None:
        options["gameDirectory"] = safe_game_directory
    if resolution is not None:
        options["customResolution"] = True
        options["resolutionWidth"] = str(width)
        options["resolutionHeight"] = str(height)

    if join is not None:
        try:
            host, port = join
            options.update(join_options(minecraft_version_of(version_id, path), host, port))
        except ServerError as exc:
            raise LaunchError(f"Can't join that server: {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise LaunchError(
                "Can't join that server: its address isn't valid. Edit the server and try again."
            ) from exc

    if world is not None:
        if join is not None or not can_open_world(version_id, path, world):
            raise LaunchError("This version can't open a world by itself. Press Play and pick the world in the game.")
        options["quickPlaySingleplayer"] = world

    try:
        command = mll.command.get_minecraft_command(version_id, safe_directory, options)
    except mll.exceptions.VersionNotFound as exc:
        raise LaunchError(
            f"Minecraft {version_id} was not found. Install it again from the version list."
        ) from exc
    except OSError as exc:
        raise LaunchError(
            f"Could not read the game files in {path}: {_redact_text(str(exc), token)}. "
            "Install the version again to repair them."
        ) from exc
    except Exception as exc:
        raise LaunchError(
            f"Could not build the launch command: {_redact_text(str(exc), token)}. "
            "Install the version again to repair it."
        ) from exc
    return command, java_temp


# A modded game can write hundreds of megabytes of log, and every start makes a new file.
LOGS_KEPT = 20
LOGS_KEPT_BYTES = 200 * 1024 * 1024


def _prune_logs(folder: Path) -> None:
    """Delete the oldest logs of earlier starts. Never raises; the newest three always stay."""
    logs = []
    try:
        for entry in os.scandir(folder):
            if entry.name.endswith(".log") and entry.is_file(follow_symlinks=False):
                info = entry.stat(follow_symlinks=False)
                logs.append((info.st_mtime, info.st_size, entry.path))
    except OSError:
        return
    total = 0
    for position, (_, size, path) in enumerate(sorted(logs, reverse=True)):
        total += size
        if position >= 3 and (position >= LOGS_KEPT - 1 or total > LOGS_KEPT_BYTES):
            try:
                os.unlink(path)
            except OSError:
                pass  # A game that is still running holds its own.


def default_log_path(version_id: str, directory: Path | str) -> Path:
    """A timestamped log file for this launch, inside the game directory."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # Profile ids can hold characters Windows forbids in file names.
    safe_version = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", version_id).strip(" .") or "game"
    folder = Path(directory).expanduser().resolve() / LOG_DIRNAME
    candidate = folder / f"{safe_version}-{stamp}.log"
    # Two launches in the same second must not overwrite each other's log.
    counter = 1
    while candidate.exists() and counter < 1000:
        candidate = folder / f"{safe_version}-{stamp}-{counter}.log"
        counter += 1
    return candidate


# Windows creation flags. Named here rather than used inline because the reason
# for each is the whole point, and because two of them look interchangeable and
# are not.
#
# CREATE_NO_WINDOW gives the child its own console that is never shown. That is
# what stops a black console box appearing beside the game, and it also detaches
# the game from *our* console -- which matters more than the cosmetics. A child
# sharing its parent's console receives CTRL_CLOSE_EVENT when that console is
# closed, so closing the launcher's window was killing Minecraft.
#
# DETACHED_PROCESS would also do that but is mutually exclusive with
# CREATE_NO_WINDOW, and it gives the child no console at all; the JVM is happier
# with one it simply never shows.
#
# CREATE_NEW_PROCESS_GROUP keeps Ctrl+C in a terminal from reaching the game.
#
# CREATE_BREAKAWAY_FROM_JOB is the one that is conditional. Terminals, IDEs and
# task runners often put their children in a job object marked kill-on-close, and
# every process in such a job dies with it no matter how it was spawned. Breaking
# out is the only way to survive that, but the call fails outright when the job
# forbids breakaway, so it is attempted and then dropped rather than assumed.
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _popen_detached(
    command: Sequence[str],
    working_directory: Path,
    handle: IO[bytes],
    env: Optional[dict[str, str]] = None,
) -> subprocess.Popen:
    """Start the game so it outlives us, with no console window, still logging.

    The log is the reason this is fiddly. Detaching a process is easy if you are
    willing to throw its output away; here stdout and stderr must keep flowing
    into ``handle``, because the exit code is not trustworthy -- the game exits 0
    even when it fails to get a renderer -- and the log is the only place that
    says what actually happened. So the handle is inherited as normal and only
    the console and job behaviour are changed.
    """
    arguments: dict = {
        "cwd": str(working_directory),
        "stdout": handle,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
    }
    if env is not None:
        arguments["env"] = env

    if os.name != "nt":
        # POSIX: a new session detaches from the controlling terminal, which is
        # the equivalent of everything above.
        arguments["start_new_session"] = True
        return subprocess.Popen(list(command), **arguments)

    base_flags = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP

    try:
        return subprocess.Popen(
            list(command), creationflags=base_flags | _CREATE_BREAKAWAY_FROM_JOB, **arguments
        )
    except OSError:
        # The job we are in forbids breakaway. Everything else still applies, and
        # a game that dies with a job-killing parent is no worse than before.
        return subprocess.Popen(list(command), creationflags=base_flags, **arguments)


def _spawn(
    command: Sequence[str],
    working_directory: Path,
    log_path: Path,
    token: str = "",
    env: Optional[dict[str, str]] = None,
) -> RunningGame:
    """Start a command with its output going to ``log_path``.

    Kept separate from :func:`launch` so the spawn-and-capture behaviour can be
    tested with a harmless command instead of the game.
    """
    if not command:
        raise LaunchError("There was nothing to start. Try pressing Play again.")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.parent.name == LOG_DIRNAME:
            _prune_logs(log_path.parent)
        handle = log_path.open("wb")
    except OSError as exc:
        raise LaunchError(
            f"Could not create the game's log file {log_path} ({exc.strerror or exc}). "
            "Check there is free disk space and try again."
        ) from exc

    # list2cmdline quotes arguments with spaces, so the logged line is one a
    # person could actually paste into a terminal.
    header = (
        f"MaestroLauncher {datetime.now().isoformat(timespec='seconds')}\n"
        f"{subprocess.list2cmdline(redact(command, token))}\n\n"
    )
    try:
        handle.write(header.encode("utf-8", errors="replace"))
        handle.flush()
    except OSError as exc:
        handle.close()
        raise LaunchError(
            f"Could not write the game's log file {log_path} ({exc.strerror or exc}). "
            "Check there is free disk space and try again."
        ) from exc

    try:
        working_directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        handle.close()
        raise LaunchError(
            f"Could not create the game folder {working_directory} ({exc.strerror or exc}). "
            "Check the folder is not read-only and try again."
        ) from exc

    try:
        process = _popen_detached(command, working_directory, handle, env)
    except (OSError, ValueError) as exc:
        handle.close()
        raise LaunchError(
            f"Could not start Java ({command[0]}): {_redact_text(str(exc), token)}. "
            "Install the version again so its Java runtime is repaired."
        ) from exc

    return RunningGame(
        process=process,
        log_path=log_path,
        command=list(command),
        _log_handle=handle,
    )


def launch(
    version_id: str,
    directory: Path | str,
    username: str,
    uuid: str,
    token: str,
    memory_mb: int = DEFAULT_MEMORY_MB,
    java_executable: Optional[str] = None,
    jvm_arguments: Optional[Sequence[str]] = None,
    game_directory: Path | str | None = None,
    resolution: Optional[tuple[int, int]] = None,
    demo: bool = False,
    log_path: Path | str | None = None,
    join: Optional[tuple[str, int]] = None,
    world: Optional[str] = None,
) -> RunningGame:
    """Build the command and start the game, logging its output to a file.

    ``join=(host, port)`` makes the game connect to that server once it has
    loaded; see :func:`build_command`.

    Returns as soon as the process is running; call ``wait()`` on the result to
    block until the game exits.
    """
    path = Path(directory).expanduser().resolve()
    command, java_temp = _build_command(
        version_id,
        path,
        username,
        uuid,
        token,
        memory_mb=memory_mb,
        java_executable=java_executable,
        jvm_arguments=jvm_arguments,
        game_directory=game_directory,
        resolution=resolution,
        demo=demo,
        join=join,
        world=world,
    )

    destination = (
        Path(log_path).expanduser().resolve()
        if log_path is not None
        else default_log_path(version_id, path)
    )
    working_directory = (
        Path(game_directory).expanduser().resolve() if game_directory is not None else path
    )

    # Only when a path needed rescuing; otherwise the game inherits our
    # environment exactly as before.
    env: Optional[dict[str, str]] = None
    if java_temp is not None:
        env = dict(os.environ, TEMP=java_temp, TMP=java_temp)

    return _spawn(command, working_directory, destination, token=token, env=env)
