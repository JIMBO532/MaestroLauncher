"""The real backend/worker.js, driven by the launcher's real client.

Node runs the Worker on 127.0.0.1 with SQLite in place of Cloudflare's D1 (see
presence_dev_server.mjs). Nothing is deployed and nothing leaves this PC.

    python scripts/test_presence_worker.py

Needs Node.js 22.13 or newer; without it the test says SKIPPED and exits 0.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from core import friends, modshare  # noqa: E402
from core.friends import Activity, FriendsError, FriendsService, FriendsUnavailable, FriendsUnauthorized  # noqa: E402

_passed = 0
_failed = 0
URL = ""


def check(label: str, condition: bool, detail: str = "") -> None:
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed += 1
        print(f"  FAIL  {label}{'  -- ' + detail if detail else ''}")


def control(name: str, **data):
    return requests.post(f"{URL}/_{name}", json=data, timeout=10).json()


def refusal(action) -> str:
    try:
        action()
    except FriendsError as exc:
        return str(exc)
    return ""


class Player:
    """One launcher's identity, talking through core.friends.call."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.secret = friends.new_secret()
        self.code = self.do("register", name=name)["code"]
        self.id = next(row["id"] for row in control("dump")[0] if row["code"] == self.code)

    def do(self, action: str, **payload) -> dict:
        return friends.call(URL, self.secret, action, payload)

    def sync(self, status: str = "online", activity: dict | None = None) -> dict:
        return self.do("sync", name=self.name, status=status, activity=activity)

    def sees(self, other: "Player") -> dict | None:
        return next((f for f in self.sync()["friends"] if f["id"] == other.id), None)


def befriend(a: Player, b: Player) -> None:
    a.do("request", code=b.code)
    b.do("respond", id=a.id, accept=True)


ON_SERVER = {"kind": "multiplayer", "version": "1.21.4", "loader": "vanilla", "host": "play.example.net", "port": 25565}


def test_identity() -> None:
    print("\nIdentity\n")
    amy = Player("Amy")
    identities = control("dump")[0]
    check("the secret is never stored", amy.secret not in json.dumps(control("dump")) and len(identities[0]["id"]) == 64)
    check("registering twice gives the same identity", amy.do("register", name="Amy")["code"] == amy.code)
    check("the code is one the launcher accepts", friends.clean_code(friends.format_code(amy.code)) == amy.code)
    for secret in (friends.new_secret(), "", "x", amy.secret + "x"):
        try:
            friends.call(URL, secret, "sync", {"status": "online"})
            check("an unknown secret is refused", False)
        except FriendsUnauthorized:
            check("an unknown secret is refused", True)
    for method, path, body, expected in (
        ("GET", "/v1/sync", None, 404), ("POST", "/", "{}", 404), ("POST", "/v1/constructor", "{}", 404),
        ("POST", "/v1/sync", "not json", 400), ("POST", "/v1/sync", "[]", 400), ("POST", "/v1/sync", '{"status":"x"}', 400),
        ("POST", "/v1/sync", '{"a":"' + "x" * 5000 + '"}', 413), ("POST", "/v1/remove", '{"id":"\' OR 1=1 --"}', 400),
    ):
        answer = requests.request(method, URL + path, data=body, timeout=10, headers={"Authorization": f"Bearer {amy.secret}"})
        check(f"{method} {path} {str(body)[:22]!r} is {expected}", answer.status_code == expected, str(answer.status_code))
    old = amy.code
    new = amy.do("code")["code"]
    bob = Player("Bob")
    check("a replaced code stops working", new != old and "Nobody has that" in refusal(lambda: bob.do("request", code=old)))
    check("names are cleaned", Player("<b>x</b>").sync() is not None and "<b>" not in json.dumps(control("dump")))


