"""Why the game stopped, in plain words, and what one click could do about it.

Reads only what the game wrote about this start: its output, the crash report
and Java's own error file. No GUI imports allowed here.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import zipfile
from typing import Optional

from core import disk, loaders

# What a button can do. The page knows how; "" means there is nothing to click.
MEMORY, MISSING, MODS, REPAIR, JAVA, JAVA_OPTIONS, CONFIG = "memory", "missing", "mods", "repair", "java", "javaOptions", "config"

_READ = 400_000


@dataclass(frozen=True)
class Diagnosis:
    id: str
    text: str
    fix: str = ""
    config: Optional[Path] = None  # The settings file "config" would set aside.


def _part(path: Optional[Path], end: bool) -> str:
    if path is None:
        return ""
    try:
        with open(path, "rb") as handle:
            if end:
                handle.seek(max(0, os.fstat(handle.fileno()).st_size - _READ))
            return handle.read(_READ).decode("utf-8", "replace").replace("\r\n", "\n")
    except OSError:
        return ""


def _names(items: list[str], most: int = 3) -> str:
    unique = list(dict.fromkeys(item.strip()[:60] for item in items if item.strip()))
    shown = ", ".join(unique[:most])
    return shown + (f" and {len(unique) - most} more" if len(unique) > most else "")


# "'Lamp Mod' (lamp) 1.0", as Fabric writes it.
_NEEDS = re.compile(r"- Mod '([^\n]*?)' \(([\w.-]+)\) \S+ requires (.+?), (which is missing|but only the wrong version is present)")
_CLASH = re.compile(r"- Mod '([^\n]*?)' \(([\w.-]+)\) \S+ is incompatible with .*?(?:mod '([^\n]*?)' \(|$)", re.MULTILINE)
_WANTED = re.compile(r"(?:of (?:mod )?)?(?:'([^\n]*?)' \()?([\w.-]+)\)?$")
_NOT_MODS = {"java", "minecraft", "fabricloader"}


def _fabric(text: str) -> Optional[Diagnosis]:
    """Fabric checks the mods before the game starts and says exactly what is wrong."""
    if "Incompatible mods found!" not in text and "are incompatible with the game or each other" not in text:
        return None
    missing: list[str] = []
    needing: list[str] = []
    wrong: list[str] = []
    java: list[str] = []
    for name, _mod_id, wanted, how in _NEEDS.findall(text):
        match = _WANTED.search(wanted)
        other = match[2] if match else ""
        if other == "java":
            java.append(name)
        elif how == "which is missing" and other not in _NOT_MODS:
            missing.append((match[1] or other) if match else other)
            needing.append(name)
        elif other == "minecraft":
            wrong.append(f"{name} is for another Minecraft version")
        else:
            wrong.append(f"{name} needs another version of {(match[1] if match else '') or other or 'a mod'}")
    for name, _mod_id, other in _CLASH.findall(text):
        wrong.append(f"{name} doesn't work together with {other or 'another mod'}")
    if missing:
        return Diagnosis("missing", f"{_names(needing)} can't run without {_names(missing)}, which isn't installed.", MISSING)
    if wrong:
        return Diagnosis("mods", f"Some mods don't fit together: {_names(wrong)}. Update them in Mods, or turn one of them off.", MODS)
    if java:
        return Diagnosis("java", f"{_names(java)} needs a newer Java than this Minecraft version uses. Turn it off in Mods, or get an older version of it.", MODS)
    return None


# Forge and NeoForge list this for every need that is not met.
_FORGE_NEEDS = re.compile(r"Mod ID: '([\w.-]+)', Requested by: '([\w.-]+)', Expected range: '([^'\n]*)', Actual version: '([^'\n]*)'")
_QUILT_NEEDS = re.compile(r"^(.{1,80}?) requires (?:any version|version [^\n]{1,80}?) of ([\w.:-]+), which is missing!", re.MULTILINE)


def _other_loaders(text: str) -> Optional[Diagnosis]:
    """The same for Forge, NeoForge and Quilt."""
    missing: list[str] = []
    needing: list[str] = []
    wrong: list[str] = []
    for name, by, wanted, there in _FORGE_NEEDS.findall(text):
        if name in ("forge", "neoforge", "fml"):
            label, lowest = "NeoForge" if name == "neoforge" else "Forge", wanted.strip("[]()").split(",")[0]
            too_old = lowest and loaders.order(there) < loaders.order(lowest)
            wrong.append(f"{by} needs {label} {lowest} or newer" if too_old else f"{by} needs another version of {label}")
        elif name == "minecraft":
            wrong.append(f"{by} is for another Minecraft version")
        elif there == "[MISSING]":
            missing.append(name)
            needing.append(by)
        else:
            wrong.append(f"{by} needs another version of {name}")
    if "Quilt Loader" in text:
        for by, name in _QUILT_NEEDS.findall(text):
            missing.append(name.split(":")[-1])
            needing.append(by.strip())
    if missing:
        return Diagnosis("missing", f"{_names(needing)} can't run without {_names(missing)}, which isn't installed.", MISSING)
    if wrong:
        return Diagnosis("mods", f"Some mods don't fit together: {_names(wrong)}. Update them in Mods, or turn one of them off.", MODS)
    return None


def _broken_mod(instance: Path) -> str:
    """The first mod file that is no archive at all, for loaders that do not say which one it was."""
    try:
        return next((path.name for path in sorted((instance / "mods").glob("*.jar")) if not zipfile.is_zipfile(path)), "")
    except OSError:
        return ""


_BAD_JAR = re.compile(r"Error analyzing \[([^\]\n]+)\]|Error (?:opening|reading) (?:mod )?(?:file|jar) \[?((?:[a-z]:)?[^\]\n:]*\.jar)", re.IGNORECASE)
_BLAMED = (
    re.compile(r"entrypoint stage '[^']*' due to errors, provided by '([\w.-]+)'"),
    re.compile(r"Mixin config \S+ for mod ([\w.-]+)"),
    re.compile(r"Mixin apply (?:for mod \S+ )?failed [^\n]*? from mod ([\w.-]+)"),
    re.compile(r"(?:Injection|Mixin|Accessor)\w*(?:Error|Exception): [^\n]*? from mod ([\w.-]+)"),
)
_GRAPHICS = re.compile(
    r"GLFW error 6554[2-5]|does not appear to support OpenGL|Pixel format not accelerated|Failed to create (?:the )?(?:GLFW )?window"
    # Only the line that names the culprit: every crash report lists the driver among what was loaded.
    r"|Problematic frame:[^\[]{0,40}\[(?:ig\w*icd\d*|atio\w*|atig\w*|nvoglv\d*|amdxc\w*)\.dll", re.IGNORECASE)
_NEWER_JAVA = re.compile(r"UnsupportedClassVersionError|class file version \d+\.\d+")
_BAD_SETTINGS = re.compile(r"JsonSyntaxException|MalformedJsonException|JsonParseException|electronwill\.nightconfig\S*ParsingException|ConfigLoadingException", re.IGNORECASE)
_SETTINGS_FILE = re.compile(r"[\\/]config[\\/]([^\n\"'<>|:*?\]]{1,150}?\.(?:json5?|toml|cfg|properties|ya?ml))\b", re.IGNORECASE)


def _settings_file(text: str, instance: Path) -> Optional[Path]:
    """The file named close to the complaint. Anything further away could be an innocent one."""
    folder = instance / "config"
    near = "\n".join(text[max(0, found.start() - 400):found.end() + 400] for found in list(_BAD_SETTINGS.finditer(text))[:20])
    for found in _SETTINGS_FILE.findall(near):
        path = folder / found
        try:
            if path.is_file() and path.resolve().is_relative_to(folder.resolve()):
                return path
        except (OSError, ValueError):
            continue
    return None


def explain(
    log: str, report: str, instance: Path, *, java_error: str = "", own_java: bool = False, java_options: bool = False, modded: bool = True,
) -> Optional[Diagnosis]:
    """The first cause that fits, most certain first. None when it is none of these."""
    text = f"{report}\n{log}\n{java_error}"
    # Mods write plenty of errors they get over. Only the last ones can be why it stopped.
    last = report or log[-20_000:]
    if re.search(r"Could not reserve enough space for[^\n]*heap", text):  # Java's next line is the one below.
        return Diagnosis("windows-memory", "Windows had no memory left for Minecraft. Close other programs, such as browsers, then play again. "
                         "Giving Minecraft less RAM can help too.")
    if "Could not create the Java Virtual Machine" in text or "Unrecognized VM option" in text \
            or "Error occurred during initialization of VM" in text:
        said = re.search(r"^(?:Unrecognized|Error:|Invalid|Conflicting|Initial|Improperly|Multiple|Too small)[^\n]*", text, re.MULTILINE)
        detail = f" It said: {said[0][:150].rstrip('.')}." if said else ""
        if java_options:
            return Diagnosis("options", f"Java can't start with your Java options.{detail}", JAVA_OPTIONS)
        return Diagnosis("options", f"Java couldn't start.{detail}", JAVA if own_java else MEMORY if "heap" in detail else REPAIR)
    if re.search(r"insufficient memory for the Java Runtime|Could not reserve enough space|os::commit_memory|paging file is too small", text):
        return Diagnosis("windows-memory", "Windows had no memory left for Minecraft. Close other programs, such as browsers, then play again. "
                         "Giving Minecraft less RAM can help too.")
    if re.search(r"java\.lang\.OutOfMemoryError: (?:Java heap space|GC overhead limit)", text):
        return Diagnosis("memory", "Minecraft used up all the RAM it was allowed to use.", MEMORY)
    if "java.lang.OutOfMemoryError" in last:
        return Diagnosis("windows-memory", "Minecraft ran out of memory. Close other programs and lower the render distance in the game.")
    if re.search(r"not enough space on the disk|No space left on device", text, re.IGNORECASE):
        return Diagnosis("disk", "The drive with your game folder is full. Free some space (Settings > Storage shows what the launcher uses), then play again.")
    if re.search(r"DirectoryLock\$?LockException|session\.lock[^\n]*already locked", last):
        return Diagnosis("world", "This world is already open in another Minecraft. Close that one first.")
    if modded and (found := _fabric(text) or _other_loaders(text)):
        return found
    jar = _BAD_JAR.search(text)
    name = re.split(r"[\\/]", jar[1] or jar[2])[-1] if jar and ("ZipException" in text or "EOFException" in text) else ""
    if not name and modded and "zip END header not found" in text:
        name = _broken_mod(instance)
    if name:
        return Diagnosis("damaged", f"The file {name[:80]} in your mods is damaged, probably from a download that broke off. Delete it in Mods and install that mod again.", MODS)
    if _NEWER_JAVA.search(last):
        if own_java:
            return Diagnosis("java", "The Java you chose is too old for this version.", JAVA)
        return Diagnosis("java", "A mod needs a newer Java than this Minecraft version uses. It is probably made for a newer Minecraft." if modded
                         else "Minecraft started with a Java that is too old for it.", MODS if modded else REPAIR)
    if _GRAPHICS.search(f"{last}\n{java_error}"):
        return Diagnosis("graphics", "The graphics driver stopped the game. Install the newest driver from the website of your graphics card's maker "
                         "(NVIDIA, AMD or Intel), restart the PC and play again.")
    if modded:
        for pattern in _BLAMED:
            if blamed := [name for name in pattern.findall(last) if name.lower() not in _NOT_MODS]:
                return Diagnosis("mod", f"The mod {_names(blamed, 1)} stopped the game. It may not fit this version or another mod. Update it in Mods, or turn it off.", MODS)
    if (config := _settings_file(last, instance)):
        return Diagnosis("config", f"The settings file {config.name} of a mod is damaged. The mod makes a new one if it is moved away; your changes to that mod's settings are lost.",
                         CONFIG, config)
    if re.search(r"Could not find or load main class|(?:ClassNotFoundException|NoClassDefFoundError): (?:net[./]minecraft[./]client[./]main|net[./]fabricmc[./]loader)"
                 r"|zip END header not found|error in opening zip file|Invalid or corrupt jarfile", last):
        return Diagnosis("files", "Some of the game's files are missing or damaged.", REPAIR)
    return None


def diagnose(log: Optional[Path], report: Optional[Path], instance: Path, pid: int = 0, **about: bool) -> Optional[Diagnosis]:
    """:func:`explain` for the files of one start."""
    java_error = _part(instance / f"hs_err_pid{pid}.log", False) if pid else ""
    return explain(_part(log, True), _part(report, False), instance, java_error=java_error, **about)


def set_aside(config: Path) -> Path:
    """Rename a damaged settings file, so the mod starts with a new one. Nothing is deleted."""
    number = 1
    while (target := config.with_name(f"{config.name}.damaged{number}")).exists():
        number += 1
    disk.rename(config, target)
    return target
