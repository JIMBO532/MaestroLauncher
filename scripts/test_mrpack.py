"""Modrinth modpack import test (core/mrpack.py).

Offline part: safe_destination against a long list of hostile paths (and a
junction pointing out of the root), crafted malicious .mrpack files that must
be refused without writing anything outside the root and without leaving a
staging folder, unknown loader rejection before anything is created,
env.client filtering, and list_packs skipping broken folders.

Online part (real Modrinth): resolving links/slugs, listing a pack's versions,
a pack whose download fails its checksum (rolled back), cancelling a real
import part-way (rolled back), and a full end-to-end import of the small
Fabric pack "Adrenaline" for 1.21.1 into a temporary game folder, including
installing Minecraft and Fabric through core.installer.

If ./test_mc already has Minecraft 1.21.1 (from test_fabric.py), its files
are copied into the temp game folder first (assets hard-linked) to avoid
re-downloading ~1 GB; test_mc itself is only read.

    python scripts/test_mrpack.py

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

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core import mods as core_mods  # noqa: E402
from core import loaders  # noqa: E402
from core.mrpack import (  # noqa: E402
    PackCancelled,
    PackError,
    UnsafePath,
    UnsupportedPack,
    download_pack_version,
    install_pack,
    list_pack_versions,
    list_packs,
    read_pack,
    resolve_pack_source,
    safe_destination,
)

_passed = 0
_failed = 0
SECRET = "outside-marker"


def check(label: str, condition: bool, detail: str = "") -> None:
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed += 1
        print(f"  FAIL  {label}{'  -- ' + detail if detail else ''}")


def raises(func, exc_type=PackError) -> tuple[bool, str]:
    try:
        func()
    except exc_type as exc:
        return True, str(exc)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return False, "no exception"


def temp_root() -> Path:
    base = os.environ.get("MAESTRO_TEST_TMP")
    if base:
        Path(base).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="maestro-mrpack-", dir=base or None))


def index(files=None, deps=None, **extra) -> dict:
    data = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.0.0",
        "name": "Test Pack",
        "summary": "for tests",
        "files": files or [],
        "dependencies": deps or {"minecraft": "1.21.1", "fabric-loader": "0.16.5"},
    }
    data.update(extra)
    return data


def make_pack(path: Path, data: dict, entries: list[tuple] = ()) -> Path:
    """entries: (name, bytes) or (name, bytes, 'symlink')."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modrinth.index.json", json.dumps(data))
        for entry in entries:
            info = zipfile.ZipInfo(entry[0])
            if len(entry) > 2 and entry[2] == "symlink":
                info.external_attr = (0o120777 << 16)
            archive.writestr(info, entry[1])
    return path


def fake_file(path: str, client: str = "required", url: str = "https://cdn.modrinth.com/data/x/y.jar") -> dict:
    return {
        "path": path,
        "hashes": {"sha1": "0" * 40, "sha512": "0" * 128},
        "env": {"client": client, "server": "required"},
        "downloads": [url],
        "fileSize": 1,
    }


def tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


# --------------------------------------------------------------------------- offline


HOSTILE = [
    "../evil.jar", "mods/../../evil.jar", "mods/..", "..", ".", "", "/etc/passwd",
    "/evil.jar", "\\evil.jar", "C:/evil.jar", "C:evil.jar", "c:\\evil.jar",
    "//server/share/evil.jar", "\\\\server\\share\\evil.jar", "\\\\?\\C:\\evil.jar",
    "mods\\..\\..\\evil.jar", "mods/evil.jar\x00.txt", "mods/\x1fevil.jar",
    "CON", "con", "mods/con.txt", "mods/NUL", "aux.jar", "COM1.jar", "lpt9", "mods/PRN.log",
    "COM\u00b9.txt", "conin$", "CONOUT$.txt", "nul .txt", "mods/evil.jar:ads", "mods/./x.jar",
    "mods//x.jar", "mods/x.jar.", "mods/x.jar ", "mods/", "mods/x|y.jar", "mods/x?.jar",
    "mods/x*.jar", "mods/<x>.jar", 'mods/"x".jar', "a" * 300, "mods/" + "b" * 256,
]
BENIGN = ["mods/sodium.jar", "config/a b/c.json", "resourcepacks/x.zip", "con-fig/x.txt",
          "CONSOLE.txt", "mods/com10.jar", "options.txt", "a/b/c/d/e/f.txt"]