def test_friendship() -> None:
    print("\nBecoming friends\n")
    control("advance", seconds=61)
    amy, bob, eve = Player("Amy"), Player("Bob"), Player("Eve")
    check("your own code is refused", "your own" in refusal(lambda: amy.do("request", code=amy.code)))
    amy.do("request", code=bob.code)
    check("asking shows nothing about them yet", amy.sync()["friends"] == [] and amy.sync()["sent"] == [{"id": bob.id, "name": "Bob"}])
    check("they see the request", bob.sync()["requests"] == [{"id": amy.id, "name": "Amy"}] and bob.sync()["friends"] == [])
    check("nobody else can accept it", "no longer" in refusal(lambda: eve.do("respond", id=amy.id, accept=True)))
    check("you cannot accept your own request", "no longer" in refusal(lambda: amy.do("respond", id=bob.id, accept=True)))
    bob.do("respond", id=amy.id, accept=True)
    check("accepting makes both friends", bool(amy.sees(bob)) and bool(bob.sees(amy)) and not bob.sync()["requests"])
    check("asking again says so", "already friends" in refusal(lambda: amy.do("request", code=bob.code)))
    check("strangers see nothing", eve.sync()["friends"] == [])
    amy.do("remove", id=bob.id)
    check("removing is mutual", not amy.sees(bob) and not bob.sees(amy))
    control("advance", seconds=61)
    amy.do("request", code=bob.code)
    bob.do("respond", id=amy.id, accept=False)
    check("declining clears it on both sides", not bob.sync()["requests"] and not amy.sync()["sent"])
    amy.do("request", code=bob.code)
    bob.do("request", code=amy.code)
    check("asking each other is a yes", bool(amy.sees(bob)) and bool(bob.sees(amy)) and not amy.sync()["sent"])

    print("\nBlocking\n")
    control("advance", seconds=61)
    bob.do("block", id=amy.id)
    check("blocking ends the friendship", not amy.sees(bob) and bob.sync()["blocked"] == [{"id": amy.id, "name": "Amy"}])
    amy.do("request", code=bob.code)
    check("a blocked player's request is never shown", bob.sync()["requests"] == [])
    check("and they are not told", amy.sync()["sent"] == [{"id": bob.id, "name": "Bob"}])
    check("nor can it be accepted by accident", "no longer" in refusal(lambda: bob.do("respond", id=amy.id, accept=True)))
    amy.do("remove", id=bob.id)
    check("a blocked player cannot lift the block", len(bob.sync()["blocked"]) == 1)
    check("you must unblock before asking", "Unblock" in refusal(lambda: bob.do("request", code=amy.code)))
    bob.do("unblock", id=amy.id)
    check("unblocking works", bob.sync()["blocked"] == [])
    check("strangers cannot be blocked by id", "no longer" in refusal(lambda: eve.do("block", id=bob.id)))


def test_two_at_once() -> None:
    print("\nBlocking, taking back and accepting at the same moment\n")

    def rows(a: Player, b: Player) -> set:
        return {(row["owner"] == a.id, row["state"]) for row in control("dump")[2] if {row["owner"], row["other"]} == {a.id, b.id}}

    gone = "DELETE FROM friendships WHERE owner = ? AND other = ?"
    block = "INSERT INTO friendships (owner, other, state, created_at) VALUES (?, ?, 'blocked', 1)"
    for how in ("accept", "ask back"):
        amy, bob = Player("Amy"), Player("Bob")
        amy.do("request", code=bob.code)
        control("meanwhile", steps=[{"sql": gone, "values": [amy.id, bob.id]}, {"sql": block, "values": [amy.id, bob.id]}])
        said = refusal(lambda: bob.do("respond", id=amy.id, accept=True) if how == "accept" else bob.do("request", code=amy.code))
        check(f"{how}: nobody becomes a friend of someone who just blocked them", (False, "accepted") not in rows(amy, bob)
              and (True, "blocked") in rows(amy, bob) and not amy.sees(bob) and not bob.sees(amy), repr(rows(amy, bob)))
        check(f"{how}: the answer tells the truth, but not of the block", bool(said) == (how == "accept") and "lock" not in said, said)
    amy, bob = Player("Amy"), Player("Bob")
    amy.do("request", code=bob.code)
    control("meanwhile", steps=[{"sql": gone, "values": [amy.id, bob.id]}])
    said = refusal(lambda: bob.do("respond", id=amy.id, accept=True))
    check("a request taken back can't be accepted any more", bool(said) and rows(amy, bob) == set(), f"{said} {rows(amy, bob)}")
    amy.do("request", code=bob.code)
    accepted = "UPDATE friendships SET state = 'accepted' WHERE owner = ? AND other = ?"
    both = "INSERT INTO friendships (owner, other, state, created_at) VALUES (?, ?, 'accepted', 1)"
    control("meanwhile", steps=[{"sql": accepted, "values": [amy.id, bob.id]}, {"sql": both, "values": [bob.id, amy.id]}])
    check("accepting twice at once is fine", not refusal(lambda: bob.do("respond", id=amy.id, accept=True)) and bool(amy.sees(bob)))


