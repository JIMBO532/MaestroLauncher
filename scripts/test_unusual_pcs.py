"""Full drives, files other programs hold, OneDrive, and screens of every size.

    python scripts/test_unusual_pcs.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import minecraft_launcher_lib as mll  # noqa: E402

from core import auth, backups, disk, installer, instances, modmanager, mods, profiles, servers  # noqa: E402
from core.mods import ModError  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402
import gui_web.app as app  # noqa: E402
from gui_web import placement  # noqa: E402

FULL = "The drive is full"


def full(*_args: object, **_kwargs: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def windows_error(code: int) -> OSError:
    return OSError(None, "Windows' own words", None, code)


class Words(unittest.TestCase):
    def test_every_cause_says_what_to_do(self) -> None:
        for error, words in (
            (OSError(errno.ENOSPC, "x"), FULL), (windows_error(112), FULL), (windows_error(39), FULL),
            (windows_error(32), "Another program"), (windows_error(33), "Another program"),
            (PermissionError(errno.EACCES, "x"), "read-only"), (windows_error(5), "read-only"),
            (windows_error(362), "OneDrive"), (windows_error(389), "OneDrive"), (windows_error(426), "OneDrive"),
            (windows_error(21), "connected"), (windows_error(206), "shorter path"), (windows_error(1392), "errors"),
            (windows_error(225), "Antivirus"), (OSError(errno.EINVAL, "Invalid argument"), "Invalid argument"),
            (ValueError("x"), "Close Minecraft"), (None, "Close Minecraft"),
        ):
            with self.subTest(repr(error)):
                self.assertIn(words, disk.explain(error))
                self.assertNotIn("WinError", disk.explain(error))
        try:
            try:
                full()
            except OSError as cause:
                raise ModError("outer") from cause
        except ModError as outer:
            self.assertTrue(disk.is_full(outer))


class FullDrive(unittest.TestCase):
    """The old file stays, nothing half-written does, and the reason is given."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def files(self) -> set[str]:
        return {str(path.relative_to(self.root)) for path in self.root.rglob("*") if path.is_file()}

    def test_a_real_full_write(self) -> None:
        """Every writer goes through a handle; make each one fail while it writes."""
        good = jar("a", "1.0")
        with FakeModrinth() as modrinth:
            url = modrinth.add("a", "aaaa", good)["files"][0]["url"]
            file = mods.ModFile("p", "a", "A", "v", "1", "v", "a.jar", url, len(good),
                                hashlib.sha1(good).hexdigest(), "release", "", (), ())
            opened = Path.open

            def fill_up(path: Path, mode: str = "r", *args: object, **kwargs: object):
                handle = opened(path, mode, *args, **kwargs)
                if "w" in mode and self.root in path.parents:
                    handle.write(b"half")

                    class Handle:
                        def __enter__(self): return self
                        def __exit__(self, *_exc): handle.close()
                        write = staticmethod(full)
                    return Handle()
                return handle

            with patch.object(Path, "open", fill_up):
                with self.assertRaises(ModError) as caught:
                    mods.download_file(file, self.root)
                self.assertIn(FULL, str(caught.exception))
                with self.assertRaises(modmanager.ModManagerError) as caught:
                    modmanager.download_verified(file.url, self.root / "b.part", sha1=file.sha1)
                self.assertIn(FULL, str(caught.exception))
        self.assertEqual(self.files(), set())

    def test_saved_lists_keep_what_they_had(self) -> None:
        data = self.root / "data"
        data.mkdir()
        server = servers.ServerEntry(name="Home", host="example.org", version="1.21.1")
        servers.save_servers(data, [server])
        before = (data / servers.SERVERS_FILENAME).read_bytes()
        with patch.object(servers.os, "fsync", full), self.assertRaises(servers.ServerError) as caught:
            servers.save_servers(data, [])
        self.assertIn(FULL, str(caught.exception))
        self.assertEqual((data / servers.SERVERS_FILENAME).read_bytes(), before)
        with patch.object(auth.os, "fsync", full), self.assertRaises(OSError):
            auth.atomic_write_bytes(data / "x.json", b"new")
        with patch.object(profiles, "write_json", full), self.assertRaises(instances.InstanceError) as caught:
            profiles._store(data / "profiles.json", {})
        self.assertIn(FULL, str(caught.exception))
        self.assertEqual(self.files(), {str(Path("data") / servers.SERVERS_FILENAME)})

    def test_a_backup(self) -> None:
        world = self.root / "saves" / "World"
        world.mkdir(parents=True)
        (world / "level.dat").write_bytes(b"level")
        with patch.object(zipfile.ZipFile, "write", full), self.assertRaises(instances.InstanceError) as caught:
            backups.save(self.root, self.root / "saves", ["World"])
        self.assertIn(FULL, str(caught.exception))
        self.assertEqual(self.files(), {str(Path("saves") / "World" / "level.dat")})
        self.assertTrue(backups.save(self.root, self.root / "saves", ["World"]).is_file(), "and works once there is room")

    def test_an_install(self) -> None:
        with patch.object(mll.install, "install_minecraft_version", full):
            with self.assertRaises(installer.InstallError) as caught:
                installer.install_version("1.21.1", self.root)
        self.assertIn(FULL, str(caught.exception))
        self.assertNotIn("Errno", str(caught.exception))

    def test_the_launchers_settings(self) -> None:
        path = self.root / "settings.json"
        path.write_text('{"gameFolder": "kept"}')
        with patch.object(app, "settings_path", return_value=path), patch.object(app.LOG, "exception"):
            with patch.object(app.disk, "replace", full):
                self.assertFalse(app._write_setting("window", {}))
            self.assertEqual(app._read_settings(), {"gameFolder": "kept"})
            self.assertTrue(app._write_setting("window", {"x": 1}))
            self.assertEqual(app._read_settings(), {"gameFolder": "kept", "window": {"x": 1}})


