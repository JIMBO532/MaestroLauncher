"""Offline regression tests for shared launcher jobs and account changes.

Run with python -B scripts/test_integration.py. No game, browser or login.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from typing import Callable
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The GUI configures logging at import. Never open the user's launcher log.
logging.getLogger("maestro").addHandler(logging.NullHandler())
import core  # noqa: E402
from gui_web import app, api_extra  # noqa: E402


class RendererCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-renderers-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.instance = self.root / "instance"
        self.mods = self.instance / "mods"
        self.mods.mkdir(parents=True)

    def _jar(self, folder: Path, name: str, **metadata: dict) -> Path:
        path = folder / (name + ".jar")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("fabric.mod.json", json.dumps({"id": name, **metadata}))
        return path

    def _retry(self, name: str, **metadata: dict) -> core.mods.CollectionEntry:
        def download(file, directory):
            folder = Path(directory) / "mods"
            folder.mkdir()
            return self._jar(folder, name, **metadata)

        file = SimpleNamespace(filename=name + ".jar", version_number="1", is_stable=True, sha1="")
        with patch.object(core.mods, "project_titles", return_value={}), \
                patch.object(core.mods, "resolve_version", return_value=file), \
                patch.object(core.mods, "download_file", side_effect=download):
            return core.mods.install_skipped(self.instance, "1.21.11", [name])[0]

    def test_collection_keeps_preexisting_file_and_preferred_order(self) -> None:
        original = self._jar(self.mods, "sodium")
        before = original.read_bytes()
        self.assertFalse(self._retry("sodium").installed)
        self.assertEqual(original.read_bytes(), before)
        collection = SimpleNamespace(project_ids=["other", "sodium"])
        with patch.object(core.mods, "fetch_collection", return_value=collection), \
                patch.object(core.mods, "_install_projects", return_value=[]) as install:
            core.mods.install_collection("test", "1.21.11", self.instance, preferred_projects=["sodium"])
        self.assertEqual(install.call_args.args[0], ["sodium", "other"])

    def test_plain_fabric_respects_disabled_sodium_and_vulkanmod(self) -> None:
        sodium = self._jar(self.mods, "sodium")
        disabled = sodium.rename(self.mods / "old.jar.disabled")
        with patch.object(core.mods, "resolve_version") as lookup:
            self.assertIn("disabled", app.installer.add_sodium("1.21.11", self.instance))
            disabled.rename(self.instance / "outside.jar")
            self._jar(self.mods, "vulkanmod")
            self.assertIn("conflicts", app.installer.add_sodium("1.21.11", self.instance))
            lookup.assert_not_called()

    def test_wildcard_version_is_not_an_exact_pin(self) -> None:
        self.assertTrue(self._retry("compatible", depends={"minecraft": "1.21.x"}).installed)
        self.assertFalse(self._retry("family", depends={"minecraft": "1.20.x"}).installed)
        self.assertTrue(self._retry("exact", depends={"minecraft": "=1.21.11"}).installed)
        self.assertFalse(self._retry("wrong", depends={"minecraft": "1.21.1"}).installed)
        self.assertFalse((self.mods / "wrong.jar").exists())

    def test_skip_list_does_not_offer_known_conflicts(self) -> None:
        core.mods.remember_skipped(self.instance, "vulkanmod", "VulkanMod", "conflicts with sodium")
        core.mods.remember_skipped(self.instance, "other", "Other", "no build for Minecraft 1.21.11")
        with patch.object(core.mods, "resolve_version") as lookup:
            available = core.mods.recheck_skipped(self.instance, "1.21.11")
        self.assertEqual([item.project_id for item in available], ["other"])
        self.assertEqual(lookup.call_count, 1)

    def test_stale_offer_respects_installed_mod(self) -> None:
        sodium = self._jar(self.mods, "sodium", breaks={"vulkanmod": "*"})
        original = sodium.read_bytes()
        core.mods.remember_skipped(self.instance, "vulkanmod", "VulkanMod", "no build")
        self.assertFalse(self._retry("vulkanmod").installed)
        self.assertEqual(sodium.read_bytes(), original)
        self.assertFalse((self.mods / "vulkanmod.jar").exists())
        self.assertIn("conflicts with sodium", core.mods.load_skipped(self.instance)[0].reason)
        self.assertEqual(self._retry("other").path, self.mods / "other.jar")
        self.assertTrue((self.mods / "other.jar").is_file())

    def test_incoming_break_and_disabled_file(self) -> None:
        jar = self._jar(self.mods, "vulkanmod")
        self.assertFalse(self._retry("sodium", breaks={"vulkanmod": "*"}).installed)
        disabled = jar.rename(self.mods / "vulkanmod-older.jar.disabled")
        self.assertFalse(self._retry("vulkanmod").installed)
        self.assertTrue(disabled.is_file())
        self.assertFalse(jar.exists())
        self.assertTrue(self._retry("sodium", breaks={"vulkanmod": "*"}).installed)

    def test_preflight_hard_break_only(self) -> None:
        def checks(variant):
            result = core.preflight.run_preflight(
                self.root, "1.21.11", variant, 4096, self.instance, memory=(16384, 10000)
            )
            return [check for check in result.checks if check.id == "mods"]

        self._jar(self.mods, "sodium", breaks={"vulkanmod": "*", "older": "<1"}, conflicts={"soft": "*"})
        self._jar(self.mods, "soft")
        self._jar(self.mods, "older")
        vulkan = self._jar(self.mods, "vulkanmod")
        check, = checks("optimized")
        self.assertEqual((check.status, check.fix), ("block", "open_mods"))
        self.assertIn("Disable VulkanMod", check.detail)
        self.assertEqual(checks("vanilla"), [])
        vulkan.rename(vulkan.with_suffix(".jar.disabled"))
        self.assertEqual(checks("optimized"), [])


class Integration(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="maestro-integration-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=tmp.name))
        self.api = app.Api()
        self.api._directory = self.root
        self.api._push = Mock()
        self.instance = app.installer.variant_instance("1.21.1", "fabric", self.root)
        self.api._game = Mock()
        self.api._game.is_running.return_value = True
        self.api._running_instance = self.instance
        self.migrate = self.enterContext(patch.object(self.api, "_run_migration", return_value=None))

    def test_unreadable_process_protects_only_its_instance(self) -> None:
        self.api._game.is_running.side_effect = OSError("poll unavailable")
        self.assertTrue(self.api._instance_running(self.instance))
        self.assertTrue(self.api._x_game_running_in(self.instance))
        self.assertFalse(self.api._instance_running(self.root / "other"))

    def test_running_instance_rejects_all_content_before_migration(self) -> None:
        with patch.object(core.imports, "import_files", return_value=[]) as imported, \
                patch.object(core.dependencies, "plan_install") as downloaded:
            self.api._busy = True
            self.api._import_content_worker(["example.jar"], "1.21.1", "fabric")
            self.api._install_content_worker("example", "mod", "1.21.1", "fabric")
            imported.assert_not_called()
            downloaded.assert_not_called()
            self.migrate.assert_not_called()

    def test_repair_refuses_before_migration(self) -> None:
        self.assertFalse(self.api.repair_game("1.21.1", "vanilla")["ok"])
        self.assertFalse(self.api._busy)
        self.api._busy = True
        self.assertFalse(self.api.repair_game("1.21.2", "optimized")["ok"])
        self.assertTrue(self.api._busy)
        self.migrate.assert_not_called()

    def test_thread_start_failure_releases_each_job(self) -> None:
        self.api._game = None
        self.api._account = app.Account("Example", "1" * 32, "dummy-value", "")
        self.api._pending_skin = b"preview"
        pack = self.root / "example.mrpack"
        pack.touch()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("test start failure")), \
                patch.object(app, "_client_id", return_value="example"):
            for name, args in (
                ("install_content", ("example", "mod", "1.21.1")),
                ("import_content_files", (["example.jar"], "1.21.1")),
                ("install_variant", ("1.21.1", "vanilla")),
                ("search_content", ("example", "mod", "1.21.1")),
                ("mods_update_all", ("1.21.1", "fabric")),
                ("mods_check_updates", ("1.21.1", "fabric")),
                ("repair_game", ("1.21.1", "vanilla")),
                ("copy_logs", ("1.21.1", "vanilla")),
                ("restore_account", ()),
                ("play", ("1.21.1", "vanilla", 2048)),
                ("sign_in", ()),
                ("upload_skin", ("classic",)),
                ("packs_install", ({"kind": "file", "path": str(pack)},)),
            ):
                with self.subTest(name=name):
                    result = getattr(self.api, name)(*args)
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["error"])
                    self.assertFalse(self.api._busy)
                    self.assertIsNone(self.api._repair_cancel)
                    self.assertIsNone(self.api._x_mods_cancel)
                    self.assertIsNone(self.api._x_pack_cancel)
                    self.assertFalse(self.api._x_mods_checking)
                    self.assertFalse(self.api._restoring)
                    self.assertFalse(self.api._copying)

    def test_mod_writes_hold_job_until_finished(self) -> None:
        self.api._game = None
        self.api._confirm = Mock(return_value=True)
        busy = []

        def write(*args: object) -> str:
            busy.append(self.api._busy)
            return "example.jar"

        with patch.object(api_extra.modmanager, "set_enabled", write), \
                patch.object(api_extra.modmanager, "delete_mod", write):
            self.assertTrue(self.api.mods_set_enabled("1.21.1", "fabric", "example.jar", False)["ok"])
            self.assertTrue(self.api.mods_delete("1.21.1", "fabric", "example.jar")["ok"])
        self.assertEqual(busy, [True, True])
        self.assertFalse(self.api._busy)

    def test_folder_change_discards_pending_preview(self) -> None:
        self.api._pending_skin = b"preview"
        other = self.root / "other"
        other.mkdir()
        self.assertTrue(self.api.set_game_folder(str(other))["ok"])
        self.assertIsNone(self.api._pending_skin)

    def test_watch_failure_restores_button_but_keeps_game_protected(self) -> None:
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("test start failure")):
            self.api._watch_until_exit(self.api._game, "1.21.1", self.instance)
        self.assertIn("onWatchFailed", [c.args[1] for c in self.api._push.call_args_list])
        self.assertTrue(self.api._instance_running(self.instance))

    def test_unexpected_worker_failure_releases_once(self) -> None:
        done = threading.Event()
        self.api._push.side_effect = lambda channel, event, value: (
            done.set() if event == "onBusy" and not value else None
        )
        with patch.object(self.api, "_search_content_worker", side_effect=RuntimeError("unexpected")):
            self.assertTrue(self.api.search_content("fixture", "mod", "1.21.1")["ok"])
            self.assertTrue(done.wait(5))
        self.assertFalse(self.api._busy)
        self.assertEqual([c.args[2] for c in self.api._push.call_args_list
                          if c.args[1] == "onBusy"], [True, False])

    def test_stale_restore_cannot_finish_the_new_restore(self) -> None:
        self.api._folder_generation = 2
        self.api._restoring = True
        with patch.object(self.api, "_restore_account", side_effect=RuntimeError("old folder")):
            self.api._restore_account_worker(self.root / "old", 1)
        self.assertTrue(self.api._restoring)
        self.api._push.assert_not_called()

    def test_discard_picker_if_identity_changes_while_open(self) -> None:
        self.api._set_account(app.Account("Alpha", "1" * 32, "marker-first", ""))
        path = self.root / "image.png"
        path.write_bytes(b"fixture")

        def pick(*args: object, **kwargs: object) -> list[str]:
            self.api._set_account(app.Account("Bravo", "2" * 32, "marker-second", ""))
            return [str(path)]

        self.api._window = SimpleNamespace(create_file_dialog=pick)
        with patch.object(core.skins, "validate_skin_png", return_value=(64, 64)):
            self.assertFalse(self.api.pick_skin_file()["ok"])
        self.assertIsNone(self.api._pending_skin)
        self.assertFalse(self.api.upload_skin("classic")["ok"])

    def test_session_redaction_after_renew_switch_and_signout(self) -> None:
        markers = ("marker-first", "marker-renewed", "marker-second", "marker-stored")
        for label, identity, marker in zip(("Alpha", "Alpha", "Bravo"), ("1", "1", "2"), markers):
            self.api._set_account(app.Account(label, identity * 32, marker, ""))
        self.api._set_account(None)
        with patch.object(core.accounts, "list_accounts", return_value=[SimpleNamespace(uuid="2" * 32)]), \
                patch.object(core.accounts, "load_token", return_value=markers[-1]):
            cleaned = core.logbundle.redact(" ".join(markers), self.api._known_tokens(self.root))
        self.assertFalse(any(value in cleaned for value in markers))

    def test_skipped_install_rechecks_after_confirm(self) -> None:
        self.api._game = None
        self.api._selected_version, self.api._selected_variant = "1.21.1", "fabric"

        def confirm(*args: object) -> bool:
            self.api._selected_variant = "optimized"
            return True

        self.api._confirm = confirm
        mod = SimpleNamespace(title="Example", project_id="example")
        with patch.object(core.mods, "load_skipped", return_value=[mod]), \
                patch.object(core.mods, "recheck_skipped", return_value=[mod]), \
                patch.object(core.mods, "install_skipped") as install:
            self.api._check_skipped_worker("1.21.1", self.root)
            install.assert_not_called()
        self.assertFalse(self.api._busy)

    def test_join_preflight_replay_and_repair_target(self) -> None:
        version = "1.21.1"
        join = {"host": "example.invalid", "port": 25570}
        pack = SimpleNamespace(directory=self.instance.parent / "pack-fixture", name="Example",
                               minecraft_version=version,
                               version_id_to_launch="fabric-fixture", loader_version="0.16.0", loader="fabric")
        self.api._set_account(app.Account("Alpha", "1" * 32, "marker-first", ""))
        self.api._find_pack = Mock(return_value=pack)
        self.api._ensure_pack_profile = Mock(return_value=pack.version_id_to_launch)
        self.api._confirm_world_state = Mock(return_value=True)
        self.api._await_game_start = Mock(return_value=("menu", None))
        self.api._watch_until_exit = Mock()

        def inline(name: str, fn: Callable[..., None], *args: object) -> dict:
            fn(*args)
            return {"ok": True}

        self.api._spawn = inline
        with patch.object(core.preflight, "run_preflight") as preflight, \
                patch.object(app.installer, "link_shared_data", return_value=[]) as link, \
                patch.object(app.launch, "launch") as launch, \
                patch.object(core.repair, "repair_instance", return_value=core.repair.RepairSummary()) as repair:
            for variant in ("vanilla", "fabric", "optimized", "pack:pack-fixture"):
                with self.subTest(variant=variant):
                    self.api._game = None
                    self.api._running_instance = None
                    launch.reset_mock()
                    link.reset_mock()
                    profile, loader, expected = self.api._repair_target(version, variant, self.root)
                    self.api._ensure_profile = Mock(return_value=expected.name)
                    self.assertTrue(self.api.repair_game(version, variant)["ok"])
                    self.assertEqual(repair.call_args.args, (self.root, profile, loader, expected))
                    for verdict, accept in (("block", True), ("warn", False), ("warn", True)):
                        preflight.return_value = core.preflight.PreflightResult(checks=[
                            core.preflight.PreflightCheck("disk", verdict, "Disk", "Fixture")
                        ])
                        self.assertTrue(self.api.play(version, variant, 3072, join, accept)["ok"])
                        self.assertFalse(self.api._busy)
                        self.assertEqual(preflight.call_args.args[2:], (loader, 3072, expected))
                        if verdict == "block" or not accept:
                            launch.assert_not_called()
                            request = [c.args[2]["request"] for c in self.api._push.call_args_list
                                       if c.args[0] == "preflight"][-1]
                            self.assertEqual(request, dict(version=version, variant=variant,
                                                           memoryMb=3072, join=join))
                    launch.assert_called_once()
                    self.assertEqual(launch.call_args.kwargs["game_directory"], expected)
                    self.assertEqual(launch.call_args.kwargs["join"], (join["host"], join["port"]))
                    self.assertEqual(link.called, not variant.startswith("pack:"))

    def test_repair_preserves_player_files_even_on_cancel(self) -> None:
        # Exercise the actual repair orchestration and filesystem snapshots.
        # Only the external installs and post-install integrity probe are fakes.
        with patch.object(core.repair.mll.install, "install_minecraft_version"), \
                patch.object(app.installer, "install_loader", return_value="loader"), \
                patch.object(app.installer, "install_optimized_profile", return_value="optimized"), \
                patch.object(core.preflight, "integrity_problems", return_value=[]):
            for kind in ("vanilla", "fabric", "optimized", "pack-fixture"):
                with self.subTest(kind=kind):
                    folder = self.root / "maestro-instances" / kind
                    saved = {}
                    for name in ("saves/Example/level.dat", "options.txt", "screenshots/keep.png",
                                 "resourcepacks/custom.zip", "shaderpacks/keep.zip", "config/custom.json"):
                        path = folder / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        saved[path] = name.encode()
                        path.write_bytes(saved[path])
                    loader = "fabric" if kind == "pack-fixture" else kind
                    core.repair.repair_instance(self.root, "1.21.1", loader, folder)
                    cancel = threading.Event()
                    cancel.set()
                    with self.assertRaises(core.repair.RepairCancelled):
                        core.repair.repair_instance(self.root, "1.21.1", loader, folder, cancel_event=cancel)
                    self.assertTrue(all(path.read_bytes() == data for path, data in saved.items()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
