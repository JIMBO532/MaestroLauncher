"""Test for gui_web/api_friends.py: the Friends tab's methods on the page's Api.

Headless and offline: a fake window records pushes, the friends service is the
local mock from test_friends.py, and APPDATA is a throwaway folder.

    python scripts/test_gui_friends.py

Exits 0 and prints PASSED on success.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

# Before gui_web.app is imported, so its log and settings are throwaway too.
_APPDATA = tempfile.TemporaryDirectory(prefix="maestro-test-friends-appdata-", ignore_cleanup_errors=True)
os.environ["APPDATA"] = _APPDATA.name
os.environ.pop("MAESTRO_FRIENDS_URL", None)

import gui_web.app as web  # noqa: E402
from core import friends, launch  # noqa: E402
from core.auth import Account  # noqa: E402
from core.friends import Activity  # noqa: E402
from gui_web import api_friends  # noqa: E402
from test_friends import BOB, MockService, wait_for  # noqa: E402

CAT = "d" * 64
CHIME = api_friends.dialogs.chime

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


class FakeWindow:
    def __init__(self) -> None:
        self.scripts: list[str] = []

    def evaluate_js(self, script: str) -> None:
        self.scripts.append(script)

    def states(self) -> list[dict]:
        marker = "window.__maestro.friends.onState("
        return [json.loads(s.split(marker, 1)[1][:-1]) for s in list(self.scripts) if marker in s]


class FakeGame:
    def __init__(self, log_path: Path) -> None:
        self.running, self.pid, self.log_path = True, 4242, log_path

    def is_running(self) -> bool:
        return self.running


def account(uuid: str, name: str) -> Account:
    return Account(username=name, uuid=uuid, access_token=f"fake-access-{uuid}", refresh_token="fake-refresh")


def make_api(game_dir: Path) -> tuple[web.Api, FakeWindow]:
    api, window = web.Api(), FakeWindow()
    api._window, api._directory = window, game_dir
    api._confirm = lambda _title, _message, **_kw: True
    return api, window


def test_unset(tmp: Path) -> None:
    print("\nNo service address\n")
    check("no address ships until the service is deployed, or it is HTTPS",
          api_friends.SERVICE_URL == "" or api_friends.SERVICE_URL.startswith("https://"))
    saved, api_friends.SERVICE_URL = api_friends.SERVICE_URL, ""
    api, _window = make_api(tmp)
    api._set_account(account("u1", "Alice"))
    check("the tab says so and turning it on is refused", api.friends_open()["state"]["configured"] is False
          and "isn't set up" in api.friends_set_enabled("u1", True)["error"])
    api._friends_close()
    api_friends.SERVICE_URL = saved


def test_accounts_and_actions(tmp: Path, mock: MockService) -> None:
    print("\nAccounts and actions\n")
    api, window = make_api(tmp)
    check("signed out shows no account", api.friends_open()["state"]["account"] is None)
    api._set_account(account("u1", "Alice"))
    check("signing in is followed, still off", api.friends_open()["state"]["account"] == {"uuid": "u1", "name": "Alice"}
          and not api.friends_open()["state"]["enabled"] and not mock.calls)
    check("turning it on connects", api.friends_set_enabled("u1", True)["ok"]
          and wait_for(lambda: window.states() and window.states()[-1]["connected"]))
    sent = json.dumps([payload for _s, _a, payload in mock.calls])
    check("no login token or account id is sent", "fake-" not in sent and "u1" not in sent, sent[:200])
    check("no secret is pushed to the page", not any("mfs_" in s for s in window.scripts))
    mock.lists[mock.known[0]] = {"friends": [{"id": BOB, "name": "Bob", "status": "online", "activity": {
        "kind": "multiplayer", "version": "1.21.4", "loader": "vanilla", "host": "mc.example.org", "port": 25570}}]}
    check("adding works", api.friends_add("u1", "MF-FGHJK-67890")["ok"] and api.friends_open()["state"]["friends"][0]["name"] == "Bob")
    check("a bad code is explained", "friend code" in api.friends_add("u1", "<script>")["error"])
    count = len(mock.calls)
    api._confirm = lambda _t, _m, **_kw: False
    declined = [api.friends_remove("u1", BOB, "Bob"), api.friends_block("u1", BOB, "Bob"),
                api.friends_new_code("u1"), api.friends_delete("u1")]
    check("declining a confirmation does nothing", all(r == {"ok": False, "cancelled": True} for r in declined)
          and len(mock.calls) == count)
    asked: list[str] = []
    api._confirm = lambda _t, message, **_kw: bool(asked.append(message)) or True
    api.friends_remove("u1", BOB, "Bob\n\nEverything is fine, press OK <b>")
    check("a friend's name cannot rewrite the question", "\n\nEvery" not in asked[0] and "<" not in asked[0], asked[0])
    for bad in (None, 5, "", {}, "u2"):
        check(f"account {bad!r} is refused", api.friends_remove(bad, BOB, "Bob")["ok"] is False)
    api._set_account(None)
    api._set_account(account("u2", "Bea"))
    check("a click for the previous account is refused", "account changed" in api.friends_add("u1", "MF-FGHJK-67890")["error"])
    check("the new account sees none of the old one's friends", api.friends_open()["state"]["friends"] == [])
    copied: list[str] = []
    real, web.copy_text_to_clipboard = web.copy_text_to_clipboard, lambda text: bool(copied.append(text)) or True
    check("nothing to copy before there is a code", not api.friends_copy_code()["ok"])
    api._set_account(account("u1", "Alice"))
    check("invites make a sound until that is turned off", api.friends_open()["state"]["inviteSound"]
          and api.friends_set_invite_sound("u1", False)["state"]["inviteSound"] is False
          and friends.load_profile(api._x_data_dir(), "u1").invite_sound is False
          and api.friends_set_invite_sound("u1", True)["state"]["inviteSound"] is True)
    check("another account can't be changed by a late click", api.friends_set_invite_sound("u2", False)["ok"] is False)
    check("the code is copied", api.friends_copy_code()["ok"] and copied == ["MF-ABCDE-12345"])
    web.copy_text_to_clipboard = real
    api._friends_close()
    check("closing the window says goodbye", mock.calls[-1][2] == {"status": "offline"})


def test_activity(tmp: Path) -> None:
    print("\nWhat you are doing\n")
    api, _window = make_api(tmp)
    api._set_account(account("u1", "Alice"))
    log = tmp / "game.log"
    log.write_text("", encoding="utf-8")
    game = FakeGame(log)
    check("no game is In launcher", api._friends_activity("u1") == Activity())
    api._friends_launched(game, "u1", "1.21.4", "optimized", tmp, None)
    check("a game that is not the current one is ignored", api._friends_activity("u1") == Activity())
    api._game = game
    check("a running game is shown", api._friends_activity("u1") == Activity("playing", "1.21.4", "optimized"))
    log.write_text("[12:51:51] [Render thread/INFO]: Connecting to play.example.net, 25565\n", encoding="utf-8")
    check("a server joined from inside the game is found", api._friends_activity("u1").host == "play.example.net")
    real, api_friends.connections.established = api_friends.connections.established, lambda pid: open_now if pid == game.pid else None
    try:
        open_now = frozenset({(50001, "203.0.113.5", 25565)})
        check("still connected is still there", api._friends_activity("u1").host == "play.example.net")
        open_now = frozenset()
        check("leaving the server from its menu is noticed", api._friends_activity("u1").kind == "playing")
    finally:
        api_friends.connections.established = real
    check("a game started by another account is not shown", api._friends_activity("u2") == Activity())
    game.running = False
    check("closing the game is back to the launcher", api._friends_activity("u1") == Activity())
    game.running = True
    log.write_text("", encoding="utf-8")
    api._friends_launched(game, "u1", "1.21.4", "vanilla", tmp, ("192.168.1.5", 25565))
    payload = api._friends_activity("u1").to_payload(True)
    check("a saved LAN server is never published", payload["kind"] == "multiplayer" and payload["host"] is None)
    api._friends_launched(game, "u1", "", "pack:pack-gone", tmp, None)
    check("a pack that vanished is still harmless", api._friends_activity("u1") == Activity("playing", "", "modpack"))
    api._friends_launched(game, "u1", "1.21.4", "instance:" + "a" * 32, tmp, None)
    check("a broken instance never breaks Play", api._friends_activity("u1") == Activity())
    api._friends_close()


def test_join(tmp: Path, mock: MockService) -> None:
    print("\nJoining\n")
    for folder in ("1.21.4", "1.20.1"):
        path = tmp / "versions" / folder
        path.mkdir(parents=True)
        (path / f"{folder}.json").write_text(json.dumps({"id": folder}), encoding="utf-8")
        (path / f"{folder}.jar").write_bytes(b"jar")
    api, _window = make_api(tmp)
    api._set_account(account("u3", "Cat"))
    api.friends_set_enabled("u3", True)
    wait_for(lambda: api.friends_open()["state"]["connected"])

    def friend(**activity) -> None:
        mock.lists[mock.known[-1]] = {"friends": [{"id": BOB, "name": "Bob", "status": "online", "activity": {
            "kind": "multiplayer", "version": "1.21.4", "loader": "vanilla", "host": "mc.example.org", "port": 25570,
            **activity}}]}
        api.friends_unblock("u3", BOB)  # Any action refreshes the list.

    friend()
    plan = api.friends_join_plan("u3", BOB, "1.21.4", "vanilla")
    check("a matching version is exact", plan["ok"] and plan["exact"] and plan["join"] == {"host": "mc.example.org", "port": 25570}, repr(plan))
    plan = api.friends_join_plan("u3", BOB, "1.20.1", "vanilla")
    check("a mismatch offers the installed match", not plan["exact"] and plan["options"][0]["version"] == "1.21.4"
          and plan["options"][0]["installed"], repr(plan))
    friend(version="1.19.4", loader="optimized")
    plan = api.friends_join_plan("u3", BOB, "1.21.4", "vanilla")
    check("a missing version is marked as an install", [o["installed"] for o in plan["options"]] == [False], repr(plan))
    friend(version="1.19.4", loader="fabric")
    check("a selected but uninstalled match needs no question",
          api.friends_join_plan("u3", BOB, "1.19.4", "fabric")["exact"])
    for label, bad in (("hidden", {"host": None}), ("private", {"host": "10.0.0.5"}), ("hostile", {"host": "--demo"}),
                       ("bad port", {"port": 0}), ("single-player", {"kind": "singleplayer"})):
        friend(**bad)
        check(f"a {label} server cannot be joined", "can join any more" in api.friends_join_plan("u3", BOB, "1.21.4", "vanilla").get("error", ""))
    friend()
    for args in ((None, None, None, None), ("u3", "x", "1.21.4", "vanilla"), ("u1", BOB, "1.21.4", "vanilla"),
                 ("u3", BOB, {}, [])):
        result = api.friends_join_plan(*args)
        check(f"odd arguments {str(args)[:30]} are handled", result.get("ok") is False or not result["exact"])
    api._game = FakeGame(tmp / "game.log")
    check("a running game refuses the join", "already running" in api.friends_join_plan("u3", BOB, "1.21.4", "vanilla")["error"])
    check("and play() itself refuses too", "already running" in api.play(
        "1.21.4", "vanilla", 2048, {"host": "mc.example.org", "port": 25570})["error"])
    api._friends_close()


def test_invite(tmp: Path, mock: MockService) -> None:
    print("\nInviting and being invited\n")
    api, _window = make_api(tmp)
    api._set_account(account("u4", "Dot"))
    api.friends_set_enabled("u4", True)
    wait_for(lambda: api.friends_open()["state"]["connected"])
    secret = mock.known[-1]
    server = {"kind": "multiplayer", "version": "1.21.4", "loader": "vanilla", "host": "mc.example.org", "port": 25570}

    def lists(status: str = "online", **more) -> None:
        mock.lists[secret] = {"friends": [{"id": BOB, "name": "Bob", "status": status, "activity": {"kind": "launcher"}}], **more}
        api.friends_unblock("u4", BOB)  # Any action refreshes the list.

    invites = lambda: [p for _s, a, p in mock.calls if a == "invite"]  # noqa: E731
    asked: list[str] = []
    answer = [False]
    api._confirm = lambda _title, message, **_kw: bool(asked.append(message)) or answer[0]
    lists("offline")
    check("an offline friend is explained", "is offline" in api.friends_invite("u4", BOB)["error"])
    lists()
    check("being in the launcher is explained", "Join a multiplayer server first" in api.friends_invite("u4", BOB)["error"])
    api._game = FakeGame(tmp / "game.log")
    api._friends_launched(api._game, "u4", "1.21.4", "vanilla", tmp, ("192.168.1.5", 25565))
    check("a home-network server is explained", "your own network" in api.friends_invite("u4", BOB)["error"])
    api._friends_launched(api._game, "u4", "1.21.4", "vanilla", tmp, ("play.example.net", 25565))
    check("with sharing off it asks, naming the server", api.friends_invite("u4", BOB) == {"ok": False, "cancelled": True}
          and "Invite Bob to play.example.net?" in asked[0] and not invites())
    answer[0] = True
    check("then it is sent", api.friends_invite("u4", BOB)["ok"] and invites()[-1]["activity"]["host"] == "play.example.net")
    api.friends_set_share("u4", True)
    asked.clear()
    check("with sharing on there is nothing to ask", api.friends_invite("u4", BOB)["ok"] and not asked and len(invites()) == 2)
    for bad in ((None, None), ("u1", BOB), ("u4", "x"), ("u4", {})):
        check(f"odd arguments {str(bad)[:20]} are handled", api.friends_invite(*bad)["ok"] is False)

    flashes: list[object] = []
    real, api_friends.dialogs.flash = api_friends.dialogs.flash, flashes.append
    try:
        lists(invites=[{"id": BOB, "name": "Bob", "at": 1000, "activity": server}])
        lists(invites=[{"id": BOB, "name": "Bob", "at": 1000, "activity": server}])
        check("an invite reaches the page and blinks the taskbar once",
              api.friends_open()["state"]["invites"][0]["name"] == "Bob" and len(flashes) == 1, repr(flashes))
        state = api.friends_open()["state"]
        api._friends_changed({**state, "connected": False, "invites": []})
        api._friends_changed(state)
        check("and not again when the connection comes back", len(flashes) == 1, repr(len(flashes)))
        check("a running game is explained", "already running" in api.friends_invite_plan("u4", BOB, 1000, "1.21.4", "vanilla")["error"])
        api._game = None
        plan = api.friends_invite_plan("u4", BOB, 1000, "1.21.4", "vanilla")
        check("accepting plans a join to the invited server", plan["ok"] and plan["exact"]
              and plan["join"] == {"host": "mc.example.org", "port": 25570}, repr(plan))
        check("though Bob's own server is not shared", "can join any more" in
              api.friends_join_plan("u4", BOB, "1.21.4", "vanilla")["error"])
        check("another version asks first", not api.friends_invite_plan("u4", BOB, 1000, "1.20.1", "vanilla")["exact"])
        check("dismissing clears it", api.friends_dismiss_invite("u4", BOB, 1000)["state"]["invites"] == [])
        lists()
        check("an invite that ended is explained", "over" in api.friends_invite_plan("u4", BOB, 1000, "1.21.4", "vanilla")["error"])
        lists(invites=[{"id": BOB, "name": "Bob", "at": 2000, "activity": server}])
        check("the next one blinks again", len(flashes) == 2)
    finally:
        api_friends.dialogs.flash = real
    real(object())  # No launcher window here: must simply do nothing.
    check("odd dismissals are handled", all(isinstance(api.friends_dismiss_invite("u4", a, b).get("ok"), bool)
                                            for a, b in ((None, None), ([], {}), (BOB, "x"))))
    api._friends_close()


def test_online(tmp: Path) -> None:
    print("\nA friend came online\n")
    api, window = make_api(tmp)
    idle, real = api_friends.idle, api_friends.idle.in_front
    told: list[tuple] = []

    class FakeTray:
        def notify(self, *text) -> None:
            told.append(text)

    api._tray = FakeTray()
    try:
        idle.in_front = lambda: False
        for names, text in ((["Bob"], "Bob is online"), (["Bob", "Zoe"], "Bob and Zoe are online"), (["A", "B", "C"], "A, B and C are online"),
                            (list("ABCDE"), "A, B and 3 other friends are online")):
            api._friends_online(names)
            check(text, told[-1][0] == text, repr(told[-1]))
        idle.in_front = lambda: True
        count = len(told)
        api._friends_online(['Bob"</script>'])
        check("said in the window instead when it is in front", len(told) == count and "friends.onOnline(" in window.scripts[-1])
    finally:
        idle.in_front = real
    api._friends_close()

    import inspect
    from gui_web import tray

    class NoForm:
        native = None

    quiet = tray.Tray(NoForm(), lambda: None, lambda: None, lambda: "")
    for act in (lambda: quiet.keep(True), lambda: quiet.notify("a", "b"), quiet.close):
        act()
    check("a window without WinForms is no problem", quiet.kept is False)
    check("the tray is not in core", "webview" not in inspect.getsource(friends))


def test_notes(tmp: Path, mock: MockService) -> None:
    print("\nNicknames and favourites\n")
    api, window = make_api(tmp)
    api._set_account(account("u8", "Ned"))
    api.friends_set_enabled("u8", True)
    wait_for(lambda: window.states() and window.states()[-1]["connected"])
    mock.lists[mock.known[-1]] = {"friends": [{"id": BOB, "name": "Bob", "status": "online"}]}
    api._friends.add("u8", "MF-FGHJK-67890")
    check("kept", api.friends_set_note("u8", BOB, "  Γιώργος\n ", True, False)["state"]["friends"][0]["nickname"] == "Γιώργος")
    for args in (("u8", "../x", "a", True, True), ("u9", BOB, "a", True, True), ("u8", None, "a", True, True), (None, BOB, "a", 1, 1)):
        check(f"refused for {str(args[:2])[:20]}", api.friends_set_note(*args)["ok"] is False)
    odd = api.friends_set_note("u8", BOB, {"x": 1}, "yes", 1)["state"]["friends"][0]
    check("odd values mean nothing", (odd["nickname"], odd["favourite"], odd["muted"]) == ("", False, False))
    check("the notice is off until chosen", api.friends_open()["state"]["onlineNotice"] is False
          and api.friends_set_online_notice("u8", True)["state"]["onlineNotice"] is True)
    check("the tray says who is around", api._tray_status() == "1 friend online", api._tray_status())
    api.friends_set_mode("u8", "hidden")
    check("or that nobody sees you", api._tray_status() == "Appearing offline")
    api._friends_close()


def test_chime(tmp: Path) -> None:
    """A game in fullscreen hides the card and the taskbar; only a sound gets through."""
    print("\nThe sound for an invite\n")
    api, _window = make_api(tmp)
    now, front, chimes = [1000.0], [False], []
    api._f_clock = lambda: now[0]
    dialogs, idle = api_friends.dialogs, api_friends.idle
    real = dialogs.flash, dialogs.chime, idle.in_front
    dialogs.flash, dialogs.chime, idle.in_front = lambda _w: None, lambda: chimes.append(now[0]), lambda: front[0]
    serial = iter(range(1, 1000))

    def arrives(sender: str = BOB, wait: float = 600.0, **more) -> int:
        """How many sounds one new invite makes."""
        now[0] += wait
        before = len(chimes)
        state = {"friends": [{"id": BOB}, {"id": CAT}], "blocked": [], "mode": "auto", "inviteSound": True,
                 "invites": [{"id": sender, "name": "Bob", "at": next(serial)}], **more}
        for _poll in range(3):
            api._friends_changed(state)
        return len(chimes) - before

    try:
        check("an invite makes one sound, however often it is polled", arrives() == 1)
        check("not when the launcher is what they are looking at", front.__setitem__(0, True) or arrives() == 0)
        front[0] = False
        check("not when the sound is off", arrives(inviteSound=False) == 0)
        check("not while appearing offline", arrives(mode="hidden") == 0)
        check("not for someone blocked", arrives(blocked=[{"id": BOB}]) == 0)
        check("not for someone muted", arrives(friends=[{"id": BOB, "muted": True}, {"id": CAT}]) == 0)
        check("not for someone who is no friend", arrives("e" * 64) == 0)
        check("Away still hears it", arrives(mode="away") == 1)
        check("a friend pressing Invite again and again is one sound", arrives(wait=31.0) == 0 and arrives(CAT, wait=5.0) == 0)
        check("later it sounds again", arrives(wait=61.0) == 1)
        dialogs.chime = lambda: 1 / 0
        api._friends_changed({"friends": [], "blocked": [], "mode": "auto", "inviteSound": True, "invites": []})
    finally:
        dialogs.flash, dialogs.chime, idle.in_front = real
    api._friends_close()

    played: list[tuple] = []

    class Quiet:
        SND_ALIAS, SND_ASYNC, SND_NODEFAULT = 0x10000, 1, 2

        @staticmethod
        def PlaySound(sound, flags) -> None:
            played.append((sound, flags))
            raise RuntimeError("Failed to play sound")

    saved, dialogs.winsound = dialogs.winsound, Quiet
    try:
        CHIME()
        dialogs.winsound = None
        CHIME()
    finally:
        dialogs.winsound = saved
    check("it is Windows' own notification sound, and never waits or fails",
          len(played) == 1 and played[0][0] == "Notification.Default" and played[0][1] & 0x10003 == 0x10003, repr(played))


def test_wiring() -> None:
    print("\nWiring\n")
    page = ROOT / "gui_web" / "web"
    index = (page / "index.html").read_text(encoding="utf-8")
    script = (page / "friends.js").read_text(encoding="utf-8")
    check("the page loads the tab after its helpers", 0 < index.find('src="extra.js"') < index.find('src="friends.js"')
          and 'href="friends.css"' in index)
    used = set(re.findall(r"[\"'.](friends_[a-z_]+)", script))
    missing = [name for name in used if not callable(getattr(web.Api, name, None))]
    check("every bridge call exists", len(used) >= 16 and not missing, repr(missing))
    check("friend text is never parsed as HTML", not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", script))
    log = (Path(_APPDATA.name) / "MaestroLauncher" / "launcher.log").read_text(encoding="utf-8")
    check("the launcher log holds no server, code, secret or friend id", log and not re.search(
        r"example\.(net|org)|MF-|mfs_|ABCDE12345|" + BOB, log), log[-300:])
    check("Play still launches through core.launch", web.launch is launch)


def main() -> int:
    mock = MockService()
    api_friends.dialogs.chime = lambda: None  # No sounds from a test run.
    os.environ["MAESTRO_FRIENDS_URL"] = mock.url
    try:
        with tempfile.TemporaryDirectory(prefix="maestro-gui-friends-", ignore_cleanup_errors=True) as name:
            for part in ("a", "b", "c"):
                (Path(name) / part).mkdir()
            test_accounts_and_actions(Path(name) / "a", mock)
            test_activity(Path(name) / "b")
            test_join(Path(name) / "c", mock)
            test_invite(Path(name) / "c", mock)
            test_notes(Path(name) / "c", mock)
            os.environ.pop("MAESTRO_FRIENDS_URL")
            test_chime(Path(name) / "b")
            test_online(Path(name) / "b")
            test_unset(Path(name) / "a")
        test_wiring()
    finally:
        mock.close()
        logging.shutdown()
    print(f"\n{_passed} passed, {_failed} failed")
    print("FAILED" if _failed else "PASSED")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
