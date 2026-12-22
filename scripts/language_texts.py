"""Every text the launcher can show, read from its own source.

    python scripts/language_texts.py          what each language file misses, or no longer needs
    python scripts/language_texts.py --write  also bring en.json up to date

en.json is the list to translate: copy it to i18n/<code>.json, translate the
right-hand sides, keep the {names in braces}, and set "@name".
"""

from __future__ import annotations

import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "gui_web" / "web"
WORDS = WEB / "i18n"

# Names and formats, the same in every language.
SAME = frozenset({
    "MaestroLauncher", "Minecraft", "Vanilla", "Fabric", "Optimized", "Fabric · Optimized", "Quilt", "Forge", "NeoForge",
    "Modrinth", "MF-ABCDE-12345",
})

_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|/\*.*?\*/)|(?P<string>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
    r"""|(?P<regex>(?<=[(,=:!&|?{};+\n ])/(?![/*\s])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[gimsuy]*)|(?P<name>[\w$.]+)|(?P<mark>\S)""",
    re.S)
_ATTRIBUTES = ("aria-label", "title", "placeholder", "alt")
_SENTENCE = re.compile(r"^[A-Z“(←][a-z’']+(?:$|[ .,:…—-].*)|[a-z]{2,} [a-z]+ [a-z]{2,}|[a-z]{3,}[.:…]? $|^ [a-z]{3,}", re.S)


def _value(literal: str) -> str:
    return json.loads('"' + re.sub(r"\\'", "'", literal[1:-1]).replace('"', '\\"').replace('\\\\"', '\\"') + '"')


def script_texts(source: str) -> tuple[set[str], list[str]]:
    """The texts given to ``t(...)``, and those that look like a text but are not."""
    found: set[str] = set()
    bare: list[str] = []
    # Each open bracket: whether it is t's, and whether its first argument is still being read.
    open_brackets: list[list[bool]] = []
    before = ""
    for token in _TOKEN.finditer(source):
        kind, text = token.lastgroup, token.group()
        if kind in ("comment", "regex"):
            continue
        if text in ("(", "[", "{"):
            open_brackets.append([text == "(" and before == "t", True, before == "console.log"])
        elif text in (")", "]", "}"):
            if open_brackets:
                open_brackets.pop()
        elif text == "," and open_brackets:
            open_brackets[-1][1] = False
        elif kind == "string":
            value = _value(text)
            if open_brackets and open_brackets[-1][0] and open_brackets[-1][1]:
                found.add(value)
            elif _SENTENCE.search(value) and value not in SAME and not any(entry[2] for entry in open_brackets):
                bare.append(value)
        before = text
    return found, bare


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()
        self._quiet = 0
        self._text = ""

    def _finish(self) -> None:
        text = re.sub(r"\s+", " ", self._text).strip()
        self._text = ""
        if re.search(r"[A-Za-z]", text) and text not in SAME:
            self.found.add(text)

    def handle_starttag(self, tag, attrs):
        self._finish()
        self._quiet += tag in ("script", "style", "head", "title")
        for name, value in attrs:
            if name in _ATTRIBUTES and value and re.search(r"[A-Za-z]", value) and value not in SAME:
                self.found.add(value)

    def handle_endtag(self, tag):
        self._finish()
        self._quiet -= tag in ("script", "style", "head", "title")

    def handle_data(self, data):
        if not self._quiet:
            self._text += data


def page_texts() -> set[str]:
    page = _Page()
    page.feed((WEB / "index.html").read_text(encoding="utf-8"))
    found = page.found
    for script in WEB.glob("*.js"):
        if script.name != "i18n.js":
            found |= script_texts(script.read_text(encoding="utf-8"))[0]
    return found - SAME


def bare_texts() -> list[str]:
    """What looks like a text in a script but does not go through ``t``."""
    return [f"{script.name}: {text}" for script in sorted(WEB.glob("*.js")) if script.name != "i18n.js"
            for text in script_texts(script.read_text(encoding="utf-8"))[1]]


def texts() -> set[str]:
    return page_texts()


def read(code: str) -> dict[str, str]:
    return json.loads((WORDS / f"{code}.json").read_text(encoding="utf-8"))


def main() -> int:
    wanted = texts()
    if "--write" in sys.argv:
        content = {"@name": "English", **{text: text for text in sorted(wanted, key=lambda text: (text.casefold(), text))}}
        (WORDS / "en.json").write_text(json.dumps(content, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for path in sorted(WORDS.glob("*.json")):
        words = set(read(path.stem)) - {"@name"}
        print(f"{path.stem}: {len(words)} texts")
        for text in sorted(wanted - words):
            print("  missing:", text)
        for text in sorted(words - wanted):
            print("  not used:", text)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
