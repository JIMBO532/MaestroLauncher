"""The screenshots of every instance: list, small and large pictures, delete.

Built-in versions share one folder through links, so links are skipped and that
folder is read once, where it really is. A picture is known by its place and
file name, both looked up again on every call.
"""

from __future__ import annotations

import io
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from core import disk, installer, instances, mrpack
from core.instances import InstanceError, checked_path

FOLDER = "screenshots"
PICTURE = re.compile(r"[^\\/:*?\"<>|]{1,200}\.(png|jpe?g)", re.IGNORECASE)
MAX_BYTES = 80 * 1024 * 1024
MAX_PIXELS = 120_000_000  # a 16K screenshot is 132 million; 8K is 33


class ScreenshotError(RuntimeError):
    """Plain words."""


@dataclass(frozen=True)
class Shot:
    place: str  # "shared", "game" or the folder name of an instance
    name: str
    taken: int
    size: int
    where: str  # the instance's name, "" for the shared ones


def _places(game: Path) -> dict[str, tuple[Path, str]]:
    found = {"shared": (installer.shared_data_directory(game) / FOLDER, ""), "game": (game / FOLDER, "")}
    names = {item.directory.name: item.name for item in instances.list_instances(game)}
    names |= {pack.directory.name: pack.name for pack in mrpack.list_packs(game)}
    try:
        folders = sorted((game / installer.INSTANCES_DIRNAME).iterdir())
    except OSError:
        folders = []
    for folder in folders:
        found[folder.name] = (folder / FOLDER, names.get(folder.name, folder.name))
    usable = {}
    for place, (path, where) in found.items():
        try:
            checked_path(game, path)
            if path.is_dir():
                usable[place] = (path, where)
        except (InstanceError, OSError):
            continue  # A link: what it leads to is listed where it is, or is none of ours.
    return usable


def list_shots(game: Path) -> list[Shot]:
    """Newest first."""
    found = []
    for place, (folder, where) in _places(game).items():
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            try:
                info = path.lstat()
                if PICTURE.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                    found.append(Shot(place, path.name, int(info.st_mtime), info.st_size, where))
            except OSError:
                continue
    return sorted(found, key=lambda shot: (-shot.taken, shot.name))


def find(game: Path, place: str, name: str) -> Path:
    """The file, if it is one that :func:`list_shots` lists."""
    folder = _places(game).get(place) if isinstance(place, str) else None
    if folder and isinstance(name, str) and PICTURE.fullmatch(name):
        path = checked_path(game, folder[0] / name)
        if path.is_file():
            return path
    raise ScreenshotError("That screenshot is not there any more. Refresh the list.")


def _open(path: Path) -> Image.Image:
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ScreenshotError("This picture is too large to show here. Open its folder instead.")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)  # The limit below is ours.
            image = Image.open(io.BytesIO(path.read_bytes()), formats=("PNG", "JPEG"))
        if image.width * image.height > MAX_PIXELS:
            raise ScreenshotError("This picture is too large to show here. Open its folder instead.")
        image.load()
        return image.convert("RGB")
    except ScreenshotError:
        raise
    except (OSError, SyntaxError, ValueError, EOFError, MemoryError, Image.DecompressionBombError) as exc:
        raise ScreenshotError("This picture is damaged and can't be shown.") from exc


def picture(path: Path, longest: int) -> bytes:
    """The picture as a JPEG of at most ``longest`` pixels on its long side."""
    image = _open(path)
    image.thumbnail((longest, longest), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()


def clipboard_formats(path: Path) -> tuple[bytes, bytes]:
    """(device-independent bitmap, PNG) of the full picture, for the clipboard."""
    image = _open(path)
    bitmap, png = io.BytesIO(), io.BytesIO()
    image.save(bitmap, format="BMP")
    image.save(png, format="PNG", compress_level=1)
    return bitmap.getvalue()[14:], png.getvalue()  # Without the header that only a .bmp file has.


def delete(game: Path, place: str, name: str) -> None:
    if not disk.recycle(find(game, place, name), ask_before_erasing=True):
        raise ScreenshotError("Windows could not move it to the Recycle Bin. Close anything that shows it, then try again.")
