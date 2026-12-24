"""Regression test for the "wouldn't launch until he removed his resource
packs" report: a new user's .minecraft, or a version's instance folder, can
have real content already sitting where link_shared_data() wants to put a
junction. That content must end up migrated or left alone -- never lost,
never the reason a launch fails.

Covers three shapes of pre-existing content:

  1. The instance's own resourcepacks/saves already have real files in them
     before this instance has ever been linked (Minecraft or a person put
     them there directly).
  2. The traditional root-level .minecraft/resourcepacks, .minecraft/saves
     etc. already have real content from playing vanilla -- or any other
     launcher -- against this same directory before MaestroLauncher ever
     touched it.
  3. Both sides already have a same-named world: a real collision, which
     has no lossless automatic answer and must be reported, not silently
     resolved by deleting one copy.

    python scripts/test_link_shared_data_preexisting_content.py
"""

from __future__ import annotations

import os
import _winapi
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import installer  # noqa: E402

TARGET = Path(__file__).resolve().parent.parent / "test_link_preexisting"
PACK_BYTES = b"PK\x03\x04fake resource pack contents for a test, not a real zip"
WORLD_FILES = ("level.dat", "session.lock")


def _make_world(path: Path, marker: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for name in WORLD_FILES:
        (path / name).write_bytes(marker.encode("utf-8"))


def test_instance_already_populated() -> list[str]:
    """resourcepacks/ and saves/ already have real files before this
    instance has ever been linked. Everything must survive, and both
    folders must end up shared."""
    problems = []
    directory = TARGET / "case1"
    instance = installer.instance_directory("26.2", directory)
    (instance / "resourcepacks").mkdir(parents=True)
    (instance / "resourcepacks" / "MyPack.zip").write_bytes(PACK_BYTES)
    _make_world(instance / "saves" / "New World", "instance-world")

    notes = installer.link_shared_data(instance, directory)
    if notes:
        problems.append(f"case1: unexpected notes for a collision-free merge: {notes}")

    shared = installer.shared_data_directory(directory)
    if not (shared / "resourcepacks" / "MyPack.zip").is_file():
        problems.append("case1: MyPack.zip did not end up in the shared folder")
    if (shared / "resourcepacks" / "MyPack.zip").read_bytes() != PACK_BYTES:
        problems.append("case1: MyPack.zip's content changed during the move")
    if not (shared / "saves" / "New World" / "level.dat").is_file():
        problems.append("case1: New World did not end up in the shared folder")
    if not os.path.isjunction(str(instance / "resourcepacks")):
        problems.append("case1: instance resourcepacks is not a junction afterward")
    if not os.path.isjunction(str(instance / "saves")):
        problems.append("case1: instance saves is not a junction afterward")

    return problems


def test_root_already_populated() -> list[str]:
    """The traditional .minecraft/resourcepacks, .minecraft/saves and
    .minecraft/mods already have real content -- someone who played vanilla,
    or used any other launcher, before ever opening MaestroLauncher. A
    brand-new instance must see that content through its junction; mods
    must be left exactly where they are, not merged blind."""
    problems = []
    directory = TARGET / "case2"
    (directory / "resourcepacks").mkdir(parents=True)
    (directory / "resourcepacks" / "OldPack.zip").write_bytes(PACK_BYTES)
    _make_world(directory / "saves" / "Old World", "root-world")
    (directory / "options.txt").write_text("fov:90\n", encoding="utf-8")
    (directory / "mods").mkdir(parents=True)
    (directory / "mods" / "old-mod-for-a-different-version.jar").write_bytes(b"jar")

    instance = installer.instance_directory("26.2", directory)
    notes = installer.link_shared_data(instance, directory)

    shared = installer.shared_data_directory(directory)
    if not (shared / "resourcepacks" / "OldPack.zip").is_file():
        problems.append("case2: root OldPack.zip was not migrated into the shared folder")
    if not (shared / "saves" / "Old World" / "level.dat").is_file():
        problems.append("case2: root Old World was not migrated into the shared folder")
    if not (instance / "resourcepacks" / "OldPack.zip").is_file():
        problems.append("case2: the new instance cannot see the migrated pack through its junction")
    if not (shared / "options.txt").is_file():
        problems.append("case2: root options.txt was not adopted as the shared copy")

    # mods is the one folder that must NOT be touched: mixing an unknown
    # version's jars into a fresh instance is exactly the bug per-instance
    # mods exists to prevent.
    root_mod = directory / "mods" / "old-mod-for-a-different-version.jar"
    if not root_mod.is_file():
        problems.append("case2: root mods jar was moved or deleted -- it must be left alone")
    if (instance / "mods" / "old-mod-for-a-different-version.jar").exists():
        problems.append("case2: root mod leaked into the new instance's mods folder")
    if not any("mods" in note and "left untouched" in note for note in notes):
        problems.append(f"case2: no note about the untouched root mods folder: {notes}")

    return problems


def test_genuine_collision_is_preserved_not_lost() -> list[str]:
    """Root and the instance both already have a world called the same
    thing. There is no automatic way to pick a winner, so both copies must
    survive on disk and the situation must be reported -- not resolved by
    quietly deleting one of them."""
    problems = []
    directory = TARGET / "case3"
    _make_world(directory / "saves" / "New World", "root-version")

    instance = installer.instance_directory("26.2", directory)
    _make_world(instance / "saves" / "New World", "instance-version")

    notes = installer.link_shared_data(instance, directory)

    if not any("New World" in note for note in notes):
        problems.append(f"case3: no note raised about the colliding world: {notes}")

    # Neither copy may vanish: this is the one situation with no lossless
    # automatic answer, so both must still be exactly as they were.
    instance_copy = instance / "saves" / "New World" / "level.dat"
    if not instance_copy.is_file() or instance_copy.read_bytes() != b"instance-version":
        problems.append("case3: the instance's own New World was lost or altered")

    shared = installer.shared_data_directory(directory)
    shared_copy = shared / "saves" / "New World" / "level.dat"
    if not shared_copy.is_file() or shared_copy.read_bytes() != b"root-version":
        problems.append("case3: the root's New World was lost or altered")

    if os.path.isjunction(str(instance / "saves")):
        problems.append("case3: saves became a junction despite the unresolved collision")

    return problems


def _sodium_jar(path: Path) -> None:
    import json
    import zipfile

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", json.dumps({"id": "sodium", "version": "0.8.14"}))


def test_root_sodium_is_not_a_user_mod() -> list[str]:
    """Older launchers put plain Fabric's Sodium in the root mods folder
    themselves. That alone must not raise the "mods from before" note, and
    must not be counted by the mixed-versions check -- but a genuine user jar
    beside it still must. Also: the optimized instance of a version is a
    different folder from the plain one, and both link to the same data."""
    problems = []
    directory = TARGET / "case4"
    _sodium_jar(directory / "mods" / "sodium-fabric-0.8.14+mc1.21.11.jar")
    _sodium_jar(directory / "mods" / "sodium-fabric-0.9.2+mc26.2.jar")

    plain = installer.variant_instance("26.2", "fabric", directory)
    optimized = installer.variant_instance("26.2", "optimized", directory)
    if plain == optimized:
        problems.append("case4: plain Fabric and Optimized share one instance")
    notes = installer.link_shared_data(plain, directory)
    if any("from before" in note for note in notes):
        problems.append(f"case4: our own Sodium raised the root-mods note: {notes}")
    if installer.mixed_version_mods(directory):
        problems.append(f"case4: Sodium counted as mixed versions: {installer.mixed_version_mods(directory)}")

    notes = installer.link_shared_data(optimized, directory)
    for name in installer.SHARED_DIRECTORIES:
        if not installer._is_link_to(optimized / name, installer.shared_data_directory(directory) / name):
            problems.append(f"case4: the optimized instance's {name} is not shared")
    (plain / "saves" / "Seen By Both").mkdir()
    if not (optimized / "saves" / "Seen By Both").is_dir():
        problems.append("case4: a world made in plain Fabric is not visible in Optimized")

    (directory / "mods" / "my-own-mod.jar").write_bytes(b"jar")
    notes = installer.link_shared_data(plain, directory)
    if not any("from before" in note for note in notes):
        problems.append(f"case4: a real user jar beside Sodium no longer raises the note: {notes}")
    return problems


def test_a_file_in_use_does_not_split_a_world() -> list[str]:
    """Copying what can be read would leave a broken world where the game looks, and the whole one where it does not."""
    problems: list[str] = []
    directory = TARGET / "case5"
    region = directory / "saves" / "Home" / "region" / "r.0.0.mca"
    region.parent.mkdir(parents=True)
    region.write_bytes(b"build")
    (directory / "saves" / "Home" / "level.dat").write_bytes(b"level")
    instance = installer.variant_instance("26.2", "vanilla", directory)
    handle = _winapi.CreateFile(str(region), 0x80000000, 0, 0, 3, 128, 0)  # nobody else may even read it
    try:
        installer.link_shared_data(instance, directory)
        if (instance / "saves" / "Home").exists():
            problems.append("case5: half a world was put where the game looks")
    finally:
        _winapi.CloseHandle(handle)
    installer.link_shared_data(instance, directory)
    if not (instance / "saves" / "Home" / "region" / "r.0.0.mca").is_file():
        problems.append("case5: the whole world did not arrive on the next launch")
    return problems


def test_a_drive_without_links_keeps_everything_in_place() -> list[str]:
    """exFAT: moved worlds could not be reached, and the settings were set aside on every start."""
    problems: list[str] = []
    directory = TARGET / "case6"
    (directory / "saves" / "Home").mkdir(parents=True)
    (directory / "saves" / "Home" / "level.dat").write_bytes(b"level")
    instance = installer.variant_instance("26.2", "vanilla", directory)
    instance.mkdir(parents=True)
    (instance / "options.txt").write_text("fov:90")
    refused = OSError(None, "Incorrect function", None, 1)
    with patch.object(installer, "_make_directory_link", side_effect=refused), patch.object(os, "link", side_effect=refused):
        for _ in range(2):
            installer.link_shared_data(instance, directory)
        if not (directory / "saves" / "Home" / "level.dat").is_file():
            problems.append("case6: a world was moved to where the game can't see it")
        if not (instance / "options.txt").is_file() or (instance / "options.txt").read_text() != "fov:90":
            problems.append("case6: the settings are gone")
        if list(instance.glob("options.txt.*")) or list(instance.glob(".maestro*")):
            problems.append("case6: something was left behind")
        (instance / "options.txt").replace(directory / "maestro-shared" / "options.txt")
        installer.link_shared_data(instance, directory)
        if not (instance / "options.txt").is_file():
            problems.append("case6: settings an older launcher moved away did not come back")
    return problems


def main() -> int:
    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True)

    print("MaestroLauncher link_shared_data() pre-existing-content test\n")

    cases = [
        ("instance already populated", test_instance_already_populated),
        ("root .minecraft already populated", test_root_already_populated),
        ("genuine collision is preserved, not lost", test_genuine_collision_is_preserved_not_lost),
        ("a file in use does not split a world", test_a_file_in_use_does_not_split_a_world),
        ("a drive without links", test_a_drive_without_links_keeps_everything_in_place),
        ("root Sodium is ours, not a user mod", test_root_sodium_is_not_a_user_mod),
    ]

    problems: list[str] = []
    for name, case in cases:
        case_problems = case()
        status = "ok" if not case_problems else f"{len(case_problems)} problem(s)"
        print(f"  [{status}] {name}")
        problems.extend(case_problems)

    shutil.rmtree(TARGET, ignore_errors=True)

    if problems:
        print(f"\nFAILED:")
        for p in problems:
            print(f"  - {p}")
        return 1

    print("\nAll cases passed -- pre-existing content is migrated or preserved, never lost.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
