"""Undo last update: the previous jars come back exactly, whatever happened in between.

Run with python -B scripts/test_undo.py. Modrinth is a local stand-in; nothing reaches the real Recycle Bin.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import disk, modmanager, modundo  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402

VERSION = "1.21.1"


class Killed(BaseException):
    """The launcher was ended in Task Manager."""


def bin_it(path: Path) -> bool:
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    return True


class Undo(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-undo-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "mods"
        self.folder.mkdir()
        self.binned = self.enterContext(patch.object(disk, "recycle", side_effect=bin_it))
        self.service = self.enterContext(FakeModrinth())
        for name in ("a", "b", "c"):
            self.publish(name, "1.0")
            (self.folder / f"{name}-1.0.jar").write_bytes(jar(name, "1.0"))
        modmanager.set_enabled(self.root, "c-1.0.jar", False)
        (self.folder / "homemade.jar").write_bytes(b"mine")
        self.before = self.state()

    def publish(self, name: str, version: str) -> None:
        self.service.add(name, name.upper(), jar(name, version), version=version)

    def release(self, version: str = "2.0", names: str = "abc") -> None:
        for name in names:
            self.publish(name, version)

    def state(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in self.folder.iterdir()}

    def update(self, **options) -> modmanager.UpdateSummary:
        return modmanager.update_all(self.root, VERSION, **options)

    def test_there_and_back(self) -> None:
        self.assertIsNone(modundo.last_update(self.root))
        self.assertEqual(self.update().updated, [])
        self.assertIsNone(modundo.last_update(self.root), "nothing new, nothing to undo")
        self.release()
        self.assertEqual(len(self.update().updated), 3)
        self.assertEqual(set(self.state()), {"a-2.0.jar", "b-2.0.jar", "c-2.0.jar.disabled", "homemade.jar"})
        self.assertEqual(set(modundo.last_update(self.root).mods), {"a-1.0.jar", "b-1.0.jar", "c-1.0.jar.disabled"})
        modundo.undo(self.root)
        self.assertEqual(self.state(), self.before)
        self.assertFalse((self.root / modundo.FOLDER).exists())
        with self.assertRaises(modundo.UndoError):
            modundo.undo(self.root)

    def test_only_the_last_update_is_kept(self) -> None:
        self.release("2.0", "ab")
        self.update()
        self.assertEqual(self.update().updated, [])
        self.assertEqual(len(modundo.last_update(self.root).mods), 2, "an update without news keeps it")
        self.release("3.0", "a")
        self.update()
        self.assertEqual(modundo.last_update(self.root).mods, ("a-2.0.jar",))
        self.assertEqual(len(list((self.root / modundo.FOLDER).glob("*.old"))), 1)
        modundo.undo(self.root)
        self.assertEqual(set(self.state()), {"a-2.0.jar", "b-2.0.jar", "c-1.0.jar.disabled", "homemade.jar"})

    def test_what_was_changed_since_is_respected(self) -> None:
        self.release()
        self.update()
        modmanager.set_enabled(self.root, "a-2.0.jar", False)
        modmanager.set_enabled(self.root, "c-2.0.jar.disabled", True)
        modmanager.delete_mod(self.root, "b-2.0.jar")
        (self.folder / "added.jar").write_bytes(b"new")
        self.assertEqual(sorted(modundo.undo(self.root)), ["a-1.0.jar.disabled", "c-1.0.jar"])
        self.assertEqual(set(self.state()), {"a-1.0.jar.disabled", "c-1.0.jar", "added.jar", "homemade.jar"})

    def test_a_name_that_was_taken_changes_nothing(self) -> None:
        self.release()
        self.update()
        (self.folder / "b-1.0.jar").write_bytes(b"someone put it back by hand")
        after = self.state()
        with self.assertRaises(modundo.UndoError) as caught:
            modundo.undo(self.root)
        self.assertIn("already another file called b-1.0.jar", str(caught.exception))
        self.assertEqual(self.state(), after)
        (self.folder / "b-1.0.jar").unlink()
        modundo.undo(self.root)
        self.assertEqual(self.state(), self.before)

    @unittest.skipUnless(os.name == "nt", "Windows locks open files")
    def test_a_jar_in_use_changes_nothing(self) -> None:
        self.release()
        self.update()
        after = self.state()
        with open(self.folder / "b-2.0.jar", "rb"), self.assertRaises(modundo.UndoError) as caught:
            modundo.undo(self.root)
        self.assertIn("Close Minecraft first", str(caught.exception))
        self.assertEqual(self.state(), after)
        modundo.undo(self.root)
        self.assertEqual(self.state(), self.before)

    def test_killed_at_any_move(self) -> None:
        """Ended before or after each single rename, of the update and of the undo: undo still gives the old mods."""
        real = os.rename
        for during in ("update", "undo"):
            for stop in range(1, 7):
                for late in (False, True):
                    with self.subTest(during=during, stop=stop, late=late):
                        shutil.rmtree(self.root / modundo.FOLDER, ignore_errors=True)
                        shutil.rmtree(self.folder)
                        self.folder.mkdir()
                        for name, content in self.before.items():
                            (self.folder / name).write_bytes(content)
                        if stop == 1 and during == "update" and not late:
                            self.release()
                        moves = 0

                        def rename(source, target):
                            nonlocal moves
                            moves += 1
                            if moves > stop or (moves == stop and not late):
                                raise Killed
                            real(source, target)
                            if moves == stop:
                                raise Killed

                        if during == "undo":
                            self.update()
                        with patch.object(os, "rename", rename), self.assertRaises(Killed):
                            # Killed means no cleaning up either: every later move fails as well.
                            self.update() if during == "update" else modundo.undo(self.root)
                        if modundo.last_update(self.root):
                            modundo.undo(self.root)
                        self.assertEqual({k: v for k, v in self.state().items() if not k.endswith(".part")}, self.before)
                        self.update()
                        self.assertFalse(list(self.folder.glob("*.part")), "leftovers go with the next update")

    def test_a_failed_swap_is_not_on_record(self) -> None:
        self.release("2.0", "ab")
        real = disk.rename

        def rename(source, target, seconds: float = 1.0) -> None:
            if Path(target).name == "a-2.0.jar":
                raise OSError(28, "No space left on device")
            real(source, target)

        with patch.object(disk, "rename", rename):
            summary = self.update()
        self.assertEqual(([name for name, _ in summary.failed], len(summary.updated)), (["a-1.0.jar"], 1))
        self.assertEqual(modundo.last_update(self.root).mods, ("b-1.0.jar",))
        self.assertEqual(self.state()["a-1.0.jar"], self.before["a-1.0.jar"])

    def test_an_update_that_replaced_nothing_leaves_the_earlier_undo(self) -> None:
        self.release("2.0")
        self.update()
        self.release("3.0")
        with patch.object(disk, "rename", side_effect=PermissionError(13, "in use")):
            self.assertEqual(self.update().updated, [])
        self.assertEqual(len(modundo.last_update(self.root).mods), 3, "a mod in use")
        real = disk.rename

        def rename(source, target, seconds: float = 1.0) -> None:
            if Path(target).name.endswith(("-3.0.jar", "-3.0.jar.disabled")):
                raise OSError(28, "No space left on device")
            real(source, target)

        with patch.object(disk, "rename", rename):
            self.assertEqual(self.update().updated, [])
        self.assertEqual(len(modundo.last_update(self.root).mods), 3, "a full drive")
        modundo.undo(self.root)
        self.assertEqual(self.state(), self.before)
        self.assertEqual([path.name for path in self.root.iterdir() if path.name.startswith(".maestro")], [])

    def test_a_copy_that_was_switched_off_keeps_its_own_jar(self) -> None:
        """Both copies became a-2.0; the one that was on is deleted, then the update is undone."""
        older = jar("a", "1.5")
        self.service.versions.insert(0, {**self.service.add("a", "A", older, version="1.5"), "date_published": "2025-01-01T00:00:00Z"})
        self.service.versions.pop()
        (self.folder / "a-1.5.jar.disabled").write_bytes(older)
        self.release("2.0", "a")
        self.assertEqual(len(self.update().updated), 2)
        (self.folder / "a-2.0.jar").unlink()
        modundo.undo(self.root)
        self.assertEqual(self.state().get("a-1.5.jar.disabled"), older)
        self.assertNotIn("a-1.0.jar.disabled", self.state(), "deleted since stays deleted")

    def test_cancelled_halfway_undoes_the_half(self) -> None:
        self.release()
        cancel = threading.Event()
        summary = self.update(cancel_event=cancel, on_progress=lambda p: cancel.set() if p.current == 1 else None)
        self.assertTrue(summary.cancelled)
        modundo.undo(self.root)
        self.assertEqual(self.state(), self.before)

    def test_old_or_damaged_records(self) -> None:
        self.release()
        self.update()
        record = self.root / modundo.FOLDER / modundo.RECORD
        good = json.loads(record.read_text())
        for bad in ("", "[]", '{"at":1}', json.dumps({**good, "mods": [{**good["mods"][0], "old": "../../evil.jar"}]}),
                    json.dumps({**good, "mods": [5]})):
            record.write_text(bad)
            self.assertIsNone(modundo.last_update(self.root), bad)
        record.write_text(json.dumps({**good, "at": time.time() - 40 * 86400}))
        self.assertIsNone(modundo.last_update(self.root))
        self.assertFalse(record.exists(), "after a month the old jars go to the Recycle Bin")


if __name__ == "__main__":
    unittest.main(verbosity=2)
