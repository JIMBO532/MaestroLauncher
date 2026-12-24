"""Find the bad mod finds it, and always gives the mods back as they were.

Run with python -B scripts/test_badmod.py. The "game" is a rule about which mods crash.
"""

from __future__ import annotations

import json
import math
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import badmod, modmanager  # noqa: E402
from fake_modrinth import jar  # noqa: E402


class Killed(BaseException):
    """The launcher was ended in Task Manager."""


class BadMod(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-badmod-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "mods"
        self.folder.mkdir()

    def put(self, name: str, *needs: str, on: bool = True) -> None:
        path = self.folder / (f"{name}.jar" + ("" if on else ".disabled"))
        path.write_bytes(jar(name, depends={need: "*" for need in needs}))

    def files(self) -> set[str]:
        return {path.name for path in self.folder.iterdir()}

    def on(self) -> set[str]:
        return {path.stem for path in self.folder.glob("*.jar")}

    def search(self, crashes: Callable[[set[str]], bool], requires: Optional[dict] = None) -> tuple[badmod.State, int]:
        """Play until there is an answer. No round may be unplayable because a required mod is off."""
        state, rounds = badmod.start(self.root), 0
        while state.stage == badmod.TESTING:
            on = self.on()
            for name, needs in (requires or {}).items():
                self.assertFalse(name in on and not set(needs) <= on, f"{name} without {needs}")
            rounds += 1
            self.assertLess(rounds, 40)
            self.assertLessEqual(1, state.rounds_left)
            state = badmod.answer(self.root, crashes(on))
        return state, rounds

    def check(self, crashes: Callable[[set[str]], bool], requires: Optional[dict] = None) -> tuple[badmod.State, int]:
        before = self.files()
        result = self.search(crashes, requires)
        badmod.finish(self.root)
        self.assertEqual(self.files(), before)
        self.assertFalse(badmod.active(self.root))
        return result

    def test_every_single_culprit(self) -> None:
        for number in range(17):
            self.put(f"m{number}")
        self.put("already-off", on=False)
        for number in range(17):
            state, rounds = self.check(lambda on: f"m{number}" in on)
            self.assertEqual((state.stage, state.suspects, state.names), (badmod.FOUND, (f"m{number}.jar",), (f"M{number}",)))
            self.assertLessEqual(rounds, math.ceil(math.log2(17)) + 1)

    def test_random_mods_that_need_each_other(self) -> None:
        rng = random.Random(3)
        for case in range(60):
            for path in self.folder.iterdir():
                path.unlink()
            names = [f"m{number}" for number in range(rng.randint(1, 24))]
            requires = {name: rng.sample(names[:index], min(index, rng.choice((0, 0, 1, 2)))) for index, name in enumerate(names)}
            for name, needs in requires.items():
                self.put(name, *needs, "fabricloader", "never-installed")
            bad = rng.choice(names)
            with self.subTest(case=case, bad=bad):
                state, _ = self.check(lambda on: bad in on, requires)
                self.assertEqual((state.stage, state.suspects), (badmod.FOUND, (f"{bad}.jar",)))

    def test_two_mods_that_bring_the_same_thing(self) -> None:
        """Both off took the one that needs it along: everything was off, and every answer asked the same again."""
        for name in ("one", "two"):
            (self.folder / f"{name}.jar").write_bytes(jar(name, provides=["shared"]))
        self.put("user", "shared")
        for culprit in ("one", "two", "user"):
            state, _ = self.check(lambda on, culprit=culprit: culprit in on)
            self.assertIn(f"{culprit}.jar", state.suspects)

    def test_two_that_only_crash_together(self) -> None:
        for number in range(12):
            self.put(f"m{number}")
        for first, second in ((0, 11), (3, 4), (7, 2)):
            state, _ = self.check(lambda on: {f"m{first}", f"m{second}"} <= on)
            self.assertEqual(state.stage, badmod.FOUND)
            self.assertIn(state.suspects[0], (f"m{first}.jar", f"m{second}.jar"))

    def test_mods_that_need_each_other_are_named_together(self) -> None:
        self.put("a", "b")
        self.put("b", "a")
        self.put("c")
        state, _ = self.check(lambda on: "a" in on)
        self.assertEqual((state.stage, state.suspects), (badmod.FOUND, ("a.jar", "b.jar")))

    def test_not_a_mod_at_all(self) -> None:
        for number in range(6):
            self.put(f"m{number}")
        state, _ = self.check(lambda on: True)
        self.assertIn(state.stage, (badmod.NOT_A_MOD, badmod.UNSURE))
        self.put("alone")
        for number in range(6):
            (self.folder / f"m{number}.jar").unlink()
        self.assertEqual(self.check(lambda on: True)[0].stage, badmod.NOT_A_MOD)
        self.assertEqual(self.check(lambda on: "alone" in on)[0].stage, badmod.FOUND)

    def test_two_separate_culprits_are_not_called_certain(self) -> None:
        for number in range(8):
            self.put(f"m{number}")
        state, _ = self.check(lambda on: bool({"m1", "m6"} & on))
        self.assertEqual(state.stage, badmod.UNSURE)
        self.assertIn(state.suspects[0], ("m1.jar", "m6.jar"))

    def test_no_mods(self) -> None:
        self.put("off", on=False)
        with self.assertRaises(badmod.BadModError):
            badmod.start(self.root)
        self.assertFalse(badmod.active(self.root))

    def test_stopping_at_any_point_and_coming_back(self) -> None:
        """Cancelled after each round, or killed at each rename: the mods come back, or the search goes on."""
        for number in range(9):
            self.put(f"m{number}")
        self.put("mine", on=False)
        before = self.files()
        for rounds in range(5):
            state = badmod.start(self.root)
            for _ in range(rounds):
                if state.stage == badmod.TESTING:
                    state = badmod.answer(self.root, "m5" in self.on())
            badmod.finish(self.root)
            self.assertEqual(self.files(), before)
        real = os.rename
        for stop in range(1, 5):
            moves = 0

            def rename(source, target):
                nonlocal moves
                moves += 1
                if moves >= stop:
                    raise Killed
                real(source, target)

            with patch.object(os, "rename", rename), self.assertRaises(Killed):
                badmod.start(self.root)
            self.assertTrue(badmod.active(self.root))
            if stop % 2:
                self.assertEqual(self.search(lambda on: "m5" in on)[0].suspects, ("m5.jar",))
            badmod.finish(self.root)
            self.assertEqual(self.files(), before)

    @unittest.skipUnless(os.name == "nt", "Windows locks open files")
    def test_a_mod_in_use_keeps_the_record(self) -> None:
        for number in range(4):
            self.put(f"m{number}")
        before = self.files()
        state = badmod.start(self.root)
        held = self.folder / (state.switched_off[0] + ".disabled")
        with open(held, "rb"), self.assertRaises(badmod.BadModError):
            badmod.finish(self.root)
        self.assertTrue(badmod.active(self.root))
        badmod.finish(self.root)
        self.assertEqual(self.files(), before)

    def test_an_answer_that_could_not_be_carried_out_is_asked_again(self) -> None:
        for number in range(8):
            self.put(f"m{number}")
        before = self.files()
        first = badmod.start(self.root)
        with patch.object(badmod.modmanager, "set_enabled", side_effect=badmod.modmanager.ModManagerError("in use")):
            with self.assertRaises(badmod.BadModError):
                badmod.answer(self.root, "m7" in self.on())
        self.assertEqual(badmod.load(self.root), first, "that round still waits for its answer")
        self.assertEqual(self.search(lambda on: "m7" in on)[0].suspects, ("m7.jar",))
        badmod.finish(self.root)
        self.assertEqual(self.files(), before)

    def test_a_mod_that_is_there_twice(self) -> None:
        self.put("a")
        self.put("a", on=False)
        self.put("b")
        with self.assertRaisesRegex(badmod.BadModError, "a.jar is in Mods twice"):
            badmod.start(self.root)
        self.assertFalse(badmod.active(self.root))

    def test_every_mod_off_and_it_still_crashes(self) -> None:
        self.put("lib")
        self.put("one", "lib")
        self.put("two", "lib")
        self.assertEqual(self.check(lambda on: True)[0].stage, badmod.NOT_A_MOD)

    def test_what_changes_meanwhile(self) -> None:
        for number in range(8):
            self.put(f"m{number}")
        state = badmod.start(self.root)
        gone = state.switched_off[0]
        (self.folder / (gone + ".disabled")).unlink()
        self.put("new")
        state, _ = self.search(lambda on: "m7" in on)
        self.assertEqual(state.suspects, ("m7.jar",))
        self.assertEqual(badmod.finish(self.root), [gone])
        self.assertEqual(self.files(), {f"m{n}.jar" for n in range(8)} - {gone} | {"new.jar"})

    def test_a_damaged_record_moves_nothing(self) -> None:
        self.put("a")
        self.put("b")
        record = self.root / badmod.RECORD
        outside = self.root / "outside.jar"
        outside.write_bytes(b"x")
        good = {"original": ["a.jar"], "crowd": ["a.jar"], "suspects": ["a.jar"], "off": [], "round": 1, "stage": "testing"}
        for bad in ("", "[]", "{}", json.dumps({**good, "original": ["../outside.jar"]}), json.dumps({**good, "off": [5]})):
            record.write_text(bad)
            self.assertFalse(badmod.active(self.root), bad)
            with self.assertRaises(badmod.BadModError):
                badmod.answer(self.root, True)
            self.assertEqual(badmod.finish(self.root), [])
        self.assertEqual(self.files(), {"a.jar", "b.jar"})
        self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
