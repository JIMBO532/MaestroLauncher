"""Discord status: what is sent, and that a missing or odd Discord changes nothing.

Run with python -B scripts/test_discord.py. Talks to a stand-in pipe, never to a real Discord.
"""

from __future__ import annotations

import json
import logging
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import discord  # noqa: E402

CLIENT = "123456789012345678"
GAME = discord.activity("1.21.1", "fabric", 1_700_000_000.9)


def frame(kind: int, payload: object) -> bytes:
    body = json.dumps(payload).encode()
    return struct.pack("<II", kind, len(body)) + body


class Pipe:
    """Discord's side: remembers what it hears and answers each frame."""

    def __init__(self, answers: list[bytes] | None = None) -> None:
        self.heard: list[tuple[int, dict]] = []
        self.answers, self.waiting, self.closed = answers, b"", False

    def write(self, data: bytes) -> None:
        kind, size = struct.unpack("<II", data[:8])
        assert len(data) == 8 + size
        self.heard.append((kind, json.loads(data[8:])))
        if kind == discord.PONG:
            return
        self.waiting += (self.answers.pop(0) if self.answers else b"") if self.answers is not None else frame(1, {"evt": None})

    def read(self, size: int) -> bytes:
        part, self.waiting = self.waiting[: min(size, 5)], self.waiting[min(size, 5):]  # In small pieces, as pipes do.
        return part

    def close(self) -> None:
        self.closed = True

    def activities(self) -> list:
        return [message["args"]["activity"] for kind, message in self.heard if kind == discord.FRAME]


class Rig:
    def __init__(self, *pipes, client: str = CLIENT) -> None:
        self.now, self.game, self.pipes, self.tries = 1000.0, None, list(pipes), 0
        self.status = discord.Status(client, lambda: self.game, self.connect, lambda: self.now)
        self.status._on = self.status.available  # Steps by hand, without the thread.

    def connect(self):
        self.tries += 1
        return self.pipes.pop(0) if self.pipes else None

    def step(self, seconds: float = 0.0) -> None:
        self.now += seconds
        try:
            self.status._step()
        except Exception:  # noqa: BLE001 -- what _run does
            self.status._hang_up()


