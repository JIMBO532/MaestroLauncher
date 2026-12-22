"""Worlds: listing, copying, deleting and restoring never lose one.

Run with python -B scripts/test_worldfiles.py. The Recycle Bin is a local folder.
"""

from __future__ import annotations

import gzip
import logging
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import backups, disk, installer, instances, worldfiles  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402

VERSION = "1.21.1"


class Killed(BaseException):
    """The launcher was ended in Task Manager."""


def level(name: Optional[str] = "Home", version: str = VERSION, played: int = 1_700_000_000_000) -> bytes:
    def text(value: str) -> bytes:
        data = value.encode()
        return struct.pack(">H", len(data)) + data

    body = b"\x0a" + text("") + b"\x0a" + text("Data") + b"\x03" + text("DataVersion") + struct.pack(">i", 3955)
    if name is not None:
        body += b"\x08" + text("LevelName") + text(name)
    body += b"\x04" + text("LastPlayed") + struct.pack(">q", played)
    body += b"\x0a" + text("Version") + b"\x08" + text("Name") + text(version) + b"\x00"
    return gzip.compress(body + b"\x00\x00")


def put(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-worlds-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.game, self.bin = self.root / "game", self.root / "bin"
        self.bin.mkdir()
        self.recycle = self.enterContext(patch.object(disk, "recycle", side_effect=self.bin_it))
        self.item = instances.create(self.game, "Quiet Valley", VERSION, "fabric")
        self.source = Source(self.game, self.item.directory, "Quiet Valley", VERSION, "fabric", False)
        self.saves = self.item.directory / "saves"
        self.zips = self.game / backups.FOLDER
        self.world("W", b"old")

    def bin_it(self, path: Path, **_) -> bool:
        path.rename(self.bin / f"{len(list(self.bin.iterdir()))}-{path.name}")
        return True

    def world(self, folder: str, blocks: bytes, saves: Optional[Path] = None, **about) -> Path:
        path = (saves or self.saves) / folder
        put(path / "level.dat", level(**about))
        put(path / "region" / "r.0.0.mca", blocks)
        return path

    def blocks(self, folder: str = "W") -> bytes:
        return (self.saves / folder / "region" / "r.0.0.mca").read_bytes()

    def backup(self) -> str:
        return backups.save(self.game, self.saves, ["W"]).name

    def archive(self, entries: dict[str, bytes], number: int = 0) -> str:
        name = f"Worlds-20260101-00000{number}-{'0' * 8}-{'0' * 20}.zip"
        self.zips.mkdir(exist_ok=True)
        with zipfile.ZipFile(self.zips / name, "w") as file:
            for path, data in entries.items():
                info = zipfile.ZipInfo(path)
                info.filename = path  # ZipInfo tidies some names
                file.writestr(info, data)
        return name


class Listing(Base):
    def test_what_a_world_says(self) -> None:
        self.world("Older", b"12345", name="<b>Cave</b>", version="1.20.1", played=1_600_000_000_000)
        first, second = worldfiles.list_worlds(self.source)
        self.assertEqual((first.folder, first.name, first.version, first.last_played, first.readable),
                         ("W", "Home", VERSION, 1_700_000_000, True))
        self.assertEqual((second.name, second.version, second.root), ("<b>Cave</b>", "1.20.1", "own"))
        self.assertEqual(second.size, 5 + (self.saves / "Older" / "level.dat").stat().st_size)

    def test_damaged_worlds_are_listed_by_their_folder(self) -> None:
        good = level()
        bomb = b"\x0a\x00\x00\x09\x00\x04Data\x00\x7f\xff\xff\xff"
        for number, data in enumerate((b"", b"nonsense", good[:-20], good[:30], gzip.compress(b"\x0a\x00\x00\x00"), gzip.compress(bomb),
                                       gzip.compress(b"\x0a\x00\x00\x08\x00\x04Data\x00\x01a\x00"), level(name=None), level(name="  "))):
            put(self.saves / f"bad{number}" / "level.dat", data)
        found = {item.folder: item for item in worldfiles.list_worlds(self.source)}
        self.assertEqual(len(found), 10)
        self.assertEqual([found[f"bad{n}"].readable for n in range(9)], [False] * 7 + [True] * 2)
        self.assertEqual({item.name for key, item in found.items() if key != "W"}, {f"bad{n}" for n in range(9)})

    def test_none_and_shared(self) -> None:
        empty = instances.create(self.game, "Empty", VERSION, "fabric")
        self.assertEqual(worldfiles.list_worlds(Source(self.game, empty.directory, "Empty", VERSION, "fabric", False)), [])
        folder = installer.variant_instance(VERSION, "optimized", self.game)
        built_in = Source(self.game, folder, "Optimized", VERSION, "fabric", True)
        self.assertEqual(worldfiles.list_worlds(built_in), [])
        self.world("Root", b"r", self.game / "saves")
        self.world("Local", b"l", folder / "saves")
        self.world("Everyone", b"e", installer.shared_data_directory(self.game) / "saves")
        self.assertEqual({(item.root, item.folder) for item in worldfiles.list_worlds(built_in)},
                         {("game", "Root"), ("own", "Local"), ("shared", "Everyone")})
        installer.link_shared_data(folder, self.game)
        self.assertEqual({item.root for item in worldfiles.list_worlds(built_in)}, {"shared"})
        self.assertEqual(len(worldfiles.list_worlds(built_in)), 3)

    def test_only_listed_names(self) -> None:
        put(self.root / "outside" / "level.dat")
        for root, folder in (("own", "../../../../outside"), ("own", ""), ("own", "."), ("own", "Nope"), ("shared", "W"), ("x", "W"),
                             ("own", str(self.root / "outside"))):
            for action in (worldfiles.delete, worldfiles.duplicate):
                with self.assertRaises(InstanceError):
                    action(self.source, root, folder)


class CopyAndDelete(Base):
    def test_copies_are_separate(self) -> None:
        put(self.saves / "W" / "session.lock")
        self.assertEqual(worldfiles.duplicate(self.source, "own", "W"), "W - copy")
        self.assertEqual(worldfiles.duplicate(self.source, "own", "W"), "W - copy 2")
        put(self.saves / "W" / "region" / "r.0.0.mca", b"changed")
        self.assertEqual((self.blocks("W - copy"), self.blocks("W - copy 2")), (b"old", b"old"))
        self.assertFalse((self.saves / "W - copy" / "session.lock").exists())
        self.assertEqual(list(self.zips.iterdir()), [])

    def test_a_full_disk_leaves_no_half_world(self) -> None:
        with patch.object(worldfiles.shutil, "disk_usage", return_value=type("D", (), {"free": 10})()):
            with self.assertRaisesRegex(InstanceError, "free space"):
                worldfiles.duplicate(self.source, "own", "W")
        with patch.object(worldfiles.shutil, "copyfile", side_effect=OSError(28, "No space left")), self.assertRaises(InstanceError):
            worldfiles.duplicate(self.source, "own", "W")
        self.assertEqual([path.name for path in self.saves.iterdir()], ["W"])

    def test_delete_goes_to_the_bin_whole(self) -> None:
        worldfiles.delete(self.source, "own", "W")
        self.assertEqual(list(self.saves.iterdir()), [])
        self.assertTrue((self.bin / "0-W" / "level.dat").exists())
        self.world("W", b"old")
        self.recycle.side_effect = lambda path, **_: False
        with self.assertRaisesRegex(InstanceError, "not deleted"):
            worldfiles.delete(self.source, "own", "W")
        self.assertEqual(self.blocks(), b"old")

    def test_links_are_never_followed(self) -> None:
        outside = put(self.root / "outside" / "file").parent
        installer._make_directory_link(self.saves / "W" / "datapacks", outside)
        name = self.archive({"W/level.dat": level(), "W/region/r.0.0.mca": b"new"})
        for action in (lambda: worldfiles.delete(self.source, "own", "W"), lambda: worldfiles.duplicate(self.source, "own", "W"),
                       lambda: worldfiles.restore(self.source, name, "W")):
            with self.assertRaises(InstanceError):
                action()
        self.assertEqual((self.blocks(), (outside / "file").read_bytes()), (b"old", b"x"))

    @unittest.skipUnless(os.name == "nt", "Windows locks open files")
    def test_a_world_in_use(self) -> None:
        with open(self.saves / "W" / "region" / "r.0.0.mca", "rb"), self.assertRaises(InstanceError):
            worldfiles.delete(self.source, "own", "W")
        self.assertEqual(self.blocks(), b"old")


class Restore(Base):
    def test_backups_are_listed(self) -> None:
        self.assertEqual(worldfiles.list_archives(self.game), [])
        name = self.backup()
        put(self.zips / "Worlds-20260101-000000-00000000-00000000000000000000.zip", b"not a zip")
        put(self.zips / "holiday.zip")
        found, = worldfiles.list_archives(self.game)
        self.assertEqual((found.name, found.worlds), (name, (("W", "Home", VERSION),)))
        self.assertGreater(found.created, 1_700_000_000)

    def test_back_and_forth_loses_nothing(self) -> None:
        old = self.backup()
        put(self.saves / "W" / "region" / "r.0.0.mca", b"newer")
        put(self.saves / "W" / "region" / "added.mca", b"added")
        done = worldfiles.restore(self.source, old, "W")
        self.assertEqual((done.folder, self.blocks()), ("W", b"old"))
        self.assertFalse((self.saves / "W" / "region" / "added.mca").exists())
        self.assertEqual((next(self.bin.iterdir()) / "region" / "added.mca").read_bytes(), b"added")
        worldfiles.restore(self.source, done.safety, "W")
        self.assertEqual(self.blocks(), b"newer")
        self.assertEqual([path.suffix for path in self.zips.iterdir()], [".zip"] * 3)

    def test_as_a_copy_and_after_a_delete(self) -> None:
        name = self.backup()
        put(self.saves / "W" / "region" / "r.0.0.mca", b"newer")
        self.assertEqual(worldfiles.restore(self.source, name, "W", as_copy=True), worldfiles.Restored("W - restored", None))
        self.assertEqual((self.blocks(), self.blocks("W - restored")), (b"newer", b"old"))
        worldfiles.delete(self.source, "own", "W")
        self.assertEqual(worldfiles.restore(self.source, name, "W"), worldfiles.Restored("W", None))
        self.assertEqual(self.blocks(), b"old")

    def test_a_world_that_lost_its_level_dat(self) -> None:
        name = self.backup()
        (self.saves / "W" / "level.dat").unlink()
        self.assertIsNone(worldfiles.restore(self.source, name, "W").safety)
        self.assertEqual(self.blocks(), b"old")
        self.assertEqual(self.recycle.call_args.kwargs, {"ask_before_erasing": True})
        self.assertEqual(len(list(self.bin.iterdir())), 1)

    def test_a_shared_world_goes_back_where_it_was(self) -> None:
        saves = installer.shared_data_directory(self.game) / "saves"
        self.world("S", b"shared", saves)
        built_in = Source(self.game, installer.variant_instance(VERSION, "optimized", self.game), "O", VERSION, "fabric", True)
        name = backups.save(self.game, saves, ["S"]).name
        put(saves / "S" / "region" / "r.0.0.mca", b"newer")
        worldfiles.restore(built_in, name, "S")
        self.assertEqual((saves / "S" / "region" / "r.0.0.mca").read_bytes(), b"shared")

    def test_hostile_and_damaged_archives(self) -> None:
        good = {"W/level.dat": level(), "W/region/r.0.0.mca": b"new"}
        for number, bad in enumerate(("../evil.txt", "W/../../evil.txt", "/evil.txt", "C:/evil.txt", "W/a:b", "W\\..\\evil", "W/con", "loose.txt", "W/LEVEL.dat")):
            with self.subTest(bad=bad):
                name = self.archive({**good, bad: b"evil"})
                self.assertEqual(worldfiles.list_archives(self.game), [])
                with self.assertRaises(InstanceError):
                    worldfiles.restore(self.source, name, "W")
        name = self.archive(good)
        data = bytearray((self.zips / name).read_bytes())
        data[data.index(b"new")] ^= 0xFF
        (self.zips / name).write_bytes(data)
        with self.assertRaisesRegex(InstanceError, "damaged"):
            worldfiles.restore(self.source, name, "W")
        for name in ("../x.zip", "holiday.zip", "", None, "Worlds-20260101-000009-00000000-00000000000000000000.zip"):
            with self.assertRaises(InstanceError):
                worldfiles.restore(self.source, name, "W")
        self.assertEqual(self.blocks(), b"old")
        self.assertEqual([path.name for path in self.saves.iterdir()], ["W"])
        self.assertEqual([path for path in self.root.rglob("evil*")], [])

    def test_stopped_or_failing_at_every_move(self) -> None:
        name = self.backup()
        real = os.rename
        for kind in (Killed, OSError(5, "Access is denied")):
            for stop in range(1, 5):
                put(self.saves / "W" / "region" / "r.0.0.mca", b"newer")
                moves = 0

                def rename(source, target):
                    nonlocal moves
                    moves += 1
                    if moves == stop or (kind is Killed and moves > stop):
                        raise kind
                    real(source, target)

                with patch.object(os, "rename", rename):
                    try:
                        worldfiles.restore(self.source, name, "W")
                        done = True
                    except (Killed, InstanceError):
                        done = False
                with self.subTest(kind=kind, stop=stop, done=done):
                    if (self.saves / "W").exists():
                        self.assertIn(self.blocks(), (b"old",) if done else (b"newer", b"old"))
                    else:  # Killed between the two moves: both the folder and its ZIP are in the backups folder.
                        self.assertIs(kind, Killed)
                        aside, = self.zips.glob("Replaced-*-W")
                        self.assertEqual((aside / "region" / "r.0.0.mca").read_bytes(), b"newer")
                        real(aside, self.saves / "W")
                    newest = worldfiles.list_archives(self.game)[0]
                    self.assertTrue(newest.worlds)


if __name__ == "__main__":
    unittest.main(verbosity=2)
