"""Starting this launcher on what 1.5, 1.6 and 1.7 left behind.

    python scripts/test_upgrades.py

There are two kinds of test. The fixtures below are what those versions write,
byte for byte apart from the encrypted login, and always run. Where the git tags
are there (not in a shallow CI checkout), the old launchers' own code also
writes the folders, in its own process.

1.6 was never tagged: its files are 1.5's plus the instances and profiles that
1.7 still writes the same way. Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from core import accounts, installer, instances, migration, modmanager, mrpack, profiles, servers  # noqa: E402
from fake_modrinth import jar  # noqa: E402
import gui_web.app as app  # noqa: E402

TOKENS = {"a" * 32: "fixture-token-alpha", "b" * 32: "fixture-token-beta"}
NAMED = "instance:" + "c" * 32

# Runs in an old launcher's own folder, so only it decides what is written.
OLD_CODE = r"""
import json, os, sys
from pathlib import Path
data, game = Path(sys.argv[1]), Path(sys.argv[2])
from core import __version__, accounts, auth, installer, migration, servers
migration.migrate_all(game, classify=lambda jars, known: set())
Account = auth.Account
accounts.add_or_update(data, Account(username="Alpha", uuid="a" * 32, access_token="x", refresh_token="fixture-token-alpha"))
accounts.add_or_update(data, Account(username="Beta", uuid="b" * 32, access_token="x", refresh_token="fixture-token-beta"))
accounts.set_active(data, "a" * 32)
servers.save_servers(data, [
    servers.ServerEntry(name="Home", host="play.example.org", port=25565, version="1.21.1", variant="optimized"),
    servers.ServerEntry(name="\u03a0\u03b1\u03c1\u03ad\u03b1", host="10.0.0.5", port=25570, version="1.20.1", variant="pack:pack-cozy"),
])
optimized = installer.variant_instance("1.21.1", "optimized", game)
installer.mark_optimized_instance(optimized, "1.21.1", "install")
installer.record_optimized_pack(optimized, {"projects": 1})
migration.migrate_all(game, classify=lambda jars, known: set())
for instance in (installer.variant_instance("1.21.1", "fabric", game), optimized):
    installer.link_shared_data(instance, game)
print(__version__)
if __version__.startswith("1.7"):
    from core import instances, profiles
    item = instances.create(game, "My world", "1.21.1", "fabric")
    profiles.set_memory(data, game, "1.21.1", "fabric", 4096)
    session = profiles.Session(data, game, "1.21.1", item.variant, 0.0, 1700000000)
    import time
    session.started = time.monotonic() - 3600
    session.checkpoint()
    print(item.variant)
