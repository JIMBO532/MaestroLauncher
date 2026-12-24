"""Mods that need other mods, and which build an update picks, against a
local fake Modrinth. No internet.

    python scripts/test_dependencies.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import dependencies, disk, modmanager, mods  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402
from test_loaders import jar as archive  # noqa: E402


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


class Helpers(Base):
    def add(self, name: str, requires: tuple = (), needs: tuple = (), **extra) -> dict:
        """One project whose jar and Modrinth page agree about what it needs."""
        content = jar(name, extra.pop("jar_version", "1.0.0"), {**{item: "*" for item in needs}, "minecraft": "1.21.1"}, **extra.pop("manifest", {}))
        return self.service.add(name, name.upper(), content, requires=[item.upper() for item in requires], **extra)

    def install(self, name: str) -> Path:
        plan = dependencies.plan_install(name.upper(), "1.21.1", self.root)
        return dependencies.install(plan, self.root, "1.21.1")

    def files(self) -> set[str]:
        return {str(path.relative_to(self.root)) for path in self.root.rglob("*") if path.is_file()}


class InstallWithNeeds(Helpers):
    def test_a_required_mod_comes_along(self) -> None:
        """Reproduced first in M13: installing the mod alone made Fabric refuse to start."""
        self.add("fabric-api")
        self.add("lamp", ["fabric-api"], ["fabric-api"])
        plan = dependencies.plan_install("LAMP", "1.21.1", self.root)
        self.assertEqual([(need.title, need.needed_by) for need in plan.needs], [("Fabric Api", "Lamp")])
        self.assertFalse(self.folder.exists(), "a preview downloads nothing")
        self.assertEqual(dependencies.install(plan, self.root, "1.21.1").name, "lamp-1.0.0.jar")
        self.assertEqual(set(declared(self.folder)), {"lamp", "fabric-api"})
        self.assertEqual(unmet(self.folder), set())

    def test_needs_of_needs_and_circles(self) -> None:
        self.add("a", ["b", "c"], ["b", "c"])
        self.add("b", ["d", "a"], ["d", "a"])
        self.add("c", ["d"], ["d"])
        self.add("d", ["b"], ["b"])
        self.install("a")
        self.assertEqual(set(declared(self.folder)), {"a", "b", "c", "d"})
        self.assertEqual(sum(name.endswith(".jar") for name in self.files()), 4)

    def test_what_is_there_is_left_alone(self) -> None:
        self.add("fabric-api")
        self.add("own", ())
        self.add("lamp", ["fabric-api", "own"], ["fabric-api", "own"])
        self.install("fabric-api")
        # Built by hand, so Modrinth has never seen this file.
        (self.folder / "own-dev.jar").write_bytes(jar("own", "9.9.9-dev"))
        plan = dependencies.plan_install("LAMP", "1.21.1", self.root)
        self.assertEqual([need.file.slug for need in plan.needs], ["OWN"])
        dependencies.install(plan, self.root, "1.21.1")
        self.assertEqual({path.name for path in self.folder.iterdir()}, {"fabric-api-1.0.0.jar", "own-dev.jar", "lamp-1.0.0.jar"})

    def test_a_switched_off_mod_is_switched_on(self) -> None:
        self.add("fabric-api")
        self.add("lamp", ["fabric-api"], ["fabric-api"])
        self.install("fabric-api")
        modmanager.set_enabled(self.root, "fabric-api-1.0.0.jar", False)
        plan = dependencies.plan_install("LAMP", "1.21.1", self.root)
        self.assertEqual((plan.needs, plan.enable), ((), ("fabric-api-1.0.0.jar.disabled",)))
        dependencies.install(plan, self.root, "1.21.1")
        self.assertEqual(set(declared(self.folder)), {"lamp", "fabric-api"})

    def test_a_version_that_does_not_fit_is_not_switched_on(self) -> None:
        """The loader refuses the pair, so the game would not start any more."""
        self.add("rope")
        self.service.add("lamp", "LAMP", jar("lamp", depends={"rope": ">=2.0"}), requires=["ROPE"])
        self.install("rope")
        for on in (False, True):
            modmanager.set_enabled(self.root, "rope-1.0.0.jar" + ("" if not on else ".disabled"), on)
            before = self.files()
            with self.assertRaisesRegex(mods.ModError, "needs another version of Rope"):
                self.install("lamp")
            self.assertEqual(self.files(), before)

    def test_a_resource_pack_a_mod_needs(self) -> None:
        self.service.add("stones", "STONES", b"zip", project_type="resourcepack", loaders=["minecraft"], filename="stones.zip")
        self.add("lamp", ["stones"])
        self.install("lamp")
        self.assertEqual({name.replace("\\", "/") for name in self.files()}, {"mods/lamp-1.0.0.jar", "resourcepacks/stones.zip"})

    def test_a_resource_pack_does_not_stay_without_its_mod(self) -> None:
        self.service.add("stones", "STONES", b"zip", project_type="resourcepack", loaders=["minecraft"], filename="stones.zip")
        self.add("lamp", ["stones"])
        plan = dependencies.plan_install("LAMP", "1.21.1", self.root)
        self.service.broken = {"lamp-1.0.0.jar"}
        with self.assertRaises(mods.ModError):
            dependencies.install(plan, self.root, "1.21.1")
        self.assertFalse(self.files())
        self.service.broken = set()
        with patch.object(dependencies._Changes, "add", side_effect=OSError("held")), self.assertRaises(mods.ModError):
            dependencies.install(plan, self.root, "1.21.1")
        self.assertFalse(self.files())

    def test_a_circle_back_to_a_switched_off_copy(self) -> None:
        """Found in review: installing it by its page name switched the old copy on and added a second one."""
        self.add("alpha", ["beta"], ["beta"])
        self.add("beta", ["alpha"], ["alpha"])
        self.folder.mkdir()
        (self.folder / "old.jar.disabled").write_bytes(self.service.files["alpha-1.0.0.jar"])
        plan = dependencies.plan_install("alpha", "1.21.1", self.root)
        self.assertEqual((plan.enable, [need.file.project_id for need in plan.needs]), ((), ["BETA"]))

    def test_optional_and_built_in_mods_are_not_fetched(self) -> None:
        self.add("shaders")
        self.service.add("lamp", "LAMP", jar("lamp", depends={"fabricloader": ">=0.15", "java": ">=21"}), dependencies=[
            {"project_id": "SHADERS", "version_id": None, "dependency_type": kind} for kind in ("optional", "incompatible", "embedded")])
        self.install("lamp")
        self.assertEqual(set(declared(self.folder)), {"lamp"})

    def test_the_exact_version_an_author_asks_for(self) -> None:
        old = self.add("lib", version="1.0.0")
        self.add("lib", version="2.0.0", jar_version="2.0.0")
        wrong = self.add("lib", version="0.9.0", game=["1.20.1"], jar_version="0.9.0")
        for wanted, expected in ((old["id"], "lib-1.0.0.jar"), (wrong["id"], "lib-2.0.0.jar"), (None, "lib-2.0.0.jar")):
            with self.subTest(wanted=wanted):
                self.service.versions = [v for v in self.service.versions if v["project_id"] != "LAMP"]
                self.service.add("lamp", "LAMP", jar("lamp"), dependencies=[
                    {"project_id": "LIB", "version_id": wanted, "dependency_type": "required"}])
                self.assertEqual([n.file.filename for n in dependencies.plan_install("LAMP", "1.21.1", self.root).needs], [expected])
        self.service.versions = [v for v in self.service.versions if v["project_id"] != "LAMP"]
        self.service.add("lamp", "LAMP", jar("lamp"), dependencies=[
            {"project_id": None, "version_id": old["id"], "dependency_type": "required"}])
        self.assertEqual([n.file.project_id for n in dependencies.plan_install("LAMP", "1.21.1", self.root).needs], ["LIB"])

    def test_an_exact_version_that_was_taken_down(self) -> None:
        self.add("lib", version="2.0.0")
        self.service.add("lamp", "LAMP", jar("lamp"), dependencies=[{"project_id": "LIB", "version_id": "GONE", "dependency_type": "required"}])
        self.assertEqual([n.file.filename for n in dependencies.plan_install("LAMP", "1.21.1", self.root).needs], ["lib-2.0.0.jar"])

    def test_a_mod_and_what_it_needs_refuse_each_other(self) -> None:
        self.add("lib")
        self.add("lamp", ["lib"], ["lib"], manifest={"breaks": {"lib": "*"}})
        with self.assertRaisesRegex(mods.ModError, "Lamp can't run together with Lib"):
            self.install("lamp")
        self.assertEqual(self.files(), set())

    def test_a_needed_mod_without_a_build_stops_it(self) -> None:
        self.add("lib", game=["1.20.1"])
        self.add("forge-only", loaders=["forge"])
        self.add("lamp", ["lib"], ["lib"])
        self.add("torch", ["forge-only"], ["forge-only"])
        for name, needed in (("lamp", "Lib"), ("torch", "Forge Only")):
            with self.assertRaises(mods.ModError) as caught:
                self.install(name)
            self.assertIn(f"{name.title()} needs {needed}, which has no version for Minecraft 1.21.1", str(caught.exception))
        self.assertEqual(self.files(), set())

    def test_a_needed_mod_with_only_betas_is_taken(self) -> None:
        self.add("lib", kind="beta")
        self.add("lamp", ["lib"], ["lib"])
        self.install("lamp")
        self.assertEqual(set(declared(self.folder)), {"lamp", "lib"})

    def test_all_or_nothing(self) -> None:
        """One download, one check or one move fails: Mods stays exactly as it was."""
        for name in ("one", "two", "three"):
            self.add(name)
        self.add("lamp", ["one", "two", "three"], ["one", "two", "three"])
        self.install("three")
        modmanager.set_enabled(self.root, "three-1.0.0.jar", False)
        before = self.files()
        plan = dependencies.plan_install("LAMP", "1.21.1", self.root)
        self.assertEqual(plan.enable, ("three-1.0.0.jar.disabled",))

        self.service.broken = {"two-1.0.0.jar"}
        with self.assertRaises(mods.ModError):
            dependencies.install(plan, self.root, "1.21.1")
        self.assertEqual(self.files(), before)
        self.service.broken = set()

        real, moved = disk.rename, []

        def rename(source, target, seconds: float = 1.0) -> None:
            moved.append(Path(target).name)
            if len(moved) == 4:
                raise OSError(28, "No space left on device")
            real(source, target)

        with patch.object(dependencies.disk, "rename", rename), self.assertRaises(mods.ModError) as caught:
            dependencies.install(plan, self.root, "1.21.1")
        self.assertIn("drive is full", str(caught.exception))
        self.assertEqual(self.files(), before)

        with patch.object(mods, "download_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            dependencies.install(plan, self.root, "1.21.1")
        self.assertEqual(self.files(), before)
        dependencies.install(plan, self.root, "1.21.1")
        self.assertEqual(set(declared(self.folder)), {"lamp", "one", "two", "three"})

    def test_what_the_loader_would_refuse_is_refused_here(self) -> None:
        self.add("rival")
        self.add("lib", manifest={"breaks": {"rival": "*"}})
        self.add("lamp", ["lib"], ["lib"])
        self.install("rival")
        with self.assertRaises(mods.ModError) as caught:
            self.install("lamp")
        self.assertIn("can't run together with rival", str(caught.exception))
        self.service.add("wrong", "WRONG", jar("wrong", depends={"minecraft": "1.20.1"}))
        with self.assertRaises(mods.ModError) as caught:
            self.install("wrong")
        self.assertIn("built for Minecraft 1.20.1", str(caught.exception))
        self.assertEqual(set(declared(self.folder)), {"rival"})

    def test_a_second_copy_is_not_added(self) -> None:
        self.add("lamp", version="1.0.0")
        path = self.install("lamp")
        self.assertEqual(self.install("lamp"), path, "the same one again is fine")
        self.add("lamp", version="2.0.0", jar_version="2.0.0")
        with self.assertRaises(mods.ModError) as caught:
            self.install("lamp")
        self.assertIn("Check for updates", str(caught.exception))
        self.assertEqual({p.name for p in self.folder.iterdir()}, {"lamp-1.0.0.jar"})

    def test_a_resource_pack_goes_where_it_belongs(self) -> None:
        self.service.add("stones", "STONES", b"zip", project_type="resourcepack", loaders=["minecraft"], filename="stones.zip", requires=["GONE"])
        self.assertEqual(self.install("stones").parent.name, "resourcepacks")

    def test_offline(self) -> None:
        with patch.object(mods, "_api_get", side_effect=mods.ModUnavailable("no internet")), self.assertRaises(mods.ModUnavailable):
            dependencies.plan_install("LAMP", "1.21.1", self.root)


class Breaks(Base):
    def test_only_certain_ranges_block_a_pair_in_either_order(self) -> None:
        for index, (constraint, version, expected) in enumerate((
            ("*", "unknown", True), ("<=1.12.0", "1.12.0+mc1.21.1", True), ("<=1.12", "1.12.1", False),
            (">1.2 <1.10", "1.9", True), ("<1.2 || >=1.10", "1.9", False), ("<1.2 || >=1.10", "1.11", True),
            (["=1.2", ">1.3 <=2"], "2.0.0", True), (["=1.2", ">=2.1"], "2", False),
            ("<=1.12", "1.11-beta", False), ("<3 nonsense", "2", False), ("~1.2", "1.2.3", False),
            ("not a version", "2", False), ("[0,2)", "1", True), ("[0,2)", "2", False), ("(1,2]", "1", False),
            ("(1,2]", "2.0", True), ("[1.5]", "1.5.0", True), ("[1.5]", "1.6", False), ("(,1),[3,)", "3.1", True), ("(,1),[3,)", "2", False),
            ("[1,", "1", False), ("[]", "1", False), ("[1,2)", "1.21-1.5", False),
        )):
            with self.subTest(constraint=constraint, version=version):
                left, right = self.root / f"s{index}.jar", self.root / f"i{index}.jar"
                left.write_bytes(jar("sodium", breaks={"iris": constraint}))
                right.write_bytes(jar("iris", version))
                a, b = dependencies.read_jar(left), dependencies.read_jar(right)
                self.assertEqual(dependencies._conflict(a, b), expected)
                self.assertEqual(dependencies._conflict(b, a), expected)

    def test_a_wrong_version_is_only_one_that_surely_is(self) -> None:
        for constraint, version, wrong in (
            ("0.8.x", "0.8.15+mc1.21.1", False), ("0.8.x", "0.7.3", True), (["0.5.x", "0.6.x"], "0.6.1", False), ("0.8.*", "0.8", False),
            ("1.x", "10.2", True), ("*", "odd", False), ("0.8.x", "0.8.0-beta.1", False), (">=2", "1.9", True), ("^2", "1.9", False),
            (">=2 || ~1.8", "1.9", False), ([], "1", False),
            ("[2,)", "1.0", True), ("[2,)", "2.1", False), ("[2-beta,)", "1", False), ("[2,)", "1.21-1", False),
        ):
            with self.subTest(constraint=constraint, version=version):
                iris, sodium = self.root / "iris.jar", self.root / "sodium.jar"
                iris.write_bytes(jar("iris", depends={"sodium": constraint}))
                sodium.write_bytes(jar("sodium", version))
                dependencies._cache.clear()
                self.assertEqual(dependencies._wrong_version(dependencies.read_jar(iris), dependencies.read_jar(sodium)), wrong)

    def test_another_name_of_a_mod_counts(self) -> None:
        one, two = self.root / "a.jar", self.root / "b.jar"
        one.write_bytes(jar("lamp", breaks={"torch": "*"}))
        two.write_bytes(archive({"fabric.mod.json": {"id": "newtorch", "version": "1", "provides": ["torch"]}}))
        read = dependencies.read_jar
        self.assertTrue(dependencies._conflict(read(one), read(two)) and dependencies._conflict(read(two), read(one)))
        two.write_bytes(archive({"fabric.mod.json": {"id": "new", "version": "1", "jars": [{"file": "in.jar"}]}, "in.jar": jar("torch")}))
        self.assertFalse(dependencies._conflict(read(one), read(two)), "Fabric can leave a packed mod out")

    def test_what_quilt_forge_and_neoforge_declare(self) -> None:
        def quilt(name: str, **more) -> dict:
            return {"quilt.mod.json": {"quilt_loader": {"id": name, "version": "1.0.0", **more}}}

        def forge(name: str, *entries: str) -> dict:
            return {"META-INF/mods.toml": f'[[mods]]\nmodId="{name}"\nversion="1.0"\n'
                    + "".join(f"[[dependencies.{name}]]\n{entry}\n" for entry in entries)}

        for loader, data, other, clash, wrong in (
            ("quilt", quilt("a", breaks=[{"id": "lib", "versions": ["1.0.0", "2.0.0"]}]), quilt("lib"), True, False),
            ("quilt", quilt("a", depends=[{"id": "lib", "versions": [">=2"]}]), quilt("lib"), False, True),
            ("quilt", quilt("a", depends=[{"id": "lib", "versions": "0.9.0"}]), quilt("lib"), False, False),
            ("forge", forge("a", 'modId="lib"\ntype="incompatible"\nversionRange="[1,2)"'), forge("lib"), True, False),
            ("neoforge", forge("a", 'modId="lib"\ntype="required"\nversionRange="[2,)"'), forge("lib"), False, True),
            ("neoforge", forge("a", 'modId="lib"\ntype="required"\nversionRange="2"'), forge("lib"), False, False),
        ):
            with self.subTest(loader=loader, data=data):
                (self.root / "a.jar").write_bytes(archive(data))
                (self.root / "lib.jar").write_bytes(archive(other))
                dependencies._cache.clear()
                left, right = (dependencies.read_jar(self.root / name, loader) for name in ("a.jar", "lib.jar"))
                self.assertEqual((dependencies._conflict(left, right), dependencies._wrong_version(left, right)), (clash, wrong))

    def test_two_renderers_never_go_together(self) -> None:
        one, two = self.root / "a.jar", self.root / "b.jar"
        one.write_bytes(jar("vulkanmod", "0.5.2"))
        two.write_bytes(jar("sodium", "0.5.13+mc1.20.1"))
        self.assertTrue(dependencies._conflict(dependencies.read_jar(one), dependencies.read_jar(two)))


class Missing(Helpers):
    """What the check before Play sees, from the jars alone."""

    def put(self, name: str, content: bytes) -> None:
        self.folder.mkdir(exist_ok=True)
        (self.folder / name).write_bytes(content)

    def missing(self) -> dict[str, tuple]:
        return {entry.mod_id: entry.needed_by for entry in dependencies.missing_mods(self.root)}

    def test_names_what_is_missing_and_who_needs_it(self) -> None:
        self.assertEqual(self.missing(), {})
        self.put("lamp.jar", jar("lamp", depends={"fabric-api": "*", "minecraft": "1.21.1", "java": ">=21", "fabricloader": "*"}))
        self.put("torch.jar", jar("torch", depends={"fabric-api": ">=0.100"}))
        self.put("off.jar.disabled", jar("off", depends={"nothing": "*"}))
        self.put("server.jar", jar("server", depends={"nothing": "*"}, environment="server"))
        self.put("broken.jar", b"not a zip")
        self.assertEqual(self.missing(), {"fabric-api": ("Lamp", "Torch")})
        self.put("api.jar.disabled", jar("fabric-api"))
        self.assertEqual(set(self.missing()), {"fabric-api"}, "a mod that is off does not count")
        self.put("api.jar", jar("fabric-api"))
        self.assertEqual(self.missing(), {})

    def test_mods_inside_mods_and_other_names_count(self) -> None:
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as archive:
            archive.writestr("fabric.mod.json", json.dumps({"id": "deep", "jars": [{"file": "x.jar"}]}))
            archive.writestr("x.jar", jar("deeper"))
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w") as archive:
            archive.writestr("fabric.mod.json", json.dumps({
                "id": "big", "provides": ["old-name"], "jars": [{"file": "META-INF/jars/deep.jar"}, {"file": "gone.jar"}, 5]}))
            archive.writestr("META-INF/jars/deep.jar", inner.getvalue())
        self.put("big.jar", outer.getvalue())
        self.put("user.jar", jar("user", depends={"old-name": "*", "deep": "*", "deeper": "*", "gone": "*"}))
        self.assertEqual(self.missing(), {"gone": ("User",)})

    def test_install_missing_brings_everything(self) -> None:
        self.add("fabric-api")
        self.service.add("cloth-config", "CLOTH", jar("cloth-config2", depends={"fabric-api": "*"}))
        self.service.add("strange-page", "STRANGE", jar("weird_lib"))
        lamp = self.add("lamp", ["strange-page"], ["cloth-config2", "weird_lib"])
        self.service.versions[-1]["dependencies"] = [{"project_id": "STRANGE", "version_id": None, "dependency_type": "required"}]
        self.put("lamp.jar", self.service.files[lamp["files"][0]["filename"]])
        report = dependencies.install_missing(self.root, "1.21.1")
        self.assertEqual(self.missing(), {})
        self.assertEqual((sorted(report.installed), report.enabled, report.unknown), (["Cloth-Config2", "Fabric-Api", "Weird_Lib"], [], []))
        self.assertEqual(dependencies.install_missing(self.root, "1.21.1").installed, [])

    def test_a_need_of_a_need_whose_page_has_another_name(self) -> None:
        self.add("lamp", needs=["rope"])
        self.put("lamp.jar", self.service.files["lamp-1.0.0.jar"])
        self.add("rope", ["strange-page"], ["weird_lib"])
        self.service.versions[-1]["dependencies"] = [{"project_id": "STRANGE", "version_id": None, "dependency_type": "required"}]
        self.service.add("strange-page", "STRANGE", jar("weird_lib"))
        report = dependencies.install_missing(self.root, "1.21.1")
        self.assertEqual((sorted(report.installed), report.unknown), (["Rope", "Weird_Lib"], []))

    def test_install_missing_switches_on_and_admits_what_it_cannot_find(self) -> None:
        self.put("api.jar.disabled", jar("fabric-api"))
        # A page with the right name and the wrong mod in it.
        self.service.add("private-lib", "PRIV", jar("something-else"))
        self.put("lamp.jar", jar("lamp", depends={"fabric-api": "*", "private_lib": "*", "../../x": "*"}))
        report = dependencies.install_missing(self.root, "1.21.1")
        self.assertEqual((report.enabled, report.installed), (["Fabric-Api"], []))
        self.assertEqual([entry.mod_id for entry in report.unknown], ["../../x", "private_lib"])
        self.assertEqual({p.name for p in self.folder.iterdir()}, {"api.jar", "lamp.jar"})
        self.assertFalse(any("x" in request.split("/") for request in self.service.requests), "a jar cannot choose the address")

    def test_install_missing_is_all_or_nothing_too(self) -> None:
        self.add("one")
        self.add("two")
        self.put("lamp.jar", jar("lamp", depends={"one": "*", "two": "*"}))
        before = self.files()
        self.service.broken = {"two-1.0.0.jar"}
        with self.assertRaises(mods.ModError):
            dependencies.install_missing(self.root, "1.21.1")
        self.assertEqual(self.files(), before)

    def test_three_hundred_mods_are_quick(self) -> None:
        for number in range(300):
            self.put(f"m{number}.jar", jar(f"m{number}", depends={f"m{(number + 1) % 300}": "*"}))
        dependencies.missing_mods(self.root)
        started = time.monotonic()
        self.assertEqual(self.missing(), {})
        self.assertLess(time.monotonic() - started, 0.5)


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

    def test_a_build_for_another_loader_is_replaced_even_by_an_older_one(self) -> None:
        self.service.add("lamp", "LAMP", jar("lamp", "right"), version="right")
        wrong = jar("lamp", "wrong")
        self.service.add("lamp", "LAMP", wrong, version="wrong", loaders=["forge"])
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