def path_tests(root: Path) -> None:
    print("\nsafe_destination\n")
    base = root / "safe"
    base.mkdir()
    for relpath in HOSTILE:
        ok, message = raises(lambda r=relpath: safe_destination(base, r), UnsafePath)
        check(f"rejects {relpath[:50]!r}", ok, message)
    for relpath in BENIGN:
        try:
            dest = safe_destination(base, relpath)
            good = str(dest).lower().startswith(str(base.resolve()).lower() + os.sep)
            check(f"accepts {relpath!r}", good, str(dest))
        except PackError as exc:
            check(f"accepts {relpath!r}", False, str(exc))
    ok, _ = raises(lambda: safe_destination(base, 123), UnsafePath)  # type: ignore[arg-type]
    check("rejects a non-string path", ok)

    if os.name == "nt":
        import _winapi

        outside = root / "outside-target"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(base / "link"))
        ok, message = raises(lambda: safe_destination(base, "link/evil.txt"), UnsafePath)
        check("rejects a path through a junction that leads outside", ok, message)
        inner = base / "inner"
        inner.mkdir()
        _winapi.CreateJunction(str(inner), str(base / "innerlink"))
        ok, message = raises(lambda: safe_destination(base, "innerlink/x.txt"), UnsafePath)
        check("rejects any path through an existing junction", ok, message)
        os.rmdir(base / "link")
        os.rmdir(base / "innerlink")


def malicious_pack_tests(root: Path) -> None:
    print("\nMalicious packs are refused and rolled back\n")
    game = root / "game-evil"
    game.mkdir()
    marker = root / "outside.txt"
    marker.write_text(SECRET)
    before_root = tree(root)
    good_override = ("overrides/config/fine.txt", b"fine")
    cases = {
        "files[] escaping with ..": (index([fake_file("../evil.jar")]), []),
        "files[] absolute path": (index([fake_file("C:/evil.jar")]), []),
        "files[] backslash trick": (index([fake_file("mods\\..\\..\\evil.jar")]), []),
        "files[] reserved name": (index([fake_file("mods/CON.jar")]), []),
        "overrides escaping with ..": (index(), [good_override, ("overrides/../../evil.txt", b"x")]),
        "overrides with backslashes": (index(), [good_override, ("overrides\\..\\..\\evil2.txt", b"x")]),
        "overrides absolute": (index(), [good_override, ("overrides//abs.txt", b"x")]),
        "overrides drive letter": (index(), [good_override, ("overrides/C:/evil.txt", b"x")]),
        "overrides device name": (index(), [good_override, ("overrides/NUL.txt", b"x")]),
        "client-overrides escaping": (index(), [good_override, ("client-overrides/a/../../../x", b"x")]),
        "client-overrides alternate stream": (index(), [good_override, ("client-overrides/a.txt:evil", b"x")]),
        "symlink entry": (index(), [good_override, ("overrides/link", b"../../../../outside.txt", "symlink")]),
    }
    for label, (data, entries) in cases.items():
        pack = make_pack(root / "evil.mrpack", data, entries)
        ok, message = raises(lambda p=pack: install_pack(p, game), UnsafePath)
        check(f"{label}: refused as unsafe", ok, message)
        instances = game / "maestro-instances"
        leftovers = list(instances.iterdir()) if instances.exists() else []
        check(f"{label}: no instance or staging folder left", not leftovers, str(leftovers))
        pack.unlink()
    check("nothing was written outside the game folder", tree(root) - before_root <= {
        str(p.relative_to(root)) for p in game.rglob("*")} and marker.read_text() == SECRET,
        str(sorted(tree(root) - before_root)))
    check("no evil files anywhere", not list(root.rglob("evil*")) and not list(root.rglob("abs.txt")))

    pack = make_pack(root / "host.mrpack", index([fake_file("mods/x.jar", url="https://evil.example.com/x.jar")]))
    ok, message = raises(lambda: install_pack(pack, game))
    check("a download from an untrusted host is refused", ok and "trust" in message, message)
    check("and rolled back", not list((game / "maestro-instances").iterdir()))

    print("\nDamaged packs\n")
    bad = root / "bad.mrpack"
    bad.write_bytes(b"not a zip")
    ok, message = raises(lambda: read_pack(bad))
    check("a non-zip is refused plainly", ok and "zip" in message, message)
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("hello.txt", "x")
    ok, message = raises(lambda: read_pack(bad))
    check("a zip without an index is refused", ok and "modrinth.index.json" in message, message)
    for label, data in {
        "formatVersion 2": index(formatVersion=2),
        "a non-minecraft game": index(game="terraria"),
        "no minecraft dependency": index(deps={"fabric-loader": "0.16.5"}),
        "a file without hashes": index([{"path": "mods/a.jar", "hashes": {}, "downloads": ["https://cdn.modrinth.com/a"]}]),
        "a file listed twice": index([fake_file("mods/a.jar"), fake_file("MODS/A.jar")]),
    }.items():
        make_pack(bad, data)
        ok, message = raises(lambda: read_pack(bad))
        check(f"{label} is refused", ok, message)


