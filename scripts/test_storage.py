"""The storage cleaner only ever deletes what it said, and never a world, an instance or an account.

Run with python -B scripts/test_storage.py. The Recycle Bin is a local folder.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import backups, disk, installer, instances, storage  # noqa: E402
from core.instances import InstanceError  # noqa: E402
from test_worldfiles import level, put  # noqa: E402

CLIENT = {"client": {"url": "https://piston-data.mojang.com/v1/objects/x/client.jar"}}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-storage-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.game, self.bin = self.root / "game", self.root / "bin"
        self.bin.mkdir()
        self.recycle = self.enterContext(patch.object(disk, "recycle", side_effect=self.bin_it))
        self.version("1.20.1", component="java-runtime-gamma")
        self.version("fabric-loader-0.16.0-1.20.1", inherits="1.20.1")
        self.version("1.20.1-optimized", inherits="fabric-loader-0.16.0-1.20.1")
        self.version("1.21.1", component="java-runtime-delta")
        self.version("1.12.2")
        self.version("1.12.2-forge-14", inherits="1.12.2")
        for name in ("java-runtime-gamma", "java-runtime-delta", "java-runtime-alpha", "jre-legacy", "my-own-java"):
            put(self.game / "runtime" / name / "windows-x64" / name / "bin" / "java.exe", b"j" * 1000)
        self.item = instances.create(self.game, "Quiet Valley", "1.21.1", "fabric")
        self.log = put(self.item.directory / "logs" / "2026-01-01-1.log.gz", b"l" * 10)
        put(self.item.directory / "crash-reports" / "crash-1.txt", b"l" * 10)
        put(self.game / "launcher_logs" / "a.log", b"l" * 10)
        # Everything below must survive anything.
        self.precious = [
            put(self.game / "maestro-shared" / "saves" / "S" / "level.dat", level()),
            put(self.game / "saves" / "R" / "level.dat", level()),
            put(self.item.directory / "saves" / "I" / "level.dat", level()),
            put(self.item.directory / "mods" / "a.jar"), put(self.item.directory / "logs" / "keep.dat"),
            put(self.item.directory / "config" / "notes.txt"), put(self.game / "some_accounts.json"), put(self.game / "options.txt"),
            put(self.game / "assets" / "x"), put(self.game / "launcher_log.txt"),
            put(self.game / "launcher_logs" / "deep" / "b.log"), put(self.game / backups.FOLDER / "holiday.zip"),
        ]

    def bin_it(self, path: Path, **_) -> bool:
        path.rename(self.bin / f"{len(list(self.bin.iterdir()))}-{path.name}")
        return True

    def version(self, name: str, inherits: str = "", component: str = "") -> None:
        data: dict = {"id": name}
        if inherits:
            data["inheritsFrom"] = inherits
        else:
            data["downloads"] = CLIENT
            put(self.game / "versions" / name / f"{name}.jar", b"v" * 5000)
        if component:
            data["javaVersion"] = {"component": component}
        put(self.game / "versions" / name / f"{name}.json", json.dumps(data).encode())

    def backup(self, *worlds: str, saves: Path | None = None) -> str:
        saves = saves or self.game / "maestro-shared" / "saves"
        for number, world in enumerate(worlds):
            put(saves / world / "level.dat", level())
            put(saves / world / "data", os.urandom(8))
        with patch.object(backups, "datetime") as clock:
            self.minute = getattr(self, "minute", 0) + 1
            clock.now.return_value.strftime.return_value = f"20260101-00{self.minute:02d}00"
            return backups.save(self.game, saves, list(worlds)).name

    def items(self, **options) -> dict[str, storage.Item]:
        return {item.id: item for item in storage.scan(self.game, **options).items}

    def check_precious(self) -> None:
        for path in self.precious:
            self.assertTrue(path.is_file(), path)


class Storage(Base):
    def test_what_can_go_and_why_not(self) -> None:
        found = self.items()
        self.assertEqual({key: item.used_by for key, item in found.items()}, {
            "version:1.20.1": "", "version:1.21.1": "Used by Quiet Valley", "version:1.12.2": "Has files from another launcher",
            "java:java-runtime-gamma": "Used by Minecraft 1.20.1", "java:java-runtime-delta": "Used by Minecraft 1.21.1",
            "java:java-runtime-alpha": "", "java:jre-legacy": "Used by Minecraft 1.12.2", "java:my-own-java": "Not from Minecraft",
            "logs": ""})
        self.assertEqual((found["version:1.20.1"].count, found["logs"].count, found["logs"].size), (3, 3, 30))
        self.assertEqual(self.items(selected=["1.20.1"])["version:1.20.1"].used_by, "Selected beside Play")
        totals = dict(storage.scan(self.game).totals)
        self.assertEqual(totals["Java"], 5000)
        self.assertGreater(totals["Worlds"], 0)

    def test_everything_offered_goes_and_nothing_else(self) -> None:
        for _ in range(5):
            self.backup("S")
        every = [*self.items(), "version:1.21.1", "java:my-own-java", "../saves", "version:../../x", "java:..", "worlds"]
        done = storage.clean(self.game, every, keep_backups=1)
        self.assertEqual(done.failed, ())
        self.assertEqual(sorted(path.name for path in (self.game / "versions").iterdir()), ["1.12.2", "1.12.2-forge-14", "1.21.1"])
        self.assertEqual(sorted(path.name for path in (self.game / "runtime").iterdir()),
                         ["java-runtime-delta", "java-runtime-gamma", "jre-legacy", "my-own-java"])
        self.assertEqual(len(list((self.game / backups.FOLDER).glob("Worlds-*.zip"))), 1)
        self.assertFalse(self.log.exists())
        self.assertEqual(done.freed, 1030)
        self.assertGreater(done.binned, 5000)
        self.check_precious()
        self.assertEqual({item.id for item in storage.scan(self.game).items if not item.used_by}, {"java:java-runtime-gamma"},
                         "only the Java of the version that just went")

    def test_the_newest_of_every_world_stay(self) -> None:
        first = self.backup("Rare", "S")
        other = self.backup("S", saves=self.item.directory / "saves")  # Another world with the same name.
        rest = [self.backup("S") for _ in range(4)]
        folder = self.game / backups.FOLDER
        storage.clean(self.game, ["backups"], keep_backups=1)
        self.assertEqual({path.name for path in folder.glob("Worlds-*")}, {first, other, rest[-1]})
        self.assertNotIn("backups", self.items(keep_backups=1))
        for bad in (0, -1, 2, True, "3"):
            with self.assertRaises(InstanceError):
                storage.clean(self.game, ["backups"], keep_backups=bad)

    def test_a_version_that_cannot_be_downloaded_again_stays(self) -> None:
        put(self.game / "versions" / "1.20.1" / "notes.txt")
        self.assertTrue(self.items()["version:1.20.1"].used_by)
        self.version("Hacked")
        put(self.game / "versions" / "Hacked" / "Hacked.json", b'{"downloads": {"client": {"url": "https://example.com/x"}}}')
        put(self.game / "versions" / "Broken" / "Broken.json", b"{")
        self.assertTrue(self.items()["version:Hacked"].used_by and self.items()["version:Broken"].used_by)

    def test_links_are_not_followed(self) -> None:
        outside = put(self.root / "outside" / "x.log").parent
        (self.game / "launcher_logs").rename(self.root / "moved")
        installer._make_directory_link(self.game / "launcher_logs", outside)
        installer._make_directory_link(self.game / "runtime" / "java-runtime-beta", outside)
        self.assertTrue(self.items()["java:java-runtime-beta"].used_by)
        storage.clean(self.game, ["logs", "java:java-runtime-beta"])
        self.assertTrue((outside / "x.log").exists())

    @unittest.skipUnless(os.name == "nt", "Windows locks open files")
    def test_what_is_in_use_stays_and_is_named(self) -> None:
        java = self.game / "runtime" / "java-runtime-alpha" / "windows-x64" / "java-runtime-alpha" / "bin" / "java.exe"
        with open(java, "rb"), open(self.log, "rb"):
            done = storage.clean(self.game, ["logs", "java:java-runtime-alpha"])
        self.assertEqual((len(done.failed), done.freed), (2, 20))
        self.assertTrue(java.exists() and self.log.exists())

    def test_an_empty_folder(self) -> None:
        empty = self.root / "empty"
        self.assertEqual(storage.scan(empty).items, ())
        with self.assertRaises(InstanceError):
            storage.clean(empty, ["logs"])


def damage(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo("A/data")
    raw = bytearray(path.read_bytes())
    raw[info.header_offset + 30 + len("A/data") + 6] ^= 0xFF
    path.write_bytes(raw)


class FromTheLauncher(Base):
    def setUp(self) -> None:
        super().setUp()
        from gui_web import app
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}

    def pushed(self, event: str) -> dict:
        self.assertFalse(self.api._busy)
        return [call.args[2] for call in self.api._push.call_args_list if call.args[1] == event][-1]

    def test_scan_and_clean(self) -> None:
        self.api.storage_scan(3, "1.20.1")
        self.assertEqual({item["id"] for item in self.pushed("onReport")["items"] if not item["usedBy"]}, {"logs", "java:java-runtime-alpha"})
        self.assertTrue(self.api.storage_clean(["logs", "version:1.20.1"], 3, "1.20.1")["ok"])
        self.assertIn("freed", self.pushed("onCleaned")["message"])
        self.assertTrue((self.game / "versions" / "1.20.1").exists())
        self.api.storage_clean(["version:1.20.1"], 3, "1.21.1")
        self.assertIn("Recycle Bin", self.pushed("onCleaned")["message"])
        self.api.storage_scan("many")
        self.assertIn("Choose how many", self.pushed("onReport")["error"])
        for bad in ([], None, "logs", [5]):
            self.assertFalse(self.api.storage_clean(bad)["ok"])
        self.check_precious()

    def test_backups_kept_for_a_damaged_one_are_told(self) -> None:
        for name in [self.backup("A"), self.backup("A")][1:]:
            damage(self.game / backups.FOLDER / name)
        self.assertTrue(self.api.storage_clean(["backups"], 1, "")["ok"])
        self.assertIn("a newer one is damaged", self.pushed("onCleaned")["message"])
        self.assertEqual(len(list((self.game / backups.FOLDER).glob("Worlds-*"))), 2)

    def test_refused_while_a_game_runs(self) -> None:
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api.storage_clean(["logs"], 3, "")
        self.assertIn("Close Minecraft first", self.pushed("onCleaned")["error"])
        self.assertTrue(self.log.exists())



class Hunted(Base):
    def test_a_damaged_backup_does_not_stand_in_for_a_good_one(self) -> None:
        oldest, good, newest = (self.backup("A") for _ in range(3))
        damage(self.game / backups.FOLDER / newest)
        storage.clean(self.game, ["backups"], 1)
        self.assertEqual({p.name for p in (self.game / backups.FOLDER).glob("Worlds-*")}, {good, newest})

    def test_backups_that_do_not_say_whose_they_are_stay(self) -> None:
        names = [self.backup("A") for _ in range(3)]
        for name in names:
            with zipfile.ZipFile(self.game / backups.FOLDER / name, "a") as archive:
                archive.comment = b""
        self.assertNotIn("backups", self.items(keep_backups=1))

    def test_java_that_an_instance_was_told_to_use_stays(self) -> None:
        java = self.game / "runtime" / "java-runtime-alpha" / "windows-x64" / "java-runtime-alpha" / "bin" / "java.exe"
        self.assertFalse(self.items()["java:java-runtime-alpha"].used_by)
        self.assertTrue(self.items(javas=[str(java)])["java:java-runtime-alpha"].used_by)
        with self.assertRaises(InstanceError):
            storage.clean(self.game, ["java:java-runtime-alpha"], javas=[str(java)])
        self.assertTrue(java.is_file())

    def test_no_java_goes_while_a_version_cannot_be_read(self) -> None:
        put(self.game / "versions" / "1.21.1" / "1.21.1.json", b"{")
        found = self.items()
        self.assertTrue(all(item.used_by for key, item in found.items() if key.startswith("java:")))

    def test_a_java_removal_that_was_cut_short_can_be_finished(self) -> None:
        runtime = self.game / "runtime"
        put(runtime / "java-runtime-alpha.deleting" / "left.bin", b"x")
        self.assertEqual(self.items()["java:java-runtime-alpha.deleting"].used_by, "")
        self.assertEqual(storage.clean(self.game, ["java:java-runtime-alpha"]).failed, ())
        put(runtime / "java-runtime-gamma.deleting" / "left.bin", b"x")  # Its Java is in use, what is left of the old copy is not.
        self.assertEqual(storage.clean(self.game, ["java:java-runtime-gamma.deleting"]).failed, ())
        self.assertFalse(list(runtime.glob("*.deleting")) or (runtime / "java-runtime-alpha").exists())
        self.assertTrue((runtime / "java-runtime-gamma").is_dir())

    def test_logs_are_counted_once(self) -> None:
        def totals() -> dict:
            return dict(storage.scan(self.game).totals)

        before = totals()
        put(self.item.directory / "logs" / "new.log", b"l" * 50)
        after = totals()
        self.assertEqual({key: after[key] - before[key] for key in after if after[key] != before[key]}, {"Logs": 50})


if __name__ == "__main__":
    unittest.main(verbosity=2)
