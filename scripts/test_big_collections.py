"""Hundreds of mods and servers, huge logs, and a launcher left open all day.

    python scripts/test_big_collections.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import launch, modmanager, servers  # noqa: E402
from core.mods import ModUnavailable  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402
import gui_web.app as app  # noqa: E402
from gui_web import api_play  # noqa: E402


class Mods(unittest.TestCase):
    COUNT = 320

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.modrinth = self.enterContext(FakeModrinth())
        self.folder = self.root / "mods"
        self.folder.mkdir()
        for number in range(self.COUNT):
            content = jar(f"mod{number}", "1.0", name=f"Mod {number:03}")
            if number % 2 == 0:
                self.modrinth.add(f"mod{number}", f"P{number:07}", content, version="1.0")
            (self.folder / f"mod{number}.jar").write_bytes(content)
        modmanager._facts.clear()
        modmanager._identified.clear()

    def test_switching_one_mod_off_does_not_read_the_others_again(self) -> None:
        first = modmanager.list_mods(self.root)
        self.assertEqual(len(first), self.COUNT)
        self.assertEqual(sum(mod.identified for mod in first), self.COUNT // 2)
        asked = len(self.modrinth.requests)
        self.assertLessEqual(asked, 4)
        modmanager.set_enabled(self.root, "mod7.jar", False)
        with patch.object(modmanager, "_hashes", side_effect=AssertionError("read again")):
            started = time.monotonic()
            second = modmanager.list_mods(self.root)
            self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(len(self.modrinth.requests), asked, "and Modrinth is not asked again")
        self.assertEqual([m.display_name for m in second], [m.display_name for m in first])
        self.assertEqual([m.file_name for m in second if not m.enabled], ["mod7.jar.disabled"])
        self.assertEqual(second[0].project_title, first[0].project_title)

    def test_a_changed_file_is_read_and_looked_up(self) -> None:
        modmanager.list_mods(self.root)
        new = jar("mod1", "2.0", name="Mod 001 new")
        self.modrinth.add("mod1", "P0000001", new, version="2.0")
        (self.folder / "mod1.jar").write_bytes(new)
        asked = len(self.modrinth.requests)
        found = {mod.file_name: mod for mod in modmanager.list_mods(self.root)}["mod1.jar"]
        self.assertEqual((found.version, found.modrinth_version_number), ("2.0", "2.0"))
        self.assertLessEqual(len(self.modrinth.requests) - asked, 2)

    def test_being_offline_is_not_remembered(self) -> None:
        with patch.object(modmanager, "_api_post", side_effect=ModUnavailable("off")):
            self.assertTrue(modmanager.modrinth_unreachable(modmanager.list_mods(self.root)))
        self.assertFalse(modmanager.modrinth_unreachable(modmanager.list_mods(self.root)))

    def test_what_is_remembered_is_bounded(self) -> None:
        with patch.object(modmanager, "FACTS_KEPT", 100):
            modmanager.list_mods(self.root)
            self.assertLessEqual(len(modmanager._facts), 100)
            self.assertLessEqual(len(modmanager._identified), 100)
            self.assertEqual(len(modmanager.list_mods(self.root)), self.COUNT)
        with patch.object(modmanager, "IDENTIFIED_FOR_SECONDS", -1):
            asked = len(self.modrinth.requests)
            modmanager.list_mods(self.root)
            self.assertGreater(len(self.modrinth.requests), asked, "answers get old")


class Servers(unittest.TestCase):
    def test_answers_arrive_while_others_are_awaited(self) -> None:
        entries = [servers.ServerEntry(name=f"S{n}", host=f"s{n}.example", version="1.21.1") for n in range(120)]
        seen: list[tuple[int, str]] = []

        def ping(host: str, port: int, timeout: float) -> servers.ServerStatus:
            time.sleep(0.02)
            return servers.ServerStatus(host=host, port=port)

        with patch.object(servers, "ping", ping):
            started = time.monotonic()
            result = servers.ping_many(entries, on_result=lambda at, status: seen.append((at, status.host)))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual([status.host for status in result], [entry.host for entry in entries])
        self.assertEqual(sorted(seen), [(n, f"s{n}.example") for n in range(120)])

    def test_the_page_hears_early(self) -> None:
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        entries = [servers.ServerEntry(name=f"S{n}", host=f"s{n}.example", version="1.21.1") for n in range(40)]
        servers.save_servers(data, entries)
        api = app.Api()
        pushed: list[dict] = []

        def ping(host: str, port: int, timeout: float) -> servers.ServerStatus:
            time.sleep(1.4 if host == "s39.example" else 0.05 if host < "s2" else 0.6)
            return servers.ServerStatus(host=host, port=port)

        with (patch.object(servers, "ping", ping), patch.object(api, "_x_data_dir", return_value=data),
              patch.object(api, "_push", lambda _channel, event, payload: pushed.append(payload))):
            api._x_ping_worker(api._x_ping_generation)
        self.assertGreater(len(pushed), 1)
        self.assertLess(len(pushed), 6, "but not once per server")
        self.assertTrue(all(payload.get("more") for payload in pushed[:-1]))
        self.assertEqual(len(pushed[-1]["results"]), 40)
        self.assertNotIn("more", pushed[-1])


class Logs(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.folder / "game.log"

    def wait(self, running: list[bool]) -> tuple:
        game = SimpleNamespace(log_path=self.log, process=SimpleNamespace(poll=lambda: 1),
                               is_running=lambda: running.pop(0) if running else False)
        with patch.object(app.time, "sleep"):
            return app.Api()._await_game_start(game, None)

    def test_a_huge_log_is_not_loaded_whole(self) -> None:
        line = b"[Render thread/ERROR]: something is wrong with a texture\n"
        with self.log.open("wb") as handle:
            for _ in range(60):
                handle.write(line * (1024 * 1024 // len(line)))
            handle.write(b"[12:00:00] [main/INFO]: " + api_play.MENU_MARKERS[0].encode() + b"\n")
        tracemalloc.start()
        try:
            self.assertEqual(self.wait([]), ("menu", None))
            self.assertLess(tracemalloc.get_traced_memory()[1], 12 * 1024 * 1024)
        finally:
            tracemalloc.stop()

    def test_each_part_is_read_once(self) -> None:
        self.log.write_bytes(b"a" * 5000)
        tail = api_play._LogTail(self.log)
        self.assertEqual("".join(tail.read()), "a" * 5000)
        self.assertEqual(list(tail.read()), [])
        with self.log.open("ab") as handle:
            handle.write(b"b" * 10)
        self.assertEqual([len(text) for text in tail.read()], [tail.OVERLAP + 10])
        self.assertEqual(list(api_play._LogTail(self.folder / "none").read()), [])

    def test_a_line_cut_in_two_is_found(self) -> None:
        marker = api_play.MENU_MARKERS[0].encode()
        for cut in (1, len(marker) // 2, len(marker) - 1):
            with patch.object(api_play._LogTail, "CHUNK", 4096):
                self.log.write_bytes(b"x" * (4096 - cut) + marker)
                self.assertEqual(self.wait([]), ("menu", None), cut)
        report = "C:\\Games\\crash-reports\\crash-2026.txt"
        line = f"---- Crash report saved to: #@!@# {report}\n".encode()
        with patch.object(api_play._LogTail, "CHUNK", 4096):
            self.log.write_bytes(b"x" * (4096 - len(line) + 12) + line)
            self.assertEqual(self.wait([]), ("crashed", report))
        self.log.write_bytes(line.rstrip())
        self.assertEqual(self.wait([True, False]), ("crashed", report), "even when the game dies in the middle of it")

    def test_old_logs_go(self) -> None:
        folder = self.folder / launch.LOG_DIRNAME
        folder.mkdir()
        for number in range(30):
            path = folder / f"1.21-{number:02}.log"
            path.write_bytes(b"x")
            os.utime(path, (number, number))
        (folder / "notes.txt").write_bytes(b"mine")
        launch._prune_logs(folder)
        kept = sorted(path.name for path in folder.glob("*.log"))
        self.assertEqual(kept, [f"1.21-{n:02}.log" for n in range(30 - launch.LOGS_KEPT + 1, 30)])
        self.assertTrue((folder / "notes.txt").exists())
        with patch.object(launch, "LOGS_KEPT_BYTES", 0):
            launch._prune_logs(folder)
        self.assertEqual(len(list(folder.glob("*.log"))), 3, "the newest stay however big they are")
        launch._prune_logs(self.folder / "none")

    def test_an_enormous_crash_report(self) -> None:
        report = self.folder / "crash.txt"
        report.write_text("Description: Out of memory\n\njava.lang.OutOfMemoryError: Java heap space\n" + "x\n" * 2_000_000)
        self.assertEqual(launch.summarize_crash_report(report), "Out of memory: java.lang.OutOfMemoryError: Java heap space")


class AllDay(unittest.TestCase):
    def test_nothing_piles_up(self) -> None:
        """A few hundred clicks leave no threads and no growing lists behind."""
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        api = app.Api()
        before = threading.active_count()
        with (patch.object(api, "_x_data_dir", return_value=data), patch.object(api, "_push")):
            for _ in range(300):
                api.servers_ping()
                api.mods_list("", "vanilla")
            deadline = time.monotonic() + 10
            while threading.active_count() > before and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertLessEqual(threading.active_count(), before)


if __name__ == "__main__":
    unittest.main()
