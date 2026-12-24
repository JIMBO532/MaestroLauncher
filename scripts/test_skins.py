"""Skin test (core/skins.py): PNG validation, profile parsing, upload over a
local fake HTTP server, 401 -> refresh -> retry, 429/offline messages, cache.

Fake tokens only; no real Minecraft server is contacted.

    python scripts/test_skins.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import threading
import zlib
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from core import skins  # noqa: E402
from core.auth import AuthError, AuthOffline  # noqa: E402
from core.skins import (  # noqa: E402
    InvalidSkin,
    SkinAuthExpired,
    SkinError,
    SkinOffline,
    SkinRateLimited,
)

SCRATCH = Path(os.environ.get(
    "MAESTRO_TEST_TMP",
    r"C:\Users\jimel\AppData\Local\Temp\claude\s\020584546687\scratchpad",
))
if not SCRATCH.is_dir():
    SCRATCH = Path(tempfile.gettempdir())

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


def make_png(width: int, height: int, pad: int = 0) -> bytes:
    """A real RGBA PNG built with zlib + struct. ``pad`` adds a junk chunk."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes([200, 100, 50, 255]) * width for _ in range(height))
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw))
    if pad:
        out += chunk(b"tEXt", b"x" * pad)
    return out + chunk(b"IEND", b"")


PROFILE_JSON = {
    "id": "069a79f444e94726a5befca90e38aaf5",
    "name": "Notch",
    "skins": [
        {"id": "s1", "state": "INACTIVE", "url": "http://textures.minecraft.net/texture/old", "variant": "CLASSIC"},
        {"id": "s2", "state": "ACTIVE", "url": "http://textures.minecraft.net/texture/abc", "variant": "SLIM"},
    ],
    "capes": [
        {"id": "c1", "state": "ACTIVE", "url": "http://textures.minecraft.net/texture/cape", "alias": "Migrator"},
    ],
}


def raises(fn, kind):
    try:
        fn()
    except kind as exc:
        return exc
    except Exception as exc:  # noqa: BLE001
        print(f"        (raised {type(exc).__name__}: {exc})")
        return None
    return None


def test_validation(root: Path) -> None:
    print("PNG validation")
    check("64x64 accepted", skins.validate_skin_png(make_png(64, 64)) == (64, 64))
    check("64x32 accepted", skins.validate_skin_png(make_png(64, 32)) == (64, 32))
    path = root / "skin.png"
    path.write_bytes(make_png(64, 64))
    check("a path is accepted", skins.validate_skin_png(path) == (64, 64))
    check("a str path is accepted", skins.validate_skin_png(str(path)) == (64, 64))
    e = raises(lambda: skins.validate_skin_png(make_png(128, 128)), InvalidSkin)
    check("128x128 refused with the size in the message", e is not None and "128x128" in str(e))
    e = raises(lambda: skins.validate_skin_png(b"GIF89a" + b"\0" * 100), InvalidSkin)
    check("a non-PNG refused", e is not None and "not a PNG" in str(e))
    check("a truncated PNG refused", raises(lambda: skins.validate_skin_png(make_png(64, 64)[:20]), InvalidSkin) is not None)
    bad_hdr = bytearray(make_png(64, 64))
    bad_hdr[12:16] = b"IDAT"
    check("a PNG without IHDR first refused", raises(lambda: skins.validate_skin_png(bytes(bad_hdr)), InvalidSkin) is not None)
    big = make_png(64, 64, pad=300 * 1024)
    e = raises(lambda: skins.validate_skin_png(big), InvalidSkin)
    check("an oversize file refused", e is not None and "too big" in str(e))
    (root / "big.png").write_bytes(big)
    check("an oversize path refused", raises(lambda: skins.validate_skin_png(root / "big.png"), InvalidSkin) is not None)
    check("a missing path refused", raises(lambda: skins.validate_skin_png(root / "nope.png"), InvalidSkin) is not None)
    check("InvalidSkin is an AuthError (GUI catches one family)", issubclass(InvalidSkin, AuthError))


