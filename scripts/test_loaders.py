"""Quilt, Forge and NeoForge beside Fabric. No internet, no real installs.

    python scripts/test_loaders.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gui_web import app  # noqa: E402
from core import dependencies, installer, instances, loaders, logbundle, modmanager, mods, modshare, mrpack, preflight, repair

NEO = '''modLoader = "javafml"
[[mods]]
modId = "lamp"
version = "${file.jarVersion}"
displayName = "Lamp"
logoFile = "lamp.png"
description = \'\'\'
Makes light.
\'\'\'
provides = ["torch"]
[[dependencies."lamp"]]
modId = "neoforge"
type = "required"
[[dependencies."lamp"]]
modId = "minecraft"
type = "required"
versionRange = "[1.21.1]"
[[dependencies.lamp]]
modId = "glow"
type = "required"
side = "BOTH"
[[dependencies.lamp]]
modId = "wires"
type = "required"
[[dependencies.lamp]]
modId = "maps"
type = "optional"
[[dependencies.lamp]]
modId = "admin"
type = "required"
side = "SERVER"
[[dependencies.lamp]]
modId = "darkness"
type = "incompatible"
[[dependencies.lamp]]
modId = "fog"
type = "incompatible"
versionRange = "(,2.0)"
'''
OLD_TOML = '''[[mods]]
modId="lamp"
version="1.0"
displayName="Lamp"
[[dependencies.lamp]]
modId="glow"
mandatory=true
[[dependencies.lamp]]
modId="maps"
mandatory=false
'''
QUILT = {"schema_version": 1, "quilt_loader": {
    "id": "lamp", "version": "3", "metadata": {"name": "Lamp", "icon": "lamp.png"},
    "provides": [{"id": "torch", "version": "1"}], "jars": ["META-INF/jars/wires.jar"],
    "depends": ["org.example:glow", {"id": "minecraft", "versions": "=1.21.1"}, {"id": "maps", "optional": True},
                [{"id": "either"}, {"id": "or"}], {"id": "wires", "versions": "*"}],
    "breaks": [{"id": "darkness"}, {"id": "fog", "versions": "<2"}]}}


def jar(files: dict[str, object]) -> bytes:
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, json.dumps(content) if isinstance(content, (dict, list)) else content)
    return made.getvalue()


class FakeLoader:
    def __init__(self, found: dict[str, list[str]]) -> None:
        self.found = found

    def is_minecraft_version_supported(self, version: str) -> bool:
        return version in self.found

    def get_loader_versions(self, version: str, stable_only: bool) -> list[str]:
        return [name for name in self.found[version] if not (stable_only and "beta" in name)]


class LoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="maestro-loaders-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.mods = self.root / "mods"
        self.mods.mkdir()

    def put(self, name: str, files: dict[str, object]) -> Path:
        path = self.mods / name
        path.write_bytes(jar(files))
        return path

    def profile(self, name: str, parent: str, finished: bool = True) -> None:
        folder = self.root / "versions" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.json").write_text(json.dumps({"id": name, "inheritsFrom": parent, "libraries": []}), encoding="utf-8")
        if finished:
            (folder / f"{name}.jar").write_bytes(b"jar")

    # -- what a jar says -----------------------------------------------------

    def test_neoforge_mod(self) -> None:
        path = self.put("lamp.jar", {
            "META-INF/neoforge.mods.toml": NEO, "META-INF/MANIFEST.MF": "Implementation-Version: 4.2\r\n", "lamp.png": b"png",
            "META-INF/jarjar/metadata.json": {"jars": [{"path": "META-INF/jarjar/wires.jar"}, {"path": "gone.jar"}, 3]},
            "META-INF/jarjar/wires.jar": jar({"META-INF/neoforge.mods.toml": '[[mods]]\nmodId="wires"\n'})})
        found = dependencies.read_jar(path, "neoforge")
        self.assertEqual((found.mod_id, found.name, found.needs), ("lamp", "Lamp", ("glow", "wires")))
        self.assertEqual(found.provides, {"lamp", "torch", "wires"})
        self.assertEqual([entry.mod_id for entry in dependencies.missing_mods(self.root, "neoforge")], ["glow"])
        self.assertEqual(dependencies.missing_mods(self.root, "fabric"), [])
        meta = mods.read_fabric_metadata(path, "neoforge")
        self.assertEqual((meta.version, meta.minecraft, meta.hard_breaks), ("4.2", "1.21.1", ("darkness",)))
        self.assertEqual(meta.breaks["fog"], "(,2.0)")
        shown = modmanager._read_jar_metadata(path)
        self.assertEqual((shown["name"], shown["version"], shown["description"]), ("Lamp", "4.2", "Makes light."))
        self.assertTrue(shown["icon_data_url"].startswith("data:image/png"))
        self.assertIsNone(mods.blocking_pair(self.root, "neoforge"))
        self.put("darkness.jar", {"META-INF/neoforge.mods.toml": '[[mods]]\nmodId="darkness"\n'})
        self.assertEqual(mods.blocking_pair(self.root, "neoforge"), ("lamp", "darkness"))
        self.assertIn("lamp 4.2", "\n".join(logbundle.mod_list(self.root)))

    def test_forge_mods(self) -> None:
        path = self.put("lamp.jar", {"META-INF/mods.toml": OLD_TOML})
        self.assertEqual(dependencies.read_jar(path, "forge").needs, ("glow",))
        self.assertEqual(dependencies.read_jar(path, "neoforge").needs, ("glow",), "NeoForge's first versions read it too")
        self.assertIsNone(dependencies.read_jar(path, "fabric"))
        old = self.put("old.jar", {"mcmod.info": '[{"modid": "old", "name": "Old", "version": "1", "description": "a\nb"}]'})
        self.assertEqual((dependencies.read_jar(old, "forge").name, dependencies.read_jar(old, "forge").needs), ("Old", ()))

    def test_quilt_runs_fabric_mods_too(self) -> None:
        path = self.put("lamp.jar", {"quilt.mod.json": QUILT, "META-INF/jars/wires.jar": jar({"fabric.mod.json": {"id": "wires"}})})
        found = dependencies.read_jar(path, "quilt")
        self.assertEqual((found.needs, found.provides), (("glow", "wires"), {"lamp", "torch", "wires"}))
        meta = mods.read_fabric_metadata(path, "quilt")
        self.assertEqual((meta.minecraft, meta.hard_breaks, meta.breaks["fog"]), ("=1.21.1", ("darkness",), "<2"))
        self.put("glow.jar", {"fabric.mod.json": {"id": "glow"}})
        self.assertEqual(dependencies.missing_mods(self.root, "quilt"), [])

    def test_a_quilt_mod_for_a_whole_minecraft_line(self) -> None:
        """Quilt reads a bare 1.21 as "1.21 or newer"."""
        path = self.put("line.jar", {"quilt.mod.json": {"schema_version": 1, "quilt_loader": {
            "id": "line", "version": "1", "depends": [{"id": "minecraft", "versions": "1.21"}]}}})
        dependencies._check(dependencies.read_jar(path, "quilt"), path, self.mods, "1.21.1", "quilt")

    def test_a_jar_for_several_loaders(self) -> None:
        path = self.put("both.jar", {"fabric.mod.json": {"id": "both", "depends": {"fabric-api": "*"}}, "META-INF/mods.toml": OLD_TOML})
        self.assertEqual(dependencies.read_jar(path, "fabric").needs, ("fabric-api",))
        self.assertEqual(dependencies.read_jar(path, "forge").needs, ("glow",))

    def test_broken_files_are_not_a_crash(self) -> None:
        odd = {"a": "[[mods", "b": "mods = 3", "c": "[[mods]]\nmodId = 4\n[dependencies]\n4 = 'x'", "d": "\xff", "e": "",
               "f": '[[mods]]\nmodId="x"\ndescription="two\nlines"\n'}
        for name, text in odd.items():
            path = self.put(f"{name}.jar", {"META-INF/mods.toml": text})
            dependencies.read_jar(path, "forge"), mods.read_fabric_metadata(path, None), modmanager._read_jar_metadata(path)
        self.assertEqual(dependencies.read_jar(self.mods / "f.jar", "forge").mod_id, "x", "Forge forgives this one")
        for index, bad in enumerate(({"quilt_loader": 3}, {"quilt_loader": {"depends": 3, "jars": 3, "provides": [None]}}, [])):
            dependencies.read_jar(self.put(f"q{index}.jar", {"quilt.mod.json": bad}), "quilt")
            dependencies.read_jar(self.put(f"m{index}.jar", {"mcmod.info": bad}), "forge")

    # -- installed profiles ----------------------------------------------------

    def test_profiles_are_found_by_loader_and_version(self) -> None:
        installed = {
            "1.21.1": ("fabric-loader-0.20.1-1.21.1", "fabric-loader-0.9.1-1.21.1", "quilt-loader-0.30.2-1.21.1", "quilt-loader-0.4.1-1.21.1", "neoforge-21.1.99", "neoforge-21.1.268",
                       "1.21.1-forge-52.1.2", "1.21.1-forge-52.1.22"),
            "1.21.10": ("neoforge-21.10.5", "1.21.10-forge-60.1.18"), "1.7.10": ("1.7.10-forge-10.13.4.1614-1.7.10",)}
        for parent, names in installed.items():
            for name in names:
                self.profile(name, parent)
        expected = {("1.21.1", "fabric"): ("fabric-loader-0.20.1-1.21.1", "0.20.1"), ("1.21.1", "quilt"): ("quilt-loader-0.30.2-1.21.1", "0.30.2"),
                    ("1.21.1", "neoforge"): ("neoforge-21.1.268", "21.1.268"), ("1.21.1", "forge"): ("1.21.1-forge-52.1.22", "52.1.22"),
                    ("1.21.10", "neoforge"): ("neoforge-21.10.5", "21.10.5"),
                    ("1.7.10", "forge"): ("1.7.10-forge-10.13.4.1614-1.7.10", "10.13.4.1614-1.7.10")}
        for (version, kind), (profile, number) in expected.items():
            self.assertEqual(preflight.find_profile_id(version, kind, self.root), profile)
            self.assertEqual(preflight.loader_version(profile, self.root), number)
            self.assertEqual(loaders.of_profile(profile), kind)
        self.assertEqual(app._installed_fabric_profile("1.21.1", self.root), "fabric-loader-0.20.1-1.21.1")
        for name in ("neoforge-21.4.0", "neoforge-21.4.0-beta"):
            self.profile(name, "1.21.4")
        self.assertEqual(preflight.find_profile_id("1.21.4", "neoforge", self.root), "neoforge-21.4.0", "not the beta it was before")
        for name in ("quilt-loader-0.26.0-beta.2-1.21.4", "quilt-loader-0.26.0-1.21.4", "fabric-loader-0.17.0-beta.3-1.21.4", "fabric-loader-0.17.0-1.21.4",
                     "neoforge-21.4.0-beta.2"):
            self.profile(name, "1.21.4")
        for kind, name in (("quilt", "quilt-loader-0.26.0-1.21.4"), ("fabric", "fabric-loader-0.17.0-1.21.4"), ("neoforge", "neoforge-21.4.0")):
            self.assertEqual(preflight.find_profile_id("1.21.4", kind, self.root), name)
        self.assertEqual(app._installed_fabric_profile("1.21.4", self.root), "fabric-loader-0.17.0-1.21.4")
        self.assertIsNone(preflight.find_profile_id("1.20.1", "forge", self.root))
        for name in ("1.21.1", "1.21.1-optimized", "OptiFine 1.21"):
            self.assertIsNone(loaders.of_profile(name))

    def test_an_unfinished_forge_install_is_seen(self) -> None:
        name = "1.21.1-forge-52.1.22"
        self.profile(name, "1.21.1", finished=False)
        self.assertFalse(installer.version_files_complete(name, self.root))
        self.profile(name, "1.21.1")
        self.assertTrue(installer.version_files_complete(name, self.root))
        problems = preflight._forge_problems("forge", name, self.root / "libraries", "1.21.1")
        self.assertEqual(problems, ["Forge itself is missing"])
        folder = self.root / "libraries/net/minecraftforge/forge/1.21.1-52.1.22"
        folder.mkdir(parents=True)
        (folder / "forge-client.jar").write_bytes(jar({"a": "b"}))
        self.assertEqual(preflight._forge_problems("forge", name, self.root / "libraries", "1.21.1"), [])
        built = self.root / "libraries/net/minecraft/client/1.21.1-2024/client-srg.jar"
        built.parent.mkdir(parents=True)
        built.write_bytes(b"cut off")
        self.assertIn("client-srg.jar", preflight._forge_problems("forge", name, self.root / "libraries", "1.21.1")[0])

    def test_repair_runs_the_same_loader_again(self) -> None:
        self.profile("neoforge-21.1.268", "1.21.1")
        with patch.object(installer, "install_loader", return_value="neoforge-21.1.268") as again, \
                patch.object(preflight, "integrity_problems", return_value=[]):
            repair._repair_loader("1.21.1", "neoforge", "neoforge-21.1.268", self.root, None, None)
        self.assertEqual(again.call_args.args[:2], ("neoforge", "1.21.1"))
        self.assertEqual(again.call_args.kwargs["loader_version"], "21.1.268")

    # -- Java --------------------------------------------------------------------

    def java(self, name: str) -> str:
        path = Path(installer.mll.runtime.get_executable_path(name, str(self.root)) or
                    self.root / "runtime" / name / "windows-x64" / name / "bin" / "java.exe")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        return str(path)

    def test_a_java_that_is_wrong_for_the_version_is_passed_over(self) -> None:
        for version, component, major in (("1.21.1", "java-runtime-delta", 21), ("1.12.2", "jre-legacy", 8)):
            folder = self.root / "versions" / version
            folder.mkdir(parents=True)
            (folder / f"{version}.json").write_text(json.dumps({"id": version, "javaVersion": {"component": component, "majorVersion": major}}))

        def find(version: str) -> str | None:
            with patch.object(installer.shutil, "which", return_value=None), patch.dict(installer.os.environ, JAVA_HOME=""):
                return installer.find_java_executable(self.root, version)

        old = self.java("jre-legacy")
        self.assertEqual((find("1.21.1"), find("1.12.2")), (None, old), "Java 8 can't run 1.21.1")
        Path(old).unlink()
        new = self.java("java-runtime-delta")
        self.assertEqual((find("1.21.1"), find("1.12.2")), (new, None), "old Forge can't run on Java 21")
        newest = self.java("java-runtime-epsilon")
        Path(new).unlink()
        self.assertEqual(find("1.21.1"), newest, "newer than needed is fine")
        home = self.root / "jdk"
        (home / "bin").mkdir(parents=True)
        (home / "bin" / "java.exe").write_bytes(b"")
        with patch.object(installer.shutil, "which", return_value=str(home / "bin" / "java.exe")):
            for said, fits in (('JAVA_VERSION="1.8.0_51"', True), ('JAVA_VERSION="17.0.1"', False), ("", True)):
                (home / "release").write_text(said)
                self.assertEqual(bool(installer.find_java_executable(self.root, "1.12.2")), fits, said)

    # -- choosing a loader -------------------------------------------------------

    def test_which_loaders_and_which_number(self) -> None:
        fake = {"fabric": FakeLoader({"1.21.1": ["0.20.1"], "26.4": ["0.20.1"]}), "quilt": FakeLoader({"1.21.1": ["0.30.2"]}),
                "forge": FakeLoader({"1.21.1": ["52.1.2", "52.1.22", "52.0.9"], "1.7.10": ["10.13.4.1614-1.7.10"], "1.6.4": ["9.1"]}),
                "neoforge": FakeLoader({"1.21.1": ["21.1.9-beta", "21.1.8"], "1.26.4": ["26.4.1"]})}
        with patch.object(loaders.mll.mod_loader, "get_mod_loader", side_effect=fake.__getitem__):
            self.assertEqual(loaders.supporting("1.21.1"), ["fabric", "quilt", "forge", "neoforge"])
            self.assertEqual((loaders.supporting("26.4"), loaders.supporting("1.6.4")), (["fabric"], []))
            self.assertEqual((loaders.newest("forge", "1.21.1"), loaders.newest("neoforge", "1.21.1")), ("52.1.22", "21.1.8"))
            self.assertIsNone(loaders.newest("quilt", "26.4"))
            with patch.object(installer, "find_java_executable", return_value="java"), self.assertRaisesRegex(installer.InstallError, "does not support"):
                installer.install_loader("forge", "1.6.4", self.root)
            self.assertEqual(loaders.listed("forge", "1.7.10", "10.13.4.1614"), "10.13.4.1614-1.7.10")
            self.assertEqual(loaders.for_pack("forge", "1.7.10", "10.13.4.1614-1.7.10"), "10.13.4.1614")
            self.assertEqual(loaders.listed("forge", "1.21.1", "52.1.2"), "52.1.2")
            fake["fabric"].is_minecraft_version_supported = Mock(side_effect=OSError("down"))
            self.assertEqual(loaders.supporting("1.21.1"), ["quilt", "forge", "neoforge"], "one site down hides only its own")
        with patch.object(loaders.mll.mod_loader, "get_mod_loader", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                loaders.supporting("1.21.1")

    def test_only_known_loaders_and_plain_numbers_are_installed(self) -> None:
        with patch.object(installer.mll.mod_loader, "get_mod_loader", side_effect=AssertionError("asked")):
            for kind, number in (("liteloader", None), ("forge", "../../x"), ("forge", "1/2"), ("quilt", "a b"), ("vanilla", None)):
                with self.assertRaises(installer.InstallError):
                    installer.install_loader(kind, "1.21.1", self.root, number)

    # -- Modrinth --------------------------------------------------------------

    def test_modrinth_is_asked_for_the_right_loader(self) -> None:
        def build(number: str, *kinds: str) -> dict:
            return {"id": number, "project_id": "P", "version_number": number, "version_type": "release", "game_versions": ["1.21.1"],
                    "loaders": list(kinds), "date_published": number, "dependencies": [],
                    "files": [{"url": f"https://cdn.modrinth.com/{number}.jar", "filename": f"{number}.jar", "primary": True, "hashes": {}, "size": 1}]}
        everything = [build("1", "fabric"), build("2", "neoforge"), build("3", "forge"), build("0", "quilt")]
        with patch.object(mods, "_api_get", return_value=everything) as asked:
            for kind, expected in (("fabric", "1.jar"), ("quilt", "1.jar"), ("neoforge", "2.jar"), ("forge", "3.jar")):
                self.assertEqual(mods.resolve_version("P", "1.21.1", loader=kind, project_type="mod").filename, expected)
            self.assertEqual(json.loads(asked.call_args_list[1].args[1]["loaders"]), ["quilt", "fabric"])
        with patch.object(mods, "_api_get", return_value={"hits": [], "total_hits": 0}) as asked:
            mods.search_page("lamp", "1.21.1", "quilt", "mod")
            self.assertIn(["categories:quilt", "categories:fabric"], json.loads(asked.call_args.args[1]["facets"]))

    # -- instances and modpacks -------------------------------------------------

    def pack(self, needs: dict[str, str]) -> Path:
        path = self.root / "a.mrpack"
        path.write_bytes(jar({mrpack.INDEX_NAME: {
            "formatVersion": 1, "game": "minecraft", "name": "Cozy", "versionId": "1", "files": [], "dependencies": needs}}))
        return path

    def test_packs_for_every_loader(self) -> None:
        for kind, key in loaders.PACK_KEYS.items():
            index = mrpack.read_pack(self.pack({"minecraft": "1.21.1", key: "21.1.8"}))
            self.assertEqual((index.loader, index.loader_version), (kind, "21.1.8"))
        for needs in ({"minecraft": "1.21.1", "liteloader": "1"}, {"minecraft": "1.21.1", "forge": "../x"},
                      {"minecraft": "1.21.1", "forge": "1", "neoforge": "2"}):
            with self.assertRaises(mrpack.PackError):
                mrpack.read_pack(self.pack(needs))
        path = self.pack({"minecraft": "1.21.1", "neoforge": "21.1.8"})
        with patch.object(loaders, "supports", return_value=False), self.assertRaises(mrpack.UnsupportedPack):
            mrpack.install_pack(path, self.root / "game")
        self.assertFalse((self.root / "game").exists(), "refused before anything is made")
        with patch.object(loaders, "supports", return_value=True), patch.object(mrpack, "install_version"), \
                patch.object(mrpack, "install_loader", return_value="neoforge-21.1.8") as install:
            made = mrpack.install_pack(path, self.root / "game")
        self.assertEqual((install.call_args.args[0], install.call_args.kwargs["loader_version"]), ("neoforge", "21.1.8"))
        again = mrpack.read_pack_instance(made.directory)
        self.assertEqual((again.loader, again.loader_version, again.version_id_to_launch), ("neoforge", "21.1.8", "neoforge-21.1.8"))

    def test_instances_for_every_loader(self) -> None:
        for kind in loaders.NAMES:
            item = instances.create(self.root, f"My {kind}", "1.21.1", kind)
            self.assertEqual(instances.get(self.root, item.variant).loader, kind)
        with self.assertRaises(instances.InstanceError):
            instances.create(self.root, "Odd", "1.21.1", "liteloader")
        self.profile("neoforge-21.1.268", "1.21.1")
        self.assertEqual(item.profile_id(self.root), "neoforge-21.1.268")
        source = instances.Source(self.root, item.directory, "My neoforge", "1.21.1", "neoforge", False, "21.1.268")
        index = mrpack.read_pack(instances.export_pack(source))
        self.assertEqual((index.loader, index.loader_version), ("neoforge", "21.1.268"))
        copy = instances.create(self.root, "Copy", "1.21.1", "neoforge", source)
        self.assertEqual((copy.pinned, copy.profile_id(self.root)), ("21.1.268", "neoforge-21.1.268"))

    def test_an_imported_old_forge_is_found_again(self) -> None:
        """Prism and CurseForge leave out the Minecraft version that Forge's own number ends with."""
        self.profile("1.7.10-forge-10.13.4.1614-1.7.10", "1.7.10")
        for number in ("10.13.4.1614", "10.13.4.1614-1.7.10"):
            item = instances.create(self.root, f"Old {number}", "1.7.10", "forge", pinned=number)
            self.assertEqual(item.profile_id(self.root), "1.7.10-forge-10.13.4.1614-1.7.10")
        other = instances.create(self.root, "Other", "1.7.10", "forge", pinned="10.13.4.1558")
        self.assertIsNone(other.profile_id(self.root))

    def test_a_shared_list_names_its_loader(self) -> None:
        text = modshare.write(modshare.ModList("1.7.10", "forge", "10.13.4.1614", ("AAAAAAAA",)))
        self.assertEqual(modshare.read(text).loader, "forge")


if __name__ == "__main__":
    unittest.main()
