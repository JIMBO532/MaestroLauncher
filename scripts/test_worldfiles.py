"""Worlds: listing, copying, deleting and restoring never lose one.

Run with python -B scripts/test_worldfiles.py. The Recycle Bin is a local folder.
"""

from __future__ import annotations

import gzip
import logging
import msvcrt
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import backups, disk, installer, instances, worldfiles, worlds  # noqa: E402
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


class Hunted(Base):
    def test_a_world_that_is_open_is_not_copied(self) -> None:
        lock = put(self.saves / "W" / "session.lock", b"\xe2\x98\x83")
        with lock.open("r+b") as handle:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 3)
            for action in (self.backup, lambda: worldfiles.duplicate(self.source, "own", "W")):
                with self.assertRaisesRegex(InstanceError, "open"):
                    action()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 3)
        self.assertEqual([p.name for p in self.saves.iterdir()], ["W"])
        self.backup()

    def test_a_backup_goes_back_to_where_it_was_made(self) -> None:
        folder = installer.variant_instance(VERSION, "optimized", self.game)
        source = Source(self.game, folder, "Optimized", VERSION, "fabric", True)
        shared = self.world("Same", b"shared", installer.shared_data_directory(self.game) / "saves")
        own = self.world("Same", b"own", folder / "saves")
        name = backups.save(self.game, folder / "saves", ["Same"]).name
        put(own / "region" / "r.0.0.mca", b"changed")
        worldfiles.restore(source, name, "Same")
        self.assertEqual([(path / "region" / "r.0.0.mca").read_bytes() for path in (shared, own)], [b"shared", b"own"])

    def test_a_failed_restore_says_where_the_world_is(self) -> None:
        name, real = self.backup(), disk.rename

        def stuck(source, target, *rest, **more):
            if Path(target) == self.saves / "W":
                raise PermissionError(13, "in use")
            real(source, target, *rest, **more)

        with patch.object(disk, "rename", side_effect=stuck), self.assertRaisesRegex(InstanceError, "Replaced-.*-W"):
            worldfiles.restore(self.source, name, "W")

    def test_deleting_does_not_leave_a_world_renamed(self) -> None:
        real, calls = os.rename, []

        def busy(source, target):
            calls.append(1)
            if 1 < len(calls) < 14:  # A virus scanner looks at the folder that just appeared, for over a second.
                raise PermissionError(13, "in use")
            real(source, target)

        with patch.object(os, "rename", side_effect=busy):
            worldfiles.delete(self.source, "own", "W")
        self.assertEqual([p.name for p in self.bin.iterdir()], ["0-W"])

    def test_worlds_from_before_versions_had_numbers(self) -> None:
        old = gzip.compress(b"\x0a\x00\x00\x0a\x00\x04Data\x08\x00\x09LevelName\x00\x03Old\x00\x00")
        put(self.saves / "Old" / "level.dat", old)
        with patch.object(worlds, "client_world_version", return_value=3955):
            self.assertEqual([item.folder for item in worlds.worlds_needing_upgrade(self.saves, VERSION, self.game)], ["Old"])
            self.assertEqual(worlds.worlds_too_new(self.saves, VERSION, self.game), [])

    def test_an_emoji_in_a_name(self) -> None:
        java = "Cave \U0001f3f0".encode("utf-16", "surrogatepass").decode("utf-16")
        name = b"Cave \xed\xa0\xbc\xed\xbf\xb0"  # how Java writes it
        put(self.saves / "E" / "level.dat", gzip.compress(
            b"\x0a\x00\x00\x0a\x00\x04Data\x08\x00\x09LevelName" + struct.pack(">H", len(name)) + name + b"\x00\x00"))
        self.assertEqual({item.folder: item.name for item in worldfiles.list_worlds(self.source)}["E"], java)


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