def test_profile() -> None:
    print("Profile parsing")
    p = skins.parse_profile(PROFILE_JSON)
    check("name and uuid", p.name == "Notch" and p.uuid == PROFILE_JSON["id"])
    check("two skins, one cape", len(p.skins) == 2 and len(p.capes) == 1)
    check("active skin url", p.active_skin_url == "http://textures.minecraft.net/texture/abc")
    check("active variant", p.active_variant == "SLIM")
    check("active cape url", p.active_cape_url == "http://textures.minecraft.net/texture/cape")
    bare = skins.parse_profile({"id": "x", "name": "y"})
    check("no skins -> Nones", bare.active_skin_url is None and bare.active_cape_url is None and bare.skins == ())
    check("garbage refused", raises(lambda: skins.parse_profile({"name": "y"}), SkinError) is not None)


class FakeMinecraft(BaseHTTPRequestHandler):
    """Stands in for api.minecraftservices.com."""

    script: list[int] = []  # status codes to answer POSTs with, in order
    requests_seen: list[dict] = []

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, code: int, body: dict | None) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        FakeMinecraft.requests_seen.append({"method": "GET", "auth": self.headers.get("Authorization")})
        if self.headers.get("Authorization") != "Bearer fake-good":
            self._send(401, None)
        else:
            self._send(200, PROFILE_JSON)

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        FakeMinecraft.requests_seen.append({
            "method": "POST", "path": self.path, "auth": self.headers.get("Authorization"),
            "content_type": self.headers.get("Content-Type"), "body": body,
        })
        code = FakeMinecraft.script.pop(0) if FakeMinecraft.script else 200
        if code == 200 and self.headers.get("Authorization") != "Bearer fake-good":
            code = 401
        self._send(code, PROFILE_JSON if code == 200 else {"errorMessage": "x"})


def parse_multipart(content_type: str, body: bytes) -> dict:
    msg = BytesParser(policy=email_policy).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body
    )
    parts = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        parts[name] = {
            "filename": part.get_filename(),
            "type": part.get_content_type(),
            "data": part.get_payload(decode=True),
        }
    return parts


