"""What a mod's jar says about itself, whichever loader it was written for.

Fabric reads ``fabric.mod.json``, Quilt ``quilt.mod.json`` (or Fabric's), Forge
``META-INF/mods.toml`` (``mcmod.info`` up to 1.12.2) and NeoForge
``META-INF/neoforge.mods.toml`` (``mods.toml`` in its first versions). They all
come out of here in one shape. No GUI imports allowed here.
"""

from __future__ import annotations

import json
import re
import tomllib
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional

FABRIC, QUILT, OLD_FORGE = "fabric.mod.json", "quilt.mod.json", "mcmod.info"
FORGE, NEOFORGE, PACKED = "META-INF/mods.toml", "META-INF/neoforge.mods.toml", "META-INF/jarjar/metadata.json"
# Where each loader looks, the first one that is there wins.
FILES = {
    "fabric": (FABRIC,), "quilt": (QUILT, FABRIC), "neoforge": (NEOFORGE, FORGE), "forge": (FORGE, OLD_FORGE),
    None: (FABRIC, QUILT, NEOFORGE, FORGE, OLD_FORGE),
}
# The game and the loaders bring these themselves.
BUILT_IN = frozenset({"minecraft", "java", "fabricloader", "fabric-loader", "quilt_loader", "mixinextras",
                      "forge", "neoforge", "fml", "mcp", "javafml"})
MAX_BYTES = 1024 * 1024
BAD_JAR = (OSError, KeyError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error,
           NotImplementedError, RecursionError)
_EVERY = ("", "*", "[0,)", "[0.0,)", "[0.0.0,)")


@dataclass(frozen=True)
class Manifest:
    mod_id: str
    name: str = ""
    version: str = ""
    description: str = ""
    icon: Any = None  # a path in the jar, or {size: path}
    minecraft: str = ""  # "" when it does not name one version
    provides: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    breaks: dict[str, str] = field(default_factory=dict)
    hard_breaks: tuple[str, ...] = ()  # those that can never run beside it
    packed: tuple[str, ...] = ()  # jars inside this one
    client: bool = True
    ranges: dict[str, str] = field(default_factory=dict)  # which versions of what it needs, as its loader writes them


def read(archive: zipfile.ZipFile, loader: Optional[str] = None) -> Manifest:
    """What this jar says to ``loader``, or to any of them. Raises one of BAD_JAR when it says nothing."""
    for name in FILES.get(loader, FILES[None]):
        try:
            info = archive.getinfo(name)
        except KeyError:
            continue
        if info.file_size > MAX_BYTES:
            raise ValueError(name)
        text = archive.read(info).decode("utf-8", errors="replace").removeprefix("\ufeff")
        if name == FABRIC:
            return _fabric(_object(text))
        if name == QUILT:
            return _quilt(_object(text))
        return _old_forge(text) if name == OLD_FORGE else _forge(text, archive)
    raise KeyError("no mod in this file")


def _object(text: str) -> dict:
    # strict=False tolerates raw control characters some mods ship.
    data = json.loads(text, strict=False)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _text(value: object) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _names(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, dict)) else []


