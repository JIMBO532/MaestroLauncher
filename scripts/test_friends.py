"""Friends engine test (core/friends.py, core/idle.py) against a local mock service.

No internet, no login, no real launcher data: the service is an HTTP server on
127.0.0.1 and everything saved goes to a temporary folder.

    python scripts/test_friends.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import connections, friends, idle, launch, modshare, servers  # noqa: E402
from core.friends import Activity, Friend, FriendsError, FriendsService, FriendsUnavailable  # noqa: E402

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


def raises(kind: type, action) -> str:
    """The message when ``action`` raises exactly what it should, else ""."""
    try:
        action()
    except kind as exc:
        return str(exc) or "(no message)"
    except Exception as exc:  # noqa: BLE001
        print(f"        unexpected {type(exc).__name__}: {exc}")
    return ""


def wait_for(condition, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())


ALICE, BOB = "a" * 64, "b" * 64
CODES = {0: "ABCDE12345", 1: "FGHJK67890"}


class MockService:
    """Records every request. ``fail`` and ``gate`` make it misbehave."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []  # secret, action, payload
        self.headers: list[dict] = []
        self.known: list[str] = []
        self.lists: dict[str, dict] = {}
        self.fail: tuple[int, bytes] | None = None
        self.refuse: str | None = None
        self.gate: threading.Event | None = None
        self.arrived = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                secret = self.headers.get("Authorization", "").removeprefix("Bearer ")
                action = self.path.removeprefix("/v1/")
                outer.calls.append((secret, action, payload))
                outer.headers.append(dict(self.headers))
                outer.arrived.set()
                if outer.gate is not None and action == "sync" and payload.get("status") != "offline":
                    outer.gate.wait(10)
                status, body = outer.answer(secret, action)
                try:
                    self.send_response(status)
                    if status == 302:
                        self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, secret: str, action: str) -> tuple[int, bytes]:
        if self.fail:
            return self.fail
        if action == "register":
            if secret not in self.known:
                self.known.append(secret)
            return 200, json.dumps({"code": CODES[self.known.index(secret) % 2]}).encode()
        if secret not in self.known:
            return 401, b'{"error":"unauthorized"}'
        if self.refuse and action != "sync":
            return 400, json.dumps({"error": self.refuse}).encode()
        if action == "code":
            return 200, b'{"code":"NEWC0DE123"}'
        if action == "sync":
            return 200, json.dumps(self.lists.get(secret, {})).encode()
        return 200, b"{}"

    def syncs(self, secret: str | None = None) -> list[dict]:
        return [p for s, a, p in list(self.calls) if a == "sync" and secret in (None, s)]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Rig:
    """A service with a hand-moved clock, idle time and activity."""

    def __init__(self, mock: MockService | None, folder: Path, url: str = "", jitter=lambda: 0.0) -> None:
        self.clock = Clock()
        self.idle: float | None = 0.0
        self.watching = False
        self.activity = Activity()
        self.states: list[dict] = []
        self.arrived: list[str] = []
        self.service = FriendsService(
            lambda: folder, url or (mock.url if mock else ""), lambda _uuid: self.activity,
            self.states.append, idle_seconds=lambda: self.idle, tick=0.02, clock=self.clock,
            watching=lambda: self.watching, heartbeat=60.0, jitter=jitter, on_online=lambda names: self.arrived.extend(names),
        )

    def later(self, seconds: float) -> None:
        # Never mid-request: the service would date the answer from the future.
        with self.service._net:
            self.clock.now += seconds


def test_addresses() -> None:
    print("\nAddresses that may be shared or joined\n")
    for host, port, expected in (
        ("play.example.net", 25565, ("play.example.net", 25565)),
        ("Play.Example.NET.", 1, ("play.example.net", 1)),
        ("8.8.8.8", 65535, ("8.8.8.8", 65535)),
        ("2606:4700:4700::1111", 25565, ("2606:4700:4700::1111", 25565)),
        ("xn--bcher-kva.xn--p1ai", 25565, ("xn--bcher-kva.xn--p1ai", 25565)),
        ("my_server.example.com", 25565, ("my_server.example.com", 25565)),
    ):
        check(f"{host}:{port} passes", friends.public_address(host, port) == expected)
    bad_hosts = [
        "127.0.0.1", "127.1", "0x7f.1", "0x7f000001", "2130706433", "0.0.0.0", "10.1.2.3",
        "172.16.0.1", "192.168.1.20", "169.254.1.1", "100.64.0.1", "224.0.0.1", "255.255.255.255",
        "::1", "::", "fe80::1", "fe80::1%eth0", "fd00::1", "::ffff:127.0.0.1", "::ffff:8.8.8.8",
        "64:ff9b::7f00:1", "2002:7f00:1::1", "2001:0:7f00:1::", "[2606:4700:4700::1111]",
        "localhost", "a.localhost", "minecraft", "nas.local", "box.lan", "pc.home", "x.home.arpa",
        "pc.fritz.box", "fritz.box", "nas.localdomain", "192.168.1.1.", "10.255.255.255", "172.31.255.255",
        "-demo.example.com", "--demo", "--server", "play.-x.com", "a b.example.com", " play.example.com",
        "play.example.com\n", "play.example.com\x00", "\tplay.example.com", 'a".example.com',
        "a'.example.com", "<img src=x>.example.com", "play.example.com/x", "u@example.com",
        "play..example.com", ".example.com", "play.example.com:25565", "bücher.example",
        "a" * 64 + ".example.com", ("a" * 60 + ".") * 5 + "com", "", None, 5, ["play.example.com"], {},
    ]
    passed = [host for host in bad_hosts if friends.public_address(host, 25565) is not None]
    check(f"{len(bad_hosts)} private, malformed or hostile hosts are refused", not passed, repr(passed))
    ports = [0, -1, 65536, 10**20, "25565", 25565.0, None, True, [], "1; calc"]
    passed = [port for port in ports if friends.public_address("play.example.net", port) is not None]
    check("bad ports are refused", not passed, repr(passed))

    for host in ("--demo", "-x.example"):
        check(f"the join path itself refuses {host}",
              bool(raises(servers.ServerError, lambda h=host: servers.join_options("1.21.4", h, 25565)))
              and bool(raises(servers.ServerError, lambda h=host: servers.join_options("1.19.4", h, 25565))))
    check("a dash inside a name still works",
          servers.join_options("1.21.4", "my-server.net", 25565) == {"quickPlayMultiplayer": "my-server.net:25565"})


def test_untrusted() -> None:
    print("\nReplies from the service are not trusted\n")
    markup = "<img src=x onerror=alert(1)>"
    friend = Friend.from_payload({
        "id": ALICE, "name": markup, "status": "online",
        "activity": {"kind": "multiplayer", "version": "../../x", "loader": markup,
                     "pack": "../x", "host": "--demo", "port": 25565, "extra": markup},
    })
    check("a hostile friend is reduced to safe defaults",
          friend == Friend(ALICE, "Player", "online", Activity("multiplayer")), repr(friend))
    check("nothing hostile reaches the page", "<" not in json.dumps(friend.to_dict()) and not friend.to_dict()["joinable"])
    for label, data in (("a bad id", {"id": "../x", "name": "A"}), ("no id", {"name": "A"}), ("not an object", "x")):
        check(f"{label} drops the entry", Friend.from_payload(data) is None)
    odd = Friend.from_payload({"id": ALICE, "name": "Al", "status": "ONLINE!", "activity": {"kind": "multiplayer",
                               "host": "play.example.net", "port": 25565}})
    check("an unknown status means offline, with no activity", odd.status == "offline" and odd.activity == Activity())
    private = Activity.from_payload({"kind": "multiplayer", "host": "192.168.1.5", "port": 25565, "version": "1.21.4"})
    check("a private address from a friend is never joinable", private.host is None and private.version == "1.21.4")
    world = Activity.from_payload({"kind": "singleplayer", "host": "play.example.net", "port": 25565})
    check("single-player is never joinable", world.host is None)
    check("the lists survive wrong types", friends._people({"a": 1}) == [] and friends._people([None, 3, []]) == [])
    check("endless lists are cut", len(friends._people([{"id": ALICE, "name": "A"}] * 5000)) == friends.MAX_LISTED)


