"""Mods that need other mods, against a local fake Modrinth. No internet.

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

from core import mods  # noqa: E402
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
