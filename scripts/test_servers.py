"""Saved servers, servers.dat import, Server List Ping and join flags.

Everything except the last two sections runs offline. The real-server ping is
skipped when there is no internet; the build_command section installs 1.16.5
and 1.21.1 into a throwaway game folder (set MAESTRO_TEST_GAME_DIR to reuse
one between runs) and never touches %APPDATA%/.minecraft.

    python scripts/test_servers.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import json
import os
import random
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.servers import (  # noqa: E402
    DEFAULT_PORT,
    MAX_PACKET_BYTES,
    ServerEntry,
    ServerError,
    ServerStatus,
    add_server,
    build_srv_query,
    flatten_chat,
    format_address,
    get_server,
    import_servers_dat,
    join_options,
    load_servers,
    lookup_srv,
    move_server,
    parse_address,
    parse_servers_dat,
    parse_srv_response,
    ping,
    ping_many,
    remove_server,
    save_servers,
    servers_path,
    supports_quick_play,
    update_server,
)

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


def raises_server_error(call) -> tuple[bool, str]:
    try:
        call()
    except ServerError as exc:
        return True, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"leaked {type(exc).__name__}: {exc}"
    return False, "nothing raised"


# --- addresses -------------------------------------------------------------


def test_addresses() -> None:
    print("\nAddresses\n")
    cases = {
        "play.example.com": ("play.example.com", 25565),
        "  play.example.com:25566 ": ("play.example.com", 25566),
        "192.168.1.20:1": ("192.168.1.20", 1),
        "[::1]:25570": ("::1", 25570),
        "[2001:db8::1]": ("2001:db8::1", 25565),
        "::1": ("::1", 25565),
        "2001:DB8::abcd": ("2001:db8::abcd", 25565),
        "localhost:65535": ("localhost", 65535),
    }
    for text, expected in cases.items():
        try:
            got = parse_address(text)
        except ServerError as exc:
            got = ("error", str(exc))
        check(f"parse_address({text!r}) == {expected}", got == expected, repr(got))

    for bad in ("", "   ", "host:", "host:0", "host:65536", "host:abc", "my server.com",
                "[::1", "[::1]x", "[not-v6]:25565", "a:b:c", "http://x.com", "x.com/path",
                "user@host", "a" * 300):
        ok, detail = raises_server_error(lambda b=bad: parse_address(b))
        check(f"parse_address({bad[:20]!r}) is refused with a ServerError", ok, detail)

    _, message = raises_server_error(lambda: parse_address("my server.com"))
    check("the refusal says what to do", "spaces" in message, message)

    check("format_address brackets IPv6", format_address("::1", 25565) == "[::1]:25565")
    check("format_address leaves names alone", format_address("a.b", 7) == "a.b:7")
    check(
        "an address survives format -> parse",
        parse_address(format_address("2001:db8::5", 1234)) == ("2001:db8::5", 1234),
    )


# --- join options ------------------------------------------------------------


def test_join_options() -> None:
    print("\nJoin options\n")
    for host in ("--demo", "-x", "--demo:25565"):
        try:
            parse_address(host)
            check(f"{host} is refused as an address", False)
        except ServerError as exc:
            check(f"{host} is refused as an address", "dash" in str(exc), str(exc))
    for version in ("1.8.9", "1.16.5", "1.19.4", "1.19.4-rc1", "1.7.10", "b1.7.3",
                    "rd-132211", "22w45a", "23w13a", ""):
        options = join_options(version, "mc.example.com", 25570)
        check(
            f"{version or '(empty)'} -> --server/--port",
            options == {"server": "mc.example.com", "port": "25570"},
            repr(options),
        )
    for version in ("1.20", "1.20.1", "1.20.4", "1.21.11", "26.2", "26.1-snapshot-1",
                    "1.20-pre1", "23w14a", "24w14potato", "25w45a"):
        options = join_options(version, "mc.example.com", 25570)
        check(
            f"{version} -> quickPlayMultiplayer",
            options == {"quickPlayMultiplayer": "mc.example.com:25570"},
            repr(options),
        )
    check(
        "an IPv6 host is bracketed for Quick Play",
        join_options("1.21.1", "::1", 25565) == {"quickPlayMultiplayer": "[::1]:25565"},
    )
    check(
        "an IPv6 host is left bare for --server",
        join_options("1.16.5", "::1", 25565) == {"server": "::1", "port": "25565"},
    )
    check("join_options is pure (same input, same output)",
          join_options("1.21.1", "a.b", 1) == join_options("1.21.1", "a.b", 1))
    check("supports_quick_play('26.2')", supports_quick_play("26.2"))
    ok, detail = raises_server_error(lambda: join_options("1.21.1", "bad host", 25565))
    check("join_options refuses a bad host", ok, detail)
    ok, detail = raises_server_error(lambda: join_options("1.21.1", "a.b", 0))
    check("join_options refuses a bad port", ok, detail)


# --- the store -----------------------------------------------------------------


def test_store(root: Path) -> None:
    print("\nSaved-server store\n")
    data = root / "store"
    check("a missing file is an empty list", load_servers(data) == [])

    first = add_server(data, "Friends", "play.example.com", 25565, "1.21.11", "fabric")
    second = add_server(data, "Local v6", "::1", 25570, "1.16.5", "vanilla")
    third = add_server(data, "Pack night", "10.0.0.5", 25565, "26.2", "pack:Better Night")
    check("ids are uuid4 hex", len(first.id) == 32 and first.id != second.id)
    loaded = load_servers(data)
    check("round trip keeps every entry, in order",
          [e.id for e in loaded] == [first.id, second.id, third.id])
    check("round trip keeps every field", loaded[1] == second, repr(loaded[1]))
    check("the address property brackets IPv6", loaded[1].address == "[::1]:25570")
    check("to_dict carries the address", loaded[0].to_dict()["address"] == "play.example.com:25565")
    check("the file is JSON with a format number",
          json.loads(servers_path(data).read_text(encoding="utf-8"))["format"] == 1)
    leftovers = [p.name for p in data.iterdir() if p.name != "servers.json"]
    check("an atomic save leaves no temp files behind", not leftovers, repr(leftovers))

    updated = update_server(data, second.id, name="Renamed", port="25571")
    check("update changes fields", updated.name == "Renamed" and updated.port == 25571)
    check("update persists", get_server(data, second.id).port == 25571)
    ok, detail = raises_server_error(lambda: update_server(data, second.id, port=70000))
    check("update validates", ok, detail)
    check("a refused update changes nothing", get_server(data, second.id).port == 25571)
    ok, detail = raises_server_error(lambda: update_server(data, second.id, id="x"))
    check("update refuses unknown fields", ok, detail)

    order = move_server(data, third.id, 0)
    check("move to the top", [e.id for e in order] == [third.id, first.id, second.id])
    order = move_server(data, third.id, 99)
    check("move past the end clamps", [e.id for e in order] == [first.id, second.id, third.id])
    order = move_server(data, first.id, -5)
    check("move before the start clamps", order[0].id == first.id)

    remove_server(data, second.id)
    check("remove", [e.id for e in load_servers(data)] == [first.id, third.id])
    ok, detail = raises_server_error(lambda: remove_server(data, second.id))
    check("removing twice is a plain error", ok and "no longer" in detail, detail)

    for label, kwargs in (
        ("an empty name", dict(name="  ", host="a.b", version="1.21.1")),
        ("a long name", dict(name="x" * 65, host="a.b", version="1.21.1")),
        ("a host with spaces", dict(name="n", host="a b", version="1.21.1")),
        ("an empty host", dict(name="n", host="", version="1.21.1")),
        ("port 0", dict(name="n", host="a.b", port=0, version="1.21.1")),
        ("port 65536", dict(name="n", host="a.b", port=65536, version="1.21.1")),
        ("no version", dict(name="n", host="a.b", version="")),
        ("an unknown variant", dict(name="n", host="a.b", version="1.21.1", variant="forge")),
        ("a pack with a path", dict(name="n", host="a.b", version="1.21.1", variant="pack:../x")),
        ("an empty pack", dict(name="n", host="a.b", version="1.21.1", variant="pack:")),
    ):
        ok, detail = raises_server_error(lambda k=kwargs: add_server(data, **k))
        check(f"add refuses {label}", ok, detail)
    check("refused adds change nothing", len(load_servers(data)) == 2)

    ok, detail = raises_server_error(
        lambda: save_servers(data, [first, first])
    )
    check("saving a duplicate id is refused", ok, detail)

    # A corrupt file is renamed aside, never deleted.
    corrupt = root / "corrupt"
    corrupt.mkdir()
    servers_path(corrupt).write_text("{ this is not json", encoding="utf-8")
    check("a corrupt file loads as empty", load_servers(corrupt) == [])
    aside = list(corrupt.glob("servers.json.corrupt-*"))
    check("the corrupt file was renamed aside", len(aside) == 1, repr(aside))
    check("and its contents kept", aside and aside[0].read_text(encoding="utf-8") == "{ this is not json")
    check("the original name is free again", not servers_path(corrupt).exists())
    add_server(corrupt, "Fresh", "a.b", version="1.21.1")
    check("a new list can be saved after a corrupt one", len(load_servers(corrupt)) == 1)

    servers_path(corrupt).write_bytes(b"\xff\xfe\x00garbage")
    check("binary garbage loads as empty", load_servers(corrupt) == [])
    check("and is also kept", len(list(corrupt.glob("servers.json.corrupt-*"))) == 2)

    servers_path(corrupt).write_text('{"servers": 5}', encoding="utf-8")
    check("the wrong shape loads as empty", load_servers(corrupt) == [])

    # One damaged entry: the rest still load, and a backup is kept.
    damaged = root / "damaged"
    damaged.mkdir()
    good = ServerEntry("Good", "a.b", 25565, "1.21.1", "vanilla")
    servers_path(damaged).write_text(json.dumps({"format": 1, "servers": [
        good.to_dict(),
        {"id": "nothex", "name": "Bad", "host": "x", "port": 1, "version": "1", "variant": "vanilla"},
        {"name": "Missing id"},
        "not even a dict",
    ]}), encoding="utf-8")
    loaded = load_servers(damaged)
    check("good entries survive a damaged one", [e.id for e in loaded] == [good.id], repr(loaded))
    check("a backup of the damaged file is kept",
          len(list(damaged.glob("servers.json.damaged-*"))) == 1)


# --- servers.dat --------------------------------------------------------------


def _nbt_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _named(tag: int, name: str, payload: bytes) -> bytes:
    return bytes([tag]) + _nbt_string(name) + payload


def _server_compound(name: str, ip: str, extra: bytes = b"") -> bytes:
    return (
        _named(8, "name", _nbt_string(name))
        + _named(8, "ip", _nbt_string(ip))
        + extra
        + b"\x00"
    )


def make_servers_dat(entries: list[bytes]) -> bytes:
    body = _named(9, "servers", bytes([10]) + struct.pack(">i", len(entries)) + b"".join(entries))
    return b"\x0a" + _nbt_string("") + body + b"\x00"


def test_servers_dat(root: Path) -> None:
    print("\nservers.dat\n")
    icon = _named(8, "icon", _nbt_string("iVBORw0KGgo="))
    flags = _named(1, "acceptTextures", b"\x01") + _named(1, "hidden", b"\x00")
    others = (
        _named(3, "someInt", struct.pack(">i", 7))
        + _named(4, "someLong", struct.pack(">q", 7))
        + _named(5, "someFloat", struct.pack(">f", 1.5))
        + _named(6, "someDouble", struct.pack(">d", 1.5))
        + _named(2, "someShort", struct.pack(">h", 7))
        + _named(7, "bytes", struct.pack(">i", 3) + b"abc")
        + _named(11, "ints", struct.pack(">i", 2) + struct.pack(">ii", 1, 2))
        + _named(12, "longs", struct.pack(">i", 1) + struct.pack(">q", 1))
        + _named(10, "nested", _named(9, "empty", b"\x00" + struct.pack(">i", 0)) + b"\x00")
    )
    data = make_servers_dat([
        _server_compound("Hypixel", "mc.hypixel.net", icon + flags),
        _server_compound("Home", "192.168.1.2:25570", others),
        _server_compound("V6", "[::1]:25566"),
        _server_compound("Ελληνικά", "example.org"),
        _server_compound("", "noname.example"),
        _server_compound("Broken", "bad host name"),
        b"\x08\x00\x04name\x00\x0bFun \xed\xa0\xbd\xed\xb8\x80!" + _named(8, "ip", _nbt_string("emoji.example")) + b"\x00",
        _server_compound("Empty ip", ""),
    ])
    path = root / "servers.dat"
    path.write_bytes(data)
    entries = import_servers_dat(path)
    expected = [
        ("Hypixel", "mc.hypixel.net:25565"),
        ("Home", "192.168.1.2:25570"),
        ("V6", "[::1]:25566"),
        ("Ελληνικά", "example.org:25565"),
        ("noname.example", "noname.example:25565"),
        ("Broken", "bad host name"),
        ("Fun \U0001f600!", "emoji.example:25565"),
    ]
    check("every server is read, with host:port", entries == expected, repr(entries))

    import gzip
    check("a gzipped servers.dat is read too", parse_servers_dat(gzip.compress(data)) == expected)
    check("an empty list is fine", parse_servers_dat(make_servers_dat([])) == [])

    malformed = {
        "empty file": b"",
        "wrong root tag": b"\x08" + _nbt_string("") + _nbt_string("x"),
        "unknown tag": b"\x0a" + _nbt_string("") + b"\x63" + _nbt_string("x"),
        "huge list length": b"\x0a" + _nbt_string("") + _named(9, "servers", b"\x0a" + struct.pack(">i", 0x7FFFFFFF)),
        "negative list length": b"\x0a" + _nbt_string("") + _named(9, "servers", b"\x0a" + struct.pack(">i", -1)),
        "huge byte array": b"\x0a" + _nbt_string("") + _named(7, "b", struct.pack(">i", 1 << 30)),
        "string past the end": b"\x0a" + _nbt_string("") + b"\x08" + struct.pack(">H", 500) + b"ab",
        "deep nesting": b"\x0a" + _nbt_string("") + (b"\x0a" + _nbt_string("n")) * 200,
        "list of end tags": b"\x0a" + _nbt_string("") + _named(9, "x", b"\x00" + struct.pack(">i", 5)),
        "bad gzip": b"\x1f\x8b" + b"\x00" * 20,
        "gzip damaged inside": gzip.compress(data)[:10] + b"\xff" + gzip.compress(data)[11:],
        "servers not a list": b"\x0a" + _nbt_string("") + _named(8, "servers", _nbt_string("x")) + b"\x00",
    }
    for label, blob in malformed.items():
        ok, detail = raises_server_error(lambda b=blob: parse_servers_dat(b))
        check(f"{label} is a ServerError", ok, detail)

    # Every truncation of a valid file must fail cleanly, never with a raw error.
    leaks = []
    for cut in range(len(data)):
        try:
            parse_servers_dat(data[:cut])
        except ServerError:
            continue
        except Exception as exc:  # noqa: BLE001
            leaks.append(f"{cut}: {type(exc).__name__}")
    check("every truncation fails as a ServerError", not leaks, ", ".join(leaks[:5]))

    rng = random.Random(1234)
    leaks = []
    for _ in range(2000):
        blob = bytearray(data)
        for _ in range(rng.randint(1, 6)):
            blob[rng.randrange(len(blob))] = rng.randrange(256)
        try:
            parse_servers_dat(bytes(blob))
        except ServerError:
            pass
        except Exception as exc:  # noqa: BLE001
            leaks.append(type(exc).__name__)
    check("2000 random corruptions never leak a raw error", not leaks, repr(set(leaks)))

    ok, detail = raises_server_error(lambda: import_servers_dat(root / "nope.dat"))
    check("a missing servers.dat is a plain error", ok, detail)


# --- chat flattening and DNS parsing ----------------------------------------


def test_text_and_dns() -> None:
    print("\nMOTD text and SRV parsing\n")
    check("§ codes are stripped", flatten_chat("§aHello §lWorld§r") == "Hello World")
    component = {"text": "§6Gold ", "extra": [{"text": "and ", "extra": ["§bblue"]}, {"text": "!"}]}
    check("extra is flattened recursively", flatten_chat(component) == "Gold and blue!",
          flatten_chat(component))
    check("a list component is joined", flatten_chat(["a", {"text": "b"}]) == "ab")
    check("translate is a fallback", flatten_chat({"translate": "menu.title"}) == "menu.title")
    deep: object = "x"
    for _ in range(500):
        deep = {"text": "", "extra": [deep]}
    check("absurd nesting does not crash", isinstance(flatten_chat(deep), str))

    query = build_srv_query("_minecraft._tcp.example.com", 0x1234)
    check("the SRV query names the record", b"\x0a_minecraft\x04_tcp\x07example\x03com\x00" in query)
    # A reply with one SRV answer, its name compressed to point at the question.
    question = query[12:]
    answer = (
        b"\xc0\x0c" + struct.pack(">HHIH", 33, 1, 300, 6 + 18)
        + struct.pack(">HHH", 5, 10, 25577)
        + b"\x04play\x07example\x03com\x00"
    )
    reply = struct.pack(">HHHHHH", 0x1234, 0x8180, 1, 1, 0, 0) + question + answer
    check("an SRV reply is parsed", parse_srv_response(reply, 0x1234) == [(5, 10, 25577, "play.example.com")],
          repr(parse_srv_response(reply, 0x1234)))
    for label, blob in (
        ("a short reply", reply[:8]),
        ("a cut answer", reply[:-5]),
        ("a pointer loop", reply[:12] + b"\xc0\x0c"),
        ("someone else's reply", reply),
    ):
        try:
            parse_srv_response(blob, 0x9999 if label == "someone else's reply" else 0x1234)
            ok = label == "a pointer loop"  # no questions/answers counted -> fine either way
        except ValueError:
            ok = True
        except Exception:  # noqa: BLE001
            ok = False
        check(f"{label} raises ValueError or is ignored", ok)
    check("an IP literal is never SRV-looked-up", lookup_srv("127.0.0.1") is None)
    check("an invalid name gives None, not an error", lookup_srv("bad..name") is None)


# --- Server List Ping ---------------------------------------------------------


def _varint(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _read_varint(sock: socket.socket) -> int:
    result = 0
    for index in range(5):
        byte = sock.recv(1)
        if not byte:
            raise ConnectionError("closed")
        result |= (byte[0] & 0x7F) << (7 * index)
        if not byte[0] & 0x80:
            return result
    raise ValueError("varint too long")


def _read_packet(sock: socket.socket) -> bytes:
    length = _read_varint(sock)
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


STATUS = {
    "version": {"name": "§aPaper 1.21.1", "protocol": 767},
    "players": {"max": 20, "online": 3, "sample": []},
    "description": {"text": "§6Welcome ", "extra": [{"text": "to the "}, {"text": "§lserver"}]},
    "favicon": "data:image/png;base64,iVBORw0KGgo=",
}


class FakeServer:
    """A tiny Minecraft status server on 127.0.0.1 (or ::1) with bad modes."""

    def __init__(self, mode: str, family: int = socket.AF_INET) -> None:
        self.mode = mode
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("::1" if family == socket.AF_INET6 else "127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.handshakes: list[bytes] = []
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        client.settimeout(5)
        try:
            with client:
                if self.mode == "slow":
                    self._stop.wait(5)
                    return
                if self.mode == "refuse-mid":
                    return
                self.handshakes.append(_read_packet(client))
                _read_packet(client)  # status request
                if self.mode == "garbage":
                    client.sendall(b"\x05\x00\x00garbage that is not a packet")
                    return
                if self.mode == "oversized":
                    client.sendall(_varint(MAX_PACKET_BYTES + 1) + b"\x00")
                    return
                if self.mode == "badvarint":
                    client.sendall(b"\xff\xff\xff\xff\xff\xff")
                    return
                if self.mode == "legacy":
                    client.sendall(b"\xff\x00\x10")
                    return
                if self.mode == "badjson":
                    payload = _varint(0) + _varint(9) + b"{not json"
                    client.sendall(_varint(len(payload)) + payload)
                    return
                body = json.dumps(STATUS).encode("utf-8")
                if self.mode == "nested":
                    body = b"[" * 100_000
                if self.mode == "wall of text":
                    body = json.dumps({"description": "A" * 500_000, "version": {"name": "B" * 500_000}}).encode()
                if self.mode == "length 255":
                    body += b" " * ((127 - len(body) - 3) % 128)
                payload = _varint(0) + _varint(len(body)) + body
                client.sendall(_varint(len(payload)) + payload)
                if self.mode == "nopong":
                    return
                ping_packet = _read_packet(client)
                client.sendall(_varint(len(ping_packet)) + ping_packet)
        except (OSError, ValueError, ConnectionError):
            return

    def close(self) -> None:
        self._stop.set()
        self.sock.close()


def test_ping() -> None:
    print("\nServer List Ping (local fake server)\n")
    server = FakeServer("length 255")
    try:
        status = ping("127.0.0.1", server.port, timeout=3.0)
        check("an answer whose length starts with 0xFF is not taken for a very old server",
              status.online, repr(status.error))
    finally:
        server.close()
    server = FakeServer("normal")
    try:
        status = ping("127.0.0.1", server.port, timeout=3.0)
        check("a normal server is online", status.online, repr(status.error))
        check("players are read", (status.players_online, status.players_max) == (3, 20))
        check("the MOTD is flattened plain text", status.motd == "Welcome to the server", repr(status.motd))
        check("the version name is plain text", status.version_name == "Paper 1.21.1")
        check("the protocol is read", status.protocol == 767)
        check("latency is measured", isinstance(status.latency_ms, int) and status.latency_ms >= 0)
        check("the favicon is a data URL", status.favicon == STATUS["favicon"])
        check("no error", status.error is None)
        check("to_dict is JSON-ready", json.loads(json.dumps(status.to_dict()))["online"] is True)
        handshake = server.handshakes[0] if server.handshakes else b""
        check("the handshake asks for status (next state 1)", handshake.endswith(b"\x01"))
        check("the handshake carries the port", struct.pack(">H", server.port) in handshake)

        odd = ping_many([("a" * 64 + ".example", 25565), ("127.0.0.1", server.port)])
        check("an address no name can have does not stop the others",
              not odd[0].online and bool(odd[0].error) and odd[1].online, repr(odd))
        results = ping_many([("127.0.0.1", server.port)] * 12 + [("bad host", 1)], max_workers=8)
        check("ping_many keeps order and pings all", len(results) == 13
              and all(r.online for r in results[:12]))
        check("ping_many reports a bad address instead of stopping",
              not results[12].online and bool(results[12].error))
        entry = ServerEntry("Fake", "127.0.0.1", server.port, "1.21.1")
        check("ping_many accepts saved entries", ping_many([entry])[0].online)
        check("ping_many of nothing is nothing", ping_many([]) == [])
        hostile = FakeServer("nested")
        try:
            both = [s.online for s in ping_many([("127.0.0.1", hostile.port), ("127.0.0.1", server.port)])]
        except Exception as exc:  # noqa: BLE001
            both = type(exc).__name__
        finally:
            hostile.close()
        check("a server answering with endlessly nested JSON cannot spoil the others", both == [False, True], str(both))
        loud = FakeServer("wall of text")
        try:
            status = ping("127.0.0.1", loud.port, timeout=3.0)
        finally:
            loud.close()
        check("a wall of text is cut short", status.online and 0 < len(status.motd) <= 1000 and 0 < len(status.version_name) <= 100,
              f"{len(status.motd)} {len(status.version_name)}")
    finally:
        server.close()

    for mode, label in (
        ("garbage", "garbage"),
        ("oversized", "an oversized length"),
        ("badvarint", "a runaway VarInt"),
        ("badjson", "broken JSON"),
        ("refuse-mid", "hanging up at once"),
    ):
        server = FakeServer(mode)
        try:
            started = time.monotonic()
            status = ping("127.0.0.1", server.port, timeout=3.0)
            elapsed = time.monotonic() - started
            check(f"{label}: offline with a plain error", not status.online and bool(status.error),
                  repr(status))
            check(f"{label}: answers quickly", elapsed < 3.5, f"{elapsed:.1f}s")
        finally:
            server.close()

    server = FakeServer("legacy")
    try:
        status = ping("127.0.0.1", server.port, timeout=3.0)
        check("a very old server is explained", "very old" in (status.error or ""), repr(status.error))
    finally:
        server.close()

    server = FakeServer("nopong")
    try:
        status = ping("127.0.0.1", server.port, timeout=3.0)
        check("a server that skips the pong is still online", status.online and status.error is None,
              repr(status))
        check("and still has a latency", status.latency_ms is not None)
    finally:
        server.close()

    server = FakeServer("slow")
    try:
        started = time.monotonic()
        status = ping("127.0.0.1", server.port, timeout=1.0)
        elapsed = time.monotonic() - started
        check("a silent server times out", not status.online and "in time" in (status.error or ""),
              repr(status.error))
        check("the timeout is respected", elapsed < 2.0, f"{elapsed:.1f}s")
    finally:
        server.close()

    # Nothing listening.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    status = ping("127.0.0.1", closed_port, timeout=2.0)
    check("a closed port is offline with a plain error", not status.online and bool(status.error),
          repr(status.error))

    status = ping("does-not-exist.invalid", 25565, timeout=3.0)
    check("an unknown host name is explained",
          not status.online and "Couldn't find" in (status.error or ""), repr(status.error))

    ok, detail = raises_server_error(lambda: ping("bad host", 1))
    check("an invalid address is a ServerError", ok, detail)

    if socket.has_ipv6:
        try:
            server = FakeServer("normal", socket.AF_INET6)
        except OSError:
            print("  SKIP  IPv6 loopback is not available here")
        else:
            try:
                status = ping("::1", server.port, timeout=3.0)
                check("IPv6 ping works", status.online, repr(status.error))
                status = ping(*parse_address(f"[::1]:{server.port}"), timeout=3.0)
                check("a bracketed IPv6 address pings", status.online, repr(status.error))
            finally:
                server.close()


def test_real_ping() -> None:
    print("\nReal server (skipped when offline)\n")
    try:
        socket.getaddrinfo("mc.hypixel.net", 25565)
    except OSError:
        print("  SKIP  no internet / DNS")
        return
    status = ping("mc.hypixel.net", timeout=5.0)
    if not status.online:
        print(f"  SKIP  mc.hypixel.net did not answer: {status.error}")
        return
    check("mc.hypixel.net is online", status.online)
    check("it reports players", isinstance(status.players_online, int))
    check("it has a MOTD", bool(status.motd))
    check("the MOTD has no § codes", "§" not in status.motd)
    print(f"        {status.players_online}/{status.players_max} players, "
          f"{status.latency_ms} ms, {status.version_name!r}")
    target = lookup_srv("hypixel.net")
    print(f"        SRV for hypixel.net: {target}")
    check("an SRV lookup returns a target or None without raising",
          target is None or (isinstance(target[0], str) and isinstance(target[1], int)))


# --- build_command with real installs ------------------------------------------


DUMMY_USERNAME = "MaestroTester"
DUMMY_UUID = "00000000-0000-0000-0000-000000000000"
DUMMY_TOKEN = "dummy-access-token-not-a-real-credential"


def _game_directory() -> Path:
    override = os.environ.get("MAESTRO_TEST_GAME_DIR")
    folder = Path(override) if override else Path(tempfile.gettempdir()) / "maestro-test-servers-game"
    appdata = Path(os.environ.get("APPDATA", "")) / ".minecraft"
    if appdata.exists() and folder.resolve() == appdata.resolve():
        raise SystemExit("Refusing to use the real .minecraft folder for tests.")
    return folder


def _write_profile(directory: Path, profile: str, parent: str) -> None:
    folder = directory / "versions" / profile
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{profile}.json").write_text(json.dumps({
        "id": profile,
        "inheritsFrom": parent,
        "type": "release",
        "mainClass": "net.minecraft.client.main.Main",
        "arguments": {"game": [], "jvm": []},
        "libraries": [],
    }), encoding="utf-8")


def test_build_command() -> None:
    print("\nbuild_command with join\n")
    from core.installer import InstallError, install_version
    from core.launch import LaunchError, build_command, minecraft_version_of, redact

    directory = _game_directory()
    for version in ("1.16.5", "1.21.1"):
        print(f"  installing {version} into {directory} (reused if already there) ...")
        try:
            install_version(version, directory)
        except InstallError as exc:
            check(f"{version} installs", False, str(exc))
            return

    def build(version: str, join=None) -> list[str]:
        return build_command(version, directory, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN, join=join)

    old_base = build("1.16.5")
    old_join = build("1.16.5", ("mc.example.com", 25570))
    check("1.16.5 gets --server mc.example.com --port 25570",
          old_join[-4:] == ["--server", "mc.example.com", "--port", "25570"], repr(old_join[-6:]))
    check("1.16.5 join only appends those four", old_join[:-4] == old_base)
    check("1.16.5 has no quick play flag", not any("quickPlay" in a for a in old_join))
    check("1.16.5 without join is unchanged", build("1.16.5") == old_base)
    check("1.16.5 without join has no --server", "--server" not in old_base)

    new_base = build("1.21.1")
    new_join = build("1.21.1", ("mc.example.com", 25570))
    check("1.21.1 gets --quickPlayMultiplayer mc.example.com:25570",
          "--quickPlayMultiplayer" in new_join
          and new_join[new_join.index("--quickPlayMultiplayer") + 1] == "mc.example.com:25570")
    check("1.21.1 has no --server", "--server" not in new_join)
    stripped = list(new_join)
    index = stripped.index("--quickPlayMultiplayer")
    del stripped[index:index + 2]
    check("1.21.1 join adds only the quick play pair", stripped == new_base)
    check("1.21.1 without join is unchanged and has no quick play",
          build("1.21.1") == new_base and not any("quickPlay" in a for a in new_base))
    check("no unresolved quick play placeholders",
          not any("{quickPlay" in a for a in new_join), repr([a for a in new_join if "{" in a]))

    v6 = build("1.21.1", ("::1", 25565))
    check("IPv6 is bracketed in the command",
          v6[v6.index("--quickPlayMultiplayer") + 1] == "[::1]:25565")

    from core.launch import can_open_world

    def world(version: str, name: str, join=None) -> list[str]:
        return build_command(version, directory, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN, world=name, join=join)

    opened = world("1.21.1", "My World (1)")
    index = opened.index("--quickPlaySingleplayer")
    check("a world opens by its folder name", opened[index + 1] == "My World (1)")
    del opened[index:index + 2]
    check("a world adds only that", opened == new_base)
    check("which worlds can be opened",
          can_open_world("1.21.1", directory, "World") and not can_open_world("1.16.5", directory, "World")
          and not can_open_world("1.21.1", directory, "--demo") and not can_open_world("1.21.1", directory, ""))
    for label, arguments in (("before 1.20", ("1.16.5", "World")), ("with a server", ("1.21.1", "World", ("a.b", 1)))):
        try:
            world(*arguments)
            check(f"no world {label}", False, "nothing raised")
        except LaunchError:
            check(f"no world {label}", True)

    # Profiles that inherit from a vanilla version use its join style.
    _write_profile(directory, "test-fabric-1.16.5", "1.16.5")
    _write_profile(directory, "test-fabric-1.16.5-optimized", "test-fabric-1.16.5")
    _write_profile(directory, "test-fabric-1.21.1", "1.21.1")
    check("profile chains resolve to vanilla",
          minecraft_version_of("test-fabric-1.16.5-optimized", directory) == "1.16.5")
    chained = build("test-fabric-1.16.5-optimized", ("a.b", 1))
    check("a 2-level 1.16.5 profile uses --server", chained[-4:] == ["--server", "a.b", "--port", "1"],
          repr(chained[-4:]))
    modern = build("test-fabric-1.21.1", ("a.b", 1))
    check("a 1.21.1 profile uses quick play",
          "--quickPlayMultiplayer" in modern and "--server" not in modern)

    for label, join in (("a bad host", ("bad host", 1)), ("a bad port", ("a.b", 0)),
                        ("a malformed join", ("only-one",))):
        try:
            build("1.21.1", join)
            check(f"{label} raises LaunchError", False, "nothing raised")
        except LaunchError as exc:
            check(f"{label} raises LaunchError", True)
            check(f"{label}: the message is plain and token-free",
                  DUMMY_TOKEN not in str(exc) and "join" in str(exc), str(exc))
        except Exception as exc:  # noqa: BLE001
            check(f"{label} raises LaunchError", False, f"leaked {type(exc).__name__}")

    printable = " ".join(redact(new_join, DUMMY_TOKEN))
    check("the token never reaches a printable command", DUMMY_TOKEN not in printable)


def main() -> int:
    print("MaestroLauncher servers test")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_addresses()
        test_join_options()
        test_store(root)
        test_servers_dat(root)
        test_text_and_dns()
        test_ping()
    test_real_ping()
    test_build_command()

    check("core.servers does not import GUI code",
          not any(name.startswith(("gui_web", "webview")) for name in sys.modules))

    print(f"\n  {_passed} passed, {_failed} failed")
    if _failed:
        print("\nFAILED")
        return 1
    print("\nServers PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