def test_sharing() -> None:
    print("\nWhat is published\n")
    on_server = Activity("multiplayer", "1.21.4", "optimized", "", "play.example.net", 25565)
    hidden = friends.build_presence("online", on_server, share_server=False)
    check("sharing off sends no address", hidden["activity"]["host"] is None and hidden["activity"]["port"] is None
          and "example" not in json.dumps(hidden))
    shared = friends.build_presence("online", on_server, share_server=True)
    check("sharing on sends it", shared["activity"]["host"] == "play.example.net")
    for host in ("127.0.0.1", "192.168.1.9", "localhost", "nas"):
        sent = friends.build_presence("online", Activity("multiplayer", host=host, port=25565), share_server=True)
        check(f"{host} is stripped even with sharing on", host not in json.dumps(sent))
    check("Appear Offline carries nothing",
          friends.build_presence("hidden", on_server, True) == {"status": "hidden", "activity": None})
    check("activity text", [a.describe() for a in (
        Activity(), Activity("playing", "1.21.4", "optimized"), Activity("playing", "1.21.4", "vanilla"),
        Activity("singleplayer", "1.21.4", "fabric"), on_server, Activity("multiplayer", "1.21.4"),
        Activity("multiplayer", host="play.example.net", port=25570), Activity("playing"),
    )] == [
        "In launcher", "Playing 1.21.4 (Optimized)", "Playing 1.21.4", "Playing single-player · 1.21.4 (Fabric)",
        "Playing on play.example.net · 1.21.4 (Optimized)", "Playing on a server · 1.21.4",
        "Playing on play.example.net:25570", "Playing Minecraft",
    ])


def test_status_and_codes() -> None:
    print("\nAway, and friend codes\n")
    limit = friends.AWAY_AFTER_SECONDS
    check("automatic: active, idle, unknown",
          [friends.decide_status("auto", value) for value in (0, limit - 1, limit, None)]
          == ["online", "online", "away", "online"])
    check("a chosen status wins over idle time",
          [friends.decide_status(mode, limit * 9) for mode in ("online", "away", "hidden")]
          == ["online", "away", "hidden"])
    seconds = idle.idle_seconds()
    check("Windows reports idle time", seconds is not None and seconds >= 0 or sys.platform != "win32", str(seconds))
    check("idle time survives the tick counter wrapping", idle.elapsed_ms(500, 0xFFFFFFFF - 499) == 1000)
    check("codes are forgiving", {friends.clean_code(text) for text in
          ("MF-ABCDE-12345", "abcde12345", " mf abcde 12345 ", "ABCDE-I2345", "MFABCDEl2345")} == {"ABCDE12345"})
    check("a code that starts with MF is kept whole", friends.clean_code("MF345-ABCDE") == "MF345ABCDE")
    check("codes are formatted", friends.format_code("ABCDE12345") == "MF-ABCDE-12345" and friends.format_code("<b>") == "")
    for text in ("", "ABC", "MF-ABCDE-1234U", "ABCDE1234!", None, 5):
        check(f"{text!r} is not a code", "friend code" in raises(FriendsError, lambda t=text: friends.clean_code(t)))


def test_gamepads() -> None:
    print("\nPlaying with only a controller\n")
    now = 1000.0
    pads: dict[int, tuple] = {}  # slot -> (packet, buttons, left trigger, right trigger, lx, ly, rx, ry)
    loads: list[int] = []

    def get_state(slot: int, pointer) -> int:
        if slot not in pads:
            return 1167  # ERROR_DEVICE_NOT_CONNECTED
        state = pointer._obj
        packet, *values = pads[slot]
        state.dwPacketNumber = packet
        for (name, _type), value in zip(idle._Gamepad._fields_, values):
            setattr(state.Gamepad, name, value)
        return 0

    def watch(load=lambda: get_state) -> idle.Gamepads:
        return idle.Gamepads(lambda: loads.append(1) or load(), lambda: now)

    still = (0, 0, 0, 0, 0, 0, 0)
    watcher = watch()
    check("no controller says nothing", watcher.idle_seconds() is None and watcher.idle_seconds() is None)
    pads[2] = (7, *still)
    check("plugging one in is not playing", watcher.idle_seconds() is None)
    for label, values in (("a button", (0x1000, 0, 0, 0, 0, 0, 0)), ("a trigger", (0, 0, 200, 0, 0, 0, 0)),
                          ("the left stick", (0, 0, 0, 0, -32768, 0, 0)), ("the right stick", (0, 0, 0, 0, 0, 20000, 0))):
        now += 100
        packet = pads[2][0] + 1
        pads[2] = (packet, *values)
        check(f"{label} counts as being here", watcher.idle_seconds() == 0.0)
        now += 30
        check(f"holding {label} perfectly still does not", watcher.idle_seconds() == 30.0)
        pads[2] = (packet, *still)
    for step in range(5):
        now += 200
        pads[2] = (pads[2][0] + 1, 0, 3, 0, 900 + step, -1200, 4000, 0)
        watcher.idle_seconds()
    check("a drifting stick on the desk is not playing", watcher.idle_seconds() == 1030.0, str(watcher.idle_seconds()))
    del pads[2]
    now += 5
    check("unplugging it keeps when it was last used", watcher.idle_seconds() == 1035.0)
    check("the library is only loaded once", len(loads) == 1)

    def broken(_slot, _pointer) -> int:
        raise OSError("access violation")

    check("a failing library is only silence", watch(lambda: broken).idle_seconds() is None)
    check("so is a missing one", watch(lambda: None).idle_seconds() is None)

    opened: list[str] = []

    def library(*present: str):
        def open_library(name: str, winmode: int = 0):
            opened.append(name)
            if name not in present:
                raise OSError(name)
            return type("Library", (), {"XInputGetState": type("F", (), {"name": name})()})()
        return open_library

    check("Windows 8 and later use xinput1_4", idle._load_xinput(library("xinput1_4.dll", "xinput9_1_0.dll")).name == "xinput1_4.dll")
    check("otherwise xinput9_1_0", idle._load_xinput(library("xinput9_1_0.dll")).name == "xinput9_1_0.dll")
    check("or none", idle._load_xinput(library()) is None and opened[-2:] == ["xinput1_4.dll", "xinput9_1_0.dll"])

    real_desk, real_pads = idle._desk_idle_seconds, idle._GAMEPADS
    try:
        for desk, pad, expected in ((900.0, 3.0, 3.0), (5.0, 900.0, 5.0), (900.0, None, 900.0), (None, 3.0, None)):
            idle._desk_idle_seconds = lambda _d=desk: _d
            idle._GAMEPADS = type("Pads", (), {"idle_seconds": lambda self, _p=pad: _p})()
            check(f"desk {desk}, controller {pad}: idle for {expected}", idle.idle_seconds() == expected)
        check("so a controller player stays Online", friends.decide_status("auto", 3.0) == "online")
    finally:
        idle._desk_idle_seconds, idle._GAMEPADS = real_desk, real_pads


def test_log(folder: Path) -> None:
    print("\nFollowing the game's log\n")
    path = folder / "game.log"
    follower = friends.LogFollower(path)
    follower.poll()
    check("no log yet means playing", follower.kind == "playing" and follower.server is None)

    def write(text: str) -> None:
        with path.open("a", encoding="utf-8", newline="") as handle:
            handle.write(text)
        follower.poll()

    write("[12:51:51] [Render thread/INFO]: Connecting to Play.Exam")
    check("half a line waits", follower.kind == "playing")
    write("ple.net, 25565\r\n")
    check("joining a server is seen", follower.server == ("Play.Example.net", 25565) and follower.kind == "multiplayer")
    write("[12:51:54] [Render thread/INFO]: [System] [CHAT] Connecting to evil.example.net, 25565\n"
          "[12:51:54] [Render thread/INFO]: [CHAT] [12:51:51] [Render thread/INFO]: Connecting to evil.example.net, 25565\n"
          "[12:51:54] [Render thread/INFO]: Connecting to evil.example.net, 25565 trailing\n"
          "[12:51:54] [Some mod/INFO]: Connecting to evil.example.net, 25565\n")
    check("chat cannot fake a server", follower.server == ("Play.Example.net", 25565), repr(follower.server))
    write("[13:00:00] [Server thread/INFO]: Starting integrated minecraft server version 1.21.4\n")
    check("opening a world is single-player", follower.kind == "singleplayer" and follower.server is None)
    write("[13:01:00] [Render thread/INFO]: Stopping singleplayer server as player logged out\n")
    check("closing it is back to the menus", follower.kind == "playing")
    write("[13:02:00] [Client thread/INFO]: Connecting to 203.0.113.5, 25570\n")
    check("older versions' thread name works", follower.server == ("203.0.113.5", 25570))
    write("[13:03:00] [Render thread/INFO]: Connecting to --demo, 25565\n")
    check("a hostile host is not kept", follower.server is None and follower.kind == "multiplayer")
    check("a launcher Join counts from the start",
          friends.LogFollower(path, ("a.example.net", 1)).server == ("a.example.net", 1))
    write("x" * (3 * 1024 * 1024))
    check("an endless line is not hoarded", len(follower._partial) <= 1024 * 1024)