def test_presence() -> None:
    print("\nPresence\n")
    control("advance", seconds=61)
    amy, bob = Player("Amy"), Player("Bob")
    befriend(amy, bob)
    check("a friend who never synced is offline", True if (bob.sees(amy) or {}).get("status") == "offline" else False)
    amy.sync("online", ON_SERVER)
    seen = bob.sees(amy)
    check("a friend sees status and server", seen["status"] == "online" and seen["activity"] == ON_SERVER, repr(seen))
    parsed = friends.Friend.from_payload(seen)
    check("the launcher understands it", parsed.activity.host == "play.example.net" and parsed.to_dict()["joinable"])
    control("advance", seconds=239)
    check("still online just before the limit", bob.sees(amy)["status"] == "online")
    control("advance", seconds=1)
    check("no heartbeat for four minutes means offline, with no activity",
          bob.sees(amy) == {"id": amy.id, "name": "Amy", "status": "offline"})
    amy.sync("away", {"kind": "launcher"})
    check("away is shown", bob.sees(amy)["status"] == "away")
    offline = {"id": amy.id, "name": "Amy", "status": "offline"}
    amy.sync("hidden", ON_SERVER)
    check("Appear Offline looks exactly like offline", bob.sees(amy) == offline)
    check("and the server is not even stored", "play.example.net" not in json.dumps(control("dump")))
    check("while still seeing friends", bool(amy.sync("hidden")["friends"]))
    amy.sync("online", ON_SERVER)
    amy.do("sync", status="offline")
    check("a goodbye is immediate and erases the server", bob.sees(amy) == offline
          and "play.example.net" not in json.dumps(control("dump")))
    amy.name = "Amelia"
    amy.sync()
    check("a changed player name follows", bob.sees(amy)["name"] == "Amelia")
    control("advance", seconds=61)
    hosts = ["127.0.0.1", "10.0.0.1", "192.168.1.1", "172.20.0.1", "100.64.1.1", "127.1", "0x7f.1", "::1", "fd00::1",
             "2002:7f00:1::", "localhost", "nas", "nas.local", "--demo", "-x.example.net", "a b.example.net",
             "<b>.example.net", "256.1.1.1", "01.2.3.4", "2001:db8::1", "2001:0:1::", 5, None, "a" * 300]
    leaked = []
    for host in hosts:
        amy.sync("online", {**ON_SERVER, "host": host})
        if "host" in bob.sees(amy)["activity"]:
            leaked.append(host)
        control("advance", seconds=30)
    check(f"{len(hosts)} private or hostile hosts are never passed on", not leaked, repr(leaked))
    for host in ("8.8.8.8", "2606:4700:4700::1111", "xn--bcher-kva.example", "Play.Example.NET."):
        amy.sync("online", {**ON_SERVER, "host": host})
        got = bob.sees(amy)["activity"].get("host")
        check(f"{host} means the same to both sides", (got, 25565) == friends.public_address(host, 25565), str(got))
        control("advance", seconds=30)
    amy.sync("online", {"kind": "singleplayer", "version": "../x", "loader": "evil", "host": "play.example.net",
                        "port": 25565, "world": "Secret World"})
    check("single-player carries no server, world name or odd fields", bob.sees(amy)["activity"] == {"kind": "singleplayer"})


