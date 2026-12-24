"""Support bundle: contents and redaction.

Builds a fake game folder whose logs are stuffed with secrets in every shape a
launcher, Minecraft or Microsoft login can produce, writes a bundle, and checks
that every expected section is there and that no secret survived.

    python scripts/test_logbundle.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import __version__, launch, logbundle  # noqa: E402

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


JWT = (
    "eyJhbGciOiJIUzI1NiJ9.eyJ4dWlkIjoiMjUzNTQwMDAwMDAwMDAwMCIsImFnZyI6IkFkdWx0In0."
    "dGhpc2lzYXNpZ25hdHVyZXZhbHVlMTIz"
)
MS_REFRESH = "M.C507_BAY.0.U.-CqAbCdEfGhIjKlMn!OpQrStUv*WxYz0123456789$abc"
MS_CODE = "M.C540_SN1.2.U.0a1b2c3d-4e5f-6789-abcd-ef0123456789"
EXACT = "Zx9-exact-secret-ACCOUNT-TOKEN-77Qq"
XUID = "2535412345678901"
SESSION_TOKEN = "f0e1d2c3b4a5968778695a4b3c2d1e0f"
BEARER = "EwBwA+l3BAAUWm1xSeJRIJK8txKoBrhERkrandom/opaque+token=="
XBL = "XBL3.0 x=1234567890123456789;eyJlbmMiOiJBMTI4Q0JDLUhTMjU2In0abcdefghij"
CLIENT_SECRET = "sEcReT~cl1ent~value"
PASSWORD = "hunter2hunter2"
PLAYER_UUID = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
EMAIL = "player.person@example.com"

SECRETS = [
    JWT,
    "eyJhbGciOiJIUzI1NiJ9",  # even a lone JWT header
    MS_REFRESH,
    MS_CODE,
    EXACT,
    XUID,
    SESSION_TOKEN,
    BEARER,
    "1234567890123456789;eyJ",
    CLIENT_SECRET,
    PASSWORD,
    "opaque-access-tok-998877",
    "opaque-refresh-tok-112233",
    "q-code-AbCdEf123456",
    "json-code-ZYXW98765",
    "sess-id-abcdef0123",
    "plainQueryAccess777",
    EMAIL,
]


def secret_text(user_home: str) -> str:
    return f"""
