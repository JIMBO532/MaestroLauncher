"""The saved skins (core/skinlibrary.py): add, list, rename, model, delete, match, and everything that can be damaged.

Run with python -B scripts/test_skinlibrary.py. No network, no window, and the Recycle Bin is a stand-in.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import run_tests  # noqa: E402
from core import disk, skinlibrary, skins  # noqa: E402
from core.skinlibrary import SkinLibraryError  # noqa: E402
from core.skins import InvalidSkin  # noqa: E402


def png(colour: int = 0, width: int = 64, height: int = 64, pad: int = 0) -> bytes:
    """A real RGBA picture; another ``colour`` is another skin."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = (b"\0" + bytes([colour, 100, 50, 255]) * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + (chunk(b"tEXt", b"x" * pad) if pad else b"") + chunk(b"IEND", b""))


class Library(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-wardrobe-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "skins_library"
        self.manifest = self.folder / "library.json"
        self.binned: list[Path] = []
        self.recycle = self.enterContext(patch.object(disk, "recycle", side_effect=self.bin_it))
        self.now = 1_700_000_000.0
        self.enterContext(patch.object(skinlibrary.time, "time", side_effect=self.tick))

    def tick(self) -> float:
        self.now += 10
        return self.now

    def bin_it(self, path: Path, **_options: object) -> bool:
        self.binned.append(path)
        path.unlink()
        return True

    def add(self, colour: int = 0, name: str = "Knight", variant: str = "classic") -> skinlibrary.SavedSkin:
        return skinlibrary.add_skin(self.folder, png(colour), name, variant)

    def names(self) -> list[str]:
        return [skin.name for skin in skinlibrary.list_skins(self.folder)]

    def link(self, link: Path, target: Path) -> None:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, stdout=subprocess.DEVNULL)

    def links(self, link: Path, file: Path):
        """``link`` as each kind of link to ``file`` or its folder. A symbolic link needs a right that not every PC gives."""
        folder = self.root / "linked"
        folder.mkdir()
        (folder / "inside.txt").write_text("keep")
        self.link(link, folder)
        yield "junction"
        self.assertTrue((folder / "inside.txt").exists(), "only the link may go")
        if os.path.lexists(link):
            link.unlink()
        try:
            link.symlink_to(file)
        except OSError:
            return
        yield "symbolic link"


