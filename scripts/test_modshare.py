"""Sharing a list of mods: the text itself, what goes into it, and what comes out of a hostile one.

Run with python -B scripts/test_modshare.py. Modrinth is a stand-in on this PC.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import modmanager, modshare, mrpack  # noqa: E402
from core.modshare import ModList, ShareError  # noqa: E402
from fake_modrinth import FakeModrinth, jar  # noqa: E402

LIST = ModList("1.21.1", "fabric", "0.16.9", ("AbCd1234", "00000000", "zZzZzZzZ"))


def signed(body: str) -> str:
    return f"{body}:{zlib.crc32(body.encode()):08x}"


class Text(unittest.TestCase):
    def test_round_trip(self) -> None:
        code = modshare.write(LIST)
        self.assertEqual(code, "MAESTRO-MODS:1.21.1:fabric-0.16.9:AbCd123400000000zZzZzZzZ:" + code[-8:])
        self.assertEqual(modshare.read(code), LIST)
        self.assertEqual(modshare.read(f"  {code[:30]}\n{code[30:50]} \r\n{code[50:]}\n"), LIST, "as a chat breaks it")
        big = ModList("1.21.1", "fabric", "0.16.9", tuple(f"{n:08d}" for n in range(350)))
        self.assertEqual(modshare.read(modshare.write(big)), big)
        self.assertLess(len(modshare.write(big)), 3000)

    def test_damaged_and_hostile(self) -> None:
        code = modshare.write(LIST)
        for bad in (None, 5, "", "MAESTRO-MODS:", code[:-1], code[1:], code.replace("AbCd", "AbCe"), code + "x", code.replace("1.21.1", "1.21.2"),
                    signed("MAESTRO-MODS:../../x:fabric-0.16.9:AbCd1234"), signed("MAESTRO-MODS:1.21.1:fabric-../x:AbCd1234"),
                    signed("MAESTRO-MODS:1.21.1:fabric-1:AbCd123"), signed("MAESTRO-MODS:1.21.1:fabric-1:AbCd12/4"),
                    signed("MAESTRO-MODS:1.21.1:fabric-1:" + "AbCd1234" * 351), "x" * 100000):
            with self.assertRaises(ShareError, msg=str(bad)[:60]):
                modshare.read(bad)
        with self.assertRaisesRegex(ShareError, "Update the launcher"):
            modshare.read(signed("MAESTRO-MODS:1.21.1:tomorrow-1:AbCd1234"))
        for bad in (ModList("1.21.1", "fabric", "0.16.9", ()), ModList("1.21.1", "vanilla", "1", LIST.versions), ModList("a b", "fabric", "1", LIST.versions)):
            with self.assertRaises(ShareError):
                modshare.write(bad)


class Shared(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-share-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        modmanager._identified.clear()
        self.addCleanup(modmanager._identified.clear)
        self.service = self.enterContext(FakeModrinth())
        self.enterContext(patch.object(mrpack, "ALLOWED_DOWNLOAD_HOSTS", {"127.0.0.1"}))
        self.instance = self.root / "instance"
        (self.instance / "mods").mkdir(parents=True)
        self.lamp = self.publish("lamp", "LAMPLAMP")
        self.rope = self.publish("rope", "ROPEROPE")

    def publish(self, slug: str, version_id: str, install: bool = True, **more) -> dict:
        data = jar(slug)
        entry = self.service.add(slug, slug.upper(), data, **more)
        entry["id"] = version_id
        if install:
            (self.instance / "mods" / f"{slug}.jar").write_bytes(data)
        return entry

    def test_what_is_shared(self) -> None:
        (self.instance / "mods" / "secret-project.jar").write_bytes(jar("secret-project"))
        self.publish("off", "OFFOFFOF")
        (self.instance / "mods" / "off.jar").rename(self.instance / "mods" / "off.jar.disabled")
        mods, left_out = modshare.collect(self.instance, "1.21.1", "fabric", "0.16.9")
        self.assertEqual(set(mods.versions), {"LAMPLAMP", "ROPEROPE"})
        self.assertEqual(len(left_out), 1)
        self.assertNotIn("secret", modshare.write(mods).lower())

    def test_nothing_to_share(self) -> None:
        for loader, version in (("vanilla", "1"), ("fabric", "")):
            with self.assertRaisesRegex(ShareError, "Only a version with mods"):
                modshare.collect(self.instance, "1.21.1", loader, version)
        for path in (self.instance / "mods").iterdir():
            path.unlink()
        with self.assertRaisesRegex(ShareError, "nothing to share"):
            modshare.collect(self.instance, "1.21.1", "fabric", "0.16.9")
        self.publish("lamp", "LAMPLAMP")
        modmanager._identified.clear()
        with patch.object(modmanager, "_api_post", side_effect=modmanager.ModUnavailable("no")), self.assertRaisesRegex(ShareError, "reach Modrinth"):
            modshare.collect(self.instance, "1.21.1", "fabric", "0.16.9")

    def test_back_to_a_pack(self) -> None:
        mods = ModList("1.21.1", "fabric", "0.16.9", ("LAMPLAMP", "GONEGONE", "ROPEROPE"))
        path, names, gone = modshare.build_pack(mods, "Bob's mods", self.root / "lists")
        self.assertEqual((names, gone), (["Lamp", "Rope"], 1))
        index = mrpack.read_pack(path)
        self.assertEqual((index.name, index.minecraft_version, index.loader_version), ("Bob's mods", "1.21.1", "0.16.9"))
        self.assertEqual({file.path: file.sha512 for file in index.files},
                         {f"mods/{e['files'][0]['filename']}": e["files"][0]["hashes"]["sha512"] for e in (self.lamp, self.rope)})

    def test_a_second_list_leaves_the_first_ones_file(self) -> None:
        """Someone looks at another code while the first one is still being installed."""
        first, second = (modshare.build_pack(ModList("1.21.1", "fabric", "0.16.9", (version,)), "x", self.root / "lists")[0]
                         for version in ("LAMPLAMP", "ROPEROPE"))
        self.assertEqual([[file.path for file in mrpack.read_pack(path).files] for path in (first, second)], [["mods/lamp-1.0.0.jar"], ["mods/rope-1.0.0.jar"]])

    def test_only_mods_from_allowed_places(self) -> None:
        for change in ({"filename": "../../evil.jar"}, {"filename": "..\\evil.jar"}, {"filename": "evil.exe"}, {"filename": None}, {"filename": "x.jar", "hashes": {}},
                       {"filename": "con.jar"}):
            entry = self.publish("odd", "ODDODDOD", install=False)
            entry["files"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ShareError):
                modshare.build_pack(ModList("1.21.1", "fabric", "0.16.9", ("ODDODDOD",)), "x", self.root / "lists")
            self.service.versions.remove(entry)
        self.publish("texture", "TEXTTEXT", install=False, loaders=("minecraft",))
        with self.assertRaises(ShareError):
            modshare.build_pack(ModList("1.21.1", "fabric", "0.16.9", ("TEXTTEXT",)), "x", self.root / "lists")
        self.lamp["files"][0]["url"] = "https://evil.example/lamp.jar"
        path, _names, _gone = modshare.build_pack(ModList("1.21.1", "fabric", "0.16.9", ("LAMPLAMP",)), "x", self.root / "lists")
        self.assertEqual(mrpack._allowed_urls(mrpack.read_pack(path).files[0]), [], "the installer refuses it")

    def test_modrinth_down(self) -> None:
        with patch.object(modshare, "_api_get", side_effect=modshare.ModUnavailable("Could not reach Modrinth.")), self.assertRaisesRegex(ShareError, "reach Modrinth"):
            modshare.build_pack(LIST, "x", self.root / "lists")


class Launcher(Shared):
    """The page's side: from a Fabric version to a code, and from a code to the preview of a modpack."""

    def setUp(self) -> None:
        super().setUp()
        from gui_web import app
        self.app = app
        self.api = app.Api()
        self.api._directory = self.root
        self.api._push = Mock()
        self.api._spawn = lambda name, fn, *args: fn(*args) or {"ok": True}
        self.api._instance_source = lambda *_args, **_kw: Mock(folder=self.instance, version="1.21.1", loader="fabric", pinned="0.16.9")

    def test_there_and_back(self) -> None:
        (self.instance / "mods" / "mine.jar").write_bytes(jar("mine"))
        copied: list[str] = []
        with patch.object(self.app, "copy_text_to_clipboard", side_effect=lambda text: copied.append(text) or True):
            listed = self.api.mods_copy_list("1.21.1", "fabric")
        self.assertTrue(listed["ok"], listed)
        self.assertIn("2 mods. Not on Modrinth, so left out: Mine", listed["message"])
        self.api.packs_lookup(copied[0], "Γιώργος\u202e")
        channel, event, shown = self.api._push.call_args.args
        self.assertEqual((channel, event, shown["title"], shown["kind"]), ("packImport", "onPreview", "Γιώργος's mods", "file"))
        self.assertIn("2 mods: ", shown["description"])
        self.assertTrue(Path(shown["path"]).is_file())
        self.api.packs_lookup("MAESTRO-MODS:broken")
        self.assertIn("incomplete", self.api._push.call_args.args[2]["message"])

    def test_sent_to_a_friend(self) -> None:
        sent: list[tuple] = []
        self.api._friends.send_mods = lambda *args: sent.append(args) or {}
        self.assertTrue(self.api.friends_send_mods("me", "b" * 64, "1.21.1", "fabric")["ok"])
        self.assertEqual(sent[0][:2], ("me", "b" * 64))
        self.assertEqual(set(modshare.read(sent[0][2]).versions), {"LAMPLAMP", "ROPEROPE"})
        self.assertFalse(self.api.friends_take_mods("me", "b" * 64)["ok"], "not signed in")
        self.api._friends.take_mods = lambda *_args: "code"
        self.assertEqual(self.api.friends_take_mods("me", "b" * 64)["code"], "code")


if __name__ == "__main__":
    unittest.main(verbosity=2)