def test_upload() -> None:
    print("Upload")
    server = HTTPServer(("127.0.0.1", 0), FakeMinecraft)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    orig = (skins.PROFILE_URL, skins.SKINS_URL)
    skins.PROFILE_URL, skins.SKINS_URL = base + "/minecraft/profile", base + "/minecraft/profile/skins"
    png = make_png(64, 64)
    try:
        p = skins.get_profile("fake-good")
        check("get_profile over HTTP", p.name == "Notch" and p.active_variant == "SLIM")
        e = raises(lambda: skins.get_profile("fake-stale"), SkinAuthExpired)
        check("get_profile 401 -> SkinAuthExpired", e is not None and "fake-stale" not in str(e))

        FakeMinecraft.requests_seen.clear()
        result = skins.upload_skin("fake-good", png, "slim")
        req = FakeMinecraft.requests_seen[-1]
        check("POST to /minecraft/profile/skins", req["method"] == "POST" and req["path"] == "/minecraft/profile/skins")
        check("bearer token sent", req["auth"] == "Bearer fake-good")
        check("multipart/form-data", req["content_type"].startswith("multipart/form-data; boundary="))
        parts = parse_multipart(req["content_type"], req["body"])
        check("variant field = slim", parts.get("variant", {}).get("data") == b"slim", repr(parts.keys()))
        f = parts.get("file", {})
        check("file part is image/png with the bytes", f.get("type") == "image/png" and f.get("data") == png and f.get("filename"))
        check("the updated profile comes back", result is not None and result.name == "Notch")

        check("a bad variant is refused before sending",
              raises(lambda: skins.upload_skin("fake-good", png, "wide"), InvalidSkin) is not None)
        n = len(FakeMinecraft.requests_seen)
        check("a bad PNG is refused before sending",
              raises(lambda: skins.upload_skin("fake-good", make_png(32, 32)), InvalidSkin) is not None
              and len(FakeMinecraft.requests_seen) == n)

        # 401 -> exactly one refresh -> retry.
        FakeMinecraft.requests_seen.clear()
        refreshes: list[int] = []

        def refresh_fn() -> str:
            refreshes.append(1)
            return "fake-good"

        r = skins.upload_skin_with_refresh(lambda: "fake-stale", refresh_fn, png, "classic")
        check("401 then success after one refresh",
              r is not None and len(refreshes) == 1 and len(FakeMinecraft.requests_seen) == 2)
        check("the retry used the new token", FakeMinecraft.requests_seen[-1]["auth"] == "Bearer fake-good")

        FakeMinecraft.requests_seen.clear()
        refreshes.clear()
        e = raises(lambda: skins.upload_skin_with_refresh(lambda: "fake-stale", lambda: (refreshes.append(1), "fake-still-stale")[1], png), SkinAuthExpired)
        check("a second 401 gives up (only one retry)",
              e is not None and len(refreshes) == 1 and len(FakeMinecraft.requests_seen) == 2)

        FakeMinecraft.requests_seen.clear()
        r = skins.upload_skin_with_refresh(lambda: "fake-good", lambda: (_ for _ in ()).throw(AssertionError("no")), png)
        check("no refresh when the first try works", r is not None and len(FakeMinecraft.requests_seen) == 1)

        class Portal:
            status_code, content, text = 200, b"<html>", "<html>Sign in to this Wi-Fi"
            headers = {"Content-Type": "text/html; charset=utf-8"}
            ok = True

            def json(self):
                raise ValueError("not JSON")

        with patch.object(skins.requests, "request", lambda *_a, **_k: Portal()), \
                patch.object(skins.requests, "post", lambda *_a, **_k: Portal()):
            check("a Wi-Fi sign in page is not an uploaded skin",
                  raises(lambda: skins.upload_skin("fake-good", png, "slim"), skins.SkinOffline) is not None)

        for code, kind, words in (
            (429, SkinRateLimited, "Wait a minute"),
            (400, InvalidSkin, "rejected that skin"),
            (503, SkinError, "Try again in a few minutes"),
        ):
            FakeMinecraft.script = [code]
            e = raises(lambda: skins.upload_skin("fake-good", png), kind)
            check(f"{code} -> {kind.__name__} ({words!r})", e is not None and words in str(e), str(e))
        FakeMinecraft.script = []
    finally:
        skins.PROFILE_URL, skins.SKINS_URL = orig
        server.shutdown()
        server.server_close()

    # Offline: nothing listening / timeout.
    orig_request = requests.request
    try:
        for exc_type in (requests.ConnectionError, requests.Timeout):
            def boom(*a, _e=exc_type, **k):
                raise _e("down")
            requests.request = boom
            e = raises(lambda: skins.upload_skin("fake-good", png), SkinOffline)
            check(f"{exc_type.__name__} -> SkinOffline", e is not None and "offline" in str(e) and isinstance(e, AuthOffline))
    finally:
        requests.request = orig_request


class FakeResponse:
    def __init__(self, status: int, content: bytes) -> None:
        self.status_code = status
        self.content = content
        self.headers: dict = {}

    def json(self) -> dict:
        return json.loads(self.content)


