"""Every text the launcher can show, read from its own source.

    python scripts/language_texts.py          what each language file misses, or no longer needs
    python scripts/language_texts.py --write  also bring en.json up to date

en.json is the list to translate: copy it to i18n/<code>.json, translate the
right-hand sides, keep the {names in braces}, and set "@name".
"""

from __future__ import annotations

import ast
import itertools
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
_SENTENCE = re.compile(r"^[A-Z“(←][a-z’']+(?:$|[ .,:…—-].*)|[a-z]{2,} [a-z]+ [a-z]{2,}|[a-z]{3,}[.:…]? $|^ [a-z]{3,}|^[A-Z]{3,}(?: [A-Z]{3,}|[.…])", re.S)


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


# ---------------------------------------------------------------- Python's own

# Not shown to the player: what goes into a report, to Discord, or only to the log.
_QUIET_FILES = {"logbundle.py", "discord.py", "connections.py", "idle.py", "migration.py"}
_QUIET = re.compile(r"^(?:Sound engine started|Preferred DropEffect|DPAPI|MaestroLauncher/|\\\[|<!doctype|Incompatible mods found!|"
                    r"Could not create the Java Virtual|Unrecognized VM|Error occurred during init|Unknown NBT|Frontend missing|"
                    r"Refusing to |Unknown sort|Cannot cache|GetExtended|Signed in, but the login was not|"
                    r"_minecraft|OpenAL|MessageBoxW|No saved refresh|.*PLAN\.md|level\.dat|\{folder\} - )", re.S)
# Single words and parts of sentences, which nothing sets apart from ordinary code.
_SHORT = {
    "accounts.py": ("this account",),
    "api_extra.py": ("pick a version beside Play first, then import again.", "{count} updated", "{count} up to date", "{count} failed"),
    "api_friends.py": ("this player",),
    "api_instances.py": ("Your shared worlds and packs are still there.", "Pictures (*.png;*.jpg;*.jpeg)"),
    "api_play.py": ("while starting", "{count} skipped"), "api_support.py": ("Notes",), "app.py": ("Images (*.png;*.jpg;*.jpeg)",),
    "auth.py": ("finishing the sign in", "renewing the saved login", "your account"),
    "browse.py": ("Wiki",),
    "crashhelp.py": ("a mod", "another mod"),
    "dependencies.py": ("it asks for a mod Modrinth no longer has",),
    "friends.py": ("a server",),
    "imports.py": ("does not exist", "has an unusable filename", "is an empty zip", "would land outside the game folder",
                   "is not a mod jar, resource pack or shader pack, so there is nowhere obvious to put it",
                   "could not be checked. {reason}", "could not be copied. {reason}", "could not be opened. {reason}",
                   "is corrupt and cannot be read ({exc})", "already exists in {name}/ with different contents",
                   "is not a readable zip file -- it may be truncated or corrupt ({exc})"),
    "installer.py": ("no build for Minecraft {minecraft_version}",), "storage.py": ("Worlds", "Logs"), "tray.py": ("Open", "Quit"),
    "preflight.py": (
        "Memory", "Game files", "drive {rstrip}", "Disk space", "the wrong size", "did not report a version", "and {count} more",
        "could not be started ({strerror})", "did not answer within {timeout} seconds", "exited with code {returncode}",
        "the game file {name} is {jar_problem}", "the sound and texture index is {why}", "the {kind} loader is {loader_problem}",
        "the version file for Minecraft {parent_id} is {why}", "the version file for {jar_id} is {why}",
        "the version file for {profile_id} is {why}", "the {kind} version file does not list the {kind} loader"), "modmanager.py": (
        "Cancelled", "it is in use -- close Minecraft first, then try again", "it is no longer in the mods folder",
        "a different file named '{new_name}' is already in the mods folder", "couldn't move the old file aside. {reason}",
        "couldn't put the new file in place. {reason}"),
    "mods.py": ("Finished", "already present", "already present in Mods", "already present with different contents",
                "built for Minecraft {minecraft}, not {game_version}", "conflicts with {mod_id}",
                "no build for Minecraft {game_version}"),
    "skins.py": ("downloading the skin", "loading your profile", "uploading the skin"),
    "update.py": ("a Windows policy blocked it", "access was denied -- usually antivirus", "antivirus flagged it",
                  "the downloaded file disappeared -- usually antivirus quarantining it"),
}


