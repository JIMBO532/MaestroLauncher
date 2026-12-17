"""Regression test for a friend's crash on first launch of 26.3 Optimized:

    java.nio.file.FileAlreadyExistsException: ...\\maestro-instances\\26.3\\saves

Minecraft creates its saves folder with Files.createDirectories, which fails
on anything at that path that is not a usable folder. link_shared_data() used
to leave two such shapes in place:

  1. A junction whose target no longer exists -- e.g. a .minecraft copied from
     another PC or user, still pointing at C:\\Users\\<someone else>\\...
     Path.exists() and Path.is_symlink() are both False for it, so it was
     never noticed, let alone replaced.
  2. A plain file where the folder should be -- only noted, then launched
     anyway.

Plus a junction to a different, still-existing folder (re-pointed, the old
folder untouched) and a run that must stay a no-op once everything is fine.
Also: a file or dangling link in place of maestro-instances, the instance,
maestro-shared or maestro-shared/saves (file set aside; link refused with
InstallError), an instance's own options.txt (kept, not deleted), a bad
.link.lock, and a drive without folder links (worlds stay visible).
Where Mojang's Java runtime is installed, every result is also checked with
the same Files.createDirectories call Minecraft makes.

    python scripts/test_link_shared_data_broken_links.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import installer  # noqa: E402

JAVA_CHECK = """
import java.nio.file.*;
public class Check { public static void main(String[] a) throws Exception {
  int bad = 0;
  for (String p : a) { try { Files.createDirectories(Path.of(p)); }
    catch (Exception e) { bad++; System.out.println("FAIL " + e); } }
  System.exit(bad); } }
