"""Desktop shortcuts that start one instance.

Written through Windows' own shell link object. Nothing goes through a command
line or a script on the way, so a name can hold any character.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Iterator, Optional

from core import disk

ARGUMENT = "--instance"
_NAMED = re.compile(r"instance:[0-9a-f]{32}")
_PACK = re.compile(r"pack:[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.IGNORECASE)


class ShortcutError(RuntimeError):
    """Plain words."""


def is_instance_id(value: object) -> bool:
    """The only thing a shortcut may ask for: an ID, never a path or an option."""
    return isinstance(value, str) and ".." not in value and bool(_NAMED.fullmatch(value) or _PACK.fullmatch(value))


def requested(arguments: list[str]) -> Optional[str]:
    """The instance a start was asked for, from the command line. Anything else is ignored."""
    if len(arguments) == 2 and arguments[0] == ARGUMENT and is_instance_id(arguments[1]):
        return arguments[1]
    return None


def file_name(name: str) -> str:
    clean = _FORBIDDEN.sub("_", name).strip(" .")[:80].rstrip(" .")
    return "Minecraft" if not clean or _RESERVED.fullmatch(clean) else clean


# -- COM -----------------------------------------------------------------------------

_LINK = uuid.UUID("00021401-0000-0000-C000-000000000046")
_SHELL_LINK_W = uuid.UUID("000214F9-0000-0000-C000-000000000046")
_PERSIST_FILE = uuid.UUID("0000010b-0000-0000-C000-000000000046")
_DESKTOP = uuid.UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")
_CHANGED_MODE = -2147417850  # COM is already set up on this thread, in another mode. That is fine.


def _call(pointer: ctypes.c_void_p, slot: int, kinds: tuple, *values) -> None:
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    method = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *kinds)(table[slot])
    method(pointer, *values)  # Raises OSError on failure.


def _release(pointer: ctypes.c_void_p) -> None:
    if pointer:
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(pointer)


@contextlib.contextmanager
def _shell_link() -> Iterator[tuple[ctypes.c_void_p, ctypes.c_void_p]]:
    """(IShellLinkW, its IPersistFile)"""
    if sys.platform != "win32":
        raise ShortcutError("Desktop shortcuts need Windows.")
    ole32 = ctypes.WinDLL("ole32")
    started = ole32.CoInitializeEx(None, 2)
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole32.CoCreateInstance.restype = ctypes.HRESULT
        ole32.CoCreateInstance.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_char_p, ctypes.c_void_p]
        ole32.CoCreateInstance(_LINK.bytes_le, None, 1, _SHELL_LINK_W.bytes_le, ctypes.byref(link))
        _call(link, 0, (ctypes.c_char_p, ctypes.c_void_p), _PERSIST_FILE.bytes_le, ctypes.byref(file))
        yield link, file
    finally:
        _release(file)
        _release(link)
        if started >= 0 and started != _CHANGED_MODE:
            ole32.CoUninitialize()


def _write(path: Path, target: Path, arguments: str, folder: Path, description: str, icon: Optional[Path]) -> None:
    text = (ctypes.c_wchar_p,)
    with _shell_link() as (link, file):
        _call(link, 20, text, str(target))
        _call(link, 11, text, arguments)
        _call(link, 9, text, str(folder))
        _call(link, 7, text, description)
        _call(link, 17, (ctypes.c_wchar_p, ctypes.c_int), str(icon or target), 0)
        _call(file, 6, (ctypes.c_wchar_p, ctypes.c_int), str(path), 1)


def read(path: Path) -> tuple[str, str]:
    """(target, arguments) of a shortcut."""
    target, arguments = ctypes.create_unicode_buffer(1024), ctypes.create_unicode_buffer(1024)
    with _shell_link() as (link, file):
        _call(file, 5, (ctypes.c_wchar_p, ctypes.c_ulong), str(path), 0)
        _call(link, 3, (ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong), target, 1024, None, 0)
        _call(link, 10, (ctypes.c_wchar_p, ctypes.c_int), arguments, 1024)
    return target.value, arguments.value


def desktop() -> Path:
    """The real Desktop, wherever OneDrive or a company policy put it."""
    if sys.platform != "win32":
        raise ShortcutError("Desktop shortcuts need Windows.")
    shell32, ole32 = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")
    found = ctypes.c_wchar_p()
    result = shell32.SHGetKnownFolderPath(ctypes.c_char_p(_DESKTOP.bytes_le), 0, None, ctypes.byref(found))
    try:
        if result != 0 or not found.value:
            raise ShortcutError("Windows did not say where your Desktop is.")
        return Path(found.value)
    finally:
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree(ctypes.cast(found, ctypes.c_void_p))


def launcher_command() -> tuple[Path, list[str]]:
    """How to start this launcher: the installed program, or the source tree with the windowless Python."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable), []
    windowless = Path(sys.executable).with_name("pythonw.exe")
    return (windowless if windowless.is_file() else Path(sys.executable)), [str(Path(__file__).resolve().parents[1] / "main.py")]


def create(name: str, instance_id: str, icon: Optional[Path] = None, folder: Optional[Path] = None) -> Path:
    """Put a shortcut to one instance on the Desktop. An existing file of another kind is never replaced."""
    if not is_instance_id(instance_id):
        raise ShortcutError("Only your own instances and modpacks can have a shortcut.")
    program, before = launcher_command()
    arguments = " ".join([*(f'"{part}"' for part in before), ARGUMENT, instance_id])
    try:
        folder = folder or desktop()
        base = file_name(name)
        for number in range(1, 100):
            path = folder / (f"{base}.lnk" if number == 1 else f"{base} ({number}).lnk")
            if not os.path.lexists(path) or _same(path, arguments):
                _write(path, program, arguments, program.parent, f"Play {name}"[:200], icon if icon and icon.is_file() else None)
                return path
    except OSError as exc:
        raise ShortcutError(f"Could not create the shortcut. {disk.explain(exc)}") from exc
    raise ShortcutError("There are too many shortcuts with that name on your Desktop.")


def _same(path: Path, arguments: str) -> bool:
    try:
        return read(path)[1] == arguments
    except (OSError, ShortcutError):
        return False