class FromTheLauncher(Base):
    def setUp(self) -> None:
        super().setUp()
        from gui_web import app
        self.app = app
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}
        self.at = VERSION, self.item.variant

    def pushed(self, event: str) -> dict:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[:2] == ("worlds", event)][-1]

    def act(self, action: str, *more: object) -> dict:
        self.assertTrue(self.api.world_action(action, *self.at, "own", "W", *more)["ok"])
        self.assertFalse(self.api._busy)
        return self.pushed("onComplete")

    def test_everything_from_the_list(self) -> None:
        self.assertTrue(self.act("backup")["ok"])
        self.api.worlds_list(*self.at)
        listed = self.pushed("onList")
        self.assertEqual([(w["folder"], w["opens"], w["readable"]) for w in listed["worlds"]], [("W", True, True)])
        backup, = listed["backups"]
        self.assertEqual(backup["worlds"], [{"folder": "W", "name": "Home", "version": VERSION}])
        put(self.saves / "W" / "region" / "r.0.0.mca", b"newer")
        self.assertIn("newest backup", self.act("restore", backup["name"])["message"])
        self.assertEqual(self.blocks(), b"old")
        self.assertIn("W - restored", self.act("restore", backup["name"], True)["message"])
        self.assertIn("W - copy", self.act("duplicate")["message"])
        self.assertIn("Recycle Bin", self.act("delete")["message"])
        self.assertIn("not there any more", self.act("delete")["error"])
        self.assertFalse(self.api.world_action("explode", *self.at, "own", "W")["ok"])
        self.assertFalse(self.api.worlds_list(VERSION, "instance:nope")["ok"])

    def test_refused_while_it_runs(self) -> None:
        name = self.backup()
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.item.directory
        for action in ("backup", "duplicate", "delete", "restore"):
            self.assertIn("Close Minecraft first", self.act(action, name)["error"])
        self.api.worlds_list(*self.at)
        self.assertTrue(self.pushed("onList")["running"])
        self.assertEqual([path.name for path in self.saves.iterdir()], ["W"])

    def zip(self, name: str = "Map.zip", **files: bytes) -> Path:
        path = self.root / name
        with zipfile.ZipFile(path, "w") as file:
            for entry, data in (files or {"Sky/level.dat": level("Sky"), "Sky/region/r.0.0.mca": b"sky"}).items():
                file.writestr(entry, data)
        return path

    def drop(self, *paths: Path) -> dict:
        self.api._world_dropped({"dataTransfer": {"files": [{"name": path.name, "pywebviewFullPath": str(path)} for path in paths]}})
        return self.pushed("onFound")

    def test_a_dropped_world_is_looked_at_and_then_imported(self) -> None:
        found = self.drop(self.zip())
        self.assertEqual({**found, "size": 0}, {"ok": True, "id": found["id"], "name": "Sky", "version": VERSION, "size": 0, "file": "Map.zip"})
        self.assertNotIn(str(self.root), str(self.api._push.call_args_list), "the page never sees where the file is")
        self.assertEqual(self.api.world_import_check(found["id"], *self.at), {"ok": True, "fits": "same"})
        self.assertEqual([path.name for path in self.saves.iterdir()], ["W"])
        self.assertTrue(self.api.world_import(found["id"], *self.at)["ok"])
        self.assertIn("in the folder Sky.", self.pushed("onImported")["message"])
        self.assertNotIn("Sky", [call.args[2] for call in self.api._push.call_args_list if call.args[1] == "onResult"][-1], "it goes into the log")
        self.assertEqual((self.blocks("Sky"), self.blocks(), self.api._busy), (b"sky", b"old", False))
        self.assertIn("again", self.api.world_import(found["id"], *self.at)["error"], "it is used up")

    def test_choosing_a_world(self) -> None:
        self.assertFalse(self.api.world_pick()["ok"])
        self.api._window = window = MagicMock()
        window.create_file_dialog.return_value = None
        self.assertTrue(self.api.world_pick()["cancelled"])
        window.create_file_dialog.return_value = [str(self.zip())]
        self.assertTrue(self.api.world_pick()["ok"])
        self.assertEqual(self.pushed("onFound")["name"], "Sky")
        self.assertTrue(self.api.worlds_attach_dropzone()["ok"])
        window.dom.get_element.assert_called_with("#worlds-drop")
        window.dom.get_element.return_value = None
        self.assertFalse(self.api.worlds_attach_dropzone()["ok"])

    def test_what_is_not_one_world_is_refused(self) -> None:
        good = self.zip()
        self.drop(good)
        two = self.zip("Two.zip", **{"A/level.dat": level(), "B/level.dat": level()})
        for paths, words in (([], "Drop one"), ([good, two], "Drop one"), ([put(self.root / "a.png")], "Drop one"), ([two], "more than one world"),
                             ([self.zip("None.zip", readme=b"x")], "No world"), ([put(self.root / "Bad.zip")], "damaged")):
            answer = self.drop(*paths)
            self.assertFalse(answer["ok"])
            self.assertIn(words, answer["error"])
        self.assertIsNone(self.api._found_world, "the last look counts")
        self.assertFalse(self.api.world_import(1, *self.at)["ok"])
        with patch.object(self.app.LOG, "exception"), patch("core.worldimport.inspect", side_effect=RuntimeError("odd")):
            self.assertIn("could not be read", self.drop(good)["error"])

    def test_only_the_newest_look_counts(self) -> None:
        self.drop(self.zip())
        kept = self.api._found_world
        self.api._look_worker(self.zip("Late.zip"), kept[0] - 1)
        self.assertEqual((self.api._found_world, self.pushed("onFound")["file"]), (kept, "Map.zip"))
        self.api.world_import_cancel()
        self.assertIsNone(self.api._found_world)
        self.assertFalse(self.api.world_import_check(kept[0], *self.at)["ok"])

    def test_an_import_that_does_not_happen(self) -> None:
        number = self.drop(self.zip())["id"]
        self.assertFalse(self.api.world_import_check(number, VERSION, "instance:nope")["ok"])
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.item.directory
        self.api.world_import(number, *self.at)
        self.assertIn("Close Minecraft first", self.pushed("onImported")["error"])
        self.api._running_instance = installer.variant_instance(VERSION, "fabric", self.game)
        self.api.world_import(number, VERSION, "optimized")
        self.assertIn("Close Minecraft first", self.pushed("onImported")["error"], "built-in versions share their worlds")
        self.api._game.is_running.return_value = False
        self.api._busy = True
        self.assertFalse(self.api.world_import(number, *self.at)["ok"])
        self.api._busy = False
        real, dropped = self.app.Api._reporter, []

        def stop(api):
            report = real(api)
            return lambda progress: (dropped.append(api._look_into(self.zip("Next.zip"))), api.world_import_cancel(), report(progress))

        with patch.object(self.app.Api, "_reporter", stop):
            self.api.world_import(number, *self.at)
        self.assertTrue(self.pushed("onImported")["cancelled"])
        self.assertFalse(dropped[0]["ok"], "another zip waits, so this one can be tried again")
        self.api._push.side_effect = lambda channel, event, payload: event == "onBusy" and payload and self.api.world_import_cancel()
        self.api.world_import(number, *self.at)
        self.api._push.side_effect = None
        self.assertTrue(self.pushed("onImported").get("cancelled"), "Cancel at the very first moment counts")
        self.assertEqual(([path.name for path in self.saves.iterdir()], list(self.zips.glob(".writing-*")), self.api._busy), (["W"], [], False))
        self.api.world_import(number, *self.at)
        self.assertTrue(self.pushed("onImported")["ok"], "it can be tried again")

    def test_play_this_world(self) -> None:
        api, launch = self.api, self.app.launch
        api._account = Mock(access_token="t", username="T", uuid="0" * 32)
        api._signed_in = lambda: True
        api._restoring = False
        api._session_for_play = lambda account, directory: account
        api._ensure_instance_profile = lambda *args: VERSION
        api._confirm_world_state = lambda *args: True
        api._preflight_passes = Mock(return_value=False)
        for bad in ("../W", "a/b", "", 5, "x" * 300):
            self.assertFalse(api.play(*self.at, 2048, {"world": bad})["ok"], bad)
        self.assertTrue(api.play(*self.at, 2048, {"world": "W"})["ok"])
        self.assertEqual(api._preflight_passes.call_args.args[0]["join"], {"world": "W"}, "asked again with the same world")
        api._preflight_passes.return_value = True
        started = {}

        def start(*args, **options):
            started.update(options)
            raise launch.LaunchError("far enough")

        with patch.object(launch, "launch", side_effect=start):
            api.play(*self.at, 2048, {"world": "W"})
            self.assertEqual((started.pop("world"), started.pop("join")), ("W", None))
            api.play(*self.at, 2048, {"world": "Deleted meanwhile"})
            self.assertNotIn("world", started)


if __name__ == "__main__":
    unittest.main(verbosity=2)