"""

passed = 0
failed = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS {label}")
    else:
        failed += 1
        print(f"  FAIL {label} {detail}")


def junction(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def find_java() -> Path | None:
    runtime = Path(os.path.expandvars(r"%APPDATA%\.minecraft\runtime"))
    for java in sorted(runtime.glob("*/windows-x64/*/bin/java.exe"), reverse=True):
        return java
    return None


def java_accepts(paths: list[Path], java: Path, work: Path) -> tuple[bool, str]:
    source = work / "Check.java"
    source.write_text(JAVA_CHECK, encoding="utf-8")
    result = subprocess.run(
        [str(java), str(source), *map(str, paths)], capture_output=True, text=True, timeout=120
    )
    return result.returncode == 0, result.stdout.strip()


def main() -> int:
    java = find_java()
    with tempfile.TemporaryDirectory(prefix="maestro-broken-links-") as tmp:
        work = Path(tmp)
        game = work / ".minecraft"
        instance = game / installer.INSTANCES_DIRNAME / "26.3"
        instance.mkdir(parents=True)
        shared = installer.shared_data_directory(game)
        (shared / "saves" / "MyWorld").mkdir(parents=True)
        (shared / "saves" / "MyWorld" / "level.dat").write_bytes(b"world")

        # 1. Dangling junction, as from a .minecraft copied off another PC.
        gone = work / "other-pc" / "maestro-shared" / "saves"
        gone.mkdir(parents=True)
        junction(gone, instance / "saves")
        shutil.rmtree(work / "other-pc")
        # 2. A file where resourcepacks should be.
        (instance / "resourcepacks").write_bytes(b"not a folder")
        # 3. A junction to another folder that still exists, with content.
        elsewhere = work / "elsewhere" / "shaderpacks"
        elsewhere.mkdir(parents=True)
        (elsewhere / "pack.zip").write_bytes(b"pack")
        junction(elsewhere, instance / "shaderpacks")

        print("Broken links and stray files are repaired")
        notes = installer.link_shared_data(instance, game)
        for name in installer.SHARED_DIRECTORIES:
            path = instance / name
            check(f"{name} is a working link to the shared folder",
                  path.is_dir() and os.path.realpath(path) == os.path.realpath(shared / name),
                  os.path.realpath(path))
        check("shared world visible through saves", (instance / "saves" / "MyWorld" / "level.dat").is_file())
        moved = [p for p in instance.iterdir() if p.name.startswith("resourcepacks.maestro-moved-")]
        check("stray file kept, renamed aside", len(moved) == 1 and moved[0].read_bytes() == b"not a folder")
        check("re-pointed link left its old folder alone", (elsewhere / "pack.zip").is_file())
        check("notes explain the file and the re-point",
              any("was a file" in n for n in notes) and any(str(elsewhere) in n for n in notes),
              repr(notes))

        print("A second run changes nothing")
        again = installer.link_shared_data(instance, game)
        check("no notes on a healthy instance", again == [], repr(again))
        check("still exactly one set-aside file",
              len([p for p in instance.iterdir() if "maestro-moved" in p.name]) == 1)

        print("Last line of defence")
        notes = []
        dangling = work / "lone" / "saves"
        dangling.parent.mkdir()
        gone2 = work / "gone2"
        gone2.mkdir()
        junction(gone2, dangling)
        gone2.rmdir()
        installer._ensure_usable_directory(dangling, notes)
        check("dangling link becomes an empty folder",
              dangling.is_dir() and not os.path.isjunction(str(dangling)) and len(notes) == 1)

        print("Broken containers: repaired, or refused with InstallError")
        for label, rel in (("maestro-instances", installer.INSTANCES_DIRNAME),
                           ("the instance", f"{installer.INSTANCES_DIRNAME}/1.0"),
                           ("maestro-shared", installer.SHARED_DIRNAME),
                           ("maestro-shared/saves", f"{installer.SHARED_DIRNAME}/saves")):
            g = work / f"c-{abs(hash(label))}" / ".minecraft"
            inst = g / installer.INSTANCES_DIRNAME / "1.0"
            (g / rel).parent.mkdir(parents=True, exist_ok=True)
            (g / rel).write_bytes(b"stray")
            try:
                installer.link_shared_data(inst, g)
                kept = [p for p in (g / rel).parent.iterdir() if "maestro-moved" in p.name]
                check(f"file at {label} set aside, instance linked",
                      len(kept) == 1 and kept[0].read_bytes() == b"stray"
                      and installer._is_link_to(inst / "saves", g / installer.SHARED_DIRNAME / "saves"))
            except Exception as exc:  # noqa: BLE001
                check(f"file at {label} set aside", False, repr(exc))
            shutil.rmtree(g.parent)
            g.mkdir(parents=True)
            (g / rel).parent.mkdir(parents=True, exist_ok=True)
            gone3 = work / "gone3"
            gone3.mkdir()
            junction(gone3, g / rel)
            gone3.rmdir()
            try:
                installer.link_shared_data(inst, g)
                check(f"dangling link at {label} refused", False, "no error raised")
            except installer.InstallError as exc:
                check(f"dangling link at {label} refused with InstallError, left in place",
                      "does not exist" in str(exc) and os.path.isjunction(str(g / rel)))
            except Exception as exc:  # noqa: BLE001
                check(f"dangling link at {label} refused with InstallError", False, repr(exc))

        print("options.txt that is not the shared copy is kept, not deleted")
        g = work / "opts" / ".minecraft"
        inst = g / installer.INSTANCES_DIRNAME / "1.0"
        inst.mkdir(parents=True)
        installer.shared_data_directory(g).mkdir()
        (installer.shared_data_directory(g) / "options.txt").write_bytes(b"shared")
        (inst / "options.txt").write_bytes(b"own")
        installer.link_shared_data(inst, g)
        kept = [p for p in inst.iterdir() if p.name.startswith("options.txt.maestro-moved-")]
        check("own options.txt renamed aside", len(kept) == 1 and kept[0].read_bytes() == b"own")
        check("options.txt now the shared copy",
              (inst / "options.txt").samefile(installer.shared_data_directory(g) / "options.txt"))

        print("Lock file problems are InstallError, and content in it is harmless")
        lock = installer.shared_data_directory(g) / ".link.lock"
        lock.write_bytes(b"junk")
        try:
            check("non-empty lock file works twice",
                  installer.link_shared_data(inst, g) == [] and installer.link_shared_data(inst, g) == [])
        except Exception as exc:  # noqa: BLE001
            check("non-empty lock file works twice", False, repr(exc))
        lock.unlink()
        lock.mkdir()
        try:
            installer.link_shared_data(inst, g)
            check("lock path that is a folder refused", False, "no error raised")
        except installer.InstallError:
            check("lock path that is a folder refused with InstallError", True)
        except Exception as exc:  # noqa: BLE001
            check("lock path that is a folder refused with InstallError", False, repr(exc))
        lock.rmdir()

        print("A renamed instance keeps its junctions (the instance split moves folders)")
        g = work / "renamed" / ".minecraft"
        old_inst = g / installer.INSTANCES_DIRNAME / "26.2-optimized"
        installer.link_shared_data(old_inst, g)
        (g / installer.SHARED_DIRNAME / "saves" / "Kept").mkdir()
        moved = installer._set_aside(old_inst)
        shared_g = installer.shared_data_directory(g)
        check(
            "every junction still reaches maestro-shared after the rename",
            all(installer._is_link_to(moved / n, shared_g / n) for n in installer.SHARED_DIRECTORIES),
        )
        check("the world is still visible through it", (moved / "saves" / "Kept").is_dir())
        new_inst = installer.instance_directory("26.2-optimized", g)
        check("a new instance can take the old name", new_inst == old_inst and not new_inst.exists())
        notes = installer.link_shared_data(new_inst, g)
        check(
            "and links cleanly",
            not notes and all(installer._is_link_to(new_inst / n, shared_g / n) for n in installer.SHARED_DIRECTORIES),
            repr(notes),
        )
        check("relinking the moved one is a no-op", not installer.link_shared_data(moved, g))

        print("A drive without folder links never strands worlds")
        g = work / "nolinks" / ".minecraft"
        inst = g / installer.INSTANCES_DIRNAME / "1.0"
        (inst / "saves" / "Mine").mkdir(parents=True)
        (inst / "saves" / "Mine" / "level.dat").write_bytes(b"mine")
        real_make = installer._make_directory_link

        def no_links(link: Path, target: Path) -> None:
            raise OSError(1, "Incorrect function")

        installer._make_directory_link = no_links
        try:
            notes = installer.link_shared_data(inst, g)
        finally:
            installer._make_directory_link = real_make
        check("world still where the game looks", (inst / "saves" / "Mine" / "level.dat").is_file(), repr(notes))
        check("other folders created for the game",
              all((inst / n).is_dir() for n in installer.SHARED_DIRECTORIES))

        if java is None:
            print("  SKIP Java check (no Mojang runtime under %APPDATA%\\.minecraft\\runtime)")
        else:
            print(f"Minecraft's own Files.createDirectories ({java.parent.parent.name})")
            ok, out = java_accepts([instance / n for n in installer.SHARED_DIRECTORIES], java, work)
            check("Java accepts every shared folder", ok, out)

    print(f"\n{passed} passed, {failed} failed")
    if failed:
        return 1
    print("link_shared_data() broken links -- PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
