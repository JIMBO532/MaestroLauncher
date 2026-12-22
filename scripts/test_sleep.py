"""What happens when the PC sleeps, or a connection dies without saying so.

    python scripts/test_sleep.py

Everything runs against servers on 127.0.0.1. Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import hashlib
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import minecraft_launcher_lib as mll  # noqa: E402
import requests  # noqa: E402
from urllib3.connection import HTTPConnection  # noqa: E402

from core import auth, installer, modmanager, mods, net, profiles  # noqa: E402
import gui_web.app as app  # noqa: E402

BODY = b"x" * 5000


class Server:
    """Answers one request per connection with whatever ``answers`` says next."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.connections = 0
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/file.jar"
        self.open: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self.socket.accept()
            except OSError:
                return
            self.connections += 1
            self.open.append(client)
            threading.Thread(target=self._answer, args=(client,), daemon=True).start()

    def _answer(self, client: socket.socket) -> None:
        try:
            while client.recv(65536):
                answer = self.answers.pop(0) if self.answers else "good"
                head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(BODY)}\r\n\r\n".encode()
                if answer == "silent":
                    continue  # The connection stays open and nothing ever comes.
                if answer == "half":
                    client.sendall(head + BODY[:100])
                    continue
                if answer == "drop":
                    client.sendall(head + BODY[:100])
                    client.close()
                    return
                client.sendall(head + BODY)
        except OSError:
            pass

    def __enter__(self) -> "Server":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.socket.close()
        for client in self.open:
            client.close()


class DeadConnections(unittest.TestCase):
    def setUp(self) -> None:
        self.server = self.enterContext(Server())
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(net.limit_stalls)

    def quick(self) -> None:
        net.limit_stalls(0.5)

    def test_every_connection_has_a_limit_from_the_start(self) -> None:
        limits = [entry for entry in HTTPConnection.default_socket_options if entry[1] == socket.SO_RCVTIMEO]
        self.assertEqual(limits, [(socket.SOL_SOCKET, socket.SO_RCVTIMEO, net.STALL_SECONDS * 1000)])

    def test_the_library_no_longer_waits_for_ever(self) -> None:
        self.quick()
        for answer in ("silent", "half"):
            with self.subTest(answer):
                self.server.answers = [answer]
                started = time.monotonic()
                with self.assertRaises(Exception):
                    mll._helper.download_file(self.server.url, str(self.folder / answer), sha1="0")
                self.assertLess(time.monotonic() - started, 5)

    def test_an_install_that_stalls_says_so(self) -> None:
        self.quick()

        def stalled(*_args: object, **_kwargs: object) -> None:
            mll._helper.download_file(self.server.url, str(self.folder / "x.jar"), sha1="0")

        for answer in ("silent", "half"):
            self.server.answers = [answer]
            with self.subTest(answer), patch.object(mll.install, "install_minecraft_version", stalled):
                with self.assertRaises(installer.InstallError) as caught:
                    installer.install_version("1.21.1", self.folder)
                self.assertIn("internet connection", str(caught.exception))
                self.assertTrue(app._is_network_failure(caught.exception), "and Play still offers offline mode")

    def test_a_stalled_login_is_the_network_not_the_account(self) -> None:
        self.quick()
        self.server.answers = ["silent"]
        with self.assertRaises(requests.RequestException) as caught:
            requests.post(self.server.url, data={})
        self.assertIsInstance(auth._network_error(caught.exception, "sign in"), auth.AuthError)
        self.assertIn("internet", str(auth._network_error(caught.exception, "sign in")).lower())

    def test_a_timeout_that_was_asked_for_is_kept(self) -> None:
        self.quick()
        self.server.answers = ["silent"]
        started = time.monotonic()
        with self.assertRaises(requests.Timeout):
            requests.get(self.server.url, timeout=1.5)
        self.assertGreater(time.monotonic() - started, 1.2)

    def test_a_slow_download_is_not_a_stall(self) -> None:
        self.quick()

        def trickle() -> None:
            client, _ = slow.accept()
            client.recv(65536)
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n")
            for _ in range(8):
                time.sleep(0.2)
                client.sendall(b"x")

        with socket.create_server(("127.0.0.1", 0)) as slow:
            threading.Thread(target=trickle, daemon=True).start()
            self.assertEqual(requests.get(f"http://127.0.0.1:{slow.getsockname()[1]}/").content, b"x" * 8)


class Downloads(unittest.TestCase):
    """A download that was under way when the PC slept."""

    def setUp(self) -> None:
        self.server = self.enterContext(Server())
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.waits: list[float] = []

    def test_a_mod_waits_for_the_wifi_to_come_back(self) -> None:
        file = mods.ModFile("p", "mod", "p", "v", "1", "p", "p.jar", self.server.url, len(BODY),
                            hashlib.sha1(BODY).hexdigest(), "release", "", (), ())
        self.server.answers = ["drop"] * 4
        with patch.object(mods.time, "sleep", self.waits.append):
            path = mods.download_file(file, self.folder)
        self.assertEqual(path.read_bytes(), BODY)
        self.assertGreater(sum(self.waits), 15, "Windows needs a while to find its Wi-Fi again")

    def test_an_update_waits_too_and_can_be_cancelled(self) -> None:
        target = self.folder / "a.part"
        digest = hashlib.sha1(BODY).hexdigest()
        self.server.answers = ["drop"] * 4
        with patch.object(modmanager.time, "sleep", self.waits.append):
            modmanager.download_verified(self.server.url, target, sha1=digest)
        self.assertEqual(target.read_bytes(), BODY)
        self.assertGreater(sum(self.waits), 15)
        cancel = threading.Event()
        self.server.answers = ["drop"] * 4
        threading.Timer(0.3, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(modmanager.ModManagerCancelled):
            modmanager.download_verified(self.server.url, target, sha1=digest, cancel_event=cancel)
        self.assertLess(time.monotonic() - started, 1.4, "Cancel does not sit out the wait")

    def test_an_old_connection_is_not_used_again(self) -> None:
        with patch.object(mods, "_session", None):
            mods._get_session().get(self.server.url)
            mods._get_session().get(self.server.url)
            self.assertEqual(self.server.connections, 1)
            later = time.monotonic() + 8 * 3600
            with patch.object(mods.time, "monotonic", return_value=later):
                self.assertTrue(mods._get_session().get(self.server.url, timeout=5).ok)
            self.assertEqual(self.server.connections, 2)


class PlayTime(unittest.TestCase):
    def test_a_night_asleep_is_not_play_time(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = profiles.Session(root / "data", root / "game", "1.21.1", "fabric", started=1000, date=100)
        clock = 1000.0
        with patch.object(profiles.time, "monotonic", side_effect=lambda: clock):
            for gap in [2] * 60 + [9 * 3600] + [2] * 60:
                clock += gap
                session.checkpoint()
            clock += 2
            session.checkpoint(final=True)
        self.assertEqual(profiles.settings(root / "data", root / "game", "1.21.1", "fabric")["seconds"], 242)

    def test_windows_counts_sleep_in_the_clock_used_for_token_age(self) -> None:
        """monotonic() goes on during sleep on Windows, so a token's age is its real age."""
        if sys.platform == "win32":
            self.assertRegex(time.get_clock_info("monotonic").implementation, "GetTickCount64|QueryPerformanceCounter")


if __name__ == "__main__":
    unittest.main()
