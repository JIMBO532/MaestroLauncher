"""The launcher's side of mods: installing with what they need, and what Play finds missing.

Run with python -B scripts/test_mods_gui.py. Modrinth is a local stand-in; no window, no login.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

# The GUI configures logging at import. Never open the user's launcher log.
logging.getLogger("maestro").addHandler(logging.NullHandler())
from core import disk, instances, preflight  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402
from gui_web import app  # noqa: E402

VERSION = "1.21.1"


class ModsCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-mods-gui-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        self.service = self.enterContext(FakeModrinth())
        self.game = self.root / "game"
        self.item = instances.create(self.game, "Quiet Valley", VERSION, "fabric")
        self.folder, self.variant = self.item.directory / "mods", self.item.variant
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}

    def pushed(self, event: str) -> list:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[1] == event]

    def names(self) -> set[str]:
        return {path.name for path in self.folder.iterdir()} if self.folder.exists() else set()


class Installing(ModsCase):
    def setUp(self) -> None:
        super().setUp()
        self.service.add("fabric-api", "API", jar("fabric-api"))
        self.service.add("lamp", "LAMP", jar("lamp", depends={"fabric-api": "*"}), requires=["API"])

    def install(self, *accepted: str) -> None:
        self.api._push.reset_mock()
        self.assertTrue(self.api.install_content("lamp", "mod", VERSION, self.variant, list(accepted))["ok"])
        self.assertFalse(self.api._busy)

    def test_asks_first_then_installs_all_of_it(self) -> None:
        self.install()
        self.assertEqual(self.pushed("onInstallNeeds"), [{"project": "lamp", "accept": ["API"], "needs": ["Fabric Api"], "enable": []}])
        self.assertEqual((self.names(), self.pushed("onInstallComplete")), (set(), []))
        self.install("API")
        self.assertEqual(self.names(), {"lamp-1.0.0.jar", "fabric-api-1.0.0.jar"})
        self.assertEqual(len(self.pushed("onInstallComplete")), 1)
        self.assertIn("with 1 mod it needs", self.pushed("onResult")[0])

    def test_nothing_unmentioned_is_installed(self) -> None:
        self.install("SOMETHING-ELSE")
        self.assertEqual((self.names(), len(self.pushed("onInstallNeeds"))), (set(), 1))

    def test_a_mod_that_needs_nothing_is_not_asked_about(self) -> None:
        self.api.install_content("fabric-api", "mod", VERSION, self.variant)
        self.assertEqual((self.names(), self.pushed("onInstallNeeds")), ({"fabric-api-1.0.0.jar"}, []))

    def test_a_failed_download_leaves_nothing_and_says_so(self) -> None:
        self.service.broken = {"lamp-1.0.0.jar"}
        self.install("API")
        self.assertEqual((self.names(), len(self.pushed("onInstallError")), len(self.pushed("onError"))), (set(), 1, 1))

    def test_nonsense_from_the_page(self) -> None:
        self.assertTrue(self.api.install_content("lamp", "mod", VERSION, self.variant, "API")["ok"])
        self.assertEqual(self.names(), set())


class MissingBeforePlay(ModsCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder.mkdir(exist_ok=True)
        (self.folder / "lamp.jar").write_bytes(jar("lamp", depends={"fabric-api": "*"}))

    def check(self) -> list[preflight.PreflightCheck]:
        result = preflight.run_preflight(self.game, VERSION, "fabric", 2048, self.item.directory)
        return [entry for entry in result.checks if entry.id == "missing_mods"]

    def fix(self) -> None:
        self.api._push.reset_mock()
        self.assertTrue(self.api.install_missing_mods(VERSION, self.variant, {"host": "a", "port": 1})["ok"])
        self.assertFalse(self.api._busy)

    def test_the_check_names_them_and_only_warns(self) -> None:
        entry, = self.check()
        self.assertEqual((entry.status, entry.fix, entry.title), (preflight.WARN, "install_missing", "Missing mod"))
        self.assertIn("fabric-api (needed by Lamp)", entry.detail)
        (self.folder / "lamp.jar").rename(self.folder / "lamp.jar.disabled")
        self.assertEqual(self.check(), [])

    def test_a_long_list_stays_readable(self) -> None:
        for number in range(20):
            (self.folder / f"m{number}.jar").write_bytes(jar(f"m{number}", depends={"fabric-api": "*", f"gone{number}": "*"}))
        entry, = self.check()
        self.assertIn("and 18 more", entry.detail)
        self.assertIn("and 15 more", entry.detail)
        self.assertLess(len(entry.detail), 500)

    def test_install_missing_then_plays(self) -> None:
        self.service.add("fabric-api", "API", jar("fabric-api"))
        self.fix()
        self.assertEqual(self.names(), {"lamp.jar", "fabric-api-1.0.0.jar"})
        self.assertEqual(self.pushed("onFixed"), [{"version": VERSION, "variant": self.variant, "join": {"host": "a", "port": 1}}])
        self.assertEqual(self.check(), [])

    def test_what_modrinth_lacks_is_said_and_play_waits(self) -> None:
        self.fix()
        self.assertEqual(self.pushed("onFixed"), [])
        self.assertIn("Modrinth has no fabric-api for Minecraft 1.21.1. Get it from the page of Lamp", self.pushed("onNotice")[0])

    def test_refused_while_that_game_runs(self) -> None:
        self.service.add("fabric-api", "API", jar("fabric-api"))
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.item.directory
        self.fix()
        self.assertEqual((self.names(), self.pushed("onFixed")), ({"lamp.jar"}, []))
        self.assertIn("Close Minecraft first", self.pushed("onError")[0])


class Browsing(ModsCase):
    def setUp(self) -> None:
        super().setUp()
        for number in range(45):
            self.service.add(f"lamp-{number}", f"L{number}", jar(f"lamp-{number}"))

    def search(self, *args) -> dict:
        self.api._push.reset_mock()
        self.assertTrue(self.api.search_content(*args)["ok"])
        self.assertFalse(self.api._busy)
        return self.pushed("onResults")[0] if self.pushed("onResults") else {}

    def test_pages_until_the_end(self) -> None:
        seen = []
        for offset, count in ((0, 20), (20, 20), (40, 5)):
            page = self.search("lamp", "mod", VERSION, "downloads", "utility", offset)
            self.assertEqual((page["offset"], page["total"], len(page["results"])), (offset, 45, count))
            seen += [hit["slug"] for hit in page["results"]]
        self.assertEqual(len(set(seen)), 45)
        sent = self.service.searches[-1]
        self.assertEqual((sent["index"], sent["offset"]), ("downloads", "40"))
        self.assertIn("categories:utility", sent["facets"])
        self.assertIn("categories:fabric", sent["facets"])

    def test_what_the_page_sends_is_checked(self) -> None:
        self.search("lamp", "mod", VERSION, "sideways", 'x"],["versions:1.0', "20")
        sent = self.service.searches[-1]
        self.assertEqual((sent["index"], sent["offset"]), ("relevance", "0"))
        self.assertNotIn("1.0", sent["facets"])
        self.search("lamp", "plugin", VERSION)
        self.assertEqual((len(self.service.searches), len(self.pushed("onError"))), (1, 2))

    def test_no_words_shows_the_most_used(self) -> None:
        self.assertEqual(self.search("  ", "shader", VERSION)["total"], 45)
        self.assertEqual(self.service.searches[-1]["index"], "downloads")

    def details(self, project: str, version: str = VERSION) -> dict:
        self.api._push.reset_mock()
        self.assertTrue(self.api.content_details(project, version)["ok"])
        return (self.pushed("onLoaded") or self.pushed("onError"))[0]

    def test_one_project(self) -> None:
        self.service.add("fabric-api", "API", jar("fabric-api"))
        self.service.add("menu", "MENU", jar("menu"))
        self.service.add("torch", "TORCH", jar("torch"), version="2.5", dependencies=[
            {"project_id": "API", "version_id": None, "dependency_type": "required"},
            {"project_id": "MENU", "version_id": None, "dependency_type": "optional"}])
        self.service.projects["TORCH"].update(
            body="# Hi <script>hidden</script>\n[x](javascript:hidden)", source_url="javascript:hidden",
            wiki_url="https://example.org/wiki", client_side="required", server_side="unsupported", license={"id": "MIT"})
        self.api._busy = True  # Reading goes on while something installs.
        page = self.details("torch")
        self.assertEqual((page["needs"], page["optional"], page["version"]["number"]), (["Fabric Api"], ["Menu"], "2.5"))
        self.assertEqual([entry["label"] for entry in page["links"]], ["Modrinth page", "Wiki"])
        self.assertEqual((page["side"], page["license"]), ("Works on any server", "MIT"))
        self.assertNotIn("hidden", str(page["body"]))
        self.assertIsNone(self.details("torch", "1.20.1")["version"])
        self.service.add("early", "EARLY", jar("early"), kind="beta")
        page = self.details("early")
        self.assertEqual((page["version"], page["onlyBetas"]), (None, True))

    def test_no_such_project(self) -> None:
        self.assertIn("no such project", self.details("gone")["error"])
        for name in ("../../user", "a/b", "", None, "a" * 99, "a?b"):
            self.assertFalse(self.api.content_details(name, VERSION)["ok"], name)

    def test_links_open_only_ordinary_addresses(self) -> None:
        with patch("webbrowser.open") as opened:
            for bad in ("javascript:x", "file:///C:/x.txt", "ms-settings:", "https://", None, "https://user:pass@example.org",
                        "https://example.org\\@other", "https://a b", "C:/x.txt", "https://a:b/"):
                self.assertFalse(self.api.open_link(bad)["ok"], bad)
            opened.assert_not_called()
            self.assertTrue(self.api.open_link("https://example.org/a?b=c#d")["ok"])
            opened.assert_called_once_with("https://example.org/a?b=c#d")


class UndoButton(ModsCase):
    def test_update_undo_and_refusals(self) -> None:
        self.enterContext(patch.object(disk, "recycle", side_effect=lambda p: shutil.rmtree(p) or True))
        self.assertIn("no mod update to undo", self.api.mods_undo_update(VERSION, self.variant)["error"])
        for version in ("1.0", "2.0"):
            self.service.add("lamp", "LAMP", jar("lamp", version), version=version)
        self.folder.mkdir(exist_ok=True)
        (self.folder / "lamp-1.0.jar").write_bytes(jar("lamp", "1.0"))
        self.assertTrue(self.api.mods_update_all(VERSION, self.variant)["ok"])
        self.api.mods_list(VERSION, self.variant)
        self.assertEqual((self.names(), self.pushed("onList")[-1]["undo"]), ({"lamp-2.0.jar"}, 1))
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.item.directory
        self.assertIn("Close Minecraft first", self.api.mods_undo_update(VERSION, self.variant)["error"])
        self.api._game = None
        self.api._busy = True
        self.assertFalse(self.api.mods_undo_update(VERSION, self.variant)["ok"])
        self.api._busy = False
        self.assertEqual(self.names(), {"lamp-2.0.jar"})
        self.assertIn("Put back 1 mod: lamp-1.0.jar", self.api.mods_undo_update(VERSION, self.variant)["text"])
        self.assertEqual(self.names(), {"lamp-1.0.jar"})
        self.assertFalse(self.api._busy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
