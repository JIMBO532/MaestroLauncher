"""Hotel Wi-Fi, proxies and broken downloads: a clear reason, and never a bad file.

    python scripts/test_network.py

Everything runs against servers on 127.0.0.1. Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import _winapi
import io
import json
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import minecraft_launcher_lib as mll  # noqa: E402
import requests  # noqa: E402

from fake_modrinth import FakeModrinth, jar  # noqa: E402
from core import auth, installer, modmanager, mods, mrpack, net, preflight, repair, skins, update  # noqa: E402

PAGE = b"<!DOCTYPE html><title>Hotel Wi-Fi</title><form>Room number</form>"
JAR = io.BytesIO()
with zipfile.ZipFile(JAR, "w") as archive:
    archive.writestr("fabric.mod.json", "{}")
GOOD = JAR.getvalue()
SHA1 = hashlib.sha1(GOOD).hexdigest()


class Portal(unittest.TestCase):
    """Every address answers with the hotel's own page, until someone signs in."""

    def setUp(self) -> None:
        test = self
        test.signed_in = False
        test.requests = 0

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                test.requests += 1
                body = GOOD if test.signed_in else PAGE
                self.send_response(200)
                self.send_header("Content-Type", "application/java-archive" if test.signed_in else "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.do_GET()

            def log_message(self, *_args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def file(self, sha1: str = SHA1) -> mods.ModFile:
        return mods.ModFile("p", "mod", "p", "v", "1", "p", "p.jar", self.url + "/p.jar", len(GOOD), sha1, "release", "", (), ())

    def assertSaysSignIn(self, error: BaseException) -> None:
        self.assertIn("Open any web page in your browser", str(error))
        self.assertNotIn("Expecting value", str(error))

    def left(self) -> list[str]:
        return [path.name for path in self.folder.rglob("*") if path.is_file()]

    def test_modrinth(self) -> None:
        for call in (lambda: mods._api_get("/project/x", api_root=self.url),
                     lambda: mods._api_post("/version_files", {}, api_root=self.url)):
            with self.assertRaises(mods.ModUnavailable) as caught:
                call()
            self.assertSaysSignIn(caught.exception)
            self.assertSaysSignIn(modmanager._plain_modrinth_error(caught.exception))
            self.assertSaysSignIn(mrpack._wrap_modrinth(caught.exception, "it"))

    def test_a_mod_is_not_the_hotels_page(self) -> None:
        for sha1 in (SHA1, ""):
            with self.subTest(sha1=sha1), self.assertRaises(mods.ModUnavailable) as caught:
                mods.download_file(self.file(sha1), self.folder)
            self.assertSaysSignIn(caught.exception)
            self.assertEqual(self.left(), [])
        self.assertEqual(self.requests, 2, "and there is no point in asking again")
        self.signed_in = True
        self.assertEqual(mods.download_file(self.file(), self.folder).read_bytes(), GOOD)

    def test_updates_packs_and_repairs(self) -> None:
        target = self.folder / "mods" / "p.jar"
        target.parent.mkdir()
        target.write_bytes(b"what was there")
        for error, call in (
            (modmanager.ModManagerUnavailable, lambda: modmanager.download_verified(self.url, self.folder / "x.part", sha1=SHA1)),
            (repair.RepairError, lambda: repair._download_atomic(self.url, target, SHA1)),
        ):
            with self.assertRaises(error) as caught:
                call()
            self.assertSaysSignIn(caught.exception)
        self.assertEqual(self.left(), ["p.jar"])
        self.assertEqual(target.read_bytes(), b"what was there")

    def test_login_and_skins_keep_the_account(self) -> None:
        try:
            requests.get(self.url).json()
        except requests.RequestException as exc:
            error = auth._network_error(exc, "signing in")
        self.assertIsInstance(error, auth.AuthOffline)
        self.assertSaysSignIn(error)
        self.assertIn("has been kept", str(error))
        with patch.object(skins, "PROFILE_URL", self.url), self.assertRaises(skins.SkinError):
            skins.get_profile("fixture")

    def test_the_version_list(self) -> None:
        def ask() -> list:
            return requests.get(self.url).json()

        with patch.object(mll.utils, "get_version_list", ask), self.assertRaises(installer.InstallError) as caught:
            installer.list_releases()
        self.assertSaysSignIn(caught.exception)

    def test_the_launchers_own_update(self) -> None:
        with patch.object(update, "RELEASES_API_URL", self.url):
            self.assertIsNone(update.latest_release())
        with self.assertRaises(update.UpdateError):
            update.fetch_expected_sha256(self.url)

    def test_fabric_libraries(self) -> None:
        """They have no checksum, and the library behind us ignores a failed one."""
        profile = "fabric-loader-0.1-1.21.1"
        version = self.folder / "versions" / profile / f"{profile}.json"
        version.parent.mkdir(parents=True)
        version.write_text(json.dumps({"id": profile, "libraries": [
            {"name": "net.fabricmc:fabric-loader:0.1", "url": self.url}, {"name": "org.ow2.asm:asm:9", "url": self.url}]}))
        asm = self.folder / "libraries" / "org" / "ow2" / "asm" / "asm" / "9" / "asm-9.jar"
        libraries = json.loads(version.read_text())["libraries"]

        def fetch(*_args: object, **_kwargs: object) -> str:
            mll.install.install_libraries(profile, libraries, str(self.folder), {})
            return profile

        class Loader:
            is_minecraft_version_supported = staticmethod(lambda _version: True)
            install = staticmethod(fetch)

        with (patch.object(mll.mod_loader, "get_mod_loader", return_value=Loader),
              patch.object(mll.install, "install_minecraft_version", fetch),
              patch.object(installer, "find_java_executable", return_value="java.exe")):
            fetch()
            self.assertEqual(asm.read_bytes(), PAGE, "(the library saves the page as a jar)")
            self.assertTrue(any("damaged" in p or "Fabric loader" in p for p in preflight.integrity_problems(profile, self.folder)))
            with self.assertRaises(installer.InstallError) as caught:
                installer.install_fabric_loader("1.21.1", self.folder)
            self.assertIn("2 Fabric file(s)", str(caught.exception))
            self.assertFalse(asm.exists(), "so the next try fetches it")
            self.signed_in = True
            asm.write_bytes(GOOD[:20])  # Cut off by a crash, long ago.
            self.assertEqual(installer.install_fabric_loader("1.21.1", self.folder), profile)
            self.assertEqual(asm.read_bytes(), GOOD)


class HalfThere(unittest.TestCase):
    def test_a_file_without_a_checksum_that_broke_off(self) -> None:
        file = mods.ModFile("P", "mod", "lamp", "v", "1", "Lamp", "lamp.jar", "https://x", 100, "", "release", "", ("1.21.1",), ("fabric",))
        for headers in ({}, {"Content-Length": "100, 100"}):
            answer = SimpleNamespace(status_code=200, ok=True, headers=headers, iter_content=lambda _size: [b"PK half"])
            connection = Mock(get=Mock(side_effect=lambda *_a, **_k: contextlib.nullcontext(answer)))
            with (self.subTest(headers=headers), tempfile.TemporaryDirectory() as folder, patch.object(mods, "_get_session", return_value=connection),
                  patch.object(mods.time, "sleep")):
                with self.assertRaises(mods.ModError):
                    mods.download_file(file, folder)
                self.assertEqual([path for path in Path(folder).rglob("*") if path.is_file()], [])

    def test_a_full_drive_is_not_the_internets_fault(self) -> None:
        with patch.object(installer, "fetch_minecraft", side_effect=OSError(28, "No space left on device")), tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(repair.RepairError) as caught:
                repair._verify_vanilla("1.21.1", Path(folder), None, None)
        self.assertNotIn("internet", str(caught.exception))


class DroppedOnce(unittest.TestCase):
    def test_a_loader_install_is_tried_once_more(self) -> None:
        for drops, works in ((1, True), (2, False)):
            install = Mock(side_effect=[requests.exceptions.ConnectionError("reset")] * drops + ["quilt-loader-1-1.21.1"])
            loader = SimpleNamespace(is_minecraft_version_supported=lambda _version: True, install=install)
            with (tempfile.TemporaryDirectory() as folder, patch.object(mll.mod_loader, "get_mod_loader", return_value=loader),
                  patch.object(installer.loaders, "newest", return_value="1"), patch.object(installer, "RETRY_AFTER_S", 0),
                  patch.object(installer, "_drop_broken_libraries", return_value=[]),
                  patch.object(installer, "find_java_executable", return_value="java.exe"), self.assertLogs("maestro.installer", "WARNING")):
                if works:
                    self.assertEqual(installer.install_loader("quilt", "1.21.1", folder), "quilt-loader-1-1.21.1")
                else:
                    with self.assertRaises(installer.InstallError):
                        installer.install_loader("quilt", "1.21.1", folder)
            self.assertEqual(install.call_count, 2)


class DamagedOnTheWay(unittest.TestCase):
    def test_a_damaged_file_is_fetched_again(self) -> None:
        damaged = mll.exceptions.InvalidChecksum("https://example.org/some.jar", "nowhere.jar", "good", "bad")
        for times, works in ((2, True), (3, False)):
            for name, run, error in (
                ("install", lambda folder: installer.install_version("1.16.5", folder), installer.InstallError),
                ("repair", lambda folder: repair._verify_vanilla("1.16.5", Path(folder), None, None), repair.RepairError),
            ):
                install = Mock(side_effect=[damaged] * times + [None])
                with (self.subTest(name, times=times), tempfile.TemporaryDirectory() as folder,
                      patch.object(mll.install, "install_minecraft_version", install), patch.object(installer, "RETRY_AFTER_S", 0),
                      patch.object(preflight, "integrity_problems", return_value=[]),
                      self.assertLogs("maestro.installer", "WARNING") as log):
                    if works:
                        run(folder)
                    else:
                        with self.assertRaisesRegex(error, "arrived damaged"):
                            run(folder)
                    self.assertEqual(install.call_count, 3)
                    self.assertIn("https://example.org/some.jar", log.output[0])


class Refused(unittest.TestCase):
    """The library behind us goes on when a server says no, and never looks at a version file again."""

    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.version = self.folder / "versions" / "1.21.1" / "1.21.1.json"
        self.version.parent.mkdir(parents=True)
        windows = [{"action": "allow", "os": {"name": "windows"}}]
        library = {"path": "org/lwjgl/lwjgl/3/lwjgl-3-natives-windows.jar", "sha1": SHA1, "url": "https://x/lwjgl.jar"}
        self.good = json.dumps({"id": "1.21.1", "libraries": [
            {"name": "org.lwjgl:lwjgl:3:natives-windows", "rules": windows, "downloads": {"artifact": library}},
            {"name": "org.lwjgl:lwjgl:3:natives-macos", "rules": [{"action": "allow", "os": {"name": "osx"}}],
             "downloads": {"artifact": {**library, "path": "org/lwjgl/mac.jar"}}}],
            "downloads": {"client": {"url": "https://x/client.jar", "sha1": SHA1, "size": len(GOOD)}}})
        self.refuse = {"client.jar", "lwjgl.jar"}

        def get(_session: object, url: str, **_kwargs: object) -> SimpleNamespace:
            name = url.rsplit("/", 1)[-1]
            if name == "version_manifest_v2.json":
                return SimpleNamespace(json=lambda: {"versions": [{"id": "1.21.1", "url": "https://x/1.21.1.json",
                                                                   "sha1": hashlib.sha1(self.good.encode()).hexdigest()}]})
            body = self.good.encode() if name.endswith(".json") else GOOD
            ok = name not in self.refuse and (name.endswith(".json") or name in ("client.jar", "lwjgl.jar"))
            return SimpleNamespace(status_code=200 if ok else 503, raw=io.BytesIO(body))

        self.enterContext(patch.object(requests.Session, "get", get))
        self.enterContext(patch.object(requests, "get", lambda url, **kwargs: get(None, url, **kwargs)))

    def test_a_refused_file_is_not_an_installed_game(self) -> None:
        self.version.write_text(self.good)
        for missing in ({"client.jar"}, {"lwjgl.jar"}):
            self.refuse = missing
            with self.subTest(missing), self.assertRaisesRegex(installer.InstallError, "did not download completely"):
                installer.install_version("1.21.1", self.folder)
            with self.subTest(missing), self.assertRaisesRegex(repair.RepairError, "could not be downloaded"):
                repair.repair_instance(self.folder, "1.21.1", "vanilla", self.folder / "instance")
            for path in self.folder.rglob("*.jar"):
                path.unlink()
        self.refuse = set()
        installer.install_version("1.21.1", self.folder)
        self.assertTrue(repair.repair_instance(self.folder, "1.21.1", "vanilla", self.folder / "instance").ready)

    def test_a_damaged_version_file_is_fetched_again(self) -> None:
        self.refuse = set()
        for run in (lambda: installer.install_version("1.21.1", self.folder),
                    lambda: repair.repair_instance(self.folder, "1.21.1", "vanilla", self.folder / "instance")):
            self.version.write_text(self.good[:50])
            run()
            self.assertEqual(self.version.read_text(), self.good)


class RepairedMods(unittest.TestCase):
    def test_a_mod_in_use_is_not_a_damaged_one(self) -> None:
        """Its own build was replaced by whatever Modrinth has under that file name."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mods" / "mine.jar"
            path.parent.mkdir()
            path.write_bytes(GOOD)
            handle = _winapi.CreateFile(str(path), 0x80000000, 0, 0, 3, 128, 0)  # nobody else may read it
            try:
                self.assertFalse(repair.jar_is_damaged(path))
                with patch.object(repair, "_lookup_by_name", side_effect=AssertionError("asked for a replacement")):
                    result = repair.repair_mods(folder, "1.21.1")
            finally:
                _winapi.CloseHandle(handle)
            self.assertEqual((result.repaired, result.unrepairable), ([], []))
            self.assertIn("mine.jar could not be read", result.notes[0])

    def test_an_update_under_the_same_name_is_not_taken_back(self) -> None:
        with tempfile.TemporaryDirectory() as folder, FakeModrinth() as service:
            root = Path(folder)
            service.add("lamp", "LAMP", jar("lamp", "1.0.0"), filename="lamp.jar")
            mods.download_file(mods.resolve_version("LAMP", "1.21.1"), root)
            repair.repair_mods(root, "1.21.1")
            newest = jar("lamp", "2.0.0")
            service.add("lamp", "LAMP", newest, version="2.0.0", filename="lamp.jar")
            self.assertEqual(len(modmanager.update_all(root, "1.21.1").updated), 1)
            (root / "mods" / "lamp.jar").write_bytes(b"cut off")
            repair.repair_mods(root, "1.21.1")
            self.assertEqual((root / "mods" / "lamp.jar").read_bytes(), newest)


class Reasons(unittest.TestCase):
    def test_each_cause_has_its_own_advice(self) -> None:
        exceptions = requests.exceptions
        for error, words in (
            (exceptions.ProxyError("x"), "Settings > Network & internet > Proxy"),
            (exceptions.SSLError("certificate is not yet valid"), "date or time"),
            (exceptions.SSLError("certificate has expired"), "date or time"),
            (exceptions.SSLError("self-signed certificate"), "browser"),
            (exceptions.ConnectionError("x"), "Check your internet connection"),
            (exceptions.ReadTimeout("x"), "Check your internet connection"),
            (None, "Check your internet connection"),
        ):
            with self.subTest(repr(error)):
                self.assertIn(words, net.explain(error))
                self.assertIn("internet connection", net.explain(error))
        try:
            try:
                raise exceptions.ProxyError("x")
            except exceptions.ProxyError as cause:
                raise mods.ModUnavailable("outer") from cause
        except mods.ModUnavailable as outer:
            self.assertIn("Proxy", net.explain(outer))

    def test_a_proxy_that_is_off_is_named(self) -> None:
        proxy = {"http": "http://127.0.0.1:9", "https": "http://127.0.0.1:9"}
        with patch.dict("os.environ", {"HTTPS_PROXY": proxy["https"], "HTTP_PROXY": proxy["http"], "NO_PROXY": ""}):
            with patch.object(mods, "_session", None), self.assertRaises(mods.ModUnavailable) as caught:
                mods._api_get("/x", api_root="http://modrinth.invalid")
        self.assertIn("proxy", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