def test_cache(root: Path) -> None:
    print("Skin cache")
    cache = root / "skins"
    uuid = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
    url = "http://textures.minecraft.net/texture/abc"
    png = make_png(64, 64)
    calls: list[str] = []
    orig_request = requests.request

    def fake(method, u, **k):
        calls.append(u)
        return FakeResponse(200, png)

    try:
        check("nothing cached yet", skins.load_cached_skin(cache, uuid) is None)
        requests.request = fake
        data = skins.fetch_skin_png(url, cache, uuid)
        check("downloaded", data == png and len(calls) == 1)
        check("over https", calls[0].startswith("https://textures.minecraft.net/"))
        check("cached on disk", skins.load_cached_skin(cache, uuid) == png)
        check("no temp files left", not list(cache.glob(".*.tmp")))
        skins.fetch_skin_png(url, cache, uuid)
        check("same URL served from cache, no download", len(calls) == 1)

        def offline(*a, **k):
            raise requests.ConnectionError("down")
        requests.request = offline
        check("offline with a cache returns the cached skin",
              skins.fetch_skin_png(url + "new", cache, uuid) == png)
        check("offline, only the new picture will do -> SkinOffline, not the old copy",
              raises(lambda: skins.fetch_skin_png(url + "new", cache, uuid, offline_copy=False), SkinOffline) is not None)
        check("offline with no cache -> SkinOffline",
              raises(lambda: skins.fetch_skin_png(url, cache, "11111111-0000-0000-0000-000000000000"), SkinOffline) is not None)

        requests.request = lambda *a, **k: FakeResponse(200, b"<html>not a png</html>")
        check("a non-PNG download is refused",
              raises(lambda: skins.fetch_skin_png(url + "x", root / "c2", uuid), InvalidSkin) is not None)
        check("and not cached", skins.load_cached_skin(root / "c2", uuid) is None)
        check("non-Minecraft hosts are refused",
              raises(lambda: skins.fetch_skin_png("https://evil.example/x.png", cache, uuid), SkinError) is not None)
        check("lookalike hosts are refused",
              raises(lambda: skins.fetch_skin_png("https://evilminecraft.net/x.png", cache, uuid), SkinError) is not None)
        (cache / "069a79f444e94726a5befca90e38aaf5.png").write_bytes(b"corrupt")
        check("a corrupt cache file reads as None", skins.load_cached_skin(cache, uuid) is None)
    finally:
        requests.request = orig_request


