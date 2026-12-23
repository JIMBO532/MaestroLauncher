"""The player's saved skins: one folder for this PC, whatever account or game folder is in use.

Each picture is ``<id>.png`` with an id made here, never a name the player
typed. ``library.json`` holds the names and models. The pictures are what
counts: one without an entry (the list was damaged, or the file came back from
the Recycle Bin) is shown again under a plain name, and an entry without its
picture is not shown.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import stat
import threading
import time
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Iterable, Optional

from core import disk
from core.auth import atomic_write_bytes
from core.skins import MAX_SKIN_BYTES, VARIANTS, InvalidSkin, SkinError, validate_skin_png

MANIFEST = "library.json"
DAMAGED = "library.damaged.json"
NAME_LENGTH = 40
UNNAMED = "Skin"

_MAX_MANIFEST = 8 * 1024 * 1024
_ID_RE = re.compile(r"[0-9a-f]{32}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_UNSEEN_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")  # controls and text-direction marks
_lock = threading.RLock()

_GONE = "That skin is not in your saved skins any more."


class SkinLibraryError(SkinError):
    """Plain words about the saved skins."""


@dataclass(frozen=True)
class SavedSkin:
    id: str
    name: str
    variant: str  # "classic" or "slim"
    sha256: str
    created_at: float
    last_used_at: float = 0  # 0 until it is worn from here
    # Minecraft serves an uploaded skin as a PNG of its own: the same picture, other bytes.
    worn_sha256: str = ""


# -- names --------------------------------------------------------------------


def _clean(name: object) -> str:
    if not isinstance(name, str):
        return ""
    visible = _UNSEEN_RE.sub("", " ".join(name[:1000].split()))
    return " ".join(visible.split())[:NAME_LENGTH].strip()


def name_from_file(file_name: str) -> str:
    """A name to start with, from the name of the file a skin came from."""
    last = re.split(r"[\\/]", str(file_name))[-1]
    return _clean(re.sub(r"\.png\s*\Z", "", last, flags=re.IGNORECASE).replace("_", " ")) or UNNAMED


# -- the folder ---------------------------------------------------------------


def _not_changed(exc: OSError) -> SkinLibraryError:
    return SkinLibraryError(f"Your saved skins could not be changed. {disk.explain(exc)}")


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _picture(path: Path) -> Optional[bytes]:
    """The skin in ``path``, or None when there is no usable one. Links are not followed."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SKIN_BYTES:
            return None
        data = _read_bytes(path)
        validate_skin_png(data)
        return data
    except (OSError, InvalidSkin):
        return None


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _moment(value: object) -> float:
    usable = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value < 1e11
    return value if usable else 0  # type: ignore[return-value]


def _entry(raw: object) -> Optional[SavedSkin]:
    if not isinstance(raw, dict):
        return None
    skin_id, sha, worn = raw.get("id"), raw.get("sha256"), raw.get("worn_sha256")
    if not (isinstance(skin_id, str) and _ID_RE.fullmatch(skin_id) and isinstance(sha, str) and _SHA_RE.fullmatch(sha)):
        return None
    variant = raw.get("variant")
    return SavedSkin(
        id=skin_id, name=_clean(raw.get("name")) or UNNAMED, variant="slim" if variant == "slim" else "classic", sha256=sha,
        created_at=_moment(raw.get("created_at")), last_used_at=_moment(raw.get("last_used_at")),
        worn_sha256=worn if isinstance(worn, str) and _SHA_RE.fullmatch(worn) else "",
    )