class Discord(unittest.TestCase):
    def test_what_is_told(self) -> None:
        self.assertEqual(GAME, {"details": "Playing 1.21.1", "state": "Fabric", "timestamps": {"start": 1_700_000_000}})
        for version, loader in (("mc.example.org:25565/x", "10.0.0.4"), (None, None), ("x" * 90, "My secret pack"), ({}, [])):
            told = json.dumps(discord.activity(version, loader, 1.0))
            self.assertEqual(told, json.dumps({"details": "Playing Minecraft", "state": "Modded", "timestamps": {"start": 1}}))

    def test_a_game_from_start_to_end(self) -> None:
        pipe = Pipe()
        rig = Rig(pipe)
        rig.step()
        self.assertEqual((rig.tries, pipe.heard), (0, []), "nothing is said while nothing runs")
        rig.game = GAME
        rig.step(5)
        self.assertEqual(pipe.heard[0], (discord.HANDSHAKE, {"v": 1, "client_id": CLIENT}))
        self.assertEqual(pipe.activities(), [GAME])
        self.assertEqual(pipe.heard[1][1]["args"]["pid"], os.getpid())
        rig.step(100)
        self.assertEqual(len(pipe.activities()), 1, "only changes are sent")
        rig.game = None
        rig.step(5)
        self.assertEqual(pipe.activities(), [GAME, None])
        rig.game = GAME
        rig.step(5)
        self.assertEqual(len(pipe.activities()), 2, "not too often")
        rig.step(15)
        self.assertEqual(len(pipe.activities()), 3)
        rig.status._on = False
        rig.step()
        self.assertEqual((pipe.activities()[-1], pipe.closed), (None, True), "turning it off takes it away")

    def test_no_discord(self) -> None:
        rig = Rig()
        rig.game = GAME
        for _ in range(5):
            rig.step(5)
        self.assertEqual(rig.tries, 1)
        rig.pipes = [pipe := Pipe()]
        rig.step(60)
        self.assertEqual(pipe.activities(), [GAME], "started later")

    def test_odd_answers(self) -> None:
        good = frame(1, {"evt": "READY"})
        for bad in (b"", frame(2, {"code": 4000}), frame(1, {"evt": "ERROR"}), struct.pack("<II", 1, 10**9), frame(1, [1]), struct.pack("<II", 1, 4) + b"\xff{}x"):
            for answers in ([bad], [good, bad]):
                pipe = Pipe(list(answers))
                rig = Rig(pipe)
                rig.game = GAME
                rig.step()
                self.assertTrue(pipe.closed, bad[:20])
                self.assertIsNone(rig.status._pipe)
        pipe = Pipe([frame(3, {"n": 1}) + good, good])
        rig = Rig(pipe)
        rig.game = GAME
        rig.step()
        self.assertEqual([kind for kind, _ in pipe.heard], [discord.HANDSHAKE, discord.PONG, discord.FRAME])

    def test_client_ids(self) -> None:
        for bad in ("", "x", None, 5, "1" * 30, CLIENT + "\n"):
            self.assertFalse(discord.valid_client_id(bad))
        status = discord.Status("", lambda: GAME, lambda: self.fail("connected"), tick=0.01)
        status.set_enabled(True)
        self.assertIsNone(status._thread)
        status.stop()

    @unittest.skipUnless(os.name == "nt", "named pipes")
    def test_a_real_pipe(self) -> None:
        import _winapi
        name = rf"\\.\pipe\maestro-test-{os.getpid()}"
        server = _winapi.CreateNamedPipe(name, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, 1, 65536, 65536, 0, 0)
        heard: list[bytes] = []

        def discord_side() -> None:
            _winapi.ConnectNamedPipe(server, False)
            for _ in range(3):
                heard.append(_winapi.ReadFile(server, 65536)[0])
                _winapi.WriteFile(server, frame(1, {"evt": None}))

        thread = threading.Thread(target=discord_side, daemon=True)
        thread.start()
        old, discord.PIPES = discord.PIPES, (name + "-missing", name)
        try:
            status = discord.Status(CLIENT, lambda: GAME, tick=0.02)
            status.set_enabled(True)
            end = time.monotonic() + 5
            while len(heard) < 2 and time.monotonic() < end:
                time.sleep(0.01)
            status.stop(5)
            thread.join(5)
        finally:
            discord.PIPES = old
            _winapi.CloseHandle(server)
        self.assertEqual(len(heard), 3)
        self.assertIn(b'"activity": null', heard[2])
        self.assertFalse(status._thread.is_alive())


class Launcher(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-discord-")
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name, MAESTRO_DISCORD_CLIENT_ID=CLIENT))
        self.enterContext(patch.object(discord, "find_pipe", return_value=None))
        from gui_web import app
        self.app = app
        self.api = app.Api()
        self.addCleanup(self.api._options_stop)

    def test_off_until_turned_on(self) -> None:
        self.api._options_start()
        self.assertEqual(self.api.options_get()["options"]["discord"], False)
        self.assertFalse(self.api._discord._on)
        self.assertTrue(self.api.options_set("discord", True)["options"]["discord"])
        self.assertTrue(self.api._discord._on)
        self.assertIs(self.app._read_settings()["discord"], True)
        self.assertFalse(self.api.options_set("discord", "yes")["options"]["discord"], "only a real yes")
        for name in ("gameFolder", "window", "", None, "../x"):
            self.assertFalse(self.api.options_set(name, True)["ok"])

    def test_hidden_without_an_application(self) -> None:
        os.environ["MAESTRO_DISCORD_CLIENT_ID"] = ""
        with patch("gui_web.api_options.DISCORD_CLIENT_ID", ""):
            self.api._options_start()
        self.assertNotIn("discord", self.api.options_get()["options"])

    def test_no_server_or_pack_name(self) -> None:
        self.assertIsNone(self.api._discord_activity())
        game = Mock()
        game.is_running.return_value = True
        self.api._game = game
        self.api._f_launched = Mock(game=game, version="1.20.1", loader="modpack", pack="My secret pack", log=Mock(server=("10.0.0.4", 25565)))
        told = self.api._discord_activity()
        self.assertEqual((told["details"], told["state"]), ("Playing 1.20.1", "Modpack"))
        self.assertEqual(told, self.api._discord_activity(), "the start time stays")
        self.assertNotIn("secret", str(told))
        self.assertNotIn("10.0", str(told))
        game.is_running.return_value = False
        self.assertIsNone(self.api._discord_activity())


if __name__ == "__main__":
    unittest.main(verbosity=2)
