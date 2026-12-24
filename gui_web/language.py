"""The launcher's language: which one is chosen, and its words.

``web/i18n/<code>.json`` maps each English text to its translation. ``@name`` is
what the language calls itself. A new file there is a new language; no code
changes. A text without a translation stays English.

Python writes its messages, and the log, in English. They are translated on
their way to the player: a finished message is matched against the texts in the
file, whose ``{holes}`` then take the same values.
"""

from __future__ import annotations

import ctypes
import functools
import inspect
import json
import locale
import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional

LOG = logging.getLogger("maestro.language")

ENGLISH = "en"
NAME = "@name"
SETTING = "language"

# What of an answer to the page is a message. Everything else is a name, a code or a number.
_SAID = {"activity", "detail", "error", "heading", "label", "message", "note", "offlineMessage", "reason", "side", "summary",
         "text", "usedBy", "warning", "why", "problem"}
_SAID_LISTS = {"errors", "failed", "items", "notes", "warnings"}

_SPOKEN = {"exc", "reason", "error", "why"}  # Holes for whole messages, which are translated in place.
_NUMBERS = {"count", "checked", "repaired", "online", "total"}
_HOLE = re.compile(r"\{(\w+)\}")
_BREAK = re.compile(r"(\n+|(?<=[.!?…])\s+|; |, | \(|\)|: |\.\Z)")
_NEXT_SENTENCE = re.compile(r"(?<!\b[A-Z][a-z])[.!?…]\s+[^\W_]")  # Not after "Mr."
_CODE_RE = re.compile(r"\A[a-z]{2,3}(-[A-Za-z]{2,4})?\Z")


def _read(folder: Path, code: str) -> dict[str, str]:
    try:
        words = json.loads((folder / f"{code}.json").read_text(encoding="utf-8"))
        return {key: value for key, value in words.items() if isinstance(value, str)}
    except (OSError, ValueError, AttributeError) as exc:
        LOG.warning("The language file %s could not be read: %s", code, exc)
        return {}


def _words(text: str) -> int:
    """How much of a text it is. Part of a sentence, such as "a mod", counts for more than a name of the same length."""
    return len(re.findall(r"[^\W\d_]{2,}", text)) + text[:1].islower()


class _Template:
    """One text with holes, able to recognise itself when they are filled in."""

    def __init__(self, text: str, translation: str) -> None:
        self.translation = translation
        fixed = _HOLE.split(text)[::2]
        self.weight = sum(map(len, fixed))
        self.words = _words(" ".join(fixed)) + ("{count}" in text or "{freed}" in text)  # A number says that it is no name.
        self.anchor = max(fixed, key=len)
        pattern, seen = "", set()
        for index, piece in enumerate(_HOLE.split(text)):
            if index % 2 == 0:
                pattern += re.escape(piece)
            elif piece in seen:
                pattern += f"(?P={piece})"
            else:
                seen.add(piece)
                pattern += f"(?P<{piece}>" + (r"[\d.,]+)" if piece in _NUMBERS else ".+?)")
        self._pattern = re.compile(pattern, re.S)
        self._last = seen and _HOLE.split(text)[-2] if not fixed[-1] else ""

    def values(self, message: str, strict: bool = True) -> Optional[dict[str, str]]:
        """What is in the holes. ``strict``: only one at the very end, or one for a message, can hold more than a part of a sentence."""
        found = self._pattern.fullmatch(message) if self.anchor in message else None
        if not found or strict and any(name != self._last and name not in _SPOKEN and _NEXT_SENTENCE.search(value)
                                       for name, value in found.groupdict().items()):
            return None
        return found.groupdict()


