"""The languages: every text has a translation, and nothing on the page skips them.

Run with python -B scripts/test_language.py. No network and no window.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import language_texts as source
from gui_web import app, language

# What looks like a text in a script but is not one, or is the same everywhere.
NOT_TEXTS = {"(prefers-reduced-motion: reduce)", "Installed", "Tab", "Escape", "Enter", "Minecraft ", "Language", "Files",
             "x-button x-button--small "}


def holes(text: str) -> list[str]:
    return sorted(set(re.findall(r"\{\w+\}", text)))


class Files(unittest.TestCase):
    def test_english_lists_exactly_what_the_launcher_says(self) -> None:
        listed, said = set(source.read("en")) - {"@name"}, source.texts()
        self.assertEqual(sorted(said - listed), [], "run scripts/language_texts.py --write")
        self.assertEqual(sorted(listed - said), [], "run scripts/language_texts.py --write")

    def test_every_language_has_every_text(self) -> None:
        english = source.read("en")
        self.assertIn("el", [path.stem for path in source.WORDS.glob("*.json")])
        for path in source.WORDS.glob("*.json"):
            with self.subTest(path.stem):
                words = source.read(path.stem)
                self.assertEqual(sorted(set(english) ^ set(words)), [])
                self.assertEqual([key for key, value in words.items() if not value.strip()], [])
                self.assertEqual([key for key, value in words.items() if key != "@name" and holes(key) != holes(value)], [])

    def test_greek_is_greek(self) -> None:
        same = [key for key, value in source.read("el").items() if key == value and re.search(r"[A-Za-z]{3,} [a-z]{2,}", key)]
        self.assertEqual(same, [])

    def test_no_text_goes_around_the_translation(self) -> None:
        self.assertEqual([text for text in source.bare_texts() if text.split(": ", 1)[1] not in NOT_TEXTS], [])

    def test_translations_are_never_html(self) -> None:
        for script in source.WEB.glob("*.js"):
            self.assertNotRegex(script.read_text(encoding="utf-8"), r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", script.name)

    def test_the_reader_finds_what_it_should(self) -> None:
        found, bare = source.script_texts(
            'say(t("One, \\"two\\"", {a: "Not this one"})); // t("comment")\nx = t(on ? "Yes" : "No"); y = "Left out here"; w = "SHOUTED..."; z = /t\\("no"\\)/;')
        self.assertEqual(found, {'One, "two"', "Yes", "No"})
        self.assertEqual(bare, ["Not this one", "Left out here", "SHOUTED..."])


class Messages(unittest.TestCase):
    """Python's own messages, translated on their way to the player."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.greek = language.Language(source.WORDS)
        cls.greek.use("el")

    def test_every_text_is_recognised_when_it_is_filled_in(self) -> None:
        words, wrong = source.read("el"), []
        for text in source.python_texts():
            values = {name: str(3 + number) if name in language._NUMBERS else f"Zq{number}"
                      for number, name in enumerate(re.findall(r"\{(\w+)\}", text))}
            fill = lambda template: re.sub(r"\{(\w+)\}", lambda hole: values[hole[1]], template)
            if self.greek.text(fill(text)) != fill(words[text]):
                wrong.append((text, self.greek.text(fill(text))))
        self.assertEqual(wrong, [])

    def test_names_stay_as_they_are(self) -> None:
        self.assertEqual(self.greek.text("World Of Mods is ready."), "Έτοιμο: World Of Mods.")
        self.assertEqual(self.greek.text("Could not install Mods: boom"), "Δεν εγκαταστάθηκε: Mods: boom")
        answer = {"name": "Mods", "title": "Settings", "description": "Memory", "id": "Quit", "folder": "Notes", "kind": "Open",
                  "results": [{"title": "Memory"}], "blocks": [{"spans": [{"text": "Quit"}]}], "mods": ["Memory", "Quit"]}
        self.assertEqual(self.greek.payload(answer), answer)
        self.assertEqual(self.greek.payload({"items": ["Notes", "Memory"]}), {"items": ["Notes", "Memory"]})

    def test_no_text_swallows_the_one_before_it(self) -> None:
        for english, greek in (
            ("2.4 MB freed. 10.2 MB moved to the Recycle Bin. Empty it to get the space back.",
             "Ελευθερώθηκαν 2.4 MB. Μεταφέρθηκαν στον Κάδο Ανακύκλωσης: 10.2 MB. Άδειασέ τον για να ελευθερωθεί ο χώρος."),
            ("2 mods: Sodium, Lithium. 1 no longer on Modrinth, so left out.",
             "2 mods: Sodium, Lithium. Δεν είναι πια στο Modrinth, οπότε έμειναν έξω: 1."),
            ("3 mods. Not on Modrinth, so left out: a.jar, b.jar", "3 mods. Δεν είναι στο Modrinth, οπότε έμειναν έξω: a.jar, b.jar"),
            ("My Pack is now version 2.0. Kept 1 settings file you had changed.",
             "Το My Pack είναι τώρα στην έκδοση 2.0. Κρατήθηκε 1 αρχείο ρυθμίσεων που είχες αλλάξει."),
            ("1 updated, 1 failed. Press Update all to try the failed ones again.",
             "ενημερώθηκαν 1, απέτυχαν 1. Πάτα Ενημέρωση όλων για να δοκιμάσεις ξανά όσα απέτυχαν."),
            ("Mr. Lamp is ready.", "Έτοιμο: Mr. Lamp."),
        ):
            self.assertEqual(self.greek.text(english), greek)
        # A message inside another one can be several sentences long. No part of it stays English.
        for english in (
            "Sign in failed: The login redirect carried the wrong state value and was rejected. Start the login again. Click Sign in to try again.",
            "Could not check your Minecraft login: The saved login could not be renewed. Sign in again. Click Sign in, then press Play again.",
        ):
            self.assertNotRegex(self.greek.text(english).replace("Minecraft", ""), "[A-Za-z]{3,}")

    def test_a_reason_inside_a_message_is_translated_too(self) -> None:
        said = self.greek.text("Could not install 1.21.1: The drive is full. Free up some space, then try again.")
        self.assertEqual(said, "Δεν εγκαταστάθηκε: 1.21.1: Ο δίσκος είναι γεμάτος. Ελευθέρωσε λίγο χώρο και δοκίμασε ξανά.")

    def test_sentences_put_together_and_what_nobody_knows(self) -> None:
        self.assertEqual(self.greek.text("3 updated, 2 up to date, 1 skipped (not from Modrinth), 1 failed."),
                         "ενημερώθηκαν 3, ήδη ενημερωμένα 2, παραλείφθηκαν 1 (δεν είναι από το Modrinth), απέτυχαν 1.")
        self.assertEqual(self.greek.text("Checked 1,204 files, repaired 2. Ready to play."),
                         "Ελέγχθηκαν 1,204 αρχεία, επισκευάστηκαν 2. Έτοιμο για παιχνίδι.")
        self.assertEqual(self.greek.text("Only a library says this. Try again now."), "Only a library says this. Try again now.")
        self.assertEqual(self.greek.text(""), "")

    def test_only_messages_of_an_answer_change(self) -> None:
        self.assertEqual(
            self.greek.payload({"ok": False, "status": "ok", "error": "Something else is still running.",
                                "checks": ({"id": "memory", "title": "Memory", "fix": None, "status": "ok"},)}),
            {"ok": False, "status": "ok", "error": "Κάτι άλλο τρέχει ακόμα.",
             "checks": [{"id": "memory", "title": "Μνήμη", "fix": None, "status": "ok"}]})
        self.assertEqual(self.greek.payload({"status": "Checking mods...", "percent": 5})["status"], "Έλεγχος των mods...")

    def test_english_is_left_alone(self) -> None:
        english, answer = language.Language(source.WORDS), {"error": "Memory"}
        self.assertIs(english.payload(answer), answer)
        self.assertEqual(english.text("Memory"), "Memory")

    def test_a_long_message_does_not_take_long(self) -> None:
        begin = time.perf_counter()
        self.greek.text("Nobody knows this one; not a bit: (really). " * 60)
        self.greek.text("Could not install " * 200)
        self.assertLess(time.perf_counter() - begin, 5)