class Everyday(Library):
    def test_nothing_saved_yet(self) -> None:
        self.assertEqual(skinlibrary.list_skins(self.folder), [])
        self.assertFalse(self.folder.exists(), "looking must not create anything")

    def test_add_keeps_the_picture_and_what_is_known_about_it(self) -> None:
        saved = self.add(1, "Knight", "slim")
        self.assertEqual((saved.name, saved.variant, saved.sha256), ("Knight", "slim", hashlib.sha256(png(1)).hexdigest()))
        self.assertGreater(saved.created_at, 0)
        self.assertEqual(saved.last_used_at, 0)
        self.assertEqual(skinlibrary.list_skins(str(self.folder)), [saved])
        self.assertEqual(skinlibrary.skin_png(self.folder, saved.id), png(1))
        self.assertEqual((self.folder / f"{saved.id}.png").read_bytes(), png(1))
        entry = json.loads(self.manifest.read_text("utf-8"))["skins"][0]
        self.assertLessEqual({"id", "name", "variant", "sha256", "created_at", "last_used_at"}, set(entry))

    def test_old_64x32_skins_are_fine(self) -> None:
        skinlibrary.add_skin(self.folder, png(1, 64, 32), "Old")
        self.assertEqual(self.names(), ["Old"])

    def test_the_same_picture_is_saved_once(self) -> None:
        first = self.add(1, "Knight", "slim")
        again = self.add(1, "Other name", "classic")
        self.assertEqual(again, first, "the name and model it already has stay")
        self.assertEqual(self.names(), ["Knight"])
        self.assertEqual(len(list(self.folder.glob("*.png"))), 1)

    def test_recently_used_or_added_first(self) -> None:
        first, _second = self.add(1, "First"), self.add(2, "Second")
        self.assertEqual(self.names(), ["Second", "First"])
        skinlibrary.mark_used(self.folder, first.id)
        self.assertEqual(self.names(), ["First", "Second"])
        self.add(3, "Third")
        self.assertEqual(self.names(), ["Third", "First", "Second"])

    def test_rename(self) -> None:
        saved = self.add()
        self.assertEqual(skinlibrary.rename_skin(self.folder, saved.id, "  Ο \n Ιππότης\t ").name, "Ο Ιππότης")
        self.assertEqual(self.names(), ["Ο Ιππότης"])
        skinlibrary.rename_skin(self.folder, saved.id, "x" * 500)
        self.assertEqual(self.names(), ["x" * skinlibrary.NAME_LENGTH])
        for empty in ("", "   ", "\n\t", "\u200b\u202e", None, 5):
            with self.subTest(empty), self.assertRaises(SkinLibraryError):
                skinlibrary.rename_skin(self.folder, saved.id, empty)  # type: ignore[arg-type]
        self.assertEqual(self.names(), ["x" * skinlibrary.NAME_LENGTH])

    def test_model(self) -> None:
        saved = self.add()
        self.assertEqual(skinlibrary.set_variant(self.folder, saved.id, "slim").variant, "slim")
        self.assertEqual(skinlibrary.list_skins(self.folder)[0].variant, "slim")
        for wrong in ("wide", "SLIM", "", None):
            with self.subTest(wrong), self.assertRaises(SkinLibraryError):
                skinlibrary.set_variant(self.folder, saved.id, wrong)  # type: ignore[arg-type]
            with self.subTest(wrong), self.assertRaises(SkinLibraryError):
                skinlibrary.add_skin(self.folder, png(9), "Wrong", wrong)  # type: ignore[arg-type]
        self.assertEqual(len(self.names()), 1)

    def test_delete_goes_to_the_recycle_bin(self) -> None:
        keep, drop = self.add(1, "Keep"), self.add(2, "Drop")
        skinlibrary.delete_skin(self.folder, drop.id)
        self.assertEqual(self.binned, [self.folder / f"{drop.id}.png"])
        self.assertTrue(self.recycle.call_args.kwargs.get("ask_before_erasing"))
        self.assertEqual(self.names(), ["Keep"])
        self.assertEqual([entry["id"] for entry in json.loads(self.manifest.read_text("utf-8"))["skins"]], [keep.id])

    def test_a_refused_delete_changes_nothing(self) -> None:
        saved = self.add()
        self.recycle.side_effect = lambda *_a, **_k: False
        with self.assertRaises(SkinLibraryError):
            skinlibrary.delete_skin(self.folder, saved.id)
        self.assertEqual(self.names(), ["Knight"])

    def test_restored_from_the_recycle_bin(self) -> None:
        saved = self.add(4)
        skinlibrary.delete_skin(self.folder, saved.id)
        (self.folder / f"{saved.id}.png").write_bytes(png(4))
        self.assertEqual([skin.sha256 for skin in skinlibrary.list_skins(self.folder)], [saved.sha256])
        self.assertEqual(skinlibrary.rename_skin(self.folder, saved.id, "Back").name, "Back")
        self.assertEqual(self.names(), ["Back"])

    def test_names_from_files(self) -> None:
        for file, name in (("my_cool-skin.png", "my cool-skin"), ("Ιππότης.PNG", "Ιππότης"), ("a.b.png", "a.b"), ("noend", "noend"),
                           (r"C:\Users\me\knight.png", "knight"), ("../../up.png", "up"), (".png", "Skin"), ("", "Skin"), ("___.png", "Skin"),
                           ("\u202egnp.png", "gnp"), ("y" * 300 + ".png", "y" * skinlibrary.NAME_LENGTH)):
            with self.subTest(file):
                self.assertEqual(skinlibrary.name_from_file(file), name)


class Matching(Library):
    def test_the_skin_an_account_wears(self) -> None:
        self.add(1, "Classic one")
        slim = self.add(2, "Slim one", "slim")
        sha = hashlib.sha256(png(2)).hexdigest()
        saved = skinlibrary.list_skins(self.folder)
        self.assertEqual(skinlibrary.find_worn(saved, sha, "slim"), slim)
        self.assertEqual(skinlibrary.find_worn(saved, sha, "SLIM"), slim, "as Minecraft writes it")
        self.assertIsNone(skinlibrary.find_worn(saved, sha, "classic"), "the other model is another look")
        self.assertEqual(skinlibrary.find_worn(saved, sha, None), slim, "offline the model is not known")
        self.assertIsNone(skinlibrary.find_worn(saved, hashlib.sha256(png(7)).hexdigest(), None))
        self.assertIsNone(skinlibrary.find_worn(saved, "", None))

    def test_minecraft_sends_back_its_own_copy(self) -> None:
        """The uploaded file and the one Minecraft serves are the same picture with other bytes."""
        saved = self.add(1)
        skinlibrary.mark_used(self.folder, saved.id, png(1, pad=30))
        copy = hashlib.sha256(png(1, pad=30)).hexdigest()
        self.assertEqual(skinlibrary.find_worn(skinlibrary.list_skins(self.folder), copy, "classic").id, saved.id)
        self.assertEqual(skinlibrary.add_skin(self.folder, png(1, pad=30), "Again").id, saved.id, "so it is not saved twice")
        self.assertEqual(self.names(), ["Knight"])

    def test_the_one_used_last_wins(self) -> None:
        copy = skinlibrary.add_skin(self.folder, png(1, pad=30), "Saved from Minecraft")
        file = self.add(1, "From a file")
        skinlibrary.mark_used(self.folder, file.id, png(1, pad=30))
        self.assertEqual(skinlibrary.find_worn(skinlibrary.list_skins(self.folder), copy.sha256, "classic").id, file.id)


