"""Offline instance, settings, archive and game lifecycle regressions.

Run with python -B scripts/test_instances.py. Uses only synthetic game folders.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.getLogger("maestro").addHandler(logging.NullHandler())

import core  # noqa: E402
from core import backups, gameoptions, installer, instances, migration, mrpack, profiles, servers, winpath, worlds  # noqa: E402
from core.instances import InstanceError, Source  # noqa: E402
from gui_web import app  # noqa: E402


def put(path: Path, data: bytes = b"example") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="maestro-instances-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=tmp.name, LOCALAPPDATA=tmp.name))
        for name in ("connect", "connect_ex"):
            self.enterContext(patch.object(socket.socket, name, side_effect=AssertionError("network")))
        for name in ("socket.getaddrinfo", "subprocess.Popen", "os.startfile"):
            self.enterContext(patch(name, side_effect=AssertionError("external operation"), create=True))
        self.game, self.data = self.root / "game", self.root / "data"
        self.version = "1.21.1"
        self.item = instances.create(self.game, "Quiet Valley", self.version, "fabric")
        self.folder, self.variant = self.item.directory, self.item.variant
        self.source = Source(self.game, self.folder, self.item.name, self.version, "fabric", False, "0.16.0")
        self.saves = self.folder / "saves"
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()
        self.api._spawn = self.inline

    @staticmethod
    def inline(name: str, fn, *args: object) -> dict:
        fn(*args)
        return {"ok": True}

    def world(self) -> None:
        put(self.saves / "W" / "level.dat", b"nbt")
        put(self.saves / "W" / "region" / "r.0.0.mca", b"blocks")
        put(self.saves / "W" / "session.lock")

    def link(self, path: Path, target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        installer._make_directory_link(path, target)
        self.assertTrue(installer._is_link_to(path, target))


# Runs in its own process: a policy, once on, stays on until the process ends.
GUARDED = """
import ctypes, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core import installer, winpath
flags = ctypes.c_uint32(1)
if not ctypes.windll.kernel32.SetProcessMitigationPolicy(16, ctypes.byref(flags), ctypes.c_size_t(4)):
    sys.exit(3)
assert winpath.redirection_guarded()
game, instance = Path(sys.argv[2]), Path(sys.argv[3])
probe = game / "probe"
installer._make_directory_link(probe, game / "maestro-shared")
try:
    os.listdir(probe)
    sys.exit(3)
except OSError as error:
    assert error.winerror == 448, error
try:
    installer.link_shared_data(instance, game)
except installer.InstallError as error:
    assert str(error) == winpath.LINKS_BLOCKED, error
else:
    sys.exit("not refused")
