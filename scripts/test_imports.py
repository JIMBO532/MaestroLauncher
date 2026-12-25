"""M6 slice 5 acceptance test.

Builds real files in a temporary folder -- a mod jar, a resource pack zip, a
shader pack zip, an unrecognised zip and a corrupt zip -- then imports them into
a throwaway game directory and checks each lands where it should, or is refused
with a reason.

    python scripts/test_imports.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import backups, modmanager, mods, mrpack, preflight, repair, worlds  # noqa: E402
from core.imports import (  # noqa: E402
    FileKind,
    ImportFileError,
    ImportResult,
    describe,
    identify,
    import_file,
    import_files,
)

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


def make_jar(path: Path) -> Path:
    """A jar is a zip; a mod one carries fabric.mod.json."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", '{"id": "testmod", "version": "1.0.0"}')
        archive.writestr("testmod/Main.class", b"\xca\xfe\xba\xbe not really bytecode")
    return path


def make_resource_pack(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("pack.mcmeta", '{"pack": {"pack_format": 34, "description": "test"}}')
        archive.writestr("assets/minecraft/textures/block/stone.png", b"\x89PNG not really")
    return path


def make_shader_pack(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("shaders/gbuffers_basic.vsh", "void main() {}")
        archive.writestr("shaders/shaders.properties", "profile.DEFAULT=")
    return path


def make_unrecognised_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("holiday.txt", "just some notes")
        archive.writestr("photos/beach.jpg", b"not a jpeg either")
    return path


def make_corrupt_zip(path: Path) -> Path:
    """A real zip, then truncated so its data is unreadable."""
    make_resource_pack(path)
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])
    return path