def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _tables(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _wanted(names: list[str]) -> tuple[str, ...]:
    return tuple(name for name in dict.fromkeys(names) if name and name not in BUILT_IN)


def _fabric(data: dict) -> Manifest:
    breaks: dict[str, str] = {}
    hard = []
    for key in ("breaks", "conflicts"):
        for name, constraint in _table(data.get(key)).items():
            breaks[str(name)] = str(constraint)
            if key == "breaks" and constraint == "*":
                hard.append(str(name))
    return Manifest(
        _text(data.get("id")), _text(data.get("name")), _text(data.get("version")), _text(data.get("description")),
        data.get("icon"), _text(_table(data.get("depends")).get("minecraft")),
        tuple(_names(data.get("provides"))), _wanted(_names(data.get("depends"))), breaks, tuple(hard),
        tuple(_text(entry.get("file")) for entry in _tables(data.get("jars"))), data.get("environment") != "server",
        {str(name): str(versions) for name, versions in _table(data.get("depends")).items()},
    )


def _quilt(data: dict) -> Manifest:
    loader = _table(data.get("quilt_loader"))
    meta = _table(loader.get("metadata"))

    def entries(key: str) -> list[tuple[str, str]]:
        """``"id"`` or ``{"id", "versions"}``. A list in the list means any of them, so it is left to Quilt."""
        found = []
        for entry in loader.get(key) if isinstance(loader.get(key), list) else ():
            if isinstance(entry, dict) and not entry.get("optional") and not entry.get("unless"):
                versions = entry.get("versions", "*")
                if isinstance(versions, list) and all(isinstance(item, str) for item in versions):
                    versions = str(versions)  # Any of them, like a list of Fabric's.
                found.append((_text(entry.get("id")).split(":")[-1], versions if isinstance(versions, str) else "?"))
            elif isinstance(entry, str):
                found.append((entry.split(":")[-1], "*"))
        return [entry for entry in found if entry[0]]

    needs, breaks = dict(entries("depends")), dict(entries("breaks"))
    # A version without a sign may stand for newer ones too, so it can't say what surely does not fit.
    ranges = {name: versions for name, versions in needs.items() if not re.search(r"(^|[\s'\"|])\d", versions)}
    minecraft = ranges.get("minecraft", "")
    return Manifest(
        _text(loader.get("id")), _text(meta.get("name")), _text(loader.get("version")), _text(meta.get("description")),
        meta.get("icon"), "" if minecraft == "?" else minecraft, tuple(name for name, _ in entries("provides")),
        _wanted(list(needs)), breaks, tuple(name for name, versions in breaks.items() if versions == "*"),
        tuple(_names(loader.get("jars"))), _table(data.get("minecraft")).get("environment") != "dedicated_server",
        ranges,
    )


def _forge(text: str, archive: zipfile.ZipFile) -> Manifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # Forge's own reader forgives more. The name is worth having without the rest.
        def first(key: str) -> str:
            found = re.search(rf"""^\s*{key}\s*=\s*["']([^"'\n]*)["']""", text, re.MULTILINE)
            return found.group(1) if found else ""
        if not first("modId"):
            raise
        return Manifest(first("modId"), first("displayName"), _version(first("version"), archive))
    listed = _tables(data.get("mods"))
    if not listed:
        raise ValueError("no mods in it")
    mod, own = listed[0], {_text(entry.get("modId")) for entry in listed}
    needs, breaks, ranges, minecraft = [], {}, {}, ""
    dependencies = _table(data.get("dependencies"))
    for entry in (entry for owner in own for entry in _tables(dependencies.get(owner))):
        name, kind = _text(entry.get("modId")), _text(entry.get("type")).lower()
        versions = _text(entry.get("versionRange")).strip()
        if _text(entry.get("side")).upper() == "SERVER" or not name:
            continue
        if kind == "incompatible":
            breaks[name] = "*" if versions in _EVERY else versions
        elif kind == "required" or (not kind and entry.get("mandatory", True) is True):
            needs.append(name)
            # Anything but an interval is only a recommendation. Minecraft's proves nothing: NeoForge for
            # 1.21.1 also takes mods written for 1.21, and Iris for 1.21.1 asks for [1.21,1.21.1).
            if name != "minecraft" and versions.startswith(("[", "(")):
                ranges[name] = versions
            exact = re.fullmatch(r"\[([^,\[\]()]+)\]", versions)
            if name == "minecraft" and exact:
                minecraft = exact.group(1).strip()
    aliases = [name for entry in listed for name in _names(entry.get("provides"))]
    return Manifest(
        _text(mod.get("modId")), _text(mod.get("displayName")), _version(_text(mod.get("version")), archive),
        _text(mod.get("description")).strip(), mod.get("logoFile") or data.get("logoFile"), minecraft,
        tuple(dict.fromkeys([*own, *aliases])), _wanted([name for name in needs if name not in own]), breaks,
        tuple(name for name, versions in breaks.items() if versions == "*"), _packed(archive),
        ranges=ranges,
    )


def _version(version: str, archive: zipfile.ZipFile) -> str:
    """Forge fills ``${file.jarVersion}`` in from the jar's own description."""
    if "${" not in version:
        return version
    try:
        text = archive.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
    except BAD_JAR:
        return ""
    found = re.search(r"^Implementation-Version:\s*(\S+)", text, re.MULTILINE)
    return found.group(1) if found else ""


def _packed(archive: zipfile.ZipFile) -> tuple[str, ...]:
    try:
        data = _object(archive.read(PACKED).decode("utf-8", errors="replace"))
    except BAD_JAR:
        return ()
    return tuple(_text(entry.get("path")) for entry in _tables(data.get("jars")))


def _old_forge(text: str) -> Manifest:
    """``mcmod.info``: names only. What a mod needed was in its code back then."""
    data = json.loads(text, strict=False)
    listed = _tables(data if isinstance(data, list) else _table(data).get("modList"))
    if not listed:
        raise ValueError("no mods in it")
    mod = listed[0]
    return Manifest(
        _text(mod.get("modid")), _text(mod.get("name")), _text(mod.get("version")), _text(mod.get("description")).strip(),
        mod.get("logoFile") or None, provides=tuple(_text(entry.get("modid")) for entry in listed))