def test_invites() -> None:
    print("\nInvites\n")
    control("advance", seconds=61)
    amy, bob, eve = Player("Amy"), Player("Bob"), Player("Eve")
    befriend(amy, bob)
    befriend(bob, eve)
    amy.sync("online", {"kind": "multiplayer", "version": "1.21.4"})  # Sharing is off.
    amy.do("invite", id=bob.id, activity=ON_SERVER)
    got = bob.sync()["invites"]
    check("the invited friend gets the server", len(got) == 1 and got[0]["activity"] == ON_SERVER
          and (got[0]["id"], got[0]["name"]) == (amy.id, "Amy"), repr(got))
    parsed = friends.Invite.from_payload(got[0])
    check("the launcher understands it", parsed is not None and parsed.activity.host == "play.example.net")
    check("only through the invite, not the friends list", "host" not in bob.sees(amy)["activity"])
    check("nobody else sees it", eve.sync()["invites"] == [] and amy.sync()["invites"] == [])
    control("advance", seconds=10)
    amy.do("invite", id=bob.id, activity=ON_SERVER)
    check("pressing it twice is one invite", bob.sync()["invites"] == got)
    amy.do("invite", id=bob.id, activity={**ON_SERVER, "port": 25570})
    moved = bob.sync()["invites"]
    check("another server replaces it", [i["activity"]["port"] for i in moved] == [25570] and moved[0]["at"] > got[0]["at"])
    control("advance", seconds=31)
    amy.do("invite", id=bob.id, activity={**ON_SERVER, "port": 25570})
    check("asking again later is a new invite", bob.sync()["invites"][0]["at"] > moved[0]["at"])
    control("advance", seconds=299)
    check("it lasts nearly five minutes", len(bob.sync()["invites"]) == 1)
    control("advance", seconds=1)
    check("then it is gone, address and all", bob.sync()["invites"] == [] and "play.example.net" not in json.dumps(control("dump")))
    for label, activity in (("a private server", {**ON_SERVER, "host": "192.168.1.5"}), ("a hostile one", {**ON_SERVER, "host": "--demo"}),
                            ("a single-player world", {**ON_SERVER, "kind": "singleplayer"}), ("nothing", None)):
        check(f"{label} cannot be an invite", bool(refusal(lambda a=activity: amy.do("invite", id=bob.id, activity=a)))
              and bob.sync()["invites"] == [])
    check("strangers cannot invite", "not friends" in refusal(lambda: amy.do("invite", id=eve.id, activity=ON_SERVER)))
    for label, end in (
        ("closing the launcher", lambda: amy.do("sync", status="offline")),
        ("removing the friend", lambda: amy.do("remove", id=bob.id)),
        ("blocking", lambda: bob.do("block", id=amy.id)),
        ("deleting the account", lambda: amy.do("delete")),
    ):
        control("advance", seconds=61)
        if label == "blocking":
            befriend(amy, bob)
        if label == "deleting the account":
            bob.do("unblock", id=amy.id)
            befriend(amy, bob)
        amy.do("invite", id=bob.id, activity=ON_SERVER)
        before = len(bob.sync()["invites"])
        end()
        check(f"{label} withdraws it", before == 1 and bob.sync()["invites"] == [] and not control("dump")[3])
    control("advance", seconds=61)
    flood = [refusal(lambda: eve.do("invite", id=bob.id, activity=ON_SERVER)) for _ in range(12)]
    check("flooding is slowed down", flood[0] == "" and "Too many requests" in flood[-1])

    print("\nFrequent checks\n")
    row = lambda: next(r for r in control("dump")[1] if r["id"] == eve.id)  # noqa: E731
    control("advance", seconds=61)
    eve.sync("online", {"kind": "launcher"})
    first = row()["seen_at"]
    control("advance", seconds=30)
    eve.sync("online", {"kind": "launcher"})
    check("an unchanged check soon after writes nothing", row()["seen_at"] == first)
    eve.sync("online", {"kind": "playing"})
    check("a change is always written", row()["seen_at"] == first + 30)
    for _ in range(12):
        control("advance", seconds=30)
        eve.sync("online", {"kind": "playing"})
        online = bob.sees(eve)["status"]
        if online != "online":
            break
    check("and staying put never looks offline", online == "online")
    lost = friends.HEARTBEAT_SECONDS * 1.5 * (1 + friends.RETRY_SPREAD) + sum(friends.TIMEOUT)
    for every, label in ((friends.HEARTBEAT_SECONDS, "in the background"), (friends.HEARTBEAT_SECONDS * friends.QUIET_FACTOR, "away"), (30.0, "on 1.7")):
        seen = set()
        for step in range(8):
            # Every fourth check never arrives, and its retry comes late.
            control("advance", seconds=every - 1 if step % 4 != 3 else every + lost - friends.HEARTBEAT_SECONDS)
            seen.add(bob.sees(eve)["status"])
            eve.sync("online", {"kind": "playing"})
        check(f"nor does a lost check {label}", seen == {"online"}, repr(seen))

    def hour(status: str, every: float) -> int:
        """Rows written by an hour of nothing happening. The free plan has 100,000 a day."""
        eve.sync(status, {"kind": "playing"})
        before = control("writes")
        for _ in range(int(3600 / every)):
            control("advance", seconds=every)
            eve.sync(status, {"kind": "playing"})
        return control("writes") - before

    spent = {name: hour("online", every) for name, every in (
        ("watching", friends.WATCHING_SECONDS), ("playing", friends.HEARTBEAT_SECONDS), ("nobody there", friends.HEARTBEAT_SECONDS * friends.QUIET_FACTOR), ("version 1.7", 30.0))}
    check("an hour costs at most 40 written rows, however often it checks", all(0 < n <= 40 for n in spent.values()), repr(spent))
    spent = hour("hidden", friends.HEARTBEAT_SECONDS)
    check("appearing offline has nothing to write down", spent == 0, str(spent))
    check("and coming back is seen at once", bob.sees(eve)["status"] == "offline" and eve.sync("online") is not None
          and bob.sees(eve)["status"] == "online")