class Language:
    """The chosen language."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._load(ENGLISH)

    def _load(self, code: str) -> None:
        self.code = code
        self._exact = {} if code == ENGLISH else _read(self._folder, code)
        self._templates = sorted((_Template(text, said) for text, said in self._exact.items() if _HOLE.search(text)),
                                 key=lambda template: -template.weight)
        self._say = functools.lru_cache(maxsize=2000)(self._message)

    def available(self) -> list[dict[str, str]]:
        """Every language there is a file for, by what it calls itself; English first."""
        codes = sorted(path.stem for path in self._folder.glob("*.json") if _CODE_RE.match(path.stem))
        found = [{"code": code, "name": _read(self._folder, code).get(NAME, code)} for code in codes]
        return sorted(found, key=lambda entry: (entry["code"] != ENGLISH, entry["name"]))

    def has(self, code: object) -> bool:
        return isinstance(code, str) and bool(_CODE_RE.match(code)) and (self._folder / f"{code}.json").is_file()

    def use(self, code: object) -> str:
        """Switch to ``code``; English when there is no such language."""
        self._load(str(code) if self.has(code) else ENGLISH)
        return self.code

    def text(self, message: str) -> str:
        """``message`` in the chosen language, as far as it is known. English comes back as it is."""
        return message if self.code == ENGLISH else self._say(message)

    def payload(self, value: Any) -> Any:
        """What goes to the page, with its messages translated. Names and codes stay as they are."""
        if self.code == ENGLISH:
            return value
        return self.text(value) if isinstance(value, str) else self._inside(value)

    def _inside(self, value: Any) -> Any:
        if isinstance(value, (list, tuple)):
            return [self._inside(entry) for entry in value]
        if not isinstance(value, dict) or "spans" in value:  # A mod's own description.
            return value
        result = {}
        for key, entry in value.items():
            said = key in _SAID or key == "title" and ("sections" in value or "fix" in value) or key == "status" and "percent" in value
            if said and isinstance(entry, str):
                entry = self.text(entry)
            elif key in _SAID_LISTS and isinstance(entry, (list, tuple)):
                entry = [self._part(item) if isinstance(item, str) else self._inside(item) for item in entry]
            else:
                entry = self._inside(entry)
            result[key] = entry
        return result

    def _known(self, message: str, least: int, strict: bool = True) -> Optional[str]:
        """The translation of ``message`` as a whole, from a text with at least ``least`` words of its own."""
        if message in self._exact and _words(message) >= least:
            return self._exact[message]
        for template in self._templates:
            if template.words < least:
                continue
            values = template.values(message, strict)
            if values is not None:
                return _HOLE.sub(lambda hole: self._part(values[hole[1]]), template.translation)
        return None

    def _part(self, value: str) -> str:
        """What fills a hole or a list. One word is a name, never a text."""
        return self._message(value, least=2) if " " in value else value

    def _message(self, message: str, least: int = 1) -> str:
        inside = message.strip()
        if not inside:
            return message
        whole = self._known(inside, least)
        if whole is not None:
            return message.replace(inside, whole)
        parts = self._parts(message)
        if parts != message:
            return parts
        whole = self._known(inside, least, strict=False)  # A name such as "Mr. Lamp" looks like two sentences.
        return message if whole is None else message.replace(inside, whole)

    def _parts(self, message: str) -> str:
        """Several texts one after the other: the longest known stretch each time."""
        pieces = _BREAK.split(message)
        if len(pieces) == 1 or len(pieces) > 80:
            return message
        result, start = "", 0
        while start < len(pieces):
            for end in range(len(pieces), start, -2):
                stretch = "".join(pieces[start:end])
                if start == 0 and end == len(pieces):
                    continue
                known = self._known(stretch, 2) if " " in stretch else None
                if known is None and stretch.endswith(".") and " " in stretch:
                    known = self._known(stretch[:-1], 2)
                    known = known and known + "."
                if known is None and end < len(pieces) and pieces[end] == ")" and " " in stretch:
                    known = self._known(stretch + ")", 2)
                    end, stretch = (end + 1, stretch) if known else (end, stretch)
                if known is not None:
                    result += known
                    break
            else:
                end = start + 1
                result += pieces[start]
            result += pieces[end] if end < len(pieces) else ""
            start = end + 1
        return result

    def spoken(self, api: object) -> object:
        """``api`` as the page sees it: the same calls, answering in the chosen language."""
        def answering(call: Callable[..., Any]) -> Callable[..., Any]:
            def answer(_self: object, *args: Any) -> Any:
                return self.payload(call(*args))

            own = inspect.signature(call)  # pywebview reads the names of the parameters.
            answer.__signature__ = own.replace(  # type: ignore[attr-defined]
                parameters=[inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD), *own.parameters.values()])
            answer.__name__, answer.__doc__ = call.__name__, call.__doc__
            return answer

        calls = {name: getattr(api, name) for name in dir(type(api)) if not name.startswith("_")}
        return type("PageApi", (), {name: answering(call) for name, call in calls.items() if inspect.ismethod(call)})()


def of_windows() -> str:
    """The language Windows itself is shown in, such as ``el``."""
    try:
        name = locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), "")
    except AttributeError:
        return ENGLISH
    return name.split("_")[0] or ENGLISH
