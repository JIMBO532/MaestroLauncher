"""Mod bundles, with a Modrinth that never leaves this PC."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import bundles, dependencies, disk, mods  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402
from test_loaders import jar as archive  # noqa: E402

VERSION = "1.21.1"


class Bundles(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="maestro-bundles-")))
        self.folder = self.root / "mods"
        self.api = self.enterContext(FakeModrinth())

    def add(self, name: str, data: bytes = b"", **options) -> dict:
        project = name.upper()
        self.api.collection.append(project)
        return self.api.add(name, project, data or jar(name), **options)

    def install(self, *chosen: str, **options) -> bundles.BundleReport:
        return bundles.install_bundle(bundles.FPS, chosen, VERSION, self.root, **options)

    def put(self, name: str, data: bytes) -> None:
        self.folder.mkdir(exist_ok=True)
        (self.folder / name).write_bytes(data)

    def files(self) -> dict[str, bytes]:
        self.assertEqual(list(self.root.glob(".candidate-*")), [])
        return {p.name: p.read_bytes() for p in self.folder.iterdir()}

    def test_lists_and_live_collection(self) -> None:
        self.add("two")
        self.add("sodium")
        self.add("one")
        self.api.collection.extend(["ONE", "GONE"])
        self.assertEqual(bundles.BUNDLES, ("fps", "pretty", "qol"))
        self.assertEqual([m.project_id for m in bundles.contents("fps")], ["SODIUM", "TWO", "ONE"])
        self.api.collection = ["ONE"]
        self.assertEqual([m.slug for m in bundles.contents("fps")], ["sodium", "one"])
        for bundle, ids in (
            ("pretty", "YL57xq9U yBW8D80W WhbRG4iK zV5r3pPn 4q8UOK1d MPCX6s5C qyVF9oeo"),
            ("qol", "EsAfCjCV nvQzSEkH aC3cM3Vq aXf2OSFU 2M01OLQq xv94TkTM Wb5oqrBJ x02cBj9Y"),
        ):
            for slug, project in reversed(bundles._LISTS[bundle]):
                self.api.add(slug, project, jar(slug))
            items = bundles.contents(bundle)
            self.assertEqual([m.project_id for m in items], ids.split())
            self.assertEqual(items[0].description, "About " + items[0].slug)
        self.assertEqual(self.api.requests.count("GET /projects"), 4)
        self.assertEqual(self.api.requests.count(f"GET /collection/{mods.OPTIMIZATION_COLLECTION}"), 2)
        for chosen in ((), ("TWO",), ("one",), ("ONE", "X")):
            with self.assertRaises(mods.ModError):
                self.install(*chosen)
        with self.assertRaises(mods.ModError):
            bundles.contents("other")
        self.assertFalse(self.folder.exists())

    def test_release_then_beta_then_alpha_and_no_build(self) -> None:
        self.add("lamp")
        self.add("lamp", jar("lamp", "2"), version="2", kind="beta")
        self.add("beta", kind="beta")
        self.add("beta", jar("beta", "3"), version="3", kind="alpha")
        self.add("alpha", kind="alpha")
        self.add("gone", game=["1.20.1"])
        result = self.install("GONE", "LAMP", "BETA", "ALPHA")
        self.assertEqual(result.installed, ("Lamp", "Beta", "Alpha"))
        self.assertEqual(result.skipped[0].reason, "No version for Minecraft 1.21.1 with Fabric yet.")
        self.assertEqual(set(self.files()), {"lamp-1.0.0.jar", "beta-1.0.0.jar", "alpha-1.0.0.jar"})

    def test_all_loaders_including_requirements(self) -> None:
        for loader in ("fabric", "quilt", "forge", "neoforge"):
            def make(name: str) -> bytes:
                if loader == "fabric":
                    return jar(name)
                if loader == "quilt":
                    return archive({"quilt.mod.json": {"quilt_loader": {"id": name, "version": "1"}}})
                path = "META-INF/" + ("neoforge." if loader == "neoforge" else "") + "mods.toml"
                return archive({path: f'[[mods]]\nmodId="{name}"\nversion="1"'})

            with self.subTest(loader=loader):
                self.root = self.folder.parent / loader
                self.folder = self.root / "mods"
                self.add(loader, make("lamp"), loaders=[loader], requires=["LIB" + loader.upper()])
                self.add("lib" + loader, make("lib"), loaders=[loader], kind="beta")
                report = self.install(loader.upper(), loader=loader)
                self.assertEqual((report.installed, report.needed), ((loader.title(),), (("lib" + loader).title(),)))
                self.assertEqual(len(self.files()), 2)
                self.assertFalse(dependencies.missing_mods(self.root, loader))

    def test_pins_shared_and_jar_only_requirements(self) -> None:
        old = self.add("sodium")
        self.add("sodium", jar("sodium", "2"), version="2")
        self.add("iris", jar("iris", depends={"sodium": "*", "cloth-config2": "*"}), dependencies=[
            {"project_id": "SODIUM", "dependency_type": "required", "version_id": old["id"]}])
        self.add("torch", requires=["SODIUM"])
        self.add("cloth-config", jar("cloth-config2"))
        report = self.install("IRIS", "TORCH")
        self.assertEqual(report.installed, ("Iris", "Torch"))
        self.assertEqual(report.needed, ("Sodium", "Cloth Config"))
        self.assertEqual(self.api.requests.count("GET /files/sodium-1.0.0.jar"), 1)
        self.assertNotIn("sodium-2.jar", self.files())
        self.assertFalse(dependencies.missing_mods(self.root))

    def test_dependencies_of_rejected_mods_do_not_leak(self) -> None:
        self.add("good")
        self.add("lib")
        self.add("wrong", jar("wrong", depends={"minecraft": "=1.19"}))
        self.add("bad", requires=["LIB", "WRONG"])
        self.add("lost", requires=["GONE"])
        self.add("chain", requires=["LOST"])
        self.add("missing", jar("missing", depends={"unlisted": "*"}))
        self.add("direct", jar("direct", depends={"minecraft": "1.20.1"}))
        report = self.install("BAD", "CHAIN", "MISSING", "DIRECT", "GOOD")
        self.assertEqual(report.installed, ("Good",))
        self.assertFalse(report.needed)
        self.assertEqual([m.title for m in report.skipped], ["Bad", "Chain", "Missing", "Direct"])
        self.assertEqual(set(self.files()), {"good-1.0.0.jar"})

    def test_a_wrapper_around_packed_mods(self) -> None:
        """Kotlin for Forge names itself only in the jars inside it."""
        inner = archive({"META-INF/neoforge.mods.toml": '[[mods]]\nmodId="kotlinforforge"\nversion="5"'})
        self.add("lamp", archive({"META-INF/neoforge.mods.toml": '[[mods]]\nmodId="lamp"\nversion="1"\n[[dependencies.lamp]]\n'
                                  'modId="kotlinforforge"\ntype="required"\nversionRange="[5,)"'}), loaders=["neoforge"], requires=["KFF"])
        self.api.add("kff", "KFF", archive({"META-INF/jarjar/metadata.json": {"jars": [{"path": "META-INF/jarjar/inner.jar"}]},
                                            "META-INF/jarjar/inner.jar": inner}), loaders=["neoforge"])
        self.add("odd", archive({"readme.txt": "nothing"}), loaders=["neoforge"])
        report = self.install("LAMP", "ODD", loader="neoforge")
        self.assertEqual((report.installed, report.needed), (("Lamp",), ("Kff",)))
        self.assertEqual([item.title for item in report.skipped], ["Odd"])
        self.assertFalse(dependencies.missing_mods(self.root, "neoforge"))

    def test_a_pinned_dependency_there_in_another_version_that_fits(self) -> None:
        old = self.add("sodium", jar("sodium", "0.8.14"), version="0.8.14")
        self.add("sodium", jar("sodium", "0.8.15"), version="0.8.15")
        self.add("iris", jar("iris", depends={"sodium": ["0.8.x"]}), dependencies=[
            {"project_id": "SODIUM", "dependency_type": "required", "version_id": old["id"]}])
        report = self.install("SODIUM", "IRIS")
        self.assertEqual((report.installed, report.skipped), (("Sodium", "Iris"), ()))
        self.assertEqual(set(self.files()), {"sodium-0.8.15.jar", "iris-1.0.0.jar"})

    def test_pinned_dependency_cannot_replace_the_players_build(self) -> None:
        old = self.add("sodium")
        self.add("sodium", jar("sodium", "2"), version="2")
        self.add("iris", jar("iris", depends={"sodium": "1.x"}), dependencies=[
            {"project_id": "SODIUM", "dependency_type": "required", "version_id": old["id"]}])
        for suffix in (".disabled", ""):
            path = "mine.jar" + suffix
            self.put(path, self.api.files["sodium-2.jar"])
            before = self.files()
            result = self.install("IRIS")
            self.assertEqual([item.reason for item in result.skipped], ["Iris needs another version of Sodium."])
            self.assertEqual(self.files(), before)
            (self.folder / path).unlink()

    def test_chosen_dependency_is_reported_once_and_unrelated_missing_mods_are_left_alone(self) -> None:
        self.put("custom.jar", jar("custom", depends={"missing": "*"}))
        self.add("lamp", requires=["LIB"])
        self.add("lib", requires=["LAMP"])
        report = self.install("LAMP", "LIB", "LIB")
        self.assertEqual(report, bundles.BundleReport(("Lamp", "Lib"), (), (), (), ()))
        self.assertEqual(self.api.requests.count("GET /files/lib-1.0.0.jar"), 1)
        self.assertEqual([m.mod_id for m in dependencies.missing_mods(self.root)], ["missing"])

    def test_both_directions_of_conflicts_and_order(self) -> None:
        self.add("vulkanmod")
        self.add("sodium", jar("sodium", breaks={"vulkanmod": "*", "iris": "<=1.12.0"}))
        self.add("iris", jar("iris", "1.12.0+mc1.21.1"))
        self.add("badlib", jar("badlib", breaks={"sodium": [">=1 <2", ">4"]}))
        self.add("bad", requires=["BADLIB"])
        self.add("uncertain", jar("uncertain", breaks={"sodium": "~1.0"}))
        report = self.install("VULKANMOD", "IRIS", "BAD", "SODIUM", "UNCERTAIN")
        self.assertEqual(report.installed, ("Sodium", "Uncertain"))
        self.assertEqual([m.title for m in report.skipped], ["Vulkanmod", "Iris", "Bad"])
        self.assertEqual(len(self.files()), 2)
        report = self.install("BADLIB", "IRIS", "VULKANMOD")
        self.assertEqual(len(report.skipped), 3)
        self.assertEqual(len(self.files()), 2)

    def test_already_or_off_by_project_and_by_jar(self) -> None:
        for name in ("here", "there", "off", "asleep"):
            self.add(name)
        self.put("custom.jar", jar("here", "dev"))
        self.put("renamed.jar", self.api.files["there-1.0.0.jar"])
        self.put("unknown.jar.disabled", jar("off", "9"))
        self.put("mine.jar.disabled", self.api.files["asleep-1.0.0.jar"])
        before = self.files()
        self.add("there", jar("other-id"), version="2")
        report = self.install("HERE", "THERE", "OFF", "ASLEEP")
        self.assertEqual(report.already, ("Here", "There"))
        self.assertEqual(report.enabled, ("Off", "Asleep"))
        self.assertFalse(report.installed)
        self.assertEqual(self.files(), {name.removesuffix(".disabled"): data for name, data in before.items()})

    def test_disabled_dependency_of_a_skipped_mod_stays_off(self) -> None:
        self.add("lib")
        self.add("parent", requires=["LIB", "MISSING"])
        self.put("custom.jar.disabled", self.api.files["lib-1.0.0.jar"])
        before = self.files()
        report = self.install("PARENT")
        self.assertEqual(len(report.skipped), 1)
        self.assertEqual(self.files(), before)

    def test_cannot_overwrite_or_leave_an_empty_mods_folder(self) -> None:
        self.add("first")
        self.add("second")
        with patch.object(disk, "rename", side_effect=OSError(28, "full")), self.assertRaises(mods.ModError):
            self.install("FIRST")
        self.assertFalse(self.folder.exists())
        self.put("second-1.0.0.jar", b"mine")
        before = self.files()
        with self.assertRaises(mods.ModError):
            self.install("FIRST", "SECOND")
        self.assertEqual(self.files(), before)

    def test_failures_and_cancel_restore_every_byte(self) -> None:
        self.add("off")
        self.add("one")
        self.add("two", requires=["LIB"])
        self.add("lib")
        self.put("original.jar.disabled", self.api.files["off-1.0.0.jar"])
        self.put("mine.jar", jar("original"))
        before = self.files()
        args = ("OFF", "ONE", "TWO")
        self.api.broken.add("lib-1.0.0.jar")
        with self.assertRaises(mods.ModError):
            self.install(*args)
        self.assertEqual(self.files(), before)
        self.api.broken.clear()
        with patch.object(dependencies, "_best", side_effect=mods.ModUnavailable("offline")), self.assertRaises(mods.ModUnavailable):
            self.install(*args)
        self.assertEqual(self.files(), before)

        cancel = threading.Event()
        with self.assertRaises(bundles.BundleCancelled):
            self.install(*args, on_progress=lambda tick: cancel.set() if tick.unit == "bytes" and tick.current else None,
                         cancel_event=cancel)
        self.assertEqual(self.files(), before)
        real = disk.rename
        for fail in (True, False):
            moved = []
            cancel.clear()

            def rename(source, target):
                moved.append(source)
                if len(moved) == 3 and fail:
                    raise OSError(28, "full")
                real(source, target)
                if len(moved) == 3:
                    cancel.set()

            with patch.object(disk, "rename", rename), self.assertRaises(mods.ModError if fail else bundles.BundleCancelled):
                self.install(*args, cancel_event=cancel)
            self.assertGreaterEqual(len(moved), 4, "the disabled jar was switched back off")
            self.assertEqual(self.files(), before)

    def test_a_file_that_cannot_be_taken_back_is_named(self) -> None:
        self.add("one")
        self.add("two")
        cancel, real, held = threading.Event(), disk.rename, []

        def rename(source, target):
            real(source, target)
            if not held:
                held.append(open(target, "rb"))  # An antivirus that never lets go.
                cancel.set()

        try:
            with patch.object(disk, "rename", rename), self.assertRaisesRegex(mods.ModError, "still using one-1.0.0.jar"):
                self.install("ONE", "TWO", cancel_event=cancel)
        finally:
            held[0].close()

    def test_a_mod_already_there_must_work_too(self) -> None:
        self.put("lib.jar", jar("lib", depends={"child": "*"}))
        self.put("other.jar", jar("other", depends={"nowhere": "*"}))
        self.add("foo", jar("foo", depends={"lib": "*", "other": "*"}))
        self.add("child")
        report = self.install("FOO")
        self.assertEqual((report.installed, report.needed, report.skipped), (("Foo",), ("Child",), ()))

    def test_the_same_mod_for_another_loader_does_not_count(self) -> None:
        wrong = archive({"META-INF/mods.toml": '[[mods]]\nmodId="lib"\nversion="1"'})
        self.api.add("lib", "LIB", wrong, version="0.9.0", loaders=["forge"])
        self.api.add("lib", "LIB", jar("lib"))
        self.add("foo", requires=["LIB"])
        for name in ("forge.jar", "forge.jar.disabled"):
            self.put(name, wrong)
            report = self.install("FOO")
            self.assertEqual((report.installed, report.needed, report.enabled), (("Foo",), ("Lib",), ()))
            for path in self.folder.iterdir():
                path.unlink()

    def test_incompatible_on_modrinth(self) -> None:
        self.add("lamp")
        self.add("torch", dependencies=[{"project_id": "LAMP", "dependency_type": "incompatible"}])
        for chosen, there in ((("LAMP", "TORCH"), False), (("TORCH",), True)):
            report = self.install(*chosen)
            self.assertEqual([mod.reason for mod in report.skipped], ["Torch can't run together with Lamp."], there)
        self.assertEqual(set(self.files()), {"lamp-1.0.0.jar"})

    def test_a_range_of_minecraft_versions(self) -> None:
        self.add("new", jar("new", depends={"minecraft": ">=1.22"}))
        self.add("fits", jar("fits", depends={"minecraft": ">=1.21 <1.22"}))
        self.add("off", jar("off", depends={"minecraft": ">=1.22"}))
        self.put("off.jar.disabled", self.api.files["off-1.0.0.jar"])
        report = self.install("NEW", "FITS", "OFF")
        self.assertEqual((report.installed, report.enabled), (("Fits",), ()))
        self.assertEqual([mod.reason for mod in report.skipped], ["New is built for Minecraft >=1.22.", "Off is built for Minecraft >=1.22."])
        neo = archive({"META-INF/neoforge.mods.toml": '[[mods]]\nmodId="iris"\nversion="1"\n[[dependencies.iris]]\n'
                       'modId="minecraft"\ntype="required"\nversionRange="[1.21,1.21.1)"'})
        self.add("iris", neo, loaders=["neoforge"])
        self.assertEqual(self.install("IRIS", loader="neoforge").installed, ("Iris",), "NeoForge itself takes it")

    def test_what_a_packed_mod_needs(self) -> None:
        def toml(name: str, needs: str = "") -> str:
            more = f'\n[[dependencies.{name}]]\nmodId="{needs}"\ntype="required"' if needs else ""
            return f'[[mods]]\nmodId="{name}"\nversion="1"{more}'

        inner = archive({"META-INF/neoforge.mods.toml": toml("lib", "child")})
        self.add("lamp", archive({"META-INF/neoforge.mods.toml": toml("lamp", "lib"), "lib.jar": inner,
                                  "META-INF/jarjar/metadata.json": {"jars": [{"path": "lib.jar"}]}}), loaders=["neoforge"])
        self.add("child", archive({"META-INF/neoforge.mods.toml": toml("child")}), loaders=["neoforge"])
        self.put("mine.jar", self.api.files["lamp-1.0.0.jar"])
        self.assertEqual([mod.mod_id for mod in dependencies.missing_mods(self.root, "neoforge")], ["child"])
        (self.folder / "mine.jar").unlink()
        self.assertEqual(self.install("LAMP", loader="neoforge").needed, ("Child",))

    def test_a_shell_packed_inside_a_mod_provides_too(self) -> None:
        toml = '[[mods]]\nmodId="{}"\nversion="1"\n'
        kotlin = archive({"META-INF/neoforge.mods.toml": toml.format("kotlinforforge")})
        shell = archive({"META-INF/jarjar/metadata.json": {"jars": [{"path": "k.jar"}]}, "k.jar": kotlin})
        user = archive({"META-INF/neoforge.mods.toml": toml.format("user") + '[[dependencies.user]]\nmodId="kotlinforforge"\ntype="required"'})
        self.put("big.jar", archive({"META-INF/neoforge.mods.toml": toml.format("big"), "user.jar": user, "shell.jar": shell,
                                     "META-INF/jarjar/metadata.json": {"jars": [{"path": "user.jar"}, {"path": "shell.jar"}]}}))
        self.assertEqual(dependencies.missing_mods(self.root, "neoforge"), [])

    def test_what_an_old_mod_misses_still_counts_for_a_new_one(self) -> None:
        for number, absent in enumerate(("absent", "zzabsent")):
            self.put("lib.jar", jar("lib", depends={absent: "*"}))
            self.add(f"widget{number}", jar(f"widget{number}", depends={absent: "*"}))
            self.add(f"lamp{number}", jar(f"lamp{number}", depends={"lib": "*", f"widget{number}": "*"}))
            report = self.install(f"LAMP{number}")
            self.assertEqual((report.installed, len(report.skipped), set(self.files())), ((), 1, {"lib.jar"}))

    def test_a_skipped_choice_another_one_brings(self) -> None:
        old = self.add("lib")
        self.add("lib", jar("lib", "2", depends={"nowhere": "*"}), version="2")
        self.add("lamp", dependencies=[{"project_id": "LIB", "dependency_type": "required", "version_id": old["id"]}])
        report = self.install("LIB", "LAMP")
        self.assertEqual((set(report.installed), report.skipped), ({"Lib", "Lamp"}, ()))

    def test_leftovers_of_a_killed_install(self) -> None:
        self.add("one")
        left = self.root / ".candidate-abcd1234"
        left.mkdir()
        os.utime(left, (1, 1))
        self.install("ONE")
        self.assertFalse(left.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
