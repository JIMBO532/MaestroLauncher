"""Snapshots: hidden until asked for, badged, and a warning about worlds that is said once.

Run with python -B scripts/test_snapshots.py. No network and no game.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import installer, instances, preflight  # noqa: E402
from gui_web import app  # noqa: E402

MANIFEST = [{"id": name, "type": kind} for name, kind in (
    ("26.4.1-rc-4", "snapshot"), ("26.4", "release"), ("26.4-pre-3", "snapshot"), ("26.4-snapshot-10", "snapshot"), ("1.21.1", "release"),
    ("24w14a", "snapshot"), ("24w14potato", "snapshot"), ("1.21.1-pre1", "snapshot"), ("1.14 Pre-Release 5", "snapshot"),
    ("3D Shareware v1.34", "snapshot"), ("b1.7.3", "old_beta"), ("a1.0.4", "old_alpha"))]
SNAPSHOTS = ["26.4.1-rc-4", "26.4-pre-3", "26.4-snapshot-10", "24w14a", "24w14potato", "1.21.1-pre1"]


class Snapshots(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-snapshots-")
        self.addCleanup(temp.cleanup)
        self.game = Path(temp.name) / "game"
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.enterContext(patch.object(installer.mll.utils, "get_version_list", return_value=MANIFEST))
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()

    def test_names(self) -> None:
        for name in SNAPSHOTS:
            self.assertTrue(installer.is_snapshot(name), name)
            instances.checked_version(name)
        for name in ("1.21.1", "26.4", "1.8.9", "b1.7.3", "1.21.1-optimized", "fabric-loader-0.19.5-1.21.1", ""):
            self.assertFalse(installer.is_snapshot(name), name)

    def test_only_when_asked_for(self) -> None:
        shown, _ = app._ordered_versions(self.game)
        self.assertEqual([row["version"] for row in shown], ["26.4", "1.21.1"])
        shown, _ = app._ordered_versions(self.game, True)
        self.assertEqual([row["version"] for row in shown], [item["id"] for item in MANIFEST[:8]], "in the order they came out")
        self.assertEqual([row["version"] for row in shown if row["snapshot"]], SNAPSHOTS)
        with patch.object(installer.mll.utils, "get_version_list", side_effect=OSError("offline")), self.assertRaises(installer.InstallError):
            app._ordered_versions(self.game, True)

    def test_an_installed_one_stays_listed_and_badged(self) -> None:
        with patch.object(app, "_classify_installed", return_value={"24w14a": {"vanilla": True}}):
            shown, _ = app._ordered_versions(self.game)
        self.assertEqual((shown[0]["version"], shown[0]["snapshot"], shown[0]["vanillaInstalled"]), ("24w14a", True, True))

    def test_the_setting(self) -> None:
        self.assertIs(self.api.options_get()["options"]["snapshots"], False)
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}
        self.api._run_migration = lambda *_args: False
        for on, count in ((False, 2), (True, 8)):
            self.api.options_set("snapshots", on)
            self.api.list_versions()
            loaded = [call.args[2] for call in self.api._push.call_args_list if call.args[1] == "onLoaded"][-1]
            self.assertEqual(len(loaded["versions"]), count)

    def test_the_warning(self) -> None:
        saves = self.game / "saves"
        self.assertIsNone(self.api._snapshot_warning("24w14a", [saves]), "no worlds yet")
        (saves / "Home").mkdir(parents=True)
        self.assertIsNone(self.api._snapshot_warning("24w14a", [saves]), "an empty folder is no world")
        (saves / "Home" / "level.dat").write_bytes(b"x")
        self.assertIsNone(self.api._snapshot_warning("1.21.1", [saves]))
        warning = self.api._snapshot_warning("24w14a", [saves])
        self.assertIn("Back up", warning.detail)
        good = preflight.PreflightResult(checks=[preflight.PreflightCheck("java", preflight.OK, "Java", "")])

        def passes(accept: bool) -> bool:
            with patch.object(preflight, "run_preflight", return_value=preflight.PreflightResult(checks=list(good.checks))):
                return self.api._preflight_passes({}, self.game, "24w14a", "vanilla", 2048, self.game, accept, None, warning)

        self.assertFalse(passes(False))
        shown = self.api._push.call_args.args[2]
        self.assertEqual((shown["checks"][0]["id"], shown["blocked"]), ("snapshot", False))
        self.assertTrue(passes(True), "Launch anyway")
        self.api._remember_snapshot("24w14a")
        self.assertIsNone(self.api._snapshot_warning("24w14a", [saves]), "said once")
        self.assertIsNotNone(self.api._snapshot_warning("26.4-pre-3", [saves]), "for each one")
        app._write_setting("snapshotsKnown", "24w14a")
        self.assertIsNotNone(self.api._snapshot_warning("24w14a", [saves]), "damaged settings only ask again")


if __name__ == "__main__":
    unittest.main(verbosity=2)
