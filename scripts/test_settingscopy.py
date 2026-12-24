"""Copying settings between instances, and taking it back. No network, nothing outside a temp folder."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import disk, installer, instances, settingscopy, transfer  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402

ALL = ("options", "servers", "config")


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tree(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): p.read_text("utf-8") for p in folder.rglob("*")
            if p.is_file() and settingscopy.UNDO not in p.parts}


class Settings(unittest.TestCase):
    def setUp(self) -> None:
        self.game = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="maestro-settings-"))) / "game"
        self.recycled: list[Path] = []
        self.enterContext(patch.object(disk, "recycle", self.recycle))
        self.old, self.new = self.make("Old", "1.21.1"), self.make("New", "1.21.4")
        put(self.old.folder / "options.txt", "version:3955\nkey_jump:space\n")
        put(self.old.folder / "servers.dat", "old servers")
        put(self.old.folder / "config" / "sodium.json", "old sodium")
        put(self.old.folder / "config" / "deep" / "a.toml", "deep")

    def recycle(self, path: Path, **_) -> bool:
        self.recycled.append(path)
        shutil.rmtree(path)
        return True

    def make(self, name: str, version: str, loader: str = "fabric") -> Source:
        item = instances.create(self.game, name, version, loader)
        return Source(self.game, item.directory, name, version, loader, False)

    def built_in(self, version: str) -> Source:
        folder = installer.variant_instance(version, "vanilla", self.game)
        folder.mkdir(parents=True, exist_ok=True)
        return Source(self.game, folder, version, version, "vanilla", True)

    def fill_new(self) -> dict[str, str]:
        put(self.new.folder / "options.txt", "key_jump:x\n" * 9)
        put(self.new.folder / "servers.dat", "new servers")
        put(self.new.folder / "config" / "sodium.json", "new sodium")
        put(self.new.folder / "config" / "mine.json", "mine")
        return tree(self.new.folder)

    def test_only_what_was_ticked(self) -> None:
        before = self.fill_new()
        settingscopy.copy(self.old, self.new, ["options"])
        after = tree(self.new.folder)
        self.assertEqual(after.pop("options.txt"), "version:3955\nkey_jump:space\n")
        before.pop("options.txt")
        self.assertEqual(after, before)

    def test_everything_and_back(self) -> None:
        before, source = self.fill_new(), tree(self.old.folder)
        self.assertFalse(settingscopy.can_undo(self.new))
        settingscopy.copy(self.old, self.new, ALL)
        after = tree(self.new.folder)
        self.assertEqual((after["servers.dat"], after["config/sodium.json"], after["config/deep/a.toml"], after["config/mine.json"]),
                         ("old servers", "old sodium", "deep", "mine"))
        self.assertEqual(tree(self.old.folder), source)
        self.assertTrue(settingscopy.can_undo(self.new))
        settingscopy.undo(self.new)
        self.assertEqual(tree(self.new.folder), before)
        self.assertFalse(settingscopy.can_undo(self.new))
        self.assertEqual(len(self.recycled), 1)
        with self.assertRaises(InstanceError):
            settingscopy.undo(self.new)

    def test_undo_when_there_was_nothing(self) -> None:
        before = tree(self.new.folder)
        settingscopy.copy(self.old, self.new, ALL)
        settingscopy.undo(self.new)
        self.assertEqual(tree(self.new.folder), before)
        self.assertFalse((self.new.folder / "config").exists())

    def test_a_failure_at_any_step_changes_nothing(self) -> None:
        before = self.fill_new()
        settingscopy.copy(self.old, self.new, ["servers"])  # An earlier copy, whose undo must survive.
        between = tree(self.new.folder)
        real_rename, real_write = disk.rename, settingscopy._write
        for step in range(8):
            count = [0]

            def once(real):
                def call(*args, **kwargs):
                    count[0] += 1
                    if count[0] == step + 1:
                        raise PermissionError(13, "in use")
                    return real(*args, **kwargs)
                return call

            with self.subTest(step=step), patch.object(disk, "rename", once(real_rename)), patch.object(settingscopy, "_write", once(real_write)):
                try:
                    settingscopy.copy(self.old, self.new, ALL)
                except InstanceError:
                    self.assertEqual(tree(self.new.folder), between)
                    self.assertTrue(settingscopy.can_undo(self.new))
                else:
                    self.assertLess(count[0], step + 1)
                    break
        else:
            self.fail("never got through")
        settingscopy.undo(self.new)
        self.assertEqual(tree(self.new.folder), between)
        self.assertNotEqual(between, before)
        self.assertEqual([p.name for p in self.new.folder.iterdir() if p.name.startswith(".settings-")], [])

    def test_undo_can_be_repeated_after_it_broke_off(self) -> None:
        before = self.fill_new()
        settingscopy.copy(self.old, self.new, ALL)
        with patch.object(disk, "rename", side_effect=PermissionError(13, "in use")), self.assertRaises(InstanceError):
            settingscopy.undo(self.new)
        settingscopy.undo(self.new)
        self.assertEqual(tree(self.new.folder), before)

    def test_built_in_versions_share_options(self) -> None:
        one, two = self.built_in("1.21.1"), self.built_in("1.20.1")
        shared = put(installer.shared_data_directory(self.game) / "options.txt", "shared, and longer than the new one")
        for source in (one, two):
            os.link(shared, source.folder / "options.txt")
        self.assertEqual(settingscopy.available(one, two), [])
        settingscopy.copy(self.new_with("short"), two, ["options"])
        self.assertEqual((one.folder / "options.txt").read_text(), "short")
        self.assertTrue(shared.samefile(two.folder / "options.txt"))
        settingscopy.undo(two)
        self.assertEqual((one.folder / "options.txt").read_text(), "shared, and longer than the new one")

    def new_with(self, text: str) -> Source:
        put(self.new.folder / "options.txt", text)
        return self.new

    def test_a_read_only_file_changes_nothing(self) -> None:
        before = self.fill_new()
        settingscopy.copy(self.old, self.new, ["servers"])
        between = tree(self.new.folder)
        os.chmod(self.new.folder / "options.txt", stat.S_IREAD)
        with self.assertRaises(InstanceError):
            settingscopy.copy(self.old, self.new, ALL)
        self.assertEqual(tree(self.new.folder), between)
        settingscopy.undo(self.new)
        os.chmod(self.new.folder / "options.txt", stat.S_IWRITE)
        self.assertEqual(tree(self.new.folder), before)

    def test_an_empty_file_is_nothing_to_copy(self) -> None:
        put(self.old.folder / "options.txt", "")
        self.assertEqual(settingscopy.available(self.old), ["servers", "config"])

    def test_refusals(self) -> None:
        for items in ((), ("saves",), ("options", "saves")):
            with self.assertRaises(InstanceError):
                settingscopy.copy(self.old, self.new, items)
        with self.assertRaises(InstanceError):
            settingscopy.copy(self.old, self.old, ["options"])
        with self.assertRaises(InstanceError):
            settingscopy.copy(self.new, self.old, ["options"])  # has none
        outside = put(self.game.parent / "outside" / "x.json", "x").parent
        installer._make_directory_link(self.new.folder / "config", outside)
        with self.assertRaises(InstanceError):
            settingscopy.copy(self.old, self.new, ["config"])
        self.assertEqual(tree(outside), {"x.json": "x"})

    def test_newer_and_older(self) -> None:
        self.assertEqual([settingscopy.compare(self.old, v) for v in ("1.21.1", "1.21.4", "26.1", "1.8.9", "1.9")],
                         ["same", "older", "older", "newer", "newer"])
        self.assertEqual(settingscopy.compare(self.old, "25w14a"), "unknown")
        with patch.object(settingscopy.worlds, "client_world_version", return_value=4000):
            self.assertEqual(settingscopy.compare(self.old, "25w14a"), "older")
        self.assertIsNone(transfer.compare("1.21-pre1", "1.21"))

    def test_into_a_new_instance_or_none(self) -> None:
        item = instances.create(self.game, "Third", "1.21.4", "fabric", fill=lambda folder: settingscopy.gather(self.old, ALL, folder))
        self.assertEqual((item.directory / "config" / "deep" / "a.toml").read_text(), "deep")
        with self.assertRaises(InstanceError):
            instances.create(self.game, "Fourth", "1.21.4", "fabric", fill=lambda folder: settingscopy.gather(self.new, ["options"], folder))
        self.assertEqual([i.name for i in instances.list_instances(self.game)], ["New", "Old", "Third"])
        self.assertEqual([p.name for p in (self.game / installer.INSTANCES_DIRNAME).iterdir() if p.name.startswith(".new-")], [])


if __name__ == "__main__":
    unittest.main()
