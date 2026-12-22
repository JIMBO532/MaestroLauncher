"""The launcher's language: which one is chosen, and its words.

``web/i18n/<code>.json`` maps each English text to its translation. ``@name`` is
what the language calls itself. A new file there is a new language; no code
changes. A text without a translation stays English.
"""

from __future__ import annotations

import ctypes
import json
import locale
import logging
import re
from pathlib import Path

LOG = logging.getLogger("maestro.language")

ENGLISH = "en"
NAME = "@name"
SETTING = "language"

_CODE_RE = re.compile(r"\A[a-z]{2,3}(-[A-Za-z]{2,4})?\Z")


def _read(folder: Path, code: str) -> dict[str, str]:
    try:
        words = json.loads((folder / f"{code}.json").read_text(encoding="utf-8"))
        return {key: value for key, value in words.items() if isinstance(value, str)}
    except (OSError, ValueError, AttributeError) as exc:
        LOG.warning("The language file %s could not be read: %s", code, exc)
        return {}


class Language:
    """The chosen language."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.code = ENGLISH

    def available(self) -> list[dict[str, str]]:
        """Every language there is a file for, by what it calls itself; English first."""
        codes = sorted(path.stem for path in self._folder.glob("*.json") if _CODE_RE.match(path.stem))
        found = [{"code": code, "name": _read(self._folder, code).get(NAME, code)} for code in codes]
        return sorted(found, key=lambda entry: (entry["code"] != ENGLISH, entry["name"]))

    def has(self, code: object) -> bool:
        return isinstance(code, str) and bool(_CODE_RE.match(code)) and (self._folder / f"{code}.json").is_file()

    def use(self, code: object) -> str:
        """Switch to ``code``; English when there is no such language."""
        self.code = str(code) if self.has(code) else ENGLISH
        return self.code


def of_windows() -> str:
    """The language Windows itself is shown in, such as ``el``."""
    try:
        name = locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), "")
    except AttributeError:
        return ENGLISH
    return name.split("_")[0] or ENGLISH