class Choice(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-language-")
        self.addCleanup(temp.cleanup)
        environment = patch.dict(os.environ, {"APPDATA": temp.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.addCleanup(app.LANGUAGE.use, "en")
        app.LANGUAGE.use("en")
        self.folder = Path(temp.name)

    def test_a_new_file_is_a_new_language(self) -> None:
        for name, content in (("en", {"@name": "English"}), ("xx", {"@name": "Test"}), ("yy", {}), ("not a code", {})):
            (self.folder / f"{name}.json").write_text(json.dumps(content), encoding="utf-8")
        (self.folder / "zz.json").write_text("broken", encoding="utf-8")
        words = language.Language(self.folder)
        self.assertEqual([entry["code"] for entry in words.available()], ["en", "xx", "yy", "zz"])
        self.assertEqual(words.available()[1]["name"], "Test")
        for wrong in ("../en", "", None, 5, "qq"):
            self.assertEqual(words.use(wrong), "en")

    def test_choosing_is_remembered(self) -> None:
        api = app.Api()
        self.assertEqual(api.language_get()["language"], "en")
        self.assertEqual(api.language_set("el"), {"ok": True, "now": True})
        self.assertEqual(api.language_get()["language"], "el")
        self.assertEqual(app._read_settings()["language"], "el")
        self.assertFalse(api.language_set("../../secret")["ok"])
        self.assertEqual(app._read_settings()["language"], "el")

    def test_not_while_the_login_is_checked(self) -> None:
        api = app.Api()
        api._restoring = True
        self.assertFalse(api.language_set("el")["now"], "the page would load again and miss who signed in")

    def test_the_page_hears_greek_and_the_log_stays_english(self) -> None:
        api, window = app.Api(), MagicMock()
        api._window = window
        app.LANGUAGE.use("el")
        page = app.LANGUAGE.spoken(api)
        self.assertEqual(page.language_set("qq")["error"], "Αυτή η γλώσσα δεν υπάρχει εδώ.")
        self.assertEqual(api.language_set("qq")["error"], "That language is not here.")
        with self.assertLogs(app.LOG, "ERROR") as log:
            api._failed("Something else is still running.")
        self.assertIn("Something else is still running.", log.output[0])
        self.assertIn(json.dumps("Κάτι άλλο τρέχει ακόμα."), window.evaluate_js.call_args[0][0])
        with patch.object(app.dialogs, "confirm", return_value=True) as confirm:
            api._confirm("Delete mod", "Nothing to cancel.")
        self.assertEqual(confirm.call_args[0][1:], ("Διαγραφή mod", "Δεν υπάρχει κάτι να ακυρωθεί."))

    def test_the_page_finds_the_same_calls(self) -> None:
        """pywebview lists the methods and reads the names of their parameters."""
        api = app.Api()
        page = app.LANGUAGE.spoken(api)
        calls = lambda thing: {name: inspect.getfullargspec(getattr(thing, name)).args for name in dir(thing)
                               if not name.startswith("_") and inspect.ismethod(getattr(thing, name))}
        self.assertEqual(calls(page), calls(api))
        self.assertGreater(len(calls(page)), 100)

    def test_a_running_job_keeps_its_page(self) -> None:
        api = app.Api()
        self.assertTrue(api._claim())
        answer = api.language_set("el")
        self.assertEqual((answer["ok"], answer["now"], app.LANGUAGE.code), (True, False, "en"))
        self.assertEqual(app._read_settings()["language"], "el")
        api._release()

    def test_the_first_language_is_the_one_of_windows(self) -> None:
        with patch("ctypes.windll") as windll:
            windll.kernel32.GetUserDefaultUILanguage.return_value = 0x0408
            self.assertEqual(language.of_windows(), "el")
            windll.kernel32.GetUserDefaultUILanguage.return_value = 0
            self.assertEqual(language.of_windows(), "en")


if __name__ == "__main__":
    unittest.main()