"""

HOME = {
    "id": "11111111111141118111111111111111", "name": "Home", "host": "play.example.org", "port": 25565,
    "version": "1.21.1", "variant": "optimized",
}
FRIENDS = {
    "id": "22222222222242228222222222222222", "name": "Παρέα", "host": "10.0.0.5", "port": 25570,
    "version": "1.20.1", "variant": "pack:pack-cozy",
}


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def add_games(game: Path) -> None:
    """Versions, mods, worlds and a modpack: the same files in every version."""
    versions = game / "versions"
    write_json(versions / "1.21.1" / "1.21.1.json", {"id": "1.21.1", "type": "release", "libraries": []})
    write_json(versions / "1.20.1" / "1.20.1.json", {"id": "1.20.1", "type": "release", "libraries": []})
    fabric = "fabric-loader-0.16.5-1.21.1"
    write_json(versions / fabric / f"{fabric}.json", {"id": fabric, "inheritsFrom": "1.21.1", "libraries": [
        {"name": "net.fabricmc:fabric-loader:0.16.5"}]})
    write_json(versions / "1.21.1-optimized" / "1.21.1-optimized.json", {
        "id": "1.21.1-optimized", "inheritsFrom": "1.21.1", "jar": fabric, "libraries": []})
    root = game / "maestro-instances"
    for folder, names in (("1.21.1", ["sodium", "minimap"]), ("1.21.1-optimized", ["sodium", "lithium"]), ("pack-cozy", ["farming"])):
        (root / folder / "mods").mkdir(parents=True, exist_ok=True)
        for name in names:
            (root / folder / "mods" / f"{name}.jar").write_bytes(jar(name))
        write_json(root / folder / "config" / "game.json", {"kept": folder})
    (root / "1.21.1" / "mods" / "zoom.jar.disabled").write_bytes(jar("zoom"))
    write_json(root / "pack-cozy" / "maestro-pack.json", {
        "format": 1, "name": "Cozy", "slug": "cozy", "minecraft": "1.20.1", "fabric_loader": "0.16.5",
        "launch_version_id": "fabric-loader-0.16.5-1.20.1", "version": "2.0", "source": "cozy.mrpack"})
    (root / "pack-cozy" / "saves" / "Pack world").mkdir(parents=True, exist_ok=True)
    (root / "pack-cozy" / "saves" / "Pack world" / "level.dat").write_bytes(b"pack world")
    for world in ("Home", "Κάστρο"):
        folder = game / "maestro-shared" / "saves" / world
        (folder / "region").mkdir(parents=True, exist_ok=True)
        (folder / "level.dat").write_bytes(f"level {world}".encode())
        (folder / "region" / "r.0.0.mca").write_bytes(os.urandom(4096))
    (game / "options.txt").write_text("fov:0.5\n", encoding="utf-8")


def add_launcher_files(data: Path, game: Path) -> None:
    write_json(data / "settings.json", {"gameFolder": str(game)})
    (data / "background.jpg").write_bytes(b"\xff\xd8\xff picture")
    (data / "webview").mkdir(exist_ok=True)
    (data / "webview" / "Local State").write_bytes(b"{}")


def add_accounts(data: Path) -> None:
    entries = []
    for number, (uuid, token) in enumerate(TOKENS.items()):
        protected, kind = accounts.protect_token(token)
        entries.append({"uuid": uuid, "username": ("Alpha", "Beta")[number], "refresh_token_protected": protected,
                        "protection": kind, "needs_sign_in": False, "last_used": f"2026-11-0{2 - number}T10:00:00+00:00"})
    write_json(data / "maestro_accounts.json", {"format": 1, "active": "a" * 32, "accounts": entries})


class Upgrade(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data, self.game = root / "Δεδομένα", root / "game"
        self.data.mkdir()
        self.game.mkdir()

    def files(self) -> dict[str, str]:
        """Everything someone would miss: worlds, mods, configs, options and pictures."""
        found = {}
        for root in (self.data, self.game):
            for current, _folders, names in os.walk(root):
                for name in names:
                    path = Path(current) / name
                    if not name.startswith("maestro") and "versions" not in path.parts and name != "servers.json" and "profiles" not in path.parts:
                        found[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
        return found

    def start(self) -> app.Api:
        """What the launcher does when it opens, without a window or the internet."""
        with patch.object(app, "settings_path", return_value=self.data / "settings.json"):
            folder = app.load_saved_game_folder()
        self.assertEqual(folder, self.game)
        api = app.Api()
        api._directory = folder
        api._x_data_dir = lambda: self.data
        self.assertEqual(migration.migrate_all(folder, classify=lambda _jars, _known: None), [])
        return api

    def check(self, named: str = "", old_accounts: bool = False) -> None:
        before = self.files()
        for _ in range(2):  # and again: an upgrade has to be able to run twice
            api = self.start()

            saved = accounts.list_accounts(self.data)
            expected = {"a" * 32: "Alpha"} if old_accounts else {"a" * 32: "Alpha", "b" * 32: "Beta"}
            self.assertEqual({entry.uuid: entry.username for entry in saved}, expected)
            self.assertFalse(any(entry.needs_sign_in for entry in saved))
            self.assertEqual(accounts.get_active(self.data).uuid, "a" * 32)
            for uuid in expected:
                self.assertEqual(accounts.load_token(self.data, uuid), TOKENS[uuid])

            listed = servers.load_servers(self.data)
            self.assertEqual([(s.name, s.host, s.port, s.version, s.variant) for s in listed], [
                ("Home", "play.example.org", 25565, "1.21.1", "optimized"),
                ("Παρέα", "10.0.0.5", 25570, "1.20.1", "pack:pack-cozy")])

            installed = app._classify_installed(self.game)
            self.assertEqual(installed["1.21.1"], {"fabric": True, "optimized": True, "vanilla": True})
            self.assertEqual(mrpack.read_pack_instance(self.game / "maestro-instances" / "pack-cozy").name, "Cozy")
            choices = api.extra_version_choices()
            self.assertTrue(choices["ok"], choices)
            variants = {choice["variant"] for choice in choices["choices"]}
            self.assertLessEqual({"fabric", "optimized", "vanilla", "pack:pack-cozy"}, variants)

            plain = installer.variant_instance("1.21.1", "fabric", self.game)
            found = modmanager.list_mods(plain, identify=False)
            self.assertEqual({mod.file_name for mod in found}, {"sodium.jar", "minimap.jar", "zoom.jar.disabled"})
            for variant in ("fabric", "optimized"):
                instance = installer.variant_instance("1.21.1", variant, self.game)
                installer.link_shared_data(instance, self.game)
                self.assertEqual({p.name for p in (instance / "saves").iterdir()}, {"Home", "Κάστρο"})
            pages = [("1.21.1", "fabric"), ("1.21.1", "optimized"), ("1.21.1", "vanilla"), ("1.20.1", "pack:pack-cozy")]
            if named:
                self.assertIn("My world", [item.name for item in instances.list_instances(self.game)])
                self.assertIn(named, variants)
                pages.append(("1.21.1", named))
                self.assertEqual(profiles.settings(self.data, self.game, "1.21.1", "fabric")["memoryMb"], 4096)
                played = profiles.settings(self.data, self.game, "1.21.1", named)
                self.assertEqual((played["seconds"] // 60, played["lastPlayed"]), (60, 1700000000))
            for version, variant in pages:
                info = api.get_instance_info(version, variant)
                self.assertTrue(info["ok"], (variant, info))

            # Options move into the shared folder the first time, so go by what is in the files.
            lost = set(before.values()) - set(self.files().values())
            self.assertEqual([name for name, digest in before.items() if digest in lost], [], "nothing anyone made is lost")
            for world in ("Home", "Κάστρο"):
                self.assertTrue((self.game / "maestro-shared" / "saves" / world / "level.dat").is_file())

        # Saving with this version keeps the entries it did not touch.
        servers.save_servers(self.data, [*servers.load_servers(self.data), servers.ServerEntry(name="New", host="new.example", version="1.21.1")])
        self.assertEqual([s.name for s in servers.load_servers(self.data)], ["Home", "Παρέα", "New"])
        profiles.set_memory(self.data, self.game, "1.21.1", "fabric", 2048)
        with patch.object(app, "settings_path", return_value=self.data / "settings.json"):
            app._write_setting("window", {"x": 1})
            self.assertEqual(app.load_saved_game_folder(), self.game)


class Fixtures(Upgrade):
    def write(self) -> None:
        add_games(self.game)
        add_launcher_files(self.data, self.game)
        add_accounts(self.data)
        write_json(self.data / "servers.json", {"format": 1, "servers": [HOME, FRIENDS]})
        optimized = self.game / "maestro-instances" / "1.21.1-optimized"
        write_json(optimized / "maestro-instance.json", {"variant": "optimized", "minecraft": "1.21.1", "origin": "install"})
        write_json(optimized / installer.PACK_MARKER, {"completed": "2026-11-01T10:00:00", "projects": 1})
        write_json(self.game / "maestro-instances" / "maestro-layout.json", {"layout": 2, "done": ["1.21.1"], "pending": []})

    def test_from_1_5(self) -> None:
        self.write()
        self.check()

    def test_from_1_5_with_the_login_file_before_it(self) -> None:
        """1.4 and older kept one account; 1.5 was the first to move it, if it ever ran."""
        self.write()
        (self.data / "maestro_accounts.json").unlink()
        write_json(self.data / "maestro_account.json", {"username": "Alpha", "uuid": "a" * 32, "refresh_token": TOKENS["a" * 32]})
        self.check(old_accounts=True)
        self.assertFalse((self.data / "maestro_account.json").exists(), "the readable copy does not stay in place")

    def test_from_1_6_and_1_7(self) -> None:
        self.write()
        folder = self.game / "maestro-instances" / ("instance-" + "c" * 32)
        write_json(folder / "maestro-profile.json", {
            "name": "My world", "version": "1.21.1", "loader": "fabric", "pinned": None})
        write_json(profiles._file(self.data, self.game), {
            '["1.21.1","fabric"]': {"memoryMb": 4096},
            json.dumps(["1.21.1", NAMED], separators=(",", ":")): {"lastPlayed": 1700000000, "seconds": 3600}})
        self.check(NAMED)

    def test_damaged_files_do_not_stop_the_start(self) -> None:
        """A power cut in the old launcher. Each file is on its own, and set aside instead of deleted."""
        self.write()
        (self.data / "settings.json").write_bytes(b"\0" * 40)
        (self.data / "servers.json").write_bytes(b'{"format": 1, "servers": [')
        (self.data / "maestro_accounts.json").write_bytes(b"")
        (self.game / "maestro-instances" / "maestro-layout.json").write_bytes(b"\0")
        (self.game / "maestro-instances" / "pack-cozy" / "maestro-pack.json").write_bytes(b"{")
        with patch.object(app, "settings_path", return_value=self.data / "settings.json"):
            self.assertIsNone(app.load_saved_game_folder())
        self.assertEqual(servers.load_servers(self.data), [])
        self.assertEqual(accounts.list_accounts(self.data), [])
        self.assertTrue(list(self.data.glob("servers.json.corrupt-*")))
        self.assertTrue(list(self.data.glob("maestro_accounts.json.corrupt-*")))
        migration.migrate_all(self.game, classify=lambda _jars, _known: None)
        self.assertTrue(app._classify_installed(self.game)["1.21.1"]["fabric"])


class OldLaunchers(Upgrade):
    """The old code writes, this code reads."""

    def write(self, tag: str) -> str:
        if subprocess.run(["git", "rev-parse", "-q", "--verify", f"{tag}^{{commit}}"], cwd=ROOT, capture_output=True).returncode:
            self.skipTest(f"{tag} is not in this checkout")
        code = Path(self.enterContext(tempfile.TemporaryDirectory()))
        packed = subprocess.run(["git", "archive", tag, "core"], cwd=ROOT, capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            archive.extractall(code, filter="data")
        (code / "write.py").write_text(OLD_CODE, encoding="utf-8")
        add_games(self.game)
        add_launcher_files(self.data, self.game)
        done = subprocess.run([sys.executable, "-B", "write.py", str(self.data), str(self.game)], cwd=code,
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        printed = done.stdout.split()
        self.assertEqual(printed[0], tag[1:])
        return printed[1] if len(printed) > 1 else ""

    def test_from_1_5_0(self) -> None:
        self.write("v1.5.0")
        self.check()

    def test_from_1_7(self) -> None:
        for tag in ("v1.7.0", "v1.7.1"):
            with self.subTest(tag):
                self.setUp()
                self.check(self.write(tag))


if __name__ == "__main__":
    unittest.main()
