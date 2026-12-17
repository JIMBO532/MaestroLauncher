"""Milestone 1 acceptance test.

Installs a Minecraft version into ./test_mc/ and prints live progress.
Exits 0 on success, 1 on failure.

    python scripts/test_install.py
    python scripts/test_install.py 1.20.4
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.installer import (  # noqa: E402
    InstallError,
    Progress,
    install_version,
    installed_versions,
    is_installed,
    latest_release,
    version_files_complete,
)

TARGET = Path(__file__).resolve().parent.parent / "test_mc"
BAR_WIDTH = 30

_last_draw = 0.0


def render(progress: Progress) -> None:
    """Throttled single-line progress bar. 20 fps is plenty; the library fires
    this callback thousands of times and unthrottled printing dominates runtime."""
    global _last_draw
    now = time.monotonic()
    if now - _last_draw < 0.05 and progress.percent < 100:
        return
    _last_draw = now

    filled = int(BAR_WIDTH * progress.fraction)
    bar = "#" * filled + "-" * (BAR_WIDTH - filled)
    status = progress.status[:42].ljust(42)
    print(f"\r[{bar}] {progress.percent:3d}%  {status}", end="", flush=True)


def check_partial_installs(version: str, path: Path) -> bool:
    """An install cut short is spotted, a corrupt version JSON does not take
    the whole list down, and a network error says so. Offline, on copies."""
    import json
    import shutil
    import tempfile

    import minecraft_launcher_lib as mll
    import requests

    ok = True

    def check(label: str, condition: bool) -> None:
        nonlocal ok
        print(f"  {'PASS' if condition else 'FAIL'}  {label}")
        ok = ok and condition

    print("\nPartial and broken installs\n")
    check("the finished install counts as complete", version_files_complete(version, path))
    with tempfile.TemporaryDirectory(prefix="maestro-partial-") as tmp:
        root = Path(tmp)
        folder = root / "versions" / version
        folder.mkdir(parents=True)
        shutil.copy2(path / "versions" / version / f"{version}.json", folder / f"{version}.json")
        check("a version whose jar never arrived is installed...", is_installed(version, root))
        check("...but not complete", not version_files_complete(version, root))
        (folder / f"{version}.jar").write_bytes(b"truncated")
        check("a truncated client jar is not complete", not version_files_complete(version, root))

        broken = root / "versions" / "broken"
        broken.mkdir()
        (broken / "broken.json").write_text('{"id": "bro', encoding="utf-8")
        try:
            listed = installed_versions(root)
            check("a half-written version JSON does not break the list", listed == [version])
        except Exception as exc:  # noqa: BLE001
            check(f"a half-written version JSON does not break the list ({exc!r})", False)
        json.loads((folder / f"{version}.json").read_text(encoding="utf-8"))

        real = mll.install.install_minecraft_version

        def offline(*_args, **_kwargs):
            raise requests.ConnectionError("simulated: no network")

        mll.install.install_minecraft_version = offline
        try:
            install_version(version, root)
            check("an offline install raises InstallError", False)
        except InstallError as exc:
            check("an offline install says to check the connection", "internet" in str(exc))
        finally:
            mll.install.install_minecraft_version = real
    return ok


def main() -> int:
    version = sys.argv[1] if len(sys.argv) > 1 else "1.21.1"

    print(f"MaestroLauncher install test")
    print(f"  version:   {version}")
    print(f"  directory: {TARGET}")

    try:
        print(f"  latest release available: {latest_release()}")
    except InstallError as exc:
        print(f"\nCould not reach Mojang: {exc}")
        return 1

    if is_installed(version, TARGET):
        print("  already installed -- re-running to confirm it is a no-op\n")
    else:
        print()

    started = time.monotonic()
    try:
        path = install_version(version, TARGET, on_progress=render)
    except InstallError as exc:
        print(f"\n\nFAILED: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n\nCancelled.")
        return 1

    elapsed = time.monotonic() - started
    print(f"\n\nInstalled in {elapsed:.1f}s")

    if not is_installed(version, path):
        print("FAILED: install finished but the version does not validate.")
        return 1

    jar = path / "versions" / version / f"{version}.jar"
    print(f"  client jar: {jar.exists()} ({jar.stat().st_size // 1024 // 1024} MB)"
          if jar.exists() else "  client jar: MISSING")
    print(f"  libraries:  {sum(1 for _ in (path / 'libraries').rglob('*.jar'))} jars")
    if not check_partial_installs(version, path):
        print("\nFAILED: partial-install checks")
        return 1
    print("\nMilestone 1 PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