[12:00:00] [main/INFO]: Launching with: javaw.exe -Xmx4096M -cp x net.minecraft.client.main.Main --username Steve --uuid {PLAYER_UUID} --accessToken {JWT} --xuid {XUID} --clientId Y2xpZW50aWQxMjM0NTY= --userType msa
[12:00:01] [main/INFO]: (Session ID is token:{SESSION_TOKEN}:{PLAYER_UUID})
[12:00:02] [auth] Authorization: Bearer {BEARER}
[12:00:02] [auth] Authorization: {XBL}
[12:00:03] [auth] saved {{"access_token": "opaque-access-tok-998877", "refresh_token": "opaque-refresh-tok-112233", "xuid": "{XUID}"}}
[12:00:03] [auth] refresh_token={MS_REFRESH}
[12:00:03] [auth] raw ms token {MS_REFRESH} and code {MS_CODE}
[12:00:04] [auth] redirect http://localhost:5000/?code=q-code-AbCdEf123456&state=abc
[12:00:04] [auth] response {{"code": "json-code-ZYXW98765", "error": null}}
[12:00:05] [auth] sessionId: sess-id-abcdef0123 accessToken=plainQueryAccess777
[12:00:05] [auth] client_secret={CLIENT_SECRET} password: {PASSWORD}
[12:00:05] [auth] account account {EXACT} for {EMAIL}
[12:00:06] [main/INFO]: Loading from {user_home}\\AppData\\Roaming\\.minecraft\\versions
[12:00:06] [main/INFO]: json path {user_home.replace(chr(92), chr(92) * 2)}\\\\AppData
[12:00:06] [main/INFO]: forward path {user_home.replace(chr(92), '/')}/AppData/Roaming
[12:00:06] [main/INFO]: other user C:\\Users\\SomeoneElse\\Desktop and /c/Users/bashuser/x
[12:00:07] [main/INFO]: Process exited with code: 1 (exit code=-1073741819)
"""


def make_jar(path: Path, mod_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", f'{{"id": "{mod_id}", "version": "1.2.3"}}')


def build_world(root: Path, user_home: str) -> tuple[Path, Path, Path]:
    game = root / "game"
    instance = game / "maestro-instances" / "1.21.1"
    text = secret_text(user_home)

    launcher_log = root / "data" / "launcher.log"
    launcher_log.parent.mkdir(parents=True)
    filler = "".join(f"old launcher line {n}\n" for n in range(1000))
    launcher_log.write_text(filler + "LAUNCHER-TAIL-MARKER\n" + text, encoding="utf-8")

    (instance / "logs").mkdir(parents=True)
    (instance / "logs" / "latest.log").write_text("GAME-LATEST-MARKER\n" + text, encoding="utf-8")

    crashes = instance / "crash-reports"
    crashes.mkdir()
    old = crashes / "crash-2026-01-01_00.00.00-client.txt"
    old.write_text("OLD-CRASH-MARKER\n")
    os.utime(old, (1_700_000_000, 1_700_000_000))
    (crashes / "crash-2026-12-17_10.00.00-client.txt").write_text(
        "---- Minecraft Crash Report ----\nNEW-CRASH-MARKER\nDescription: Initializing game\n" + text
    )

    (game / "hs_err_pid4242.log").write_text("HS-ERR-MARKER\n# EXCEPTION_ACCESS_VIOLATION\n" + text)

    log_path = launch.default_log_path("1.21.1", game)
    log_path.parent.mkdir(parents=True)
    log_path.write_text("LAUNCHER-GAME-LOG-MARKER\n" + text)

    make_jar(instance / "mods" / "sodium-fabric-0.6.0+mc1.21.1.jar", "sodium")
    make_jar(instance / "mods" / "lithium-fabric-0.15.0+mc1.21.1.jar.disabled", "lithium")
    (instance / "mods" / "notes.txt").write_text("not a mod")
    return game, instance, launcher_log


def test_redact_unit(user_home: str) -> None:
    print("redact()")
    out = logbundle.redact(secret_text(user_home), [EXACT])
    for secret in SECRETS:
        check(f"gone: {secret[:28]}", secret not in out, out if secret in out else "")
    user = Path(user_home).name
    check("Windows user name removed from paths", f"Users\\{user}" not in out and f"Users/{user}" not in out
          and f"Users\\\\{user}" not in out, out)
    check("other users' names removed", "SomeoneElse" not in out and "bashuser" not in out)
    check("placeholder used", "C:\\Users\\<user>\\AppData" in out, out)
    check("player UUID kept", PLAYER_UUID in out)
    check("exit codes kept", "exited with code: 1" in out and "exit code=-1073741819" in out, out)
    check("username kept", "--username Steve" in out)
    check("idempotent", logbundle.redact(out) == out)

    short = logbundle.redact("token abc", ["abc"])
    check("short extra secrets ignored (would shred text)", short == "token abc", short)

    cases = {
        "--accessToken=" + JWT: JWT,
        '"accessToken":"' + "abcdefgh12345" + '"': "abcdefgh12345",
        "refreshToken: zzzyyyxxx111": "zzzyyyxxx111",
        "&access_token=qwertyuiop123&x=1": "qwertyuiop123",
        "Set-Cookie: session=cookieval12345": "cookieval12345",
        "--session tokenvalue1234": "tokenvalue1234",
        "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9plainbase64nodots": "eyJ0eXAiOiJKV1QiLCJhbGci",
        "id_token=eyJabc.def.ghi": "eyJabc",
        "uhs=12345678901234567": "12345678901234567",
        "M.R3_BL2.-CdeF12!xyz*AbC$": "M.R3_BL2",
    }
    for line, secret in cases.items():
        result = logbundle.redact(line)
        check(f"redacts {line[:34]!r}", secret not in result, result)


def test_bundle(root: Path, user_home: str) -> None:
    print("build_bundle() / write_bundle()")
    game, instance, launcher_log = build_world(root, user_home)
    java = sys.executable  # any real program: java -version fails cleanly
    text = logbundle.build_bundle(
        game, instance, "1.21.1", "fabric", 4096, launcher_log, None, account_tokens=[EXACT]
    )
    check("header: launcher version", f"MaestroLauncher {__version__}" in text)
    check("header: Windows", "Windows:" in text and "build" in text)
    check("header: CPU", "CPU:" in text and "threads" in text)
    check("header: RAM", "RAM:" in text and "installed" in text)
    check("header: configured RAM", "4 GB (4096 MB)" in text)
    check("header: Java line", "Java:" in text)
    check("header: Minecraft + loader", "Minecraft 1.21.1 (fabric)" in text)
    check("mods: enabled listed", "[on ] sodium-fabric-0.6.0+mc1.21.1.jar  (sodium 1.2.3)" in text)
    check("mods: disabled listed", "[off] lithium-fabric-0.15.0+mc1.21.1.jar.disabled" in text)
    check("mods: non-jars ignored", "notes.txt" not in text)
    check("pre-launch checks included", "Pre-launch checks" in text)
    check("launcher log tail", "LAUNCHER-TAIL-MARKER" in text)
    check("launcher log is a tail", "old launcher line 0\n" not in text and "old launcher line 999" in text)
    check("latest.log", "GAME-LATEST-MARKER" in text)
    check("newest crash report", "NEW-CRASH-MARKER" in text and "OLD-CRASH-MARKER" not in text)
    check("hs_err log", "HS-ERR-MARKER" in text)
    check("launcher game log", "LAUNCHER-GAME-LOG-MARKER" in text)
    for secret in SECRETS:
        check(f"bundle free of {secret[:24]}", secret not in text)
    check("bundle free of user name in paths", f"\\Users\\{Path(user_home).name}\\" not in text)

    text_java = logbundle.build_bundle(
        game, instance, "1.21.1", "fabric", 4096, launcher_log, java, include_preflight=False
    )
    check("java path problem reported, not raised", "Java:" in text_java)

    out_dir = root / "bundles"
    path = logbundle.write_bundle(
        out_dir, game, instance, "1.21.1", "fabric", 4096, launcher_log, None, [EXACT]
    )
    check("bundle written", path.is_file() and path.suffix == ".txt", str(path))
    check("no temp file left", not list(out_dir.glob("*.tmp")))
    written = path.read_text(encoding="utf-8")
    check("written bundle redacted", all(secret not in written for secret in SECRETS))
    second = logbundle.write_bundle(
        out_dir, game, instance, "1.21.1", "fabric", 4096, launcher_log, None, [EXACT]
    )
    check("second bundle does not overwrite", second != path and path.exists())

    blocker = root / "blocked"
    blocker.write_text("a file where the folder should be")
    try:
        logbundle.write_bundle(blocker, game, instance, "1.21.1", "fabric", 4096, None, None)
        check("unwritable folder raises LogBundleError", False)
    except logbundle.LogBundleError as exc:
        check("unwritable folder raises LogBundleError", "could not be saved" in str(exc), str(exc))

    empty = logbundle.build_bundle(root / "nothing", root / "nothing" / "i", "1.20.1", "vanilla", 2048, None, None)
    check("empty install still produces a bundle", "(none found)" in empty)


def test_friends_redaction() -> None:
    print("\nFriends and joined servers\n")
    secret, code = "mfs_" + "Ab3-_" * 9, "MF-ABCDE-12345"
    text = (
        f"token {secret} and code {code}\n"
        "play() called: join={'host': 'one.friend-home.net', 'port': 25565}\n"
        "Play worker started: join=('two.friend-home.net', 25570)\n"
        "java --quickPlayMultiplayer three.friend-home.net:25565 --width 5\n"
        "java --server 203.0.113.77 --port 25565\n"
        "java --quickPlayMultiplayer [2606:4700::99]:25565\n"
        "[12:51:51] [Render thread/INFO]: Connecting to Four.Friend-Home.net, 25565\n"
        "Couldn't connect to four.friend-home.net/198.51.100.9:25565 and 203.0.113.77\n"
        "java --server localhost --port 25565 on localhost\n"
        "Minecraft 1.21.4, 25565 mods\n"
    )
    clean = logbundle.redact(text)
    check("the friends secret and code are removed", secret not in clean and code not in clean, clean)
    for private in ("friend-home", "203.0.113.77", "2606:4700", "198.51.100.9"):
        check(f"{private} is removed everywhere", private not in clean.lower(), clean)
    check("the rest stays readable", "--port 25565" in clean and "on localhost" in clean
          and "Minecraft 1.21.4, 25565 mods" in clean and "Connecting to <server>, 25565" in clean, clean)
    check("redacting twice changes nothing", logbundle.redact(clean) == clean)


def test_server_leaks() -> None:
    """Lines the game writes about a server without the "Connecting to" one nearby,
    which is often further up than the part of the log a bundle takes."""
    print("\nServers named in other lines\n")
    host, ip = "den.friend-home.net", "203.0.113.77"
    for label, line in (
        ("a server that is off, in the server list", f"[12:00:01] [Render thread/ERROR]: Can't ping {host}: Timed out"),
        ("the same in 1.8.9", f"[12:00:01] [Server Pinger #0/ERROR]: Can't ping {host}:25570: Timed out"),
        ("a name that does not resolve", f"[12:00:01] [Server Connector #1/ERROR]: Couldn't resolve server {host} address"),
        ("the old form of that", f"java.net.UnknownHostException: {host}\n\tat java.net.InetAddress.getAllByName0"),
        ("a refused connection", f"Connection refused: no further information: {host}/{ip}:25565\nCaused by: /{ip}:25565 and {ip} again"),
        ("a timeout at another name", f"ConnectTimeoutException: connection timed out: mc1.{host}./{ip}:30123"),
        ("an IPv6 address", "Connection refused: /[2606:4700:4700::1111]:25565"),
    ):
        clean = logbundle.redact(line)
        check(f"{label}: hidden", "friend-home" not in clean and ip not in clean and "2606" not in clean
              and "<server>" in clean, clean)
        check(f"{label}: hidden once and for all", logbundle.redact(clean) == clean, logbundle.redact(clean))
    clean = logbundle.redact("[12:00:01] [Render thread/INFO]: Connecting to 2606:4700:4700::1111, 25565")
    check("an IPv6 address without brackets is hidden", "4700" not in clean and "<server>" in clean, clean)
    clean = logbundle.redact("[12:00:01] [Render thread/ERROR]: Can't ping fade:25570: Timed out\nJoining fade")
    check("a short name with a port is still found", "fade" not in clean, clean)
    started = time.perf_counter()
    logbundle.redact("a" * 100_000)
    check("one endless word does not hang it", time.perf_counter() - started < 5, f"{time.perf_counter() - started:.1f} s")
    for line in (
        "java.net.UnknownHostException: piston-meta.mojang.com",
        "java.net.UnknownHostException: api.modrinth.com",
        "Connect to sessionserver.mojang.com:443 [sessionserver.mojang.com/13.107.246.45] failed: connect timed out",
        "connection timed out: api.minecraftservices.com/13.107.246.45:443",
        "Connection refused: localhost/127.0.0.1:25565",
        "[22/Dec/2026:10:30:45] fabric-loader-0.19.5/1.21.4:12 at net/minecraft/client/main/Main.java:120",
    ):
        check(f"still useful: {line[:58]}", logbundle.redact(line) == line, logbundle.redact(line))

    print("\nWho and where, in a Java crash report\n")
    env = "Environment Variables:\nPATH=C:\\Windows\nUSERNAME=anna\nUSERDOMAIN=ANNAS-PC\r\nCOMPUTERNAME=ANNAS-PC\nOS=Windows_NT\n-Duser.name=anna -Xmx2G"
    clean = logbundle.redact(env)
    check("the Windows user and PC name are hidden", "anna" not in clean.lower(), clean)
    check("the rest stays", "OS=Windows_NT" in clean and "PATH=C:\\Windows" in clean and "-Xmx2G" in clean, clean)


def main() -> int:
    user_home = str(Path.home())
    test_friends_redaction()
    test_server_leaks()
    with tempfile.TemporaryDirectory(prefix="maestro-logbundle-") as temp:
        test_redact_unit(user_home)
        test_bundle(Path(temp), user_home)
    print(f"\n{_passed} passed, {_failed} failed")
    if _failed:
        print("FAILED")
        return 1
    print("PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