def unsupported_tests(root: Path) -> None:
    print("\nUnsupported loaders\n")
    for key, name in (("liteloader", "liteloader"), ("rift", "rift")):
        game = root / f"game-{key}"
        pack = make_pack(root / f"{key}.mrpack", index(deps={"minecraft": "1.20.1", key: "1.0"}),
                         [("overrides/config/x.txt", b"x")])
        ok, message = raises(lambda p=pack, g=game: install_pack(p, g), UnsupportedPack)
        check(f"{name} pack refused in plain English", ok and f"needs {name}" in message, message)
        check(f"{name}: nothing was created", not game.exists())


def filter_and_list_tests(root: Path) -> None:
    print("\nenv.client filtering and list_packs\n")
    pack = make_pack(root / "env.mrpack", index([
        fake_file("mods/required.jar", "required"),
        fake_file("mods/optional.jar", "optional"),
        fake_file("mods/server-only.jar", "unsupported"),
        {**fake_file("mods/no-env.jar"), "env": None},
    ]))
    parsed = read_pack(pack)
    with_optional = {f.path for f in parsed.client_files(True)}
    without = {f.path for f in parsed.client_files(False)}
    check("required + optional + no-env installed by default",
          with_optional == {"mods/required.jar", "mods/optional.jar", "mods/no-env.jar"}, str(with_optional))
    check("include_optional=False drops optional", without == {"mods/required.jar", "mods/no-env.jar"})
    check("unsupported (server-only) never installed", "mods/server-only.jar" not in with_optional)
    check("read_pack exposes name/version/deps", parsed.name == "Test Pack" and parsed.version_id == "1.0.0"
          and parsed.minecraft_version == "1.21.1" and parsed.loader_version == "0.16.5")

    game = root / "game-list"
    instances = game / "maestro-instances"
    (instances / "pack-broken").mkdir(parents=True)
    (instances / "pack-broken" / "maestro-pack.json").write_text("{ not json")
    (instances / "pack-empty").mkdir()
    (instances / "pack-file").write_text("a file, not a folder")
    (instances / "1.21.1-optimized").mkdir()
    (instances / "1.21.1-optimized" / "maestro-pack.json").write_text('{"completed": "x"}')
    good = instances / "pack-good"
    good.mkdir()
    (good / "maestro-pack.json").write_text(json.dumps({
        "format": 1, "name": "Good", "slug": "good", "minecraft": "1.21.1",
        "fabric_loader": "0.16.5", "launch_version_id": "fabric-loader-0.16.5-1.21.1"}))
    packs = list_packs(game)
    check("list_packs skips broken folders and finds the good one",
          [p.name for p in packs] == ["Good"] and packs[0].version_id_to_launch == "fabric-loader-0.16.5-1.21.1",
          str(packs))
    check("list_packs on a missing game folder is empty", list_packs(root / "nowhere") == [])


# --------------------------------------------------------------------------- online


