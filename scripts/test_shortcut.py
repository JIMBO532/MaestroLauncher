"""Instance pictures and desktop shortcuts.

Run with python -B scripts/test_shortcut.py. Real .lnk files, in a temporary folder instead of the Desktop.
"""

from __future__ import annotations

import io
import logging
import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import disk, icons, instances, shortcut, singleton  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402

VERSION = "1.21.1"
ID = "instance:" + "a" * 32


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-shortcut-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.game, self.desktop = self.root / "game", self.root / "Επιφάνεια εργασίας"
        self.desktop.mkdir()
        self.enterContext(patch.object(shortcut, "desktop", return_value=self.desktop))
        self.item = instances.create(self.game, "Quiet Valley", VERSION, "fabric")
        self.source = Source(self.game, self.item.directory, "Quiet Valley", VERSION, "fabric", False)

    def picture(self, size=(300, 200), kind: str = "PNG", color=(200, 10, 10)) -> Path:
        path = self.root / f"picture.{kind.lower()}"
        Image.new("RGB", size, color).save(path, format=kind)
        return path


class Arguments(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_the_real_desktop_is_found(self) -> None:
        self.assertTrue(shortcut.desktop().is_absolute())

    def test_only_an_id_passes(self) -> None:
        self.assertEqual(shortcut.requested(["--instance", ID]), ID)
        self.assertEqual(shortcut.requested(["--instance", "pack:pack-Better_1.0"]), "pack:pack-Better_1.0")
        for bad in ([], ["--instance"], [ID], ["--instance", ID, "x"], ["--play", ID], ["--instance", "instance:" + "A" * 32],
                    ["--instance", ID + "\n"], ["--instance", ID[:-1]], ["--instance", "pack:..\\..\\x"], ["--instance", "pack:../x"],
                    ["--instance", "pack:a..b"], ["--instance", "pack:"], ["--instance", "pack:C:x"], ["--instance", "vanilla"],
                    ["--instance", 'pack:x" --other'], ["--instance", "pack:" + "x" * 200]):
            self.assertIsNone(shortcut.requested(bad), bad)

    def test_file_names(self) -> None:
        for name, wanted in (("Survival", "Survival"), ("a/b\\c:d*?\"<>|", "a_b_c_d______"), ("..", "Minecraft"), ("con", "Minecraft"), ("COM1.x", "Minecraft"),
                             ("Κόσμος μου ✨", "Κόσμος μου ✨"), ("dots...", "dots"), ("x" * 300, "x" * 80)):
            self.assertEqual(shortcut.file_name(name), wanted)


@unittest.skipUnless(os.name == "nt", "Windows shortcuts")
class Shortcuts(Base):
    def test_what_is_in_it(self) -> None:
        path = shortcut.create("Κόσμος & \"friends\" %PATH%", ID)
        self.assertEqual(path.name, "Κόσμος & _friends_ %PATH%.lnk")
        target, arguments = shortcut.read(path)
        self.assertTrue(Path(target).name.lower().startswith("python"))
        self.assertTrue(arguments.endswith(f"main.py\" --instance {ID}"))
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(self.picture())):
            target, arguments = shortcut.read(shortcut.create("Installed", ID))
        self.assertEqual((Path(target).name, arguments), ("picture.png", f"--instance {ID}"))

    def test_again_updates_and_others_stay(self) -> None:
        first = shortcut.create("Valley", ID)
        self.assertEqual(shortcut.create("Valley", ID), first)
        other = shortcut.create("Valley", "instance:" + "b" * 32)
        self.assertEqual(other.name, "Valley (2).lnk")
        (self.desktop / "Notes.lnk").write_bytes(b"mine")
        self.assertEqual(shortcut.create("Notes", ID).name, "Notes (2).lnk")
        self.assertEqual((self.desktop / "Notes.lnk").read_bytes(), b"mine")

    def test_refusals(self) -> None:
        for bad in ("vanilla", "../x", "", None, 'pack:x" & calc'):
            with self.assertRaises(shortcut.ShortcutError):
                shortcut.create("X", bad)
        with self.assertRaises(shortcut.ShortcutError):
            shortcut.create("X", ID, folder=self.root / "missing")


