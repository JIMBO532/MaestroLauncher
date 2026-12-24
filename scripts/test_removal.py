"""Deleting an instance takes its own files and nothing that is shared.

Run with python -B scripts/test_removal.py. The Recycle Bin is a local folder, except in one small real test.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import disk, installer, instances, profiles, removal, servers  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402
from gui_web import app  # noqa: E402

VERSION = "1.21.1"


def put(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-removal-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.game, self.bin = self.root / "game", self.root / "bin"
        self.bin.mkdir()
        self.real_recycle = disk.recycle
        self.recycle = self.enterContext(patch.object(disk, "recycle", side_effect=self.bin_it))
        self.item = instances.create(self.game, "Quiet Valley", VERSION, "fabric")
        self.named = self.source(self.item.directory, shared=False)
        put(self.item.directory / "saves" / "Mine" / "level.dat")
        put(self.item.directory / "mods" / "a.jar")
        put(self.item.directory / "mods" / "b.jar.disabled", b"12345")
        self.built_in = self.source(installer.variant_instance(VERSION, "optimized", self.game), shared=True)
        put(self.built_in.folder / "mods" / "sodium.jar")
        installer.link_shared_data(self.built_in.folder, self.game)
        self.shared = installer.shared_data_directory(self.game)
        put(self.shared / "saves" / "Everyone" / "level.dat", b"precious")
        put(self.shared / "options.txt", b"keys")
        installer.link_shared_data(self.built_in.folder, self.game)

    def source(self, folder: Path, shared: bool) -> Source:
        return Source(self.game, folder, "Example", VERSION, "fabric", shared)

    def bin_it(self, path: Path, **_) -> bool:
        path.rename(self.bin / path.name)
        return True

    def tree(self, folder: Path) -> dict[str, bytes]:
        return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


class Hunted(Base):
    def test_worlds_are_worlds_however_windows_spells_them(self) -> None:
        folder = installer.variant_instance("1.20.1", "vanilla", self.game)
        put(folder / "Saves" / "Mine" / "LEVEL.DAT")
        self.assertEqual(removal.contents(self.source(folder, True)).worlds, ("Mine",))

    def test_packs_and_screenshots_that_are_not_shared_yet_stop_it(self) -> None:
        folder = installer.variant_instance("1.20.1", "vanilla", self.game)
        picture = put(folder / "screenshots" / "a.png")
        with self.assertRaises(InstanceError):
            removal.delete(self.source(folder, True))
        self.assertTrue(picture.is_file())
        installer.link_shared_data(folder, self.game)  # what Play does
        removal.delete(self.source(folder, True))
        self.assertTrue((self.shared / "screenshots" / "a.png").is_file())

    def test_a_scanner_in_the_middle_does_not_hide_the_instance(self) -> None:
        real, calls = os.rename, []

        def busy(source, target):
            calls.append(1)
            if 1 < len(calls) < 14:
                raise PermissionError(13, "in use")
            real(source, target)

        with patch.object(os, "rename", side_effect=busy):
            removal.delete(self.named)
        self.assertEqual([p.name for p in self.bin.iterdir()], [self.item.directory.name])

    def test_looking_at_the_versions_during_a_delete(self) -> None:
        real, looks = disk.rename, []

        def rename(source, target, **options):
            real(source, target, **options)
            if target.name.startswith(".deleting-"):
                looks.append(threading.Thread(target=removal.recover, args=(self.game,)))
                looks[0].start()
                looks[0].join(0.3)

        with patch.object(disk, "rename", rename):
            removal.delete(self.named)
        looks[0].join(5)
        self.assertEqual([p.name for p in self.bin.iterdir()], [self.item.directory.name])

    def test_an_instance_left_under_the_test_name_comes_back(self) -> None:
        hidden = self.item.directory.with_name(f".deleting-{self.item.directory.name}")
        self.item.directory.rename(hidden)
        removal.recover(self.game)
        self.assertEqual([item.name for item in instances.list_instances(self.game)], ["Quiet Valley"])
        self.assertFalse(hidden.exists())


class Removal(Base):
    def test_what_would_go(self) -> None:
        found = removal.contents(self.named)
        self.assertEqual((found.worlds, found.mods), (("Mine",), 2))
        found = removal.contents(self.built_in)
        self.assertEqual((found.worlds, found.mods), ((), 1), "the shared world is not part of it")

    def test_a_private_instance_goes_whole(self) -> None:
        shared = self.tree(self.shared)
        removal.delete(self.named)
        self.assertFalse(self.item.directory.exists())
        self.assertIn("saves/Mine/level.dat", self.tree(self.bin / self.item.directory.name))
        self.assertEqual(self.tree(self.shared), shared)
        self.assertEqual(self.recycle.call_args.kwargs, {"ask_before_erasing": True})
        with self.assertRaisesRegex(InstanceError, "nothing to delete"):
            removal.delete(self.named)

    def test_a_built_in_version_leaves_the_shared_worlds(self) -> None:
        shared = self.tree(self.shared)
        self.assertTrue((self.built_in.folder / "saves" / "Everyone" / "level.dat").exists())
        removal.delete(self.built_in)
        self.assertFalse(self.built_in.folder.exists())
        self.assertEqual(self.tree(self.shared), shared)
        self.assertNotIn("saves", os.listdir(self.bin / self.built_in.folder.name))
        installer.link_shared_data(self.built_in.folder, self.game)
        self.assertEqual((self.built_in.folder / "saves" / "Everyone" / "level.dat").read_bytes(), b"precious")

    def test_a_built_in_version_with_worlds_of_its_own_waits(self) -> None:
        os.unlink(self.built_in.folder / "saves")
        put(self.built_in.folder / "saves" / "Only here" / "level.dat")
        with self.assertRaisesRegex(InstanceError, "worlds of its own"):
            removal.delete(self.built_in)
        self.assertTrue((self.built_in.folder / "saves" / "Only here" / "level.dat").exists())
        self.recycle.assert_not_called()

    def test_a_link_out_of_the_folder_stops_it(self) -> None:
        outside = put(self.root / "outside" / "file").parent
        installer._make_directory_link(self.item.directory / "config", outside)
        with self.assertRaisesRegex(InstanceError, "config leads to another folder"):
            removal.delete(self.named)
        installer._make_directory_link(self.built_in.folder / "extra", outside)
        with self.assertRaisesRegex(InstanceError, "extra leads to another folder"):
            removal.delete(self.built_in)
        self.assertTrue(installer._is_directory_link(self.built_in.folder / "saves"), "its own links are still there")
        self.assertTrue((outside / "file").exists() and self.item.directory.exists())

    def test_no_recycle_bin_changes_nothing(self) -> None:
        self.recycle.side_effect = lambda path, **_: False
        for source in (self.named, self.built_in):
            before = self.tree(source.folder)
            with self.assertRaisesRegex(InstanceError, "not deleted"):
                removal.delete(source)
            self.assertEqual({k: v for k, v in self.tree(source.folder).items() if k != "options.txt"},
                             {k: v for k, v in before.items() if k != "options.txt"})
        self.assertTrue((self.built_in.folder / "saves" / "Everyone" / "level.dat").exists())

    @unittest.skipUnless(os.name == "nt", "Windows locks open files")
    def test_a_file_in_use_changes_nothing(self) -> None:
        with open(self.item.directory / "mods" / "a.jar", "rb"):
            with self.assertRaises(InstanceError):
                removal.delete(self.named)
        self.assertTrue((self.item.directory / "saves" / "Mine" / "level.dat").exists())
        self.assertEqual([path.name for path in self.item.directory.parent.glob(".deleting-*")], [])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_the_real_recycle_bin(self) -> None:
        folder = put(self.root / "maestro-test-bin" / "small.txt").parent
        self.assertTrue(self.real_recycle(folder, ask_before_erasing=True))
        self.assertFalse(folder.exists())


class FromTheLauncher(Base):
    def setUp(self) -> None:
        super().setUp()
        self.data = self.root / "data"
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}
        self.api._x_data_dir = lambda: self.data
        self.at = VERSION, self.item.variant

    def done(self) -> dict:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[1] == "onComplete"][-1]

    def test_delete_and_what_was_noted_about_it(self) -> None:
        profiles.set_memory(self.data, self.game, *self.at, 4096)
        server = servers.add_server(self.data, "S", "example.invalid", version=VERSION, variant=self.item.variant)
        other = servers.add_server(self.data, "O", "example.invalid", version=VERSION, variant="optimized")
        self.assertEqual(self.api.instance_contents(*self.at)["worlds"], ["Mine"])
        self.assertTrue(self.api.instance_action("delete", *self.at)["ok"])
        self.assertTrue(self.done()["ok"] and self.done()["deleted"])
        self.assertEqual(profiles.settings(self.data, self.game, *self.at)["memoryMb"], 0)
        self.assertEqual(servers.get_server(self.data, server.id).variant, "fabric")
        self.assertEqual(servers.get_server(self.data, other.id).variant, "optimized")
        self.assertEqual(instances.list_instances(self.game), [])
        self.assertFalse(self.api.instance_contents(*self.at)["ok"])

    def test_servers_of_a_forge_instance(self) -> None:
        item = instances.create(self.game, "Forged", VERSION, "forge")
        server = servers.add_server(self.data, "S", "example.invalid", version=VERSION, variant=item.variant)
        self.api.instance_action("delete", VERSION, item.variant)
        self.assertEqual(servers.get_server(self.data, server.id).variant, "vanilla")

    def test_a_built_in_version(self) -> None:
        self.api.instance_action("delete", VERSION, "optimized")
        self.assertIn("shared worlds and packs are still there", self.done()["message"])
        self.assertFalse(self.done()["deleted"])
        self.assertTrue((self.shared / "saves" / "Everyone" / "level.dat").exists())

    def test_refused_while_it_runs(self) -> None:
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.item.directory
        self.api.instance_action("delete", *self.at)
        self.assertIn("Close Minecraft first", self.done()["error"])
        self.assertTrue(self.item.directory.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
