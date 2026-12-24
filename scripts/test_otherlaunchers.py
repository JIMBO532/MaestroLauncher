"""Importing from Prism Launcher, MultiMC and CurseForge. Folders are made up; the file formats follow
those launchers' own source and public instances."""

from __future__ import annotations

import io
import json
import msvcrt
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import icons, installer, instances, otherlaunchers as other, profiles, transfer  # noqa: E402
from core.instances import InstanceError  # noqa: E402


def picture() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(out, format="PNG")
    return out.getvalue()


class Launchers(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="maestro-launchers-")))
        self.game, self.data = self.root / "game", self.root / "data"

    def put(self, path: str, data: bytes | str = b"x") -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode() if isinstance(data, str) else data)
        return target

    def prism(self, name: str = "One", config: str = "", parts: list | None = None, home: str = "Prism/instances", inner: str = "minecraft") -> Path:
        self.put(f"{home}/{name}/instance.cfg", config or f"[General]\nConfigVersion=1.3\nname={name}\n")
        self.put(f"{home}/{name}/mmc-pack.json", json.dumps({"formatVersion": 1, "components": parts or [
            {"uid": "org.lwjgl3", "version": "3.3.3", "dependencyOnly": True}, {"uid": "net.minecraft", "version": "1.21.1", "important": True},
            {"uid": "net.fabricmc.intermediary", "version": "1.21.1", "dependencyOnly": True},
            {"uid": "net.fabricmc.fabric-loader", "version": "0.16.9"}]}))
        (self.root / home / name / inner).mkdir(exist_ok=True)
        return self.root / home / name

    def curse(self, name: str, data: dict) -> Path:
        return self.put(f"cf/Instances/{name}/minecraftinstance.json", json.dumps({"name": name, "gameVersion": "1.20.1", **data})).parent

    def content(self, base: str) -> None:
        for path in ("mods/a.jar", "mods/b.jar.disabled", "mods/.index/a.pw.toml", "config/a.json", "config/ias.json", "config/my_accounts.json",
                     "saves/Home/level.dat", "saves/Home/session.lock", "saves/Home/region/r.mca", "resourcepacks/P.zip", "shaderpacks/S.zip",
                     "kubejs/x.js", "options.txt", "servers.dat", "logs/latest.log", "launcher_accounts.json", "accounts.json"):
            self.put(f"{base}/{path}", path)

    CARRIED = {"mods/a.jar", "mods/b.jar.disabled", "config/a.json", "saves/Home/level.dat", "saves/Home/region/r.mca",
               "resourcepacks/P.zip", "shaderpacks/S.zip", "kubejs/x.js", "options.txt", "servers.dat"}

    def files(self, folder: Path) -> set[str]:
        return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()} - {instances.MARKER}

    def test_prism_in_full(self) -> None:
        self.put("Prism/prismlauncher.cfg", "[General]\nConfigVersion=1.3\nInstanceDir=instances\nIconsDir=icons\n")
        self.put("Prism/icons/castle.png", picture())
        self.put("Prism/accounts.json", "secret")
        folder = self.prism("One", '[General]\nConfigVersion=1.3\nname="K\\x3b1\\x3c3, one"\niconKey=castle\nOverrideMemory=true\nMaxMemAlloc=6144\n[UI]\nname=no\n')
        self.content("Prism/instances/One/minecraft")
        before = {path: path.read_bytes() for path in (self.root / "Prism").rglob("*") if path.is_file()}
        found, = other.look(self.root / "Prism")
        self.assertEqual((found.launcher, found.name, found.version, found.loader, found.pinned, found.memory_mb, found.problem),
                         ("Prism Launcher", "K\u03b1\u03c3, one", "1.21.1", "fabric", "0.16.9", 6144, ""))
        self.assertEqual((found.mods, found.worlds, found.altered, found.left_out), (2, 1, False, ()))
        item = other.bring(self.game, self.data, found)
        self.assertEqual(self.files(item.directory), self.CARRIED | {icons.NAME, icons.SHORTCUT_NAME})
        self.assertEqual((item.name, item.loader, item.pinned), (found.name, "fabric", "0.16.9"))
        self.assertEqual(profiles.settings(self.data, self.game, item.version, item.variant)["memoryMb"], 6144)
        self.assertEqual({path: path.read_bytes() for path in (self.root / "Prism").rglob("*") if path.is_file()}, before)
        self.assertEqual(other.bring(self.game, self.data, found).name, found.name + " 2")
        # The launcher's folder, its instances folder and the instance itself all lead to the same.
        for place in (folder.parent, folder):
            self.assertEqual(other.look(place), [found])

    def test_multimc_differs(self) -> None:
        self.put("MultiMC/multimc.cfg", "InstanceDir=packs\n")
        self.prism("Two", "InstanceType=OneSix\nname=A \\#1 \\\\ pack\nMaxMemAlloc=9999\n", home="MultiMC/packs", inner=".minecraft")
        self.put("MultiMC/packs/Two/minecraft/mods/wrong.jar")
        self.put("MultiMC/packs/Two/.minecraft/mods/right.jar")
        found, = other.look(self.root / "MultiMC")
        self.assertEqual((found.launcher, found.name, found.game.name, found.memory_mb), ("MultiMC", "A #1 \\ pack", ".minecraft", 0))
        self.prism("Both")
        self.put("Prism/instances/Both/.minecraft/mods/wrong.jar")
        self.assertEqual(other.look(self.root / "Prism")[0].game.name, "minecraft")

    def test_more_instance_folders(self) -> None:
        self.prism("Far", home="elsewhere")
        self.put("Prism/prismlauncher.cfg", "[General]\nConfigVersion=1.3\nInstanceDir=instances\nAdditionalInstanceDirs="
                 + '"' + json.dumps([(self.root / "elsewhere").as_posix()]).replace('"', '\\"') + '"\n')
        self.prism("Near")
        self.assertEqual([found.name for found in other.look(self.root / "Prism")], ["Near", "Far"])

    def test_curseforge_loaders(self) -> None:
        for number, (loader, version, expected) in enumerate((
            ({"name": "forge-47.2.0"}, "1.20.1", ("forge", "47.2.0")), ({"name": "fabric-0.16.9-1.21.1"}, "1.21.1", ("fabric", "0.16.9")),
            ({"name": "quilt-0.26.0-1.20.1"}, "1.20.1", ("quilt", "0.26.0")), ({"name": "neoforge-21.1.72"}, "1.21.1", ("neoforge", "21.1.72")),
            ({"Name": "forge-10.13.4.1614"}, "1.7.10", ("forge", "10.13.4.1614")), (None, "1.21.1", ("vanilla", None)),
        )):
            with self.subTest(loader):
                folder = self.curse(f"c{number}", {"baseModLoader": loader, "gameVersion": version})
                found, = other.look(folder)
                self.assertEqual((found.launcher, found.loader, found.pinned, found.version, found.problem), ("CurseForge", *expected, version, ""))

    def test_curseforge_in_full(self) -> None:
        icon = self.put("somewhere/i.png", picture())
        self.curse("Pack", {"baseModLoader": {"name": "forge-47.2.0"}, "isMemoryOverride": True, "allocatedMemory": 5000, "profileImagePath": str(icon)})
        self.curse("Quiet", {"allocatedMemory": 5000, "isMemoryOverride": False, "profileImagePath": "\\\\server\\share\\i.png"})
        self.content("cf/Instances/Pack")
        pack, quiet = other.look(self.root / "cf")
        self.assertEqual((pack.memory_mb, pack.icon, quiet.memory_mb, quiet.icon), (5000, icon, 0, None))
        item = other.bring(self.game, self.data, pack)
        self.assertEqual(self.files(item.directory), self.CARRIED | {icons.NAME, icons.SHORTCUT_NAME})

    def test_what_cannot_come(self) -> None:
        self.curse("lite", {"baseModLoader": {"name": "liteloader-1.12.2"}})
        self.curse("nameless", {"isVanilla": False})
        self.curse("neo", {"baseModLoader": {"name": "neoforge-1.20.1-47.1.106"}})
        self.curse("old", {"gameVersion": "b1.7.3"})
        self.curse("path", {"gameVersion": "1/../../x"})
        self.put("cf/Instances/broken/minecraftinstance.json", "[1")
        self.put("cf/Instances/list/minecraftinstance.json", "[1]")
        self.put("cf/Instances/nopack/instance.cfg", "name=Old\n")
        found = other.look(self.root / "cf")
        self.assertEqual(len(found), 8)
        for item in found:
            with self.subTest(item.folder.name):
                self.assertTrue(item.problem)
                with self.assertRaises(InstanceError):
                    other.bring(self.game, self.data, item)
        self.assertEqual(instances.list_instances(self.game), [])

    def test_odd_values_spoil_nothing(self) -> None:
        self.curse("fine", {})
        self.put("cf/Instances/much/minecraftinstance.json", '{"gameVersion":"1.20.1","isMemoryOverride":true,"allocatedMemory":1e999}')
        self.curse("more", {"isMemoryOverride": True, "allocatedMemory": 10 ** 25})
        found = other.look(self.root / "cf")
        self.assertEqual([(item.memory_mb, item.problem) for item in found], [(0, "")] * 3)
        for version in (1, ["1"], {"a": 1}, None):
            self.prism(parts=[{"uid": "net.minecraft", "version": version}])
            item, = other.look(self.root / "Prism")
            self.assertTrue(item.problem and isinstance(item.version, str))

    def test_an_emoji_in_the_name(self) -> None:
        self.prism(config='[General]\nConfigVersion=1.3\nname="Fun \\xd83d\\xde00 \\xd83d"\n')
        found, = other.look(self.root / "Prism")
        self.assertEqual(found.name, "Fun \U0001f600 \ufffd")
        self.assertIn("Fun", other.bring(self.game, self.data, found).name)

    def test_one_that_was_never_started(self) -> None:
        folder = self.prism()
        (folder / "minecraft").rmdir()
        found, = other.look(self.root / "Prism")
        self.assertEqual(other.bring(self.game, self.data, found).version, "1.21.1")

    def test_paths_longer_than_windows_likes(self) -> None:
        self.prism()
        self.put("Prism/instances/One/minecraft/config/a.json")
        found, = other.look(self.root / "Prism")
        opened, real = [], Path.open

        def spy(path, *args, **kwargs):
            opened.append(str(path))
            return real(path, *args, **kwargs)
        with patch.object(Path, "open", spy):
            other.bring(self.game, self.data, found)
        self.assertEqual([path[:4] for path in opened if path.endswith("a.json")], ["\\\\?\\"] * 2)

    def test_changes_to_minecraft_are_said(self) -> None:
        self.prism(parts=[{"uid": "net.minecraft", "version": "1.8.9"}, {"uid": "org.multimc.jarmod.x"}, {"uid": "net.minecraftforge", "version": "1", "disabled": True}])
        found, = other.look(self.root / "Prism")
        self.assertEqual((found.altered, found.loader), (True, "vanilla"))

    def test_links_are_named_not_followed(self) -> None:
        self.prism()
        self.put("far/World/level.dat")
        installer._make_directory_link(self.root / "Prism/instances/One/minecraft/saves", self.root / "far")
        found, = other.look(self.root / "Prism")
        self.assertEqual((found.left_out, found.worlds), (("saves",), 0))
        self.assertFalse((other.bring(self.game, self.data, found).directory / "saves").exists())

    def test_cancel_full_drive_and_an_open_world_leave_nothing(self) -> None:
        self.prism()
        self.content("Prism/instances/One/minecraft")
        found, = other.look(self.root / "Prism")
        stop = threading.Event()
        with self.assertRaises(transfer.TransferCancelled):
            other.bring(self.game, self.data, found, lambda progress: stop.set(), stop)
        with patch.object(transfer, "copy", side_effect=OSError(28, "full")), self.assertRaisesRegex(InstanceError, "full"):
            other.bring(self.game, self.data, found)
        lock = found.game / "saves/Home/session.lock"
        with lock.open("r+b") as handle:  # What Minecraft does while a world is open.
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 8)
            with self.assertRaisesRegex(InstanceError, "Close Minecraft"):
                other.bring(self.game, self.data, found)
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 8)

        def change(*args) -> None:
            self.put("Prism/instances/One/minecraft/config/new.json")
        real = transfer.copy
        with patch.object(transfer, "copy", lambda *args: (real(*args), change())), self.assertRaisesRegex(InstanceError, "changed"):
            other.bring(self.game, self.data, found)
        self.assertEqual(list((self.game / installer.INSTANCES_DIRNAME).iterdir()), [])

    def test_the_usual_places(self) -> None:
        self.prism("One", home="Roaming/PrismLauncher/instances")
        self.curse("Pack", {})
        (self.root / "home").mkdir()
        with patch.dict(os.environ, APPDATA=str(self.root / "Roaming")), patch.object(Path, "home", return_value=self.root / "home"):
            self.assertEqual([found.name for found in other.find()], ["One"])
        self.assertEqual(other.look(self.root / "home"), [])
        self.assertEqual(other.look(self.root / "nowhere"), [])

    def test_names(self) -> None:
        self.assertEqual(instances.free_name(self.game, "a\n\tb\u200b" + "x" * 80), ("a b " + "x" * 80)[:48])
        self.assertEqual(instances.free_name(self.game, "\u200b"), "Instance")
        instances.create(self.game, "y" * 48, "1.21.1", "vanilla")
        self.assertEqual(instances.free_name(self.game, "Y" * 60), "Y" * 46 + " 2")


if __name__ == "__main__":
    unittest.main()