def test_leaving(folder: Path) -> None:
    """The exact lines Minecraft 1.8.9 to 26.3 log, taken from those versions."""
    print("\nLeaving a server, version by version\n")
    serial = iter(range(1000))

    def follow(*lines: str, join: "tuple[str, int] | None" = None) -> friends.LogFollower:
        path = folder / f"game-{next(serial)}.log"
        path.write_text("".join(f"[12:00:00] {line}\n" for line in lines), encoding="utf-8")
        follower = friends.LogFollower(path, join)
        follower.poll()
        return follower

    for version, game, connector in (
        ("1.8.9", "Client thread", "Server Connector #1"), ("1.12.2", "main", "Server Connector #1"),
        ("1.16.5", "Render thread", "Server Connector #1"), ("1.21.11", "Render thread", "Server Connector #2"),
    ):
        first, second = f"[{game}/INFO]: Connecting to a.example.net, 25565", f"[{game}/INFO]: Connecting to b.example.net, 25570"
        failed = f"[{connector}/ERROR]: Couldn't connect to server"
        check(f"{version}: joining is seen", follow(first).server == ("a.example.net", 25565))
        gone = follow(first, failed, "java.net.ConnectException: Connection refused")
        check(f"{version}: a server that could not be reached is not kept", (gone.kind, gone.server) == ("playing", None),
              repr((gone.kind, gone.server)))
        check(f"{version}: trying another server after that works", follow(first, failed, second).server == ("b.example.net", 25570))
        check(f"{version}: switching servers follows the last one", follow(first, second).server == ("b.example.net", 25570))
        closing = follow(first, f"[{game}/INFO]: Stopping!")
        check(f"{version}: closing the game leaves the server", (closing.kind, closing.server) == ("playing", None))
        world = follow(first, "[Server thread/INFO]: Starting integrated minecraft server version " + version)
        check(f"{version}: a world opened after a server is single-player", (world.kind, world.server) == ("singleplayer", None))

    for style, stamp in (("forge.log", "24Dec2026 20:41:48.123"), ("console", "20:41:48")):
        def forge(*lines: str) -> friends.LogFollower:
            path = folder / f"game-{next(serial)}.log"
            path.write_text("".join(f"[{stamp}] {line}\n" for line in lines), encoding="utf-8")
            follower = friends.LogFollower(path, None)
            follower.poll()
            return follower

        joining = "[Render thread/INFO] [net.minecraft.client.gui.screens.ConnectScreen/]: Connecting to a.example.net, 25565"
        check(f"Forge ({style}): joining is seen", forge(joining).server == ("a.example.net", 25565))
        gone = forge(joining, "[Render thread/WARN] [minecraft/ClientCommonPacketListenerImpl]: Client disconnected with reason: Bye")
        check(f"Forge ({style}): and leaving", gone.server is None)
        chat = forge("[Render thread/INFO] [minecraft/ChatComponent]: [CHAT] Connecting to a.example.net, 25565")
        check(f"Forge ({style}): chat can't fake it", chat.server is None)

    joined = "[Render thread/INFO]: Connecting to a.example.net, 25565"
    for reason in ("Timed out", "You are banned: \u00a7creason, with [brackets]", ""):
        gone = follow(joined, f"[Render thread/WARN]: Client disconnected with reason: {reason}")
        check(f"1.20.2+: a kick is seen ({reason[:9]!r})", (gone.kind, gone.server) == ("playing", None))
    check("a launcher Join that fails is not kept",
          follow("[Server Connector #1/ERROR]: Couldn't connect to server", join=("a.example.net", 25565)).server is None)
    for line in ("[Render thread/INFO]: [CHAT] Client disconnected with reason: hi", "[Render thread/INFO]: [CHAT] Stopping!",
                 "[Render thread/WARN]: [CHAT] Couldn't connect to server"):
        check(f"chat cannot fake leaving ({line[24:44]})", follow(joined, line).server == ("a.example.net", 25565))
    world = follow("[Server thread/INFO]: Starting integrated minecraft server version 1.21.1",
                   "[Render thread/WARN]: Client disconnected with reason: Quitting")
    check("only a server can be left that way", world.kind == "singleplayer")


