"""Automatic world backups: after a normal close, for the worlds that were played, never in the way.

Run with python -B scripts/test_autobackup.py.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import test_worldfiles  # noqa: E402
from test_worldfiles import VERSION, put  # noqa: E402

from core import autobackup, backups, installer, storage, worldfiles  # noqa: E402
from core.instances import InstanceError  # noqa: E402

Base = test_worldfiles.Base
never = lambda: False  # noqa: E731


class Engine(Base):
    def change(self, blocks: bytes, folder: str = "W") -> None:
        put(self.saves / folder / "region" / "r.0.0.mca", blocks)

    def names(self, pattern: str = "*") -> set[str]:
        return {path.name for path in self.zips.glob(pattern)}

    def auto(self, blocks: bytes, folder: str = "W") -> Path:
        """Backups are told apart by the second they were made in."""
        self.change(blocks, folder)
        made = autobackup.back_up(self.game, self.saves, folder, never)
        self.count = getattr(self, "count", 0) + 1
        return made.rename(made.with_name(f"Worlds-20260101-0000{self.count:02}" + made.name[22:]))

    def test_only_the_worlds_that_were_played(self) -> None:
        self.world("Old", b"x")
        os.utime(self.saves / "Old" / "level.dat", (1_000, 1_000))
        self.assertEqual(autobackup.played(self.game, [self.saves, self.game / "none"], time.time() - 5), [(self.saves, "W")])
        self.assertEqual(autobackup.played(self.game, [self.saves], time.time() + 60), [])

    def test_the_newest_three_of_each_world_stay(self) -> None:
        self.world("Other", b"o")
        other = self.auto(b"o1", "Other")
        made = [self.auto(bytes([number])) for number in range(3)]
        self.assertTrue(all(path.is_file() for path in made))
        newest = autobackup.back_up(self.game, self.saves, "W", never)
        self.assertEqual(newest, made[2])  # Nothing changed: no second copy of the same.
        self.change(b"last")
        newest = autobackup.back_up(self.game, self.saves, "W", never)
        self.assertEqual(self.names(), {other.name, made[1].name, made[2].name, newest.name})
        self.recycle.assert_not_called()

    def test_a_clock_that_was_ahead_does_not_cost_the_new_one(self) -> None:
        for number in range(3):
            made = self.auto(bytes([number]))
            made.rename(made.with_name(made.name.replace("20260101", "20990101")))
        self.change(b"last")
        newest = autobackup.back_up(self.game, self.saves, "W", never)
        self.assertTrue(newest.is_file())
        self.assertEqual(len(self.names()), 3)

    def test_other_backups_are_never_touched(self) -> None:
        by_hand = []
        for number in range(5):
            self.change(b"hand%d" % number)
            by_hand.append(backups.save(self.game, self.saves, ["W"]))
        self.world("Second", b"s")
        both = backups.save(self.game, self.saves, ["Second", "W"], automatic=True)
        for number in range(6):
            self.auto(b"auto%d" % number)
        self.assertTrue(all(path.is_file() for path in (*by_hand, both)))
        self.assertEqual(len(self.names("*.auto.zip")), 3)

    def test_the_same_world_name_somewhere_else(self) -> None:
        elsewhere = self.game / "saves"
        self.world("W", b"far", saves=elsewhere)
        far = autobackup.back_up(self.game, elsewhere, "W", never)
        for number in range(5):
            self.auto(b"%d" % number)
        self.assertTrue(far.is_file())

    def test_a_backup_that_has_to_stay_is_never_an_automatic_one(self) -> None:
        rolling = autobackup.back_up(self.game, self.saves, "W", never)
        kept = backups.save(self.game, self.saves, ["W"], automatic=True)  # Before a world changes format.
        self.assertNotEqual(rolling, kept)
        self.assertFalse(kept.name.endswith(".auto.zip"))
        rolling.unlink()
        self.assertEqual(autobackup.back_up(self.game, self.saves, "W", never), kept)  # But the other way round is fine.

    def test_listed_restored_and_counted_apart(self) -> None:
        made = autobackup.back_up(self.game, self.saves, "W", never)
        listed, = worldfiles.list_archives(self.game)
        self.assertTrue(listed.automatic)
        self.change(b"newer")
        worldfiles.restore(self.source, made.name, "W")
        self.assertEqual(self.blocks(), b"old")
        hand = [archive for archive in worldfiles.list_archives(self.game) if not archive.automatic]
        self.assertEqual(len(hand), 1)  # The world that was replaced.
        self.assertEqual(storage._old_backups(self.game, 1), [])

    def test_stopped_before_every_file(self) -> None:
        for allowed in range(12):
            left = [allowed]

            def stop() -> bool:
                left[0] -= 1
                return left[0] < 0

            try:
                autobackup.back_up(self.game, self.saves, "W", stop)
                break
            except autobackup.Stopped:
                self.assertEqual(self.names(), set())
        self.assertGreater(allowed, 4)
        self.assertEqual(len(self.names()), 1)

    def test_a_drive_that_is_almost_full(self) -> None:
        with patch.object(autobackup.shutil, "disk_usage", return_value=SimpleNamespace(free=autobackup.SPARE_BYTES)):
            with self.assertRaisesRegex(InstanceError, "almost full"):
                autobackup.back_up(self.game, self.saves, "W", never)
        self.assertEqual(self.names(), set())

    def test_a_backup_that_cannot_be_read_back_deletes_nothing(self) -> None:
        made = [self.auto(bytes([number])) for number in range(3)]
        self.change(b"last")
        with patch.object(backups, "_reads_well", return_value=False), self.assertRaisesRegex(InstanceError, "failed verification"):
            autobackup.back_up(self.game, self.saves, "W", never)
        self.assertEqual(self.names(), {path.name for path in made})

    def test_damage_is_noticed(self) -> None:
        made = autobackup.back_up(self.game, self.saves, "W", never)
        with zipfile.ZipFile(made) as archive:
            info = archive.getinfo("W/region/r.0.0.mca")
            self.assertTrue(backups._reads_well(archive, info))
            info.CRC ^= 1
            self.assertFalse(backups._reads_well(archive, info))


class FromTheLauncher(Base):
    def setUp(self) -> None:
        super().setUp()
        from gui_web import app
        self.app = app
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.enterContext(patch.object(app, "_read_settings", side_effect=lambda: dict(self.settings)))
        self.settings = {"backups": True}

    def played(self, code: int = 0, variant: str = "", crash: object = None) -> None:
        """A whole session, from the main menu to the closed window."""
        game = SimpleNamespace(pid=1, started_at=time.time() - 60, log_path=self.root / "log", is_running=Mock(return_value=False),
                               process=Mock(**{"poll.return_value": code}), wait=Mock())
        self.api._game, self.api._running_instance = game, self.item.directory
        self.api._last_launch = {"directory": self.game, "history": (VERSION, variant or self.item.variant), "game": game,
                                 "gameDirectory": self.item.directory, "memoryMb": 2048, "variant": "fabric", "version": VERSION}
        with (patch.object(self.api, "_spawn", side_effect=lambda name, fn, *args: fn(*args) or {"ok": True}),
              patch.object(self.app.launch, "find_crash_report", return_value=crash), patch.object(self.api, "_offer_help")):
            self.api._watch_until_exit(game, VERSION, self.item.directory)

    def made(self) -> list:
        return worldfiles.list_archives(self.game)

    def said(self, event: str) -> list[str]:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[:2] == ("job", event)]

    def test_after_playing(self) -> None:
        self.world("Old", b"x")
        os.utime(self.saves / "Old" / "level.dat", (1_000, 1_000))
        self.played()
        archive, = self.made()
        self.assertTrue(archive.automatic)
        self.assertEqual([world[0] for world in archive.worlds], ["W"])
        self.assertEqual(self.said("onResult"), ["Backed up W."])
        self.assertFalse(self.api._busy)
        self.api.worlds_list(VERSION, self.item.variant)
        for _ in range(100):
            lists = [call.args[2] for call in self.api._push.call_args_list if call.args[:2] == ("worlds", "onList")]
            if lists:
                break
            time.sleep(0.05)
        self.assertTrue(lists[0]["backups"][0]["automatic"])

    def test_the_shared_worlds_of_a_built_in_version(self) -> None:
        self.world("Shared", b"s", saves=installer.shared_data_directory(self.game) / "saves")
        self.played(variant="fabric")
        self.assertEqual({world[0] for archive in self.made() for world in archive.worlds}, {"Shared", "W"})

    def test_off_until_somebody_wants_it(self) -> None:
        self.settings = {}
        self.assertFalse(self.api.options_get()["options"]["backups"])
        self.played()
        self.assertEqual(self.made(), [])

    def test_not_after_a_crash(self) -> None:
        self.played(code=1)
        self.played(crash=self.root / "crash.txt")
        self.assertEqual(self.made(), [])

    def test_nothing_played_says_nothing(self) -> None:
        os.utime(self.saves / "W" / "level.dat", (1_000, 1_000))
        self.played()
        self.assertEqual((self.made(), self.said("onResult"), self.said("onNotice")), ([], [], []))

    def test_one_world_that_fails_does_not_stop_the_others(self) -> None:
        self.world("A", b"a")
        real = autobackup.back_up

        def back_up(game, saves, folder, stop):
            if folder == "A":
                raise InstanceError("Broken.")
            return real(game, saves, folder, stop)

        with patch.object(autobackup, "back_up", back_up):
            self.played()
        self.assertEqual([world[0] for archive in self.made() for world in archive.worlds], ["W"])
        self.assertIn("Broken.", self.said("onNotice")[0])

    def test_a_full_drive_is_told(self) -> None:
        with patch.object(autobackup.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.played()
        self.assertIn("almost full", self.said("onNotice")[0])

    def in_the_middle(self, then) -> threading.Thread:
        """Start a backup of a large world and call ``then`` while it is being made."""
        for number in range(40):
            put(self.saves / "W" / "region" / f"r.{number}.mca", b"z")
        real, reached = zipfile.ZipFile.write, threading.Event()

        def slow(*args, **kwargs):
            reached.set()
            time.sleep(0.03)
            return real(*args, **kwargs)

        self.enterContext(patch.object(zipfile.ZipFile, "write", slow))
        thread = threading.Thread(target=self.api._back_up_played, args=(self.game, [self.saves], 0.0))
        thread.start()
        self.assertTrue(reached.wait(10))
        then()
        return thread

    def test_play_goes_first(self) -> None:
        state = {}

        def play() -> None:
            self.assertTrue(self.api._claim())
            done = threading.Event()

            def worker() -> None:
                state["idle"] = self.api._backup_idle.is_set()
                state["left"] = [path.name for path in self.zips.iterdir()]
                self.api._game = Mock(**{"is_running.return_value": True})
                done.set()

            started = time.monotonic()
            self.api._start_job("play", worker)
            self.assertTrue(done.wait(10))
            state["waited"] = time.monotonic() - started

        thread = self.in_the_middle(play)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual((state["idle"], state["left"]), (True, []))
        self.assertLess(state["waited"], 1)
        self.assertEqual(self.made(), [])

    def test_another_job_only_delays_it(self) -> None:
        def job() -> None:
            self.assertTrue(self.api._claim())
            self.api._start_job("job", lambda: time.sleep(0.2))

        self.in_the_middle(job).join(20)
        self.assertEqual(len(self.made()), 1)


if __name__ == "__main__":
    unittest.main()