def make_unreadable(path: Path, entries: dict[str, str], bad: str) -> Path:
    """A zip that opens and lists fine, but whose entry ``bad`` cannot be unpacked:
    what a download with a few wrong bytes in the middle looks like."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in entries.items():
            archive.writestr(name, text)
        info = archive.getinfo(bad)
    data = bytearray(path.read_bytes())
    start = info.header_offset + 30 + len(info.filename.encode())
    data[start:start + info.compress_size] = b"\xff" * info.compress_size
    path.write_bytes(bytes(data))
    return path


def test_unreadable_entries(root: Path) -> None:
    """Python reports these with zlib.error, not the usual BadZipFile."""
    print("\nFiles damaged in the middle\n")

    def outcome(action) -> object:
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 -- which one is the point
            return type(exc).__name__

    mod = {"fabric.mod.json": '{"id": "testmod", "version": "1.0.0"}'}
    mods_folder = root / "instance" / "mods"
    mods_folder.mkdir(parents=True)
    make_jar(mods_folder / "good.jar")
    broken = make_unreadable(mods_folder / "broken.jar", mod, "fabric.mod.json")
    check("Repair sees the mod is damaged", outcome(lambda: repair.jar_is_damaged(broken)) is True,
          str(outcome(lambda: repair.jar_is_damaged(broken))))
    listed = outcome(lambda: sorted(m.file_name for m in modmanager.list_mods(root / "instance", identify=False)))
    check("the Mods list still shows every mod", listed == ["broken.jar", "good.jar"], str(listed))
    texture = make_unreadable(root / "pack.zip", {"pack.mcmeta": "{}" * 50}, "pack.mcmeta")
    result = outcome(lambda: import_file(texture, root / "imported"))
    check("adding a damaged pack is refused with a reason", isinstance(result, ImportResult) and not result.ok
          and "corrupt" in str(result.error), str(result))
    # A zip that asks for a newer kind of zip program: Python refuses it with NotImplementedError.
    odd = make_resource_pack(root / "odd.zip")
    data = bytearray(odd.read_bytes())
    data[data.rfind(b"PK\x01\x02") + 6] = 99
    odd.write_bytes(bytes(data))
    results = outcome(lambda: import_files([odd, make_resource_pack(root / "fine.zip")], root / "imported"))
    check("a zip of an unknown kind does not stop the other files", isinstance(results, list)
          and [item.ok for item in results] == [False, True], str(results))

    index = {"formatVersion": 1, "game": "minecraft", "versionId": "1", "name": "P", "files": [],
             "dependencies": {"minecraft": "1.21.1"}}
    pack = {"modrinth.index.json": json.dumps(index), "overrides/options.txt": "a:1\n" * 50}
    game = root / "game"
    for label, bad in (("list of contents", "modrinth.index.json"), ("settings", "overrides/options.txt")):
        path = make_unreadable(root / "bad.mrpack", pack, bad)
        result = outcome(lambda: mrpack.install_pack(path, game))
        check(f"a pack with damaged {label} is a plain error", result == "PackError", str(result))
        check("and leaves nothing behind", not list(game.glob("maestro-instances/*")))

    nested = root / "nested.mrpack"
    with zipfile.ZipFile(nested, "w") as archive:
        archive.writestr("modrinth.index.json", "[" * 100_000)
    result = outcome(lambda: mrpack.read_pack(nested))
    check("a pack with endlessly nested contents is a plain error", result == "PackError", str(result))
    (root / "instance" / repair.MOD_INDEX_NAME).write_text("[" * 100_000, encoding="utf-8")
    result = outcome(lambda: repair._load_index(root / "instance"))
    check("nor can a pack's own mod index stop Repair", result == {}, str(result))

    versions = game / "versions" / "1.21.1"
    versions.mkdir(parents=True)
    make_unreadable(versions / "1.21.1.jar", {"version.json": '{"world_version": 3955}'}, "version.json")
    result = outcome(lambda: worlds.client_world_version("1.21.1", game))
    check("a damaged game file does not break the check on worlds", result is None, str(result))
    saves = root / "instance" / "saves"
    level = gzip.compress(b"\x0a\x00\x00\x0a\x00\x04Data\x03\x00\x0bDataVersion\x00\x00\x0f\x73\x00\x00" + b"x" * 200)
    nested = gzip.compress(b"\x0a\x00\x00" + b"\x09\x00\x01a" + b"\x09\x00\x00\x00\x01" * 20_000)
    for name, data in (("Good", level), ("Bad", level[:12] + b"\xff" * (len(level) - 12)), ("Deep", nested)):
        (saves / name).mkdir(parents=True)
        (saves / name / "level.dat").write_bytes(data)
    found = outcome(lambda: [w.folder for w in worlds.list_worlds(saves)])
    check("nor does a world whose level.dat is damaged", found == ["Good"], str(found))
    check("(the zip itself opens)", preflight._zip_problem(broken) is None)


def test_abandoned_imports(root: Path) -> None:
    """A pack import cut off by a crash or power cut leaves its downloads behind."""
    print("\nWhat a killed pack import leaves behind\n")
    game = root / "game"
    folder = game / "maestro-instances"
    outside = root / "outside"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("mine")
    long_ago = time.time() - 3 * 24 * 3600
    names = (".staging-abcd1234", ".staging-fresh123", "pack-mine", "1.21.1", ".staging-notes.txt", ".migrate.lock")
    for name in names:
        path = folder / name
        if path.suffix:
            path.write_text("a file")
        else:
            (path / "mods").mkdir(parents=True)
            (path / "mods" / "a.jar").write_bytes(b"x")
        if "fresh" not in name:
            os.utime(path, (long_ago, long_ago))
    link = folder / ".staging-linked12"
    linked = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True).returncode == 0
    os.utime(outside, (long_ago, long_ago))
    inner = folder / ".staging-abcd1234" / "inner"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(inner), str(outside)], capture_output=True)
    os.utime(folder / ".staging-abcd1234", (long_ago, long_ago))

    pack = root / "p.mrpack"
    index = {"formatVersion": 1, "game": "minecraft", "versionId": "1", "name": "P", "files": [],
             "dependencies": {"minecraft": "1.21.1"}}
    make_unreadable(pack, {"modrinth.index.json": json.dumps(index), "overrides/a.txt": "a" * 90}, "overrides/a.txt")
    try:
        mrpack.install_pack(pack, game)
    except mrpack.PackError:
        pass  # Damaged on purpose, so that nothing is downloaded here.
    left = {p.name for p in folder.iterdir()}
    check("the next import clears what an old one left", ".staging-abcd1234" not in left, str(left))
    check("one that may still be running is left alone", ".staging-fresh123" in left)
    check("and so is everything else", {"pack-mine", "1.21.1", ".staging-notes.txt", ".migrate.lock"} <= left, str(left))
    check("links are never followed", (outside / "keep.txt").is_file() and (not linked or link.name in left), str(left))


def test_abandoned_mod_installs(root: Path) -> None:
    """An Optimized install that was killed leaves the jar it was checking."""
    print("\nWhat a killed mod install, backup or export leaves behind\n")
    instance = root / "instance"
    outside = root / "outside"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("mine")
    long_ago = time.time() - 3 * 24 * 3600
    for name in (".candidate-abcd1234", ".candidate-fresh123", ".candidate-notes", "mods"):
        (instance / name).mkdir(parents=True)
        (instance / name / "a.jar").write_bytes(b"x")
        if "fresh" not in name:
            os.utime(instance / name, (long_ago, long_ago))
    link = instance / ".candidate-linked12"
    linked = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True).returncode == 0
    os.utime(outside, (long_ago, long_ago))
    mods._install_projects([], "1.21.1", instance)
    left = {p.name for p in instance.iterdir()}
    check("the next install clears an old candidate folder", ".candidate-abcd1234" not in left, str(left))
    check("a recent one may still be in use and stays", ".candidate-fresh123" in left)
    check("other folders stay", {"mods", ".candidate-notes"} <= left and (instance / "mods" / "a.jar").is_file(), str(left))
    check("a linked one is not followed", (outside / "keep.txt").is_file() and (not linked or link.name in left), str(left))

    game = root / "game"
    world = game / "saves" / "World"
    world.mkdir(parents=True)
    (world / "level.dat").write_bytes(b"x")
    stale = game / backups.FOLDER / ".writing-abcd1234"
    stale.mkdir(parents=True)
    (stale / "worlds.zip").write_bytes(b"half a backup")
    os.utime(stale, (long_ago, long_ago))
    saved = backups.save(game, game / "saves", ["World"])
    check("the next world backup clears a half-written one", saved.is_file() and not stale.exists())


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        source_dir = Path(tmp) / "downloads"
        game_dir = Path(tmp) / "game"
        source_dir.mkdir()
        game_dir.mkdir()

        print("MaestroLauncher file import test")
        print(f"  sources: {source_dir}")
        print(f"  game:    {game_dir}\n")

        jar = make_jar(source_dir / "testmod-1.0.0.jar")
        pack = make_resource_pack(source_dir / "PrettyPack.zip")
        shader = make_shader_pack(source_dir / "ShinyShaders.zip")
        junk = make_unrecognised_zip(source_dir / "holiday-photos.zip")
        broken = make_corrupt_zip(source_dir / "TruncatedPack.zip")
        text = source_dir / "readme.txt"
        text.write_text("not a mod", encoding="utf-8")

        print("Identification\n")
        check("a mod jar is a mod", identify(jar) is FileKind.MOD)
        check("pack.mcmeta means a resource pack", identify(pack) is FileKind.RESOURCE_PACK)
        check("a shaders/ folder means a shader pack", identify(shader) is FileKind.SHADER_PACK)
        check("an unrecognised zip is UNKNOWN, not a guess", identify(junk) is FileKind.UNKNOWN)
        check("a non-archive is UNKNOWN", identify(text) is FileKind.UNKNOWN)

        try:
            identify(broken)
            check("a corrupt zip raises", False, "nothing raised")
        except ImportFileError as exc:
            check("a corrupt zip raises ImportFileError", True)
            check(
                "its message says why",
                "truncated or corrupt" in str(exc) or "damaged" in str(exc),
                str(exc),
            )
        except Exception as exc:  # noqa: BLE001
            check("a corrupt zip raises ImportFileError", False, f"leaked {type(exc).__name__}")

        cut = source_dir / "cut.jar"
        cut.write_bytes(jar.read_bytes()[:-30])
        check("a jar cut short is refused, not added", import_file(cut, game_dir).error is not None
              and not (game_dir / "mods" / "cut.jar").exists())

        try:
            identify(source_dir / "nope.jar")
            check("a missing file raises", False, "nothing raised")
        except ImportFileError:
            check("a missing file raises ImportFileError", True)

        print("\nImporting a batch\n")
        results = import_files([jar, pack, shader, junk, broken, text], game_dir)
        for result in results:
            print(f"    {result.summary}")
        print()

        by_name = {r.source.name: r for r in results}
        check("every file produced a result", len(results) == 6, str(len(results)))
        check("the jar landed in mods/", (game_dir / "mods" / jar.name).is_file())
        check("the pack landed in resourcepacks/", (game_dir / "resourcepacks" / pack.name).is_file())
        check(
            "the shader landed in shaderpacks/, where Iris looks",
            (game_dir / "shaderpacks" / shader.name).is_file(),
        )
        check("and NOT in shaders/", not (game_dir / "shaders").exists())
        check("the unrecognised zip was refused", by_name[junk.name].error is not None)
        check(
            "its refusal explains itself",
            "nowhere obvious" in (by_name[junk.name].error or ""),
            by_name[junk.name].error or "",
        )
        check("the corrupt zip was refused", by_name[broken.name].error is not None)
        check("the corrupt zip was NOT copied", not (game_dir / "resourcepacks" / broken.name).exists())
        check("the text file was refused", by_name[text.name].error is not None)
        check("one bad file did not stop the rest", sum(1 for r in results if r.ok) == 3)

        copied = game_dir / "mods" / jar.name
        check("the copy is byte-identical", copied.read_bytes() == jar.read_bytes())
        check("the original is left alone", jar.is_file())

        print("\nDuplicates\n")
        again = import_file(jar, game_dir)
        check("re-importing the same file is skipped, not an error", again.skipped and again.ok)
        check("skipping is not reported as failure", again.error is None)

        # A different file that wants the same name in mods/.
        different = make_jar(source_dir / "other.jar")
        with zipfile.ZipFile(different, "a") as archive:
            archive.writestr("padding.txt", "x" * 500)
        clash_source = source_dir / "clash" / jar.name
        clash_source.parent.mkdir()
        shutil.copy2(different, clash_source)

        clash = import_file(clash_source, game_dir)
        check("a same-named different file is refused", clash.error is not None, str(clash.error))
        check(
            "the refusal mentions the clash",
            "already exists" in (clash.error or ""),
            clash.error or "",
        )
        check(
            "the existing file was not overwritten",
            copied.read_bytes() == jar.read_bytes(),
        )

        forced = import_file(clash_source, game_dir, overwrite=True)
        check("overwrite=True does replace it", forced.ok and not forced.skipped)
        check("the file really changed", copied.read_bytes() == clash_source.read_bytes())

        print("\nStaying inside the game directory\n")
        sneaky = source_dir / "sneaky"
        sneaky.mkdir()
        traversal = sneaky / "escape.jar"
        make_jar(traversal)

        escaped = import_file(traversal, game_dir)
        check("a file from outside the game dir imports fine", escaped.ok)
        check(
            "and lands inside it",
            game_dir.resolve() in escaped.destination.parents,
            str(escaped.destination),
        )

        outside = Path(tmp) / "outside"
        outside.mkdir()
        # A clean directory: mods/ in game_dir was deliberately overwritten above,
        # so re-importing there would (correctly) refuse rather than copy.
        fresh = Path(tmp) / "fresh_game"
        fresh.mkdir()
        for result in import_files([jar, pack, shader], fresh):
            check(
                f"{result.source.name} destination is under the game dir",
                result.destination is not None
                and fresh.resolve() in result.destination.parents,
                str(result.destination),
            )
        check(
            "nothing was written outside the game dir",
            not any(outside.iterdir()),
            str(list(outside.iterdir())),
        )

        print("\nAn instance whose pack folders are shared (junctions)\n")
        from core import installer

        shared_game = Path(tmp) / "linked_game"
        instance = shared_game / "maestro-instances" / "1.21.1"
        installer.link_shared_data(instance, shared_game)
        shared = installer.shared_data_directory(shared_game)
        for source, folder in ((pack, "resourcepacks"), (shader, "shaderpacks")):
            linked = import_file(source, instance)
            check(
                f"a {folder[:-1]} imports into a linked instance",
                linked.ok and not linked.skipped,
                str(linked.error),
            )
            check(
                f"and lands in the shared {folder}/ folder",
                (shared / folder / source.name).is_file(),
            )
            check(
                f"no .part file is left in {folder}/",
                not list((shared / folder).glob("*.part")),
            )
        repeat = import_file(pack, instance)
        check("re-importing into a linked instance is skipped", repeat.skipped, str(repeat.error))

        print("\nSame name and size, other contents\n")
        fresh = make_jar(Path(tmp) / "samesize.jar")
        home = Path(tmp) / "samesize"
        (home / "mods").mkdir(parents=True)
        there = home / "mods" / fresh.name
        there.write_bytes(b"\0" * fresh.stat().st_size)
        # The same time too, which is all filecmp's cache of old answers looks at.
        os.utime(there, ns=(fresh.stat().st_mtime_ns,) * 2)
        result = import_file(fresh, home)
        check("a damaged copy is not taken for the real one", not result.skipped and "different contents" in str(result.error),
              str(result))
        check("and is not replaced without asking", set(there.read_bytes()) == {0})
        check("asked to, it is replaced", import_file(fresh, home, overwrite=True).ok and there.read_bytes() == fresh.read_bytes())
        check("the same file is still skipped", import_file(fresh, home).skipped)

        test_unreadable_entries(Path(tmp) / "unreadable")
        test_abandoned_imports(Path(tmp) / "abandoned")
        test_abandoned_mod_installs(Path(tmp) / "abandoned-mods")

        print("\nSummary line\n")
        summary = describe(results)
        print(f"    {summary}")
        check("describe() mentions what was added", "added to" in summary)
        check("describe() mentions what was skipped", "skipped" in summary)

    print(f"\n  {_passed} passed, {_failed} failed")
    if _failed:
        print("\nFAILED")
        return 1
    print("\nM6 slice 5 imports PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
