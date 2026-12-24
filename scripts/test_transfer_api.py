"""The bridge between the pages and settings copies, upgraded copies and other launchers. No network, no window."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import badmod, disk, installer, instances, launch, loaders, modmanager  # noqa: E402
from gui_web.language import Language  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402

OLD, NEW = "1.21.1", "1.21.4"


class Bridge(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="maestro-bridge-", ignore_cleanup_errors=True)))
        self.enterContext(patch.dict(os.environ, {"APPDATA": str(self.root)}))
        import gui_web.app as web

        self.web, self.game = web, self.root / "game"
        self.api = web.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, target, *args: (target(*args), {"ok": True})[1]
        self.item = instances.create(self.game, "Mine", OLD, "fabric")
        self.at = (self.item.version, self.item.variant)
        (self.item.directory / "options.txt").write_text("key")

    def pushed(self, event: str) -> dict:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[1] == event][-1]

    def runs(self, folder: Path) -> None:
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = folder

    def chosen(self, *items: str) -> dict:
        return {"version": OLD, "variant": self.item.variant, "items": list(items)}

    def test_a_list_of_the_folder_before_never_arrives(self) -> None:
        """Its buttons would delete what has the same name in the folder that is open now."""
        jobs = []
        self.api._spawn = lambda name, target, *args: (jobs.append(lambda: target(*args)), {"ok": True})[1]
        asks = (lambda: self.api.worlds_list(*self.at), self.api.screenshots_list, self.api.storage_scan, lambda: self.api.mods_list(*self.at))
        events = ["worlds.onList", "screenshots.onList", "storage.onReport", "modManager.onList"]
        lists = lambda: [f"{call.args[0]}.{call.args[1]}" for call in self.api._push.call_args_list if call.args[1] in ("onList", "onReport")]  # noqa: E731
        for ask in asks:
            ask()
        for job in jobs:
            job()
        self.assertEqual(lists(), events)
        jobs.clear()
        self.api._push.reset_mock()
        for ask in asks:
            ask()
        self.assertTrue(self.api.set_game_folder(str(self.root / "other"))["changed"])
        for job in jobs:
            job()
        self.assertEqual(lists(), [])

    def test_settings(self) -> None:
        self.assertEqual(self.api.settings_look(*self.at, NEW), {"ok": True, "items": ["options"], "fits": "older"})
        self.api.instance_action("create", NEW, "", "Second", "fabric", self.chosen("options"))
        done = self.pushed("onComplete")
        self.assertTrue(done["ok"], done)
        second = next(item for item in instances.list_instances(self.game) if item.name == "Second")
        self.assertEqual((second.directory / "options.txt").read_text(), "key")
        to = (second.version, second.variant)
        (second.directory / "options.txt").write_text("other")
        self.assertFalse(self.api.get_instance_info(*to)["settingsUndo"])
        self.assertTrue(self.api.settings_copy(*to, self.chosen("options"))["ok"])
        self.assertTrue(self.api.get_instance_info(*to)["settingsUndo"])
        with patch.object(disk, "recycle", return_value=True):
            self.assertTrue(self.api.settings_undo(*to)["ok"])
        self.assertEqual((second.directory / "options.txt").read_text(), "other")
        for folder in (self.item.directory, second.directory):  # Either end being played is enough.
            self.runs(folder)
            self.assertIn("Close Minecraft", self.api.settings_copy(*to, self.chosen("options"))["error"])
        self.api._game = None
        for wrong in (None, {}, {"items": "options"}, {**self.chosen("options"), "variant": "instance:nope"}, self.chosen("../x")):
            self.assertFalse(self.api.settings_copy(*to, wrong)["ok"])
        self.assertEqual((second.directory / "options.txt").read_text(), "other")
        self.assertFalse(self.api._busy)

    def test_a_new_instance_whose_settings_fail_is_not_made(self) -> None:
        self.runs(self.item.directory)
        self.api.instance_action("create", NEW, "", "Second", "fabric", self.chosen("options"))
        self.assertIn("Close Minecraft", self.pushed("onComplete")["error"])
        self.assertEqual(len(instances.list_instances(self.game)), 1)

    def test_a_launcher_opened_again_knows_the_game_is_still_open(self) -> None:
        self.api._restoring = False
        self.api._signed_in = lambda: True
        note = self.web.data_dir() / "running-game.json"
        for shared in (False, True):
            folder = installer.variant_instance(OLD, "vanilla", self.game) if shared else self.item.directory
            folder.mkdir(parents=True, exist_ok=True)
            game = launch._spawn([sys.executable, "-c", "import time; time.sleep(60)"], folder, self.root / "game.log", token="s3cret")
            try:
                launch.remember_game(note, game, folder)
                self.assertNotIn(sys.executable, note.read_text("utf-8"), "never the command: it holds the login")
                again = self.web.Api()
                again._directory, again._push = self.game, Mock()
                self.assertTrue(again._game_running())
                self.assertEqual((again._instance_running(self.item.directory), again._shared_data_running(self.game)), (not shared, shared))
                if not shared:
                    self.assertTrue(again.get_instance_info(*self.at)["running"])
                    self.assertIn("Close Minecraft", again.settings_copy(NEW, "vanilla", self.chosen("options"))["error"])
                again._account, again._signed_in, again._restoring = Mock(), lambda: True, False
                self.assertIn("still open from before", again.play(*self.at, 2048)["error"])
            finally:
                game.terminate()
            self.assertFalse(again._game_running())
            self.assertFalse(again._instance_running(folder))
            self.assertFalse(self.web.Api()._game_running())
        # Another program has that number now.
        note.write_text(json.dumps({"pid": os.getpid(), "started": 1, "instance": str(self.game)}))
        self.assertFalse(self.web.Api()._game_running())
        for damaged in ("", "[]", "{}", '{"pid": "x", "started": null, "instance": 5}', '{"pid": -1, "started": 1, "instance": "x"}'):
            note.write_text(damaged)
            self.assertFalse(self.web.Api()._game_running(), damaged)

    def test_an_upgraded_copy(self) -> None:
        api = self.enterContext(FakeModrinth())
        self.enterContext(patch.object(loaders, "supports", return_value=True))
        modmanager._identified.clear()
        old = jar("lamp")
        api.add("lamp", "LAMP", old, game=[OLD])
        api.add("lamp", "LAMP", jar("lamp", "2"), version="2", game=[NEW])
        (self.item.directory / "mods").mkdir(exist_ok=True)
        (self.item.directory / "mods" / "lamp.jar").write_bytes(old)
        self.assertFalse(self.api.upgrade_make(1, "Next", False, True, False)["ok"], "nothing was checked")
        number = self.api.upgrade_check(*self.at, NEW)["id"]
        checked = self.pushed("onChecked")
        self.assertEqual((checked["id"], checked["mods"]),
                         (number, [{"name": "Lamp", "status": "ready", "enabled": True, "alpha": False, "now": "1.0.0", "then": "2"}]))
        self.runs(self.item.directory)
        self.api.upgrade_make(number, "Next", False, True, False)
        self.assertIn("Close Minecraft", self.pushed("onComplete")["error"])
        self.api._game = None
        with patch.object(badmod, "active", return_value=True):
            self.api.upgrade_make(number, "Next", False, True, False)
        self.assertFalse(self.pushed("onComplete")["ok"])
        self.api.upgrade_make(number, "Next", False, True, False)
        done = self.pushed("onComplete")
        self.assertEqual((done["ok"], done["name"], done["installed"], done["entry"]["version"]), (True, "Next", 1, NEW))
        self.api._push.side_effect = lambda channel, event, payload: self.api.transfer_cancel()
        self.api.upgrade_make(number, "Again", False, True, False)
        self.api._push.side_effect = None
        self.assertTrue(self.pushed("onComplete")["cancelled"])
        self.assertEqual({item.name for item in instances.list_instances(self.game)}, {"Mine", "Next"})
        self.assertFalse(self.api._busy)
        json.dumps([call.args[2] for call in self.api._push.call_args_list])

    def test_other_launchers(self) -> None:
        for name in ("One", "Two"):
            folder = self.root / "PrismLauncher" / "instances" / name
            (folder / "minecraft" / "config").mkdir(parents=True)
            (folder / "minecraft" / "config" / "a.json").write_text(name)
            (folder / "instance.cfg").write_text(f"[General]\nConfigVersion=1.3\nname={name}\n")
            (folder / "mmc-pack.json").write_text(json.dumps({"components": [{"uid": "net.minecraft", "version": OLD}]}))
        (self.root / "home").mkdir()
        with patch.object(Path, "home", return_value=self.root / "home"):
            self.assertTrue(self.api.launchers_find()["ok"])
        found = self.pushed("onFound")
        self.assertEqual([item["name"] for item in found["instances"]], ["One", "Two"])
        self.assertNotIn(str(self.root).replace("\\", "\\\\"), json.dumps(found), "no paths reach the page")
        for wrong in ([], [2], [-1], ["0"], [True], None):
            self.assertFalse(self.api.launchers_import(found["id"], wrong)["ok"])
        self.assertFalse(self.api.launchers_import(found["id"] - 1, [0])["ok"])
        self.assertTrue(self.api.launchers_import(found["id"], [1, 1])["ok"])
        done = self.pushed("onComplete")
        self.assertEqual(([item["name"] for item in done["imported"]], done["failed"], done["cancelled"]), (["Two"], [], False))
        with patch("core.otherlaunchers._in_use", side_effect=[True, False]):
            self.api.launchers_import(found["id"], [0, 1])
        done = self.pushed("onComplete")
        self.assertEqual((done["ok"], done["failed"][0]["name"], done["imported"][0]["name"]), (True, "One", "Two 2"))

        greek = Language(ROOT / "gui_web" / "web" / "i18n")
        greek.use("el")
        said = greek.payload({"instances": [{"name": "Ready", "problem": "It uses a mod loader MaestroLauncher can't install."}]})["instances"][0]
        self.assertEqual((said["name"], "loader που" in said["problem"]), ("Ready", True))

        self.assertFalse(self.api.launchers_pick()["ok"])
        self.api._window = window = MagicMock()
        window.create_file_dialog.return_value = None
        self.assertTrue(self.api.launchers_pick()["cancelled"])
        window.create_file_dialog.return_value = [str(self.root / "PrismLauncher" / "instances" / "One")]
        self.assertTrue(self.api.launchers_pick()["ok"])
        self.assertEqual([item["name"] for item in self.pushed("onFound")["instances"]], ["One"])
        self.assertFalse(self.api._busy)


if __name__ == "__main__":
    unittest.main()
