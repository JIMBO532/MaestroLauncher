"""Paths that survive being handed to Java on Windows.

The Java launcher (java.exe) decodes its command line with the system ANSI code
page (GetACP; 1252 on English Windows), not as Unicode. Any character outside
that code page arrives as '?', so a game folder under ``C:\\Users\\Ανδρέας`` on
an English-locale PC becomes an invalid path inside Java.

8.3 short names are not enough: Java canonicalizes every native library path
(``File.getCanonicalPath`` expands short names back to long ones) before
loading it, so the runtime's own DLLs and LWJGL's natives still arrive as '?'.
What works is a plain-ASCII *junction* to the offending folder: Java does not
resolve reparse points when canonicalizing, so paths through it stay ASCII.

:func:`java_safe_path` returns such a path, reusing one persistent junction per
offending folder under ``%ProgramData%\\MaestroLauncher\\paths``. It is a no-op
off Windows and for paths the code page can already carry.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import sys
from pathlib import Path
from typing import Any, Optional

DEFAULT_ADVICE = (
    "Choose a game folder without those characters in Settings "
    "(e.g. C:\\Games\\Minecraft)."
)

LINKS_BLOCKED = (
    "Windows is blocking MaestroLauncher's folder links (error 448). This can happen "
    "right after an update. Close MaestroLauncher completely, including its icon next "
    "to the clock, then open it again from the Start Menu or Desktop. "
    "Your worlds are safe."
)

# Where the plain-named folder for Java's temporary files lives, inside a links root.
TEMP_DIRNAME = "tmp"

_HASH_LENGTH = 12

# winnt.h: ProcessRedirectionTrustPolicy, and the EnforceRedirectionTrust bit of its flags.
_REDIRECTION_TRUST_POLICY = 16
_ENFORCE_REDIRECTION_TRUST = 1


class JavaPathError(RuntimeError):
    """A path Java cannot be given on this PC, and no ASCII link to use instead.

    ``folder`` is the offending path component, ``path`` the whole path. The
    message is written for the person playing, not for a developer.
    """

    def __init__(self, path: str, folder: str, advice: str = DEFAULT_ADVICE) -> None:
        self.path = path
        self.folder = folder
        super().__init__(
            f"The folder '{folder}' in {path} has characters Java cannot read on "
            f"this PC (Windows code page {ansi_code_page()}), and MaestroLauncher "
            f"could not set up a plain-named link to it. {advice}"
        )


def ansi_code_page() -> int:
    """The system ANSI code page Java decodes arguments with (0 off Windows)."""
    if sys.platform != "win32":
        return 0
    return int(ctypes.windll.kernel32.GetACP())


def _kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetProcessMitigationPolicy.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t
    ]
    return kernel32


def redirection_guarded() -> bool:
    """True if Windows refuses this process the junctions a normal user made (error 448).

    RedirectionGuard is meant for installers. A process inherits it from the
    one that started it and cannot turn it off, so a launcher reopened by such
    an installer has it until it is closed -- and so has any game it starts.
    """
    if sys.platform != "win32":
        return False
    flags = ctypes.c_uint32(0)
    try:
        kernel32 = _kernel32()
        known = kernel32.GetProcessMitigationPolicy(
            kernel32.GetCurrentProcess(), _REDIRECTION_TRUST_POLICY,
            ctypes.byref(flags), ctypes.sizeof(flags),
        )
    except (AttributeError, OSError):
        return False
    return bool(known) and bool(flags.value & _ENFORCE_REDIRECTION_TRUST)


def is_java_encodable(text: str) -> bool:
    """True if ``text`` survives the ANSI code page unchanged.

    ``mbcs`` is exactly the current ANSI code page, and in strict mode it refuses
    best-fit substitutions (e.g. 'ā' -> 'a') that would name a different file.
    """
    if sys.platform != "win32":
        return True
    try:
        text.encode("mbcs")
    except UnicodeEncodeError:
        return False
    return True


def _usable(path: str) -> bool:
    """Encodable, and without the semicolon at which Java splits its list of jars."""
    return ";" not in path and is_java_encodable(path)


def link_roots() -> list[Path]:
    """Folders the junctions may live in, in order of preference.

    A function (not a constant) so tests can point it somewhere disposable.
    """
    roots = []
    program_data = os.environ.get("ProgramData", "").strip()
    if program_data:
        roots.append(Path(program_data) / "MaestroLauncher" / "paths")
    system_drive = os.environ.get("SystemDrive", "C:").strip() or "C:"
    roots.append(Path(system_drive + "\\") / "MaestroLauncher-paths")
    return [root for root in roots if _usable(str(root))]


def _strip_prefix(text: str) -> str:
    for prefix in ("\\\\?\\", "\\??\\"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def _is_junction(path: Path) -> bool:
    return os.path.lexists(path) and (path.is_junction() or path.is_symlink())


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(_strip_prefix(a))) == os.path.normcase(
        os.path.normpath(_strip_prefix(b))
    )


def _create_junction(target: str, link: str) -> None:
    """Make ``link`` a junction to ``target``. No admin rights needed."""
    import _winapi  # CPython's own; what os/test.support use for junctions

    _winapi.CreateJunction(target, link)


def _junction_in(root: Path, target: Path) -> Optional[Path]:
    """A junction under ``root`` pointing at ``target``, made or repaired as
    needed, or None if this root cannot hold one."""
    key = os.path.normcase(os.path.normpath(str(target)))
    link = root / hashlib.sha1(key.encode("utf-8")).hexdigest()[:_HASH_LENGTH]
    try:
        root.mkdir(parents=True, exist_ok=True)
        if _is_junction(link):
            if _same_path(os.readlink(link), str(target)) and link.is_dir():
                return link
            # Dangling or pointing elsewhere. rmdir removes the link itself and
            # never anything it points at.
            os.rmdir(link)
        elif os.path.lexists(link):
            return None  # a real file or folder in the way: not ours to touch
        try:
            _create_junction(str(target), str(link))
        except FileExistsError:
            pass  # another launch made it first; checked below
        if _is_junction(link) and _same_path(os.readlink(link), str(target)) and link.is_dir():
            return link
    except OSError:
        pass
    return None


def _split_at_last_unencodable(path: Path) -> tuple[Path, list[str]]:
    """``(folder, rest)``: the prefix ending in the last component Java cannot
    read, and the readable components after it."""
    parts = list(path.parts)
    last = max(i for i, part in enumerate(parts) if not _usable(part))
    return Path(*parts[: last + 1]), parts[last + 1:]


def java_safe_path(path: Path | str, advice: str = DEFAULT_ADVICE) -> str:
    """``path`` as a string Java can be given on its command line.

    Unchanged if the ANSI code page can carry it (and always off Windows).
    Otherwise the same location reached through a plain-named junction to the
    last folder in it Java cannot read, e.g. ``C:\\Users\\Ανδρέας\\AppData\\...``
    becomes ``C:\\ProgramData\\MaestroLauncher\\paths\\<hash>\\AppData\\...``.
    Pass an absolute path; that folder must already exist.

    Raises :class:`JavaPathError` if no junction could be set up.
    """
    text = os.fspath(path)
    if sys.platform != "win32" or _usable(text):
        return text

    folder, rest = _split_at_last_unencodable(Path(text))
    if folder.is_dir():
        for root in link_roots():
            link = _junction_in(root, folder)
            if link is not None:
                candidate = os.path.join(str(link), *rest)
                if _usable(candidate):
                    return candidate
    raise JavaPathError(text, folder.name or str(folder), LINKS_BLOCKED if redirection_guarded() else advice)


def _user_tag() -> str:
    """A short ASCII tag for the current Windows user, stable across runs."""
    import hashlib

    who = os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")
    return hashlib.sha1(who.encode("utf-8")).hexdigest()[:8]


def java_temp_directory(advice: str = DEFAULT_ADVICE) -> str:
    """A plain-ASCII folder for Java's temporary files (``<links root>\\tmp``).

    A real folder, not a junction, so canonicalizing it cannot bring back a
    non-ASCII name. Raises :class:`JavaPathError` if none can be made.
    """
    # One per Windows user: a folder another account created under ProgramData
    # is read-only to everyone else, and natives have to be written here.
    name = f"{TEMP_DIRNAME}-{_user_tag()}"
    for root in link_roots():
        folder = root / name
        try:
            if _is_junction(folder):
                continue
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / f".write-test-{os.getpid()}"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError:
            continue
        return str(folder)
    roots = link_roots()
    where = str(roots[0] / name) if roots else os.environ.get("TEMP", "TEMP")
    raise JavaPathError(where, TEMP_DIRNAME, advice)