"""
_POPEN = subprocess.Popen


class Folders(Fixture):
    def _linked_saves(self, foreign: bool = False) -> tuple[Path, Path]:
        instance = installer.variant_instance("26.3", "optimized", self.game)
        link = instance / "saves"
        target = self.game / "maestro-shared" / "saves"
        put(target / "World" / "level.dat", b"original")
        self.link(link, self.root / "other" if foreign else target)
        return link, target

    def _blocked_saves(self, foreign: bool = False) -> tuple[Path, Path]:
        link, target = self._linked_saves(foreign)
        realpath = os.path.realpath
        original = link.lstat()

        def blocked(path, *args, **kwargs):
            if Path(path) == link and link.lstat().st_ino == original.st_ino:
                error = OSError("Untrusted mount point")
                error.winerror = 448
                raise error
            return realpath(path, *args, **kwargs)

        self.enterContext(patch.object(os.path, "realpath", blocked))
        return link, target

    def test_untrusted_shared_link_rebuilt_once(self) -> None:
        link, target = self._blocked_saves()
        notes = installer.link_shared_data(link.parent, self.game)
        self.assertTrue(any("Repaired the saves link" in note for note in notes))
        self.assertTrue(link.samefile(target))
        self.assertEqual((link / "World" / "level.dat").read_bytes(), b"original")
        installer.link_shared_data(link.parent, self.game)
        self.assertEqual(len(list(link.parent.glob("saves.maestro-moved-*"))), 1)

    def test_blocked_unrelated_link_stays_in_place(self) -> None:
        link, target = self._blocked_saves(foreign=True)
        with self.assertRaisesRegex(installer.InstallError, "448"):
            installer.link_shared_data(link.parent, self.game)
        self.assertTrue(link.samefile(self.root / "other"))
        self.assertEqual((target / "World" / "level.dat").read_bytes(), b"original")

    def test_blocked_link_repair_failure_preserves_original(self) -> None:
        link, target = self._blocked_saves()
        with patch.object(installer, "_make_directory_link", side_effect=PermissionError()):
            with self.assertRaisesRegex(installer.InstallError, "448"):
                installer.link_shared_data(link.parent, self.game)
        self.assertTrue(link.samefile(target))
        self.assertFalse(list(link.parent.glob("saves.maestro-moved-*")))

    @staticmethod
    def _stat_blocked(link: Path, every_link: bool = False):
        """Raise 448 when following ``link``, or any junction, while active."""
        stat, original = Path.stat, link.lstat().st_ino

        def blocked(path: Path, *, follow_symlinks: bool = True):
            if follow_symlinks and installer._is_directory_link(path):
                if every_link or path.lstat().st_ino == original:
                    error = OSError("Untrusted mount point")
                    error.winerror = 448
                    raise error
            return stat(path, follow_symlinks=follow_symlinks)

        return patch.object(Path, "stat", blocked)

    def _assert_original_kept(self, link: Path, target: Path, original: int) -> None:
        self.assertEqual(link.lstat().st_ino, original)
        self.assertTrue(link.samefile(target))
        self.assertEqual((target / "World" / "level.dat").read_bytes(), b"original")
        self.assertFalse(list(link.parent.glob("saves.maestro-moved-*")))
        self.assertFalse(list(link.parent.glob(".link-repair-*")))

    def test_link_blocked_at_stat_rebuilt_once(self) -> None:
        link, target = self._linked_saves()
        with self._stat_blocked(link):
            notes = installer.link_shared_data(link.parent, self.game)
            installer.link_shared_data(link.parent, self.game)
        self.assertTrue(any("Repaired the saves link" in note for note in notes))
        self.assertTrue(link.samefile(target))
        self.assertEqual((link / "World" / "level.dat").read_bytes(), b"original")
        self.assertEqual(len(list(link.parent.glob("saves.maestro-moved-*"))), 1)

    def test_blocked_link_under_redirection_guard_asks_for_a_restart(self) -> None:
        link, target = self._linked_saves()
        original = link.lstat().st_ino
        for guarded, words in ((True, "Start Menu or Desktop"), (False, "local drive")):
            with self.subTest(guarded=guarded), self._stat_blocked(link, every_link=True), \
                    patch.object(winpath, "redirection_guarded", return_value=guarded):
                with self.assertRaisesRegex(installer.InstallError, words):
                    installer.link_shared_data(link.parent, self.game)
            self._assert_original_kept(link, target, original)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_real_redirection_guard(self) -> None:
        """What a launcher reopened by an older Setup met, for a used and for a new instance."""
        link, target = self._linked_saves()
        original = link.lstat().st_ino
        fresh = installer.variant_instance("26.4", "optimized", self.game)
        for instance in (link.parent, fresh):
            with patch("subprocess.Popen", _POPEN):
                done = subprocess.run(
                    [sys.executable, "-B", "-c", GUARDED, str(Path(__file__).resolve().parents[1]), str(self.game), str(instance)],
                    capture_output=True, text=True, timeout=60)
            os.rmdir(self.game / "probe")
            if done.returncode == 3:
                self.skipTest("this Windows does not block links made by this user")
            self.assertEqual(done.returncode, 0, done.stderr)
            self._assert_original_kept(link, target, original)
        # Not swapped for an empty folder, which would have hidden every world.
        installer.link_shared_data(fresh, self.game)
        self.assertEqual((fresh / "saves" / "World" / "level.dat").read_bytes(), b"original")

    def test_blocked_link_restored_when_replacement_fails(self) -> None:
        link, target = self._linked_saves()
        original, rename = link.lstat().st_ino, Path.rename

        def locked(path: Path, destination: Path) -> Path:
            if path.parent.name.startswith(".link-repair-"):
                raise PermissionError("locked")
            return rename(path, destination)

        with self._stat_blocked(link), patch.object(Path, "rename", locked):
            with self.assertRaisesRegex(installer.InstallError, "448"):
                installer.link_shared_data(link.parent, self.game)
        self._assert_original_kept(link, target, original)

    def test_blocked_link_kept_when_new_link_is_blocked_too(self) -> None:
        link, target = self._linked_saves()
        original = link.lstat().st_ino
        with self._stat_blocked(link, every_link=True):
            for _ in range(2):
                with self.assertRaisesRegex(installer.InstallError, "448"):
                    installer.link_shared_data(link.parent, self.game)
        self._assert_original_kept(link, target, original)

    def test_blocked_link_kept_when_new_link_goes_elsewhere(self) -> None:
        link, target = self._linked_saves()
        original, make = link.lstat().st_ino, installer._make_directory_link
        other = put(self.root / "other" / "keep.txt").parent
        with self._stat_blocked(link), patch.object(
                installer, "_make_directory_link", side_effect=lambda path, _: make(path, other)):
            with self.assertRaisesRegex(installer.InstallError, "448"):
                installer.link_shared_data(link.parent, self.game)
        self._assert_original_kept(link, target, original)
        self.assertTrue((other / "keep.txt").is_file())

    def test_rename_keeps_identity_and_server(self) -> None:
        servers.add_server(app.data_dir(), "Local", "example.invalid", version=self.version, variant=self.variant)
        item = instances.rename(self.game, self.variant, "Greenhouse")
        self.assertEqual(self.folder, item.directory)
        self.assertEqual(self.variant, item.variant)
        self.assertEqual(instances.list_instances(self.game), [item])
        self.assertEqual(self.api.servers_list()["servers"][0]["versionLabel"], item.entry()["label"])
        self.assertIn(item.entry(), self.api.extra_version_choices()["choices"])
        put(self.folder / "servers.dat")
        self.assertIn((self.folder / "servers.dat", item.name, self.version, self.variant),
                      self.api._x_servers_dat_sources(self.game))

    def test_bad_names_ids_versions_and_missing_metadata(self) -> None:
        for label in (" ", "x" * 49, "a\nb", "quiet VALLEY"):
            with self.assertRaises(InstanceError):
                instances.create(self.game, label, self.version, "vanilla")
        for version in ("../bin", "C:\\", "a:x", "0.", "1..2", "CON", ""):
            with self.assertRaises(InstanceError):
                instances.create(self.game, "Invalid", version, "fabric")
        for variant in ("instance:../x", self.variant + "/new", "instance:", "instance:1"):
            with self.assertRaises(InstanceError):
                instances.get(self.game, variant)
            with self.assertRaises(servers.ServerError):
                servers.ServerEntry("Local", "example.invalid", version=self.version, variant=variant).validated()
        (self.folder / instances.MARKER).write_text('{"loader":"fabric","version":"../","name":"Unsafe"}')
        self.assertEqual(instances.list_instances(self.game), [])
        self.assertFalse(self.api.get_instance_info(self.version, self.variant)["ok"])

    def test_migration_excludes_named_pack_and_staged_folders(self) -> None:
        for name in ("pack-custom", ".new-123", ".staging-1", "x.maestro-moved-1", "1.20.1-optimized"):
            (self.folder.parent / name).mkdir()
        self.assertEqual(migration._candidate_versions(self.game), ["1.20.1"])

    def test_duplicate_and_export_only_portable_content(self) -> None:
        self.world()
        included = ["mods/a.jar", "mods/b.jar.disabled", "resourcepacks/a.zip",
                    "shaderpacks/.maestro-disabled/b.zip"]
        for file in included + ["options.txt", "servers.dat", "config/example.json", "logs/latest.log"]:
            put(self.folder / file)
        clone = instances.create(self.game, "Copy", self.version, "fabric", self.source)
        self.assertEqual(clone.pinned, "0.16.0")
        self.assertNotEqual(clone.directory, self.folder)
        self.assertEqual({p.relative_to(clone.directory).as_posix() for p in clone.directory.rglob("*")
                          if p.is_file()}, set(included + [instances.MARKER]))
        (clone.directory / included[0]).write_bytes(b"changed")
        self.assertEqual((self.folder / included[0]).read_bytes(), b"example")
        exported = instances.export_pack(self.source)
        self.assertNotEqual(exported, instances.export_pack(self.source))
        with zipfile.ZipFile(exported) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(set(archive.namelist()), {mrpack.INDEX_NAME, *("overrides/" + f for f in included)})
        self.assertEqual(mrpack.read_pack(exported).loader_version, self.source.pinned)
        with patch.object(mrpack, "install_version"), patch.object(
            mrpack, "install_loader", return_value="fixture"
        ) as install:
            restored = mrpack.install_pack(exported, self.root / "restore")
        self.assertEqual(install.call_args.kwargs["loader_version"], "0.16.0")
        for file in included:
            self.assertEqual((restored.directory / file).read_bytes(), b"example")

    def test_no_accidental_fabric_to_vanilla_export(self) -> None:
        empty = self.api._instance_source(self.game, self.version, self.variant, pin=True)
        with self.assertRaises(InstanceError):
            instances.export_pack(empty)
        vanilla = self.api._instance_source(self.game, self.version, "vanilla")
        put(vanilla.folder / "mods" / "a.jar")
        self.assertEqual(mrpack.read_pack(instances.export_pack(vanilla)).loader_version, None)
        self.assertEqual(vanilla.files(), [])

    def test_interrupted_duplicate_leaves_no_partial_instance(self) -> None:
        put(self.folder / "mods" / "base.jar")
        with patch("core.instances.shutil.copyfile", side_effect=OSError("disk full")):
            with self.assertRaises(InstanceError):
                instances.create(self.game, "Copy", self.version, "fabric", self.source)
        self.assertEqual(list(self.folder.parent.iterdir()), [self.folder])

    def test_only_the_expected_shared_junction_is_used(self) -> None:
        source = self.api._instance_source(self.game, self.version, "vanilla")
        shared = installer.shared_data_directory(self.game) / "resourcepacks"
        self.link(source.folder / "resourcepacks", shared)
        put(shared / "Nice.zip")
        self.assertEqual(source.content("resourcepacks"), shared)
        self.assertEqual(source.files(), [(shared / "Nice.zip", "resourcepacks/Nice.zip")])
        self.link(self.folder / "shaderpacks", self.root / "outside")
        with self.assertRaises(InstanceError):
            instances.packs(self.source, "shaderpacks")
        with self.assertRaises(InstanceError):
            instances.export_pack(self.source)
        self.assertEqual(list((self.root / "outside").iterdir()), [])

    def test_pack_visibility_collision_and_traversal(self) -> None:
        root = self.folder / "resourcepacks"
        put(root / "a.zip")
        put(root / "Plain" / "pack.mcmeta")
        put(root / "Other" / "readme.txt")
        self.assertEqual(len(instances.packs(self.source, "resourcepacks")), 2)
        for name in ("a.zip", "Plain"):
            instances.toggle_pack(self.source, "resourcepacks", name, False)
            self.assertFalse((root / name).exists())
            instances.toggle_pack(self.source, "resourcepacks", name, True)
            self.assertTrue((root / name).exists())
        put(root / instances.DISABLED / "a.zip", b"existing")
        for name in ("a.zip", "../other.zip", "Other"):
            with self.assertRaises(InstanceError):
                instances.toggle_pack(self.source, "resourcepacks", name, False)
        self.assertEqual((root / instances.DISABLED / "a.zip").read_bytes(), b"existing")


class Backups(Fixture):
    def test_verified_reusable_backup_and_changed_world(self) -> None:
        self.world()
        self.assertEqual(backups.world_names(self.game, self.saves), ["W"])
        def auto() -> Path:
            return backups.save(self.game, self.saves, ["W"], automatic=True)
        first = auto()
        self.assertEqual(first, auto())
        manual = backups.save(self.game, self.saves, ["W"])
        self.assertNotEqual(manual, first)
        file = self.saves / "W" / "level.dat"
        timestamp = file.stat().st_mtime_ns
        file.write_bytes(b"new")
        os.utime(file, ns=(timestamp, timestamp))
        self.assertNotEqual(auto(), first)
        with zipfile.ZipFile(first) as archive:
            self.assertEqual(set(archive.namelist()), {"W/level.dat", "W/region/r.0.0.mca"})
            self.assertEqual(archive.read("W/level.dat"), b"nbt")

    def test_broken_previous_copy_is_preserved_and_replaced_separately(self) -> None:
        self.world()
        first = backups.save(self.game, self.saves, ["W"], automatic=True)
        first.write_bytes(b"broken fixture")
        second = backups.save(self.game, self.saves, ["W"], automatic=True)
        self.assertNotEqual(second, first)
        self.assertEqual(first.read_bytes(), b"broken fixture")
        self.assertTrue(zipfile.is_zipfile(second))

    def test_detect_changed_files_links_and_unreadable_data(self) -> None:
        self.world()
        def mutate(progress: installer.Progress) -> None:
            if "Verifying" in progress.status:
                put(self.saves / "W" / "added.dat")
        with self.assertRaises(InstanceError):
            backups.save(self.game, self.saves, ["W"], on_progress=mutate)
        self.assertEqual(list((self.game / backups.FOLDER).iterdir()), [])
        with patch.object(backups, "_reads_well", return_value=False):
            with self.assertRaises(InstanceError):
                backups.save(self.game, self.saves, ["W"])
        self.link(self.saves / "W" / "external", self.root / "outside")
        for name in ("W", "../", "..", "missing"):
            with self.assertRaises(InstanceError):
                backups.save(self.game, self.saves, [name])
        self.assertEqual(list((self.game / backups.FOLDER).iterdir()), [])

    def test_cancel_does_not_create_backup_and_failure_stops_launch(self) -> None:
        self.world()
        api = self.api
        api._confirm = Mock(return_value=False)
        old = worlds.World("A", "W", 1, "1.16")
        with patch.object(worlds, "worlds_needing_upgrade", return_value=[old]), \
                patch.object(worlds, "worlds_too_new", return_value=[]):
            self.assertFalse(api._confirm_world_state(self.version, self.game, self.saves))
            self.assertFalse((self.game / backups.FOLDER).exists())
            api._confirm.return_value = True
            with patch.object(backups, "save", side_effect=InstanceError("backup failed")):
                with self.assertRaisesRegex(InstanceError, "backup failed"):
                    api._confirm_world_state(self.version, self.game, self.saves)
            self.assertTrue(api._confirm_world_state(self.version, self.game, self.saves))
            self.assertTrue(api._confirm_world_state(self.version, self.game, self.saves))
            self.assertEqual(api._confirm.call_count, 3)
            self.assertEqual(len(list((self.game / backups.FOLDER).glob("*.zip"))), 1)

    def test_root_and_local_worlds_are_covered_before_sharing(self) -> None:
        self.world()
        put(self.game / "saves" / "Old" / "level.dat")
        self.assertEqual(backups.shared_saves(self.game, self.folder),
                         [installer.shared_data_directory(self.game) / "saves", self.saves, self.game / "saves"])


class Preferences(Fixture):
    def test_isolation_validation_reset_and_picker(self) -> None:
        api = self.api
        key = (self.version, self.variant)
        self.assertTrue(api.set_instance_memory(*key, 4096)["ok"])
        self.assertTrue(api.set_instance_memory(self.version, "vanilla", 1024)["ok"])
        for bad in (-1, 1, 512, 200000, True, 2048.5):
            self.assertFalse(api.set_instance_memory(*key, bad)["ok"])
        path = put(self.root / "fixture" / "bin" / "javaw.exe")
        api._window = Mock()
        api._window.create_file_dialog.return_value = [str(path)]
        with patch.object(app.dialogs, "confirm", return_value=False):
            self.assertTrue(api.choose_instance_java(*key)["cancelled"])
        with patch.object(app.dialogs, "confirm", return_value=True):
            self.assertTrue(api.choose_instance_java(*key)["ok"])
        prefs = api.get_instance_info(*key)["settings"]
        self.assertEqual(prefs["memoryMb"], 4096)
        self.assertEqual(prefs["java"], str(path))
        self.assertEqual(api.get_instance_info(self.version, "vanilla")["settings"]["memoryMb"], 1024)
        self.assertEqual(api.get_instance_info(self.version, "fabric")["settings"]["memoryMb"], 0)
        self.assertEqual(profiles.settings(app.data_dir(), self.root / "other", *key)["memoryMb"], 0)
        self.assertTrue(api.choose_instance_java(*key, True)["ok"])
        # An older launcher offered 0.5 GB. Such an instance uses the launcher's default again.
        profiles._set(app.data_dir(), self.game, *key, "memoryMb", 512)
        self.assertEqual(api.get_instance_info(*key)["settings"]["memoryMb"], 0)
        self.assertTrue(api.set_instance_memory(*key, 0)["ok"])
        self.assertEqual(api.get_instance_info(*key)["settings"], {
            "memoryMb": 0, "java": None, "window": "", "javaOptions": "", "seconds": 0, "lastPlayed": 0,
        })
        for bad in ("java.exe", str(self.root / "app.exe")):
            with self.assertRaises(InstanceError):
                profiles.set_java(self.data, self.game, *key, bad)
        self.assertFalse(api._busy)

    def test_window_and_java_options(self) -> None:
        api, key = self.api, (self.version, self.variant)
        prefs = lambda: api.get_instance_info(*key)["settings"]  # noqa: E731
        for good in ("fullscreen", "1280x720", "320x240", "7680x4320", ""):
            self.assertTrue(api.set_instance_window(*key, good)["ok"], good)
            self.assertEqual(prefs()["window"], good)
        for bad in ("319x240", "1280x", "x", "1280 x 720", "7681x4320", "0800x600", "٨٠٠x600", None, 5, ["1280x720"], "1280x720\n"):
            self.assertFalse(api.set_instance_window(*key, bad)["ok"], bad)
        self.assertEqual(prefs()["window"], "")
        fine = "-XX:+UseG1GC -Xms512M -Dfabric.log.level=debug --add-opens=java.base/java.lang=ALL-UNNAMED"
        with patch.object(installer, "find_java_executable", return_value=None):
            self.assertEqual(api.set_instance_java_options(*key, f"  {fine}  ", 2048), {"ok": True, "untried": True}, "nothing to try them with yet")
            self.assertEqual(api.set_instance_java_options(*key, "", 2048), {"ok": True})
            api.set_instance_java_options(*key, fine, 2048)
            self.assertEqual(prefs()["javaOptions"], fine)
            for bad in ("-Xmx4G", "-XX:MaxHeapSize=4g", "-XX:OnError=calc", "-XX:OnOutOfMemoryError=calc", "-Dfabric.addMods=//x/y.jar", "-Dfml.modFolders=x", "-Djava.ext.dirs=//x/y", "-javaagent:x.jar", "-agentlib:jdwp",
                        "-Xbootclasspath/a:x.jar", "-XX:VMOptionsFile=x", "-Dminecraft.api.session.host=http://evil", "-Dcom.sun.management.jmxremote",
                        "-Djavax.net.ssl.trustStore=x", "-XshowSettings:properties", "-XX:+LogVMOutput", "-XX:LogFile=vm.log", "-XX:StartFlightRecording=filename=a.jfr",
                        "-Djavax.net.debug=all", "-dminecraft", "-cp", "x.jar", "-jar", "@file", "-version", '-Dname="two words"', "-Dname=Ω",
                        "-X" + "a" * 2000, None, 5):
                self.assertFalse(api.set_instance_java_options(*key, bad, 2048)["ok"], bad)
        self.assertEqual(prefs()["javaOptions"], fine)
        java = put(self.root / "bin" / "java.exe")
        answers = iter([core.preflight.JavaInfo("", 21, True, "ok"),
                        core.preflight.JavaInfo("", None, None, "Unrecognized VM option 'UseMagic'", "exited with code 1")])
        with patch.object(installer, "find_java_executable", return_value=str(java)), \
                patch.object(core.preflight, "probe_java", side_effect=lambda *_a, **_k: next(answers)):
            refused = api.set_instance_java_options(*key, "-XX:+UseMagic", 2048)
        self.assertIn("UseMagic", refused["error"])
        self.assertEqual(prefs()["javaOptions"], fine)
        path = profiles._file(app.data_dir(), self.game)
        records = json.loads(path.read_text("utf-8"))
        records[profiles._key(*key)].update(window="9x9", javaOptions="-XX:OnError=calc")
        path.write_text(json.dumps(records), "utf-8")
        self.assertEqual((prefs()["window"], prefs()["javaOptions"]), ("", ""), "a file edited by hand runs nothing")

    def test_fullscreen_keeps_the_shared_settings_file(self) -> None:
        instance, options = self.root / "one", self.root / "one" / "options.txt"
        instance.mkdir()
        gameoptions.set_fullscreen(instance, False)
        self.assertFalse(options.exists())
        gameoptions.set_fullscreen(instance, True)
        self.assertEqual(options.read_bytes(), b"fullscreen:true\n")
        shared = put(self.root / "shared.txt", b"version:3955\r\nfullscreen:false\r\nkey:1\r\nfullscreenResolution:x")
        options.unlink()
        os.link(shared, options)
        gameoptions.set_fullscreen(instance, True)
        self.assertTrue(options.samefile(shared))
        self.assertEqual(shared.read_bytes(), b"version:3955\r\nfullscreen:true\r\nkey:1\r\nfullscreenResolution:x")
        gameoptions.set_fullscreen(instance, False)
        self.assertIn(b"fullscreen:false\r\n", shared.read_bytes())
        shared.write_bytes(b"key:1")
        gameoptions.set_fullscreen(instance, True)
        self.assertEqual(shared.read_bytes(), b"key:1\nfullscreen:true\n")

    def test_no_java_path_from_game_metadata(self) -> None:
        file = self.folder / instances.MARKER
        meta = json.loads(file.read_text())
        meta.update(java="untrusted", memoryMb=16)
        instances.write_json(file, meta)
        result = self.api.get_instance_info(self.version, self.variant)
        self.assertIsNone(result["settings"]["java"])
        self.assertEqual(result["settings"]["memoryMb"], 0)

    def test_time_checkpoints_keep_concurrent_edits(self) -> None:
        key = self.data, self.game, self.version, self.variant
        session = profiles.Session(*key, started=1000, date=100)
        with patch.object(profiles.time, "monotonic", return_value=1001) as clock:
            session.checkpoint()
            profiles.set_memory(*key, 1536)
            clock.return_value = 1062
            session.checkpoint()
            self.assertEqual(profiles.settings(*key)["seconds"], 62)
            clock.return_value = 1070
            session.checkpoint(final=True)
            session.checkpoint(final=True)
            profiles.Session(self.data, self.game, self.version, "fabric", 1069, 200).checkpoint()
        self.assertEqual(profiles.settings(*key)["seconds"], 70)
        self.assertEqual(profiles.settings(*key)["memoryMb"], 1536)
        self.assertEqual([r["variant"] for r in profiles.recent(self.data, self.game)], ["fabric", self.variant])

    def test_busy_game_and_failed_job_do_not_change_files(self) -> None:
        put(self.folder / "resourcepacks" / "a.zip")
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.folder
        key = self.version, self.variant
        self.assertFalse(self.api.toggle_instance_pack(*key, "resourcepacks", "a.zip", False)["ok"])
        for action in ("rename", "duplicate", "export", "backup"):
            self.assertTrue(self.api.instance_action(action, *key, "Changed")["ok"])
            self.assertFalse(self.api._busy)
            completion = [c.args[2] for c in self.api._push.call_args_list if c.args[0] == "instances"][-1]
            self.assertFalse(completion["ok"])
            self.assertIn("Close Minecraft", completion["error"])
        self.assertEqual(instances.list_instances(self.game), [self.item])
        self.assertFalse((self.game / backups.FOLDER).exists())
        self.api._busy = True
        self.assertFalse(self.api.instance_action("create", *key, "New", "vanilla")["ok"])
        self.assertTrue(self.api._busy)
        self.api._busy = False
        self.api._spawn = app.Api._spawn
        with patch("threading.Thread.start", side_effect=RuntimeError("test")):
            self.assertFalse(self.api.instance_action("create", *key, "New", "vanilla")["ok"])
        self.assertFalse(self.api._busy)

    def test_all_instance_jobs_and_panel_readback(self) -> None:
        api = self.api
        api._show_instance_file = Mock()
        self.world()
        def job(action: str, *args: str) -> dict:
            self.assertTrue(api.instance_action(action, *args)["ok"])
            self.assertFalse(api._busy)
            payload = [c.args[2] for c in api._push.call_args_list if c.args[0] == "instances"][-1]
            self.assertTrue(payload["ok"], payload)
            return payload
        key = self.version, self.variant
        job("backup", *key)
        job("rename", *key, "Town")
        put(self.folder / "resourcepacks" / "b.zip")
        self.assertTrue(api.toggle_instance_pack(*key, "resourcepacks", "b.zip", False)["ok"])
        info = api.get_instance_info(*key)
        self.assertEqual(info["name"], "Town")
        self.assertFalse(info["packs"]["resourcepacks"][0]["enabled"])
        clone = job("duplicate", *key, "Another")["entry"]
        self.assertNotEqual(clone["variant"], self.variant)
        plain = job("create", *key, "Plain", "vanilla")["entry"]
        job("export", self.version, plain["variant"])
        self.assertEqual(api._show_instance_file.call_count, 2)
        self.assertTrue(api.check_skipped(*key)["ok"])
        self.assertEqual(api._x_resolve_instance(*key, self.game)["instance"], self.folder)
        with patch.object(api, "_migrate_for", side_effect=AssertionError):
            self.assertEqual(api._content_instance(*key, self.game), self.folder)

    def test_named_preflight_replay_join_repair_history(self) -> None:
        api = self.api
        api._set_account(app.Account("Fixture", "1" * 32, "dummy", ""))
        api._await_game_start = Mock(return_value=("menu", None))
        api._watch_until_exit = Mock()
        api._session_for_play = Mock(return_value=api._account)
        key = self.version, self.variant
        java = put(self.root / "bin" / "java.exe")
        profiles.set_java(app.data_dir(), self.game, *key, str(java))
        api.set_instance_memory(*key, 3072)
        join = {"host": "example.invalid", "port": 25577}
        game = SimpleNamespace(pid=42, log_path=self.root / "game.log")
        with patch.object(installer, "install_loader", return_value="fixture"), \
                patch.object(installer, "install_version"), \
                patch.object(installer, "link_shared_data", side_effect=AssertionError) as link, \
                patch.object(core.preflight, "run_preflight") as preflight, \
                patch.object(app.launch, "launch", return_value=game) as launch, \
                patch.object(core.repair, "repair_instance", return_value=core.repair.RepairSummary()) as repair:
            self.assertTrue(api.repair_game(*key)["ok"])
            self.assertEqual(repair.call_args.args, (self.game, self.version, "fabric", self.folder))
            preflight.return_value = core.preflight.PreflightResult(checks=[
                core.preflight.PreflightCheck("memory", "warn", "RAM", "test")
            ])
            self.assertTrue(api.play(*key, 1024, join)["ok"])
            launch.assert_not_called()
            self.assertEqual(preflight.call_args.args[2:], ("fabric", 3072, self.folder))
            self.assertEqual(preflight.call_args.kwargs["java_executable"], str(java))
            request = [c.args[2]["request"] for c in api._push.call_args_list if c.args[0] == "preflight"][-1]
            self.assertTrue(request["instanceMemory"])
            self.assertEqual(request["join"], join)
            self.assertTrue(api.set_instance_memory(*key, 2048)["ok"])
            self.assertTrue(api.set_instance_window(*key, "1280x720")["ok"])
            profiles.set_java_options(app.data_dir(), self.game, *key, "-XX:+UseG1GC -Xms1G")
            self.assertTrue(api.play(*key, 1024, join, True)["ok"])
            self.assertEqual(launch.call_args.kwargs["resolution"], (1280, 720))
            self.assertEqual(launch.call_args.kwargs["jvm_arguments"], ["-XX:+UseG1GC", "-Xms1G"])
            link.assert_not_called()
            launch.assert_called_once()
            self.assertEqual(launch.call_args.kwargs["game_directory"], self.folder)
            self.assertEqual(launch.call_args.kwargs["memory_mb"], 2048)
            self.assertEqual(launch.call_args.kwargs["java_executable"], str(java))
            self.assertEqual(launch.call_args.kwargs["join"], ("example.invalid", 25577))
            self.assertTrue(api.get_instance_info(*key)["settings"]["lastPlayed"])
            api._directory = self.root / "other"
            saved = api._play_sessions[id(game)]
            saved.started -= 120
            api._game_exited(game, "fixture")
            self.assertGreaterEqual(profiles.settings(app.data_dir(), self.game, *key)["seconds"], 120)
            self.assertFalse(profiles.recent(app.data_dir(), api._directory))
            self.assertFalse(api._busy)

    def test_repair_uses_pinned_loader_without_game_files(self) -> None:
        clone = instances.create(self.game, "Pinned", self.version, "fabric", self.source)
        with patch.object(core.repair, "repair_instance", return_value=core.repair.RepairSummary()) as repair:
            self.api.repair_game(self.version, clone.variant)
            self.assertEqual(repair.call_args.kwargs["loader_version"], "0.16.0")



    def test_imported_pack_restores_missing_base_and_loader_pin(self) -> None:
        directory = self.folder.parent / "pack-fixture"
        profile = "fabric-loader-0.16.0-" + self.version
        instances.write_json(directory / mrpack.PACK_INFO_NAME, {
            "format": mrpack.PACK_INFO_FORMAT, "name": "Fixture", "launch_version_id": profile,
            "minecraft": self.version, "fabric_loader": "0.16.0",
        })
        variant = "pack:" + directory.name
        pack = self.api._find_pack(variant, self.game)
        with patch.object(installer, "is_installed", side_effect=lambda v, _: v == profile), \
                patch.object(installer, "version_files_complete", side_effect=lambda v, _: v == profile), \
                patch.object(installer, "install_version") as base:
            self.assertEqual(self.api._ensure_pack_profile(pack, self.game, Mock()), profile)
            self.assertEqual(base.call_args.args, (self.version, self.game))
        with patch.object(core.repair, "_verify_vanilla", return_value=0) as verify, \
                patch.object(installer, "install_loader", return_value=profile) as loader, \
                patch.object(core.preflight, "integrity_problems", return_value=[]):
            self.assertTrue(self.api.repair_game(self.version, variant)["ok"])
            self.assertEqual(verify.call_args.args[0], self.version)
            self.assertEqual(loader.call_args.args[:2], ("fabric", self.version))
            self.assertEqual(loader.call_args.kwargs["loader_version"], "0.16.0")
            self.assertFalse(self.api._busy)

    def test_cross_version_pack_writes_protected_private_folders_available(self) -> None:
        api = self.api
        api._game = Mock()
        api._game.is_running.return_value = True
        api._running_instance = installer.variant_instance("1.20.1", "optimized", self.game)
        with patch.object(api, "_migrate_for") as migration_call, \
                patch.object(core.dependencies, "plan_install") as install, \
                patch.object(core.imports, "import_files") as copy:
            api._install_content_worker("fixture", "shader", self.version, "fabric")
            api._import_content_worker(["fixture.ZIP"], self.version, "vanilla")
            migration_call.assert_not_called()
            install.assert_not_called()
            copy.assert_not_called()
            self.assertEqual(api._content_instance(self.version, self.variant, self.game, packs=True), self.folder)
            api._running_instance = self.folder
            self.assertFalse(api._shared_data_running(self.game))
            api._content_instance(self.version, "vanilla", self.game, packs=True)
            migration_call.assert_called_once()

    def test_invalid_runtime_can_be_reset(self) -> None:
        key = self.version, self.variant
        profiles.set_memory(app.data_dir(), self.game, *key, 1024)
        file = next((app.data_dir() / "profiles").glob("*.json"))
        records = json.loads(file.read_text())
        next(iter(records.values()))["java"] = "invalid"
        instances.write_json(file, records)
        self.assertTrue(self.api.get_instance_info(*key)["settings"]["invalidJava"])
        self.assertTrue(self.api.choose_instance_java(*key, True)["ok"])
        self.assertNotIn("invalidJava", self.api.get_instance_info(*key)["settings"])

    def test_export_respects_existing_import_size_limit(self) -> None:
        put(self.folder / "mods" / "example.jar")
        with patch.object(mrpack, "MAX_OVERRIDE_BYTES", 1):
            with self.assertRaisesRegex(InstanceError, "too large"):
                instances.export_pack(self.source)
        self.assertFalse((self.game / instances.EXPORTS).exists())



if __name__ == "__main__":
    unittest.main(verbosity=2)
