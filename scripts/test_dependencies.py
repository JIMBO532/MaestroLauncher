"""Mods that need other mods, and which build an update picks, against a
local fake Modrinth. No internet.

    python scripts/test_dependencies.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import modmanager, mods  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402


def declared(folder: Path) -> dict[str, dict]:
    """mod id -> what its jar says it depends on, read the way Fabric does."""
    found = {}
    for path in folder.glob("*.jar"):
        with zipfile.ZipFile(path) as archive:
            data = json.loads(archive.read("fabric.mod.json"))
        found[data["id"]] = data["depends"]
    return found


def unmet(folder: Path) -> set[str]:
    """Mods Fabric Loader would refuse to start without."""
    present = declared(folder)
    built_in = {"minecraft", "java", "fabricloader"}
    return {need for needs in present.values() for need in needs} - set(present) - built_in


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="maestro-deps-")))
        self.folder = self.root / "mods"
        self.service = self.enterContext(FakeModrinth())


class MissingDependency(Base):
    def test_installing_a_mod_leaves_out_the_mod_it_requires(self) -> None:
        """KNOWN GAP, closed by M14: the game would refuse to start after this."""
        self.service.add("fabric-api", "FAPI", jar("fabric-api"))
        version = self.service.add("lamp", "LAMP", jar("lamp", depends={"fabric-api": "*", "minecraft": "1.21.1"}),
                                   requires=["FAPI"])
        mods.install_project("LAMP", "1.21.1", self.root, loader="fabric", project_type="mod")
        self.assertEqual(version["dependencies"][0]["project_id"], "FAPI", "Modrinth did say what it needs")
        self.assertEqual(set(declared(self.folder)), {"lamp"})
        self.assertEqual(unmet(self.folder), {"fabric-api"})


class UpdateChannels(Base):
    """Update all must not turn a stable mod into a beta."""

    def setUp(self) -> None:
        super().setUp()
        self.folder.mkdir()

    def put(self, content: bytes, name: str = "lamp.jar") -> None:
        (self.folder / name).write_bytes(content)

    def check(self, **options: object) -> modmanager.ModUpdate:
        return modmanager.check_updates(self.root, "1.21.1", **options)[0]

    def publish(self, *builds: tuple[str, str]) -> dict[str, bytes]:
        made = {}
        for version, kind in builds:
            made[version] = jar("lamp", version)
            self.service.add("lamp", "LAMP", made[version], version=version, kind=kind)
        return made

    def test_stable_stays_stable_when_a_newer_beta_exists(self) -> None:
        self.put(self.publish(("1.0", "release"), ("1.1", "release"), ("2.0-beta", "beta"))["1.0"])
        self.assertEqual(self.check().new_version_number, "1.1")
        summary = modmanager.update_all(self.root, "1.21.1")
        self.assertEqual(summary.updated, [("lamp.jar", "lamp-1.1.jar")])
        self.assertEqual(self.check().status, modmanager.UP_TO_DATE)

    def test_stable_with_only_betas_after_it_is_up_to_date(self) -> None:
        self.put(self.publish(("1.0", "release"), ("1.1", "alpha"), ("2.0", "beta"))["1.0"])
        self.assertEqual(self.check().status, modmanager.UP_TO_DATE)

    def test_opting_in_offers_the_beta(self) -> None:
        self.put(self.publish(("1.0", "release"), ("2.0", "beta"))["1.0"])
        self.assertEqual(self.check(allow_prerelease=True).new_version_number, "2.0")

    def test_a_beta_moves_to_newer_betas_and_releases_but_not_alphas(self) -> None:
        made = self.publish(("1.0", "beta"), ("1.1", "beta"), ("1.2", "alpha"))
        self.put(made["1.0"])
        self.assertEqual(self.check().new_version_number, "1.1")
        self.publish(("1.3", "release"),)
        self.assertEqual(self.check().new_version_number, "1.3")

    def test_an_alpha_moves_to_anything_newer(self) -> None:
        self.put(self.publish(("1.0", "alpha"), ("1.1", "alpha"))["1.0"])
        self.assertEqual(self.check().new_version_number, "1.1")

    def test_a_beta_never_goes_back_to_an_older_release(self) -> None:
        self.put(self.publish(("1.0", "release"), ("2.0", "beta"))["2.0"])
        self.assertEqual(self.check().status, modmanager.UP_TO_DATE)

    def test_a_build_for_another_minecraft_is_replaced_even_by_an_older_one(self) -> None:
        self.service.add("lamp", "LAMP", jar("lamp", "right"), version="right")
        wrong = jar("lamp", "wrong")
        self.service.add("lamp", "LAMP", wrong, version="wrong", game=["1.21.4"])
        self.put(wrong)
        self.assertEqual(self.check().new_version_number, "right")

    def test_a_server_that_ignores_channels_cannot_slip_a_beta_in(self) -> None:
        self.put(self.publish(("1.0", "release"), ("2.0", "beta"))["1.0"])
        matching = self.service._matching
        self.service._matching = lambda project, games, loaders, kinds=None: matching(project, games, loaders)
        self.assertEqual(self.check().status, modmanager.UP_TO_DATE)

    def test_a_mod_modrinth_does_not_know_is_untracked(self) -> None:
        self.put(jar("homemade"))
        self.assertEqual(self.check().status, modmanager.UNTRACKED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