# Put together from parts, or said by minecraft-launcher-lib while it installs.
_COMPOSED = {
    "{shown} is online", "{shown} are online", "{total} result(s).", "Ready to play.",
    "'{project}' has no version for {wanted} yet, only betas",
    "Download Libraries", "Download Assets", "Install java runtime", "Running fabric installer", "Running quilt installer",
    "Running installer", "Running processor {name}", "Download {name}", "Installation complete",
}
# A verb and a name, which is too little for _sentences to take it for a text.
_DOING = re.compile(r"(?:Added|Checked|Checking|Copying|Downloading|Importing|Installed|Installing|Playing|Removed|Repairing|Starting|Updating) \{")


def _pieces(node: ast.AST) -> list[list] | None:
    """Each way ``node`` can read, as its fixed texts and the expressions between them."""
    if isinstance(node, ast.Constant):
        return [[node.value]] if isinstance(node.value, str) else None
    if isinstance(node, ast.FormattedValue):
        return _pieces(node.value) or [[node.value]]
    if isinstance(node, ast.IfExp):
        yes, no = _pieces(node.body), _pieces(node.orelse)
        return yes + no if yes and no else None
    if isinstance(node, ast.JoinedStr):
        every = [_pieces(value) or [[value]] for value in node.values]
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _pieces(node.left), _pieces(node.right)
        if left is None and right is None:
            return None
        every = [left or [[node.left]], right or [[node.right]]]
    else:
        return None
    return [list(itertools.chain(*choice)) for choice in itertools.product(*every)]


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id.strip("_").lower()
    if isinstance(node, ast.Attribute):
        return node.attr.strip("_").lower()
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "explain":
            return "reason"
        if isinstance(node.func, ast.Name) and node.func.id == "len":
            return "count"
        if node.args and not (isinstance(node.func, ast.Attribute) and node.func.attr not in ("join", "label")):
            return _name(node.args[0])
        return _name(node.func)
    if isinstance(node, (ast.BoolOp,)):
        return _name(node.values[0])
    if isinstance(node, ast.Subscript):
        return _name(node.value)
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        return _name(node.generators[0].iter)
    if isinstance(node, ast.BinOp):
        return _name(node.left)
    return "value"


def _sentences(node: ast.AST, found: set[str], short: tuple[str, ...]) -> None:
    for pieces in _pieces(node) or ():
        text, names = "", {}
        for piece in pieces:
            if isinstance(piece, str):
                text += piece
                continue
            shown, name = ast.dump(piece), _name(piece)
            for number in itertools.count(1):
                label = name if number == 1 else f"{name}{number}"
                if names.setdefault(label, shown) == shown:
                    break
            text += "{" + label + "}"
        fixed = re.sub(r"\{\w+\}", "", text)
        if re.search(r"[A-Za-z]{2,}[’']?[a-z]* [a-zA-Z’']|[A-Za-z]{3,}(?:\.\.\.|…|\.$)", fixed) and not re.match(r"[ .(]*[a-z]", text) \
                or re.match(r"\{\w+\}(?:'s?)? ?[^ ]* ?[a-z]{2,}", text) and " " in fixed.strip() + text[-1:] and re.search(r"[a-z]{3}", fixed) \
                or _DOING.match(text) or text.strip() in short:
            found.add(text.strip().removeprefix(". "))  # The end of the text it is added to.


def _read_python(node: ast.AST, found: set[str], short: tuple[str, ...]) -> None:
    body = getattr(node, "body", None)
    if isinstance(body, list) and body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        node.body = body[1:]  # the docstring
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
            and node.func.value.id in ("LOG", "re", "logging"):
        return
    if isinstance(node, (ast.Constant, ast.JoinedStr, ast.IfExp, ast.BinOp)) and _pieces(node):
        _sentences(node, found, short)
        inside = [value.value for value in ast.walk(node) if isinstance(value, ast.FormattedValue)]
        for value in inside:
            if not _pieces(value):
                _read_python(value, found, short)
        return
    for child in ast.iter_child_nodes(node):
        _read_python(child, found, short)


def python_texts() -> set[str]:
    """What core and gui_web can say. Text between braces is filled in when it is said."""
    found: set[str] = set()
    for path in [*(ROOT / "core").glob("*.py"), *(ROOT / "gui_web").glob("*.py")]:
        if path.name in _QUIET_FILES:
            continue
        own: set[str] = set()
        _read_python(ast.parse(path.read_text(encoding="utf-8")), own, _SHORT.get(path.name, ()))
        found |= {text for text in own if not _QUIET.search(text)}
    return (found | _COMPOSED) - SAME


def texts() -> set[str]:
    return page_texts() | python_texts()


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