def test_mod_lists() -> None:
    print("\nThe same mods for a friend\n")
    control("advance", seconds=61)
    amy, bob, eve = Player("Amy"), Player("Bob"), Player("Eve")
    befriend(amy, bob)
    code = modshare.write(modshare.ModList("1.21.1", "fabric", "0.16.9", tuple(f"Mod{n:05d}" for n in range(350))))
    amy.do("mods", id=bob.id, list=code)
    amy.do("sync", status="offline")
    listed = bob.sync()["mods"]
    check("it waits for the friend, without its content", [(m["id"], m["name"]) for m in listed] == [(amy.id, "Amy")] and "list" not in listed[0])
    check("nobody else hears of it", eve.sync()["mods"] == [] and bool(refusal(lambda: eve.do("takemods", id=amy.id))))
    check("it arrives whole", bob.do("takemods", id=amy.id)["list"] == code)
    check("once", bool(refusal(lambda: bob.do("takemods", id=amy.id))) and bob.sync()["mods"] == [])
    check("only between friends", "not friends" in refusal(lambda: amy.do("mods", id=eve.id, list=code)))
    for bad in (None, 5, "", "x", "MAESTRO-MODS:<script>aaaaaaaaa", "MAESTRO-MODS:" + "a" * 3500, code + "\n"):
        check(f"refused: {str(bad)[:24]!r}", bool(refusal(lambda b=bad: amy.do("mods", id=bob.id, list=b))))
    control("advance", seconds=61)
    amy.do("mods", id=bob.id, list=code)
    control("advance", seconds=7 * 24 * 3600)
    check("a week later it is over", bob.sync()["mods"] == [])
    for label, end in (("removing", lambda: amy.do("remove", id=bob.id)), ("blocking", lambda: bob.do("block", id=amy.id)),
                       ("deleting", lambda: amy.do("delete"))):
        control("advance", seconds=61)
        amy, bob = Player("Amy"), Player("Bob")
        befriend(amy, bob)
        amy.do("mods", id=bob.id, list=code)
        end()
        check(f"{label} takes it away", code not in json.dumps(control("dump")))


def test_limits() -> None:
    print("\nLimits and deletion\n")
    control("advance", seconds=61)
    amy = Player("Amy")
    crowd = []
    for n in range(22):
        if n % 8 == 0:
            control("advance", seconds=61)
        crowd.append(Player(f"P{n}"))
    messages = []
    for n, other in enumerate(crowd):
        if n % 8 == 0:
            control("advance", seconds=61)
        messages.append(refusal(lambda o=other: amy.do("request", code=o.code)))
    check("20 unanswered requests, no more", messages[:20] == [""] * 20 and all("too many" in m for m in messages[20:]), repr(messages[18:]))
    control("advance", seconds=61)
    guesses = [refusal(lambda: crowd[0].do("request", code="0000000000")) for _ in range(12)]
    check("guessing codes is slowed down", "Nobody" in guesses[0] and "Too many requests" in guesses[-1], repr(guesses[-1]))
    control("advance", seconds=61)
    flood = [refusal(lambda: friends.call(URL, friends.new_secret(), "register", {"name": "X"})) for _ in range(12)]
    check("mass registration is slowed down", flood[0] == "" and "Too many requests" in flood[-1])
    control("advance", seconds=61)
    befriend(crowd[1], crowd[2])
    crowd[1].sync("online", ON_SERVER)
    crowd[1].do("delete")
    left = json.dumps(control("dump"))
    check("deleting erases every trace", crowd[1].id not in left and "play.example.net" not in left)
    check("friends simply no longer see them", crowd[2].sync()["friends"] == [])
    control("break", on=True)
    try:
        amy.sync()
        check("a database failure is one plain error", False)
    except FriendsUnavailable as exc:
        check("a database failure is one plain error", "isn't affected" in str(exc), str(exc))
    control("break", on=False)
    check("and it recovers", "friends" in amy.sync())


