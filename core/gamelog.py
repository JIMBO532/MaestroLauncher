"""The game's log for somebody watching it: new lines as they come, each with its level, without secrets."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Iterable, Optional

from core import launch, logbundle

LINES_KEPT = 5000
BYTES_AT_ONCE = 1024 * 1024  # a game that logs every frame writes more than anyone reads
LINE_LIMIT = 2000
LOOKED_THROUGH = 64 * 1024 * 1024  # of a part that is skipped, for server addresses to hide

# [12:51:39] [Render thread/INFO]: … and Forge's [25Dec2026 12:51:39.123] [main/INFO] [net.minecraft…]: …
_HEAD = re.compile(r"\[(?:\S+ )?\d\d:\d\d:\d\d(?:[.,]\d+)?\] \[[^\]\n]*/(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\]")
_COLOUR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# Java itself, which writes no head.
_JAVA_ERROR = re.compile(r"Exception in thread |# A fatal error has been detected|Error: |Error occurred during initialization")
_JAVA_WARNING = re.compile(r"(?:OpenJDK|Java HotSpot).* warning: |WARNING: ")
_LEVELS = {"WARN": "warn", "ERROR": "error", "FATAL": "error"}


@dataclass(frozen=True)
class Line:
    level: str  # "info", "warn" or "error"
    text: str
    head: bool  # False for the rest of the line above it, such as a stack trace


@dataclass(frozen=True)
class News:
    lines: tuple[Line, ...]
    skipped: bool  # there was more in between than is worth showing


def newest(directory: Path) -> Optional[Path]:
    """The log of the last launch from this game folder."""
    found = []
    try:
        for path in (directory / launch.LOG_DIRNAME).glob("*.log"):
            found.append((path.stat().st_mtime, path))
    except OSError:
        pass  # What is there already will do.
    return max(found)[1] if found else None


class Reader:
    """Follows one log. ``read`` gives what is new, whole lines only while the game may still be writing one."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._position = 0
        self._rest = b""
        self._level = "info"
        self._servers: set[str] = set()  # once named by "Connecting to", hidden from then on

    def read(self, secrets: Iterable[str] = (), *, finished: bool = False) -> News:
        """``finished``: the game was gone before this call, so the last line is whole too."""
        skipped = False
        try:
            with self.path.open("rb") as handle:
                size = handle.seek(0, 2)
                if size < self._position:  # Not a file the launcher makes, but no reason to stay silent.
                    self._position, self._rest = 0, b""
                if size - self._position > BYTES_AT_ONCE:
                    skipped = True
                    self._look_for_servers(handle, size - BYTES_AT_ONCE)
                    self._position, self._rest, self._level = size - BYTES_AT_ONCE, b"", "info"
                handle.seek(self._position)
                data = handle.read(size - self._position)
        except OSError:
            return News((), False)
        self._position += len(data)
        data = self._rest + data
        if skipped:
            data = data.partition(b"\n")[2]  # Its first line has lost its beginning, and with it what to hide.
        whole, end, self._rest = data.rpartition(b"\n")
        if self._rest and (finished or len(self._rest) > BYTES_AT_ONCE):
            whole, self._rest = whole + end + self._rest, b""
        if not whole:
            return News((), skipped)
        text = logbundle.redact(_COLOUR.sub("", whole.decode("utf-8", errors="replace")), secrets, servers=self._servers)
        lines = [self._line(line) for line in text.replace("\r", "").split("\n")]
        return News(tuple(lines[-LINES_KEPT:]), skipped or len(lines) > LINES_KEPT)

    def _look_for_servers(self, handle: IO[bytes], end: int) -> None:
        """The part nobody sees can name the server that a later line names again."""
        handle.seek(self._position)
        left = min(end - self._position, LOOKED_THROUGH)
        while left > 0 and (line := handle.readline(BYTES_AT_ONCE)):
            left -= len(line)
            if b"Connecting to " in line or b"--quickPlayMultiplayer" in line or b"--server" in line:
                logbundle.redact(line.decode("utf-8", errors="replace"), servers=self._servers)

    def _line(self, text: str) -> Line:
        match = _HEAD.match(text)
        own = (_LEVELS.get(match[1], "info") if match else "error" if _JAVA_ERROR.match(text)
               else "warn" if _JAVA_WARNING.match(text) else None)
        if own:
            self._level = own
        return Line(self._level, text if len(text) <= LINE_LIMIT else text[:LINE_LIMIT] + "…", own is not None)