def _manifest(folder: Path) -> tuple[list, bool]:
    """The raw entries, and whether the file is damaged. Raises when it is only out of reach for now."""
    path = folder / MANIFEST
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_MANIFEST:
            return [], True
        data = _read_bytes(path)
    except (FileNotFoundError, NotADirectoryError):
        return [], False
    except OSError as exc:
        raise SkinLibraryError(f"Your saved skins could not be read. {disk.explain(exc)}") from exc
    try:
        entries = json.loads(data)["skins"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return [], True
    return (entries, False) if isinstance(entries, list) else ([], True)


def _load(folder: Path) -> tuple[list[SavedSkin], set[str], bool]:
    """Every entry, the ids of those whose picture is fine, and whether the list is damaged."""
    raw, damaged = _manifest(folder)
    found: dict[str, SavedSkin] = {}
    for item in raw:
        entry = _entry(item)
        if entry and entry.id not in found:
            found[entry.id] = entry
    usable, pictures = set(), set()
    for entry in found.values():
        data = _picture(folder / f"{entry.id}.png")
        if data is not None and _sha(data) == entry.sha256:
            usable.add(entry.id)
            pictures.add(entry.sha256)
    try:
        files = sorted(folder.iterdir())
    except OSError:
        files = []
    for path in files:
        if path.suffix != ".png" or not _ID_RE.fullmatch(path.stem) or path.stem in found:
            continue
        data = _picture(path)
        if data is None or _sha(data) in pictures:
            continue
        try:
            changed = path.stat().st_mtime
        except OSError:
            changed = 0
        found[path.stem] = SavedSkin(path.stem, UNNAMED, "classic", _sha(data), _moment(changed))
        usable.add(path.stem)
        pictures.add(_sha(data))
    return list(found.values()), usable, damaged


def _save(folder: Path, entries: Iterable[SavedSkin], damaged: bool) -> None:
    """Raises OSError."""
    if damaged:
        disk.replace(folder / MANIFEST, folder / DAMAGED)
    content = {"version": 1, "skins": [asdict(entry) for entry in entries]}
    atomic_write_bytes(folder / MANIFEST, json.dumps(content, ensure_ascii=False, indent=1).encode("utf-8"))


def _change(library_dir: Path | str, skin_id: str, **fields: object) -> SavedSkin:
    folder = Path(library_dir)
    with _lock:
        entries, _usable, damaged = _load(folder)
        for index, entry in enumerate(entries):
            if entry.id == skin_id:
                entries[index] = replace(entry, **fields)  # type: ignore[arg-type]
                try:
                    _save(folder, entries, damaged)
                except OSError as exc:
                    raise _not_changed(exc) from exc
                return entries[index]
    raise SkinLibraryError(_GONE)


# -- what the launcher does with it -------------------------------------------


def list_skins(library_dir: Path | str) -> list[SavedSkin]:
    """Every saved skin that can be shown, the one used or added last first."""
    with _lock:
        entries, usable, _damaged = _load(Path(library_dir))
    return sorted((entry for entry in entries if entry.id in usable), key=lambda entry: -max(entry.created_at, entry.last_used_at))


def skin_png(library_dir: Path | str, skin_id: str) -> bytes:
    """The picture of one saved skin."""
    folder = Path(library_dir)
    with _lock:
        entries, usable, _damaged = _load(folder)
        if any(entry.id == skin_id for entry in entries if entry.id in usable):
            data = _picture(folder / f"{skin_id}.png")
            if data is not None:
                return data
    raise SkinLibraryError(_GONE)


def add_skin(library_dir: Path | str, png_bytes: bytes, name: str, variant: str = "classic") -> SavedSkin:
    """Save a skin. One that is there already comes back as it is, with its own name and model."""
    validate_skin_png(png_bytes)
    if variant not in VARIANTS:
        raise SkinLibraryError('Pick a model: "classic" (wide arms) or "slim" (thin arms).')
    folder, sha = Path(library_dir), _sha(png_bytes)
    with _lock:
        entries, usable, damaged = _load(folder)
        same = next((entry for entry in entries if entry.sha256 == sha), None)
        if same is None or same.id not in usable:
            same = next((entry for entry in entries if entry.worn_sha256 == sha and entry.id in usable), same)
        if same is not None and same.id in usable:
            return same
        saved = same or SavedSkin(uuid.uuid4().hex, _clean(name) or UNNAMED, variant, sha, time.time())
        path = folder / f"{saved.id}.png"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, png_bytes)
            if same is None:
                try:
                    _save(folder, [saved, *entries], damaged)
                except OSError:
                    path.unlink(missing_ok=True)
                    raise
        except OSError as exc:
            raise SkinLibraryError(f"The skin could not be saved on this PC. {disk.explain(exc)}") from exc
        return saved


def rename_skin(library_dir: Path | str, skin_id: str, new_name: str) -> SavedSkin:
    name = _clean(new_name)
    if not name:
        raise SkinLibraryError("Type a name for the skin first.")
    return _change(library_dir, skin_id, name=name)


def set_variant(library_dir: Path | str, skin_id: str, variant: str) -> SavedSkin:
    if variant not in VARIANTS:
        raise SkinLibraryError('Pick a model: "classic" (wide arms) or "slim" (thin arms).')
    return _change(library_dir, skin_id, variant=variant)


def mark_used(library_dir: Path | str, skin_id: str, worn_png: Optional[bytes] = None) -> SavedSkin:
    """Remember that a skin was put on now, and the copy of it that Minecraft serves."""
    worn = {"worn_sha256": _sha(worn_png)} if worn_png else {}
    return _change(library_dir, skin_id, last_used_at=time.time(), **worn)


def delete_skin(library_dir: Path | str, skin_id: str) -> None:
    """Move the picture to the Recycle Bin and forget the skin."""
    folder = Path(library_dir)
    with _lock:
        entries, _usable, damaged = _load(folder)
        if not any(entry.id == skin_id for entry in entries):
            raise SkinLibraryError(_GONE)
        path = folder / f"{skin_id}.png"
        try:
            if path.is_symlink() or path.is_junction():
                path.unlink()  # The Recycle Bin would get what it leads to.
            elif path.is_file() and not disk.recycle(path, ask_before_erasing=True):
                raise SkinLibraryError("Windows could not move the skin to the Recycle Bin. It was not deleted.")
            _save(folder, [entry for entry in entries if entry.id != skin_id], damaged)
        except OSError as exc:
            raise _not_changed(exc) from exc


def find_worn(saved: Iterable[SavedSkin], sha256: str, variant: Optional[str]) -> Optional[SavedSkin]:
    """Which of ``list_skins`` is the skin with this SHA-256 and model. ``variant`` is None when only the picture is known."""
    model = variant.lower() if variant else None
    return next((entry for entry in saved if sha256 and sha256 in (entry.sha256, entry.worn_sha256)
                 and model in (None, entry.variant)), None)