class Icons(Base):
    def test_any_picture_becomes_a_small_square(self) -> None:
        for kind, size in (("PNG", (300, 200)), ("JPEG", (50, 900)), ("PNG", (16, 16))):
            icons.save(self.source, self.picture(size, kind))
            with Image.open(io.BytesIO(icons.read(self.item.directory))) as image:
                self.assertEqual((image.format, image.size), ("PNG", (128, 128)))
        with Image.open(self.item.directory / icons.SHORTCUT_NAME) as image:
            self.assertEqual((image.format, (16, 16) in image.info["sizes"]), ("ICO", True))
        self.assertEqual([path.name for path in self.item.directory.glob(".icon-*")], [])
        icons.clear(self.source)
        self.assertIsNone(icons.read(self.item.directory))

    def test_bad_pictures_keep_the_old_one(self) -> None:
        icons.save(self.source, self.picture())
        before = icons.read(self.item.directory)
        bad = self.root / "bad.png"
        for data in (b"", b"text", self.picture().read_bytes()[:60], b"GIF89a" + b"\0" * 99, b"<svg onload='x'/>"):
            bad.write_bytes(data)
            with self.assertRaises(InstanceError):
                icons.save(self.source, bad)
        with self.assertRaisesRegex(InstanceError, "16 and 8192"):
            icons.save(self.source, self.picture((8, 8)))
        with patch.object(icons, "MAX_BYTES", 10), self.assertRaisesRegex(InstanceError, "too large"):
            icons.save(self.source, self.picture())
        with patch.object(disk, "replace", side_effect=OSError(28, "No space left")), self.assertRaises(InstanceError):
            icons.save(self.source, self.picture(color=(0, 0, 0)))
        self.assertEqual(icons.read(self.item.directory), before)
        with self.assertRaises(InstanceError):
            icons.save(self.source, self.root / "missing.png")

    def test_a_planted_icon_is_not_shown(self) -> None:
        for data in (b"<svg/>", b"\x89PNG", self.picture((64, 64)).read_bytes(), b"x" * 300_000):
            (self.item.directory / icons.NAME).write_bytes(data)
            self.assertIsNone(icons.read(self.item.directory))


class Launcher(Base):
    """What the page asks for, and what a second start does to the first."""

    def setUp(self) -> None:
        super().setUp()
        from gui_web import app
        self.app = app
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()

    def test_picture_from_the_picker_only(self) -> None:
        self.assertIn("Wait", self.api.instance_icon(VERSION, self.item.variant)["error"])
        self.api._window = Mock()
        self.api._window.create_file_dialog.return_value = None
        self.assertTrue(self.api.instance_icon(VERSION, self.item.variant)["cancelled"])
        self.api._window.create_file_dialog.return_value = [str(self.picture())]
        self.assertTrue(self.api.instance_icon(VERSION, self.item.variant)["ok"])
        self.assertTrue(self.api._with_icon({}, self.item.directory)["icon"].startswith("data:image/png;base64,"))
        self.assertFalse(self.api.instance_icon(VERSION, "fabric")["ok"], "built-in versions have none")
        self.assertTrue(self.api.instance_icon(VERSION, self.item.variant, True)["ok"])
        self.assertIsNone(self.api._with_icon({}, self.item.directory)["icon"])

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_shortcut(self) -> None:
        result = self.api.instance_shortcut(VERSION, self.item.variant)
        self.assertEqual(result, {"ok": True, "message": "Quiet Valley is on your Desktop."})
        self.assertTrue(shortcut.read(self.desktop / "Quiet Valley.lnk")[1].endswith(self.item.variant))
        for variant in ("fabric", "instance:" + "0" * 32, "pack:../x"):
            self.assertFalse(self.api.instance_shortcut(VERSION, variant)["ok"], variant)

    def test_the_request_is_taken_once(self) -> None:
        self.assertEqual(self.api.take_launch_request(), {"ok": True})
        self.api._launch_request = self.item.variant
        self.assertEqual(self.api.take_launch_request()["entry"]["variant"], self.item.variant)
        self.assertEqual(self.api.take_launch_request(), {"ok": True})
        for gone in ("instance:" + "0" * 32, "pack:pack-gone"):
            self.api._launch_request = gone
            self.assertIn("not in the current game folder", self.api.take_launch_request()["error"])

    @unittest.skipUnless(os.name == "nt", "named events")
    def test_a_second_start_reaches_the_first(self) -> None:
        name = f"Local\\MaestroLauncher-Test-{os.getpid()}"  # Never the user's running launcher.
        with patch.object(singleton, "_EVENT_NAME", name):
            self.assertFalse(singleton.hand_over(self.root, ID), "nobody listens")
            with patch.object(singleton, "_handle", None):
                self.assertFalse(singleton.listen(self.root, Mock()), "only the holder listens")
            heard: queue.Queue = queue.Queue()
            with patch.object(singleton, "_handle", 1):
                self.assertTrue(singleton.listen(self.root, lambda value: heard.put(value) or 1 / 0))
            for value, wanted in ((ID, ID), (None, None), ("../../x", None), (["a"], None)):
                self.assertTrue(singleton.hand_over(self.root, value))
                self.assertEqual(heard.get(timeout=5), wanted)
            self.assertFalse((self.root / singleton.REQUEST_FILE).exists())

    def test_second_start_shows_the_window(self) -> None:
        self.api._window = Mock()
        with patch.object(self.app, "_bring_forward") as forward:
            self.api._second_start(None)
            self.api._push.assert_not_called()
            self.api._second_start(self.item.variant)
        self.assertEqual(forward.call_count, 2)
        self.api._push.assert_called_once_with("instances", "onLaunchRequest", {})
        self.assertEqual(self.api._launch_request, self.item.variant)

    def test_main_hands_over(self) -> None:
        with patch.object(self.app.singleton, "acquire", return_value=False), patch.object(self.app, "create_window") as window, \
                patch.object(self.app.singleton, "hand_over", return_value=True) as handed:
            self.assertEqual(self.app.main(ID), 0)
        handed.assert_called_once_with(self.app.data_dir(), ID)
        window.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
