"""How the game window opens, and extra options for Java. No GUI imports allowed here."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Optional, Sequence

from core import disk, preflight
from core.instances import InstanceError

FULLSCREEN = "fullscreen"
MIN_SIZE, MAX_SIZE = (320, 240), (7680, 4320)
MAX_JAVA_OPTIONS = 2000

_SIZE = re.compile(r"([1-9]\d{2,3})x([1-9]\d{2,3})")
_ALLOWED = re.compile(r"-(X|D|ea$|esa$|server$|-add-(opens|exports|modules|reads)=|-enable-native-access=|-enable-preview$)[!-~]*")
# Set by the launcher itself, so a second one would only fight with it.
_OURS = re.compile(r"-Xmx|-XX:(Max|Min|Initial)(Heap|RAM)|-Djava\.(library|class)\.path|-Djna\.tmpdir|-Dorg\.lwjgl\.\w*path", re.IGNORECASE)
# These start other programs, load other code or send the login elsewhere (-XshowSettings and its like: into a file). Nobody needs them to play, and
# "copy these flags for more FPS" is how they would get here.
_RUNS_CODE = re.compile(r"""-XX:(OnError|OnOutOfMemoryError|Flags|VMOptionsFile)|-Xrun|-Xdebug|-Xbootclasspath|-Xshare:dump|-Dlog4j
                        |-Dminecraft\.api|-Dcom\.sun\.management|-Djavax\.net\.|-Djava\.security
                        |-D(fabric|loader|quilt|fml)\.(addMods|addCoreMods|gameJarPath|remapClasspathFile|modFolders|modsDir|coreMods|modsFolder)
                        |-Djava\.(ext|endorsed)\.dirs|-Djava\.system\.class\.loader|-Dsun\.boot
                        |-XshowSettings|-XX:\+?(LogVMOutput|LogFile|StartFlightRecording)""", re.IGNORECASE | re.VERBOSE)


def window(value: object) -> str:
    """"" leaves it to the game, else "fullscreen" or a size such as "1280x720"."""
    if value == "" or value == FULLSCREEN:
        return str(value)
    match = _SIZE.fullmatch(value) if isinstance(value, str) else None
    if not match or not all(low <= int(n) <= high for n, low, high in zip(match.groups(), MIN_SIZE, MAX_SIZE)):
        raise InstanceError("Choose a window between 320 × 240 and 7680 × 4320.")
    return str(value)


def size(value: str) -> Optional[tuple[int, int]]:
    match = _SIZE.fullmatch(value)
    return (int(match[1]), int(match[2])) if match else None


def set_fullscreen(instance: Path, on: bool) -> None:
    """Minecraft has no launch option for this, so its own setting is changed.

    Written into the same file rather than over it: versions share one
    options.txt through a hard link, and a new file would end that.
    """
    path = instance / "options.txt"
    wanted = b"fullscreen:true" if on else b"fullscreen:false"
    try:
        old = path.read_bytes() if path.is_file() else b""
        if not old and not on:
            return
        new, found = re.subn(rb"(?m)^fullscreen:[^\r\n]*", wanted, old)
        if not found:
            new = old + (b"\n" if old and not old.endswith(b"\n") else b"") + wanted + b"\n"
        if new == old:
            return
        with open(path, "r+b" if path.exists() else "xb") as handle:
            handle.write(new)
            handle.truncate()
    except OSError as exc:
        raise InstanceError(f"Could not change the game's fullscreen setting. {disk.explain(exc)}") from exc


def java_options(text: object) -> list[str]:
    """The options in a line of text. Refuses what the launcher sets and what runs other code."""
    if not isinstance(text, str) or len(text) > MAX_JAVA_OPTIONS:
        raise InstanceError("These Java options are too long.")
    options = text.split()
    for option in options:
        shown = option[:60]
        if _OURS.match(option):
            raise InstanceError(f"Leave out {shown}. The launcher sets this itself; use Memory for the amount of RAM.")
        if _RUNS_CODE.match(option):
            raise InstanceError(f"Leave out {shown}. It can run other code or expose your account.")
        if not _ALLOWED.fullmatch(option) or '"' in option:
            raise InstanceError(f"{shown} isn't a Java option this launcher can use. Options start with -X or -D and have no spaces in them.")
    return options


def try_java_options(java: str, options: Sequence[str], memory_mb: int) -> None:
    """Start Java with these options once, without the game, so a wrong one is found here."""
    if preflight.probe_java(java).error:
        return  # Java itself is the problem, and the checks before Play say so.
    answer = preflight.probe_java(java, options=[f"-Xmx{memory_mb}M", *options])
    if answer.error:
        raise InstanceError(f"Java doesn't start with these options, so they were not saved. It said: {answer.version_text[:200] or answer.error}")
