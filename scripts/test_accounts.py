"""Multi-account store test (core/accounts.py) plus the auth.py fixes it relies on.

Uses fake tokens in temporary folders only; never touches a real login.

    python scripts/test_accounts.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from core import accounts, auth  # noqa: E402
from core.accounts import (  # noqa: E402
    AccountNeedsSignIn,
    AccountNotFound,
    STORE_FILENAME,
)
from core.auth import Account, AuthError, AuthOffline, LoginCancelled, LoginRequired  # noqa: E402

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


def acct(n: int, token: str | None = None) -> Account:
    return Account(
        username=f"Player{n}",
        uuid=f"0000000{n}-0000-0000-0000-00000000000{n}",
        access_token=f"fake-access-{n}",
        refresh_token=token or f"fake-refresh-{n}",
    )


def write_old(directory: Path, a: Account) -> Path:
    path = directory / auth.ACCOUNT_FILENAME
    path.write_text(json.dumps({
        "username": a.username, "uuid": a.uuid, "refresh_token": a.refresh_token,
    }), encoding="utf-8")
    return path


def raw_store(directory: Path) -> dict:
    return json.loads((directory / STORE_FILENAME).read_text(encoding="utf-8"))


def test_dpapi() -> None:
    print("DPAPI")
    blob, protection = accounts.protect_token("fake-secret-token")
    check("protection is dpapi on Windows", protection == ("dpapi" if sys.platform == "win32" else "plain"))
    check("the token is not stored in clear", "fake-secret-token" not in blob)
    check("round-trips", accounts.unprotect_token(blob, protection) == "fake-secret-token")
    blob2, _ = accounts.protect_token("fake-secret-token")
    check("each encryption differs (salted)", blob2 != blob or protection == "plain")
    if protection == "dpapi":
        tampered = blob[:-8] + ("A" * 8 if not blob.endswith("A" * 8) else "B" * 8)
        try:
            accounts.unprotect_token(tampered, "dpapi")
            check("a tampered blob is refused", False)
        except (OSError, ValueError):
            check("a tampered blob is refused", True)


def test_migration(root: Path) -> None:
    print("Migration")
    d = root / "mig"
    d.mkdir()
    old = acct(1)
    old_path = write_old(d, old)
    check("migrate() imports the old file", accounts.migrate(d) is True)
    check("the new store exists", (d / STORE_FILENAME).exists())
    check("the old file is renamed .migrated", not old_path.exists() and (d / "maestro_account.json.migrated").exists())
    active = accounts.get_active(d)
    check("the imported account is active", active is not None and active.uuid == old.uuid and active.username == "Player1")
    check("its token survives without a new sign in", accounts.load_token(d, old.uuid) == "fake-refresh-1")
    check("the store does not hold the token in clear", "fake-refresh-1" not in (d / STORE_FILENAME).read_text("utf-8"))
    check("migrate() is idempotent", accounts.migrate(d) is False and len(accounts.list_accounts(d)) == 1)

    # Crash between writing the store and renaming the old file.
    d2 = root / "mig_crash"
    d2.mkdir()
    write_old(d2, old)
    accounts.migrate(d2)
    # Simulate the crash: the old file is still there next to a finished store.
    shutil.copyfile(d2 / "maestro_account.json.migrated", d2 / auth.ACCOUNT_FILENAME)
    accounts.migrate(d2)
    check("a half-finished migration is completed", not (d2 / auth.ACCOUNT_FILENAME).exists())
    check("without a duplicate account", len(accounts.list_accounts(d2)) == 1)
    check("the earlier .migrated copy is kept, not overwritten",
          len(list(d2.glob("maestro_account.json.migrated*"))) == 2)

    # Corrupt old file: nothing imported, nothing deleted.
    d3 = root / "mig_corrupt_old"
    d3.mkdir()
    (d3 / auth.ACCOUNT_FILENAME).write_text("{ not json", encoding="utf-8")
    check("a corrupt old file imports nothing", accounts.migrate(d3) is False and accounts.list_accounts(d3) == [])
    check("and is left in place", (d3 / auth.ACCOUNT_FILENAME).exists())

    # Corrupt new store: renamed aside, never deleted, old file then imported.
    d4 = root / "mig_corrupt_new"
    d4.mkdir()
    (d4 / STORE_FILENAME).write_text("garbage{", encoding="utf-8")
    write_old(d4, acct(2))
    check("a corrupt store triggers re-import", accounts.migrate(d4) is True)
    aside = list(d4.glob(STORE_FILENAME + ".corrupt-*"))
    check("the corrupt store is kept aside", len(aside) == 1 and aside[0].read_text("utf-8") == "garbage{")
    check("the account is usable", accounts.load_token(d4, acct(2).uuid) == "fake-refresh-2")

    # Empty folder: no files appear just from reading.
    d5 = root / "mig_empty"
    d5.mkdir()
    check("an empty folder lists nothing", accounts.list_accounts(d5) == [] and accounts.get_active(d5) is None)
    check("reading creates no store", not (d5 / STORE_FILENAME).exists())

    # Newer format is refused, not clobbered.
    d6 = root / "mig_newer"
    d6.mkdir()
    (d6 / STORE_FILENAME).write_text(json.dumps({"format": 99, "active": None, "accounts": []}), "utf-8")
    try:
        accounts.list_accounts(d6)
        check("a newer store format is refused", False)
    except accounts.AccountStoreError as exc:
        check("a newer store format is refused", "newer" in str(exc))
    check("and left untouched", raw_store(d6)["format"] == 99)


def test_add_switch_remove(root: Path) -> None:
    print("Add / switch / remove")
    d = root / "multi"
    a1, a2, a3 = acct(1), acct(2), acct(3)
    accounts.add_or_update(d, a1)
    accounts.add_or_update(d, a2)
    check("a new account becomes active", accounts.get_active(d).uuid == a2.uuid)
    accounts.add_or_update(d, a3, make_active=False)
    check("make_active=False keeps the active one", accounts.get_active(d).uuid == a2.uuid)
    check("three accounts listed", len(accounts.list_accounts(d)) == 3)
    check("exactly one is_active", sum(a.is_active for a in accounts.list_accounts(d)) == 1)

    accounts.add_or_update(d, acct(1, token="fake-refresh-1-new"))
    check("same uuid replaces the token", accounts.load_token(d, a1.uuid) == "fake-refresh-1-new")
    check("and does not duplicate", len(accounts.list_accounts(d)) == 3)
    check("and is active", accounts.get_active(d).uuid == a1.uuid)

    accounts.set_active(d, a3.uuid)
    check("set_active switches", accounts.get_active(d).uuid == a3.uuid)
    try:
        accounts.set_active(d, "nope")
        check("set_active on an unknown uuid raises", False)
    except AccountNotFound:
        check("set_active on an unknown uuid raises AccountNotFound", True)

    new_active = accounts.remove(d, a3.uuid)
    check("removing the active one picks the most recently used",
          new_active is not None and new_active.uuid == a1.uuid, repr(new_active))
    try:
        accounts.load_token(d, a3.uuid)
        check("a removed account's token is gone", False)
    except AccountNotFound:
        check("a removed account's token is gone", True)
    check("removing a non-active one keeps the active", accounts.remove(d, a2.uuid).uuid == a1.uuid)
    check("removing an unknown uuid is harmless", accounts.remove(d, "nope").uuid == a1.uuid)
    check("removing the last leaves none active", accounts.remove(d, a1.uuid) is None and accounts.get_active(d) is None)
    check("no tokens remain on disk", raw_store(d)["accounts"] == [])
    check("the repr has no token", "fake" not in repr(accounts.list_accounts(d)))


def test_incomplete_store(root: Path) -> None:
    print("\nA store without an active account\n")
    d = root / "incomplete"
    d.mkdir()
    rows = [{"uuid": "u1", "username": "A"}, {"uuid": "u2", "username": "B"}]
    accounts.store_path(d).write_text(json.dumps({"format": 1, "accounts": rows}), encoding="utf-8")
    try:
        left = accounts.remove(d, "u2")
    except Exception as exc:  # noqa: BLE001 -- the GUI only knows AuthError
        left = exc
    check("removing an account still works", left is None, repr(left))
    check("and keeps the other one", [a.uuid for a in accounts.list_accounts(d)] == ["u1"])


def test_refresh(root: Path) -> None:
    print("Refresh")
    d = root / "refresh"
    a1, a2 = acct(1), acct(2)
    accounts.add_or_update(d, a1)
    accounts.add_or_update(d, a2)
    original = auth.refresh
    seen: list[str] = []

    def fake_refresh(client_id: str, refresh_token: str) -> Account:
        seen.append(refresh_token)
        n = 1 if refresh_token.startswith("fake-refresh-1") else 2
        return Account(f"Player{n}", acct(n).uuid, f"access-new-{n}", refresh_token + "-r")

    try:
        auth.refresh = fake_refresh
        got = accounts.ensure_fresh("cid", d, a1.uuid)
        check("ensure_fresh returns a fresh access token", got.access_token == "access-new-1")
        check("it used account 1's token", seen[-1] == "fake-refresh-1")
        check("account 1's rotated token saved", accounts.load_token(d, a1.uuid) == "fake-refresh-1-r")
        check("account 2's token untouched", accounts.load_token(d, a2.uuid) == "fake-refresh-2")
        got2 = accounts.refresh_active("cid", d)
        check("refresh_active refreshes the active account (2)", got2.uuid == a2.uuid and seen[-1] == "fake-refresh-2")
        check("and only its token rotates",
              accounts.load_token(d, a2.uuid) == "fake-refresh-2-r" and accounts.load_token(d, a1.uuid) == "fake-refresh-1-r")

        # Microsoft answering with a different account must never cross slots.
        auth.refresh = lambda c, t: Account("Other", acct(9).uuid, "x", "fake-refresh-9")
        try:
            accounts.ensure_fresh("cid", d, a1.uuid)
            check("a mismatched uuid is refused", False)
        except AuthError:
            check("a mismatched uuid is refused", accounts.load_token(d, a1.uuid) == "fake-refresh-1-r")

        # Dead login: flagged, kept.
        def dead(c: str, t: str) -> Account:
            raise LoginRequired("The saved login could not be renewed. Sign in again.")

        auth.refresh = dead
        try:
            accounts.ensure_fresh("cid", d, a1.uuid)
            check("LoginRequired surfaces", False)
        except AccountNeedsSignIn as exc:
            check("LoginRequired becomes AccountNeedsSignIn", exc.uuid == a1.uuid and isinstance(exc, LoginRequired))
        flagged = {a.uuid: a for a in accounts.list_accounts(d)}
        check("the account stays listed, flagged", flagged[a1.uuid].needs_sign_in is True)
        check("the other account is not flagged", flagged[a2.uuid].needs_sign_in is False)
        check("its token is kept for a later retry", accounts.load_token(d, a1.uuid) == "fake-refresh-1-r")

        # Offline: nothing changes.
        before = (d / STORE_FILENAME).read_text("utf-8")

        def offline(c: str, t: str) -> Account:
            raise AuthOffline("offline")

        auth.refresh = offline
        try:
            accounts.ensure_fresh("cid", d, a2.uuid)
            check("offline surfaces as AuthOffline", False)
        except AuthOffline:
            check("offline surfaces as AuthOffline", True)
        check("offline changes nothing on disk", (d / STORE_FILENAME).read_text("utf-8") == before)

        # A successful refresh clears the flag; re-adding also does.
        auth.refresh = fake_refresh
        accounts.ensure_fresh("cid", d, a1.uuid)
        check("a later successful refresh clears the flag",
              not {a.uuid: a for a in accounts.list_accounts(d)}[a1.uuid].needs_sign_in)
    finally:
        auth.refresh = original

    # Undecryptable token (folder copied from another PC/user).
    d2 = root / "undecryptable"
    accounts.add_or_update(d2, a1)
    data = raw_store(d2)
    data["accounts"][0]["refresh_token_protected"] = "AAAA" * 10
    (d2 / STORE_FILENAME).write_text(json.dumps(data), "utf-8")
    try:
        accounts.load_token(d2, a1.uuid)
        check("an undecryptable token raises AccountNeedsSignIn", False)
    except AccountNeedsSignIn as exc:
        check("an undecryptable token raises AccountNeedsSignIn", "Sign in again" in str(exc))
    check("and the account is flagged on disk", raw_store(d2)["accounts"][0]["needs_sign_in"] is True)
    check("no active account -> LoginRequired", _raises(lambda: accounts.refresh_active("c", root / "none"), LoginRequired))


def _raises(fn, kind) -> bool:
    try:
        fn()
    except kind:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


def test_concurrency(root: Path) -> None:
    print("Concurrency")
    d = root / "threads"
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(10):
                accounts.add_or_update(d, acct(n, token=f"fake-refresh-{n}-{i}"), make_active=False)
                accounts.save_rotated_token(d, acct(n).uuid, f"fake-refresh-{n}-final{i}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(1, 7)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("no thread errored", not errors, repr(errors[:1]))
    listed = accounts.list_accounts(d)
    check("no account was lost to a clobbered write", len(listed) == 6, str(len(listed)))
    check("every account kept its own last token",
          all(accounts.load_token(d, acct(n).uuid) == f"fake-refresh-{n}-final9" for n in range(1, 7)))
    check("no lock or temp files left behind",
          not list(d.glob("*.lock")) and not list(d.glob(".*.tmp")), str(list(d.iterdir())))

    # Concurrent refreshes of the SAME account serialise; the final token is the last rotation.
    original = auth.refresh
    calls: list[str] = []
    lock = threading.Lock()

    def slow(c: str, t: str) -> Account:
        with lock:
            calls.append(t)
        return Account("Player1", acct(1).uuid, "a", t + "+")

    try:
        auth.refresh = slow
        accounts.save_rotated_token(d, acct(1).uuid, "fake-r")
        ts = [threading.Thread(target=accounts.ensure_fresh, args=("c", d, acct(1).uuid)) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        check("each refresh used the previous rotated token",
              sorted(calls) == ["fake-r", "fake-r+", "fake-r++", "fake-r+++", "fake-r++++"], repr(calls))
        check("the final token is the last rotation", accounts.load_token(d, acct(1).uuid) == "fake-r+++++")
    finally:
        auth.refresh = original


def test_auth_fixes(root: Path) -> None:
    print("auth.py")
    import minecraft_launcher_lib as mll

    original = mll.microsoft_account.complete_refresh
    original_ask = mll.microsoft_account.refresh_authorization_token
    try:
        for exc_type in (requests.ConnectionError, requests.Timeout):
            def boom(*a, _e=exc_type, **k):
                raise _e("network down with fake-secret in it")
            mll.microsoft_account.complete_refresh = boom
            try:
                auth.refresh("cid", "fake-secret")
                check(f"{exc_type.__name__} raises", False)
            except LoginRequired:
                check(f"{exc_type.__name__} is NOT LoginRequired", False)
            except AuthOffline as exc:
                check(f"{exc_type.__name__} -> AuthOffline", "offline" in str(exc) and "fake-secret" not in str(exc))

        def keyerr(*a, **k):
            raise KeyError("Token")
        mll.microsoft_account.complete_refresh = keyerr
        try:
            auth.refresh("cid", "fake-secret")
        except LoginRequired:
            check("a later-hop KeyError does not wipe the login", False)
        except AuthError:
            check("a later-hop KeyError is a plain AuthError", True)

        def invalid(*a, **k):
            raise mll.exceptions.InvalidRefreshToken()
        mll.microsoft_account.complete_refresh = invalid
        mll.microsoft_account.refresh_authorization_token = lambda *a: {"error": "invalid_grant"}
        check("an invalid refresh token is still LoginRequired",
              _raises(lambda: auth.refresh("cid", "fake"), LoginRequired))
        for name in ("temporarily_unavailable", "server_error"):
            mll.microsoft_account.refresh_authorization_token = lambda *a, _n=name: {"error": _n}
            try:
                auth.refresh("cid", "fake")
                check(f"{name} raises", False)
            except AuthError as exc:
                check(f"{name} at Microsoft does not end the login", not isinstance(exc, LoginRequired), repr(exc))

        def dropped(*_a: object) -> dict:
            raise requests.ConnectionError()
        mll.microsoft_account.refresh_authorization_token = dropped
        check("the connection going away in between is offline", _raises(lambda: auth.refresh("cid", "fake"), AuthOffline))
        used = []

        def second_time(_client: str, _secret: object, _uri: object, token: str) -> dict:
            used.append(token)
            if token == "old":
                raise mll.exceptions.InvalidRefreshToken()
            return {"name": "A", "id": "1", "access_token": "x", "refresh_token": "newest"}
        mll.microsoft_account.complete_refresh = second_time
        mll.microsoft_account.refresh_authorization_token = lambda *_a: {"access_token": "y", "refresh_token": "new"}
        try:
            renewed = auth.refresh("cid", "old").refresh_token
        except AuthError as exc:
            renewed = repr(exc)
        check("a login that works on the second try is used, not thrown away", renewed == "newest" and used == ["old", "new"], renewed)
        mll.microsoft_account.complete_refresh = invalid
        try:
            auth.refresh("cid", "old")
        except AuthError as exc:
            check("and it is not asked for ever", not isinstance(exc, LoginRequired), repr(exc))

        # login_or_refresh keeps the saved login when offline.
        d = root / "legacy"
        auth.save_account(acct(1), d)
        mll.microsoft_account.complete_refresh = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError())
        check("login_or_refresh offline raises AuthOffline",
              _raises(lambda: auth.login_or_refresh("cid", d, open_browser=False, timeout=1), AuthOffline))
        check("and keeps the saved file", auth.load_account(d) is not None)
        check("save_account leaves no temp files", not list(d.glob(".*.tmp")))
    finally:
        mll.microsoft_account.complete_refresh = original
        mll.microsoft_account.refresh_authorization_token = original_ask

    # prompt=select_account in the URL login() builds.
    opened: list[str] = []
    orig_open, orig_wait = auth.webbrowser.open, auth._wait_for_redirect

    def fake_open(url: str) -> bool:
        opened.append(url)
        return True

    def fake_wait(*a, **k) -> str:
        k["ready"]()
        raise LoginCancelled("test stop")

    try:
        auth.webbrowser.open = fake_open
        auth._wait_for_redirect = fake_wait
        for flag in (True, False):
            try:
                auth.login("00000000-0000-0000-0000-000000000000", select_account=flag)
            except LoginCancelled:
                pass
        q_on = urllib.parse.parse_qs(urllib.parse.urlsplit(opened[0]).query)
        q_off = urllib.parse.parse_qs(urllib.parse.urlsplit(opened[1]).query)
        check("select_account=True adds prompt=select_account", q_on.get("prompt") == ["select_account"], opened[0][:80])
        check("the PKCE/state parameters survive", "code_challenge" in q_on and "state" in q_on and "client_id" in q_on)
        check("select_account=False adds no prompt", "prompt" not in q_off)
        replaced = auth._with_query_param("https://x/a?prompt=login&b=1", "prompt", "select_account")
        check("an existing prompt is replaced, not duplicated",
              urllib.parse.parse_qs(urllib.parse.urlsplit(replaced).query) == {"prompt": ["select_account"], "b": ["1"]})

        # accounts.sign_in stores the new account and defaults to the picker.
        opened.clear()
        _raises(lambda: accounts.sign_in("00000000-0000-0000-0000-000000000000", root / "si"), LoginCancelled)
        check("accounts.sign_in shows the account picker", "prompt=select_account" in opened[0])
    finally:
        auth.webbrowser.open, auth._wait_for_redirect = orig_open, orig_wait


def test_forgotten_logins(root: Path) -> None:
    print("Removed and renewed logins")
    d = root / "archived"
    d.mkdir()
    write_old(d, acct(1))
    accounts.migrate(d)
    accounts.add_or_update(d, acct(2))
    other = write_old(d, acct(2)).replace(d / "maestro_account.json.migrated2")
    accounts.remove(d, acct(1).uuid)
    check("removing an account also deletes the old file with its login",
          not (d / "maestro_account.json.migrated").exists() and other.exists(), repr(list(d.iterdir())))

    accounts.add_or_update(d, acct(2))
    unlink = Path.unlink

    def held(path: Path, *args: object, **kwargs: object) -> None:
        if path.name == other.name:
            raise PermissionError(13, "held")
        unlink(path, *args, **kwargs)

    Path.unlink = held
    try:
        check("an old file that can't be deleted is said", _raises(lambda: accounts.remove(d, acct(2).uuid), AuthError))
    finally:
        Path.unlink = unlink
    check("and the account is still there to be removed again", [a.uuid for a in accounts.list_accounts(d)] == [acct(2).uuid])
    accounts.remove(d, acct(2).uuid)
    check("which then works", not accounts.list_accounts(d) and not other.exists())

    d = root / "renewed"
    accounts.add_or_update(d, acct(1))
    original = auth.refresh

    def refused(_client: str, _token: str) -> Account:
        accounts.add_or_update(d, acct(1, token="fake-refresh-1-second"))  # Signed in again meanwhile.
        raise LoginRequired("refused")

    try:
        auth.refresh = refused
        _raises(lambda: accounts.ensure_fresh("cid", d, acct(1).uuid), AuthError)
    finally:
        auth.refresh = original
    check("an old login being refused does not flag the new one", not accounts.list_accounts(d)[0].needs_sign_in)

    write = os.write

    def full(_fd: int, _data: bytes) -> int:
        raise OSError(28, "No space left on device")

    d = root / "lock"
    d.mkdir()
    try:
        os.write = full
        try:
            with accounts._store_lock(d):
                held = True
        except Exception:  # noqa: BLE001
            held = False
    finally:
        os.write = write
    check("the lock works on a full drive", held)
    with accounts._store_lock(d):
        check("and is let go of again", True)


def test_redirect_page() -> None:
    print("The page the browser ends on")
    import socket
    import urllib.error
    import urllib.request

    for sent, words in (("right", "Signed in"), ("wrong", "Login failed")):
        with socket.socket() as probe:
            probe.bind(("localhost", 0))
            port = probe.getsockname()[1]
        address = f"http://localhost:{port}/callback"
        got: list[str] = []
        waiter = threading.Thread(target=lambda: got.append(auth._wait_for_redirect(address, 10, state="right")))
        waiter.start()
        page = ""
        for _ in range(50):
            try:
                page = urllib.request.urlopen(f"{address}?code=x&state={sent}", timeout=5).read().decode()
            except urllib.error.HTTPError as exc:
                page = exc.read().decode()
            except OSError:
                time.sleep(0.05)
                continue
            break
        waiter.join(10)
        check(f"a {sent} state says {words}", words in page and bool(got), page[:200])


def test_port_in_use() -> None:
    print("Another program on the login's port")
    import socket
    from http.server import BaseHTTPRequestHandler, HTTPServer

    other = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)  # Shares its port, as every Python web server does.
    opened: list[str] = []
    real = auth.webbrowser.open
    auth.webbrowser.open = lambda url: opened.append(url) or True
    try:
        auth.login("00000000-0000-0000-0000-000000000000", f"http://127.0.0.1:{other.server_port}/callback", timeout=1.5)
        said = ""
    except AuthError as exc:
        said = str(exc)
    finally:
        auth.webbrowser.open = real
        other.server_close()
    check("it is said at once, and the login does not go to that program", "already be using that port" in said, said)
    check("the browser is not opened for nothing", opened == [], repr(opened))

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    works = []
    for _ in range(2):  # A second login right after the first.
        def go() -> None:
            with socket.create_connection(("127.0.0.1", port), 5) as browser:
                browser.sendall(b"GET /callback?code=x HTTP/1.0\r\n\r\n")
                while browser.recv(4096):
                    pass
        browser = threading.Thread(target=go)
        works.append(auth._wait_for_redirect(f"http://127.0.0.1:{port}/callback", 10, ready=browser.start))
        browser.join(5)
    check("signing in again right away works", len(works) == 2)

    import minecraft_launcher_lib as mll
    original = mll.microsoft_account.complete_login

    def no_xbox(*_a: object, **_k: object) -> None:
        raise KeyError("Token")

    try:
        mll.microsoft_account.complete_login = no_xbox
        auth._exchange_code("cid", "http://localhost/callback", "code", "verifier")
    except AuthError as exc:
        check("Xbox saying no is not blamed on the launcher's setup", "xbox.com" in str(exc) and "redirect" not in str(exc), str(exc))
    finally:
        mll.microsoft_account.complete_login = original


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="maestro-accounts-", dir=SCRATCH))
    print(f"Temp folder: {root}")
    test_dpapi()
    test_migration(root)
    test_add_switch_remove(root)
    test_incomplete_store(root)
    test_refresh(root)
    test_concurrency(root)
    test_auth_fixes(root)
    test_forgotten_logins(root)
    test_redirect_page()
    test_port_in_use()
    print(f"\n{_passed} passed, {_failed} failed")
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
