"""Per-instance mod management test (core/modmanager.py).

Offline part: builds fake mod jars in a throwaway instance and checks listing
(metadata, icons, enabled/disabled), enable/disable with name collisions and a
locked file, delete with path validation, and that listing still works when
Modrinth can't be reached.

Online part (real Modrinth): downloads an OLD Lithium for 1.21.1 (enabled) and
an OLD Sodium for 1.21.1 (disabled) into the instance, then checks list_mods
identifies them, check_updates offers newer builds, update_all replaces both
-- Sodium staying disabled -- and never touches an unknown jar.

    python scripts/test_modmanager.py

Temp folders go under MAESTRO_TEST_TMP if set, else the system temp folder.
Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import mods as core_mods  # noqa: E402
from core.modmanager import (  # noqa: E402
    IDENTIFIED,
    UNKNOWN,
    UNREACHABLE,
    UNTRACKED,
    UP_TO_DATE,
    UPDATE_AVAILABLE,
    ModManagerError,
    ModManagerUnavailable,
    check_updates,
    delete_mod,
    list_mods,
    modrinth_unreachable,
    set_enabled,
    update_all,
)

_passed = 0
_failed = 0

# A 1x1 transparent PNG.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


def check(label: str, condition: bool, detail: str = "") -> None:
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed += 1
        print(f"  FAIL  {label}{'  -- ' + detail if detail else ''}")


def raises(func, exc_type=ModManagerError) -> tuple[bool, str]:
    try:
        func()
    except exc_type as exc:
        return True, str(exc)
    except Exception as exc:  # wrong type is a failure, show it
        return False, f"{type(exc).__name__}: {exc}"
    return False, "no exception"


def make_jar(path: Path, mod_id: str, name: str, icon: bool = False, extra: str = "") -> Path:
    meta = {"schemaVersion": 1, "id": mod_id, "name": name, "version": "1.0.0",
            "description": f"{name} does things"}
    if icon:
        meta["icon"] = f"assets/{mod_id}/icon.png"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", json.dumps(meta))
        if icon:
            archive.writestr(f"assets/{mod_id}/icon.png", PNG)
        archive.writestr(f"{mod_id}/Main.class", b"\xca\xfe\xba\xbe" + extra.encode())
    return path


def temp_root() -> Path:
    base = os.environ.get("MAESTRO_TEST_TMP")
    if base:
        Path(base).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="maestro-modmgr-", dir=base or None))


def sha512(path: Path) -> str:
    return hashlib.sha512(path.read_bytes()).hexdigest()


def offline_tests(root: Path) -> None:
    instance = root / "instance-offline"
    mods = instance / "mods"
    mods.mkdir(parents=True)

    print("\nListing\n")
    check("an instance with no mods folder lists nothing", list_mods(root / "nope", identify=False) == [])
    make_jar(mods / "alpha.jar", "alpha", "Alpha Mod", icon=True)
    make_jar(mods / "beta.jar.disabled", "beta", "Beta Mod")
    (mods / "notes.txt").write_text("not a mod")
    (mods / "broken.jar").write_bytes(b"this is not a zip")
    listed = {m.file_name: m for m in list_mods(instance, identify=False)}
    check("lists .jar and .jar.disabled, ignores other files",
          set(listed) == {"alpha.jar", "beta.jar.disabled", "broken.jar"}, str(sorted(listed)))
    alpha = listed["alpha.jar"]
    check("reads name/version/description/id", alpha.name == "Alpha Mod" and alpha.version == "1.0.0"
          and alpha.mod_id == "alpha" and "does things" in alpha.description)
    check("icon becomes a data: URL", (alpha.icon_data_url or "").startswith("data:image/png;base64,"))
    check("hashes are filled in", alpha.sha512 == sha512(mods / "alpha.jar") and len(alpha.sha1) == 40)
    check("disabled mod reported disabled", listed["beta.jar.disabled"].enabled is False)
    check("a broken jar is listed, not fatal", listed["broken.jar"].name == "")

    print("\nEnable / disable\n")
    new = set_enabled(instance, "alpha.jar", False)
    check("disable renames to .jar.disabled", new == "alpha.jar.disabled"
          and (mods / "alpha.jar.disabled").is_file() and not (mods / "alpha.jar").exists())
    check("disabling again is a no-op", set_enabled(instance, "alpha.jar.disabled", False) == "alpha.jar.disabled")
    new = set_enabled(instance, "alpha.jar.disabled", True)
    check("enable renames back", new == "alpha.jar" and (mods / "alpha.jar").is_file())

    make_jar(mods / "gamma.jar", "gamma", "Gamma", extra="one")
    make_jar(mods / "gamma.jar.disabled", "gamma", "Gamma", extra="two")
    before = (sha512(mods / "gamma.jar"), sha512(mods / "gamma.jar.disabled"))
    ok, message = raises(lambda: set_enabled(instance, "gamma.jar", False))
    check("collision raises a clear error", ok and "already" in message, message)
    ok2, _ = raises(lambda: set_enabled(instance, "gamma.jar.disabled", True))
    after = (sha512(mods / "gamma.jar"), sha512(mods / "gamma.jar.disabled"))
    check("collision in either direction deletes and renames nothing", ok2 and before == after)

    handle = (mods / "alpha.jar").open("rb")
    try:
        ok, message = raises(lambda: set_enabled(instance, "alpha.jar", False))
    finally:
        handle.close()
    check("a locked jar says to close Minecraft", ok and "Close Minecraft" in message, message)
    check("the locked jar is untouched", (mods / "alpha.jar").is_file())

    ok, message = raises(lambda: set_enabled(instance, "missing.jar", True))
    check("a missing file gives a plain error", ok and "no longer" in message, message)

    print("\nDelete and path validation\n")
    outside = instance / "outside.jar"
    make_jar(outside, "outside", "Outside")
    (root / "top.jar").write_bytes(b"x")
    bad_names = ["../outside.jar", "..\\outside.jar", str(outside), "C:\\Windows\\win.ini",
                 "sub/alpha.jar", "\\\\server\\share\\x.jar", "", ".", "..", "alpha.jar\x00.txt",
                 "notes.txt", "alpha.jar:stream", "../../top.jar", "..", "mods/alpha.jar"]
    for name in bad_names:
        ok, message = raises(lambda n=name: delete_mod(instance, n, use_recycle_bin=False))
        check(f"refuses to delete {name!r}", ok, message)
    check("nothing outside mods/ was removed", outside.is_file() and (root / "top.jar").is_file())
    check("delete without the recycle bin unlinks", delete_mod(instance, "gamma.jar", use_recycle_bin=False)
          is False and not (mods / "gamma.jar").exists())
    recycled = delete_mod(instance, "gamma.jar.disabled")
    check("delete sends to the Recycle Bin on Windows", recycled is (os.name == "nt")
          and not (mods / "gamma.jar.disabled").exists())
    ok, message = raises(lambda: delete_mod(instance, "gamma.jar"))
    check("deleting a missing file is a plain error", ok and "no longer" in message, message)

    print("\nOffline listing\n")
    session = core_mods._get_session()
    saved = dict(session.proxies)
    session.proxies.update({"https": "http://127.0.0.1:9", "http": "http://127.0.0.1:9"})
    try:
        mods_offline = list_mods(instance)
        check("list works when Modrinth is unreachable", len(mods_offline) >= 2)
        check("every mod is marked unreachable", all(m.modrinth_status == UNREACHABLE for m in mods_offline))
        check("modrinth_unreachable() says so", modrinth_unreachable(mods_offline))
        ok, message = raises(lambda: check_updates(instance, "1.21.1"), ModManagerUnavailable)
        check("check_updates offline raises a plain 'unavailable' error",
              ok and "internet" in message, message)
    finally:
        session.proxies.clear()
        session.proxies.update(saved)


def old_version(project: str, minecraft: str) -> dict:
    versions = core_mods._api_get(
        f"/project/{project}/version",
        {"game_versions": json.dumps([minecraft]), "loaders": json.dumps(["fabric"])},
    )
    versions = [v for v in versions if minecraft in v["game_versions"] and "fabric" in v["loaders"]]
    versions.sort(key=lambda v: v["date_published"])
    if len(versions) < 2:
        raise RuntimeError(f"{project} has fewer than two builds for {minecraft}")
    return versions[0]


def fetch(version: dict, destination: Path) -> None:
    primary = next(f for f in version["files"] if f["primary"])
    data = core_mods._get_session().get(primary["url"], timeout=60).content
    assert hashlib.sha512(data).hexdigest() == primary["hashes"]["sha512"]
    destination.write_bytes(data)


def online_tests(root: Path) -> None:
    print("\nModrinth: identify, check and update (network)\n")
    instance = root / "instance-online"
    mods = instance / "mods"
    mods.mkdir(parents=True)

    lithium = old_version("lithium", "1.21.1")
    sodium = old_version("sodium", "1.21.1")
    lithium_name = next(f for f in lithium["files"] if f["primary"])["filename"]
    sodium_name = next(f for f in sodium["files"] if f["primary"])["filename"]
    fetch(lithium, mods / lithium_name)
    fetch(sodium, mods / (sodium_name + ".disabled"))
    make_jar(mods / "homemade.jar", "homemade", "Homemade")
    homemade_hash = sha512(mods / "homemade.jar")
    print(f"    old lithium: {lithium['version_number']}, old sodium: {sodium['version_number']}")

    listed = {m.file_name: m for m in list_mods(instance)}
    lith = listed[lithium_name]
    check("old Lithium identified on Modrinth", lith.modrinth_status == IDENTIFIED
          and lith.project_title == "Lithium" and lith.modrinth_version_id == lithium["id"],
          f"{lith.modrinth_status} {lith.project_title}")
    check("project icon URL fetched", bool(lith.project_icon_url))
    check("disabled Sodium identified too", listed[sodium_name + ".disabled"].modrinth_status == IDENTIFIED)
    check("homemade jar is 'unknown', not an error", listed["homemade.jar"].modrinth_status == UNKNOWN)
    check("modrinth_unreachable() is False online", not modrinth_unreachable(list(listed.values())))

    updates = {u.file_name: u for u in check_updates(instance, "1.21.1")}
    lu = updates[lithium_name]
    check("check_updates offers a newer Lithium", lu.status == UPDATE_AVAILABLE
          and lu.new_version_id != lithium["id"] and bool(lu.new_file_url) and bool(lu.new_file_sha512),
          f"{lu.status} {lu.new_version_number}")
    su = updates[sodium_name + ".disabled"]
    check("and a newer Sodium for the disabled jar", su.status == UPDATE_AVAILABLE and su.enabled is False)
    check("homemade jar is untracked", updates["homemade.jar"].status == UNTRACKED)

    # A clash: a different file already sits where the new Lithium would go.
    clash = mods / str(lu.new_file_name)
    clash.write_bytes(b"someone else's file")
    progress: list[str] = []
    summary = update_all(instance, "1.21.1", "fabric", on_progress=lambda p: progress.append(p.status))
    check("a name clash fails that one mod with a message",
          any(name == lithium_name and "already" in msg for name, msg in summary.failed), str(summary.failed))
    check("the clashing file and the old jar are untouched",
          clash.read_bytes() == b"someone else's file" and (mods / lithium_name).is_file())
    new_sodium = str(su.new_file_name) + ".disabled"
    check("Sodium updated anyway and stays disabled",
          (sodium_name + ".disabled", new_sodium) in summary.updated and (mods / new_sodium).is_file()
          and not (mods / (sodium_name + ".disabled")).exists() and not (mods / str(su.new_file_name)).exists(),
          str(summary.updated))
    check("new Sodium matches Modrinth's sha512", sha512(mods / new_sodium) == su.new_file_sha512)
    check("progress was reported", len(progress) >= 2)

    clash.unlink()
    summary = update_all(instance, "1.21.1", "fabric")
    check("second run updates Lithium", (lithium_name, str(lu.new_file_name)) in summary.updated, str(summary))
    check("old Lithium jar is gone, new one verified", not (mods / lithium_name).exists()
          and sha512(mods / str(lu.new_file_name)) == lu.new_file_sha512)
    check("homemade jar skipped and untouched", "homemade.jar" in summary.skipped
          and sha512(mods / "homemade.jar") == homemade_hash)
    check("no temp or parked files left", not list(mods.glob(".*.part"))
          and not (mods / ".maestro-replaced").exists(), str(list(mods.iterdir())))

    after = {u.file_name: u.status for u in check_updates(instance, "1.21.1")}
    check("everything is up to date afterwards", after.get(str(lu.new_file_name)) == UP_TO_DATE
          and after.get(new_sodium) == UP_TO_DATE, str(after))

    print("\nCancel\n")
    (mods / str(lu.new_file_name)).unlink()
    fetch(lithium, mods / lithium_name)
    cancel = threading.Event()
    cancel.set()
    summary = update_all(instance, "1.21.1", "fabric", cancel_event=cancel)
    check("cancelled before starting changes nothing", summary.cancelled and not summary.updated
          and (mods / lithium_name).is_file() and lithium_name in summary.skipped)


def main() -> int:
    root = temp_root()
    print(f"Working in {root}")
    try:
        offline_tests(root)
        online_tests(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print(f"\n  {_passed} passed, {_failed} failed")
    if _failed:
        print("\nFAILED")
        return 1
    print("\nmodmanager PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