class Damage(Library):
    def test_pictures_that_are_no_skins(self) -> None:
        damaged = bytearray(png())
        damaged[12:16] = b"IDAT"
        for label, data in (("size", png(1, 128, 128)), ("too big", png(1, pad=300 * 1024)), ("gif", b"GIF89a" + b"\0" * 99),
                            ("cut off", png()[:20]), ("header", bytes(damaged)), ("empty", b"")):
            with self.subTest(label), self.assertRaises(InvalidSkin):
                skinlibrary.add_skin(self.folder, data, "No")
        self.assertFalse(self.folder.exists() and any(self.folder.iterdir()))

    def test_errors_are_one_family(self) -> None:
        self.assertTrue(issubclass(SkinLibraryError, skins.SkinError))

    def test_a_broken_list_is_built_again_from_the_pictures(self) -> None:
        saved = self.add(1)
        whole = self.manifest.read_bytes()
        for content in (whole[:40], b"", b"\0" * 200, b"[]", b"null", b'{"skins": 5}', b"\xff\xfe{", b"[" * 100_000):
            with self.subTest(content[:12]):
                self.manifest.write_bytes(content)
                self.assertEqual([(skin.id, skin.name) for skin in skinlibrary.list_skins(self.folder)], [(saved.id, "Skin")])
                self.assertEqual(self.manifest.read_bytes(), content, "looking changes nothing")
        skinlibrary.rename_skin(self.folder, saved.id, "Named again")
        self.assertEqual(self.names(), ["Named again"])
        self.assertEqual((self.folder / "library.damaged.json").read_bytes(), b"[" * 100_000, "the broken one is kept")

    def test_a_list_that_cannot_be_read_now_is_not_replaced(self) -> None:
        saved = self.add(1)
        before = self.manifest.read_bytes()
        with patch.object(skinlibrary, "_read_bytes", side_effect=PermissionError(13, "in use")):
            for act in (lambda: skinlibrary.list_skins(self.folder), lambda: self.add(2),
                        lambda: skinlibrary.rename_skin(self.folder, saved.id, "x")):
                self.assertRaises(SkinLibraryError, act)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_entries_that_make_no_sense_are_left_out(self) -> None:
        saved = self.add(1)
        good = json.loads(self.manifest.read_text("utf-8"))["skins"][0]
        outside = self.root / "outside.png"
        outside.write_bytes(png(9))
        bad = [None, 5, "x", {}, {**good, "id": "../outside"}, {**good, "id": str(outside)[:-4]}, {**good, "id": 7}, {**good, "id": good["id"].upper() + "\n"},
               {**good, "id": "0" * 32, "sha256": "zz"}, {**good, "name": "Twice"}]
        self.manifest.write_text(json.dumps({"skins": [good, *bad]}), encoding="utf-8")
        self.assertEqual(skinlibrary.list_skins(self.folder), [saved])
        odd = {**good, "name": ["<b>"], "variant": "wide", "created_at": "soon", "last_used_at": float("inf"), "worn_sha256": 3}
        self.manifest.write_text(json.dumps({"skins": [odd]}), encoding="utf-8")
        shown = skinlibrary.list_skins(self.folder)[0]
        self.assertEqual((shown.name, shown.variant, shown.created_at, shown.last_used_at), ("Skin", "classic", 0, 0))

    def test_missing_and_damaged_pictures(self) -> None:
        gone, broken, _fine = self.add(1, "Gone"), self.add(2, "Broken"), self.add(3, "Fine")
        (self.folder / f"{gone.id}.png").unlink()
        (self.folder / f"{broken.id}.png").write_bytes(png(2)[:-30])
        self.assertEqual(self.names(), ["Fine"])
        for skin in (gone, broken):
            with self.assertRaises(SkinLibraryError):
                skinlibrary.skin_png(self.folder, skin.id)
        self.assertEqual(self.add(1, "New name").id, gone.id, "adding it again repairs it")
        self.assertEqual(self.add(2).id, broken.id)
        self.assertEqual(sorted(self.names()), ["Broken", "Fine", "Gone"])
        (self.folder / f"{gone.id}.png").unlink()
        skinlibrary.delete_skin(self.folder, gone.id)
        self.assertEqual(sorted(self.names()), ["Broken", "Fine"])

    def test_other_files_in_the_folder_are_left_alone(self) -> None:
        self.add(1)
        (self.folder / "holiday.png").write_bytes(png(8))
        (self.folder / ("f" * 32 + ".png")).write_bytes(b"not a picture")
        (self.folder / ("e" * 32 + ".png")).mkdir()
        self.assertEqual(self.names(), ["Knight"])

    def test_a_full_drive_leaves_the_library_as_it_was(self) -> None:
        self.add(1)
        real = skinlibrary.atomic_write_bytes

        def full(path: Path, data: bytes) -> None:
            if path.name == "library.json":
                raise OSError(28, "No space left on device")
            real(path, data)

        with patch.object(skinlibrary, "atomic_write_bytes", side_effect=full), self.assertRaisesRegex(SkinLibraryError, "full"):
            self.add(2)
        self.assertEqual(self.names(), ["Knight"])
        self.assertEqual(len(list(self.folder.glob("*.png"))), 1)