def test_connection(folder: Path) -> None:
    """Pressing Disconnect logs nothing on any version, so the connection says it."""
    print("\nLeaving a server without a word in the log\n")
    serial = iter(range(1000))
    web, chat = (50001, "198.51.100.9", 443), (50002, "198.51.100.8", 8080)
    game = (50003, "203.0.113.5", 25565)

    class Game:
        def __init__(self, *open_now: tuple, join: "tuple[str, int] | None" = None) -> None:
            self.path = folder / f"conn-{next(serial)}.log"
            self.path.write_text("", encoding="utf-8")
            self.now, self.open = 0.0, frozenset(open_now)
            self.log = friends.LogFollower(self.path, join, lambda: self.open, lambda: self.now)
            self.log.poll()

        def step(self, *open_now: tuple, line: str = "", after: float = 2.0) -> "Game":
            self.now += after
            self.open = None if open_now == (None,) else frozenset(open_now)
            if line:
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(f"[12:00:00] [Render thread/INFO]: {line}\n")
            self.log.poll()
            return self

        @property
        def on(self) -> "str | None":
            return self.log.server[0] if self.log.server else None

    joining = "Connecting to a.example.net, 25565"
    here = Game(web).step(web, line=joining).step(web, game)
    check("connected means still there", here.on == "a.example.net" and here.log.kind == "multiplayer")
    here.step(game)
    check("other connections closing changes nothing", here.on == "a.example.net")
    here.step(web)
    check("the connection closing means they left", here.on is None and here.log.kind == "playing")
    here.step(web, line="Connecting to b.example.net, 25565").step(web, (50010, "203.0.113.6", 25565))
    check("joining again is seen", here.on == "b.example.net")
    here.step(web, (50011, "203.0.113.6", 25565))
    check("pinging the same server from the list is not being on it", here.on is None)

    srv = Game(web, chat).step(web, chat, line=joining).step(web, chat, (50004, "203.0.113.7", 30123))
    check("a server behind another port (SRV) is found", srv.on == "a.example.net")
    srv.step(web, chat)
    check("and leaving it is seen, whatever else is open", srv.on is None)

    late = Game(web).step(web, line=joining).step(web, chat).step(web, chat, game)
    check("something else connecting first is not taken for the server", late.step(web, game).on == "a.example.net"
          and late.step(web).on is None)
    pinged = Game(web).step(web, line=joining).step(web, (50004, "203.0.113.7", 30123))
    pinged.step(web, (50004, "203.0.113.7", 30123), (50012, "203.0.113.8", 25565), after=600)
    check("nor is something that connects much later", pinged.step(web, (50004, "203.0.113.7", 30123)).on == "a.example.net")

    blind = Game(web).step(None, line=joining).step(None, after=600)
    check("not being able to look changes nothing", blind.on == "a.example.net")
    unseen = Game().step(line=joining).step(after=600)
    check("a process that never connects to anything says nothing", unseen.on == "a.example.net")
    kicked = Game(web).step(web, line=joining).step(after=20)
    check("a slow connection gets its time", kicked.on == "a.example.net")
    kicked.step(after=60)
    check("a join that never got anywhere is given up", kicked.on is None)
    unsure = Game(chat).step(chat, line=joining).step(chat, (50005, "203.0.113.7", 443)).step(chat, (50005, "203.0.113.7", 443), after=600)
    check("a server on a web port is not given up", unsure.on == "a.example.net")
    loading = Game(web, join=("a.example.net", 25565)).step(web, after=300)
    check("a launcher Join waits for the game to load", loading.on == "a.example.net")
    world = Game(web).step(web, line="Starting integrated minecraft server version 1.8.9").step(after=600)
    check("a world is not touched", world.log.server is None)

    print("\nA real process's connections\n")
    for host, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
        if family == socket.AF_INET6 and not socket.has_ipv6:
            continue
        with socket.create_server((host, 0), family=family) as listener:
            port = listener.getsockname()[1]
            child = subprocess.Popen(
                [sys.executable, "-c", "import socket,sys\ns=socket.create_connection((sys.argv[1], int(sys.argv[2])))\n"
                 "print('up', flush=True)\nsys.stdin.readline()\ns.close()\nprint('down', flush=True)\nsys.stdin.readline()",
                 host, str(port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                accepted, _ = listener.accept()
                child.stdout.readline()
                seen = connections.established(child.pid)
                check(f"{host}: an open connection is listed with its address and port", seen is not None
                      and [(c[1], c[2]) for c in seen] == [(host, port)], repr(seen))
                child.stdin.write("\n")
                child.stdin.flush()
                child.stdout.readline()
                check(f"{host}: a closed one is gone", connections.established(child.pid) == frozenset())
                accepted.close()
            finally:
                child.communicate("\n", timeout=10)
    check("no such process has none", connections.established(0xFFFFFFF0) == frozenset())
    real = connections._tables
    try:
        for broken in (OSError("no"), AttributeError("no")):
            connections._tables = lambda _error=broken: (_ for _ in ()).throw(_error)
            check(f"{type(broken).__name__} while looking means unknown", connections.established(1) is None)
    finally:
        connections._tables = real


def test_matching() -> None:
    print("\nMatching a friend's version\n")

    def choice(version: str, loader: str, variant: str = "", pack: str = "") -> dict:
        return {"version": version, "loader": loader, "variant": variant or loader, "pack": pack,
                "label": f"{variant or loader} {version}"}

    mine = [choice("1.21.4", "vanilla"), choice("1.20.1", "fabric"),
            choice("1.20.1", "modpack", "pack:pack-x", "PROJ1"), choice("1.21.4", "fabric", "instance:" + "a" * 32)]
    vanilla = Activity("multiplayer", "1.21.4", "vanilla")
    exact = friends.match_version(vanilla, mine, mine[0])
    check("the same version asks nothing", exact["exact"] and exact["options"][0]["variant"] == "vanilla")
    other = friends.match_version(vanilla, mine, mine[1])
    check("a different version offers the installed match only", not other["exact"]
          and [(o["variant"], o["installed"]) for o in other["options"]] == [("vanilla", True)], repr(other))
    fabric = friends.match_version(Activity("multiplayer", "1.21.4", "fabric"), mine, mine[0])
    check("a private instance can be the match, and same-version stays on offer",
          [o["variant"] for o in fabric["options"]] == ["instance:" + "a" * 32, "vanilla"], repr(fabric))
    missing = friends.match_version(Activity("multiplayer", "1.19.4", "optimized"), mine, mine[0])
    check("a missing version is offered as an install, marked so",
          [(o["version"], o["variant"], o["installed"]) for o in missing["options"]] == [("1.19.4", "optimized", False)]
          and "isn't installed" in missing["message"], repr(missing))
    pack = friends.match_version(Activity("multiplayer", "1.20.1", "modpack", "PROJ1"), mine, mine[0])
    check("the same modpack is found by its Modrinth id", [o["variant"] for o in pack["options"]] == ["pack:pack-x"])
    unknown = friends.match_version(Activity("multiplayer", "1.20.1", "modpack", "PROJ9"), mine, mine[0])
    check("a modpack you lack is explained, not offered", unknown["options"] == [] and "Import modpack" in unknown["message"])
    private = friends.match_version(Activity("multiplayer", "1.20.1", "modpack"), mine, mine[2])
    check("two unidentified modpacks are never called a match", not private["exact"])
    blank = friends.match_version(Activity("multiplayer"), mine, mine[0])
    check("an unknown version still asks", not blank["exact"] and len(blank["options"]) == 1)
    check("nothing selected is fine", friends.match_version(vanilla, [], None)["options"][0]["installed"] is False)


def test_store(folder: Path) -> None:
    print("\nSaved identity\n")
    check("nothing saved means off", friends.load_profile(folder, "u1") == friends.Profile())
    secret = friends.new_secret()
    check("secrets are long and unique", len(secret) >= 46 and secret != friends.new_secret())
    saved = friends.Profile(True, "away", True, True, "ABCDE12345", secret, invite_sound=False)
    friends.save_profile(folder, "u1", saved)
    friends.save_profile(folder, "u2", friends.Profile(enabled=True, secret=friends.new_secret()))
    raw = friends.store_path(folder).read_text(encoding="utf-8")
    check("a profile round-trips", friends.load_profile(folder, "u1") == saved)
    check("the secret is not in the file", secret not in raw and '"dpapi"' in raw or sys.platform != "win32")
    check("the secret is not in the repr", secret not in repr(saved))
    check("accounts have separate identities", friends.load_profile(folder, "u2").secret not in ("", secret))
    friends.save_profile(folder, "u2", None)
    check("forgetting one keeps the other", friends.load_profile(folder, "u2") == friends.Profile()
          and friends.load_profile(folder, "u1") == saved)
    data = json.loads(raw)
    del data["accounts"]["u1"]["invite_sound"]
    friends.store_path(folder).write_text(json.dumps(data), encoding="utf-8")
    check("a file from before the sound setting has it on", friends.load_profile(folder, "u1").invite_sound is True)
    data["accounts"]["u1"]["secret_protected"] = "AAAA"
    friends.store_path(folder).write_text(json.dumps(data), encoding="utf-8")
    check("an identity from another PC is refused, not replaced",
          "Delete my friends data" in raises(FriendsError, lambda: friends.load_profile(folder, "u1")))
    for text in ("{", "[]", '{"format":1,"accounts":{"u1":5}}'):
        friends.store_path(folder).write_text(text, encoding="utf-8")
        check(f"a damaged file ({text[:8]}) is set aside", friends.load_profile(folder, "u1") == friends.Profile())
    check("damaged files are kept", len(list(folder.glob("friends.json.corrupt-*"))) == 3)
    friends.store_path(folder).unlink(missing_ok=True)

    errors: list[Exception] = []

    def write(n: int) -> None:
        try:
            friends.save_profile(folder, f"p{n}", friends.Profile(mode="away"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("20 simultaneous saves all land", not errors
          and len(json.loads(friends.store_path(folder).read_text())["accounts"]) == 20, repr(errors[:1]))


def test_http(mock: MockService) -> None:
    print("\nTalking to the service\n")
    secret = friends.new_secret()
    check("register works", friends.call(mock.url, secret, "register", {"name": "A"})["code"] == CODES[0])
    check("the user agent names only the launcher", mock.headers[-1]["User-Agent"].startswith("MaestroLauncher/"))
    for label, reply in (
        ("a server error", (500, b"{}")), ("not JSON", (200, b"<html>")), ("a JSON list", (200, b"[]")),
        ("a redirect", (302, b"{}")), ("a huge reply", (200, b'"' + b"x" * (friends.MAX_REPLY_BYTES + 10) + b'"')),
        ("deep nesting", (200, b"[" * 200_000)), ("an error with its own text", (400, b'{"error":"<b>pwned</b>"}')),
        ("a non-text error", (400, b'{"error":["x"]}')), ("too many requests", (429, b"{}")),
    ):
        mock.fail = reply
        message = raises(FriendsUnavailable, lambda: friends.call(mock.url, secret, "sync"))
        check(f"{label} is one plain error", bool(message) and "<" not in message, message)
    mock.fail = None
    mock.refuse = "no_such_code"
    check("a refusal is explained", "Nobody has that" in raises(FriendsError, lambda: friends.call(mock.url, secret, "request")))
    mock.refuse = None
    count = len(mock.calls)
    for url in ("", "http://example.com", "ftp://127.0.0.1", "https://", None, "http://127.0.0.1.example.com"):
        check(f"{url!r} is not a service address", not friends.valid_service_url(url))
    check("an unset address sends nothing", bool(raises(FriendsUnavailable, lambda: friends.call("", secret, "sync")))
          and len(mock.calls) == count)
    started = time.monotonic()
    message = raises(FriendsUnavailable, lambda: friends.call("http://127.0.0.1:9", secret, "sync"))
    check("a dead service fails within its time limit", "isn't affected" in message and time.monotonic() - started < 6)


def test_service(mock: MockService, folder: Path) -> None:
    print("\nHeartbeats and status\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("u1", "Alice")
    time.sleep(0.1)
    check("Friends is off by default and sends nothing", not mock.calls and not service.state()["enabled"])
    check("server sharing is off by default", service.state()["shareServer"] is False)
    rig.activity = Activity("multiplayer", "1.21.4", "vanilla", host="play.example.net", port=25565)
    service.set_enabled("u1", True)
    check("turning it on registers, then syncs", wait_for(lambda: service.state()["connected"])
          and [action for _s, action, _p in mock.calls[:2]] == ["register", "sync"])
    secret = mock.known[0]
    first = mock.syncs()[0]
    check("the first heartbeat is online without the address",
          first["status"] == "online" and first["activity"]["host"] is None, repr(first))
    check("no player UUID or token-like field is sent",
          all("uuid" not in json.dumps(p).lower() and "u1" not in json.dumps(p) and "token" not in json.dumps(p)
              for _s, _a, p in mock.calls))
    check("the code is shown", service.state()["code"] == "MF-ABCDE-12345")
    check("no secret in the page's state", secret not in json.dumps(service.state()))
    check("nothing Microsoft in the request headers",
          all(set(h) <= {"Host", "User-Agent", "Accept-Encoding", "Accept", "Connection", "Content-Length",
                         "Content-Type", "Authorization"} for h in mock.headers))

    mock.lists[secret] = {
        "friends": [
            {"id": ALICE, "name": "Zed", "status": "offline"},
            {"id": BOB, "name": "Bob", "status": "online", "activity": {
                "kind": "multiplayer", "version": "1.21.4", "loader": "vanilla", "host": "mc.example.org", "port": 25565}},
            {"id": "c" * 64, "name": "Amy", "status": "away", "activity": {"kind": "singleplayer", "version": "1.21.4"}},
        ],
        "requests": [{"id": "d" * 64, "name": "Dan"}],
    }
    count = len(mock.syncs())
    time.sleep(0.1)
    check("no extra heartbeats while nothing changes", len(mock.syncs()) == count)
    rig.later(101)
    check("the next heartbeat comes by itself", wait_for(lambda: len(service.state()["friends"]) == 3))
    shown = service.state()["friends"]
    check("online first, then away, then offline", [f["name"] for f in shown] == ["Bob", "Amy", "Zed"])
    check("only the friend on a shared server is joinable", [f["joinable"] for f in shown] == [True, False, False])
    check("requests are listed", service.state()["requests"] == [{"id": "d" * 64, "name": "Dan"}])
    check("the friend's server is available to Join", service.friend("u1", BOB).activity.host == "mc.example.org")
    check("the page was told", rig.states and rig.states[-1] == service.state())

    rig.later(101)
    rig.idle = 700.0
    check("idle becomes Away by itself", wait_for(lambda: mock.syncs()[-1]["status"] == "away"))
    rig.idle = 1.0
    time.sleep(0.1)
    check("a change waits out the short gap", mock.syncs()[-1]["status"] == "away")
    rig.later(11)
    check("then coming back shows before the next minute", wait_for(lambda: mock.syncs()[-1]["status"] == "online"))
    rig.idle = None
    service.set_share_server("u1", True)
    check("sharing takes effect at once", wait_for(lambda: mock.syncs()[-1]["activity"]["host"] == "play.example.net"))
    service.set_share_server("u1", False)
    check("and stops at once", wait_for(lambda: mock.syncs()[-1]["activity"]["host"] is None))
    service.set_mode("u1", "hidden")
    check("Appear Offline takes effect at once, with no activity",
          wait_for(lambda: mock.syncs()[-1]["status"] == "hidden") and mock.syncs()[-1]["activity"] is None)
    check("you see yourself as offline", wait_for(lambda: service.state()["status"] == "offline"))
    check("a made-up status is refused", bool(raises(FriendsError, lambda: service.set_mode("u1", "root"))))
    service.set_mode("u1", "auto")
    wait_for(lambda: mock.syncs()[-1]["status"] == "online")

    print("\nService down\n")
    wait_for(lambda: service.state()["status"] == "online")
    mock.fail = (503, b"nope")
    rig.later(101)
    check("a failure is explained", wait_for(lambda: "Can't reach" in service.state()["message"]))
    check("a recent list is kept through a blip", service.state()["friends"][0]["status"] == "online")
    count = len(mock.calls)
    rig.later(15)
    time.sleep(0.1)
    check("no hammering while it is down", len(mock.calls) == count)
    rig.later(friends.PRESENCE_TTL_SECONDS)
    check("then nobody is shown as a ghost", wait_for(lambda: rig.states[-1]["connected"] is False)
          and all(f["status"] == "offline" and not f["joinable"] and not f["activity"] for f in service.state()["friends"]))
    check("nor can a stale server be joined", bool(raises(FriendsError, lambda: service.friend("u1", BOB))))
    for _ in range(12):
        before = len(mock.calls)
        rig.later(friends.MAX_RETRY_SECONDS)
        wait_for(lambda: len(mock.calls) > before)
    check("retries never stop, and wait at most ten minutes", len(mock.calls) > before)
    mock.fail = None
    rig.later(friends.MAX_RETRY_SECONDS)
    check("it recovers by itself", wait_for(lambda: service.state()["connected"] and not service.state()["message"]))
    mock.known.clear()
    rig.later(101)
    wait_for(lambda: "Can't reach" in service.state()["message"])
    rig.later(101)
    check("an identity the service forgot registers again with the same secret",
          wait_for(lambda: mock.known == [secret]) and wait_for(lambda: service.state()["connected"]))

    print("\nFriend actions\n")
    service.add("u1", "mf-fghjk-67890")
    check("adding sends the clean code", ("request", {"code": "FGHJK67890"}) in [(a, p) for _s, a, p in mock.calls])
    service.respond("u1", BOB, True)
    service.remove("u1", BOB)
    service.block("u1", BOB)
    service.unblock("u1", BOB)
    actions = [a for _s, a, _p in mock.calls if a not in ("sync", "register")]
    check("every action reaches the service", actions == ["request", "respond", "remove", "block", "unblock"], repr(actions))
    check("each action refreshes the list", mock.calls[-1][1] == "sync")
    check("a bad id is refused here", bool(raises(FriendsError, lambda: service.remove("u1", "../x"))))
    check("a new code replaces the old", service.replace_code("u1")["code"] == "MF-NEWC0-DE123")
    mock.refuse = "self"
    check("refusals keep the connection healthy",
          "your own" in raises(FriendsError, lambda: service.add("u1", "ABCDE12345")) and service.state()["connected"])
    mock.refuse = None
    check("actions for another account are refused",
          "account changed" in raises(FriendsError, lambda: service.add("u2", "ABCDE12345")))

    print("\nTurning off, deleting, closing\n")
    service.set_enabled("u1", False)
    check("turning off says goodbye", wait_for(lambda: mock.syncs(secret)[-1] == {"status": "offline"}))
    count = len(mock.calls)
    rig.later(600)
    time.sleep(0.1)
    check("and then sends nothing", len(mock.calls) == count and service.state()["friends"] == [])
    service.set_enabled("u1", True)
    check("turning on again keeps the identity", wait_for(lambda: service.state()["connected"]) and mock.known == [secret])
    mock.fail = (500, b"{}")
    check("a failed delete keeps the identity", bool(raises(FriendsUnavailable, lambda: service.delete_identity("u1")))
          and friends.load_profile(folder, "u1").secret == secret)
    mock.fail = None
    service.delete_identity("u1")
    check("deleting clears both sides", mock.calls[-1][1] == "delete" and friends.load_profile(folder, "u1") == friends.Profile()
          and not service.state()["enabled"])
    service.set_enabled("u1", True)
    wait_for(lambda: service.state()["connected"])
    service.stop()
    check("closing the launcher says goodbye", mock.syncs()[-1] == {"status": "offline"} and not service._thread.is_alive())


def test_mishaps(mock: MockService, folder: Path) -> None:
    print("\nMishaps\n")
    service = Rig(mock, folder).service
    service.set_account("u1", "Alice")
    service.set_enabled("u1", True)
    wait_for(lambda: service.state()["connected"])
    answer = mock.answer
    mock.answer = lambda secret, action: (503, b"nope") if action == "sync" else answer(secret, action)
    service.add("u1", "FGHJK67890")
    check("a request that went out is not called failed when only the new list is late",
          "Can't reach" in service.state()["message"])
    mock.answer = answer
    service.stop()

    # Something held the file for a moment when the launcher started.
    saved = friends.load_profile(folder, "u1")
    real, busy = friends.load_profile, [True]

    def load(where: Path, uuid: str) -> friends.Profile:
        if busy[0]:
            raise FriendsError("busy")
        return real(where, uuid)

    friends.load_profile = load
    try:
        service = Rig(mock, folder).service
        service.set_account("u1", "Alice")
        wait_for(lambda: bool(service.state()["message"]))
        busy[0] = False
        service.set_enabled("u1", True)
        check("a file that was busy for a moment does not cost the identity",
              real(folder, "u1").secret == saved.secret and mock.known == [saved.secret])
        service.stop()

        busy[0] = True
        service = Rig(mock, folder).service
        service.set_account("u1", "Alice")
        busy[0] = False
        service.delete_identity("u1")
        check("nor does deleting skip the service", mock.calls[-1][1] == "delete")
        service.set_enabled("u1", True)
        service.stop()

        busy[0] = True
        service = Rig(mock, folder).service
        service.set_account("u1", "Alice")
        count = len(mock.calls)
        service.delete_identity("u1")
        check("a key that can't be read is deleted here, and the page says what stays",
              len(mock.calls) == count and "always offline" in service.state()["message"]
              and real(folder, "u1") == friends.Profile(), repr(service.state()["message"]))
        service.stop()
    finally:
        friends.load_profile = real


def test_delete_and_switch(mock: MockService, folder: Path) -> None:
    print("\nSwitching accounts while the friends data is deleted\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("d1", "Dee")
    service.set_enabled("d1", True)
    wait_for(lambda: service.state()["connected"])
    answer, asked, go = mock.answer, threading.Event(), threading.Event()

    def slow(secret: str, action: str) -> tuple[int, bytes]:
        if action == "delete":
            asked.set()
            go.wait(5)
            mock.known.remove(secret)
            return 200, b"{}"
        return answer(secret, action)

    mock.answer = slow
    deleting = threading.Thread(target=lambda: service.delete_identity("d1"))
    deleting.start()
    asked.wait(5)
    service.set_account("d2", "Eve")
    service.set_account("d1", "Dee")
    go.set()
    deleting.join(5)
    for _ in range(3):
        rig.later(700)
        time.sleep(0.1)
    check("what was deleted stays deleted", mock.known == [] and friends.load_profile(folder, "d1") == friends.Profile()
          and not service.state()["enabled"], repr(mock.known))
    mock.answer = answer
    service.stop()


def test_pace(mock: MockService, folder: Path) -> None:
    print("\nHow often it checks\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("p1", "Pat")
    service.set_enabled("p1", True)
    wait_for(lambda: service.state()["connected"])
    secret = mock.known[-1]

    def syncs_after(seconds: float) -> bool:
        count = len(mock.syncs())
        rig.later(seconds)
        time.sleep(0.12)
        return len(mock.syncs()) > count

    fast = friends.WATCHING_SECONDS
    check("in the background nothing goes out early", not syncs_after(fast + 1))
    check("with no friend online there is no hurry", not syncs_after(50) and syncs_after(36))
    mock.lists[secret] = {"friends": [{"id": BOB, "name": "Bob", "status": "online", "activity": {"kind": "launcher"}}]}
    syncs_after(101)
    check("with a friend online it checks every minute", not syncs_after(58) and syncs_after(3))
    time.sleep(0.1)
    count = len(mock.syncs())
    rig.later(fast + 1)
    rig.watching = True
    check("looking at the launcher checks at once", wait_for(lambda: len(mock.syncs()) == count + 1))
    check("and then about every ten seconds", not syncs_after(fast - 2) and syncs_after(3))
    rig.watching = False
    count = len(mock.syncs())
    mock.fail = (503, b"{}")
    rig.later(9 * 3600)  # The PC slept, and its Wi-Fi is not back yet.
    check("after a night asleep one check goes out, not a burst", wait_for(lambda: len(mock.syncs()) == count + 1)
          and not syncs_after(5) and len(mock.syncs()) == count + 1)
    check("and last night's friends are not shown as online", not service.state()["connected"]
          and [f["status"] for f in service.state()["friends"]] == ["offline"])
    mock.fail = None
    check("it is back within half a minute of the Wi-Fi", syncs_after(26) and wait_for(lambda: service.state()["connected"]))
    rig.watching = True
    syncs_after(fast + 1)
    rig.idle = friends.WATCHING_IDLE_SECONDS + 1
    check("a launcher left in front counts as the background", not syncs_after(fast + 1))
    rig.idle = friends.AWAY_AFTER_SECONDS + 1
    syncs_after(fast + 1)  # Becoming Away is itself news.
    check("nobody at the PC: not even with the launcher in front", not syncs_after(61) and syncs_after(36))
    rig.idle = 0.0
    syncs_after(fast + 1)
    mock.fail = (503, b"{}")
    syncs_after(fast + 1)
    check("looking does not hammer a service that is down", not syncs_after(fast + 1))
    mock.fail = None
    service.stop()
    check("Windows says what is in front", idle.in_front() in (True, False))
    slowest = friends.HEARTBEAT_SECONDS * friends.QUIET_FACTOR
    retry = friends.HEARTBEAT_SECONDS / 2 * (1 + friends.RETRY_SPREAD)
    check("one lost check never makes a player look offline",
          slowest + retry + sum(friends.TIMEOUT) + friends.TICK_SECONDS < friends.PRESENCE_TTL_SECONDS)
    eight_hours = 8 * 3600 / friends.HEARTBEAT_SECONDS
    check("200 launchers open for eight hours fit the free 100,000 a day", 200 * eight_hours <= 100_000, str(eight_hours))


def test_backoff(mock: MockService, folder: Path) -> None:
    print("\nWhen the service is in trouble\n")
    for index, (label, failure) in enumerate((("503", (503, b'{"error":"unavailable"}')), ("429", (429, b'{"error":"slow_down"}')),
                                              ("an HTML error page", (500, b"<html>1027</html>")))):
        waits: dict[float, list[int]] = {}
        for spread in (0.0, 1.0):
            uuid = f"b{index}{int(spread)}"
            rig = Rig(mock, folder, jitter=lambda _s=spread: _s)
            rig.service.set_account(uuid, "Pat")
            rig.service.set_enabled(uuid, True)
            wait_for(lambda: rig.service.state()["connected"])
            mock.fail = failure
            session = rig.service._session
            waits[spread] = []
            for tries in range(1, 8):
                rig.later(10_000)
                wait_for(lambda: session.failures == tries)
                waits[spread].append(round(session.next_at - session.last_try))
            mock.fail = None
            rig.later(10_000)
            check(f"{label}: it recovers by itself", wait_for(lambda: rig.service.state()["connected"]) and session.failures == 0)
            rig.service.stop()
        check(f"{label}: each try waits longer, up to ten minutes", waits[0.0] == [30, 60, 120, 240, 480, 600, 600], repr(waits))
        check(f"{label}: launchers do not all come back at the same moment",
              waits[1.0] == [38, 75, 150, 300, 600, 750, 750], repr(waits))


def test_invites(mock: MockService, folder: Path) -> None:
    print("\nInvites\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("i1", "Ivy")
    service.set_enabled("i1", True)
    wait_for(lambda: service.state()["connected"])
    secret = mock.known[-1]
    server = {"kind": "multiplayer", "version": "1.21.4", "loader": "vanilla", "host": "mc.example.org", "port": 25565}
    good = {"id": BOB, "name": "Bob", "at": 1000, "activity": server}
    bad = [{**good, "id": "x"}, {**good, "at": "1000"}, {**good, "at": True}, {**good, "at": -1}, {**good, "at": 2**60},
           {**good, "activity": {**server, "host": "10.0.0.5"}}, {**good, "activity": {**server, "host": "--demo"}},
           {**good, "activity": {**server, "kind": "singleplayer"}}, {**good, "activity": None}, "x", None]
    mock.lists[secret] = {"invites": bad + [{**good, "name": "<b>"}]}
    rig.later(101)
    check("only invites to a real public server are shown", wait_for(lambda: service.state()["invites"])
          and service.state()["invites"] == [{"id": BOB, "name": "Player", "at": 1000,
                                              "activity": "Playing on mc.example.org · 1.21.4", "nickname": ""}], repr(service.state()["invites"]))
    check("it can be accepted", service.invitation("i1", BOB, 1000).activity.host == "mc.example.org")
    for args in (("i1", BOB, 999), ("i1", ALICE, 1000), ("i2", BOB, 1000), ("i1", None, None)):
        check(f"{args[0]} {str(args[1])[:3]} {args[2]} cannot", bool(raises(FriendsError, lambda a=args: service.invitation(*a))))
    check("not now hides it", service.dismiss_invite("i1", BOB, 1000)["invites"] == [])
    rig.later(101)
    time.sleep(0.1)
    check("and it stays hidden", service.state()["invites"] == [])
    mock.lists[secret] = {"invites": [{**good, "at": 1300}]}
    rig.later(101)
    check("a newer one shows", wait_for(lambda: [i["at"] for i in service.state()["invites"]] == [1300]))
    mock.fail = (503, b"{}")
    rig.later(friends.PRESENCE_TTL_SECONDS)
    check("a stale one is not offered", wait_for(lambda: service.state()["invites"] == [])
          and "over" in raises(FriendsError, lambda: service.invitation("i1", BOB, 1300)))
    mock.fail = None
    service.set_enabled("i1", False)
    service.set_enabled("i1", True)
    wait_for(lambda: service.state()["connected"])

    where = Activity("multiplayer", "1.21.4", "vanilla", host="Play.Example.net", port=25570)
    service.invite("i1", BOB, where)
    sent = next(p for _s, a, p in reversed(mock.calls) if a == "invite")
    check("inviting names one friend and the server", sent["id"] == BOB
          and (sent["activity"]["host"], sent["activity"]["port"]) == ("play.example.net", 25570))
    check("and shares it with nobody else", mock.syncs(secret)[-1]["activity"]["host"] is None)
    count = len(mock.calls)
    for host in ("192.168.1.9", "localhost", None):
        check(f"{host} is never sent", "can't reach" in raises(
            FriendsError, lambda h=host: service.invite("i1", BOB, Activity("multiplayer", host=h, port=25565))))
    check("nor a single-player world", bool(raises(FriendsError, lambda: service.invite(
        "i1", BOB, Activity("singleplayer", host="play.example.net", port=25565)))) and len(mock.calls) == count)
    service.stop()


def test_notes(mock: MockService, folder: Path) -> None:
    print("\nNicknames, favourites and mute\n")
    for text, expected in (("  Best   friend ", "Best friend"), ("Γιώργος ✨", "Γιώργος ✨"), ("a\u202eb\nc\x00", "ab c".replace(" ", "")),
                           ("x" * 100, "x" * 32), ("<b>hi</b>", "<b>hi</b>"), ("", ""), (None, ""), (5, ""), ("\u200b", "")):
        got = friends.clean_nickname(text)
        check(f"nickname {ascii(text)[:20]}", got == expected, ascii(got))
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("n1", "Nia")
    service.set_enabled("n1", True)
    wait_for(lambda: service.state()["connected"])
    secret, zoe = mock.known[-1], "c" * 64
    people = [{"id": BOB, "name": "Bob", "status": "online"}, {"id": zoe, "name": "Zoe", "status": "offline"}]
    mock.lists[secret] = {"friends": people}
    rig.later(101)
    wait_for(lambda: service.state()["friends"])
    calls = len(mock.calls)
    state = service.set_note("n1", zoe, friends.Note(friends.clean_nickname("Secret pal"), favourite=True))
    check("a favourite is first, whatever its status", [f["name"] for f in state["friends"]] == ["Zoe", "Bob"]
          and state["friends"][0]["nickname"] == "Secret pal" and state["friends"][0]["favourite"] and not state["friends"][1]["favourite"])
    check("nothing is sent for it", len(mock.calls) == calls)
    check("only for a friend", bool(raises(FriendsError, lambda: service.set_note("n1", ALICE, friends.Note("x")))))
    check("nor for another account", bool(raises(FriendsError, lambda: service.set_note("n2", zoe, friends.Note("x")))))
    check("it is saved", friends.load_profile(folder, "n1").notes == {zoe: friends.Note("Secret pal", True)})
    service.set_mode("n1", "away")
    wait_for(lambda: mock.syncs(secret)[-1]["status"] == "away")
    check("and never leaves this PC", "Secret pal" not in json.dumps([p for _s, _a, p in mock.calls]))
    check("nor shows in the repr", "Secret pal" not in repr(friends.load_profile(folder, "n1")))
    service.set_note("n1", zoe, friends.Note())
    check("an empty note is forgotten", friends.load_profile(folder, "n1").notes == {})
    service.set_note("n1", BOB, friends.Note("B", muted=True))
    service.remove("n1", BOB)
    check("removing a friend forgets the note", friends.load_profile(folder, "n1").notes == {})
    data = json.loads(friends.store_path(folder).read_text(encoding="utf-8"))
    data["accounts"]["n1"]["notes"] = {BOB: {"nickname": ["x"], "favourite": "yes"}, "../x": {"nickname": "x"}, zoe: {"nickname": "ok\n"}, ALICE: 5}
    friends.store_path(folder).write_text(json.dumps(data), encoding="utf-8")
    check("damaged notes are dropped one by one", friends.load_profile(folder, "n1").notes == {zoe: friends.Note("ok")})
    service.stop()


def test_mod_lists(mock: MockService, folder: Path) -> None:
    print("\nMods from a friend\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("m1", "Mia")
    service.set_enabled("m1", True)
    wait_for(lambda: service.state()["connected"])
    code = modshare.write(modshare.ModList("1.21.1", "fabric", "0.16.9", ("AbCd1234",)))
    good = {"id": BOB, "name": "Bob", "at": 5}
    mock.lists[mock.known[-1]] = {"mods": [good, {**good, "id": "x"}, {**good, "at": "5"}, {**good, "at": True}, {**good, "id": ALICE, "name": "<b>"}, None, 5]}
    rig.later(101)
    wait_for(lambda: service.state()["modLists"])
    check("only sound entries are shown", [(m["id"], m["name"]) for m in service.state()["modLists"]] == [(BOB, "Bob"), (ALICE, "Player")])
    service.send_mods("m1", BOB, code)
    check("sent as it is", next(p for _s, a, p in reversed(mock.calls) if a == "mods") == {"id": BOB, "list": code})
    count = len(mock.calls)
    check("anything else is not", bool(raises(FriendsError, lambda: service.send_mods("m1", BOB, "http://evil"))) and len(mock.calls) == count)
    real = mock.answer
    for reply, kind in (({"list": code}, None), ({"list": "http://evil"}, FriendsError), ({}, FriendsError), ({"list": 5}, FriendsError)):
        mock.answer = lambda s, a, r=reply: (200, json.dumps(r).encode()) if a == "takemods" else real(s, a)
        if kind:
            check(f"a list like {reply} is refused", bool(raises(kind, lambda: service.take_mods("m1", BOB))))
        else:
            check("taken", service.take_mods("m1", BOB) == code)
    mock.answer = lambda s, a: (200, json.dumps({"list": code}).encode()) if a == "takemods" else (503, b"{}") if a == "sync" else real(s, a)
    check("not lost when the refresh after it fails", service.take_mods("m1", BOB) == code)
    mock.answer = lambda s, a: (404, b'{"error":"not_found"}') if a == "mods" else real(s, a)
    check("an older service is explained", "Copy mod list" in raises(FriendsError, lambda: service.send_mods("m1", BOB, code)))
    mock.answer = real
    service.stop()


def test_online_notice(mock: MockService, folder: Path) -> None:
    print("\nA friend came online\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("o1", "Ola")
    service.set_enabled("o1", True)
    wait_for(lambda: service.state()["connected"])
    secret = mock.known[-1]

    def seen(status: str, wait: float = 700.0) -> list[str]:
        """Names told after Bob is next seen with ``status``."""
        before = len(rig.arrived)
        mock.lists[secret] = {"friends": [{"id": BOB, "name": "Bob", "status": status}]}
        rig.later(wait)
        wait_for(lambda: service._session.last_ok == rig.clock.now)  # Older news shows everyone offline.
        service.set_invite_sound("o1", True)  # Takes the same lock, so the round before is over.
        return rig.arrived[before:]

    check("off until asked for", service.state()["onlineNotice"] is False)
    seen("offline")
    check("nothing while off", seen("online") == [])
    service.set_online_notice("o1", True)
    check("someone already online is no news", seen("online") == [])
    seen("offline")
    check("offline to online is told once", seen("online") == ["Bob"] and seen("online") == [])
    seen("away")
    check("back from away is not", seen("online") == [])
    seen("offline")
    check("first seen away waits for online", seen("away") == [] and seen("online") == ["Bob"])
    seen("offline", 101)
    check("a shaky connection is told once", seen("online", 101) == [])
    service.set_note("o1", BOB, friends.Note("Bobby", muted=True))
    seen("offline")
    check("not for someone muted", seen("online") == [])
    service.set_note("o1", BOB, friends.Note("Bobby"))
    seen("offline")
    check("the nickname is used", seen("online") == ["Bobby"])
    service.set_mode("o1", "hidden")
    seen("offline")
    check("not while appearing offline", seen("online") == [])
    service.set_mode("o1", "auto")
    check("the choice is saved", friends.load_profile(folder, "o1").online_notice is True)
    service.stop()
    fresh = Rig(mock, folder)
    fresh.service.set_account("o1", "Ola")
    wait_for(lambda: fresh.service.state()["friends"])
    check("nothing when the launcher starts", fresh.arrived == [])
    fresh.service.stop()


def test_off_and_on(mock: MockService, folder: Path) -> None:
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("o9", "Ola")
    service.set_enabled("o9", True)
    service.set_online_notice("o9", True)
    wait_for(lambda: service.state()["connected"])
    mock.lists[mock.known[-1]] = {"friends": [{"id": BOB, "name": "Bob", "status": "offline"}]}
    rig.later(700)
    wait_for(lambda: bool(service.state()["friends"]))
    service.set_enabled("o9", False)
    mock.lists[mock.known[-1]] = {"friends": [{"id": BOB, "name": "Bob", "status": "online"}]}
    service.set_enabled("o9", True)
    wait_for(lambda: bool(service.state()["friends"]))
    check("turning Friends off and on tells nothing about who was online already", rig.arrived == [], repr(rig.arrived))
    service.stop()


def test_switching(mock: MockService, folder: Path) -> None:
    print("\nSwitching accounts\n")
    rig = Rig(mock, folder)
    service = rig.service
    service.set_account("u1", "Alice")
    service.set_enabled("u1", True)
    wait_for(lambda: service.state()["connected"])
    first = mock.known[0]
    mock.lists[first] = {"friends": [{"id": BOB, "name": "Bob", "status": "online"}]}

    mock.gate = threading.Event()
    mock.arrived.clear()
    rig.later(101)
    mock.arrived.wait(5)  # Alice's heartbeat is now in flight.
    started = time.monotonic()
    service.set_account(None)
    service.set_account("u2", "Bea")
    check("switching never waits for the network", time.monotonic() - started < 0.5)
    check("the old friends are gone at once", service.state()["friends"] == [] and service.state()["account"]["name"] == "Bea")
    mock.gate.set()
    mock.gate = None
    check("the old account says goodbye", wait_for(lambda: mock.syncs(first)[-1] == {"status": "offline"}))
    time.sleep(0.1)
    check("a late answer for the old account is dropped", service.state()["friends"] == [])
    check("Friends is off for the new account until it is turned on",
          not service.state()["enabled"] and len(mock.known) == 1)
    service.set_enabled("u2", True)
    check("the new account has its own identity", wait_for(lambda: service.state()["connected"])
          and len(mock.known) == 2 and service.state()["code"] == "MF-FGHJK-67890")
    second = mock.known[1]
    cut = len(mock.calls)
    service.set_account("u1", "Alice")
    check("switching back restores the first", wait_for(lambda: service.state()["friends"] != []))
    after = mock.calls[cut:]
    check("the goodbye goes out before the hello",
          after[0][0] == second and after[0][2] == {"status": "offline"} and after[1][0] == first, repr(after))
    count = len(mock.calls)
    service.set_account("u1", "Alicia")
    time.sleep(0.1)
    check("renewing the same login disturbs nothing", len(mock.calls) == count and service.state()["friends"] != [])
    for n in range(40):
        service.set_account("u1" if n % 2 else "u2", "X")
    check("rapid switching settles on the last account", wait_for(lambda: service.state()["connected"])
          and service.state()["account"]["uuid"] == "u1")
    time.sleep(0.2)
    check("and its last word is hello, not a late goodbye", mock.syncs(first)[-1]["status"] == "online"
          and mock.syncs(second)[-1]["status"] == "offline", repr(mock.syncs()[-3:]))
    check("only one background thread", sum(t.name == "maestro-friends" and t.is_alive() for t in threading.enumerate()) == 1)
    service.set_account(None)
    check("signing out leaves nothing behind", service.state()["account"] is None
          and wait_for(lambda: mock.syncs(first)[-1] == {"status": "offline"}))
    service.stop()


def test_offline(folder: Path) -> None:
    print("\nNo service at all\n")
    rig = Rig(None, folder)
    rig.service.set_account("u1", "Alice")
    check("an unset service is reported, not used", rig.service.state()["configured"] is False
          and "isn't set up" in raises(FriendsError, lambda: rig.service.set_enabled("u1", True)))
    rig.service.stop()
    friends.save_profile(folder, "u1", friends.Profile(enabled=True, secret=friends.new_secret()))
    rig = Rig(None, folder, "http://127.0.0.1:9")
    started = time.monotonic()
    rig.service.set_account("u1", "Alice")
    rig.service.refresh()
    state = rig.service.state()
    check("starting offline is instant", time.monotonic() - started < 0.5 and state["enabled"])
    check("and ends in a plain message", wait_for(lambda: "isn't affected" in rig.service.state()["message"], 8))
    started = time.monotonic()
    rig.service.stop()
    check("closing is never held up for long", time.monotonic() - started < 4)

    def broken(_state: dict) -> None:
        raise RuntimeError("page gone")

    service = FriendsService(lambda: folder, "http://127.0.0.1:9", lambda _u: 1 / 0, broken, tick=0.02)
    service.set_account("u1", "Alice")
    check("a broken page or activity source does not kill the thread",
          wait_for(lambda: service.state()["message"] != "", 8) and service._thread.is_alive())
    service.stop()


def test_boundaries() -> None:
    print("\nBoundaries\n")
    banned = {"webview", "tkinter", "customtkinter", "gui_web", "PyQt5", "PyQt6", "PySide6", "wx"}
    offenders = []
    for path in sorted((ROOT / "core").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            offenders += [f"{path.name}: {name}" for name in names if name.split(".")[0] in banned]
    check("no core module imports a GUI", not offenders, repr(offenders))
    probe = "import core.friends, sys; print(sorted(set(sys.modules) & {'webview','tkinter','gui_web','customtkinter'}))"
    result = subprocess.run([sys.executable, "-B", "-c", probe], cwd=ROOT, capture_output=True, text=True)
    check("importing core.friends loads no GUI", result.stdout.strip() == "[]", result.stdout + result.stderr)
    check("launch.py still refuses a hostile join", launch.join_options is servers.join_options)


class Recorder(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def main() -> int:
    recorder = Recorder()
    logging.getLogger("maestro").addHandler(recorder)
    logging.getLogger("maestro").setLevel(logging.DEBUG)
    test_addresses()
    test_untrusted()
    test_sharing()
    test_status_and_codes()
    test_gamepads()
    test_matching()
    secrets_seen: list[str] = []
    with tempfile.TemporaryDirectory(prefix="maestro-friends-") as name:
        root = Path(name)
        for part in ("log", "store", "service", "mishaps", "delete", "pace", "backoff", "invites", "notes", "modlists", "online", "switch", "offline"):
            (root / part).mkdir()
        test_log(root / "log")
        test_leaving(root / "log")
        test_connection(root / "log")
        test_store(root / "store")
        for test, part in ((lambda m, _f: test_http(m), "store"), (test_service, "service"), (test_mishaps, "mishaps"), (test_delete_and_switch, "delete"), (test_pace, "pace"), (test_backoff, "backoff"),
                           (test_invites, "invites"), (test_notes, "notes"), (test_mod_lists, "modlists"), (test_online_notice, "online"), (test_off_and_on, "online"), (test_switching, "switch")):
            mock = MockService()
            try:
                test(mock, root / part)
            finally:
                secrets_seen += [call[0] for call in mock.calls]
                mock.close()
        test_offline(root / "offline")
    test_boundaries()
    text = "\n".join(recorder.lines)
    check("nothing secret or personal was logged", bool(text) and not any(s and s in text for s in secrets_seen)
          and "mfs_" not in text and "example" not in text and BOB not in text, text[:200])
    print(f"\n{_passed} passed, {_failed} failed")
    print("FAILED" if _failed else "PASSED")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
