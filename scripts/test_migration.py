"""Splitting plain Fabric and Fabric · Optimized into separate instances.

Builds the layout launcher 1.3.3 and older left behind, in a temp folder:

* ``maestro-instances/26.2`` holding the optimization pack, a Sodium, a mod
  added by hand, config and the pack's skip list -- shared by Fabric and
  ``26.2-optimized``;
* an older ``maestro-instances/26.2-optimized`` from an earlier naming scheme,
  with a world of its own and a junction into maestro-shared;
* ``maestro-instances/1.21.11`` holding a VulkanMod pack and no Sodium, with
  plain Fabric's Sodium sitting in the root ``mods`` folder;
* ``1.20.1``, plain Fabric only, with a hand-added jar -- must not be touched.

Then checks core.migration's result, that a second run is a no-op, that a run
with Modrinth unreachable defers safely and finishes later, and that a run
with its progress file lost changes nothing. Offline: the pack is recognised
by an injected classifier, not by asking Modrinth.

    python scripts/test_migration.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import installer, migration, mods  # noqa: E402

passed = 0
failed = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS  {label}")
    else:
        failed += 1
        print(f"  FAIL  {label}  -- {detail}")


def jar(path: Path, mod_id: str, minecraft: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"schemaVersion": 1, "id": mod_id, "version": "1.0"}
    if minecraft:
        meta["depends"] = {"minecraft": minecraft}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", json.dumps(meta))
        archive.writestr("filler.txt", f"{path.name}")


def profile(game: Path, version_id: str, inherits: str = "") -> None:
    folder = game / "versions" / version_id
    folder.mkdir(parents=True, exist_ok=True)
    data = {"id": version_id, "type": "release", "releaseTime": "2026-01-01T00:00:00+00:00"}
    if inherits:
        data["inheritsFrom"] = inherits
    (folder / f"{version_id}.json").write_text(json.dumps(data), encoding="utf-8")


PACK_26 = ["lithium-26.2.jar", "fabric-api-26.2.jar", "modmenu-26.2.jar"]
PACK_121 = ["VulkanMod-1.21.11.jar", "lithium-1.21.11.jar"]
PACK_NAMES = set(PACK_26) | set(PACK_121)


def classifier(jars, _known):
    return {j for j in jars if j.name in PACK_NAMES}


def offline(_jars, _known):
    return None


def build(game: Path) -> None:
    for v in ("26.2", "1.21.11", "1.20.1"):
        profile(game, v)
        profile(game, f"fabric-loader-0.19.5-{v}", v)
    for v in ("26.2", "1.21.11"):
        profile(game, f"{v}-optimized", v)

    inst = game / installer.INSTANCES_DIRNAME
    plain = inst / "26.2"
    for name in PACK_26:
        jar(plain / "mods" / name, name.split("-")[0], "~26.2")
    jar(plain / "mods" / "sodium-fabric-0.9.2+mc26.2.jar", "sodium", "~26.2")
    # An older beta beside it, as on the real machine: it sorts after the
    # release by name, so "newest" must be decided by date, not by name.
    beta = plain / "mods" / "sodium-fabric-0.9.2-beta.1+mc26.2.jar"
    jar(beta, "sodium", "~26.2")
    os.utime(beta, (1_700_000_000, 1_700_000_000))
    jar(plain / "mods" / "my-handmade-mod.jar", "handmade")
    (plain / "mods" / "notes.txt").write_text("mine", encoding="utf-8")
    (plain / "config").mkdir(parents=True)
    (plain / "config" / "lithium.properties").write_text("a=1", encoding="utf-8")
    (plain / mods.SKIPPED_FILENAME).write_text(
        json.dumps([{"project_id": "JYQhtZtO", "title": "VulkanMod", "reason": "no build"}]),
        encoding="utf-8",
    )
    installer.link_shared_data(plain, game)

    old = inst / "26.2-optimized"
    jar(old / "mods" / "lithium-old.jar", "lithium", "~26.2")
    (old / "saves" / "Old World").mkdir(parents=True)
    (old / "saves" / "Old World" / "level.dat").write_bytes(b"old-world")
    (game / "maestro-shared" / "resourcepacks").mkdir(parents=True, exist_ok=True)
    installer._make_directory_link(old / "resourcepacks", game / "maestro-shared" / "resourcepacks")

    p121 = inst / "1.21.11"
    for name in PACK_121:
        jar(p121 / "mods" / name, name.split("-")[0].lower(), "1.21.11")
    (p121 / mods.SKIPPED_FILENAME).write_text(
        json.dumps([{"project_id": "sodium", "title": "sodium", "reason": "conflicts with VulkanMod"}]),
        encoding="utf-8",
    )
    jar(game / "mods" / "sodium-fabric-0.8.14+mc1.21.11.jar", "sodium", "~1.21.11")

    jar(inst / "1.20.1" / "mods" / "hand-1.20.1.jar", "hand120", "1.20.1")


def listing(game: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for root, dirs, files in os.walk(game):
        dirs[:] = [d for d in dirs if not os.path.isjunction(os.path.join(root, d))]
        for name in files:
            if name.endswith(".lock"):
                continue
            path = Path(root) / name
            out[str(path.relative_to(game))] = path.stat().st_size
    return out


def names(folder: Path) -> set[str]:
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


def main() -> int:
    print("MaestroLauncher instance split migration test\n")
    with tempfile.TemporaryDirectory(prefix="maestro-migrate-") as temp:
        game = Path(temp) / ".minecraft"
        build(game)
        inst = game / installer.INSTANCES_DIRNAME
        hand_before = (inst / "26.2" / "mods" / "my-handmade-mod.jar").read_bytes()

        notes = migration.migrate_all(game, classify=classifier)
        print("  notes:")
        for note in notes:
            print(f"    {note}")

        # -- the old-scheme folder --
        aside = [p for p in inst.iterdir() if p.name.startswith("26.2-optimized.maestro-moved-")]
        check("the old 26.2-optimized folder is set aside, not reused", len(aside) == 1, repr(names(inst)))
        if aside:
            check(
                "its world survives",
                (aside[0] / "saves" / "Old World" / "level.dat").read_bytes() == b"old-world",
            )
            check(
                "its junction still reaches maestro-shared after the rename",
                installer._is_link_to(aside[0] / "resourcepacks", game / "maestro-shared" / "resourcepacks"),
            )
            check("its old jar is kept", (aside[0] / "mods" / "lithium-old.jar").is_file())
        check("the note names its world", any("Old World" in n for n in notes), repr(notes))

        # -- 26.2 split --
        opt = inst / "26.2-optimized"
        check(
            "instance_directory gives Optimized its own folder",
            installer.instance_directory("26.2-optimized", game) == opt
            and installer.instance_directory("fabric-loader-0.19.5-26.2", game) == inst / "26.2"
            and installer.instance_directory("26.2", game) == inst / "26.2",
        )
        check(
            "the optimized instance has the whole old mods folder",
            names(opt / "mods") == set(PACK_26) | {"sodium-fabric-0.9.2+mc26.2.jar", "sodium-fabric-0.9.2-beta.1+mc26.2.jar", "my-handmade-mod.jar", "notes.txt"},
            repr(names(opt / "mods")),
        )
        check("it is marked as ours (split)", (installer.read_instance_marker(opt) or {}).get("origin") == "split")
        check("its pack counts as complete (the skip list existed)", installer.optimized_pack_complete(opt))
        check("config came along", (opt / "config" / "lithium.properties").read_text() == "a=1")
        check("the pack's skip list came along", [s.title for s in mods.load_skipped(opt)] == ["VulkanMod"])
        check(
            "plain Fabric keeps only the newest Sodium and what may be yours",
            names(inst / "26.2" / "mods") == {"sodium-fabric-0.9.2+mc26.2.jar", "my-handmade-mod.jar", "notes.txt"},
            repr(names(inst / "26.2" / "mods")),
        )
        check(
            "the hand-added jar is intact in both",
            (inst / "26.2" / "mods" / "my-handmade-mod.jar").read_bytes() == hand_before
            and (opt / "mods" / "my-handmade-mod.jar").read_bytes() == hand_before,
        )
        check("plain Fabric's skip list no longer lists the pack", mods.load_skipped(inst / "26.2") == [])
        check("the note names the hand-added jar", any("my-handmade-mod.jar" in n for n in notes), repr(notes))
        check(
            "plain Fabric's shared saves junction still works",
            installer._is_link_to(inst / "26.2" / "saves", game / "maestro-shared" / "saves"),
        )
        link_notes = installer.link_shared_data(opt, game)
        check(
            "the new optimized instance links to the shared data",
            all(installer._is_link_to(opt / n, game / "maestro-shared" / n) for n in installer.SHARED_DIRECTORIES),
            repr(link_notes),
        )

        # -- 1.21.11: root Sodium --
        o121 = inst / "1.21.11-optimized"
        check("1.21.11 Optimized has the VulkanMod pack", names(o121 / "mods") == set(PACK_121), repr(names(o121 / "mods")))
        check(
            "1.21.11 plain Fabric got the root Sodium",
            names(inst / "1.21.11" / "mods") == {"sodium-fabric-0.8.14+mc1.21.11.jar"},
            repr(names(inst / "1.21.11" / "mods")),
        )
        check("which left the root mods folder", not (game / "mods" / "sodium-fabric-0.8.14+mc1.21.11.jar").exists())
        check("and the pack's skip list stayed with Optimized", [s.project_id for s in mods.load_skipped(o121)] == ["sodium"])

        # -- untouched --
        check("1.20.1 (no Optimized) is untouched", names(inst / "1.20.1" / "mods") == {"hand-1.20.1.jar"})
        check("1.20.1 got no optimized folder", not (inst / "1.20.1-optimized").exists())
        check("migration is complete", migration.is_complete(game))

        # -- a second run --
        before = listing(game)
        again = migration.migrate_all(game, classify=classifier)
        check("a second run says nothing", again == [], repr(again))
        check("and changes nothing", listing(game) == before)
        check("migrate_version is a no-op too", migration.migrate_version("26.2", game, classify=classifier) == [])

        # -- progress file lost: rerun from scratch must still change nothing --
        (inst / migration.STATE_FILENAME).unlink()
        rerun = migration.migrate_all(game, classify=classifier)
        after = listing(game)
        after.pop(str(Path(installer.INSTANCES_DIRNAME) / migration.STATE_FILENAME), None)
        before.pop(str(Path(installer.INSTANCES_DIRNAME) / migration.STATE_FILENAME), None)
        check("a rerun without its progress file changes no files", after == before and rerun == [], repr(rerun))

        # -- the root-mods note no longer fires for our own Sodium --
        jar(game / "mods" / "sodium-fabric-0.9.2+mc26.2.jar", "sodium", "~26.2")
        notes_link = installer.link_shared_data(inst / "26.2", game)
        check("root Sodium alone raises no root-mods note", not any("from before" in n for n in notes_link), repr(notes_link))

    print("\nA mods folder that is a link, and a damaged record\n")
    with tempfile.TemporaryDirectory(prefix="maestro-migrate-") as temp:
        game = Path(temp) / ".minecraft"
        build(game)
        inst = game / installer.INSTANCES_DIRNAME
        mine = Path(temp) / "my mods"
        (inst / "26.2" / "mods").rename(mine)
        installer._make_directory_link(inst / "26.2" / "mods", mine)
        before = names(mine)
        migration.migrate_all(game, classify=classifier)
        check("the player's own folder behind the link keeps every jar", names(mine) == before, repr(names(mine)))
        outside = game / "elsewhere"
        for name in PACK_26:
            jar(outside / "mods" / name, name.split("-")[0], "~26.2")
        profile(game, "../elsewhere-optimized", "26.2")
        before = names(outside / "mods")
        (inst / migration.STATE_FILENAME).write_text(
            json.dumps({"layout": migration.LAYOUT, "done": 5, "pending": ["../elsewhere", 7]}), encoding="utf-8")
        migration.migrate_all(game, classify=classifier)
        check("a name with .. in the record is not followed", names(outside / "mods") == before, repr(names(outside / "mods")))

    print("\nModrinth unreachable mid-migration\n")
    with tempfile.TemporaryDirectory(prefix="maestro-migrate-") as temp:
        game = Path(temp) / ".minecraft"
        build(game)
        inst = game / installer.INSTANCES_DIRNAME
        plain_before = names(inst / "26.2" / "mods")
        notes = migration.migrate_all(game, classify=offline)
        check("it says it will finish later", any("later" in n for n in notes), repr(notes))
        check("plain Fabric is left exactly as it was", names(inst / "26.2" / "mods") == plain_before)
        check(
            "Optimized already has its own full copy",
            names(inst / "26.2-optimized" / "mods") == plain_before,
            repr(names(inst / "26.2-optimized" / "mods")),
        )
        check("the version stays pending", not migration.is_complete(game))
        check(
            "root Sodium is not moved into a folder that still holds VulkanMod",
            (game / "mods" / "sodium-fabric-0.8.14+mc1.21.11.jar").is_file(),
        )
        notes = migration.migrate_version("26.2", game, classify=classifier)
        check("a later run with Modrinth finishes it", migration.is_complete(game), repr(notes))
        check(
            "with the same result",
            names(inst / "26.2" / "mods") == {"sodium-fabric-0.9.2+mc26.2.jar", "my-handmade-mod.jar", "notes.txt"}
            and names(inst / "1.21.11" / "mods") == {"sodium-fabric-0.8.14+mc1.21.11.jar"},
            f"{names(inst / '26.2' / 'mods')} {names(inst / '1.21.11' / 'mods')}",
        )
        check("and the old folder set aside exactly once",
              len([p for p in inst.iterdir() if "maestro-moved" in p.name]) == 1)

    print("\nA fresh game folder\n")
    with tempfile.TemporaryDirectory(prefix="maestro-migrate-") as temp:
        game = Path(temp)
        check("nothing to migrate says nothing", migration.migrate_all(game, classify=classifier) == [])
        check("and is recorded complete", migration.is_complete(game))
        check(
            "an optimized profile that is not installed still keys its own folder",
            installer.instance_directory("1.21.1-optimized", game).name == "1.21.1-optimized",
        )
        check(
            "variant_instance agrees",
            installer.variant_instance("1.21.1", "optimized", game).name == "1.21.1-optimized"
            and installer.variant_instance("1.21.1", "vanilla", game).name == "1.21.1"
            and installer.variant_instance("1.21.1", "fabric", game).name == "1.21.1",
        )

    print(f"\n  {passed} passed, {failed} failed")
    if failed:
        print("\nFAILED")
        return 1
    print("\nMigration test PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
