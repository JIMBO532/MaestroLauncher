"""Repair: damaged game files come back, personal files are never touched.

Needs the internet. Installs Minecraft 1.21.1 into a game folder under the
temp directory (kept between runs as a cache, so only the first run downloads
~700 MB), then:

* corrupts the client jar, deletes a library and an asset object, runs a
  vanilla repair, and checks they are back while a world, options.txt and a
  screenshot are byte-for-byte unchanged;
* checks Cancel, both before starting and halfway through;
* installs Fabric, deletes the loader library and the profile JSON, and
  repairs the Fabric variant back to the same loader version;
* damages a Modrinth mod (repaired, via the index and via the file-name
  lookup) and a hand-made mod (left exactly as it is).

    python scripts/test_repair.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import installer, mods, preflight, repair  # noqa: E402
from core.installer import Progress  # noqa: E402

VERSION = "1.21.1"
CACHE = Path(tempfile.gettempdir()) / "maestro-test-repair-cache"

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


def sha1(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()


def personal_files(game: Path, instance: Path) -> list[Path]:
    files = [
        instance / "saves" / "My World" / "level.dat",
        instance / "options.txt",
        instance / "screenshots" / "2026-12-17_10.00.00.png",
        instance / "config" / "sodium-options.json",
        instance / "resourcepacks" / "pack.zip",
        game / "options.txt",
    ]
    for number, path in enumerate(files):
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"personal data {number}".encode() * 50)
    return files


class Ticks:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.count = 0

    def __call__(self, progress: Progress) -> None:
        self.count += 1
        if not self.statuses or self.statuses[-1] != progress.status:
            self.statuses.append(progress.status)


def test_vanilla(game: Path) -> None:
    print(f"vanilla repair of {VERSION}")
    installer.install_version(VERSION, game)
    instance = installer.instance_directory(VERSION, game)
    personal = personal_files(game, instance)
    before = {path: sha1(path) for path in personal}

    data = json.loads((game / "versions" / VERSION / f"{VERSION}.json").read_text(encoding="utf-8"))
    jar = game / "versions" / VERSION / f"{VERSION}.jar"
    jar_sha1 = data["downloads"]["client"]["sha1"]
    library_info = next(
        lib["downloads"]["artifact"]
        for lib in data["libraries"]
        if "rules" not in lib and (lib.get("downloads") or {}).get("artifact")
    )
    library = game / "libraries" / library_info["path"]
    index = json.loads((game / "assets" / "indexes" / f"{data['assets']}.json").read_text())
    asset_hash = next(iter(index["objects"].values()))["hash"]
    asset = game / "assets" / "objects" / asset_hash[:2] / asset_hash

    check("healthy before damage", preflight.integrity_problems(VERSION, game) == [])
    with jar.open("r+b") as handle:  # corrupt the middle and chop the end
        handle.seek(1000)
        handle.write(b"\x00" * 4096)
        handle.truncate(jar.stat().st_size // 2)
    library.unlink()
    asset.unlink()
    problems = preflight.integrity_problems(VERSION, game)
    check("preflight sees the damage", len(problems) >= 3, str(problems))
    result = preflight.run_preflight(game, VERSION, "vanilla", 2048, instance)
    install = next(c for c in result.checks if c.id == "install")
    check("preflight blocks with repair", install.status == "block" and install.fix == "repair")

    ticks = Ticks()
    summary = repair.repair_instance(game, VERSION, "vanilla", instance, on_progress=ticks)
    print(f"    {summary.text}")
    check("jar restored", sha1(jar) == jar_sha1)
    check("library restored", library.is_file() and sha1(library) == library_info["sha1"])
    check("asset restored", asset.is_file() and sha1(asset) == asset_hash)
    check("counted the repairs", summary.repaired_files >= 3, str(summary.repaired_files))
    check("counted the checks", summary.checked_files > 1000, str(summary.checked_files))
    check("summary text", summary.text.startswith("Checked ") and summary.text.endswith("Ready to play."), summary.text)
    check("progress reported", ticks.count > 10 and any("Checking" in s for s in ticks.statuses), str(ticks.statuses[:5]))
    check("integrity clean after", preflight.integrity_problems(VERSION, game) == [])
    check("personal files untouched", all(sha1(path) == digest for path, digest in before.items()))

    again = repair.repair_instance(game, VERSION, "vanilla", instance)
    check("second repair finds nothing to fix", again.repaired_files == 0, again.text)
    check("summary serialises", again.to_dict()["ready"] is True)


def test_cancel(game: Path) -> None:
    print("cancel")
    instance = installer.instance_directory(VERSION, game)
    event = threading.Event()
    event.set()
    try:
        repair.repair_instance(game, VERSION, "vanilla", instance, cancel_event=event)
        check("pre-set cancel raises", False)
    except repair.RepairCancelled as exc:
        check("pre-set cancel raises RepairCancelled", "cancelled" in str(exc))

    event = threading.Event()
    seen = {"n": 0}

    def cancel_midway(progress: Progress) -> None:
        seen["n"] += 1
        if seen["n"] == 200:
            event.set()

    try:
        repair.repair_instance(game, VERSION, "vanilla", instance, on_progress=cancel_midway, cancel_event=event)
        check("mid-run cancel raises", False)
    except repair.RepairCancelled:
        check("mid-run cancel raises RepairCancelled", seen["n"] < 1000, str(seen["n"]))
    check("RepairCancelled is a RepairError", issubclass(repair.RepairCancelled, repair.RepairError))
    check("game still healthy after cancel", preflight.integrity_problems(VERSION, game) == [])


def test_fabric(game: Path) -> None:
    print("Fabric repair")
    existing = preflight.find_profile_id(VERSION, "fabric", game)
    profile = existing or installer.install_fabric_loader(VERSION, game)
    loader = preflight.fabric_loader_version(profile, game)
    check("Fabric installed", profile.startswith("fabric-loader-") and loader is not None, profile)
    loader_jar = game / "libraries" / "net" / "fabricmc" / "fabric-loader" / loader / f"fabric-loader-{loader}.jar"
    profile_json = game / "versions" / profile / f"{profile}.json"
    loader_jar.unlink()
    profile_json.write_text("{ not json")
    check("preflight sees broken Fabric", preflight.integrity_problems(profile, game) != [])

    instance = installer.instance_directory(VERSION, game)
    summary = repair.repair_instance(game, VERSION, "fabric", instance)
    print(f"    {summary.text}")
    check("same Fabric profile back", summary.profile_id == profile, str(summary.profile_id))
    check("loader library back", loader_jar.is_file())
    check("profile JSON back", json.loads(profile_json.read_text(encoding="utf-8"))["id"] == profile)
    check("Fabric healthy after", preflight.integrity_problems(profile, game) == [])


def test_mods(game: Path) -> None:
    print("mod repair")
    instance = installer.instance_directory(VERSION, game)
    folder = instance / "mods"
    if folder.exists():
        shutil.rmtree(folder)
    (instance / repair.MOD_INDEX_NAME).unlink(missing_ok=True)
    known = mods.install_project("lithium", VERSION, instance, loader="fabric", project_type="mod")
    good_sha1 = sha1(known)
    local = folder / "my-own-mod.jar"
    local.write_bytes(b"this was never a zip")
    disabled_local = folder / "other-thing.jar.disabled"
    disabled_local.write_bytes(b"garbage too")

    result = repair.repair_mods(instance, VERSION)
    check("first pass: checked 3", result.checked == 3, str(result))
    check("first pass: local junk reported", sorted(result.unrepairable) == sorted([local.name, disabled_local.name]))
    index = json.loads((instance / repair.MOD_INDEX_NAME).read_text())
    check("index records the Modrinth mod", index.get(known.name, {}).get("sha1") == good_sha1, str(index))
    check("local junk untouched", local.read_bytes() == b"this was never a zip")

    known.write_bytes(known.read_bytes()[:1000])
    result = repair.repair_mods(instance, VERSION)
    check("damaged Modrinth mod repaired via index", known.name in result.repaired and sha1(known) == good_sha1, str(result))
    check("local junk still untouched", local.read_bytes() == b"this was never a zip" and disabled_local.read_bytes() == b"garbage too")
    check("no part files left", not list(folder.glob("*.part")))

    (instance / repair.MOD_INDEX_NAME).unlink()
    known.write_bytes(b"PK\x03\x04 broken")
    result = repair.repair_mods(instance, VERSION)
    check("damaged mod repaired by file name", known.name in result.repaired and sha1(known) == good_sha1, str(result))

    disabled = known.with_name(known.name + ".disabled")
    known.rename(disabled)
    disabled.write_bytes(b"")
    result = repair.repair_mods(instance, VERSION)
    check("disabled mod repaired and stays disabled", disabled.name in result.repaired and sha1(disabled) == good_sha1
          and not known.exists(), str(result))

    summary = repair.RepairSummary(checked_files=10, repaired_files=1, mods_checked=3, mods_unrepairable=[local.name])
    check("summary names unrepairable mods", local.name in summary.text and not summary.ready, summary.text)
    check("summary number format", repair.RepairSummary(checked_files=1842, repaired_files=3).text
          == "Checked 1,842 files, repaired 3. Ready to play.")


def test_snapshot_logic() -> None:
    print("snapshot diff")
    before = {"a": (1, 1, None), "b": (2, 2, "x"), "c": (3, 3, None)}
    after = {"a": (1, 1, None), "b": (2, 9, "x"), "c": (4, 4, None), "d": (1, 1, None)}
    check("rewritten-identical ignored, changed + new counted", repair.changed_files(before, after) == ["c", "d"])


def main() -> int:
    test_snapshot_logic()
    game = CACHE / "game"
    print(f"game folder: {game} (kept as a download cache)")
    try:
        test_vanilla(game)
        test_cancel(game)
        test_fabric(game)
        test_mods(game)
    except (repair.RepairError, installer.InstallError, mods.ModError) as exc:
        check("no unexpected error", False, f"{type(exc).__name__}: {exc}")
    print(f"\n{_passed} passed, {_failed} failed")
    if _failed:
        print("FAILED")
        return 1
    print("PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