class Safety(Library):
    def test_names_never_become_paths(self) -> None:
        names = ["../../evil", r"..\..\evil", "CON", "NUL.png", "a:b", "C:\\Windows\\x", "Ιππότης", "<img src=x>", "a" * 400]
        for number, name in enumerate(names):
            self.add(number, name)
        self.assertEqual(len(self.names()), len(names))
        self.assertIn("<img src=x>", self.names())
        for path in self.root.rglob("*.*"):
            self.assertRegex(path.name, r"\A(?:[0-9a-f]{32}\.png|library\.json)\Z")
            self.assertEqual(path.parent, self.folder)

    def test_only_ids_from_the_library(self) -> None:
        self.add(1)
        outside = self.root / "outside.png"
        outside.write_bytes(png(9))
        for wrong in ("../outside", str(outside), "", "library", "0" * 32, None, 5, ["x"]):
            for act in (skinlibrary.skin_png, skinlibrary.delete_skin, skinlibrary.mark_used,
                        lambda folder, skin: skinlibrary.rename_skin(folder, skin, "x"),
                        lambda folder, skin: skinlibrary.set_variant(folder, skin, "slim")):
                with self.subTest(wrong), self.assertRaises(SkinLibraryError):
                    act(self.folder, wrong)
        self.assertTrue(outside.exists())
        self.assertEqual(self.binned, [])

    def test_a_linked_picture_is_not_followed(self) -> None:
        outside = self.root / "outside.png"
        outside.write_bytes(png(1))
        saved = self.add(1)
        path, listed = self.folder / f"{saved.id}.png", self.manifest.read_bytes()
        path.unlink()
        for kind in self.links(path, outside):
            with self.subTest(kind):
                self.manifest.write_bytes(listed)
                self.assertEqual(self.names(), [])
                skinlibrary.delete_skin(self.folder, saved.id)
                self.assertTrue(outside.exists(), "only the link goes")
                self.assertFalse(os.path.lexists(path))
                self.assertEqual(self.binned, [])

    def test_a_linked_list_is_not_followed(self) -> None:
        saved = self.add(1)
        outside = self.root / "outside.json"
        self.manifest.replace(outside)
        before = outside.read_bytes()
        for kind in self.links(self.manifest, outside):
            with self.subTest(kind):
                self.assertEqual(self.names(), ["Skin"])
                skinlibrary.rename_skin(self.folder, saved.id, "Mine")
                self.assertEqual(outside.read_bytes(), before)
                self.assertEqual(self.names(), ["Mine"])
                self.manifest.unlink()
                (self.folder / "library.damaged.json").unlink()

    def test_a_folder_link_that_leads_nowhere(self) -> None:
        target = self.root / "elsewhere"
        target.mkdir()
        self.link(self.folder, target)
        self.add(1)
        self.assertEqual(self.names(), ["Knight"], "someone may keep the folder on another drive")
        for file in target.iterdir():
            file.unlink()
        target.rmdir()
        self.assertEqual(skinlibrary.list_skins(self.folder), [])
        with self.assertRaises(SkinLibraryError):
            self.add(2)

    def test_many_at_once_are_all_kept(self) -> None:
        threads = [threading.Thread(target=self.add, args=(number, f"n{number}")) for number in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(self.names()), sorted(f"n{number}" for number in range(20)))

    def test_core_stays_without_a_window(self) -> None:
        self.assertEqual(run_tests.gui_imports(), [])
        tree = ast.parse((ROOT / "core" / "skinlibrary.py").read_text("utf-8"))
        self.assertNotIn("PIL", {(node.module or "").split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
                         | {name.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names})
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                self.assertTrue(node.returns and all(arg.annotation for arg in node.args.args), node.name)


if __name__ == "__main__":
    unittest.main()
