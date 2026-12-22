"""Regression test for the concurrent-launch crash fixed in core/installer.py.

Two nearly-simultaneous launches of the same brand-new instance raced on
link_shared_data() creating its shared-folder junctions for the first time;
one caller's create call failed with FileAlreadyExistsException, and the
game that spawned from it crashed on startup. This calls link_shared_data()
from two threads at once, many times over, and fails loudly if either call
raises or if the result is anything but a properly linked directory.

    python scripts/test_link_shared_data_concurrency.py
"""

from __future__ import annotations

import shutil
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import installer  # noqa: E402

TARGET = Path(__file__).resolve().parent.parent / "test_link_concurrency"
TRIALS = 100


def run_trial(index: int, directory: Path) -> list[str]:
    """Two threads linking the same brand-new instance at once. Returns
    whatever exceptions escaped link_shared_data() -- empty means neither did."""
    instance = directory / "maestro-instances" / f"trial{index}"
    escaped: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait()
        try:
            installer.link_shared_data(instance, directory)
        except BaseException as exc:  # noqa: BLE001 -- a test, catch everything
            escaped.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    problems = [f"trial {index}: {type(exc).__name__}: {exc}" for exc in escaped]

    shared = installer.shared_data_directory(directory)
    for name in installer.SHARED_DIRECTORIES:
        link = instance / name
        target = shared / name
        if not installer._is_link_to(link, target):
            problems.append(f"trial {index}: {name} is not linked to {target} after both calls")

    return problems


def run_variant_trial(index: int, directory: Path) -> list[str]:
    """Plain Fabric and Fabric · Optimized of one version are two instances
    now; linking both at once must leave both linked to the same data."""
    version = f"9.{index}"
    instances = [
        installer.variant_instance(version, "fabric", directory),
        installer.variant_instance(version, "optimized", directory),
    ]
    escaped: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker(instance: Path) -> None:
        barrier.wait()
        try:
            installer.link_shared_data(instance, directory)
        except BaseException as exc:  # noqa: BLE001
            escaped.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in instances]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    problems = [f"variant trial {index}: {type(exc).__name__}: {exc}" for exc in escaped]
    if instances[0] == instances[1]:
        problems.append(f"variant trial {index}: both variants got {instances[0]}")
    shared = installer.shared_data_directory(directory)
    for instance in instances:
        for name in installer.SHARED_DIRECTORIES:
            if not installer._is_link_to(instance / name, shared / name):
                problems.append(f"variant trial {index}: {instance.name}/{name} is not linked")
    return problems


def run_lost_race(directory: Path) -> list[str]:
    """The other caller creates a folder right after this one saw it missing.

    That folder used to be taken for a stray file and renamed aside, so the
    other caller's instance vanished under it ("cannot find the path").
    """
    problems: list[str] = []
    instance = directory / "maestro-instances" / "lost-race"
    shared = installer.shared_data_directory(directory)
    real_isdir = installer.os.path.isdir
    for name, path in (("instance", instance), ("shared", shared)):
        raced = []

        def isdir(candidate: str) -> bool:
            if not raced and Path(candidate) == path:
                raced.append(candidate)
                path.mkdir(parents=True)
                (path / "theirs.txt").write_text("theirs", encoding="utf-8")
                return False  # What this caller saw, a moment too early.
            return real_isdir(candidate)

        installer.os.path.isdir = isdir
        try:
            notes = installer.link_shared_data(instance, directory)
        except installer.InstallError as exc:
            notes = [str(exc)]
        finally:
            installer.os.path.isdir = real_isdir
        if not raced or notes or not (path / "theirs.txt").is_file():
            problems.append(f"lost race for the {name} folder: {notes}")
        shutil.rmtree(directory)
        directory.mkdir()
    return problems


def main() -> int:
    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True)

    print(f"MaestroLauncher link_shared_data() concurrency test")
    print(f"  directory: {TARGET}")
    print(f"  trials:    {TRIALS} (2 threads racing a brand-new instance each time)\n")

    problems = run_lost_race(TARGET)
    print("  a folder that appears between the check and the fix is left alone")
    for i in range(TRIALS):
        problems.extend(run_trial(i, TARGET))
        print(f"\r  {i + 1}/{TRIALS}", end="", flush=True)
    print()

    variant_trials = 20
    for i in range(variant_trials):
        problems.extend(run_variant_trial(i, TARGET))
    print(f"  {variant_trials} more: plain and optimized instances of one version racing")

    shutil.rmtree(TARGET, ignore_errors=True)

    if problems:
        print(f"\nFAILED: {len(problems)} problem(s)")
        for p in problems[:20]:
            print(f"  {p}")
        return 1

    print(f"\n{TRIALS}/{TRIALS} trials: no exception, every shared folder linked correctly.")
    print("Milestone -- link_shared_data() concurrency -- PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
