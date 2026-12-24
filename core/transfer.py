"""Copying many files into a folder nobody sees yet: with progress, a way to stop, and no links followed."""

from __future__ import annotations

import os
import re
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from core import loaders
from core.installer import Progress, ProgressCallback
from core.instances import InstanceError

_CHUNK = 1024 * 1024
_RELEASE = re.compile(r"\d+(?:\.\d+)+")
# Account switcher mods keep logins in config.
_LOGIN = re.compile(r".*account.*|ias(x|_.*)?(\.json)?", re.IGNORECASE)
_LINKS = (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)


class TransferCancelled(InstanceError):
    """The player stopped it."""


@dataclass(frozen=True)
class File:
    path: Path
    name: str  # where it goes, with forward slashes
    size: int
    modified: int


def stop_if(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise TransferCancelled("Cancelled. Nothing was changed.")


def compare(one: str, other: str) -> Optional[int]:
    """-1, 0 or 1 for two Minecraft releases; None when a snapshot makes that a guess."""
    if one == other:
        return 0
    if not _RELEASE.fullmatch(one) or not _RELEASE.fullmatch(other):
        return None
    a, b = loaders.order(one), loaders.order(other)
    return (a > b) - (a < b)


def long(path: Path) -> Path:
    """The same path without Windows' limit of 260 characters, which most PCs still have. Java writes past it."""
    text = os.path.abspath(path)
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return Path(text)
    return Path("\\\\?\\UNC" + text[1:] if text.startswith("\\\\") else "\\\\?\\" + text)


def holds_login(path: Path) -> bool:
    """Whether ``path``, relative to an instance, is an account switcher's. Those stay where they are."""
    return path.parts[0].casefold() == "config" and any(_LOGIN.fullmatch(part) for part in path.parts[1:])


def is_link(path: Path) -> bool:
    """A symlink or junction. Not a file OneDrive keeps online: that one can simply be read."""
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in _LINKS


def scan(
    root: Path, names: Iterable[str], skip: Callable[[Path], bool] = lambda path: False,
) -> tuple[list[File], list[str]]:
    """The files under ``names`` of ``root``, and the links among them, which are left out.

    ``skip`` gets each path relative to ``root``.
    """
    files, links, root = [], [], long(root)
    stack = [root / name for name in names]
    while stack:
        path = stack.pop()
        relative = path.relative_to(root)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if skip(relative):
            continue
        if is_link(path):
            links.append(relative.as_posix())
        elif stat.S_ISDIR(info.st_mode):
            stack.extend(path.iterdir())
        elif stat.S_ISREG(info.st_mode):
            files.append(File(path, relative.as_posix(), info.st_size, info.st_mtime_ns))
    return sorted(files, key=lambda file: file.name), sorted(links)


def copy(
    files: Iterable[File], folder: Path, status: str = "", on_progress: Optional[ProgressCallback] = None,
    cancel: Optional[threading.Event] = None,
) -> None:
    """Copy into ``folder``. A file that is there already is written over."""
    files, folder = list(files), long(folder)
    done, total = 0, sum(file.size for file in files)
    for file in files:
        stop_if(cancel)
        target = folder / file.name
        target.parent.mkdir(parents=True, exist_ok=True)
        with file.path.open("rb") as source, target.open("wb") as output:
            while chunk := source.read(_CHUNK):
                stop_if(cancel)
                output.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(Progress(status, min(done, total), total, unit="bytes"))
