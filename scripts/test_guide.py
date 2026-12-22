"""The three steps of a first start: only for a new install, and until done or skipped.

Run with python -B scripts/test_guide.py. No network and no window.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import accounts  # noqa: E402
from core.auth import Account  # noqa: E402
from gui_web import app  # noqa: E402


class Guide(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-guide-")
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.game = Path(temp.name) / "game"

    def start(self) -> app.Api:
        """The launcher, as if it was just opened."""
        api = app.Api()
        api._directory = self.game
        return api

    def shown(self) -> bool:
        return self.start().guide_state()["show"]

    def test_until_it_is_done(self) -> None:
        self.assertTrue(self.shown())
        app._write_setting("window", {"x": 1})
        self.assertTrue(self.shown(), "closed halfway, so it is still there next time")
        self.start().guide_done()
        self.assertFalse(self.shown())

    def test_not_for_people_who_were_here(self) -> None:
        for name in ("maestro-instances", "maestro-shared"):
            with self.subTest(name):
                (self.game / name).mkdir(parents=True)
                self.assertFalse(self.shown())
                (self.game / name).rmdir()
                app.settings_path().unlink()
        app._write_setting("tray", True)
        self.assertFalse(self.shown(), "settings")
        app.settings_path().unlink()
        accounts.add_or_update(self.game, Account("Fixture", "1" * 32, "dummy", "dummy"))
        self.assertFalse(self.shown(), "an account")

    def test_an_official_install_alone_is_still_new(self) -> None:
        (self.game / "versions" / "1.21.1").mkdir(parents=True)
        self.assertTrue(self.shown())

    def test_unreadable(self) -> None:
        with patch.object(accounts, "list_accounts", side_effect=OSError):
            self.assertFalse(self.shown())
        app._write_setting("guide", ["open"])
        self.assertFalse(self.shown())


if __name__ == "__main__":
    unittest.main(verbosity=2)
