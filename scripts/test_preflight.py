"""Pre-launch checks: thresholds, Java mapping, install integrity.

Pure rules are driven with plain numbers; integrity is tested on a fake game
folder built in a temp directory. No network, no login. Finishes with a
read-only dry run against the real game folder if one exists.

    python scripts/test_preflight.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import installer, launch, preflight  # noqa: E402
from core.preflight import BLOCK, OK, WARN, GB  # noqa: E402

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


def statuses(checks) -> dict:
    return {c.id: c.status for c in checks}


def test_disk() -> None:
    print("disk thresholds")
    check("500 MB blocks", preflight.evaluate_disk(500 * 1024 * 1024, "drive C:").status == BLOCK)
    blocked = preflight.evaluate_disk(int(0.99 * GB), "drive D:")
    check("just under 1 GB blocks", blocked.status == BLOCK)
    check("block names the drive", "drive D:" in blocked.detail, blocked.detail)
    check("block says how much to free", "Free up about" in blocked.detail, blocked.detail)
    check("1.5 GB warns", preflight.evaluate_disk(int(1.5 * GB), "drive C:").status == WARN)
    check("exactly 1 GB warns", preflight.evaluate_disk(GB, "drive C:").status == WARN)
    check("2 GB is ok", preflight.evaluate_disk(2 * GB, "drive C:").status == OK)
    check("drive label", preflight.drive_label(r"C:\Users\x\AppData") == "drive C:")


def test_memory() -> None:
    print("RAM thresholds")
    ev = preflight.evaluate_memory
    s = statuses(ev(4096, 16384, 12000))
    check("4 of 16 GB ok", s == {"memory": OK}, str(s))
    s = statuses(ev(8192, 8192, 6000))
    check("all of RAM blocks", s.get("memory") == BLOCK, str(s))
    c = ev(10000, 8192, 6000)[0]
    check("more than installed blocks with auto-fix", c.status == BLOCK and c.fix == "auto_fix_ram")
    check("says installed amount", "8 GB" in c.detail, c.detail)
    s = statuses(ev(7500, 8192, 7000))
    check("leaving <1 GB blocks", s.get("memory") == BLOCK, str(s))
    s = statuses(ev(6656, 8192, 7000))
    check("leaving 1.5 GB warns", s.get("memory") == WARN, str(s))
    s = statuses(ev(400, 8192, 7000))
    check("far too little blocks", s.get("memory") == BLOCK, str(s))
    s = statuses(ev(512, 8192, 7000))
    check("512 MB blocks", s.get("memory") == BLOCK, str(s))
    check("1 GB is fine", statuses(ev(1024, 8192, 7000)) == {"memory": OK})
    check("one minimum everywhere", preflight.MIN_RECOMMENDED_MB == launch.MINIMUM_MEMORY_MB == 1024 and launch.DEFAULT_MEMORY_MB == 2048)
    s = statuses(ev(2048, 16384, 12000, java_64bit=False))
    check("32-bit Java + 2 GB warns", s.get("memory_java32") == WARN, str(s))
    s = statuses(ev(1536, 16384, 12000, java_64bit=False))
    check("32-bit Java + 1.5 GB fine", "memory_java32" not in s, str(s))
    s = statuses(ev(4096, 16384, 1000))
    check("little free RAM warns", s.get("memory_free") == WARN, str(s))
    s = statuses(ev(4096, None, None))
    check("unknown RAM warns", s.get("memory") == WARN, str(s))

    rec = preflight.recommended_memory_mb
    check("4 GB PC -> 2 GB", rec(4096) == 2048, str(rec(4096)))
    check("3 GB PC -> 1 GB floor", rec(3072) == 1024, str(rec(3072)))
    check("2 GB PC -> 1 GB floor", rec(2048) == 1024, str(rec(2048)))
    check("8 GB PC -> 4 GB", rec(8192) == 4096, str(rec(8192)))
    check("7.9 GB PC (reported) -> 2 GB", rec(8000) == 2048, str(rec(8000)))
    check("16 GB PC -> 6 GB", rec(16384) == 6144, str(rec(16384)))
    check("32 GB PC -> 6 GB", rec(32768) == 6144, str(rec(32768)))
    check("vanilla on 32 GB -> 4 GB", rec(32768, "vanilla") == 4096)
    check("32-bit Java caps 1.5 GB", rec(16384, java_64bit=False) == 1536)
    for total in (2048, 4096, 6144, 8192, 12288, 16384, 65536):
        value = rec(total)
        check(
            f"recommendation for {total} passes its own check",
            all(c.status != BLOCK for c in ev(value, total, total)),
        )

    status = preflight.memory_status()
    check("GlobalMemoryStatusEx answers", status is not None and status[0] > 512, str(status))


def test_java_mapping() -> None:
    print("Java version per Minecraft version")
    table = {
        "1.8.9": 8,
        "1.12.2": 8,
        "1.16.5": 8,
        "1.17": 16,
        "1.17.1": 16,
        "1.18": 17,
        "1.18.2": 17,
        "1.20.4": 17,
        "1.20.5": 21,
        "1.20.6": 21,
        "1.21.1": 21,
        "1.21.11": 21,
        "26.1": 25,
        "26.2": 25,
        "24w14a": None,
    }
    for version, expected in table.items():
        got = preflight.fallback_java_major(version)
        check(f"{version} -> Java {expected}", got == expected, str(got))

    parse = preflight.parse_java_version
    check(
        "parse Java 21 64-bit",
        parse('openjdk version "21.0.3" 2024-04-16 LTS\nOpenJDK 64-Bit Server VM') == (21, True),
    )
    check(
        "parse Java 8 32-bit",
        parse('java version "1.8.0_51"\nJava HotSpot(TM) Client VM (build 25.51-b03)') == (8, False),
    )
    check("parse Java 17", parse('openjdk version "17" 2021-09-14\nOpenJDK 64-Bit Server VM')[0] == 17)
    check("parse garbage", parse("nonsense") == (None, None))

    ev = preflight.evaluate_java
    info = preflight.JavaInfo("java.exe", 17, True, "openjdk 17")
    check("Java 17 for 1.21.1 blocks", ev(info, 21, "1.21.1").status == BLOCK)
    check("too old says repair", ev(info, 21, "1.21.1").fix == "repair")
    check("Java 17 for 1.20.4 ok", ev(info, 17, "1.20.4").status == OK)
    check("missing Java blocks", ev(None, 21, "1.21.1").status == BLOCK)
    broken = preflight.JavaInfo("java.exe", None, None, "", "could not be started")
    check("broken Java blocks with repair", ev(broken, 21, "1.21.1").fix == "repair")

    missing = preflight.probe_java(str(Path(tempfile.gettempdir()) / "no-such-java" / "java.exe"))
    check("probing a missing java reports an error", missing.error is not None)
    real = installer.find_java_executable(installer.default_directory(), None)
    if real:
        info = preflight.probe_java(real)
        check(f"probe real Java ({info.version_text})", info.major is not None and info.error is None, str(info))
    else:
        print("  SKIP  no Java on this PC to probe")


def _zip(path: Path, size_pad: int = 0) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a.class", b"x" * 100 + b"y" * size_pad)
    return path.stat().st_size


def build_fake_game(root: Path) -> None:
    """A miniature installed 1.21.1 + Fabric profile + Optimized profile."""
    versions = root / "versions"
    jar_size = _zip(versions / "1.21.1" / "1.21.1.jar")
    lib = "com/example/lib/1.0/lib-1.0.jar"
    _zip(root / "libraries" / lib)
    digest = "ab" + "c" * 38
    objects = root / "assets" / "objects" / "ab"
    objects.mkdir(parents=True)
    (objects / digest).write_bytes(b"sound")
    (root / "assets" / "indexes").mkdir(parents=True)
    (root / "assets" / "indexes" / "17.json").write_text(
        json.dumps({"objects": {"minecraft/sounds/x.ogg": {"hash": digest, "size": 5}}})
    )
    vanilla = {
        "id": "1.21.1",
        "assets": "17",
        "assetIndex": {"id": "17"},
        "downloads": {"client": {"size": jar_size, "sha1": "0" * 40, "url": "http://x"}},
        "javaVersion": {"component": "java-runtime-delta", "majorVersion": 21},
        "libraries": [
            {"name": "com.example:lib:1.0", "downloads": {"artifact": {"path": lib}}},
            {"name": "org.lwjgl:only-mac:1.0", "rules": [{"action": "allow", "os": {"name": "osx"}}],
             "downloads": {"artifact": {"path": "org/lwjgl/only-mac/1.0/only-mac-1.0.jar"}}},
        ],
    }
    (versions / "1.21.1" / "1.21.1.json").write_text(json.dumps(vanilla))

    fabric_id = "fabric-loader-0.16.5-1.21.1"
    _zip(root / "libraries" / "net/fabricmc/fabric-loader/0.16.5/fabric-loader-0.16.5.jar")
    (versions / fabric_id).mkdir(parents=True)
    shutil.copy(versions / "1.21.1" / "1.21.1.jar", versions / fabric_id / f"{fabric_id}.jar")
    fabric = {
        "id": fabric_id,
        "inheritsFrom": "1.21.1",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.5", "url": "https://maven.fabricmc.net/"}],
    }
    (versions / fabric_id / f"{fabric_id}.json").write_text(json.dumps(fabric))

    optimized = dict(fabric, id="1.21.1-optimized", jar=fabric_id)
    (versions / "1.21.1-optimized").mkdir()
    (versions / "1.21.1-optimized" / "1.21.1-optimized.json").write_text(json.dumps(optimized))


def test_integrity(root: Path) -> None:
    print("install integrity")
    game = root / "game"
    build_fake_game(game)
    fabric_id = "fabric-loader-0.16.5-1.21.1"

    check("find vanilla profile", preflight.find_profile_id("1.21.1", "vanilla", game) == "1.21.1")
    check("find fabric profile", preflight.find_profile_id("1.21.1", "fabric", game) == fabric_id)
    check("find optimized profile", preflight.find_profile_id("1.21.1", "optimized", game) == "1.21.1-optimized")
    check("not installed -> None", preflight.find_profile_id("1.20.1", "fabric", game) is None)
    check("loader version from JSON", preflight.loader_version(fabric_id, game) == "0.16.5")
    check("loader version via optimized", preflight.loader_version("1.21.1-optimized", game) == "0.16.5")

    for profile in ("1.21.1", fabric_id, "1.21.1-optimized"):
        problems = preflight.integrity_problems(profile, game)
        check(f"healthy {profile}", problems == [], str(problems))
    check("required Java read from JSON via mll", preflight.required_java_major(fabric_id, game) == 21,
          str(preflight.required_java_major(fabric_id, game)))

    jar = game / "versions" / "1.21.1" / "1.21.1.jar"
    original = jar.read_bytes()
    jar.write_bytes(b"not a zip at all" * 10)
    problems = preflight.integrity_problems("1.21.1", game)
    check("corrupt jar detected", any("1.21.1.jar" in p for p in problems), str(problems))
    jar.write_bytes(b"")
    check("empty jar detected", any("empty" in p for p in preflight.integrity_problems("1.21.1", game)))
    jar.unlink()
    check("missing jar detected", any("missing" in p for p in preflight.integrity_problems("1.21.1", game)))
    jar.write_bytes(original)

    fjar = game / "versions" / fabric_id / f"{fabric_id}.jar"
    fjar.write_bytes(original[: len(original) // 2])
    check("truncated Fabric jar detected", preflight.integrity_problems(fabric_id, game) != [])
    check("optimized uses Fabric's jar", preflight.integrity_problems("1.21.1-optimized", game) != [])
    fjar.write_bytes(original)

    vjson = game / "versions" / "1.21.1" / "1.21.1.json"
    saved = vjson.read_text()
    vjson.write_text("{ broken json")
    problems = preflight.integrity_problems("1.21.1", game)
    check("damaged version JSON detected", problems and "damaged" in problems[0], str(problems))
    check("damaged parent JSON detected from Fabric", preflight.integrity_problems(fabric_id, game) != [])
    vjson.unlink()
    check("missing version JSON detected", "missing" in preflight.integrity_problems("1.21.1", game)[0])
    vjson.write_text(saved)

    lib = game / "libraries" / "com/example/lib/1.0/lib-1.0.jar"
    lib.rename(lib.with_suffix(".bak"))
    check("missing library detected", any("library" in p for p in preflight.integrity_problems("1.21.1", game)))
    lib.with_suffix(".bak").rename(lib)

    loader = game / "libraries" / "net/fabricmc/fabric-loader/0.16.5/fabric-loader-0.16.5.jar"
    loader.write_bytes(b"junk")
    check("damaged Fabric loader detected", any("Fabric loader" in p for p in preflight.integrity_problems(fabric_id, game)),
          str(preflight.integrity_problems(fabric_id, game)))
    _zip(loader)

    obj = game / "assets" / "objects" / "ab" / ("ab" + "c" * 38)
    obj.unlink()
    check("missing asset detected", any("sound or texture" in p for p in preflight.integrity_problems("1.21.1", game)))
    obj.write_bytes(b"sound")

    (game / "assets" / "indexes" / "17.json").unlink()
    check("missing asset index detected", any("index" in p for p in preflight.integrity_problems("1.21.1", game)))

    # The whole run, with a Java that does not exist and fixed memory figures.
    instance = game / "maestro-instances" / "1.21.1"
    result = preflight.run_preflight(
        game, "1.21.1", "fabric", 12000, instance,
        java_executable=str(root / "nope" / "javaw.exe"), memory=(8192, 4000),
    )
    s = statuses(result.checks)
    check("run: profile resolved", result.profile_id == fabric_id, str(result.profile_id))
    check("run: java blocks", s.get("java") == BLOCK, str(s))
    check("run: install blocks (index missing)", s.get("install") == BLOCK, str(s))
    check("run: RAM blocks", s.get("memory") == BLOCK, str(s))
    check("run: disk ok", s.get("disk") == OK, str(s))
    check("run: blocked overall", result.blocked and result.to_dict()["status"] == BLOCK)
    check("run: recommendation 4 GB on 8 GB", result.recommended_memory_mb == 4096)
    fixes = {c.id: c.fix for c in result.checks}
    check("run: fixes named", fixes.get("java") == "repair" and fixes.get("memory") == "auto_fix_ram", str(fixes))
    check("run: details are plain sentences", all(c.detail.endswith(".") for c in result.checks),
          str([c.detail for c in result.checks]))

    fresh = preflight.run_preflight(game, "1.20.1", "fabric", 2048, game / "x", memory=(16384, 9000))
    check("not installed version is not blocked", not fresh.blocked, preflight.summarize(fresh.checks))


def real_dry_run() -> None:
    print("read-only dry run on the real game folder")
    game = installer.default_directory()
    if not (game / "versions").is_dir():
        print("  SKIP  no real game folder")
        return
    for version in sorted({installer.base_game_version(v, game) for v in installer.installed_versions(game)})[:4]:
        for variant in ("vanilla", "fabric", "optimized"):
            instance = installer.variant_instance(version, variant, game)
            result = preflight.run_preflight(game, version, variant, 4096, instance)
            print(f"    {version:>14} {variant:<9} -> {result.status:<5} ({result.profile_id})")
            for problem in result.problems:
                print(f"        {problem.status}: {problem.title}: {problem.detail}")
    check("real dry run completed", True)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="maestro-preflight-") as temp:
        test_disk()
        test_memory()
        test_java_mapping()
        test_integrity(Path(temp))
    real_dry_run()
    print(f"\n{_passed} passed, {_failed} failed")
    if _failed:
        print("FAILED")
        return 1
    print("PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
