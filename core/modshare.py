"""A list of mods as one line of text, small enough to paste in a chat.

    MAESTRO-MODS:1.21.1:fabric-0.16.9:AbCd1234EfGh5678...:1a2b3c4d

It holds the Minecraft version, the loader and Modrinth's own version numbers,
eight characters each. Never a link: what gets downloaded is looked up at
Modrinth and then goes through the same checks as any modpack.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import loaders, modmanager, mrpack
from core.mods import ModError, ModUnavailable, _api_get

PREFIX = "MAESTRO-MODS:"
MAX_MODS = 350  # What still fits in one message to the friends service.
_CODE = re.compile(
    r"MAESTRO-MODS:([0-9A-Za-z][0-9A-Za-z._+-]{0,30}):([a-z]{3,12})-([0-9A-Za-z][0-9A-Za-z._+-]{0,40}):((?:[0-9A-Za-z]{8}){1,350}):([0-9a-f]{8})"
)
_ID = re.compile(r"[0-9A-Za-z]{8}")


class ShareError(RuntimeError):
    """Plain words."""


@dataclass(frozen=True)
class ModList:
    minecraft: str
    loader: str
    loader_version: str
    versions: tuple[str, ...]


def looks_like_code(text: object) -> bool:
    return isinstance(text, str) and text.strip().startswith(PREFIX)


def write(mods: ModList) -> str:
    body = f"{PREFIX}{mods.minecraft}:{mods.loader}-{mods.loader_version}:{''.join(mods.versions)}"
    code = f"{body}:{zlib.crc32(body.encode()):08x}"
    if mods.loader not in loaders.NAMES or not _CODE.fullmatch(code):
        raise ShareError("This list of mods can't be shared.")
    return code


def read(text: object) -> ModList:
    code = re.sub(r"\s", "", text[:8000]) if isinstance(text, str) else ""  # Chats break long lines.
    found = _CODE.fullmatch(code)
    if not found or int(found[5], 16) != zlib.crc32(code[:-9].encode()):
        raise ShareError("This list of mods is incomplete. Copy all of it, from MAESTRO-MODS to the end.")
    if found[2] not in loaders.NAMES:
        raise ShareError("This list is for a mod loader this version of MaestroLauncher doesn't know. Update the launcher.")
    return ModList(found[1], found[2], found[3], tuple(dict.fromkeys(_ID.findall(found[4]))))


def collect(instance: Path, minecraft: str, loader: str, loader_version: str) -> tuple[ModList, list[str]]:
    """The mods that are switched on here, and the names of those Modrinth does not know."""
    if loader not in loaders.NAMES or not loader_version:
        raise ShareError("Only a version with mods can be shared. Pick one that isn't Vanilla, start it once, then try again.")
    installed = [mod for mod in modmanager.list_mods(instance) if mod.enabled]
    if modmanager.modrinth_unreachable(installed):
        raise ShareError("Couldn't reach Modrinth to look up your mods. Check your internet connection and try again.")
    versions = dict.fromkeys(mod.modrinth_version_id for mod in installed if mod.modrinth_version_id and _ID.fullmatch(mod.modrinth_version_id))
    left_out = [mod.display_name for mod in installed if mod.modrinth_version_id not in versions]
    if not versions:
        raise ShareError("There are no mods from Modrinth switched on here, so there is nothing to share.")
    if len(versions) > MAX_MODS:
        raise ShareError(f"This has more than {MAX_MODS} mods. Use Export in Instances and send the file instead.")
    return ModList(minecraft, loader, loaders.for_pack(loader, minecraft, loader_version), tuple(versions)), left_out


def build_pack(mods: ModList, name: str, folder: Path) -> tuple[Path, list[str], int]:
    """Look the list up at Modrinth and write it as a modpack file.

    Returns the file, the names of its mods, and how many are gone from Modrinth.
    """
    try:
        answer = []
        for start in range(0, len(mods.versions), 100):
            part = _api_get("/versions", {"ids": json.dumps(list(mods.versions[start:start + 100]))})
            answer += part if isinstance(part, list) else []
        found = {str(item.get("id")): item for item in answer if isinstance(item, dict)}
        projects = sorted({str(item.get("project_id")) for item in found.values()})
        titles: dict[str, str] = {}
        for start in range(0, len(projects), 100):
            part = _api_get("/projects", {"ids": json.dumps(projects[start:start + 100])})
            titles |= {str(item["id"]): str(item.get("title") or "")[:80] for item in part or [] if isinstance(item, dict) and item.get("id")}
    except ModUnavailable as exc:
        raise ShareError(str(exc)) from exc
    except ModError as exc:
        raise ShareError("Modrinth could not look these mods up. Try again later.") from exc
    files, names, taken = [], [], set()
    for version in mods.versions:
        entry = _file(found.get(version), mods.loader)
        if entry is None or entry["path"].lower() in taken:
            continue
        taken.add(entry["path"].lower())
        files.append(entry)
        names.append(titles.get(str(found[version].get("project_id"))) or entry["path"][5:])
    if not files:
        raise ShareError("None of these mods are on Modrinth any more.")
    index = {
        "formatVersion": 1, "game": "minecraft", "name": name, "versionId": "shared", "files": files,
        "dependencies": {"minecraft": mods.minecraft, loaders.PACK_KEYS[mods.loader]: mods.loader_version},
    }
    folder.mkdir(parents=True, exist_ok=True)
    # Named after what is in it: a second code looked at meanwhile must not change the first one's file.
    path = folder / f"shared-{hashlib.sha1(json.dumps(index).encode()).hexdigest()[:16]}.mrpack"
    for old in folder.glob("shared*.mrpack"):
        try:
            if old != path and time.time() - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass  # Small, and gone next time.
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(mrpack.INDEX_NAME, json.dumps(index))
        mrpack.read_pack(path)  # The same refusals as for any other pack.
    except OSError as exc:
        raise ShareError("Could not save the list of mods. Check free disk space and try again.") from exc
    except mrpack.PackError as exc:
        raise ShareError(str(exc)) from exc
    return path, names, len(mods.versions) - len(files)


def _file(version: Any, loader: str) -> dict | None:
    """The modpack entry for one version's own file, if it is a mod for this loader."""
    if not isinstance(version, dict) or not loaders.fits(loader, version.get("loaders")):
        return None
    files = [item for item in version.get("files") or [] if isinstance(item, dict)]
    main = next((item for item in files if item.get("primary")), files[0] if files else None)
    if main is None or not isinstance(main.get("filename"), str) or not main["filename"].lower().endswith(".jar"):
        return None
    if "/" in main["filename"] or "\\" in main["filename"]:
        return None
    return {
        "path": f"mods/{main['filename']}", "hashes": main.get("hashes"), "downloads": [main.get("url")],
        "fileSize": main.get("size"), "env": {"client": "required", "server": "optional"},
    }
