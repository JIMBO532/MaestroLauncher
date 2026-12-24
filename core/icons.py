"""An instance's own picture. Re-encoded on the way in, so only a small square PNG we wrote is ever used."""

from __future__ import annotations

import io
import os
import tempfile
import warnings
from pathlib import Path
from typing import Optional

from PIL import Image

from core import disk
from core.instances import InstanceError, Source, checked_path

NAME = "maestro-icon.png"
SHORTCUT_NAME = "maestro-icon.ico"  # what a Windows shortcut can show
SIDE = 128
MAX_BYTES = 10 * 1024 * 1024
MAX_SIDE = 8192
_KEPT_LIMIT = 200 * 1024  # a 128 x 128 PNG cannot be larger


def _square(data: bytes) -> Image.Image:
    if len(data) > MAX_BYTES:
        raise InstanceError("That picture is too large. Choose one of at most 10 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data), formats=("PNG", "JPEG"))
        if not (16 <= image.width <= MAX_SIDE and 16 <= image.height <= MAX_SIDE):
            raise InstanceError("Choose a picture between 16 and 8192 pixels on each side.")
        image.load()
        image = image.convert("RGBA")
    except InstanceError:
        raise
    except (OSError, SyntaxError, ValueError, EOFError, MemoryError, Image.DecompressionBombError) as exc:
        raise InstanceError("That file is not a PNG or JPEG picture, or it is damaged.") from exc
    side = min(image.size)
    left, top = (image.width - side) // 2, (image.height - side) // 2
    # Pixel art stays sharp when it is made larger.
    how = Image.Resampling.NEAREST if side < SIDE else Image.Resampling.LANCZOS
    return image.crop((left, top, left + side, top + side)).resize((SIDE, SIDE), how)


def _write(path: Path, image: Image.Image, **options) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".icon-", delete=False) as handle:
        temp = Path(handle.name)
    try:
        image.save(temp, **options)
        disk.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def save(source: Source, picture: Path) -> None:
    """Use this picture for the instance."""
    if source.shared:
        raise InstanceError("Only your own instances and modpacks can have a picture.")
    try:
        with open(picture, "rb") as file:
            image = _square(file.read(MAX_BYTES + 1))
        for name in (NAME, SHORTCUT_NAME):
            checked_path(source.game, source.folder / name)
        _write(source.folder / SHORTCUT_NAME, image, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (SIDE, SIDE)])
        _write(source.folder / NAME, image, format="PNG")
    except OSError as exc:
        raise InstanceError(f"Could not save the picture. {disk.explain(exc)}") from exc


def preview(picture: Path) -> Optional[bytes]:
    """What ``save`` would make of a picture, or None when it can't be used."""
    try:
        with open(picture, "rb") as file:
            image = _square(file.read(MAX_BYTES + 1))
    except (InstanceError, OSError):
        return None
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def clear(source: Source) -> None:
    try:
        for name in (NAME, SHORTCUT_NAME):
            checked_path(source.game, source.folder / name).unlink(missing_ok=True)
    except OSError as exc:
        raise InstanceError(f"Could not remove the picture. {disk.explain(exc)}") from exc


def read(folder: Path) -> Optional[bytes]:
    """The PNG, or None when there is none or it is not one of ours."""
    try:
        path = folder / NAME
        info = os.lstat(path)
        if info.st_size > _KEPT_LIMIT or path.is_symlink() or not path.is_file():
            return None
        data = path.read_bytes()
        with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
            return data if image.size == (SIDE, SIDE) else None
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return None
