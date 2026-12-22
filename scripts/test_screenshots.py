"""Screenshots: every instance's once, damaged ones harmless, nothing outside reachable.

Run with python -B scripts/test_screenshots.py. The Recycle Bin and the clipboard are stand-ins.
"""

from __future__ import annotations

import io
import logging
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import disk, installer, instances, screenshots  # noqa: E402
from core.instances import InstanceError  # noqa: E402
from core.screenshots import ScreenshotError  # noqa: E402
from gui_web import app  # noqa: E402

REFUSED = (ScreenshotError, InstanceError)


def huge_png() -> bytes:
    """A few bytes that claim to be 60000 x 60000 pixels."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 60000, 60000, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0" * 1000)) + chunk(b"IEND", b""))


class Screenshots(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-shots-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.game, self.gone = self.root / "game", []
        self.recycle = self.enterContext(patch.object(disk, "recycle", side_effect=self.bin_it))
        self.item = instances.create(self.game, "Quiet Valley", "1.21.1", "fabric")
        self.own = self.item.directory / "screenshots"
        self.shared = installer.shared_data_directory(self.game) / "screenshots"
        self.taken = 1_700_000_000
        self.shot(self.shared, "2026-01-01_10.00.00.png")
        self.shot(self.own, "own.png")
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}

    def bin_it(self, path: Path, **_) -> bool:
        self.gone.append(path.name)
        path.unlink()
        return True

    def shot(self, folder: Path, name: str, data: bytes | None = None, size=(1920, 1080)) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        if data is None:
            Image.new("RGB", size, (10, 200, 30)).save(path, format="PNG")
        else:
            path.write_bytes(data)
        self.taken += 10
        os.utime(path, (self.taken, self.taken))
        return path

    def names(self) -> list[tuple[str, str]]:
        return [(item.place, item.name) for item in screenshots.list_shots(self.game)]

    def pushed(self, event: str) -> list[dict]:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[:2] == ("screenshots", event)]

    def test_every_picture_once_newest_first(self) -> None:
        built_in = installer.variant_instance("1.21.1", "optimized", self.game)
        installer.link_shared_data(built_in, self.game)
        self.assertTrue((built_in / "screenshots" / "2026-01-01_10.00.00.png").exists())
        self.shot(self.game / "saves", "not-one.png")
        self.shot(self.own, "notes.txt", b"x")
        (self.own / "folder.png").mkdir()
        self.assertEqual(self.names(), [(self.item.directory.name, "own.png"), ("shared", "2026-01-01_10.00.00.png")])
        self.assertEqual([item.where for item in screenshots.list_shots(self.game)], ["Quiet Valley", ""])
        self.assertEqual(screenshots.list_shots(self.root / "nowhere"), [])

    def test_links_out_are_ignored(self) -> None:
        outside = self.shot(self.root / "outside", "private.png").parent
        other = instances.create(self.game, "Other", "1.21.1", "fabric")
        installer._make_directory_link(other.directory / "screenshots", outside)
        self.assertEqual(len(self.names()), 2)
        with self.assertRaises(REFUSED):
            screenshots.find(self.game, other.directory.name, "private.png")

    def test_only_what_is_listed_can_be_reached(self) -> None:
        self.shot(self.root, "secret.png")
        for place, name in (("shared", "../../../secret.png"), ("shared", str(self.root / "secret.png")), ("..", "secret.png"), ("shared", "x.png"),
                            ("nope", "own.png"), ("shared", ""), ("shared", None), (None, "own.png"), ("shared", "options.txt")):
            for action in ("view", "copy", "folder", "delete"):
                self.assertFalse(self.api.screenshot_do(action, place, name)["ok"], (place, name))
        self.assertEqual(self.gone, [])

    def test_sizes(self) -> None:
        path = self.shot(self.own, "wide.png", size=(4000, 1000))
        with Image.open(io.BytesIO(screenshots.picture(path, 320))) as small:
            self.assertEqual((small.format, small.size), ("JPEG", (320, 80)))
        bitmap, png = screenshots.clipboard_formats(path)
        self.assertEqual(struct.unpack("<Iii", bitmap[:12]), (40, 4000, 1000))
        with Image.open(io.BytesIO(png)) as copy:
            self.assertEqual(copy.size, (4000, 1000))

    def test_damaged_and_oversized_pictures(self) -> None:
        good = self.shot(self.own, "good.png").read_bytes()
        flipped = bytearray(good)
        flipped[len(good) // 2] ^= 0xFF
        for number, data in enumerate((b"", b"text", good[:50], good[:-40], bytes(flipped), huge_png(), b"GIF89a" + b"\0" * 50)):
            path = self.shot(self.own, f"bad{number}.png", data)
            with self.subTest(number=number), self.assertRaises(ScreenshotError):
                screenshots.picture(path, 320)
        with patch.object(screenshots, "MAX_BYTES", 10), self.assertRaisesRegex(ScreenshotError, "too large"):
            screenshots.picture(self.own / "good.png", 320)
        self.api.screenshots_list()
        thumbs = {item["name"]: item["image"] for item in self.pushed("onThumb")}
        self.assertEqual(sum(1 for image in thumbs.values() if image is None), 7)
        self.assertTrue(thumbs["good.png"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(self.api.screenshot_do("delete", self.item.directory.name, "bad0.png")["ok"], "a damaged one can go")

    def test_pages(self) -> None:
        for number in range(30):
            self.shot(self.own, f"n{number:02d}.png", b"x")
        self.api.screenshots_list()
        first = self.pushed("onList")[-1]
        self.assertEqual((first["total"], len(first["shots"]), first["shots"][0]["name"]), (32, 24, "n29.png"))
        self.api.screenshots_list(24)
        self.assertEqual(len(self.pushed("onList")[-1]["shots"]), 8)
        for odd in (-5, "x", None, 99):
            self.assertTrue(self.api.screenshots_list(odd)["ok"])

    def test_what_the_viewer_does(self) -> None:
        at = self.item.directory.name, "own.png"
        self.assertTrue(self.api.screenshot_do("view", *at)["image"].startswith("data:image/jpeg"))
        with patch.object(app, "_clipboard_set", return_value=True) as clipboard, patch.object(app, "_reveal_in_explorer") as reveal:
            self.assertTrue(self.api.screenshot_do("copy", *at)["ok"])
            self.assertEqual(clipboard.call_args.args[0][0][0], app.CF_DIB)
            clipboard.return_value = False
            self.assertIn("clipboard", self.api.screenshot_do("copy", *at)["error"])
            self.assertTrue(self.api.screenshot_do("folder", *at)["ok"])
            reveal.assert_called_once_with(self.own / "own.png")
        self.assertFalse(self.api.screenshot_do("explode", *at)["ok"])
        self.recycle.side_effect = lambda path, **_: False
        self.assertIn("Recycle Bin", self.api.screenshot_do("delete", *at)["error"])
        self.recycle.side_effect = self.bin_it
        self.assertTrue(self.api.screenshot_do("delete", *at)["ok"])
        self.assertEqual(self.gone, ["own.png"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
