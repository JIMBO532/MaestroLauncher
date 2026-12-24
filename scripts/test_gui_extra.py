"""Test for gui_web/api_extra.py: the mod manager, modpack import and servers
methods mixed into the web frontend's ``Api``.

Headless: no window, no network, no login. The page is a fake window that
records every push; ``core.modmanager``/``core.mrpack``/``core.servers`` calls
that would reach the network are monkeypatched. Every game folder and the
launcher's data folder (APPDATA) are throwaway temp folders.

Covered: listing (normal, offline, vanilla, bad pack), enable/disable, delete
(confirmed, declined), refusals while the instance's game runs or another job
holds the busy flag, update check, update all (success, cancel, offline,
crash -- the busy flag always released), pack lookup (file, Modrinth, errors),
pack install (success, cancel, unsupported, stale request), servers CRUD,
reorder, ping, servers.dat import and Join's hand-over to play().

    python scripts/test_gui_extra.py

Exits 0 and prints PASSED on success.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Before gui_web.app is imported: its log file, settings and every servers.json
# here go to a throwaway folder, never the real %APPDATA%\MaestroLauncher.
_APPDATA = tempfile.TemporaryDirectory(prefix="maestro-test-extra-appdata-")
os.environ["APPDATA"] = _APPDATA.name
logging.getLogger("maestro").addHandler(logging.NullHandler())

import gui_web.app as web  # noqa: E402
from core import installer, modmanager, mrpack, servers  # noqa: E402
from gui_web import api_extra  # noqa: E402

web.LOG.disabled = True
api_extra.LOG.disabled = True

_passed = 0
_failed = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed += 1
        print(f"  FAIL  {label}{'  -- ' + detail if detail else ''}")


class FakeWindow:
    def __init__(self) -> None:
        self.scripts: list[str] = []

    def evaluate_js(self, script: str) -> None:
        self.scripts.append(script)

    def pushed(self, call: str) -> list[dict]:
        """Payloads of every push to ``call`` (e.g. "modManager.onList")."""
        out = []
        for script in self.scripts:
            marker = f"window.__maestro.{call}("
            if marker in script:
                out.append(json.loads(script.split(marker, 1)[1][:-1]))
        return out


class FakeGame:
    def __init__(self, running: bool) -> None:
        self.running = running
        self.pid = 4242

    def is_running(self) -> bool:
        return self.running


def wait_threads(prefix: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    for thread in list(threading.enumerate()):
        if thread.name.startswith(prefix):
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
    return True


def make_api(game_dir: Path, confirm: bool = True) -> tuple[web.Api, FakeWindow]:
    api = web.Api()
    window = FakeWindow()
    api._window = window
    api._directory = game_dir
    api._confirm = lambda _title, _message, **_kw: confirm
    api._migrate_for = lambda _version, _directory: None
    return api, window


def make_jar(path: Path, mod_id: str, name: str, version: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr(
            "fabric.mod.json",
            json.dumps({"schemaVersion": 1, "id": mod_id, "name": name, "version": version}),
        )


_REAL_LIST_MODS = modmanager.list_mods


def offline_list(instance, identify=True):
    return [replace(m, modrinth_status=modmanager.UNREACHABLE) for m in _REAL_LIST_MODS(instance, identify=False)]


def local_list(instance, identify=True):
    return _REAL_LIST_MODS(instance, identify=False)


# ------------------------------------------------------------------- mods


def test_mod_manager(tmp: Path) -> None:
    print("mod manager")
    game = tmp / "game-mods"
    game.mkdir()
    instance = installer.variant_instance("1.21.1", "fabric", game)
    make_jar(instance / "mods" / "sodium.jar", "sodium", "Sodium", "0.6.0")
    make_jar(instance / "mods" / "local.jar", "localmod", "Local Mod", "1.0")
    api, window = make_api(game)

    modmanager.list_mods = local_list
    try:
        api.mods_list("1.21.1", "fabric")
        wait_threads("maestro-mods-list")
        lists = window.pushed("modManager.onList")
        check("list pushed", len(lists) == 1, str(window.scripts[-1:]))
        names = sorted(m["fileName"] for m in lists[0]["mods"]) if lists else []
        check("both jars listed", names == ["local.jar", "sodium.jar"], str(names))
        check("key and title", lists and lists[0]["key"] == "1.21.1|fabric" and "Fabric 1.21.1" in lists[0]["title"])
        check("not offline", lists and lists[0]["offline"] is False)
        check("local tag", lists and all(m["modrinth"] is False for m in lists[0]["mods"]))

        modmanager.list_mods = offline_list
        api.mods_list("1.21.1", "fabric")
        wait_threads("maestro-mods-list")
        lists = window.pushed("modManager.onList")
        check("offline still lists", lists[-1]["offline"] is True and len(lists[-1]["mods"]) == 2)
        check("offline note", "Couldn't reach Modrinth" in lists[-1]["offlineMessage"])
        modmanager.list_mods = local_list

        api.mods_list("1.21.1", "vanilla")
        wait_threads("maestro-mods-list")
        errors = window.pushed("modManager.onError")
        check("vanilla explains Fabric", errors and errors[-1]["vanilla"] and "Fabric" in errors[-1]["message"])

        api.mods_list("1.21.1", "pack:../evil")
        wait_threads("maestro-mods-list")
        errors = window.pushed("modManager.onError")
        check("bad pack folder refused", errors and "isn't installed" in errors[-1]["message"])

        # A stale answer (an older generation) is dropped.
        api.mods_list("1.21.1", "fabric")
        api.mods_list("1.21.1", "vanilla")
        wait_threads("maestro-mods-list")
        check("newest request wins", window.pushed("modManager.onError")[-1]["key"] == "1.21.1|vanilla")
    finally:
        modmanager.list_mods = _REAL_LIST_MODS

    result = api.mods_set_enabled("1.21.1", "fabric", "sodium.jar", False)
    check("disable ok", result.get("ok") and result.get("fileName") == "sodium.jar.disabled", str(result))
    check("disabled on disk", (instance / "mods" / "sodium.jar.disabled").is_file())
    result = api.mods_set_enabled("1.21.1", "fabric", "sodium.jar.disabled", True)
    check("enable ok", result.get("ok") and (instance / "mods" / "sodium.jar").is_file(), str(result))
    result = api.mods_set_enabled("1.21.1", "fabric", "..\\..\\x.jar", True)
    check("path escape refused", not result.get("ok") and result.get("error"), str(result))

    # Refusals while that instance's game runs.
    api._instance_running = lambda path: Path(path) == instance
    for label, outcome in (
        ("toggle", api.mods_set_enabled("1.21.1", "fabric", "sodium.jar", False)),
        ("delete", api.mods_delete("1.21.1", "fabric", "sodium.jar")),
        ("update all", api.mods_update_all("1.21.1", "fabric")),
    ):
        check(f"{label} refused while running", not outcome.get("ok") and "Close Minecraft first" in outcome.get("error", ""), str(outcome))
    check("still on disk after refusal", (instance / "mods" / "sodium.jar").is_file())
    other = api.mods_set_enabled("1.21.1", "optimized", "nothing.jar", False)
    check("other instance not blocked by running check", "Close Minecraft" not in other.get("error", ""), str(other))

    # Without the per-instance check, any running game blocks.
    api._instance_running = None
    api._game = FakeGame(running=True)
    outcome = api.mods_set_enabled("1.21.1", "fabric", "sodium.jar", False)
    check("fallback: running game blocks", "Close Minecraft first" in outcome.get("error", ""), str(outcome))
    api._game = FakeGame(running=False)
    del api._instance_running

    api._busy = True
    outcome = api.mods_set_enabled("1.21.1", "fabric", "sodium.jar", False)
    check("busy refused", "Something else is still running" in outcome.get("error", ""), str(outcome))
    api._busy = False

    # Delete: declined, then confirmed (Recycle Bin call faked).
    api._confirm = lambda _t, _m, **_kw: False
    outcome = api.mods_delete("1.21.1", "fabric", "local.jar", "Local Mod")
    check("delete declined", outcome.get("cancelled") and (instance / "mods" / "local.jar").is_file(), str(outcome))
    deleted = []
    real_delete = modmanager.delete_mod

    def fake_delete(inst, name, use_recycle_bin=True):
        deleted.append(name)
        (Path(inst) / "mods" / name).unlink()
        return True

    modmanager.delete_mod = fake_delete
    try:
        # A job (Play, Repair, Update all) started while the box was open.
        def confirm_then_busy(_t, _m, **_kw):
            api._busy = True
            return True

        api._confirm = confirm_then_busy
        outcome = api.mods_delete("1.21.1", "fabric", "local.jar", "Local Mod")
        api._busy = False
        check("delete re-checks busy after the box", "still running" in outcome.get("error", "")
              and not deleted and (instance / "mods" / "local.jar").is_file(), str(outcome))
        api._confirm = lambda _t, _m, **_kw: True
        outcome = api.mods_delete("1.21.1", "fabric", "local.jar", "Local Mod")
        check("delete confirmed", outcome.get("ok") and outcome.get("recycled") and deleted == ["local.jar"], str(outcome))
    finally:
        modmanager.delete_mod = real_delete

    # Check for updates.
    real_check = modmanager.check_updates
    asked = []
    modmanager.check_updates = lambda inst, mc, loader="fabric", allow_prerelease=False: asked.append(allow_prerelease) or [
        modmanager.ModUpdate("sodium.jar", True, modmanager.UPDATE_AVAILABLE, "x", new_version_number="0.7.0", new_file_name="sodium-0.7.jar"),
        modmanager.ModUpdate("other.jar", True, modmanager.UP_TO_DATE, "y"),
        modmanager.ModUpdate("mine.jar", True, modmanager.UNTRACKED, "z"),
    ]
    try:
        check("check starts", api.mods_check_updates("1.21.1", "fabric").get("ok"))
        wait_threads("maestro-mods-check")
        updates = window.pushed("modManager.onUpdates")
        check("updates pushed", updates and updates[-1]["available"][0]["newVersion"] == "0.7.0"
              and updates[-1]["upToDate"] == 1 and updates[-1]["untracked"] == 1, str(updates))

        api.mods_check_updates("1.21.1", "fabric", True)
        wait_threads("maestro-mods-check")
        api.mods_check_updates("1.21.1", "fabric", "yes")
        wait_threads("maestro-mods-check")
        check("betas only when the switch says so", asked == [False, True, False], str(asked))

        before = len(window.pushed("modManager.onUpdates"))
        plenty = modmanager.check_updates

        def folder_changes(*args, **options):
            api._folder_generation += 1
            return plenty(*args, **options)

        modmanager.check_updates = folder_changes
        api.mods_check_updates("1.21.1", "fabric")
        wait_threads("maestro-mods-check")
        check("the old game folder's updates don't show in the new one", len(window.pushed("modManager.onUpdates")) == before)

        def offline_check(*_a, **_k):
            raise modmanager.ModManagerUnavailable("Couldn't reach Modrinth. Check your internet connection and try again.")

        modmanager.check_updates = offline_check
        api.mods_check_updates("1.21.1", "fabric")
        wait_threads("maestro-mods-check")
        errors = window.pushed("modManager.onUpdatesError")
        check("update check offline message", errors and "internet connection" in errors[-1]["message"])
        check("check can run again", api.mods_check_updates("1.21.1", "fabric").get("ok"))
        wait_threads("maestro-mods-check")
    finally:
        modmanager.check_updates = real_check

    # Update all: success, cancel, offline, crash.
    real_update = modmanager.update_all

    def good_update(inst, mc, loader="fabric", on_progress=None, cancel_event=None, allow_prerelease=False):
        asked.append(allow_prerelease)
        on_progress(installer.Progress("Updating sodium.jar", 1, 1))
        return modmanager.UpdateSummary(
            updated=[("sodium.jar", "sodium-0.7.jar")], up_to_date=["a.jar"], skipped=["mine.jar"]
        )

    def slow_update(inst, mc, loader="fabric", on_progress=None, cancel_event=None, allow_prerelease=False):
        if not cancel_event.wait(5):
            raise AssertionError("never cancelled")
        raise modmanager.ModManagerCancelled("cancelled")

    def offline_update(*_a, **_k):
        raise modmanager.ModManagerUnavailable("Couldn't reach Modrinth. Check your internet connection and try again.")

    def crash_update(*_a, **_k):
        raise KeyError("boom")

    try:
        modmanager.update_all = good_update
        check("update all starts", api.mods_update_all("1.21.1", "fabric").get("ok"))
        wait_threads("maestro-mods-update")
        done = window.pushed("modManager.onUpdateDone")
        api.mods_update_all("1.21.1", "fabric", True)
        wait_threads("maestro-mods-update")
        check("update all passes the beta choice on", asked[-2:] == [False, True], str(asked))
        check("update summary", done and "1 updated" in done[-1]["text"] and "1 up to date" in done[-1]["text"]
              and "1 skipped" in done[-1]["text"], str(done[-1:]))
        check("progress says which instance it is about", (window.pushed("modManager.onProgress") or [{}])[-1].get("key") == "1.21.1|fabric")
        check("busy released after update", api._busy is False)

        modmanager.update_all = slow_update
        api.mods_update_all("1.21.1", "fabric")
        second = api.mods_update_all("1.21.1", "fabric")
        check("second update refused while busy", not second.get("ok"))
        time.sleep(0.1)
        check("cancel accepted", api.mods_cancel().get("ok"))
        wait_threads("maestro-mods-update")
        done = window.pushed("modManager.onUpdateDone")
        check("cancel reported", done[-1]["cancelled"] is True and "cancelled" in done[-1]["text"].lower(), str(done[-1:]))
        check("busy released after cancel", api._busy is False)
        check("nothing left to cancel", not api.mods_cancel().get("ok"))

        modmanager.update_all = offline_update
        api.mods_update_all("1.21.1", "fabric")
        wait_threads("maestro-mods-update")
        failed = window.pushed("modManager.onUpdateFailed")
        check("offline update explained", failed and "internet connection" in failed[-1]["message"])
        check("busy released after offline", api._busy is False)

        modmanager.update_all = crash_update
        api.mods_update_all("1.21.1", "fabric")
        wait_threads("maestro-mods-update")
        check("crash reported", "launcher.log" in window.pushed("modManager.onUpdateFailed")[-1]["message"])
        check("busy released after crash", api._busy is False)
    finally:
        modmanager.update_all = real_update


# ------------------------------------------------------------------ packs


def make_mrpack(path: Path, loaders: dict) -> None:
    index = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "2.0.0",
        "name": "Test Pack",
        "summary": "A pack for testing.",
        "files": [],
        "dependencies": dict({"minecraft": "1.21.1"}, **loaders),
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("modrinth.index.json", json.dumps(index))


def pack_version(vid: str, number: str) -> mrpack.PackVersion:
    return mrpack.PackVersion(
        project_id="P1", version_id=vid, version_number=number, name=number, version_type="release",
        featured=False, date_published="2026-01-01", game_versions=("1.21.1",), loaders=("fabric",),
        file_name=f"{vid}.mrpack", file_url="https://cdn.modrinth.com/x", file_sha512="0", file_sha1="0",
        file_size=10,
    )


def test_packs(tmp: Path) -> None:
    print("modpack import")
    game = tmp / "game-packs"
    game.mkdir()
    api, window = make_api(game)

    check("empty lookup refused", not api.packs_lookup("  ").get("ok"))

    good = tmp / "good.mrpack"
    make_mrpack(good, {"fabric-loader": "0.16.0"})
    api.packs_lookup(str(good))
    wait_threads("maestro-pack-lookup")
    previews = window.pushed("packImport.onPreview")
    check("file preview", previews and previews[-1]["kind"] == "file" and previews[-1]["title"] == "Test Pack"
          and "Fabric 0.16.0" in previews[-1]["loader"], str(previews[-1:]))

    forge = tmp / "forge.mrpack"
    make_mrpack(forge, {"forge": "47.0"})
    api.packs_lookup(str(forge))
    wait_threads("maestro-pack-lookup")
    check("a Forge pack names its loader", window.pushed("packImport.onPreview")[-1]["loader"] == "Forge 47.0",
          str(window.pushed("packImport.onPreview")[-1:]))

    other = tmp / "other.mrpack"
    make_mrpack(other, {"liteloader": "1.0"})
    api.packs_lookup(str(other))
    wait_threads("maestro-pack-lookup")
    errors = window.pushed("packImport.onError")
    check("unsupported loader message", errors and "liteloader" in errors[-1]["message"], str(errors[-1:]))

    real = (mrpack.resolve_pack_source, mrpack.list_pack_versions, mrpack.download_pack_version, mrpack.install_pack)
    try:
        mrpack.resolve_pack_source = lambda text: mrpack.PackSource(
            kind="project", project_id="P1", slug="test-pack", title="Test Pack", description="Desc",
            icon_url="https://cdn.modrinth.com/i.png", version_hint="v2",
        )
        mrpack.list_pack_versions = lambda project: [pack_version("v1", "1.0"), pack_version("v2", "2.0")]
        api.packs_lookup("https://modrinth.com/modpack/test-pack/version/v2")
        wait_threads("maestro-pack-lookup")
        preview = window.pushed("packImport.onPreview")[-1]
        check("modrinth preview", preview["kind"] == "modrinth" and len(preview["versions"]) == 2
              and preview["selected"] == 1, str(preview))

        def unsupported(project):
            raise mrpack.UnsupportedPack("This modpack needs Forge, which MaestroLauncher doesn't run.")

        mrpack.list_pack_versions = unsupported
        api.packs_lookup("forgepack")
        wait_threads("maestro-pack-lookup")
        check("unsupported pack message passed through",
              "needs Forge" in window.pushed("packImport.onError")[-1]["message"])

        def unreachable(text):
            raise mrpack.PackUnavailable("Couldn't reach Modrinth. Check your internet connection and try again.")

        mrpack.resolve_pack_source = unreachable
        api.packs_lookup("anything")
        wait_threads("maestro-pack-lookup")
        check("offline lookup message", "internet connection" in window.pushed("packImport.onError")[-1]["message"])

        # The earlier successful lookup's choices are what Install uses.
        check("unknown version refused", not api.packs_install({"kind": "modrinth", "versionId": "nope"}).get("ok"))
        check("missing file refused", not api.packs_install({"kind": "file", "path": str(tmp / "gone.mrpack")}).get("ok"))
        check("no kind refused", not api.packs_install({}).get("ok"))

        seen_dirs: list[Path] = []

        def fake_download(version, directory, on_progress=None, cancel_event=None, allow_prerelease=False):
            seen_dirs.append(Path(directory))
            target = Path(directory) / version.file_name
            target.write_bytes(b"pack")
            on_progress(installer.Progress("Downloading", 10, 10))
            return target

        installs: list[dict] = []

        def fake_install(pack_path, game_directory, on_progress=None, cancel_event=None, include_optional=True,
                         project_id=None, version_id=None, slug=None):
            installs.append({"optional": include_optional, "project": project_id, "version": version_id, "slug": slug})
            folder = Path(game_directory) / installer.INSTANCES_DIRNAME / "pack-test-pack"
            return mrpack.PackInstance(
                name="Test Pack", slug="test-pack", directory=folder, minecraft_version="1.21.1",
                loader_version="0.16.0", version_id_to_launch="fabric-loader-0.16.0-1.21.1",
            )

        mrpack.download_pack_version = fake_download
        mrpack.install_pack = fake_install
        check("install starts", api.packs_install({"kind": "modrinth", "versionId": "v2"}, False).get("ok"))
        wait_threads("maestro-pack-install")
        installed = window.pushed("packImport.onInstalled")
        check("installed pushed", installed and installed[-1]["variant"] == "pack:pack-test-pack"
              and installed[-1]["version"] == "1.21.1", str(installed[-1:]))
        check("install got the right version", installs and installs[-1] == {
            "optional": False, "project": "P1", "version": "v2", "slug": "test-pack"}, str(installs))
        check("download temp folder removed", seen_dirs and not seen_dirs[-1].exists())
        check("busy released after install", api._busy is False)
        check("result names the pack", any("pick it in the version menu" in s for s in window.scripts if "onResult" in s))

        def slow_install(pack_path, game_directory, on_progress=None, cancel_event=None, **_k):
            if not cancel_event.wait(5):
                raise AssertionError("never cancelled")
            raise mrpack.PackCancelled("cancelled")

        mrpack.install_pack = slow_install
        api.packs_install({"kind": "file", "path": str(good)})
        time.sleep(0.1)
        check("pack cancel accepted", api.packs_cancel().get("ok"))
        wait_threads("maestro-pack-install")
        check("cancel pushed", window.pushed("packImport.onCancelled"))
        check("busy released after pack cancel", api._busy is False)

        def bad_install(*_a, **_k):
            raise mrpack.UnsafePath("The pack tried to write outside its folder (../x).")

        mrpack.install_pack = bad_install
        api.packs_install({"kind": "file", "path": str(good)})
        wait_threads("maestro-pack-install")
        check("unsafe pack error shown", "outside its folder" in window.pushed("packImport.onError")[-1]["message"])
        check("busy released after pack error", api._busy is False)

        api._busy = True
        check("install refused while busy", not api.packs_install({"kind": "file", "path": str(good)}).get("ok"))
        api._busy = False
    finally:
        mrpack.resolve_pack_source, mrpack.list_pack_versions, mrpack.download_pack_version, mrpack.install_pack = real

    api.packs_files_dropped({"dataTransfer": {"files": [{"pywebviewFullPath": str(good)}, {"pywebviewFullPath": "b"}]}})
    dropped = window.pushed("packImport.onFileDropped")
    check("drop forwarded", dropped and dropped[-1]["path"] == str(good) and dropped[-1]["extra"] == 1)
    api.packs_files_dropped({"dataTransfer": {"files": []}})
    check("empty drop explained", ".mrpack" in window.pushed("packImport.onError")[-1]["message"])
    check("and marked as one, so it can't end a running install", window.pushed("packImport.onError")[-1].get("drop") is True)

    # Mods of an installed pack instance resolve to its own folder.
    folder = game / installer.INSTANCES_DIRNAME / "pack-test-pack"
    folder.mkdir(parents=True)
    (folder / mrpack.PACK_INFO_NAME).write_text(json.dumps({
        "format": mrpack.PACK_INFO_FORMAT, "name": "Test Pack", "minecraft": "1.21.1",
        "launch_version_id": "fabric-loader-0.16.0-1.21.1", "fabric_loader": "0.16.0",
    }), encoding="utf-8")
    make_jar(folder / "mods" / "packmod.jar", "packmod", "Pack Mod", "1")
    modmanager.list_mods = local_list
    try:
        api.mods_list("1.21.1", "pack:pack-test-pack")
        wait_threads("maestro-mods-list")
        listing = window.pushed("modManager.onList")[-1]
        check("pack mods listed", [m["fileName"] for m in listing["mods"]] == ["packmod.jar"]
              and "Test Pack" in listing["title"], str(listing))
    finally:
        modmanager.list_mods = _REAL_LIST_MODS
    choices = api.extra_version_choices()
    check("version choices include the pack", choices.get("ok") and any(
        c["variant"] == "pack:pack-test-pack" for c in choices["choices"]), str(choices))


# ---------------------------------------------------------------- servers


def test_servers(tmp: Path) -> None:
    print("servers")
    game = tmp / "game-servers"
    game.mkdir()
    api, window = make_api(game)
    data = web.data_dir()
    check("data dir is the temp APPDATA", str(data).startswith(_APPDATA.name))

    check("empty list", api.servers_list() == {"ok": True, "servers": []})
    check("name required", not api.servers_save({"name": "", "address": "a.com"}).get("ok"))
    check("address required", not api.servers_save({"name": "A", "address": ""}).get("ok"))
    bad = api.servers_save({"name": "A", "address": "bad host/x"})
    check("bad address refused", not bad.get("ok") and bad.get("error"), str(bad))

    a = api.servers_save({"name": "Alpha", "address": "alpha.example.com", "version": "1.21.1", "variant": "fabric"})
    noversion = api.servers_save({"name": "Beta", "address": "beta.example.com:25570"})
    check("version required", not noversion.get("ok") and "version" in noversion.get("error", ""), str(noversion))
    b = api.servers_save({"name": "Beta", "address": "beta.example.com:25570", "version": "1.20.4", "variant": "vanilla"})
    check("add ok", a.get("ok") and b.get("ok"), f"{a} {b}")
    listing = api.servers_list()["servers"]
    check("two saved, in order", [s["name"] for s in listing] == ["Alpha", "Beta"])
    check("port parsed", listing[1]["port"] == 25570 and listing[1]["host"] == "beta.example.com")
    check("version label", listing[0]["versionLabel"] == "Fabric 1.21.1" and listing[1]["versionLabel"] == "Vanilla 1.20.4",
          str(listing))
    check("stored in servers.json", (data / servers.SERVERS_FILENAME).is_file())

    edited = api.servers_save({"id": listing[1]["id"], "name": "Beta 2", "address": "beta.example.com",
                               "version": "1.21.1", "variant": "optimized"})
    check("edit ok", edited.get("ok") and edited["server"]["name"] == "Beta 2" and edited["server"]["port"] == 25565, str(edited))

    moved = api.servers_move(listing[1]["id"], -1)
    check("move up", moved.get("ok") and [s["name"] for s in moved["servers"]] == ["Beta 2", "Alpha"])
    check("move unknown refused", not api.servers_move("nope", 1).get("ok"))

    # Ping: § codes stripped, a non-PNG favicon dropped.
    real_ping = servers.ping_many
    pinged: list = []

    def fake_ping(entries, max_workers=8, timeout=3.0, on_result=None):
        entries = list(entries)
        pinged.append(entries)
        return [
            servers.ServerStatus(host=e.host, port=e.port, online=(i == 0), players_online=3, players_max=20,
                                 motd="§aHello §lworld", latency_ms=42,
                                 favicon="javascript:alert(1)" if i == 0 else None,
                                 error=None if i == 0 else "Couldn't connect.")
            for i, e in enumerate(entries)
        ]

    servers.ping_many = fake_ping
    try:
        check("ping starts", api.servers_ping().get("ok"))
        wait_threads("maestro-servers-ping")
        results = window.pushed("serverList.onPing")[-1]["results"]
        first = results[moved["servers"][0]["id"]]
        check("ping results keyed by id", len(results) == 2 and first["online"] is True and first["latency_ms"] == 42)
        check("motd stripped", first["motd"] == "Hello world", first["motd"])
        check("unsafe favicon dropped", first["favicon"] is None)
        check("offline reason kept", results[moved["servers"][1]["id"]]["error"] == "Couldn't connect.")
        check("ping_many got saved entries", pinged and len(pinged[-1]) == 2)
    finally:
        servers.ping_many = real_ping

    # Import from Minecraft's servers.dat files.
    (game / "servers.dat").write_bytes(b"x")
    opt = game / installer.INSTANCES_DIRNAME / "1.21.1-optimized"
    opt.mkdir(parents=True)
    (opt / "servers.dat").write_bytes(b"y")
    real_import = servers.import_servers_dat

    def fake_import(path):
        if Path(path).parent == game:
            return [("Alpha again", "alpha.example.com"), ("Gamma", "gamma.example.com:25566")]
        return [("Gamma dup", "gamma.example.com:25566"), ("Delta", "delta.example.com")]

    servers.import_servers_dat = fake_import
    try:
        scan = api.servers_import_scan()
        cands = {c["name"]: c for c in scan["candidates"]}
        check("scan found unique servers", sorted(cands) == ["Alpha again", "Delta", "Gamma"], str(scan))
        check("already saved marked", cands["Alpha again"]["saved"] is True and cands["Gamma"]["saved"] is False)
        check("instance variant inferred", cands["Delta"]["variant"] == "optimized" and cands["Delta"]["version"] == "1.21.1")
        refused = api.servers_import_add([cands["Gamma"]])
        check("game-folder import needs a selection", refused["added"] == 0 and "beside Play" in refused["errors"][0], str(refused))
        added = api.servers_import_add([cands["Gamma"], cands["Delta"], {"name": "Bad", "address": "bad host/"}],
                                       "1.20.4", "vanilla")
        check("import added two, reported one", added["added"] == 2 and len(added["errors"]) == 1, str(added))
        names = [s["name"] for s in added["servers"]]
        check("imported appended", names[-2:] == ["Gamma", "Delta"], str(names))
        gamma = next(s for s in added["servers"] if s["name"] == "Gamma")
        delta = next(s for s in added["servers"] if s["name"] == "Delta")
        check("game-folder import uses the selection", gamma["version"] == "1.20.4" and gamma["variant"] == "vanilla"
              and gamma["port"] == 25566, str(gamma))
        check("instance import keeps its own version", delta["variant"] == "optimized" and delta["version"] == "1.21.1")
    finally:
        servers.import_servers_dat = real_import

    # Join hands the server to play().
    calls: list = []

    def fake_play(version, variant, memory_mb, join=None, accept_warnings=False):
        calls.append((version, variant, memory_mb, join))
        return {"ok": True}

    api.play = fake_play
    alpha = next(s for s in api.servers_list()["servers"] if s["name"] == "Alpha")
    result = api.servers_join(alpha["id"], 4096)
    check("join ok", result.get("ok"), str(result))
    check("join passed through", calls[-1] == ("1.21.1", "fabric", 4096, {"host": "alpha.example.com", "port": 25565}),
          str(calls[-1:]))
    api.servers_join(gamma["id"], 2048)
    check("join uses the server's port", calls[-1][:2] == ("1.20.4", "vanilla") and calls[-1][3]["port"] == 25566)
    check("unknown server refused", not api.servers_join("nope").get("ok"))
    del api.play
    import inspect
    check("real play() accepts join", "join" in inspect.signature(web.Api.play).parameters)

    # A damaged entry is backed up once, not on every list/ping.
    data_dir = Path(web.data_dir())
    store = servers.servers_path(data_dir)
    original = store.read_bytes()
    try:
        payload = json.loads(original.decode("utf-8"))
        payload["servers"].append({"name": "", "host": ""})
        store.write_bytes(json.dumps(payload).encode("utf-8"))
        for _ in range(3):
            api.servers_list()
        backups = list(data_dir.glob(servers.SERVERS_FILENAME + ".damaged-*"))
        check("damaged list backed up only once", len(backups) == 1, str(backups))
    finally:
        store.write_bytes(original)
        for leftover in data_dir.glob(servers.SERVERS_FILENAME + ".damaged-*"):
            leftover.unlink()

    # launcher.log goes to whoever helps: it never says which servers are saved.
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(handler.format(record))
    saved = {name: getattr(servers, name) for name in ("add_server", "remove_server")}

    def broken(*_args, **_kwargs):
        raise RuntimeError("the disk went away")

    api_extra.LOG.disabled = False
    api_extra.LOG.addHandler(handler)
    try:
        for name in saved:
            setattr(servers, name, broken)
        address = "den.friend-home.net"
        failed = [api.servers_import_add([{"address": address}], "1.21.1", "vanilla")["errors"],
                  not api.servers_save({"name": address, "address": address, "version": "1.21.1", "variant": "fabric"})["ok"],
                  not api.servers_delete(gamma["id"])["ok"]]
    finally:
        for name, function in saved.items():
            setattr(servers, name, function)
        api_extra.LOG.removeHandler(handler)
        api_extra.LOG.disabled = True
    text = "\n".join(records)
    check("unexpected failures are logged and reported", all(failed) and len(records) == 3, str(records))
    check("without the server's name or address", "friend-home" not in text and "Gamma" not in text, text)

    # Delete: declined, then confirmed.
    api._confirm = lambda _t, _m, **_kw: False
    check("delete declined", api.servers_delete(alpha["id"]).get("cancelled"))
    api._confirm = lambda _t, _m, **_kw: True
    deleted = api.servers_delete(alpha["id"])
    check("delete confirmed", deleted.get("ok") and all(s["id"] != alpha["id"] for s in deleted["servers"]))
    check("delete unknown refused", not api.servers_delete("nope").get("ok"))


# ------------------------------------------------------------------- page


def test_page_wiring() -> None:
    print("page wiring")
    index = (ROOT / "gui_web" / "web" / "index.html").read_text(encoding="utf-8")
    check("extra.js loads after app.js", 0 <= index.find('src="app.js"') < index.find('src="extra.js"'))
    check("extra.css linked", 'href="extra.css"' in index)
    script = (ROOT / "gui_web" / "web" / "extra.js").read_text(encoding="utf-8")
    script += (ROOT / "gui_web" / "web" / "instances.js").read_text(encoding="utf-8")
    called = set(re.findall(r"bridge\.([a-z_]+)\(", script))
    missing = sorted(name for name in called if not callable(getattr(web.Api, name, None)))
    check("every bridge call exists on Api", called and not missing, str(missing))
    handlers = set(re.findall(r"\"(?:modManager|packImport|serverList)\", \"(on[A-Za-z]+)\"",
                              (ROOT / "gui_web" / "api_extra.py").read_text(encoding="utf-8")))
    missing_js = sorted(h for h in handlers if f"{h}:" not in script)
    check("every pushed event has a page handler", handlers and not missing_js, str(missing_js))
    check("mod delete has a double-click guard", "deletingMod" in script)
    check("pack Install is disabled before the call",
          0 <= script.find("setPackInstalling(true);") < script.find("bridge.packs_install(") and
          "packInstallButton.disabled = on;" in script)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="maestro-test-extra-") as name:
        tmp = Path(name)
        test_mod_manager(tmp)
        test_packs(tmp)
        test_servers(tmp)
    test_page_wiring()
    print(f"\n{_passed} passed, {_failed} failed")
    if _failed:
        print("FAILED")
        return 1
    print("PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