def resolve_tests(root: Path) -> None:
    print("\nResolving pack sources (network)\n")
    local = make_pack(root / "local.mrpack", index())
    source = resolve_pack_source(f'"{local}"')
    check("a local .mrpack path resolves to a file", source.kind == "file" and source.path == local.resolve())
    ok, message = raises(lambda: resolve_pack_source(str(root / "missing.mrpack")))
    check("a missing .mrpack path is a plain error", ok and "find" in message, message)
    source = resolve_pack_source("adrenaline")
    check("a slug resolves to a modpack project", source.kind == "project" and source.slug == "adrenaline"
          and bool(source.project_id), str(source))
    by_id = resolve_pack_source(str(source.project_id))
    check("a project id resolves too", by_id.slug == "adrenaline")
    link = resolve_pack_source("https://modrinth.com/modpack/adrenaline/version/abc123")
    check("a modrinth.com link with a version resolves", link.slug == "adrenaline" and link.version_hint == "abc123")
    ok, message = raises(lambda: resolve_pack_source("https://modrinth.com/mod/sodium"))
    check("a mod link is refused", ok and "not a modpack" in message, message)
    ok, message = raises(lambda: resolve_pack_source("sodium"))
    check("a mod slug is refused", ok and "not a modpack" in message, message)
    ok, message = raises(lambda: resolve_pack_source("https://example.com/modpack/x"))
    check("a non-Modrinth link is refused", ok and "Modrinth" in message, message)
    ok, message = raises(lambda: resolve_pack_source("this-pack-does-not-exist-maestro-xyz"))
    check("an unknown slug is a plain error", ok and "Couldn't find" in message, message)


def seed_game(game: Path) -> bool:
    """Copy 1.21.1 out of ./test_mc so the test doesn't download the whole game."""
    source = REPO / "test_mc"
    if not (source / "versions" / "1.21.1" / "1.21.1.json").is_file():
        return False
    (game / "versions").mkdir(parents=True, exist_ok=True)
    shutil.copytree(source / "versions" / "1.21.1", game / "versions" / "1.21.1")
    for name in ("libraries", "runtime"):
        if (source / name).is_dir():
            shutil.copytree(source / name, game / name)
    if (source / "assets" / "indexes").is_dir():
        shutil.copytree(source / "assets" / "indexes", game / "assets" / "indexes")
    objects = source / "assets" / "objects"
    for item in objects.rglob("*") if objects.is_dir() else ():
        if item.is_file():
            target = game / "assets" / "objects" / item.relative_to(objects)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(item, target)  # content-addressed and never rewritten
            except OSError:
                shutil.copy2(item, target)
    return True


