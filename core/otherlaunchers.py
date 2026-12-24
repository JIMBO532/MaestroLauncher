"""Bring instances over from Prism Launcher, MultiMC and CurseForge.

Their files are only ever read. What comes along is a list of folders the game
itself uses, so nothing of the other launcher -- accounts above all -- is
copied. Each instance is complete before it appears, see ``instances.create``.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from core import backups, disk, icons, instances, loaders, profiles, transfer, worldfiles
from core.installer import ProgressCallback
from core.instances import InstanceError, Source

PRISM, MULTIMC, CURSEFORGE = "Prism Launcher", "MultiMC", "CurseForge"
MAX_FOUND = 300
_MAX_TEXT = 32 * 1024 * 1024  # CurseForge lists every mod in its file
_LOADERS = {
    "net.fabricmc.fabric-loader": "fabric", "org.quiltmc.quilt-loader": "quilt",
    "net.minecraftforge": "forge", "net.neoforged": "neoforge",
}
_PLAIN = {"net.minecraft", "org.lwjgl", "org.lwjgl3", "net.fabricmc.intermediary", "org.quiltmc.hashed", *_LOADERS}
FOLDERS = (
    "mods", "config", "saves", "resourcepacks", "shaderpacks",
    # Settings that modpacks keep outside config.
    "defaultconfigs", "kubejs", "scripts", "datapacks", "global_packs", "openloader",
)
FILES = ("options.txt", "optionsof.txt", "optionsshaders.txt", "servers.dat")
# Account switcher mods keep logins in config. Those stay where they are.
_LOGIN = re.compile(r".*account.*|ias(x|_.*)?(\.json)?", re.IGNORECASE)
_BROKEN = "Its files could not be read. Open it once in {launcher}, then look again."


@dataclass(frozen=True)
class Found:
    launcher: str
    name: str
    folder: Path  # the instance in the other launcher
    game: Path  # where its mods and saves are
    version: str = ""
    loader: str = "vanilla"
    pinned: Optional[str] = None
    memory_mb: int = 0  # 0 when it follows the launcher's own setting
    icon: Optional[Path] = None
    mods: int = 0
    worlds: int = 0
    size: int = 0
    left_out: tuple[str, ...] = ()  # links, which are not followed
    altered: bool = False  # it changes Minecraft in a way that cannot come along
    problem: str = ""  # why it can't be imported


# --- reading --------------------------------------------------------------------------


def _text(path: Path) -> str:
    if path.stat().st_size > _MAX_TEXT:
        raise ValueError("too large")
    return path.read_text(encoding="utf-8-sig", errors="replace")


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _unescape(value: str) -> str:
    def one(match: re.Match[str]) -> str:
        if match[1]:
            return chr(int(match[1], 16))
        return _ESCAPES.get(match[2], match[2])

    value = re.sub(r"\\(?:x([0-9a-fA-F]{1,4})|(.))", one, value, flags=re.DOTALL)
    # Qt writes an emoji as the two halves UTF-16 has for it.
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def read_ini(text: str) -> dict[str, str]:
    """instance.cfg and prismlauncher.cfg: plain lines in MultiMC, Qt's INI format in Prism."""
    found: dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, equals, value = line.partition("=")
        if not equals or line[0] in "#;" or section not in ("", "General"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        found[key.strip()] = _unescape(value)
    # Prism's older files quote inside the quotes.
    return {key: value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value for key, value in found.items()}


def _number(value: object) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return 0


def _clean(name: object, folder: Path) -> str:
    name = " ".join(name.split()) if isinstance(name, str) else ""
    return (name or folder.name)[:200]


def _picture(folders: Iterable[Path], key: str) -> Optional[Path]:
    if not key or Path(key).name != key or key in (".", ".."):
        return None
    for folder in folders:
        for suffix in ("", ".png", ".jpg", ".jpeg"):
            path = folder / (key + suffix)
            if path.suffix.lower() in (".png", ".jpg", ".jpeg") and path.is_file():
                return path
    return None


def _read_multimc(folder: Path, launcher: str, pictures: list[Path]) -> Found:
    """Prism is a descendant of MultiMC. They differ in which game folder wins when there are two."""
    names = ("minecraft", ".minecraft") if launcher == PRISM else (".minecraft", "minecraft")
    game = next((folder / name for name in names if (folder / name).is_dir()), folder / names[0])
    base = Found(launcher, folder.name, folder, game)
    try:
        config = read_ini(_text(folder / "instance.cfg"))
        base = _with(base, name=_clean(config.get("name"), folder), icon=_picture([folder, *pictures], config.get("iconKey", "")),
                     memory_mb=_number(config.get("MaxMemAlloc")) if config.get("OverrideMemory", "").lower() == "true" else 0)
        components = json.loads(_text(folder / "mmc-pack.json"))["components"]
        version, loader, pinned, altered = "", "vanilla", None, False
        for part in components:
            uid, number = part["uid"], part.get("version") or part.get("cachedVersion") or ""
            if part.get("disabled"):
                continue
            if uid == "net.minecraft":
                version = str(number)
            elif uid in _LOADERS:
                loader, pinned = _LOADERS[uid], number or None
            elif uid not in _PLAIN and not part.get("dependencyOnly"):
                altered = True
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return _with(base, problem=_BROKEN.format(launcher=launcher))
    return _with(base, version=version, loader=loader, pinned=pinned, altered=altered)


def _read_curseforge(folder: Path) -> Found:
    base = Found(CURSEFORGE, folder.name, folder, folder)
    try:
        data = json.loads(_text(folder / "minecraftinstance.json"))
        # Its older files write these names with a capital.
        chosen = {key[:1].lower() + key[1:]: value for key, value in (data.get("baseModLoader") or {}).items()}
        version = str(data.get("gameVersion") or chosen.get("minecraftVersion") or "")
        base = _with(base, name=_clean(data.get("name"), folder), version=version,
                     memory_mb=_number(data.get("allocatedMemory")) if data.get("isMemoryOverride") is True else 0)
        picture = data.get("profileImagePath")
        if isinstance(picture, str) and re.match(r"[a-zA-Z]:[\\/]", picture) and Path(picture).is_file():
            base = _with(base, icon=Path(picture))
        name = str(chosen.get("name") or "")
        if name:
            kind, _, number = name.partition("-")
            if kind not in loaders.NAMES:
                return _with(base, problem="It uses a mod loader MaestroLauncher can't install.")
            # fabric-0.16.9-1.21.1, but forge-47.2.0 and neoforge-1.20.1-47.1.106.
            number = number.removeprefix(f"{version}-").removesuffix(f"-{version}")
            base = _with(base, loader=kind, pinned=number or None)
        elif chosen or data.get("isVanilla") is False:
            return _with(base, problem=_BROKEN.format(launcher=CURSEFORGE))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return _with(base, problem=_BROKEN.format(launcher=CURSEFORGE))
    return base


def _with(found: Found, **values: Any) -> Found:
    return Found(**{**found.__dict__, **values})


def _skipped(path: Path) -> bool:
    """Of the folders that are copied: logins, private files and notes other launchers keep beside the mods."""
    inside = path.parts[1:]
    return (path.parts[0] == "config" and any(_LOGIN.fullmatch(part) for part in inside)
            or backups._private_file(path.name) or path.name.casefold() == "session.lock"
            or path.parts[0] == "mods" and len(path.parts) > 1 and path.parts[1].startswith("."))


def _content(found: Found) -> tuple[list[transfer.File], list[str]]:
    return transfer.scan(found.game, (*FOLDERS, *FILES), _skipped)


def _measured(found: Found) -> Found:
    found = _with(found, memory_mb=profiles._memory(found.memory_mb))
    if found.problem:
        return found
    try:
        instances.checked_version(found.version)
    except InstanceError:
        return _with(found, problem="Its Minecraft version is not one MaestroLauncher can install.")
    if (found.loader, found.version) == ("neoforge", "1.20.1"):
        return _with(found, problem="NeoForge for Minecraft 1.20.1 is not one MaestroLauncher can install.")
    if found.pinned and not loaders.is_number(found.pinned):
        found = _with(found, pinned=None)
    try:
        files, links = _content(found)
    except OSError:
        return _with(found, problem=_BROKEN.format(launcher=found.launcher))
    worlds = {file.name.split("/")[1] for file in files if re.fullmatch(r"saves/[^/]+/level\.dat", file.name)}
    jars = sum(file.name.startswith("mods/") and file.name.lower().endswith((".jar", ".jar.disabled")) for file in files)
    return _with(found, size=sum(file.size for file in files), worlds=len(worlds), mods=jars, left_out=tuple(links))


# --- finding --------------------------------------------------------------------------


def usual_places() -> list[Path]:
    """Where these launchers are on most PCs. MultiMC has no installer, so those are guesses."""
    home = Path.home()
    documents = [home / "Documents", home / "OneDrive" / "Documents"]
    places = [home / "scoop" / "persist" / "prismlauncher", home / "curseforge" / "minecraft" / "Instances"]
    if os.environ.get("APPDATA"):
        places.insert(0, Path(os.environ["APPDATA"]) / "PrismLauncher")
    places += [folder / "MultiMC" for folder in (home, home / "Desktop", home / "OneDrive" / "Desktop", home / "Downloads", *documents)]
    if home.drive:
        places.append(Path(home.drive + "\\") / "MultiMC")
    for folder in documents:
        places += [folder / "curseforge" / "minecraft" / "Instances", folder / "Curse" / "Minecraft" / "Instances"]
    return places


def _is_instance(folder: Path) -> bool:
    return (folder / "minecraftinstance.json").is_file() or (folder / "instance.cfg").is_file()


def _homes(root: Path) -> tuple[list[Path], list[Path], str]:
    """The folders in ``root`` that hold instances, those with their pictures, and the launcher if it says so."""
    folders, pictures, launcher = [], [root / "icons", root.parent / "icons"], ""
    for name, owner in (("prismlauncher.cfg", PRISM), ("multimc.cfg", MULTIMC)):
        try:
            config = read_ini(_text(root / name))
        except (OSError, ValueError):
            if (root.parent / name).is_file():
                launcher = launcher or owner  # its instances folder was chosen
            continue
        launcher = owner
        more = []
        try:
            more = json.loads(config.get("AdditionalInstanceDirs") or "[]")
        except ValueError:
            pass
        for value in (config.get("InstanceDir") or "instances", *(more if isinstance(more, list) else [])):
            if isinstance(value, str) and value:
                folders.append(root / value)
        pictures.insert(0, root / (config.get("IconsDir") or "icons"))
    folders += [root, root / "instances", root / "minecraft" / "Instances"]
    return folders, pictures, launcher


def look(root: Path, cancel: Optional[threading.Event] = None) -> list[Found]:
    """The instances in a launcher's folder, in its instances folder, or the one instance that ``root`` is."""
    if _is_instance(root):
        folders = [root]
        _, pictures, launcher = _homes(root.parent)
    else:
        homes, pictures, launcher = _homes(root)
        folders = []
        for home in homes:
            try:
                folders += sorted((item for item in home.iterdir() if item.is_dir() and _is_instance(item)),
                                  key=lambda item: item.name.casefold())
            except OSError:
                continue
    result, seen = [], set()
    for folder in folders:
        transfer.stop_if(cancel)
        key = os.path.normcase(os.path.realpath(folder))
        if key in seen or len(result) >= MAX_FOUND:
            continue
        seen.add(key)
        if (folder / "minecraftinstance.json").is_file():
            found = _read_curseforge(folder)
        else:
            found = _read_multimc(folder, launcher or _maker(folder), pictures)
        result.append(_measured(found))
    return result


def _maker(folder: Path) -> str:
    """Only Prism notes the version of its settings format."""
    try:
        return PRISM if "ConfigVersion" in read_ini(_text(folder / "instance.cfg")) else MULTIMC
    except (OSError, ValueError):
        return MULTIMC


def find(cancel: Optional[threading.Event] = None) -> list[Found]:
    result, seen = [], set()
    for place in usual_places():
        if not place.is_dir():
            continue
        for found in look(place, cancel):
            key = os.path.normcase(os.path.realpath(found.folder))
            if key not in seen:
                seen.add(key)
                result.append(found)
    return result


# --- importing ------------------------------------------------------------------------


def _in_use(found: Found) -> bool:
    """Minecraft holds a lock in each world it has open, and Windows then refuses to read that file."""
    for lock in (found.game / "saves").glob("*/session.lock"):
        try:
            with lock.open("rb") as handle:
                handle.read(1)
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def bring(
    game: Path, data: Path, found: Found, on_progress: Optional[ProgressCallback] = None,
    cancel: Optional[threading.Event] = None,
) -> instances.Instance:
    """Copy one instance. The original stays as it is, and a copy that stops halfway is removed."""
    if found.problem:
        raise InstanceError(found.problem)
    if not found.folder.is_dir():
        raise InstanceError("Its folder is not there any more. Look for instances again.")
    if _in_use(found):
        raise InstanceError("One of its worlds is open. Close Minecraft first, then try again.")

    def fill(folder: Path) -> None:
        try:
            files, _ = _content(found)
            worldfiles._room_for(folder, sum(file.size for file in files))
            transfer.copy(files, folder, f"Copying {found.name}…", on_progress, cancel)
            if files != _content(found)[0]:
                raise InstanceError("Its files changed while they were copied. Close Minecraft and the other launcher, then try again.")
        except OSError as exc:
            raise InstanceError(f"Could not copy this instance. {disk.explain(exc)}") from exc
        transfer.stop_if(cancel)

    item = instances.create(game, instances.free_name(game, found.name), found.version, found.loader,
                            pinned=found.pinned, fill=fill)
    # It is there now. A picture or a memory setting that does not work out must not turn that into a failure.
    try:
        if found.icon:
            icons.save(Source(game, item.directory, item.name, item.version, item.loader, False, item.pinned), found.icon)
    except InstanceError:
        pass
    try:
        if found.memory_mb:
            profiles.set_memory(data, game, item.version, item.variant, found.memory_mb)
    except InstanceError:
        pass
    return item
