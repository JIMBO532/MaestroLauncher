"""The mod loaders minecraft-launcher-lib can install: what they are called, where, and for which versions.

The names are also Modrinth's. Installing one is ``installer.install_loader``.
No GUI imports allowed here.
"""

from __future__ import annotations

import re
from typing import Optional

import minecraft_launcher_lib as mll

NAMES = {"fabric": "Fabric", "quilt": "Quilt", "forge": "Forge", "neoforge": "NeoForge"}
# How a modpack's index names them.
PACK_KEYS = {"fabric": "fabric-loader", "quilt": "quilt-loader", "forge": "forge", "neoforge": "neoforge"}
# The library that is the loader, for those that say so in their version file.
LIBRARIES = {"fabric": "net.fabricmc:fabric-loader:", "quilt": "org.quiltmc:quilt-loader:"}
_NUMBER = re.compile(r"\d[0-9A-Za-z.+_-]{0,63}")


def label(kind: str) -> str:
    return NAMES.get(kind, "Vanilla")


def is_number(value: object) -> bool:
    """Whether this can be a loader's version. It becomes a folder name and part of a web address."""
    return isinstance(value, str) and bool(_NUMBER.fullmatch(value)) and ".." not in value


def of_profile(profile_id: str) -> Optional[str]:
    """The loader an installed profile starts, by the name minecraft-launcher-lib gives it."""
    for kind in ("fabric", "quilt"):
        if profile_id.startswith(f"{kind}-loader-"):
            return kind
    if profile_id.startswith("neoforge-"):
        return "neoforge"
    return "forge" if "-forge-" in profile_id else None


def profile_id(kind: str, minecraft: str, version: str) -> str:
    return mll.mod_loader.get_mod_loader(kind).get_installed_version(minecraft, version)


def modrinth(kind: str) -> list[str]:
    """What to ask Modrinth for. Quilt runs Fabric's mods as well."""
    return ["quilt", "fabric"] if kind == "quilt" else [kind]


def fits(kind: str, offered: object) -> bool:
    """Whether a file made for these loaders runs on this one."""
    return isinstance(offered, (list, tuple)) and any(name in offered for name in modrinth(kind))


def order(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def profile_order(profile_id: str, minecraft: str) -> tuple[object, ...]:
    """For max() among installed profiles for one Minecraft: the loader's number, and a beta before its release."""
    number, _, beta = profile_id.removesuffix(f"-{minecraft}").partition("-beta")
    return order(number), "-beta" not in profile_id, order(beta)


def supports(kind: str, minecraft: str) -> bool:
    """Whether this loader can be installed for this Minecraft. Network errors are the caller's."""
    if kind == "forge" and (not minecraft[:1].isdigit() or order(minecraft) < (1, 7)):
        return False  # Forge's site lists older ones, but their installers are gone or no longer work.
    return mll.mod_loader.get_mod_loader(kind).is_minecraft_version_supported(minecraft)


def listed(kind: str, minecraft: str, version: str) -> str:
    """The number to install for one a modpack names.

    Old Forge builds carry the Minecraft version at the end, and packs leave it out.
    """
    if kind != "forge":
        return version
    known = mll.mod_loader.get_mod_loader(kind).get_loader_versions(minecraft, False)
    return version if version in known else next((name for name in known if name.startswith(f"{version}-")), version)


def for_pack(kind: str, minecraft: str, version: str) -> str:
    """The number a modpack should name: :func:`listed`, the other way round."""
    return version.removesuffix(f"-{minecraft}") if kind == "forge" else version


def newest(kind: str, minecraft: str) -> Optional[str]:
    """The loader version to install, a stable one if there is any. None when it has none for this Minecraft.

    Network errors are the caller's: this is a question, not an install.
    """
    loader = mll.mod_loader.get_mod_loader(kind)
    if not supports(kind, minecraft):
        return None
    found = loader.get_loader_versions(minecraft, True) or loader.get_loader_versions(minecraft, False)
    if not found:
        return None
    # Forge lists some of its versions oldest first.
    return max(found, key=order) if kind == "forge" else found[0]


def supporting(minecraft: str) -> list[str]:
    """The loaders that have a version for this Minecraft. Raises only when none could be asked."""
    found, failure = [], None
    for kind in NAMES:
        try:
            if supports(kind, minecraft):
                found.append(kind)
        except Exception as exc:  # noqa: BLE001 -- one site down must not hide the others
            failure = exc
    if failure is not None and not found:
        raise failure
    return found
