"""The languages: every text has a translation, and nothing on the page skips them.

Run with python -B scripts/test_language.py. No network and no window.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import language_texts as source
from gui_web import app, language

# What looks like a text in a script but is not one, or is the same everywhere.
NOT_TEXTS = {"(prefers-reduced-motion: reduce)", "Installed", "Tab", "Escape", "Enter", "Minecraft ", "Language",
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
            'say(t("One, \\"two\\"", {a: "Not this one"})); // t("comment")\nx = t(on ? "Yes" : "No"); y = "Left out here"; z = /t\\("no"\\)/;')
        self.assertEqual(found, {'One, "two"', "Yes", "No"})
        self.assertEqual(bare, ["Not this one", "Left out here"])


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