@unittest.skipUnless(sys.platform == "win32", "Windows locks files that are open")
class HeldFiles(unittest.TestCase):
    def test_a_scanner_that_lets_go_is_waited_for(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        new, old = folder / "new", folder / "old"
        new.write_text("new")
        old.write_text("old")
        held = old.open()
        threading.Timer(0.3, held.close).start()
        disk.replace(new, old)
        self.assertEqual(old.read_text(), "new")
        new.write_text("newer")
        with old.open():
            started = time.monotonic()
            with self.assertRaises(PermissionError) as caught:
                disk.replace(new, old, seconds=0.3)
            self.assertLess(time.monotonic() - started, 2)
        self.assertIn("Close Minecraft", disk.explain(caught.exception))
        self.assertEqual((old.read_text(), new.read_text()), ("new", "newer"))
        with self.assertRaises(FileExistsError):
            disk.rename(new, old)


HD = (0, 0, 1920, 1032)


class Screens(unittest.TestCase):
    def assertOnScreen(self, result: dict, screens: list, scale: float = 1.0) -> None:
        left, top = result["x"] * scale, result["y"] * scale
        right, bottom = left + result["width"] * scale, top + result["height"] * scale
        self.assertTrue(any(l - 2 <= left and t - 2 <= top and right <= r + 2 and bottom <= b + 2 for l, t, r, b in screens),
                        (result, screens))

    def test_a_first_start_is_the_usual_size_in_the_middle(self) -> None:
        for saved in (None, {}, "x", [], {"x": "1", "width": None}, {"width": -5, "height": float("nan")}, {"x": True, "y": True}):
            self.assertEqual(placement.fit(saved, [HD]), {"width": 1280, "height": 760, "min_size": (1024, 640)})
        self.assertEqual(placement.fit(None, [])["width"], 1280)

    def test_it_comes_back_where_it_was(self) -> None:
        second = (1920, 0, 3840, 1080)
        saved = {"x": 2000, "y": 100, "width": 1400, "height": 800, "maximized": False}
        self.assertEqual(placement.fit(saved, [HD, second]),
                         {"x": 2000, "y": 100, "width": 1400, "height": 800, "min_size": (1024, 640)})
        self.assertTrue(placement.fit({**saved, "maximized": True}, [HD, second])["maximized"])
        left = (-1920, 0, 0, 1080)
        self.assertEqual(placement.fit({**saved, "x": -1500}, [HD, left])["x"], -1500)

    def test_a_screen_that_is_gone(self) -> None:
        saved = {"x": 2000, "y": 100, "width": 1400, "height": 800}
        result = placement.fit(saved, [HD])
        self.assertNotIn("x", result, "centred on the main screen instead")
        self.assertEqual(result["width"], 1400)
        for x, y in ((-32000, -32000), (1850, 100), (100, 1020), (100, -500)):
            self.assertNotIn("x", placement.fit({**saved, "x": x, "y": y}, [HD]), (x, y))
        self.assertOnScreen(placement.fit({**saved, "x": 1700, "y": 900}, [HD]), [HD])

    def test_small_screens_and_big_scaling(self) -> None:
        for edges, scale in (((0, 0, 1366, 728), 1.0), ((0, 0, 1366, 720), 1.25), ((0, 0, 1920, 1008), 1.5),
                             ((0, 0, 1920, 984), 2.0), ((0, 0, 1280, 680), 1.0)):
            with self.subTest(edges=edges, scale=scale):
                for saved in (None, {"x": 10, "y": 10, "width": 3000, "height": 2000}):
                    result = placement.fit(saved, [edges], scale)
                    self.assertLessEqual(result["width"] * scale, edges[2] + 1)
                    self.assertLessEqual(result["height"] * scale, edges[3] + 1)
                    self.assertLessEqual(result["min_size"][0], result["width"])
                    self.assertLessEqual(result["min_size"][1], result["height"])
                    if saved:
                        self.assertOnScreen(result, [edges], scale)

    def test_the_page_is_zoomed_out_only_when_it_has_to_be(self) -> None:
        self.assertEqual(placement.zoom(1264, 721), 1.0)
        self.assertEqual(placement.zoom(1008, 601), 1.0)
        self.assertAlmostEqual(placement.zoom(944, 453), 0.755, 2)
        self.assertEqual(placement.zoom(0, 0), 1.0)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_the_real_screens(self) -> None:
        found, scale = placement.screens()
        self.assertGreaterEqual(scale, 1.0)
        width = ctypes.windll.user32.GetSystemMetrics(0)
        if width:
            self.assertTrue(found)
            self.assertLessEqual(found[0][2] - found[0][0], width)
        self.assertIsNone(placement.read(0))

    def test_the_frame_is_dark_and_stays_so(self) -> None:
        """Windows in light mode drew a white one, and pywebview puts it back when a Windows setting changes."""
        painted = []
        window = Mock(events=Mock(before_show=[], shown=[]))
        window.native.Handle.ToInt64.return_value = 7
        window.events.before_show = window.events.shown = Mock(__iadd__=lambda self, action: (action(), self)[1])
        with patch.object(placement, "paint_frame", side_effect=lambda *what: painted.append(what)):
            placement.keep_frame(window, "#0a0a0a")
            count = len(painted)
            window.native.update_title_bar_theme()
        self.assertEqual((count, set(painted), len(painted)), (2, {(7, "#0a0a0a")}, 3))
        self.assertFalse(placement.paint_frame(0, "#0a0a0a"), "no window, no crash")

    def test_the_launcher_uses_it(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "settings.json"
        path.write_text(json.dumps({"window": {"x": 5000, "y": 0, "width": 1300, "height": 700}}))
        with (patch.object(app, "settings_path", return_value=path), patch.object(placement, "screens", return_value=([HD], 1.0)),
              patch.object(app.webview, "create_window") as create):
            app.create_window()
        self.assertEqual((create.call_args.kwargs["width"], create.call_args.kwargs["height"]), (1300, 700))
        self.assertNotIn("x", create.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
