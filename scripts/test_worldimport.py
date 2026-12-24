"""Import untrusted world ZIPs into private and shared saves, offline."""

from __future__ import annotations

import gzip
import os
import struct
import sys
import threading
import unittest
import zipfile
import zlib
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import backups, disk, installer, worldfiles, worldimport, worlds  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402
from test_worldfiles import Base, VERSION, level, put  # noqa: E402


class Worlds(Base):
    def make(self, files: dict, name: str = "New.zip") -> Path:
        path = self.root / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as saved:
            for key, data in files.items():
                saved.writestr(key, data)
        return path

    def bring(self, path: Path, **options) -> str:
        return worldimport.import_world(self.source, str(path), worldimport.inspect(path), **options)

    def test_root(self) -> None:
        data = level("§aHome§r")
        path = self.make({"LEVEL.DAT": data, "Session.Lock": b"x", "__MACOSX/other/level.dat": b"x",
                          "._x": b"x", "region/r.mca": b"data", "nested/level.dat": level()})
        found = worldimport.inspect(str(path))
        self.assertEqual((found.name, found.folder, found.version, found.data_version), ("Home", "New", VERSION, 3955))
        self.assertEqual((found.files, found.size), (3, len(data) + 4 + len(level())))
        self.assertEqual(self.bring(path), "New")
        self.assertEqual({p.name for p in (self.saves / "New").iterdir()}, {"level.dat", "region", "nested"})
        self.assertEqual(len(backups._scan(self.game, self.saves, ["New"])), 3)

    def test_nested_and_names(self) -> None:
        path = self.make({"Readme": b"outside", "__MACOSX/level.dat": b"", "a/-W? ./LeVel.dat": level(None),
                          "a/-W? ./region/x": b"ok", "a/-W? ./": b"", "a/-W? ./._x": b""})
        found = worldimport.inspect(path)
        self.assertEqual((found.name, found.folder, found.files), ("W", "W", 2))
        self.assertEqual(self.bring(path), "W 2")
        self.assertEqual(self.blocks(), b"old")
        self.assertEqual((self.saves / "W 2/region/x").read_bytes(), b"ok")
        for folder, title, expected in (("con", "Nice", "Nice"), ("NUL.txt", "aux", "Imported world"),
                                        ("?", "A" * 250, "A" * 64)):
            found = worldimport.inspect(self.make({folder + "/level.dat": level(title)}))
            self.assertEqual(found.folder, expected)
            self.assertLessEqual(len(found.name), 200)

    def test_zero_and_two(self) -> None:
        for files, reason in (({"__MACOSX/level.dat": level()}, "No world"),
                              ({"one/level.dat": level(), "two/LEVEL.DAT": level()}, "more than one")):
            with self.assertRaisesRegex(InstanceError, reason):
                worldimport.inspect(self.make(files))

    def test_a_second_world_inside_the_first(self) -> None:
        path = self.make({"A/level.dat": level(), "A/region/r": b"a", "A/saves/B/level.dat": level(), "A/saves/B/Region/r": b"b"})
        with self.assertRaisesRegex(InstanceError, "more than one world"):
            worldimport.inspect(path)

    def test_bad_paths_even_outside(self) -> None:
        link = zipfile.ZipInfo("other")
        link.external_attr = 0o120777 << 16
        for bad in ("../x", "/x", "C:x", "a/../x", "__MACOSX/../x", "A/LEVEL.DAT", "a/NUL.txt", "a/x.pem",
                    "a/launcher_account.json", "a/dir/X", "a/dir", "a/Dir/y", "a/dir/x/y", link):
            with self.subTest(path=bad), self.assertRaises(InstanceError):
                worldimport.inspect(self.make({"a/level.dat": level(), "a/dir/x": b"x", bad: b""}))

    def test_encrypted_and_lying_sizes(self) -> None:
        for offset, value in ((8, 1), (24, 2), (24, 4), (24, 0)):
            path = self.make({"level.dat": level(), "region/r": b"abc"})
            data = bytearray(path.read_bytes())
            start = data.rindex(b"PK\x01\x02")
            struct.pack_into("<H" if offset == 8 else "<I", data, start + offset, value)
            path.write_bytes(data)
            with self.assertRaisesRegex(InstanceError, "password" if offset == 8 else ""):
                worldimport.inspect(path)

    def test_limits_and_damaged_level(self) -> None:
        path = self.make({"level.dat": level(), "blocks": b"ok"})
        for key, value in (("MAX_ENTRIES", 1), ("MAX_BYTES", len(level()))):
            with patch.object(worldimport, key, value), self.assertRaises(InstanceError):
                worldimport.inspect(path)
        bomb = gzip.compress(gzip.decompress(level()) + bytes(4096))
        with patch.object(worldfiles, "LEVEL_LIMIT", 512):
            for bad in (bomb, bytes(513), level()[:-2], gzip.compress(b"\x0a\0\0")):
                with self.assertRaises(InstanceError):
                    worldimport.inspect(self.make({"level.dat": bad}))
            with self.assertRaisesRegex(InstanceError, "too large"):
                worldimport.inspect(self.make({"level.dat": bytes(513)}))
        for data in (gzip.compress(b"\x0a\0\0" * 3000 + bytes(3000)), level()[:-2]):
            with self.assertRaises(worlds.WorldError):
                worlds.read_level_dat(put(self.root / "bad", data))
        with patch.object(worlds, "LEVEL_LIMIT", 512), self.assertRaises(worlds.WorldError):
            worlds.read_level_dat(put(self.root / "bomb", bomb))
        with self.assertRaises(InstanceError):
            worldimport.inspect(put(self.root / "bad.zip"))

    def test_old_world_and_comparisons(self) -> None:
        old = gzip.compress(b"\x0a\0\0\x0a\0\x04Data\0\0")
        early = worldimport.inspect(self.make({"level.dat": old}))
        self.assertEqual((early.data_version, early.version), (None, ""))
        recent = worldimport.inspect(self.make({"level.dat": level()}))
        self.assertEqual(worldimport.compare(recent, VERSION, self.game), "same")
        self.assertEqual(worldimport.compare(recent, "other", self.game), "unknown")
        with patch.object(worlds, "client_world_version", return_value=3955):
            for item, result in ((early, "older"), (recent, "same"), (replace(recent, data_version=3956), "newer"),
                                 (replace(recent, data_version=3954), "older")):
                self.assertEqual(worldimport.compare(item, VERSION, self.game), result)

    def test_shared_and_rename_race(self) -> None:
        shared = Source(self.game, self.item.directory, "Shared", VERSION, "fabric", True)
        self.world("w 2", b"there", self.game / "saves")
        path = self.make({"w/level.dat": level()})
        real = disk.rename

        def race(stage, target):
            if target.name == "w 3":
                target.mkdir()
            real(stage, target)

        with patch.object(disk, "rename", race):
            self.assertEqual(worldimport.import_world(shared, path, worldimport.inspect(path)), "w 4")
        saves = installer.shared_data_directory(self.game) / "saves"
        self.assertTrue((saves / "w 4/level.dat").exists())
        self.assertEqual(list((saves / "w 3").iterdir()), [])

    def test_a_drive_without_links(self) -> None:
        shared = Source(self.game, self.item.directory, "Shared", VERSION, "fabric", True)
        path = self.make({"Fresh/level.dat": level()})
        with patch.object(installer, "_make_directory_link", side_effect=OSError("exFAT")):
            worldimport.import_world(shared, path, worldimport.inspect(path))
        self.assertTrue((self.item.directory / "saves/Fresh/level.dat").exists(), "only there does the game look")

    def test_swapped_even_with_same_stamp(self) -> None:
        path = self.make({"level.dat": level("One")})
        found = worldimport.inspect(path)
        self.make({"level.dat": level("Two")})
        os.utime(path, ns=(found.stamp[1], found.stamp[1]))
        with self.assertRaisesRegex(InstanceError, "changed"):
            worldimport.import_world(self.source, path, replace(found, stamp=worldimport.inspect(path).stamp))
        with zipfile.ZipFile(path, "w") as saved:
            saved.writestr("level.dat", level())
            saved.writestr("region/r", b"one")
        found = worldimport.inspect(path)
        path.write_bytes(path.read_bytes().replace(b"one", b"two").replace(struct.pack("<I", zlib.crc32(b"one")), struct.pack("<I", zlib.crc32(b"two"))))
        os.utime(path, ns=(found.stamp[1], found.stamp[1]))
        self.assertEqual(worldimport.inspect(path).stamp, found.stamp)
        with self.assertRaisesRegex(InstanceError, "changed"):
            worldimport.import_world(self.source, path, found)
        self.make({"level.dat": level(), "more": b"new"})
        with self.assertRaisesRegex(InstanceError, "changed"):
            worldimport.import_world(self.source, path, found)
        self.assertEqual(list(self.zips.iterdir()), [])

    def test_full_cancel_and_move_failure(self) -> None:
        path = self.make({"level.dat": level(), "region/r": bytes(300000)})
        with patch.object(worldfiles.shutil, "disk_usage") as usage, self.assertRaisesRegex(InstanceError, "free space"):
            usage.return_value.free = 1
            self.bring(path)
        for last in (False, True):
            stop = threading.Event()
            ticks = []

            def progress(tick):
                ticks.append(tick.current)
                if (last and tick.current == tick.total) or (not last and tick.current >= 65536):
                    stop.set()

            with self.assertRaises(worldimport.ImportCancelled):
                self.bring(path, on_progress=progress, cancel_event=stop)
            self.assertEqual(ticks[-1] >= 300000, last)
        with patch.object(disk, "rename", side_effect=OSError(28, "full")), self.assertRaises(InstanceError):
            self.bring(path)
        self.assertEqual([p.name for p in self.saves.iterdir()], ["W"])
        self.assertEqual(list(self.zips.iterdir()), [])
        self.assertEqual(self.blocks(), b"old")

    def test_leftovers_of_a_killed_import(self) -> None:
        old, busy = self.zips / ".writing-abcd1234", self.zips / ".writing-abcd5678"
        for folder in (old, busy):
            folder.mkdir(parents=True)
            (folder / "level.dat").write_bytes(b"half")
        os.utime(old, (1, 1))
        self.bring(self.make({"level.dat": level()}))
        self.assertEqual(list(self.zips.iterdir()), [busy])


if __name__ == "__main__":
    unittest.main(verbosity=2)