def end_to_end_tests(root: Path) -> None:
    print("\nList versions and download a real pack (network)\n")
    versions = list_pack_versions("adrenaline")
    check("list_pack_versions returns versions this launcher can run", bool(versions)
          and all(set(v.loaders) & loaders.NAMES.keys() or not set(v.loaders) - {"minecraft"} for v in versions))
    versions = [v for v in versions if "fabric" in v.loaders]
    order = [(v.version_type != "release") for v in versions]
    check("releases come first", order == sorted(order))
    chosen = next((v for v in versions if "1.21.1" in v.game_versions), None)
    check("there is a 1.21.1 version", chosen is not None)
    if chosen is None:
        return
    downloads = root / "downloads"
    progress: list[int] = []
    pack_path = download_pack_version(chosen, downloads, on_progress=lambda p: progress.append(p.current))
    check("download_pack_version verifies and saves the .mrpack",
          pack_path.is_file() and hashlib.sha512(pack_path.read_bytes()).hexdigest() == chosen.file_sha512)
    check("no .part file left", not list(downloads.glob("*.part")))
    parsed = read_pack(pack_path)
    expected_mods = {f.path for f in parsed.client_files(True)}
    server_only = {f.path for f in parsed.files if f.client == "unsupported"}
    print(f"    {parsed.name} {parsed.version_id}: {len(parsed.files)} files, "
          f"{len(server_only)} server-only, deps {parsed.dependencies}")

    game = root / "game"
    game.mkdir()
    seeded = seed_game(game)
    print(f"    seeded game folder from test_mc: {seeded}")

    print("\nChecksum failure rolls back (network)\n")
    lithium = core_mods._api_get("/project/lithium/version", {"game_versions": '["1.21.1"]'})[-1]
    url = next(f for f in lithium["files"] if f["primary"])["url"]
    wrong = {**fake_file("mods/lithium.jar", url=url)}
    bad_pack = make_pack(root / "badhash.mrpack", index([wrong]), [("overrides/config/x.txt", b"x")])
    ok, message = raises(lambda: install_pack(bad_pack, game))
    check("a file failing its checksum fails the import", ok and "damaged" in message, message)
    check("and leaves no instance or staging folder", not list((game / "maestro-instances").iterdir()))

    print("\nCancel a real import part-way (network)\n")
    cancel = threading.Event()

    def cancel_after_three(p) -> None:
        if p.status.startswith("Downloading mods") and p.current >= 3:
            cancel.set()

    ok, message = raises(lambda: install_pack(pack_path, game, cancel_after_three, cancel), PackCancelled)
    check("cancel raises PackCancelled", ok, message)
    check("cancel leaves no instance or staging folder", not list((game / "maestro-instances").iterdir()))

    print("\nFull import (network; installs Minecraft + Fabric into the temp game folder)\n")
    statuses: list[str] = []

    def record(p) -> None:
        if not statuses or statuses[-1] != p.status:
            statuses.append(p.status)

    source = resolve_pack_source("adrenaline")
    instance = install_pack(pack_path, game, record, threading.Event(),
                            project_id=source.project_id, version_id=chosen.version_id, slug=source.slug)
    folder = instance.directory
    check("instance is maestro-instances/pack-adrenaline", folder == game / "maestro-instances" / "pack-adrenaline",
          str(folder))
    mods_present = {f"mods/{p.name}" for p in (folder / "mods").iterdir()}
    check("every client file was installed", expected_mods <= mods_present, str(expected_mods - mods_present))
    check("server-only files were skipped", not (server_only & mods_present), str(server_only & mods_present))
    check("downloads match their sha512", all(
        hashlib.sha512((folder / f.path).read_bytes()).hexdigest() == f.sha512
        for f in parsed.client_files(True) if f.sha512))
    check("overrides were extracted", (folder / "config").is_dir() and any((folder / "config").rglob("*")))
    check("no .part files left", not list(folder.rglob("*.part")))
    check("launch id is the Fabric profile", instance.version_id_to_launch ==
          f"fabric-loader-{parsed.loader_version}-{parsed.minecraft_version}", instance.version_id_to_launch)
    check("Fabric profile exists in the game folder",
          (game / "versions" / instance.version_id_to_launch / f"{instance.version_id_to_launch}.json").is_file())
    info = json.loads((folder / "maestro-pack.json").read_text(encoding="utf-8"))
    check("maestro-pack.json records the pack", info["format"] == 1 and info["project_id"] == source.project_id
          and info["version_id"] == chosen.version_id and info["launch_version_id"] == instance.version_id_to_launch
          and info["minecraft"] == "1.21.1" and bool(info["installed_at"]), str(info))
    check("progress was reported through every stage", any("Downloading mods" in s for s in statuses)
          and any("Installing Minecraft" in s for s in statuses), str(statuses[:8]))
    check("no staging folder left", not list((game / "maestro-instances").glob(".staging-*")))

    from core.launch import build_command

    command = build_command(instance.version_id_to_launch, game, "MaestroTester",
                            "00000000-0000-0000-0000-000000000000", "dummy-token", game_directory=folder)
    check("a launch command builds with the pack folder as game directory",
          any(str(folder.resolve()).lower() in part.lower() or "pack-adrenaline" in part for part in command))

    again = install_pack(pack_path, game, slug=source.slug)
    check("installing again makes pack-adrenaline-2", again.directory.name == "pack-adrenaline-2")
    names = [p.directory.name for p in list_packs(game)]
    check("list_packs finds both", sorted(names) == ["pack-adrenaline", "pack-adrenaline-2"], str(names))


def main() -> int:
    root = temp_root()
    print(f"Working in {root}")
    try:
        path_tests(root)
        malicious_pack_tests(root)
        unsupported_tests(root)
        filter_and_list_tests(root)
        resolve_tests(root)
        end_to_end_tests(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print(f"\n  {_passed} passed, {_failed} failed")
    if _failed:
        print("\nFAILED")
        return 1
    print("\nmrpack PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
