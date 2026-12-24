"""Which mods are ready for a newer Minecraft, and the copy with those. Modrinth is a stand-in on this PC."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import instances, loaders, modmanager, transfer, upgrade  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402

OLD, NEW = "1.21.1", "1.21.4"


class Upgrade(unittest.TestCase):
    def setUp(self) -> None:
        self.game = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="maestro-upgrade-")))
        self.api = self.enterContext(FakeModrinth())
        self.enterContext(patch.object(loaders, "supports", return_value=True))
        modmanager._identified.clear()
        item = instances.create(self.game, "Mine", OLD, "fabric")
        self.source = Source(self.game, item.directory, "Mine", OLD, "fabric", False)
        self.folder = item.directory

    def put(self, path: str, data: bytes) -> None:
        target = self.folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def mod(self, name: str, new: bytes | None = None, *, kind: str = "release", off: bool = False, **options) -> None:
        """Installed for the old version, and with a build for the new one unless ``new`` is empty."""
        old = jar(name)
        self.api.add(name, name.upper(), old, game=[OLD])
        self.put(f"mods/{name}.jar" + (".disabled" if off else ""), old)
        if new != b"":
            self.api.add(name, name.upper(), new or jar(name, "2"), version="2", kind=kind, game=[NEW], **options)

    def rows(self) -> dict[str, str]:
        return {row.name: row.status for row in upgrade.check(self.source, NEW)}

    def make(self, **options) -> upgrade.Upgraded:
        return upgrade.make(self.source, upgrade.check(self.source, NEW), NEW, "Next", **options)

    def mods(self, made: upgrade.Upgraded) -> set[str]:
        return {path.name for path in (made.instance.directory / "mods").iterdir()}

    def test_the_four_answers(self) -> None:
        self.mod("lamp")
        self.mod("torch", kind="beta")
        self.mod("rope", b"")
        self.put("mods/own.jar", jar("own"))
        self.api.add("lamp", "LAMP", jar("lamp", "3"), version="3", kind="alpha", game=[NEW])  # newer, but not stable
        self.api.add("rope", "ROPE", jar("rope", "9"), version="9", game=[NEW], loaders=["forge"])
        before = sorted(path.name for path in self.folder.rglob("*"))
        self.assertEqual(self.rows(), {"Lamp": "ready", "Torch": "beta", "Rope": "missing", "Own": "unknown"})
        rows = upgrade.check(self.source, NEW)
        self.assertEqual([row.name for row in rows], ["Lamp", "Torch", "Rope", "Own"])
        self.assertEqual(rows[0].file.version_number, "2")
        self.assertEqual(sorted(path.name for path in self.folder.rglob("*")), before)

    def test_a_mod_in_use_is_not_forgotten(self) -> None:
        self.mod("lamp")
        self.mod("torch")
        real = modmanager._jar_facts

        def locked(path: Path, info: object) -> tuple:
            if path.name == "torch.jar":
                raise PermissionError(13, "in use")
            return real(path, info)

        with patch.object(modmanager, "_jar_facts", locked), self.assertRaisesRegex(instances.InstanceError, "using one of your mods"):
            self.rows()

    def test_a_copy_with_what_is_ready(self) -> None:
        self.mod("lamp", jar("lamp", "2", depends={"lib": "*"}), requires=["LIB"])
        self.api.add("lib", "LIB", jar("lib"), game=[NEW])
        self.mod("torch", kind="beta")
        self.mod("rope", b"")
        self.mod("quiet", off=True)
        self.put("resourcepacks/Pack.zip", b"zip")
        self.put("options.txt", b"key")
        self.put("saves/Home/level.dat", b"level")
        before = {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()}
        made = self.make()
        self.assertEqual(self.mods(made), {"lamp-2.jar", "lib-1.0.0.jar", "quiet-2.jar.disabled"})
        self.assertEqual((set(made.mods.installed), made.mods.needed, made.worlds), ({"Lamp", "Quiet"}, ("Lib",), 0))
        new = made.instance.directory
        self.assertEqual(((new / "resourcepacks/Pack.zip").read_bytes(), (new / "options.txt").read_bytes()), (b"zip", b"key"))
        self.assertFalse((new / "saves").exists())
        self.assertEqual((made.instance.version, made.instance.loader, made.instance.pinned), (NEW, "fabric", None))
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual([path.name for path in new.iterdir() if path.name.startswith(".")], [])

    def test_packs_that_are_folders_come_along(self) -> None:
        self.mod("lamp")
        self.put("resourcepacks/Open/pack.mcmeta", b"{}")
        self.put("resourcepacks/Open/assets/a.png", b"png")
        self.put("resourcepacks/.maestro-disabled/Hidden/pack.mcmeta", b"{}")
        self.put("shaderpacks/Glow/shaders/final.fsh", b"glow")
        self.put("shaderpacks/Zipped.zip", b"zip")
        elsewhere = self.game / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "pack.mcmeta").write_bytes(b"linked")
        upgrade.instances.installer._make_directory_link(self.folder / "resourcepacks" / "Linked", elsewhere)
        made = self.make()
        new = made.instance.directory
        found = {path.relative_to(new).as_posix() for group in ("resourcepacks", "shaderpacks") for path in (new / group).rglob("*") if path.is_file()}
        self.assertEqual(found, {"resourcepacks/Open/pack.mcmeta", "resourcepacks/Open/assets/a.png", "shaderpacks/Zipped.zip",
                                 "resourcepacks/.maestro-disabled/Hidden/pack.mcmeta", "shaderpacks/Glow/shaders/final.fsh"})
        self.assertEqual(made.links, ("Linked",))
        self.assertEqual((elsewhere / "pack.mcmeta").read_bytes(), b"linked")
        with patch.object(upgrade.worldfiles.shutil, "disk_usage", return_value=Mock(free=0)), self.assertRaisesRegex(InstanceError, "free space"):
            upgrade.make(self.source, upgrade.check(self.source, NEW), NEW, "Full")

    def test_betas_and_worlds_only_when_asked(self) -> None:
        self.mod("torch", kind="beta")
        self.put("saves/Home/level.dat", b"level")
        self.put("saves/Home/region/r.0.0.mca", b"land")
        self.put("options.txt", b"key")
        with self.assertRaisesRegex(InstanceError, "None of these mods is ready"):
            self.make()
        made = self.make(betas=True, with_worlds=True, settings=False)
        self.assertEqual((self.mods(made), made.worlds), ({"torch-2.jar"}, 1))
        self.assertEqual((made.instance.directory / "saves/Home/region/r.0.0.mca").read_bytes(), b"land")
        self.assertFalse((made.instance.directory / "options.txt").exists())

    def test_two_worlds_of_one_name_both_come(self) -> None:
        self.mod("lamp")
        one, two = self.game / "one" / "saves", self.game / "two" / "saves"
        for saves, text in ((one, b"1"), (two, b"2")):
            (saves / "Home").mkdir(parents=True)
            (saves / "Home" / "level.dat").write_bytes(text)
        with patch.object(upgrade.worldfiles, "roots", return_value={"shared": one, "own": two}):
            made = self.make(with_worlds=True)
        self.assertEqual(made.worlds, 2)
        self.assertEqual({path.parent.name: path.read_bytes() for path in made.instance.directory.glob("saves/*/level.dat")}, {"Home": b"1", "Home (2)": b"2"})

    def test_one_that_would_not_start_stays_out(self) -> None:
        self.mod("good")
        self.mod("lost", jar("lost", "2", depends={"gone": "*"}))
        self.mod("wrong", jar("wrong", "2", depends={"minecraft": "1.21.1"}))
        made = self.make()
        self.assertEqual(self.mods(made), {"good-2.jar"})
        self.assertEqual({mod.title for mod in made.mods.skipped}, {"Lost", "Wrong"})

    def test_an_exact_build_that_another_mod_asks_for(self) -> None:
        self.mod("axe")
        pinned = next(v for v in self.api.versions if v["id"] == "AXE-2")
        self.api.add("axe", "AXE", jar("axe", "3"), version="3", game=[NEW])
        self.mod("iris", jar("iris", "2", depends={"axe": "2"}),
                 dependencies=[{"project_id": "AXE", "dependency_type": "required", "version_id": pinned["id"]}])
        made = self.make()
        self.assertEqual(self.mods(made), {"axe-2.jar", "iris-2.jar"})
        self.assertEqual(made.mods.skipped, ())

    def test_more_mods_than_one_mod_may_pull_in(self) -> None:
        for number in range(90):
            self.mod(f"mod{number:03d}")
        self.assertEqual(len(self.mods(self.make())), 90)

    def test_failures_leave_no_instance(self) -> None:
        self.mod("lamp")
        self.api.broken.add("lamp-2.jar")
        with self.assertRaises(InstanceError):
            self.make()
        self.api.broken.clear()
        stop = threading.Event()
        with self.assertRaises(transfer.TransferCancelled):
            self.make(cancel=stop, on_progress=lambda progress: stop.set())
        rows = upgrade.check(self.source, NEW)
        self.put("mods/more.jar", jar("more"))
        with self.assertRaisesRegex(InstanceError, "changed"):
            upgrade.make(self.source, rows, NEW, "Next")
        self.assertEqual([item.name for item in instances.list_instances(self.game)], ["Mine"])
        self.assertEqual([p.name for p in self.folder.parent.iterdir() if p.name.startswith(".new-")], [])

    def test_refusals(self) -> None:
        with self.assertRaisesRegex(InstanceError, "no mods"):
            upgrade.check(self.source, NEW)
        self.mod("lamp")
        for version in (OLD, "1.20.1", "../x"):
            with self.assertRaises(InstanceError):
                upgrade.check(self.source, version)
        with patch.object(loaders, "supports", return_value=False), self.assertRaisesRegex(InstanceError, "Fabric has no version"):
            upgrade.check(self.source, NEW)
        with patch.object(loaders, "supports", side_effect=OSError("offline")), self.assertRaisesRegex(InstanceError, "Could not check"):
            upgrade.check(self.source, NEW)
        with patch.object(modmanager, "_lookup_versions", side_effect=upgrade.mods.ModUnavailable("off")), self.assertRaisesRegex(InstanceError, "reach Modrinth"):
            upgrade.check(self.source, NEW)


if __name__ == "__main__":
    unittest.main()
