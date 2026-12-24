"""A modpack moves to its new version; worlds, settings and the player's own mods stay.

Run with python -B scripts/test_packupdate.py. No internet, no game, nothing in the real Recycle Bin.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import disk, mrpack, packupdate, profiles, servers  # noqa: E402
from core.installer import InstallError  # noqa: E402
from core.modmanager import ModManagerCancelled  # noqa: E402
from fake_modrinth import jar  # noqa: E402


class Killed(BaseException):
    """The launcher was ended in Task Manager."""


def bin_it(path: Path) -> bool:
    shutil.rmtree(path, ignore_errors=True)
    return True


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-packs-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.game = self.root / "game"
        self.web: dict[str, bytes] = {}
        self.fetched: list[str] = []

        def download(file, destination: Path, stop) -> None:
            if stop.is_set():
                raise ModManagerCancelled("Cancelled.")
            self.fetched.append(file.path)
            if file.path not in self.web:
                raise mrpack.PackUnavailable(f"Couldn't download '{file.path}'.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self.web[file.path])

        self.enterContext(patch.object(mrpack, "_download_one", download))
        self.enterContext(patch.object(disk, "recycle", side_effect=bin_it))
        self.loader = []
        for module in (mrpack, packupdate):
            self.enterContext(patch.object(module, "install_version"))
            self.enterContext(patch.object(
                module, "install_loader", side_effect=lambda _kind, game, *_a, loader_version, **_k: f"fabric-loader-{loader_version}-{game}"))

        self.one = self.pack("1.0", {
            "mods/sodium-1.jar": jar("sodium", "1"), "mods/lithium-1.jar": jar("lithium", "1"),
            "mods/gone-1.jar": jar("gone", "1"), "mods/same-1.jar": jar("same", "1"), "mods/unwanted-1.jar": jar("unwanted", "1"),
        }, {
            "options.txt": b"fov:70", "config/plain.toml": b"a=1", "config/tuned.toml": b"b=1", "config/old.toml": b"c=1",
            "saves/Demo/level.dat": b"demo",
        })
        self.two = self.pack("2.0", {
            "mods/sodium-2.jar": jar("sodium", "2"), "mods/lithium-2.jar": jar("lithium", "2"), "mods/same-1.jar": jar("same", "1"),
            "mods/fresh-1.jar": jar("fresh", "1"), "mods/added-9.jar": jar("added", "9"), "mods/unwanted-2.jar": jar("unwanted", "2"),
        }, {
            "options.txt": b"fov:80", "config/plain.toml": b"a=2", "config/tuned.toml": b"b=2", "config/new.toml": b"d=2",
            "saves/Demo/level.dat": b"a newer demo",
        }, minecraft="1.21.4")
        self.installed = mrpack.install_pack(self.one, self.game, slug="example")
        self.folder = self.installed.directory
        self.fetched.clear()

    def pack(self, version: str, files: dict[str, bytes], overrides: dict[str, bytes], minecraft: str = "1.21.1", optional=()) -> Path:
        self.web.update(files)
        path = self.root / f"{version}.mrpack"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(mrpack.INDEX_NAME, json.dumps({
                "formatVersion": 1, "game": "minecraft", "versionId": version, "name": "Example",
                "dependencies": {"minecraft": minecraft, "fabric-loader": "0.16.0"},
                "files": [{"path": name, "downloads": [f"https://cdn.modrinth.com/{name}"], "fileSize": len(content),
                           "env": {"client": "optional" if name in optional else "required", "server": "optional"},
                           "hashes": {"sha1": hashlib.sha1(content).hexdigest(), "sha512": hashlib.sha512(content).hexdigest()}}
                          for name, content in files.items()],
            }))
            for name, content in overrides.items():
                archive.writestr("overrides/" + name, content)
        return path

    def write(self, name: str, content: bytes) -> None:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def state(self) -> dict[str, bytes]:
        return {p.relative_to(self.folder).as_posix(): p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}

    def mods(self) -> set[str]:
        return {p.name for p in (self.folder / "mods").iterdir()}

    def play(self) -> None:
        """What someone does between two versions of a pack."""
        self.write("saves/Demo/level.dat", b"played")
        self.write("saves/Mine/level.dat", b"mine")
        self.write("options.txt", b"fov:110")
        self.write("config/tuned.toml", b"b=99")
        self.write("config/mine.toml", b"mine")
        self.write("mods/extra-1.jar", jar("extra", "1"))
        self.write("mods/added-1.jar", jar("added", "1"))
        self.write("screenshots/a.png", b"png")
        (self.folder / "mods/lithium-1.jar").rename(self.folder / "mods/lithium-1.jar.disabled")
        (self.folder / "mods/unwanted-1.jar").unlink()

    def update(self, path: Path = None, **options) -> packupdate.Report:
        return packupdate.update_pack(mrpack.read_pack_instance(self.folder), path or self.two, self.game, **options)

    def version(self, number: str, day: int) -> mrpack.PackVersion:
        return mrpack.PackVersion("P", f"v{number}", f"{number}.0", "", "release", False, f"2026-01-{day:02d}T00:00:00Z", ("1.21.1",),
                                  ("fabric",), f"{number}.mrpack", "https://cdn.modrinth.com/x", "", "", 0)


class PackUpdates(Base):
    def test_what_is_the_packs_moves_on_and_what_is_yours_stays(self) -> None:
        self.play()
        report = self.update(version_id="v2")
        self.assertEqual(self.mods(), {"sodium-2.jar", "lithium-2.jar.disabled", "same-1.jar", "fresh-1.jar", "added-9.jar", "extra-1.jar"})
        state = self.state()
        self.assertEqual({name: state[name] for name in state if not name.startswith(("mods/", "maestro-"))}, {
            "saves/Demo/level.dat": b"played", "saves/Mine/level.dat": b"mine", "options.txt": b"fov:110", "screenshots/a.png": b"png",
            "config/plain.toml": b"a=2", "config/tuned.toml": b"b=99", "config/mine.toml": b"mine", "config/new.toml": b"d=2"})
        self.assertEqual(sorted(report.kept), ["config/tuned.toml", "options.txt"])
        self.assertEqual(report.replaced, ["added-1.jar"])
        self.assertEqual((report.pack.pack_version, report.pack.minecraft_version, report.pack.version_id_to_launch, report.pack.slug),
                         ("2.0", "1.21.4", "fabric-loader-0.16.0-1.21.4", "example"))
        self.assertNotIn("mods/same-1.jar", self.fetched, "a file that is there is not downloaded again")
        self.assertFalse((self.folder / packupdate.WORK).exists())

    def test_a_name_in_other_letters_is_the_same_file(self) -> None:
        """Windows has one file for both names; the mod was put in and taken out again as the old one."""
        for content in (jar("sodium", "1"), jar("sodium", "3")):
            path = self.pack("3.0", {"mods/Sodium-1.jar": content}, {})
            self.assertEqual(self.update(path).replaced, [])
            self.assertEqual({name.lower() for name in self.mods() if "odium" in name}, {"sodium-1.jar"})
            self.assertEqual((self.folder / "mods" / "sodium-1.jar").read_bytes(), content)
            shutil.rmtree(self.folder)
            self.installed = mrpack.install_pack(self.one, self.game, slug="example")

    def test_your_own_jar_under_the_packs_name_is_mentioned(self) -> None:
        self.write("mods/sodium-1.jar", jar("sodium", "1-mine"))
        self.assertEqual(self.update().replaced, ["sodium-1.jar"])

    def test_there_and_back_again(self) -> None:
        self.play()
        self.update()
        first = self.mods()
        self.update()
        self.assertEqual(self.mods(), first, "the same version again changes nothing")
        self.update(self.one)
        self.assertEqual(self.mods(), {"sodium-1.jar", "lithium-1.jar.disabled", "same-1.jar", "gone-1.jar", "extra-1.jar"})
        self.assertEqual(self.state()["saves/Mine/level.dat"], b"mine")

    def test_a_failure_anywhere_changes_nothing(self) -> None:
        self.play()
        before = self.state()
        content = self.web.pop("mods/fresh-1.jar")
        with self.assertRaises(mrpack.PackUnavailable):
            self.update()
        self.assertEqual(self.state(), before)
        self.web["mods/fresh-1.jar"] = content
        with patch.object(packupdate, "install_version", side_effect=InstallError("no internet")), self.assertRaises(mrpack.PackError) as caught:
            self.update()
        self.assertIn("installing the game failed. no internet", str(caught.exception))
        self.assertEqual(self.state(), before)
        cancel = threading.Event()
        with self.assertRaises(mrpack.PackCancelled):
            self.update(cancel_event=cancel, on_progress=lambda p: cancel.set() if "Copying" in p.status else None)
        self.assertEqual(self.state(), before)
        broken = self.root / "broken.mrpack"
        broken.write_bytes(self.two.read_bytes()[:-400])
        with self.assertRaises(mrpack.PackError):
            self.update(broken)
        self.assertEqual(self.state(), before)

    def test_any_move_can_fail_or_be_the_last_thing_that_happens(self) -> None:
        self.play()
        before, home = self.state(), self.root / "before"
        shutil.copytree(self.folder, home)
        real, total = os.rename, []
        with patch.object(os, "rename", lambda *a: (total.append(1), real(*a))):
            self.update()
        self.assertGreater(len(total), 12)
        for stop in range(1, len(total) + 1):
            for error in (OSError(28, "No space left on device"), Killed()):
                with self.subTest(stop=stop, error=type(error).__name__):
                    shutil.rmtree(self.folder)
                    shutil.copytree(home, self.folder)
                    moves = 0

                    def rename(source, target):
                        nonlocal moves
                        moves += 1
                        if moves == stop or (moves > stop and isinstance(error, Killed)):
                            raise error
                        real(source, target)

                    with patch.object(os, "rename", rename), self.assertRaises((mrpack.PackError, Killed)):
                        self.update()
                    # Killed: the next start reads the pack, and that puts it right.
                    self.assertEqual(mrpack.list_packs(self.game)[0].pack_version, "1.0")
                    self.assertEqual(self.state(), before)

    @unittest.skipUnless(os.name == "nt", "Windows locks open files")
    def test_a_loader_that_cannot_be_installed_is_refused_first(self) -> None:
        with patch.object(mrpack, "check_loader", side_effect=mrpack.UnsupportedPack("can't install yet")), self.assertRaises(mrpack.PackError):
            self.update()
        self.assertEqual(self.fetched, [], "before anything is downloaded")

    def test_a_version_that_was_taken_down(self) -> None:
        """When it was installed is written in this PC's time, Modrinth's in UTC."""
        made = calendar.timegm((2026, 1, 5, 12, 0, 0))
        pack = replace(self.installed, project_id="P", version_id="gone", installed_at=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(made)))
        listed = [replace(self.version("3", 5), date_published="2026-01-05T12:30:00Z"), replace(self.version("2", 5), date_published="2026-01-05T11:30:00Z")]
        with patch.object(mrpack, "list_pack_versions", return_value=listed):
            self.assertEqual([item.version_id for item in packupdate.newer_versions(pack)], ["v3"])

    def test_a_mod_in_use(self) -> None:
        before = self.state()
        with open(self.folder / "mods/sodium-1.jar", "rb"), self.assertRaises(mrpack.PackError) as caught:
            self.update()
        self.assertIn("is as it was", str(caught.exception))
        self.assertEqual(self.state(), before)

    def test_optional_mods_left_out_stay_left_out(self) -> None:
        files = {"mods/base-1.jar": jar("base"), "mods/extra-7.jar": jar("extra7")}
        first = self.pack("1.0-o", files, {}, optional=("mods/extra-7.jar",))
        self.folder = mrpack.install_pack(first, self.game, include_optional=False, slug="optional").directory
        second = self.pack("2.0-o", {**files, "mods/more-1.jar": jar("more")}, {}, optional=("mods/extra-7.jar", "mods/more-1.jar"))
        self.update(second)
        self.assertEqual(self.mods(), {"base-1.jar"})

    def older(self) -> None:
        """As an older launcher left it: no list of files, but known to Modrinth."""
        (self.folder / mrpack.FILES_NAME).unlink()
        info = json.loads((self.folder / mrpack.PACK_INFO_NAME).read_text())
        (self.folder / mrpack.PACK_INFO_NAME).write_text(json.dumps({**info, "project_id": "P", "version_id": "v1"}))

    def test_a_pack_from_before_there_was_a_record(self) -> None:
        self.play()
        self.older()
        with patch.object(mrpack, "list_pack_versions", return_value=[self.version("2", 2), self.version("1", 1)]), \
                patch.object(mrpack, "download_pack_version", return_value=self.one) as fetched:
            pack = mrpack.read_pack_instance(self.folder)
            self.assertEqual([v.version_id for v in packupdate.newer_versions(pack)], ["v2"])
            self.update(version_id="v2")
        self.assertEqual(fetched.call_args.args[0].version_id, "v1")
        self.assertTrue({"extra-1.jar", "sodium-2.jar", "lithium-2.jar.disabled"} <= self.mods())
        self.assertFalse({"sodium-1.jar", "gone-1.jar"} & self.mods())
        self.assertEqual(self.state()["config/tuned.toml"], b"b=99")

    def test_when_nobody_knows_whose_files_they_are(self) -> None:
        (self.folder / mrpack.FILES_NAME).unlink()
        before = self.state()
        with self.assertRaises(mrpack.PackError) as caught:
            self.update()
        self.assertIn("Import the new version as its own instance", str(caught.exception))
        self.older() if (self.folder / mrpack.FILES_NAME).exists() else None
        with self.assertRaises(mrpack.PackError):
            packupdate.newer_versions(mrpack.read_pack_instance(self.folder))
        self.assertEqual(self.state(), before)

    def test_a_record_someone_edited(self) -> None:
        record = self.folder / mrpack.FILES_NAME
        data = json.loads(record.read_text())
        outside = self.root / "outside.txt"
        outside.write_bytes(b"safe")
        for bad in ("[]", "", json.dumps({**data, "files": {"../../../outside.txt": {"sha1": hashlib.sha1(b"safe").hexdigest(), "mod": ""}}}),
                    json.dumps({**data, "files": {"a": 5}})):
            record.write_text(bad)
            with self.assertRaises(mrpack.PackError):
                self.update()
        self.assertEqual(outside.read_bytes(), b"safe")


class FromTheLauncher(Base):
    """The same through the launcher's own calls. Only IDs cross from the page."""

    def setUp(self) -> None:
        super().setUp()
        logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
        self.enterContext(patch.dict(os.environ, APPDATA=str(self.root), LOCALAPPDATA=str(self.root)))
        from gui_web import app
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}
        self.variant = "pack:" + self.folder.name
        self.at = "1.21.1", self.variant

    def pushed(self, event: str) -> dict:
        return [call.args[2] for call in self.api._push.call_args_list if call.args[1] == event][-1]

    def test_from_modrinth(self) -> None:
        self.assertEqual(self.api.get_instance_info(*self.at)["modpack"], {"version": "1.0", "online": False})
        self.api.pack_versions(*self.at)
        self.assertIn("Update from file", self.pushed("onPackVersions")["error"])
        info = self.folder / mrpack.PACK_INFO_NAME
        info.write_text(json.dumps({**json.loads(info.read_text()), "project_id": "P", "version_id": "v1"}))
        self.assertFalse(self.api.pack_update(*self.at, "v2")["ok"], "nothing was listed yet")
        with patch.object(mrpack, "list_pack_versions", return_value=[self.version("2", 2), self.version("1", 1)]):
            self.api.pack_versions(*self.at)
        self.assertEqual([item["id"] for item in self.pushed("onPackVersions")["versions"]], ["v2"])
        self.write("options.txt", b"mine")
        with patch.object(mrpack, "download_pack_version", return_value=self.two):
            self.assertTrue(self.api.pack_update(*self.at, "v2")["ok"])
        done = self.pushed("onComplete")
        self.assertEqual((done["ok"], done["entry"]["version"], done["entry"]["variant"]), (True, "1.21.4", self.variant))
        self.assertIn("now version 2.0. Kept 1 settings file you had changed.", done["message"])
        self.assertFalse(self.api._busy)
        self.assertFalse(self.api.pack_update(*self.at, "v2")["ok"], "the pack is not on 1.21.1 any more")

    def test_from_a_file_and_refusals(self) -> None:
        with patch.object(self.api, "packs_pick_file", return_value={"ok": False, "cancelled": True}):
            self.assertTrue(self.api.pack_update(*self.at)["cancelled"])
        before = self.state()
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.folder
        with patch.object(self.api, "packs_pick_file", return_value={"ok": True, "path": str(self.two)}):
            self.api.pack_update(*self.at)
            self.assertIn("Close Minecraft first", self.pushed("onComplete")["error"])
            self.assertEqual(self.state(), before)
            self.api._game = None
            self.api.pack_update(*self.at)
        self.assertTrue(self.pushed("onComplete")["ok"])
        self.assertIn("sodium-2.jar", self.mods())
        self.assertFalse(self.api.pack_versions("1.21.1", "fabric")["ok"])

    def test_your_settings_go_to_the_new_minecraft_with_it(self) -> None:
        data = self.api._x_data_dir()
        profiles.set_memory(data, self.game, *self.at, 6144)
        server = servers.add_server(data, "S", "example.invalid", version="1.21.1", variant=self.variant)
        with patch.object(self.api, "packs_pick_file", return_value={"ok": True, "path": str(self.two)}):
            self.api.pack_update(*self.at)
        version = self.pushed("onComplete")["entry"]["version"]
        self.assertNotEqual(version, "1.21.1")
        self.assertEqual(profiles.settings(data, self.game, version, self.variant)["memoryMb"], 6144)
        self.assertEqual(servers.get_server(data, server.id).version, version)


if __name__ == "__main__":
    unittest.main(verbosity=2)