def test_capes(root: Path) -> None:
    print("Capes")
    uuid = "069A79F4-44E9-4726-A5BE-FCA90E38AAF5"
    token = "fake-cape-login"
    url = "https://textures.minecraft.net/texture/second"
    cape = skins.Cape("second", url, "Second", "INACTIVE")
    profile = {**PROFILE_JSON, "capes": [*PROFILE_JSON["capes"], vars(cape)]}
    loaded = FakeResponse(200, json.dumps(profile).encode())
    empty = FakeResponse(204, b"")
    other = FakeResponse(200, b'{"id":"other"}')

    def safe(error):
        return error is not None and token not in str(error) and token not in repr(error)

    portal = FakeResponse(200, b"<html>Sign in to this Wi-Fi")
    portal.headers = {"Content-Type": "text/html"}
    with patch.object(requests, "request", side_effect=[loaded, portal]):
        check("a Wi-Fi sign in page did not change the cape",
              raises(lambda: skins.set_cape(token, uuid, cape.id), skins.SkinOffline) is not None)
    with patch.object(requests, "request", side_effect=[loaded, loaded]) as send:
        result = skins.set_cape(token, uuid, cape.id)
        call = send.call_args
        check("PUT to the active cape endpoint", call.args == (
            "PUT", "https://api.minecraftservices.com/minecraft/profile/capes/active"))
        check("cape JSON and bearer header", call.kwargs["json"] == {"capeId": cape.id}
              and call.kwargs["headers"]["Authorization"] == "Bearer " + token)
        check("full profile returned", result == skins.parse_profile(profile))
    with patch.object(requests, "request", side_effect=[loaded, empty]) as send:
        check("204 means no profile", skins.set_cape(token, uuid, None) is None)
        call = send.call_args
        check("DELETE without a body", call.args == ("DELETE", skins.CAPES_URL)
              and "json" not in call.kwargs and "data" not in call.kwargs)
    with patch.object(requests, "request", side_effect=[loaded, other]):
        check("different profile in response discarded", skins.set_cape(token, uuid, None) is None)
    for who, desired in (("other", None), (uuid, "unowned")):
        with patch.object(requests, "request", return_value=loaded) as send:
            error = raises(lambda: skins.set_cape(token, who, desired), skins.CapeError)
            check("wrong account or unowned cape sends no change", safe(error) and send.call_count == 1)
    with patch.object(requests, "request", return_value=loaded) as send:
        check("already active", skins.set_cape(token, uuid, "c1") is not None and send.call_count == 1)
    stale = FakeResponse(401, b"")
    for second in (loaded, stale):
        refreshed = []
        with patch.object(requests, "request", side_effect=[loaded, stale, loaded, second]) as send:
            def change():
                return skins.set_cape_with_refresh(lambda: token, lambda: refreshed.append(1) or "new", uuid, cape.id)
            success = change() is not None if second is loaded else safe(raises(change, SkinAuthExpired))
            check("401 refreshes once and checks the account again", success and refreshed == [1]
                  and send.call_count == 4 and send.call_args.kwargs["headers"]["Authorization"] == "Bearer new")
    with patch.object(requests, "request", side_effect=[stale, other]) as send:
        error = raises(lambda: skins.set_cape_with_refresh(lambda: token, lambda: "new", uuid, None), skins.CapeError)
        check("profile refresh cannot change another account", safe(error) and send.call_count == 2)
    for code, kind in ((400, skins.CapeError), (403, skins.CapeError), (404, skins.CapeError),
                       (429, SkinRateLimited), (500, SkinError)):
        for replies in ([loaded, FakeResponse(code, token.encode())], [FakeResponse(code, token.encode())]):
            with patch.object(requests, "request", side_effect=replies):
                error = raises(lambda: skins.set_cape(token, uuid, cape.id), kind)
                check(f"{code} gives a cape message", safe(error) and type(error) is kind and "skin" not in str(error))
    with patch.object(requests, "request", side_effect=requests.ConnectionError(token)):
        error = raises(lambda: skins.set_cape(token, uuid, None), SkinOffline)
        check("offline without disclosing login", safe(error) and error.__context__ is None)

    png = make_png(64, 32)
    cache = root / "capes"
    for fetch in (lambda: skins.fetch_cape_png(cape, cache), lambda: skins.fetch_skin_png(url, cache, uuid)):
        with patch.object(requests, "request", return_value=FakeResponse(302, png)) as send:
            check("texture redirects refused", raises(fetch, SkinError) is not None
                  and send.call_args.kwargs["allow_redirects"] is False)
    with patch.object(requests, "request", return_value=FakeResponse(200, make_png(64, 64))):
        check("a square skin is not a cape", raises(lambda: skins.fetch_cape_png(cape, cache), SkinError) is not None
              and skins.load_cached_cape(cache, cape.id) is None)
    with patch.object(requests, "request", return_value=FakeResponse(200, png)) as send:
        check("64x32 cape cached by ID", skins.fetch_cape_png(cape, cache) == png
              and skins.load_cached_cape(cache, cape.id) == png and skins.load_cached_cape(cache, "else") is None)
        check("same URL uses cache", skins.fetch_cape_png(cape, cache) == png and send.call_count == 1)
    with patch.object(requests, "request", side_effect=requests.Timeout()):
        changed = skins.Cape(cape.id, url + "changed", cape.alias, cape.state)
        check("offline uses the previous copy", skins.fetch_cape_png(changed, cache) == png)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="maestro-skins-", dir=SCRATCH))
    print(f"Temp folder: {root}")
    test_validation(root)
    test_profile()
    test_upload()
    test_cache(root)
    test_capes(root)
    print(f"\n{_passed} passed, {_failed} failed")
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