def test_two_launchers(folder: Path) -> None:
    print("\nTwo launchers, end to end\n")
    control("advance", seconds=61)
    doing = {"a": Activity("multiplayer", "1.21.4", "optimized", host="mc.example.org", port=25570), "b": Activity()}
    pair = {}
    for key in doing:
        (folder / key).mkdir()
        service = FriendsService(lambda k=key: folder / k, URL, lambda _u, k=key: doing[k], lambda _s: None,
                                 idle_seconds=lambda: 0.0, tick=0.05, heartbeat=0.2, change_gap=0.1)
        service.set_account(key, {"a": "Amy", "b": "Bob"}[key])
        service.set_enabled(key, True)
        pair[key] = service

    def wait(condition) -> bool:
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if condition():
                return True
            time.sleep(0.05)
        return False

    a, b = pair["a"], pair["b"]
    check("both connect", wait(lambda: a.state()["connected"] and b.state()["connected"]))
    b.add("b", a.state()["code"])
    check("the request arrives", wait(lambda: a.state()["requests"]))
    a.respond("a", a.state()["requests"][0]["id"], True)
    check("both see each other online", wait(lambda: b.state()["friends"] and b.state()["friends"][0]["status"] == "online"))
    shown = b.state()["friends"][0]
    check("the server stays private by default", shown["activity"] == "Playing on a server · 1.21.4 (Optimized)"
          and not shown["joinable"], repr(shown))
    a.set_share_server("a", True)
    check("sharing makes Join possible", wait(lambda: b.state()["friends"][0]["joinable"])
          and b.friend("b", shown["id"]).activity.port == 25570)
    a.set_share_server("a", False)
    a.invite("a", a.state()["friends"][0]["id"], doing["a"])
    check("an invite arrives by itself, sharing off", wait(lambda: b.state()["invites"])
          and b.state()["invites"][0]["activity"] == "Playing on mc.example.org:25570 · 1.21.4 (Optimized)", repr(b.state()["invites"]))
    code = modshare.write(modshare.ModList("1.21.1", "fabric", "0.16.9", ("AbCd1234",)))
    a.send_mods("a", a.state()["friends"][0]["id"], code)
    check("a list of mods arrives by itself", wait(lambda: b.state()["modLists"]) and b.state()["modLists"][0]["name"] == "Amy")
    check("and can be taken", b.take_mods("b", b.state()["modLists"][0]["id"]) == code and b.state()["modLists"] == [])
    a.stop()
    check("closing one launcher shows offline at the other", wait(lambda: b.state()["friends"][0]["status"] == "offline"))
    b.stop()


def test_config() -> None:
    print("\nDeployable files\n")
    config = tomllib.loads((ROOT / "backend" / "wrangler.toml").read_text(encoding="utf-8"))
    check("wrangler.toml points at the Worker and its database",
          (ROOT / "backend" / config["main"]).is_file() and config["d1_databases"][0]["binding"] == "DB")
    check("request logging is off", config["observability"]["enabled"] is False)
    text = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "backend").iterdir() if p.is_file())
    check("no secret in the backend folder", not any(w in text for w in ("api_token", "API_TOKEN", "account_id", "eyJ")))


def main() -> int:
    global URL
    test_config()
    node = shutil.which("node")
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip() if node else ""
    if not version or tuple(int(n) for n in version[1:].split(".")[:2]) < (22, 13):
        print(f"\nSKIPPED the rest: needs Node.js 22.13 or newer (found {version or 'none'}).")
        return 1 if _failed else 0
    process = subprocess.Popen(
        [node, "--no-warnings", str(ROOT / "scripts" / "presence_dev_server.mjs")], stdout=subprocess.PIPE, text=True
    )
    try:
        URL = f"http://127.0.0.1:{int(process.stdout.readline())}"
        test_identity()
        test_friendship()
        test_two_at_once()
        test_presence()
        test_invites()
        test_mod_lists()
        test_limits()
        with tempfile.TemporaryDirectory(prefix="maestro-worker-") as name:
            test_two_launchers(Path(name))
    finally:
        process.kill()
        process.wait()
    print(f"\n{_passed} passed, {_failed} failed")
    print("FAILED" if _failed else "PASSED")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
