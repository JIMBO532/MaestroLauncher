"""GUI acceptance test for the web frontend's Python side (``gui_web/app.py``).

Headless: no window is created, nothing touches the network, and no login is
needed. ``Api`` is driven directly with a fake window that records every
script it would have run in the page, and the core calls a job makes are
monkeypatched to fail on cue.

The failure paths are what this file is mostly about. Every long job takes a
busy flag that locks the page's inputs; a job that fails without releasing it
leaves the launcher locked with no way back short of a restart, and a check
that only ever exercises jobs that succeed never notices.

Also covered: the version is single-sourced, the M7 disclaimer is on screen,
progress ticks are throttled, the version list survives being offline, a push
to a missing or broken window never raises, and the result dwell agrees
between Python and the page.

    python scripts/test_gui.py

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

from dataclasses import replace
import inspect
import logging
import os
import re
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Redirect logging, settings, and caches before the GUI initializes them.
_SETTINGS_DIR = tempfile.TemporaryDirectory(prefix="maestro-test-gui-settings-")
os.environ["APPDATA"] = _SETTINGS_DIR.name
logging.getLogger("maestro").addHandler(logging.NullHandler())

import gui_web.app as web  # noqa: E402

# Keep this run out of the real launcher.log.
web.LOG.disabled = True

# ...and out of the real settings.json: set_game_folder() saves the folder
# there, and every case below points the Api at a throwaway one.
web.settings_path = lambda: Path(_SETTINGS_DIR.name) / "settings.json"

import core  # noqa: E402
from core import accounts, auth, dependencies, installer, launch, mods, preflight, worlds  # noqa: E402
from core.auth import Account  # noqa: E402
from core.installer import InstallError, Progress  # noqa: E402
from core.mods import ModError  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "gui_web" / "web"

# The cases below fake installed versions without their client jars, which
# the real check would (rightly) send off to be repaired. Only
# test_robustness exercises the repair, with the real check put back.
_REAL_VERSION_FILES_COMPLETE = installer.version_files_complete
installer.version_files_complete = lambda _version_id, _directory: True

# Likewise the pre-flight checks: they probe Java and read the installed
# version, which the fakes here do not have. Every Play below passes them,
# except in test_preflight, which drives each outcome on purpose.
_REAL_RUN_PREFLIGHT = preflight.run_preflight


def _preflight_all_ok(*_args: Any, **_kwargs: Any) -> preflight.PreflightResult:
    return preflight.PreflightResult(
        checks=[preflight.PreflightCheck("disk", preflight.OK, "Disk space", "Plenty free.")]
    )


preflight.run_preflight = _preflight_all_ok

# Nothing here may ever open a real browser: an interactive sign-in that a
# test forgot to fake fails loudly instead.
def _no_browser(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("a test reached a real interactive sign-in")


auth.login = _no_browser
auth.login_or_refresh = _no_browser

# The M7 disclaimer, word for word as in README.md.
DISCLAIMER = (
    "Not an official Minecraft product. "
    "Not approved by or associated with Mojang or Microsoft."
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


class FakeWindow:
    """Stands in for a pywebview window: records what would run in the page,
    and answers every confirmation dialog with ``answer``."""

    def __init__(self, answer: bool = True) -> None:
        self.scripts: list[str] = []
        self.answer = answer
        self.dialogs: list[str] = []

    def evaluate_js(self, script: str) -> None:
        self.scripts.append(script)

    def create_confirmation_dialog(self, title: str, message: str) -> bool:
        self.dialogs.append(title)
        return self.answer

    def pushed(self, call: str) -> list[str]:
        """Every script that called ``call``, e.g. ``"versions.onLoaded("``."""
        return [script for script in self.scripts if call in script]


class BrokenWindow:
    """A window whose page is gone: every call into it raises."""

    def evaluate_js(self, script: str) -> None:
        raise RuntimeError("the page is gone")


def join_worker(name: str, timeout: float = 15.0) -> bool:
    """Wait for every live thread called ``name``. True if they all ended."""
    for thread in threading.enumerate():
        if thread.name == name:
            thread.join(timeout)
            if thread.is_alive():
                return False
    return True


def test_version_is_single_sourced() -> None:
    """The version must live in exactly one place and be read everywhere else."""
    print("Version consistency\n")

    version = core.__version__
    print(f"  core.__version__          : {version}")

    launcher_version = inspect.signature(launch.build_command).parameters[
        "launcher_version"
    ].default
    consumers: dict[str, Any] = {
        "gui_web.app.APP_VERSION": web.APP_VERSION,
        "launch.build_command(launcher_version=)": launcher_version,
        "Api().get_about_info()['version']": web.Api().get_about_info()["version"],
    }
    for name, value in consumers.items():
        print(f"  {name:<41}: {value}")
        check(f"{name} matches core.__version__", value == version, f"{value!r}")

    print(f"  mods.USER_AGENT{'':<27}: {mods.USER_AGENT}")
    check(
        "the Modrinth User-Agent carries core.__version__",
        f"/{version} " in mods.USER_AGENT,
        mods.USER_AGENT,
    )

    # The check that actually bites: someone re-typing the number somewhere
    # instead of importing it. Only the current version string is searched for,
    # so Minecraft versions in the test scripts are not false positives.
    source = sorted(
        path
        for path in ROOT.rglob("*.py")
        if "__pycache__" not in path.parts and "test_mc" not in path.parts
    )
    home = ROOT / "core" / "__init__.py"
    strays = [
        path.relative_to(ROOT).as_posix()
        for path in source
        if path != home and f'"{version}"' in path.read_text(encoding="utf-8")
    ]

    # The page gets its version from get_about_info(), so it should not carry
    # one of its own either. Bounded on both sides so the version cannot match
    # inside a longer one that merely starts or ends with the same digits.
    bare = re.compile(rf"(?<![\d.]){re.escape(version)}(?![\d])")
    frontend = sorted([*WEB.rglob("*.js"), *WEB.rglob("*.html")])
    strays += [
        path.relative_to(ROOT).as_posix()
        for path in frontend
        if bare.search(path.read_text(encoding="utf-8"))
    ]
    print(
        f"  scanned {len(source)} Python and {len(frontend)} frontend files "
        f"for a hardcoded {version!r}"
    )
    check(
        "the version is not hardcoded anywhere but core/__init__.py",
        not strays,
        f"also found in: {', '.join(strays)}",
    )


def test_disclaimer() -> None:
    """M7's disclaimer is on screen in the About panel."""
    print("\nDisclaimer\n")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    check("index.html carries the not-official disclaimer", DISCLAIMER in html)


def test_failed_jobs_unlock() -> None:
    """A job that fails must release the busy flag and say what happened."""
    print("\nThe page after a failed job\n")

    real_search = mods.search_page
    real_install = dependencies.plan_install
    real_ensure = web.Api._ensure_profile

    def raiser(exc: BaseException) -> Callable[..., Any]:
        def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise exc

        return fail

    account = Account(
        username="Tester",
        uuid="00000000000000000000000000000000",
        access_token="fake-access-token",
        refresh_token="fake-refresh-token",
    )

    with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
        try:
            cases: list[tuple[str, str, Callable[[web.Api], dict]]] = []

            mods.search_page = raiser(ModError("modrinth returned 503"))
            dependencies.plan_install = raiser(ModError("no version for 1.21.1"))

            cases.append(
                ("a search", "maestro-content-search",
                 lambda api: api.search_content("sodium", "mod", "1.21.1"))
            )
            cases.append(
                ("a mod install", "maestro-content-install",
                 lambda api: api.install_content("sodium", "mod", "1.21.1"))
            )

            for label, thread_name, start in cases:
                run_case(label, thread_name, start, temp, account)

            web.Api._ensure_profile = raiser(InstallError("fabric installer exited 1"))
            run_case(
                "a version install", "maestro-install",
                lambda api: api.install_variant("1.21.1", "fabric"), temp, account,
            )
            run_case(
                "a launch (InstallError)", "maestro-play",
                lambda api: api.play("1.21.1", "fabric", 2048), temp, account,
            )

            web.Api._ensure_profile = raiser(RuntimeError("something unexpected"))
            run_case(
                "a launch (RuntimeError)", "maestro-play",
                lambda api: api.play("1.21.1", "fabric", 2048), temp, account,
            )

            # A second job while one is running is refused, not started.
            api = web.Api()
            api.bind(FakeWindow())  # type: ignore[arg-type]
            api._busy = True
            refused = api.search_content("sodium", "mod", "1.21.1")
            check("a second job is refused while one runs", refused.get("ok") is False, repr(refused))
            check("the refusal leaves the job running", api._busy is True)
        finally:
            mods.search_page = real_search
            dependencies.plan_install = real_install
            web.Api._ensure_profile = real_ensure


def run_case(
    label: str,
    thread_name: str,
    start: Callable[[web.Api], dict],
    directory: str,
    account: Account,
) -> None:
    """Start one failing job on a fresh Api and check it unlocked afterwards."""
    window = FakeWindow()
    api = web.Api()
    api.bind(window)  # type: ignore[arg-type]
    moved = api.set_game_folder(directory)
    check(f"{label}: the api points at the temp game folder", moved.get("ok") is True, repr(moved))
    api._account = account

    started = start(api)
    check(f"{label} starts", started.get("ok") is True, repr(started))
    finished = join_worker(thread_name)
    check(f"{label} worker finishes", finished, f"{thread_name} still alive")
    check(f"{label} that fails releases the busy flag", api._busy is False, f"busy={api._busy}")

    busy_off = any("job.onBusy(false)" in s for s in window.scripts)
    check(f"{label} tells the page it is no longer busy", busy_off, repr(window.scripts))
    error = any("job.onError(" in s for s in window.scripts)
    check(f"{label} puts the reason in the status line", error, repr(window.scripts))


def test_progress_throttle() -> None:
    """Progress ticks are coalesced, and 100% is never dropped."""
    print("\nProgress throttle\n")
    seen: list[Progress] = []
    throttle = web._Throttle(seen.append)
    for index in range(200):
        throttle(Progress("working", index + 1, 200))
    check("progress ticks are delivered", bool(seen), "no ticks arrived")
    check("ticks are coalesced, not one per tick", len(seen) < 200, f"{len(seen)} of 200 delivered")
    check(
        "the last tick delivered is 100%",
        bool(seen) and seen[-1].percent == 100,
        repr(seen[-1] if seen else None),
    )


def test_offline_version_list() -> None:
    """Offline still lists what is installed; offline and empty is an error."""
    print("\nOffline version list\n")

    real_releases = installer.list_releases
    real_installed = installer.installed_versions

    def offline() -> list[str]:
        raise InstallError("Mojang is unreachable.")

    with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
        directory = Path(temp)
        try:
            installer.list_releases = offline
            installer.installed_versions = lambda _directory: ["1.21.1"]
            versions, warning = web._ordered_versions(directory)
            names = [entry["version"] for entry in versions]
            check("installed versions are still listed offline", names == ["1.21.1"], repr(names))
            check("and a warning says why the list is short", bool(warning), repr(warning))

            installer.installed_versions = lambda _directory: []
            try:
                web._ordered_versions(directory)
                raised = False
            except InstallError:
                raised = True
            check("offline with nothing installed raises InstallError", raised)
        finally:
            installer.list_releases = real_releases
            installer.installed_versions = real_installed


def test_links_are_fixed() -> None:
    """The page's own links open one address each, and the page cannot choose another."""
    print("\nLinks to the web\n")
    api = web.Api()
    for method, address in (("open_discord", "https://discord.gg/6XG4ANYKCg"),
                            ("open_minecraft_news", "https://www.minecraft.net/en-us/article"),
                            ("open_bug_report", "https://discord.com/users/1428753747718176941")):
        opened: list[tuple] = []
        patch = _Patcher()
        try:
            patch(webbrowser, "open", lambda *args: opened.append(args) or True)
            check(f"{method} opens its page", getattr(api, method)() == {"ok": True} and opened == [(address,)], repr(opened))
            check(f"{method} takes nothing from the page", not inspect.signature(getattr(api, method)).parameters)
            patch(webbrowser, "open", lambda *_args: False)
            answer = getattr(api, method)()
            check(f"{method} says when no browser opened", answer["ok"] is False and "browser" in answer["error"], repr(answer))
        finally:
            patch.undo()


def test_push_is_safe() -> None:
    """Pushing to the page never raises, window or no window."""
    print("\nPushing to the page\n")

    api = web.Api()
    try:
        api._push("job", "onStatus", "nobody is listening")
        quiet = True
    except Exception:  # noqa: BLE001
        quiet = False
    check("_push with no window does not raise", quiet)

    api.bind(BrokenWindow())  # type: ignore[arg-type]
    try:
        api._push("job", "onError", "the page is gone")
        quiet = True
    except Exception:  # noqa: BLE001
        quiet = False
    check("_push into a window that raises does not raise", quiet)


def test_dwell_matches() -> None:
    """Python's RESULT_DWELL_MS and the page's agree."""
    print("\nResult dwell\n")
    script = (WEB / "app.js").read_text(encoding="utf-8")
    match = re.search(r"\bRESULT_DWELL_MS\s*=\s*(\d+)", script)
    check("app.js defines RESULT_DWELL_MS", match is not None)
    if match:
        check(
            "RESULT_DWELL_MS matches between app.py and app.js",
            int(match.group(1)) == web.RESULT_DWELL_MS,
            f"app.py {web.RESULT_DWELL_MS}, app.js {match.group(1)}",
        )


TEST_ACCOUNT = Account(
    username="Tester",
    uuid="00000000000000000000000000000000",
    access_token="fake-access-token",
    refresh_token="fake-refresh-token",
)


def test_webview_storage_persists() -> None:
    """main() starts WebView2 with a persistent profile, not InPrivate.

    pywebview defaults to private_mode=True, which deletes the profile -- and
    every setting the page keeps in localStorage -- when the window closes.
    """
    print("\nSettings survive a restart\n")
    real_start = web.webview.start
    real_acquire = web.singleton.acquire
    real_create = web.create_window
    calls: list[dict] = []
    try:
        web.webview.start = lambda *args, **kwargs: calls.append(kwargs)
        web.singleton.acquire = lambda: True
        web.create_window = lambda *_: None
        web.main()
    finally:
        web.webview.start = real_start
        web.singleton.acquire = real_acquire
        web.create_window = real_create
    kwargs = calls[0] if calls else {}
    check("main() calls webview.start once", len(calls) == 1, repr(calls))
    check("with private_mode=False", kwargs.get("private_mode") is False, repr(kwargs))
    storage = kwargs.get("storage_path")
    check(
        "with storage_path inside the launcher's data folder",
        bool(storage) and Path(storage).parent == web.data_dir(),
        repr(storage),
    )

    # main() ran above, so pywebview's own server must now always send the real file.
    from webview.http import BottleServer

    address, _root, _server = BottleServer.start_server([str(web.INDEX)], http_port=web._free_port())
    page, _root, _server = kwargs["server"].start_server([str(web.INDEX)], http_port=web._free_port())
    other, _root, _server = kwargs["server"].start_server([str(web.INDEX)], http_port=web._free_port())
    check("every start has an address no cached file can match", page.split("/")[3] != other.split("/")[3], page)
    check("the page opens at that address", _server.address == other and requests.get(other + "index.html", timeout=5).ok)
    check("nothing outside the page's folder is served",
          requests.get(page + "..%2fapp.py", timeout=5).status_code in (403, 404)
          and requests.get(page + "../../gui_web/app.py", timeout=5).status_code in (403, 404))
    for name in ("index.html", "extra.css", "friends.js"):
        answer = requests.get(address + name, timeout=5)
        again = requests.get(address + name, timeout=5, headers={
            "If-None-Match": answer.headers.get("ETag", ""), "If-Modified-Since": "Fri, 01 Jan 2100 00:00:00 GMT"})
        check(f"{name} is never kept", answer.status_code == 200
              and answer.headers.get("Cache-Control") == "no-store", repr(dict(answer.headers)))
        check(f"an old copy of {name} is always replaced", again.status_code == 200 and again.content == answer.content,
              str(again.status_code))

    with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
        api = web.Api()
        api.bind(FakeWindow())  # type: ignore[arg-type]
        api.set_game_folder(temp)
        reopened = web.Api()
        check(
            "the game folder is remembered Python-side by the next Api",
            reopened.get_game_folder()["path"] == str(Path(temp).resolve()),
            repr(reopened.get_game_folder()),
        )
    # The folder is gone now, like an unplugged drive.
    check(
        "a saved folder that no longer exists falls back to the default",
        web.Api().get_game_folder()["path"] == str(installer.default_directory()),
        repr(web.Api().get_game_folder()),
    )


def test_dialogs_are_owned() -> None:
    """Every confirmation goes through gui_web/dialogs.py, whose box is owned
    by the launcher window. pywebview's own create_confirmation_dialog has no
    owner and can open behind the launcher -- and a merge once silently put
    the direct calls back, so this guards against that happening again."""
    print("\nOwned confirmation dialogs\n")
    sources = [path for path in (ROOT / "gui_web").glob("*.py") if path.name != "dialogs.py"]  # dialogs.py is the way around it
    check(
        "nothing calls pywebview's ownerless dialog directly",
        len(sources) > 10 and not any("create_confirmation_dialog" in path.read_text(encoding="utf-8") for path in sources),
    )
    calls: list[str] = []
    real = web.dialogs.confirm
    try:
        web.dialogs.confirm = lambda window, title, message: calls.append(title) or True
        api = web.Api()
        api.bind(FakeWindow())  # type: ignore[arg-type]
        answer = api._confirm("A title", "A message")
        check("_confirm goes through dialogs.confirm", calls == ["A title"] and answer is True, repr(calls))
    finally:
        web.dialogs.confirm = real


def test_world_warning_cancel() -> None:
    """Cancelling a world warning must not mark it as shown."""
    print("\nWorld warning\n")
    real = (
        worlds.worlds_needing_upgrade,
        worlds.worlds_too_new,
        installer.base_game_version,
    )
    world = worlds.World(name="Old", folder="Old", data_version=1, version_name="1.20.1")
    try:
        worlds.worlds_needing_upgrade = lambda *_args: [world]
        worlds.worlds_too_new = lambda *_args: []
        installer.base_game_version = lambda *_args: "1.21.4"
        with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
            window = FakeWindow(answer=False)
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            directory = Path(temp)
            first = api._confirm_world_state("1.21.4", directory)
            second = api._confirm_world_state("1.21.4", directory)
            check("Cancel stops the launch", first is False and second is False, f"{first}, {second}")
            check(
                "and the next Play warns again",
                len(window.dialogs) == 2,
                repr(window.dialogs),
            )
            window.answer = True
            world_dir = installer.shared_data_directory(directory) / "saves" / world.folder
            world_dir.mkdir(parents=True)
            (world_dir / "level.dat").write_bytes(b"fixture")
            accepted = api._confirm_world_state("1.21.4", directory)
            again = api._confirm_world_state("1.21.4", directory)
            check("OK lets the launch go ahead", accepted is True and again is True)
            check(
                "and only then is the warning not repeated",
                len(window.dialogs) == 3,
                repr(window.dialogs),
            )
            def damaged(*_args: Any) -> Any:
                raise OSError("unreadable")

            worlds.worlds_too_new = damaged
            window.dialogs.clear()
            api._world_warned.clear()
            api._confirm_world_state("1.21.4", directory)
            check("a world that can't be read does not cost the others their warning and backup",
                  len(window.dialogs) == 1, repr(window.dialogs))
    finally:
        worlds.worlds_needing_upgrade, worlds.worlds_too_new, installer.base_game_version = real


def test_folder_change() -> None:
    """Changing the game folder drops stale results and signs the old login out."""
    print("\nChanging the game folder\n")

    real_ordered = web._ordered_versions
    real_load = auth.load_account
    real_refresh = auth.refresh
    real_save = auth.save_account
    real_client_id = web._client_id
    real_mixed = installer.mixed_version_mods

    with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as first, \
            tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as second:
        old = Path(first).resolve()
        new = Path(second).resolve()
        try:
            installer.mixed_version_mods = lambda _directory: {}

            # -- the account follows the folder --
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(str(old))
            api._account = TEST_ACCOUNT
            window.scripts.clear()
            moved = api.set_game_folder(str(new))
            check("a real change says so", moved.get("changed") is True, repr(moved))
            check("and forgets the old folder's login", api._account is None, repr(api._account))
            check(
                "and tells the page it is signed out",
                len(window.pushed("account.onSignedOut(")) == 1,
                repr(window.scripts),
            )
            api._account = TEST_ACCOUNT
            window.scripts.clear()
            same = api.set_game_folder(str(new))
            check("the same folder again is not a change", same.get("changed") is False, repr(same))
            check(
                "and keeps the login",
                api._account is TEST_ACCOUNT and not window.pushed("account.onSignedOut("),
                repr(window.scripts),
            )

            # -- a folder change landing just before Play claims the flag --
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(str(old))
            api._account = TEST_ACCOUNT
            real_claim = api._claim

            def claim_after_switch() -> bool:
                api.set_game_folder(str(new))
                return real_claim()

            api._claim = claim_after_switch  # type: ignore[method-assign]
            raced = api.play("1.21.4", "fabric", 2048)
            check(
                "Play racing a folder change is refused, not started signed out",
                raced.get("ok") is False and "Sign in" in raced.get("error", ""),
                repr(raced),
            )
            check("and it gives the busy flag back", api._busy is False)
            api._busy = True
            refused = api.set_game_folder(str(old))
            check(
                "a folder change while a job runs is refused",
                refused.get("ok") is False and api._directory == new,
                repr(refused),
            )
            api._busy = False

            # -- a version list for the old folder is dropped --
            release = threading.Event()
            started = threading.Event()

            def slow(directory: Path, _snapshots: bool = False) -> tuple[list[dict], None]:
                if directory == old:
                    started.set()
                    release.wait(10)
                return ([{"version": directory.name, "fabricInstalled": True,
                          "optimizedInstalled": False}], None)

            web._ordered_versions = slow
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(str(old))
            api.list_versions()
            started.wait(10)
            api.set_game_folder(str(new))
            api.list_versions()
            release.set()
            join_worker("maestro-versions")
            loaded = window.pushed("versions.onLoaded(")
            check(
                "only the new folder's version list reaches the page",
                len(loaded) == 1 and new.name in loaded[0] and old.name not in loaded[0],
                repr(loaded),
            )

            # -- and so is a login restored for the old folder --
            release.clear()
            started.clear()

            def slow_refresh(_client_id: str, _token: str) -> Account:
                started.set()
                release.wait(10)
                return TEST_ACCOUNT

            accounts.add_or_update(old, TEST_ACCOUNT)
            auth.refresh = slow_refresh
            web._client_id = lambda: "test-client-id"
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(str(old))
            api.restore_account()
            check("the old folder's saved account is being renewed", started.wait(10))
            api.set_game_folder(str(new))
            release.set()
            join_worker("maestro-restore")
            check(
                "a login restored for the old folder does not sign the new one in",
                api._account is None and not window.pushed("account.onSignedIn("),
                repr(window.scripts),
            )
        finally:
            release.set()
            web._ordered_versions = real_ordered
            auth.load_account = real_load
            auth.refresh = real_refresh
            auth.save_account = real_save
            web._client_id = real_client_id
            installer.mixed_version_mods = real_mixed


def _make_instance_only(instance: Any, _directory: Any) -> list[str]:
    """Stands in for link_shared_data: creates the instance folder, which the
    real one does before every launch, and links nothing."""
    Path(instance).mkdir(parents=True, exist_ok=True)
    return []


class _FakeProcess:
    """A game process that has already exited, cleanly."""

    pid = 4242

    def poll(self) -> int:
        return 0


def test_vanilla_variant() -> None:
    """Vanilla is a third variant: listed, installed and launched without Fabric."""
    print("\nVanilla variant\n")

    def forbidden(name: str) -> Callable[..., Any]:
        def fail(*_args: Any, **_kwargs: Any) -> Any:
            called.append(name)
            raise AssertionError(f"{name} must not run for vanilla")

        return fail

    called: list[str] = []
    patched: list[tuple[Any, str, Any]] = []

    def patch(owner: Any, name: str, value: Any) -> None:
        patched.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    try:
        # -- classify --
        bases = {
            "1.21.1": "1.21.1",
            "fabric-loader-0.16.10-1.21.1": "1.21.1",
            "1.20.1-forge-47.3.0": "1.20.1",
            "1.21.4-optimized": "1.21.4",
        }
        patch(installer, "installed_versions", lambda _directory: list(bases))
        patch(installer, "base_game_version", lambda version_id, _directory: bases.get(version_id, version_id))
        patch(installer, "list_releases", lambda: ["1.21.4", "1.21.1", "1.20.1"])
        patch(installer, "optimized_pack_complete", lambda _instance: False)
        unfinished = web._classify_installed(Path("unused"))
        check(
            "an optimized profile whose pack never finished is not installed",
            unfinished.get("1.21.4", {}).get("optimized") is False,
            repr(unfinished.get("1.21.4")),
        )
        installer.optimized_pack_complete = lambda _instance: True
        classified = web._classify_installed(Path("unused"))
        check(
            "a plain version counts as Vanilla installed",
            classified.get("1.21.1") == {"fabric": True, "optimized": False, "vanilla": True},
            repr(classified.get("1.21.1")),
        )
        check(
            "another launcher's profile does not",
            classified.get("1.20.1-forge-47.3.0", {}).get("vanilla") is False,
            repr(classified),
        )
        check(
            "an optimized profile alone is not Vanilla installed",
            classified.get("1.21.4") == {"fabric": False, "optimized": True, "vanilla": False},
            repr(classified.get("1.21.4")),
        )
        versions, _warning = web._ordered_versions(Path("unused"))
        by_name = {entry["version"]: entry for entry in versions}
        check(
            "the version list carries vanillaInstalled",
            by_name["1.21.1"].get("vanillaInstalled") is True
            and by_name["1.21.4"].get("vanillaInstalled") is False,
            repr(versions),
        )
        for owner, name, value in reversed(patched):
            setattr(owner, name, value)
        patched.clear()

        # -- the install route --
        installs: list[tuple[str, Path]] = []

        def fake_install_version(version_id: str, directory: Any, on_progress: Any = None) -> Path:
            installs.append((version_id, Path(directory)))
            if on_progress:
                on_progress(Progress("Downloading", 1, 1))
            return Path(directory)

        patch(installer, "is_installed", lambda _version_id, _directory: False)
        patch(installer, "install_version", fake_install_version)
        patch(installer, "install_fabric_with_sodium", forbidden("install_fabric_with_sodium"))
        patch(installer, "install_loader", forbidden("install_loader"))
        patch(installer, "install_optimized_profile", forbidden("install_optimized_profile"))
        patch(mods, "install_collection", forbidden("mods.install_collection"))
        with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(temp)
            started = api.install_variant("1.21.1", "vanilla")
            check("install_variant accepts vanilla", started.get("ok") is True, repr(started))
            join_worker("maestro-install")
            check(
                "it installs the plain version through core.installer",
                [version for version, _ in installs] == ["1.21.1"]
                and installs[0][1] == Path(temp).resolve(),
                repr(installs),
            )
            check("and nothing Fabric", not called, repr(called))
            check(
                "progress reaches the version row",
                any('"variant": "vanilla"' in s for s in window.pushed("versions.onInstallProgress(")),
                repr(window.scripts),
            )
            check(
                "the row is told it is installed",
                any('"variant": "vanilla"' in s for s in window.pushed("versions.onInstallComplete(")),
                repr(window.scripts),
            )
            check(
                "the result line names Vanilla",
                any("Vanilla is ready" in s for s in window.pushed("job.onResult(")),
                repr(window.scripts),
            )
            check("the busy flag is released", api._busy is False)
            refused = api.install_variant("1.21.1", "forge")
            check("an unknown variant is refused", refused.get("ok") is False, repr(refused))

        # -- the play route --
        launches: list[dict] = []
        installs.clear()

        def fake_launch(version_id: str, directory: Any, *_args: Any, **kwargs: Any) -> Any:
            log = Path(kwargs["game_directory"]) / "fake.log"
            log.write_text("[Render thread/INFO]: Sound engine started\n", encoding="utf-8")
            launches.append({"version_id": version_id, **kwargs})
            return launch.RunningGame(process=_FakeProcess(), log_path=log, command=[])  # type: ignore[arg-type]

        world = worlds.World(name="Future", folder="Future", data_version=99999, version_name="1.21.4")
        patch(installer, "is_installed", lambda version_id, _directory: version_id == "1.21.1")
        patch(installer, "base_game_version", lambda version_id, _directory: version_id)
        patch(installer, "link_shared_data", _make_instance_only)
        patch(installer, "mixed_version_mods", forbidden("installer.mixed_version_mods"))
        patch(mods, "load_skipped", forbidden("mods.load_skipped"))
        patch(mods, "recheck_skipped", forbidden("mods.recheck_skipped"))
        patch(worlds, "worlds_needing_upgrade", lambda *_args: [])
        patch(worlds, "worlds_too_new", lambda *_args: [world])
        patch(launch, "launch", fake_launch)
        with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(temp)
            api._account = TEST_ACCOUNT
            started = api.play("1.21.1", "vanilla", 2048)
            check("Play accepts vanilla", started.get("ok") is True, repr(started))
            join_worker("maestro-play", timeout=30)
            check("an installed version is not reinstalled", not installs, repr(installs))
            check("Play skips every Fabric and mods step", not called, repr(called))
            check(
                "it launches the plain version id through core.launch",
                [entry["version_id"] for entry in launches] == ["1.21.1"],
                repr(launches),
            )
            check(
                "in the version's instance folder, worlds shared as for Fabric",
                bool(launches)
                and Path(launches[0]["game_directory"])
                == installer.instance_directory("1.21.1", Path(temp).resolve()),
                repr(launches),
            )
            check(
                "the world warning still fires for vanilla",
                window.dialogs == ["Some worlds will not appear"],
                repr(window.dialogs),
            )
            check(
                "and the launch is reported as reaching the menu",
                bool(window.pushed("job.onPlayStarted(")),
                repr(window.scripts),
            )
            check("the busy flag is released after Play", api._busy is False)

            # A missing vanilla version is installed by the same press.
            patch(installer, "is_installed", lambda _version_id, _directory: False)
            patch(installer, "install_version", fake_install_version)
            launches.clear()
            started = api.play("1.20.1", "vanilla", 2048)
            join_worker("maestro-play", timeout=30)
            check(
                "Play installs a missing vanilla version first",
                [version for version, _ in installs] == ["1.20.1"]
                and [entry["version_id"] for entry in launches] == ["1.20.1"],
                f"{installs!r} {launches!r}",
            )
            check("still nothing Fabric", not called, repr(called))

            refused = api.play("1.21.1", "forge", 2048)
            check("Play refuses an unknown variant", refused.get("ok") is False, repr(refused))

            # Selecting vanilla offers no skipped mods, and cancels an offer
            # for that version that is still in flight.
            api._selected_version = "1.21.1"
            api.check_skipped("1.21.1", "vanilla")
            check(
                "selecting Vanilla starts no skipped-mods check",
                api._selected_version is None
                and (str(api._directory), "1.21.1") not in api._skipped_checked,
                repr(api._skipped_checked),
            )
    finally:
        for owner, name, value in reversed(patched):
            setattr(owner, name, value)

    # -- the page --
    html = (WEB / "index.html").read_text(encoding="utf-8")
    script = (WEB / "app.js").read_text(encoding="utf-8")
    check("the version menu has a Vanilla option", 'data-variant="vanilla"' in html)
    check(
        "the page labels Vanilla and reads vanillaInstalled",
        'vanilla: "Vanilla"' in script and '"Installed"' in script,
    )
    check(
        "the page tells app.py which variant is selected",
        "check_skipped(currentSelection.version, currentSelection.variant)" in script,
    )
    check("the Content panel has a mods-need-Fabric note", 'id="content-vanilla-note"' in html)


# Stands in for java: a real process, spawned through core.launch._spawn so its
# output reaches a real log, that behaves like Minecraft dying in one of a few
# ways. Run from the instance folder, as the game is.
_FAKE_GAME = r'''
import sys, time
from pathlib import Path

mode = sys.argv[1]
REPORT = """---- Minecraft Crash Report ----
// Who set us up the TNT?

Time: 2026-12-17 10:00:00
Description: {description}

java.io.UncheckedIOException: java.nio.file.FileAlreadyExistsException: {saves}
\tat knot//net.minecraft.client.Minecraft.<init>(Minecraft.java:605)
Caused by: java.nio.file.FileAlreadyExistsException: {saves}
\tat java.base/java.nio.file.Files.createDirectory(Files.java:647)
"""

def crash(description, announce):
    folder = Path("crash-reports").resolve()
    folder.mkdir(exist_ok=True)
    path = folder / time.strftime("crash-%Y-%m-%d_%H.%M.%S-client.txt")
    path.write_text(
        REPORT.format(description=description, saves=Path("saves").resolve()), encoding="utf-8"
    )
    if announce:
        print("#@!@# Game crashed! Crash report saved to: #@!@# " + str(path), flush=True)
    sys.exit(255)

if mode == "startup":
    crash("Initializing game", announce=True)
elif mode == "silent":
    crash("Initializing game", announce=False)
elif mode == "bare":
    sys.exit(255)
elif mode == "missing":
    print("[main/ERROR]: Incompatible mods found!\\nMore details:\\n"
          "\\t - Mod 'Lamp Mod' (lamp) 1.0 requires any version of rope-lib, which is missing!", flush=True)
    sys.exit(1)
elif mode == "memory":
    print("java.lang.OutOfMemoryError: Java heap space", flush=True)
    sys.exit(1)
elif mode == "config":
    print("Could not read " + str(Path("config", "lamp.json").resolve()) + "\\ncom.google.gson.JsonSyntaxException: java.io.EOFException", flush=True)
    sys.exit(1)
elif mode == "elsewhere":
    path = Path("..", "secret.txt").resolve()
    path.write_text("Description: someone's private notes", encoding="utf-8")
    print("#@!@# Game crashed! Crash report saved to: #@!@# " + str(path), flush=True)
    sys.exit(255)
elif mode == "survives":
    try:
        crash("Rendering screen", announce=True)
    except SystemExit:
        pass
    time.sleep(4)
    sys.exit(0)
elif mode in ("late", "quit"):
    print("[Render thread/INFO]: Sound engine started", flush=True)
    time.sleep(1.5)
    if mode == "late":
        crash("Unexpected error", announce=True)
    sys.exit(0)
'''


def test_game_crash() -> None:
    """A game that dies before or after the main menu is reported with the
    crash report's reason and path, and Play works again afterwards."""
    print("\nGame crash reporting\n")

    sample = (
        "---- Minecraft Crash Report ----\n// There are four lights!\n\n"
        "Time: 2026-09-12 19:30:48\nDescription: Initializing game\n\n"
        "java.io.UncheckedIOException: java.nio.file.FileAlreadyExistsException: C:\\x\\saves\n"
        "\tat knot//net.minecraft.client.Minecraft.<init>(Minecraft.java:605)\n"
        "Caused by: java.nio.file.FileAlreadyExistsException: C:\\x\\saves\n"
    )
    with tempfile.TemporaryDirectory(prefix="maestro-test-crash-") as temp:
        root = Path(temp)
        reports = root / "crash-reports"
        reports.mkdir()
        report = reports / "crash-2026-09-12_19.30.48-client.txt"
        report.write_text(sample, encoding="utf-8")
        check(
            "summarize_crash_report gives the description and first exception",
            launch.summarize_crash_report(report)
            == "Initializing game: java.io.UncheckedIOException: "
            "java.nio.file.FileAlreadyExistsException: C:\\x\\saves",
            repr(launch.summarize_crash_report(report)),
        )
        check("a missing report summarizes to None", launch.summarize_crash_report(root / "no.txt") is None)
        empty = root / "empty.txt"
        empty.write_text("nothing useful\n", encoding="utf-8")
        check("a report with neither summarizes to None", launch.summarize_crash_report(empty) is None)
        long = root / "long.txt"
        long.write_text("Description: " + "x" * 1000 + "\n", encoding="utf-8")
        summary = launch.summarize_crash_report(long) or ""
        check("a long reason is cut short", 0 < len(summary) <= 240 and summary.endswith("..."), repr(summary))

        now = time.time()
        os.utime(report, (now - 3600, now - 3600))
        check("a report older than the launch is ignored", launch.find_crash_report(root, now) is None)
        newer = reports / "crash-2026-12-17_10.00.00-client.txt"
        newer.write_text(sample, encoding="utf-8")
        check("a report written after the launch is found", launch.find_crash_report(root, now) == newer)
        check("no crash-reports folder finds nothing", launch.find_crash_report(root / "nope", 0) is None)

    patched: list[tuple[Any, str, Any]] = []

    def patch(owner: Any, name: str, value: Any) -> None:
        patched.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    opened: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="maestro-test-crash-") as temp:
        script = Path(temp) / "fake_game.py"
        script.write_text(_FAKE_GAME, encoding="utf-8")
        modes: dict[str, str] = {}
        games: list[launch.RunningGame] = []

        def fake_launch(version_id: str, directory: Any, *_args: Any, **kwargs: Any) -> Any:
            game_directory = Path(kwargs["game_directory"])
            log = Path(directory) / "launcher_logs" / f"{version_id}.log"
            game = launch._spawn(
                [sys.executable, str(script), modes[version_id]], game_directory, log
            )
            games.append(game)
            return game

        try:
            patch(web.Api, "_ensure_profile", lambda _self, version, *_args: version)
            patch(web.Api, "_confirm_world_state", lambda _self, *_args: True)
            patch(installer, "link_shared_data", _make_instance_only)
            patch(launch, "launch", fake_launch)
            patch(web, "_open_path", opened.append)

            window = FakeWindow(answer=True)
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(temp)
            api._account = TEST_ACCOUNT

            def play(version: str, mode: str) -> list[str]:
                """Play once, wait for every watcher, return the errors shown."""
                modes[version] = mode
                window.scripts.clear()
                window.dialogs.clear()
                started = api.play(version, "fabric", 2048)
                check(f"[{mode}] Play starts", started.get("ok") is True, repr(started))
                check(f"[{mode}] the play worker finishes", join_worker("maestro-play", 60))
                check(f"[{mode}] the game watcher finishes", join_worker("maestro-play-watch", 60))
                check(f"[{mode}] the busy flag is released", api._busy is False)
                check(
                    f"[{mode}] the Play button is told the game exited",
                    bool(window.pushed("play.onExited(")),
                    repr(window.scripts),
                )
                return window.pushed("job.onError(")

            instance = lambda version: installer.instance_directory(version, Path(temp).resolve())

            errors = play("26.3", "startup")
            check(
                "[startup] the error names the cause from the crash report",
                len(errors) == 1
                and "crashed while starting: Initializing game: java.io.UncheckedIOException" in errors[0]
                and "saves. Crash report: " in errors[0]
                and "FileAlreadyExistsException" in errors[0],
                repr(errors),
            )
            check(
                "[startup] and points at the crash report",
                bool(errors) and "crash-reports" in errors[0],
                repr(errors),
            )
            crashed = window.pushed("play.onCrashed(")
            check(
                "[startup] the page shows the crash card, with the report on offer",
                len(crashed) == 1 and '"hasReport": true' in crashed[0] and not window.dialogs,
                repr(crashed),
            )
            opened_now = api.open_crash_report()
            check(
                "[startup] and Open crash report opens it",
                opened_now.get("ok") is True
                and len(opened) == 1 and opened[0].parent == instance("26.3") / "crash-reports",
                f"{opened_now!r} {opened!r}",
            )

            errors = play("26.3-silent", "silent")
            check(
                "[silent] a report the log never mentioned is still found",
                len(errors) == 1 and "Initializing game" in errors[0] and "crash-reports" in errors[0],
                repr(errors),
            )

            stale = instance("26.3-bare") / "crash-reports"
            stale.mkdir(parents=True)
            old = stale / "crash-2020-01-01_00.00.00-client.txt"
            old.write_text("Description: old\n", encoding="utf-8")
            os.utime(old, (time.time() - 3600, time.time() - 3600))
            opened.clear()
            errors = play("26.3-bare", "bare")
            check(
                "[bare] no report: the exit code and log are shown",
                len(errors) == 1
                and "exited before reaching the main menu (exit code 255)" in errors[0]
                and "old" not in errors[0].split("Log:")[0],
                repr(errors),
            )
            errors = play("26.3-missing", "missing")
            card = window.pushed("play.onCrashed(")
            check(
                "[missing] the card says which mod is missing and offers to install it",
                len(card) == 1 and "Lamp Mod can't run without rope-lib" in card[0] and '"fix": "missing"' in card[0]
                and '"version": "26.3-missing"' in card[0] and len(errors) == 1,
                repr(card),
            )
            patch(core.preflight, "memory_status", lambda: (16384, 9000))
            play("26.3-memory", "memory")
            card = window.pushed("play.onCrashed(")
            check("[memory] the card offers 2 GB more", len(card) == 1 and '"memoryMb": 4096' in card[0] and '"fix": "memory"' in card[0], repr(card))
            patch(core.preflight, "memory_status", lambda: (4096, 2000))
            play("26.3-memory", "memory")
            card = window.pushed("play.onCrashed(")
            check("[memory] and says so when the PC has no more", len(card) == 1 and "no more to give" in card[0] and '"fix": ""' in card[0], repr(card))
            damaged = instance("26.3-config") / "config" / "lamp.json"
            damaged.parent.mkdir(parents=True)
            damaged.write_text("{", encoding="utf-8")
            check("nothing to reset before", api.crash_reset_config()["ok"] is False)
            play("26.3-config", "config")
            card = window.pushed("play.onCrashed(")
            check("[config] the card offers to reset the damaged file", '"fix": "config"' in card[0] and str(temp).replace("\\", "") not in card[0].replace("\\", "").split('"why"')[1], repr(card))
            check("[config] which moves only that file", api.crash_reset_config()["ok"] is True and not damaged.exists()
                  and damaged.with_name("lamp.json.damaged1").exists() and api.crash_reset_config()["ok"] is False)
            errors = play("26.3-bare", "bare")
            bare_card = window.pushed("play.onCrashed(")
            check("[bare] an unknown cause is not guessed at", '"why"' not in bare_card[0], repr(bare_card))
            check(
                "[bare] the crash card still offers Copy logs, but no older crash report",
                len(bare_card) == 1 and '"hasReport": false' in bare_card[0] and not opened,
                repr(bare_card),
            )
            check(
                "[bare] and Open crash report has nothing to open",
                api.open_crash_report().get("ok") is False and not opened,
                repr(opened),
            )

            errors = play("26.3-elsewhere", "elsewhere")
            check("[elsewhere] a line in the log can't have any other file read out",
                  len(errors) == 1 and "private notes" not in errors[0], repr(errors))

            modes["26.3-survives"] = "survives"
            window.scripts.clear()
            api.play("26.3-survives", "fabric", 2048)
            join_worker("maestro-play", 60)
            alive = games[-1].process.poll() is None
            check("[survives] a crash a mod caught keeps the instance locked while the game runs",
                  alive and api._running_instance is not None and not window.pushed("play.onExited("), repr(alive))
            join_worker("maestro-play-watch", 60)
            check("[survives] and frees it when the game closes",
                  games[-1].process.poll() is not None and api._running_instance is None
                  and bool(window.pushed("play.onExited(")))

            window.answer = False
            errors = play("26.3-late", "late")
            check(
                "[late] a crash after the menu is still reported",
                len(errors) == 1 and "crashed: Unexpected error: java.io.UncheckedIOException" in errors[0],
                repr(errors),
            )
            check("[late] it reached the menu first", bool(window.pushed("job.onPlayStarted(")))
            check("[late] the crash card is shown", len(window.pushed("play.onCrashed(")) == 1, repr(window.scripts))
            check("[late] nothing opens by itself", not opened, repr(opened))

            errors = play("26.3-quit", "quit")
            check(
                "[quit] a normal quit is not an error",
                not errors and not window.dialogs and not window.pushed("play.onCrashed("),
                repr(errors),
            )
            check("[quit] and the instance is no longer running", api._running_instance is None)
        finally:
            for owner, name, value in reversed(patched):
                setattr(owner, name, value)
            for game in games:  # the log handles, or the temp folder cannot go
                game.terminate()


def test_variant_instances() -> None:
    """Fabric · Optimized has its own instance; every caller that turns a
    version into a folder uses the selected variant's."""
    print("\nPer-variant instances\n")

    patched: list[tuple[Any, str, Any]] = []

    def patch(owner: Any, name: str, value: Any) -> None:
        patched.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    from core import imports, migration

    with tempfile.TemporaryDirectory(prefix="maestro-test-gui-") as temp:
        root = Path(temp).resolve()
        plain = root / installer.INSTANCES_DIRNAME / "1.21.1"
        optimized = root / installer.INSTANCES_DIRNAME / "1.21.1-optimized"
        window = FakeWindow()
        api = web.Api()
        api.bind(window)  # type: ignore[arg-type]
        api.set_game_folder(temp)
        api._account = TEST_ACCOUNT
        try:
            # -- the mods folder button --
            opened: list[str] = []
            patch(web.os, "startfile", opened.append)
            result = api.open_instance_folder("1.21.1", "optimized")
            check(
                "Open folder with Optimized selected opens the optimized instance",
                result.get("path") == str(optimized / "mods") and opened[-1] == str(optimized / "mods"),
                repr(result),
            )
            check(
                "and marks it as ours, so it is never mistaken for an old folder",
                (installer.read_instance_marker(optimized) or {}).get("variant") == "optimized",
            )
            fabric_path = api.open_instance_folder("1.21.1", "fabric").get("path")
            vanilla_path = api.open_instance_folder("1.21.1", "vanilla").get("path")
            check(
                "Fabric and Vanilla open the shared plain instance",
                fabric_path == vanilla_path == str(plain / "mods"),
                f"{fabric_path} {vanilla_path}",
            )
            check("an unknown variant is refused", api.open_instance_folder("1.21.1", "forge").get("ok") is False)

            # -- Content install and import --
            installs: list[Path] = []

            def fake_install(_plan: Any, directory: Any, _version: str, **_kw: Any) -> Path:
                installs.append(Path(directory))
                target = Path(directory) / "mods" / "lithium.jar"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"x")
                return target

            patch(dependencies, "plan_install", lambda *_a, **_kw: dependencies.Plan(None))
            patch(dependencies, "install", fake_install)
            api.install_content("lithium", "mod", "1.21.1", "optimized")
            join_worker("maestro-content-install")
            api.install_content("lithium", "mod", "1.21.1")
            join_worker("maestro-content-install")
            check(
                "Content installs into the selected variant's instance",
                installs == [optimized, plain],
                repr(installs),
            )
            imported: list[Path] = []
            patch(imports, "import_files", lambda paths, directory, **_kw: imported.append(Path(directory)) or [])
            api.import_content_files(["C:/nowhere.jar"], "1.21.1", "optimized")
            join_worker("maestro-content-import")
            api.import_content_files(["C:/nowhere.jar"], "1.21.1", "vanilla")
            join_worker("maestro-content-import")
            check("imports go to the selected variant's instance", imported == [optimized, plain], repr(imported))
            check("the busy flag is released after content jobs", api._busy is False)

            # -- skipped mods re-offer --
            rechecked: list[Path] = []
            mods.record_skipped(optimized, [mods.CollectionEntry("KuNKN7d2", "Noisium", error="no build")])
            mods.remember_skipped(plain, "sodium", "Sodium", "no build")
            patch(mods, "recheck_skipped", lambda instance, *_a, **_k: rechecked.append(Path(instance)) or [])
            api.check_skipped("1.21.1", "optimized")
            join_worker("maestro-skipped-check")
            api.check_skipped("1.21.1", "fabric")
            join_worker("maestro-skipped-check")
            check(
                "the skipped-mods re-check reads each variant's own skip list",
                rechecked == [optimized, plain],
                repr(rechecked),
            )

            # -- Optimized is installed only once its pack finished --
            packs: list[str] = []
            outcome: dict[str, list] = {"entries": []}

            def fake_pack(version: str, directory: Any, on_progress: Any = None) -> list:
                packs.append(version)
                if not outcome["entries"]:
                    installer.record_optimized_pack(optimized, {})
                return outcome["entries"]

            patch(installer, "is_installed", lambda _vid, _dir: True)
            patch(installer, "install_optimized_profile", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("reinstalled the profile")))
            patch(installer, "install_optimization_pack", fake_pack)
            patch(installer, "link_shared_data", _make_instance_only)
            (optimized / installer.PACK_MARKER).unlink(missing_ok=True)
            outcome["entries"] = [
                mods.CollectionEntry("P7dR8mSH", "Fabric API", error="Could not reach Modrinth", retryable=True)
            ]
            window.scripts.clear()
            api.install_variant("1.21.1", "optimized")
            join_worker("maestro-install")
            check(
                "a pack that could not finish downloading is an error, not 'ready'",
                bool(window.pushed("versions.onInstallError(")) and not window.pushed("versions.onInstallComplete("),
                repr(window.scripts[-3:]),
            )
            check("and is not recorded as finished", not installer.optimized_pack_complete(optimized))
            outcome["entries"] = []
            api.install_variant("1.21.1", "optimized")
            join_worker("maestro-install")
            check(
                "the next try installs the pack again without reinstalling the profile",
                packs == ["1.21.1", "1.21.1"] and installer.optimized_pack_complete(optimized),
                repr(packs),
            )
            api.install_variant("1.21.1", "optimized")
            join_worker("maestro-install")
            check("once finished it is not installed a third time", packs == ["1.21.1", "1.21.1"], repr(packs))

            # -- plain Fabric and its Sodium --
            sodium_calls: list[Path] = []
            patch(web, "_installed_fabric_profile", lambda _v, _d: "fabric-loader-0.16.10-1.21.1")
            real_base = installer.base_game_version
            patch(
                installer,
                "base_game_version",
                lambda vid, d: "1.21.1" if vid.startswith("fabric-loader-") else real_base(vid, d),
            )
            patch(installer, "add_sodium", lambda version, instance, on_progress=None: sodium_calls.append(Path(instance)) or "still none")
            api.install_variant("1.21.1", "fabric")
            join_worker("maestro-install")
            check(
                "Play re-checks Sodium when plain Fabric was left without it",
                sodium_calls == [plain],
                repr(sodium_calls),
            )
            mods.forget_skipped(plain, "sodium")
            api.install_variant("1.21.1", "fabric")
            join_worker("maestro-install")
            check("but not when nothing says it is missing", sodium_calls == [plain], repr(sodium_calls))

            patch(web, "_installed_fabric_profile", lambda _v, _d: None)

            def fake_fabric(version: str, directory: Any, on_progress: Any = None, notes: Any = None) -> str:
                notes.append("Fabric 1.21.1 is installed without Sodium (no build).")
                return "fabric-loader-0.16.10-1.21.1"

            patch(installer, "install_fabric_with_sodium", fake_fabric)
            window.scripts.clear()
            api.install_variant("1.21.1", "fabric")
            join_worker("maestro-install")
            check(
                "a Fabric install without Sodium still succeeds, and says so",
                bool(window.pushed("versions.onInstallComplete("))
                and any("without Sodium" in s for s in window.pushed("report.onShow(")),
                repr(window.scripts),
            )

            # -- a migration is surfaced once, briefly --
            patch(migration, "migrate_all", lambda _d, **_k: ["26.2: split", "1.21.11: split"])
            patch(web, "_ordered_versions", lambda _d, *_: ([], None))
            patch(installer, "mixed_version_mods", lambda _d: {})
            window.scripts.clear()
            api.list_versions()
            join_worker("maestro-versions")
            notices = window.pushed("job.onNotice(")
            check(
                "a migration puts one short notice up",
                len(notices) == 1 and "separate folders" in notices[0],
                repr(notices),
            )
        finally:
            for owner, name, value in reversed(patched):
                setattr(owner, name, value)

    script = (WEB / "app.js").read_text(encoding="utf-8") + (WEB / "content.js").read_text(encoding="utf-8")
    for call in (
        "open_instance_folder(currentSelection.version, currentSelection.variant)",
        "install_content(project, currentContentType, shell.currentSelection.version, shell.currentSelection.variant, accepted)",
        "import_content_files(result.paths, shell.currentSelection.version, shell.currentSelection.variant)",
        "import_content_files(paths, shell.currentSelection.version, shell.currentSelection.variant)",
    ):
        check(f"the page passes the variant: {call.split('(')[0]}", call in script)


def test_unreadable_backgrounds() -> None:
    """Pillow has error types of its own for these, beside the usual ones."""
    print("\nBackground pictures that can't be used\n")
    import base64
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    def png(size: int, *more: bytes) -> str:
        header = chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
        return "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + header + b"".join(more)).decode()

    api = web.Api()
    packed = zlib.compress(b"\0" * 72)
    pixels = chunk(b"IDAT", packed)
    # Half the pixels, then nonsense where the rest should be.
    damaged = png(8, chunk(b"IDAT", packed[:5]), b"\0\0\0\x04\x89D\xe5\xe5abcdefgh")
    for label, picture in (("a damaged one", damaged), ("a gigantic one", png(30000, pixels))):
        try:
            result: Any = api.import_background_data(picture)
        except Exception as exc:  # noqa: BLE001 -- what this is about
            result = {"ok": None, "error": repr(exc)}
        check(f"{label} is refused with a reason", result["ok"] is False and bool(result["error"]), str(result))
    check("a small good one still works", api.import_background_data(png(8, pixels, chunk(b"IEND", b"")))["ok"] is True)
    api.reset_background()


def test_small_mishaps() -> None:
    """One failed read, write or dialog must not cost more than itself."""
    print("\nSmall mishaps\n")
    path = web.settings_path()
    kept = path.read_bytes() if path.exists() else None
    real_read, real_confirm, real_release = Path.read_text, web.dialogs.confirm, web.update.latest_release
    real_handler = logging.handlers.RotatingFileHandler
    logger = logging.getLogger("maestro")
    handlers = logger.handlers[:]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"gameFolder": "D:/Games", "language": "el"}', encoding="utf-8")

        def locked(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == path:
                raise PermissionError(13, "in use")
            return real_read(self, *args, **kwargs)

        Path.read_text = locked  # type: ignore[method-assign]
        saved = web._write_setting("theme", "dark")
        Path.read_text = real_read  # type: ignore[method-assign]
        check("settings that can't be read are not written over",
              saved is False and "D:/Games" in path.read_text(encoding="utf-8"), path.read_text(encoding="utf-8"))

        def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("no")

        api = web.Api()
        api.bind(FakeWindow())  # type: ignore[arg-type]
        web.dialogs.confirm = broken
        check("without an answer nothing is deleted", api._confirm("Delete", "Sure?", needed=True) is False)
        window, api._window = api._window, None
        check("nor without a window to ask in", api._confirm("Delete", "Sure?", needed=True) is False and api._confirm("Warn", "Go on?"))
        api._window = window
        check("but a warning still lets a job go on", api._confirm("Warning", "Go on?") is True)

        api._update_info = object()  # type: ignore[assignment]
        web.update.latest_release = lambda: type("Release", (), {
            "available": None, "version": "1.0.0", "published": "", "notes": ()})()
        api._check_for_update_worker()
        check("an update that was withdrawn can't be installed", api._update_info is None)

        log = path.with_name("out-of-memory.log")
        log.write_text("java.lang.OutOfMemoryError: Java heap space\n", encoding="utf-8")
        ended = type("Game", (), {"log_path": log, "pid": 1})()
        api._update_info = web.update.UpdateInfo("1.0", "2.0", "https://github.com/x", "https://github.com/a", "https://github.com/b", 1)
        try:
            answer = api.install_update("2.0")
        except OSError:
            answer = {}
        check("a question that can't be asked installs no update", answer.get("cancelled") is True, repr(answer))
        api._busy = True
        recovered: list[Any] = []
        real_recover = core.removal.recover
        core.removal.recover = recovered.append
        try:
            api._run_migration(path.parent)
        finally:
            core.removal.recover = real_recover
        api._busy = False
        check("nothing moves instances while a job works on them", recovered == [])

        class User32:
            """One visible window of process 1 that is not minimized."""

            moved: list[int] = []
            IsWindowVisible = GetWindowTextLengthW = SetForegroundWindow = staticmethod(lambda _handle: 1)
            IsIconic = staticmethod(lambda _handle: 0)
            EnumWindows = staticmethod(lambda each, _extra: each(5, 0))
            ShowWindow = staticmethod(lambda _handle, how: User32.moved.append(how))

            @staticmethod
            def GetWindowThreadProcessId(_handle: int, pid: Any) -> None:
                pid._obj.value = 1

        real_user32 = web.ctypes.windll.user32
        web.ctypes.windll.user32 = User32
        api._game, api._game_running = type("Game", (), {"pid": 1})(), lambda: True
        try:
            focused = api.focus_game()
        finally:
            web.ctypes.windll.user32 = real_user32
            api._game = None
            del api._game_running
        check("a maximized game stays maximized", focused["ok"] is True and User32.moved == [], repr(User32.moved))

        crash = {"game": ended, "message": "x", "report": None}
        api._last_launch = {"history": ("1.21.4", "fabric"), "game": object(), "profile": "p", "directory": path.parent,
                            "gameDirectory": path.parent, "variant": "fabric", "memoryMb": 2048, "java": None}
        check("a crash gets no advice from the game started after it", api._crash_help(crash) == {})
        api._last_launch["game"] = ended
        check("and gets it from its own", bool(api._crash_help(crash).get("why")))
        log.unlink()

        for handler in handlers:
            logger.removeHandler(handler)
        logging.handlers.RotatingFileHandler = broken  # type: ignore[assignment,misc]
        try:
            started = bool(web._configure_logging())
        except OSError:
            started = False
        check("a log that can't be opened does not stop the launcher", started)
    finally:
        logging.handlers.RotatingFileHandler = real_handler  # type: ignore[misc]
        logger.handlers[:] = handlers
        Path.read_text = real_read  # type: ignore[method-assign]
        web.dialogs.confirm, web.update.latest_release = real_confirm, real_release
        if kept is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(kept)


def test_robustness() -> None:
    """Phase 0 bug hunt: the paths that used to strand the launcher."""
    print("\nRobustness: stuck locks, double launches, stale logins\n")

    import requests

    from core.auth import AuthError, LoginRequired
    from core.launch import LaunchError

    patched: list[tuple[Any, str, Any]] = []

    def patch(owner: Any, name: str, value: Any) -> None:
        patched.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def raiser(exc: BaseException) -> Callable[..., Any]:
        def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise exc

        return fail

    def fresh_api(temp: str, account: Any = TEST_ACCOUNT) -> tuple[web.Api, FakeWindow]:
        window = FakeWindow()
        api = web.Api()
        api.bind(window)  # type: ignore[arg-type]
        api.set_game_folder(temp)
        if account is not None:
            # Saved, as a real sign-in would have: renewing reads the store.
            accounts.add_or_update(temp, account)
        api._account = account
        return api, window

    def network_error() -> AuthError:
        try:
            raise requests.ConnectionError("simulated: offline")
        except requests.ConnectionError as cause:
            try:
                raise AuthError(f"Could not reach the login servers: {cause}") from cause
            except AuthError as exc:
                return exc
        raise AssertionError("unreachable")

    with tempfile.TemporaryDirectory(prefix="maestro-test-robust-") as temp:
        try:
            # -- unexpected exceptions in workers still release the lock --
            patch(web.Api, "_ensure_profile", raiser(RuntimeError("boom")))
            run_case(
                "a version install (RuntimeError)", "maestro-install",
                lambda api: api.install_variant("1.21.1", "fabric"), temp, TEST_ACCOUNT,
            )
            patch(mods, "search_page", raiser(RuntimeError("boom")))
            run_case(
                "a search (RuntimeError)", "maestro-content-search",
                lambda api: api.search_content("sodium", "mod", "1.21.1"), temp, TEST_ACCOUNT,
            )
            patch(dependencies, "plan_install", raiser(RuntimeError("boom")))
            run_case(
                "a mod install (RuntimeError)", "maestro-content-install",
                lambda api: api.install_content("sodium", "mod", "1.21.1"), temp, TEST_ACCOUNT,
            )
            patch(accounts, "sign_in", raiser(RuntimeError("boom")))
            run_case(
                "a sign in (RuntimeError)", "maestro-login",
                lambda api: api.sign_in(), temp, TEST_ACCOUNT,
            )
            run_case(
                "a launch with an unreadable memory setting", "maestro-play",
                lambda api: api.play("1.21.1", "fabric", "lots"), temp, TEST_ACCOUNT,
            )

            # -- sign in while the saved login is still being restored --
            api, _window = fresh_api(temp, None)
            api._restoring = True
            refused = api.sign_in()
            check("Sign in waits for a restore in flight", refused.get("ok") is False, repr(refused))
            check("and does not take the busy flag", api._busy is False)

            # -- Play while the game is still starting --
            class Running:
                pid = 777

                def is_running(self) -> bool:
                    return True

            api, _window = fresh_api(temp)
            api._game = Running()  # type: ignore[assignment]
            again = api.play("1.21.1", "fabric", 2048)
            check("Play is refused while the game still runs", again.get("ok") is False, repr(again))
            check("the refusal says so in plain words", "already running" in str(again.get("error")))
            check("and leaves the busy flag alone", api._busy is False)

            # -- an old access token is renewed before launching --
            launched: list[str] = []

            def fake_launch(_version: str, _directory: Any, _user: str, _uuid: str, token: str, **_kw: Any) -> Any:
                launched.append(token)
                raise LaunchError("stop here")

            renewed = Account(username="Tester", uuid=TEST_ACCOUNT.uuid,
                              access_token="renewed-token", refresh_token="renewed-refresh")
            patch(web.Api, "_ensure_profile", lambda _self, version, *_args: version)
            patch(web.Api, "_confirm_world_state", lambda _self, *_args: True)
            patch(installer, "link_shared_data", _make_instance_only)
            patch(launch, "launch", fake_launch)
            patch(web, "_client_id", lambda: "test-client-id")
            patch(auth, "refresh", lambda *_args: renewed)
            api, window = fresh_api(temp)
            api._account_obtained = time.monotonic() - web.ACCESS_TOKEN_MAX_AGE_S - 60
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            check("a day-old token is renewed before launching", launched == ["renewed-token"], repr(launched))
            check("the renewed login is kept", api._account is renewed)
            check(
                "and its rotated token is saved for that account",
                accounts.load_token(temp, TEST_ACCOUNT.uuid) == "renewed-refresh",
            )

            # A recent token is used as it is, without a round trip.
            launched.clear()
            patch(auth, "refresh", raiser(AssertionError("must not renew a fresh token")))
            api, window = fresh_api(temp)
            api._account_obtained = time.monotonic()
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            check("a fresh token is not renewed", launched == ["fake-access-token"], repr(launched))

            # A login that can no longer be renewed signs out and says what to click.
            launched.clear()
            patch(auth, "refresh", raiser(LoginRequired("expired")))
            api, window = fresh_api(temp)
            api._account_obtained = time.monotonic() - web.ACCESS_TOKEN_MAX_AGE_S - 60
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            check("an expired login does not launch", not launched, repr(launched))
            check("an expired login signs out", api._account is None and bool(window.pushed("account.onSignedOut(")))
            check(
                "and the account stays listed, marked Sign in again",
                [entry.needs_sign_in for entry in accounts.list_accounts(temp)] == [True],
                repr(accounts.list_accounts(temp)),
            )
            errors = window.pushed("job.onError(")
            check("and says to click Sign in", bool(errors) and "Sign in" in errors[-1], repr(errors))
            check("and releases the busy flag", api._busy is False)

            # -- offline start --
            saved = Account(username="Tester", uuid=TEST_ACCOUNT.uuid, access_token="",
                            refresh_token="saved-refresh")
            accounts.add_or_update(temp, saved)
            patch(auth, "refresh", raiser(network_error()))
            api, window = fresh_api(temp, None)
            api.restore_account()
            join_worker("maestro-restore")
            check(
                "offline, the saved login is kept",
                api._account is not None and api._account.uuid == saved.uuid
                and not api._account.access_token,
                repr(api._account),
            )
            check("offline, the page shows it signed in", bool(window.pushed("account.onSignedIn(")))
            check("offline, the restore flag clears", api._restoring is False)
            launched.clear()
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            check(
                "offline, Play still starts single-player",
                launched == [web.OFFLINE_ACCESS_TOKEN],
                repr(launched),
            )

            # -- a watcher whose reporting fails still frees the Play button --
            patch(launch, "find_crash_report", raiser(OSError("disk went away")))
            api, window = fresh_api(temp)
            game = launch.RunningGame(
                process=_FakeProcess(),  # type: ignore[arg-type]
                log_path=Path(temp) / "game.log",
                command=[],
            )
            api._watch_until_exit(game, "1.21.1", Path(temp))
            join_worker("maestro-play-watch")
            check(
                "the Play button hears the game exit even if reporting fails",
                bool(window.pushed("play.onExited(")),
                repr(window.scripts),
            )
        finally:
            for owner, name, value in reversed(patched):
                setattr(owner, name, value)

    # -- an install cut short is repaired on the next Play --
    with tempfile.TemporaryDirectory(prefix="maestro-test-repair-") as temp:
        folder = Path(temp) / "versions" / "1.21.1"
        folder.mkdir(parents=True)
        (folder / "1.21.1.json").write_text(
            '{"id": "1.21.1", "downloads": {"client": {"size": 1000, "url": "x", "sha1": "y"}}}',
            encoding="utf-8",
        )
        repaired: list[str] = []
        real_install = installer.install_version
        installer.version_files_complete = _REAL_VERSION_FILES_COMPLETE
        installer.install_version = lambda version_id, *_a, **_k: repaired.append(version_id)
        try:
            api = web.Api()
            api.bind(FakeWindow())  # type: ignore[arg-type]
            api._ensure_profile("1.21.1", "vanilla", Path(temp), lambda _p: None)
        finally:
            installer.install_version = real_install
            installer.version_files_complete = lambda _version_id, _directory: True
        check("a version missing its client jar is repaired on Play", repaired == ["1.21.1"], repr(repaired))


# -- M9: pre-flight, repair, copy logs, accounts, skins, joins and packs -------


class _Patcher:
    """Monkeypatches undone in reverse order."""

    def __init__(self) -> None:
        self.saved: list[tuple[Any, str, Any]] = []

    def __call__(self, owner: Any, name: str, value: Any) -> None:
        self.saved.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def undo(self) -> None:
        for owner, name, value in reversed(self.saved):
            setattr(owner, name, value)
        self.saved.clear()


def _menu_launch(record: list[dict]) -> Callable[..., Any]:
    """A launch.launch stand-in whose game reaches the menu and exits at once."""

    def fake_launch(version_id: str, directory: Any, user: str, uuid: str, token: str, **kwargs: Any) -> Any:
        game_directory = Path(kwargs["game_directory"])
        game_directory.mkdir(parents=True, exist_ok=True)
        log = game_directory / "fake.log"
        log.write_text("[Render thread/INFO]: Sound engine started\n", encoding="utf-8")
        record.append({"version_id": version_id, "token": token, **kwargs})
        return launch.RunningGame(process=_FakeProcess(), log_path=log, command=[])  # type: ignore[arg-type]

    return fake_launch


def _play_api(temp: str) -> tuple[web.Api, FakeWindow]:
    window = FakeWindow()
    api = web.Api()
    api.bind(window)  # type: ignore[arg-type]
    api.set_game_folder(temp)
    api._account = TEST_ACCOUNT
    api._account_obtained = time.monotonic()
    return api, window


def _payload(script: str) -> Any:
    """The JSON argument of one pushed call."""
    import json

    return json.loads(script[script.index("(") + 1: script.rindex(")")])


def test_preflight() -> None:
    """Play runs the pre-flight after installing: ok launches silently, warn
    and block stop with a checklist, and Launch anyway passes warnings only."""
    print("\nPre-flight before Play\n")
    patch = _Patcher()
    launches: list[dict] = []
    calls: list[dict] = []
    verdict = {"status": preflight.OK}

    def fake_preflight(game: Any, version_id: str, variant: str, memory_mb: int, instance: Any, **_kw: Any) -> Any:
        calls.append({"version_id": version_id, "variant": variant, "memory": memory_mb, "instance": Path(instance)})
        checks = [preflight.PreflightCheck("disk", preflight.OK, "Disk space", "Plenty free.")]
        if verdict["status"] == preflight.WARN:
            checks.append(preflight.PreflightCheck(
                "ram", preflight.WARN, "Memory", "2 GB is low for mods.", preflight.FIX_AUTO_RAM))
        elif verdict["status"] == preflight.BLOCK:
            checks.append(preflight.PreflightCheck(
                "install", preflight.BLOCK, "Game files", "The client jar is damaged.", preflight.FIX_REPAIR))
        return preflight.PreflightResult(checks=checks, recommended_memory_mb=4096, profile_id=version_id)

    try:
        patch(preflight, "run_preflight", fake_preflight)
        patch(web.Api, "_ensure_profile", lambda _self, version, *_a: f"fabric-loader-0.16.10-{version}")
        patch(web.Api, "_confirm_world_state", lambda _self, *_a: True)
        patch(installer, "link_shared_data", _make_instance_only)
        patch(launch, "launch", _menu_launch(launches))
        with tempfile.TemporaryDirectory(prefix="maestro-test-preflight-") as temp:
            api, window = _play_api(temp)

            api.play("1.21.1", "fabric", 3072)
            join_worker("maestro-play")
            join_worker("maestro-play-watch")
            check("all-ok launches without showing anything", len(launches) == 1 and not window.pushed("preflight.onResult("), repr(window.scripts))
            check(
                "the checks ran after the install, on the installed profile",
                calls and calls[0]["version_id"] == "fabric-loader-0.16.10-1.21.1" and calls[0]["memory"] == 3072,
                repr(calls),
            )
            check(
                "and on the instance the game launches in",
                calls and calls[0]["instance"] == Path(launches[0]["game_directory"]),
                repr(calls),
            )

            verdict["status"] = preflight.WARN
            launches.clear()
            window.scripts.clear()
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            shown = window.pushed("preflight.onResult(")
            check("a warning stops the launch", not launches, repr(launches))
            check("and sends the checklist", len(shown) == 1, repr(window.scripts))
            payload = _payload(shown[0]) if shown else {}
            check(
                "the checklist carries status, fix and the RAM to set",
                payload.get("status") == "warn" and payload.get("blocked") is False
                and payload.get("recommendedMemoryMb") == 4096
                and any(c.get("fix") == "auto_fix_ram" for c in payload.get("checks", [])),
                repr(payload),
            )
            check(
                "and the request to replay, for Launch anyway / Auto-fix RAM",
                payload.get("request") == {"version": "1.21.1", "variant": "fabric", "memoryMb": 2048, "join": None},
                repr(payload.get("request")),
            )
            check("the busy flag is released at the checklist", api._busy is False)

            api.play("1.21.1", "fabric", 2048, None, True)
            join_worker("maestro-play")
            join_worker("maestro-play-watch")
            check("Launch anyway goes past warnings", len(launches) == 1, repr(launches))

            verdict["status"] = preflight.BLOCK
            launches.clear()
            window.scripts.clear()
            api.play("1.21.1", "fabric", 2048, None, True)
            join_worker("maestro-play")
            blocked = window.pushed("preflight.onResult(")
            check("a blocker stops even Launch anyway", not launches and len(blocked) == 1, repr(window.scripts))
            check(
                "and offers Repair",
                bool(blocked) and _payload(blocked[0]).get("blocked") is True
                and any(c.get("fix") == "repair" for c in _payload(blocked[0]).get("checks", [])),
                repr(blocked),
            )

            # Auto-fix RAM: the page saves recommendedMemoryMb and plays again.
            def ram_rule(game: Any, version_id: str, variant: str, memory_mb: int, instance: Any, **_kw: Any) -> Any:
                status = preflight.WARN if memory_mb < 4096 else preflight.OK
                return preflight.PreflightResult(
                    checks=[preflight.PreflightCheck("ram", status, "Memory", "detail", preflight.FIX_AUTO_RAM)],
                    recommended_memory_mb=4096,
                )

            preflight.run_preflight = ram_rule
            launches.clear()
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            check("too little RAM stops at the checklist", not launches)
            api.play("1.21.1", "fabric", 4096)
            join_worker("maestro-play")
            join_worker("maestro-play-watch")
            check(
                "after Auto-fix RAM the same Play launches with the new memory",
                len(launches) == 1 and launches[0]["memory_mb"] == 4096,
                repr(launches),
            )

            # A check that crashes must not be what stops a launch.
            preflight.run_preflight = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom"))
            launches.clear()
            api.play("1.21.1", "fabric", 4096)
            join_worker("maestro-play")
            join_worker("maestro-play-watch")
            check("a pre-flight that crashes does not block Play", len(launches) == 1, repr(launches))

            for unusable in (512, 1023, 0, -1, None, "lots"):
                launches.clear()
                api.play("1.21.1", "fabric", unusable)
                join_worker("maestro-play")
                join_worker("maestro-play-watch")
                check(f"asking for {unusable!r} MB starts with 2 GB", [entry["memory_mb"] for entry in launches] == [2048], repr(launches))
    finally:
        patch.undo()

    script = (WEB / "troubleshoot.js").read_text(encoding="utf-8")
    check(
        "the page's Auto-fix RAM saves the recommendation and plays again",
        'writeLocal("maestro.memoryMb", String(result.recommendedMemoryMb))' in script
        and "startPlay(result.request.version, result.request.variant, result.request.join, false)" in script,
    )
    check(
        "Launch anyway is off for blockers",
        "preflightLaunchButton.disabled = shell.jobBusy || !!preflightResult.blocked" in script,
    )


def test_repair() -> None:
    """Repair runs on a worker with progress, can be cancelled, and refuses
    while that instance's game runs or another job does."""
    print("\nRepair game files\n")
    from core import repair

    patch = _Patcher()
    started = threading.Event()
    seen: list[tuple] = []

    def slow_repair(game: Any, version_id: str, variant: str, instance: Any,
                    on_progress: Any = None, cancel_event: Any = None) -> Any:
        seen.append((version_id, variant, Path(instance)))
        if on_progress:
            on_progress(Progress("Checking files", 1, 2))
        started.set()
        if cancel_event is not None and cancel_event.wait(10):
            raise repair.RepairCancelled("Cancelled.")
        raise AssertionError("cancel never arrived")

    try:
        patch(repair, "repair_instance", slow_repair)
        patch(web.Api, "_run_migration", lambda _self, *_a, **_k: None)
        with tempfile.TemporaryDirectory(prefix="maestro-test-repair-") as temp:
            api, window = _play_api(temp)
            result = api.repair_game("1.21.1", "fabric")
            check("Repair starts", result.get("ok") is True, repr(result))
            check("the worker reports progress", started.wait(10))
            check("the page is told to show Cancel", bool(window.pushed("repair.onStarted(")))
            second = api.repair_game("1.21.1", "fabric")
            check("a second repair is refused while one runs", second.get("ok") is False, repr(second))
            api.cancel_repair()
            join_worker("maestro-repair")
            check(
                "Cancel stops it and says so",
                any("Repair cancelled" in s for s in window.pushed("job.onResult(")),
                repr(window.scripts),
            )
            check("Cancel is hidden again", bool(window.pushed("repair.onFinished(")))
            check("the busy flag is released", api._busy is False)
            check(
                "it repaired the selected variant's instance",
                seen and seen[0][:2] == ("1.21.1", "fabric")
                and seen[0][2] == installer.variant_instance("1.21.1", "fabric", Path(temp).resolve()),
                repr(seen),
            )
            check("progress reached the bar", bool(window.pushed("job.onProgress(")))

            # Refused while that instance's game runs.
            class Running:
                pid = 99

                def is_running(self) -> bool:
                    return True

            api._game = Running()  # type: ignore[assignment]
            api._running_instance = installer.variant_instance("1.21.1", "fabric", Path(temp).resolve())
            refused = api.repair_game("1.21.1", "fabric")
            check(
                "refused while that instance's game runs, in plain words",
                refused.get("ok") is False and refused.get("error") == "Close Minecraft first, then click Repair again.",
                repr(refused),
            )
            check("_instance_running sees it", api._instance_running(api._running_instance))
            check("another instance is not running", not api._instance_running(Path(temp) / "elsewhere"))

            # A finished repair shows its summary.
            api._game = None
            api._running_instance = None
            patch(repair, "repair_instance", lambda *_a, **_k: repair.RepairSummary(checked_files=10, repaired_files=2))
            window.scripts.clear()
            api.repair_game("1.21.1", "vanilla")
            join_worker("maestro-repair")
            reports = window.pushed("report.onShow(")
            check(
                "a finished repair shows the summary",
                len(reports) == 1 and "Checked 10 files, repaired 2. Ready to play." in reports[0],
                repr(window.scripts),
            )
            patch(repair, "repair_instance", lambda *_a, **_k: (_ for _ in ()).throw(repair.RepairError("No internet. Click Repair again.")))
            window.scripts.clear()
            api.repair_game("1.21.1", "vanilla")
            join_worker("maestro-repair")
            check(
                "a failed repair says why and unlocks",
                any("No internet" in s for s in window.pushed("job.onError(")) and api._busy is False,
                repr(window.scripts),
            )
    finally:
        patch.undo()


def test_copy_logs() -> None:
    """Copy logs writes the bundle with every known token as a secret, puts
    the file on the clipboard, and falls back to the path, then to nothing."""
    print("\nCopy logs for help\n")
    patch = _Patcher()
    written: list[dict] = []
    clipboard: list[list[tuple[int, bytes]]] = []
    revealed: list[Path] = []
    behaviour = {"file": True, "text": True}

    def fake_write(output: Any, game: Any, instance: Any, version_id: str, variant: str,
                   memory_mb: int, launcher_log: Any, java_path: Any, account_tokens: Any = ()) -> Path:
        target = Path(output) / "maestro-support-test.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("bundle", encoding="utf-8")
        written.append({"instance": Path(instance), "version_id": version_id, "variant": variant,
                        "memory": memory_mb, "tokens": list(account_tokens)})
        return target

    def fake_clipboard(items: list[tuple[int, bytes]]) -> bool:
        clipboard.append(items)
        if items[0][0] == web.CF_HDROP:
            return behaviour["file"]
        return behaviour["text"]

    with tempfile.TemporaryDirectory(prefix="maestro-test-logs-") as temp, \
            tempfile.TemporaryDirectory(prefix="maestro-test-support-") as support:
        try:
            patch(core.logbundle, "write_bundle", fake_write)
            patch(web, "_clipboard_set", fake_clipboard)
            patch(web, "support_dir", lambda: Path(support))
            patch(web, "_reveal_in_explorer", revealed.append)
            patch(installer, "find_java_executable", lambda *_a, **_k: None)
            api, window = _play_api(temp)
            other = Account(username="Second", uuid="11111111111111111111111111111111",
                            access_token="", refresh_token="second-refresh-secret")
            accounts.add_or_update(temp, TEST_ACCOUNT)
            accounts.add_or_update(temp, other, make_active=False)

            started = api.copy_logs("1.21.1", "fabric", 3072)
            check("Copy logs starts", started.get("ok") is True, repr(started))
            join_worker("maestro-logs")
            tokens = written[0]["tokens"] if written else []
            check(
                "every known token is passed as a secret",
                {"fake-access-token", "fake-refresh-token", "second-refresh-secret"} <= set(tokens),
                repr(tokens),
            )
            check(
                "for the selected version and its instance",
                written and written[0]["version_id"] == "1.21.1" and written[0]["memory"] == 3072
                and written[0]["instance"] == installer.variant_instance("1.21.1", "fabric", Path(temp).resolve()),
                repr(written),
            )
            hdrop = clipboard[0][0] if clipboard else (0, b"")
            check("the file goes on the clipboard as CF_HDROP", hdrop[0] == web.CF_HDROP, repr(hdrop[0]))
            check(
                "naming the saved bundle, wide and double-null terminated",
                hdrop[1][20:].decode("utf-16-le") == str(Path(support) / "maestro-support-test.txt") + "\0\0",
                repr(hdrop[1][20:60]),
            )
            saved = window.pushed("support.onSaved(")
            check(
                "the page says it is saved, copied and token-free",
                saved and "Saved and copied -- paste it into Discord. Login tokens were removed automatically."
                in saved[0] and '"copied": "file"' in saved[0],
                repr(saved),
            )
            check("no token ever reaches the page", not any(
                secret in script for script in window.scripts
                for secret in ("fake-access-token", "fake-refresh-token", "second-refresh-secret")))
            opened = api.open_support_folder()
            check(
                "Open folder selects the bundle in Explorer",
                opened.get("ok") is True and revealed == [Path(support) / "maestro-support-test.txt"],
                repr(revealed),
            )

            behaviour["file"] = False
            clipboard.clear()
            window.scripts.clear()
            api.copy_logs("1.21.1", "fabric", 3072)
            join_worker("maestro-logs")
            saved = window.pushed("support.onSaved(")
            check(
                "if CF_HDROP fails, the path is copied as text instead",
                len(clipboard) == 2 and clipboard[1][0][0] == web.CF_UNICODETEXT
                and clipboard[1][0][1].decode("utf-16-le").rstrip("\0") == str(Path(support) / "maestro-support-test.txt"),
                repr(clipboard),
            )
            check("and the page says so", saved and '"copied": "path"' in saved[0] and "location was copied" in saved[0], repr(saved))

            behaviour["text"] = False
            window.scripts.clear()
            api.copy_logs("1.21.1", "fabric", 3072)
            join_worker("maestro-logs")
            saved = window.pushed("support.onSaved(")
            check(
                "if nothing can be copied, it still says where the file is",
                saved and '"copied": null' in saved[0] and "Open folder" in saved[0],
                repr(saved),
            )

            # After a crash the card asks with no version: the last launch.
            api._last_launch = {"version": "fabric-loader-0.16.10-1.21.1", "variant": "fabric",
                                "gameDirectory": Path(temp) / "inst", "memoryMb": 6144}
            written.clear()
            api.copy_logs()
            join_worker("maestro-logs")
            check(
                "the crash card's Copy logs describes the game that stopped",
                written and written[0]["version_id"] == "fabric-loader-0.16.10-1.21.1"
                and written[0]["memory"] == 6144 and written[0]["instance"] == Path(temp) / "inst",
                repr(written),
            )
            api._last_launch = None
            nothing = api.copy_logs()
            check("with no launch and no version it asks for a version", nothing.get("ok") is False, repr(nothing))

            patch(core.logbundle, "write_bundle", lambda *_a, **_k: (_ for _ in ()).throw(
                core.logbundle.LogBundleError("The support file could not be saved. Check free disk space.")))
            window.scripts.clear()
            api.copy_logs("1.21.1", "fabric", 3072)
            join_worker("maestro-logs")
            check(
                "a bundle that cannot be written says why",
                bool(window.pushed("support.onFailed(")) and any("free disk space" in s for s in window.pushed("job.onError(")),
                repr(window.scripts),
            )
            check("and a later Copy logs is not blocked", api._copying is False)
        finally:
            patch.undo()


def test_accounts() -> None:
    """Accounts through the Api: migration of the old single login, add,
    switch, remove (asked first), Sign in again -- tokens never in the page."""
    print("\nMultiple accounts\n")
    patch = _Patcher()
    first = Account(username="Alpha", uuid="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    access_token="alpha-access", refresh_token="alpha-refresh")
    second = Account(username="Bravo", uuid="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                     access_token="bravo-access", refresh_token="bravo-refresh")
    by_token = {"alpha-refresh": first, "bravo-refresh": second}
    logins: list[dict] = []

    def fake_refresh(_client_id: str, token: str) -> Account:
        if token not in by_token:
            raise auth.LoginRequired("expired")
        return by_token[token]

    def fake_login(_client_id: str, **kwargs: Any) -> Account:
        logins.append(kwargs)
        return second

    with tempfile.TemporaryDirectory(prefix="maestro-test-accounts-") as temp:
        try:
            patch(web, "_client_id", lambda: "test-client-id")
            patch(auth, "refresh", fake_refresh)
            patch(auth, "login", fake_login)

            # The old single-account file, as an older version wrote it.
            auth.save_account(first, temp)
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(temp)
            api.restore_account()
            join_worker("maestro-restore")
            check("the old saved login is migrated and restored", api._account is not None and api._account.uuid == first.uuid)
            check(
                "the old file is kept aside, not deleted",
                not auth.account_path(temp).exists()
                and Path(str(auth.account_path(temp)) + ".migrated").exists(),
            )
            listed = window.pushed("account.onAccounts(")
            check("the page gets the account list", bool(listed) and '"username": "Alpha"' in listed[-1], repr(listed))

            # Add account: Microsoft's picker, then it is active.
            result = api.sign_in()
            join_worker("maestro-login")
            check("Add account signs in with the account picker", result.get("ok") is True and logins and logins[0].get("select_account") is True, repr(logins))
            check("the new account is active", api._account is second and accounts.get_active(temp).uuid == second.uuid)
            names = [entry["username"] for entry in api.get_accounts()["accounts"]]
            check("both accounts are listed", sorted(names) == ["Alpha", "Bravo"], repr(names))

            # Switch back.
            switched = api.switch_account(first.uuid)
            join_worker("maestro-restore")
            check("switching renews and activates the chosen account", switched.get("ok") is True and api._account is first, repr(switched))
            check("the choice is persisted", accounts.get_active(temp).uuid == first.uuid)
            check("the label follows", '"username": "Alpha"' in window.pushed("account.onSignedIn(")[-1])

            # An expired one is kept, flagged Sign in again.
            del by_token["bravo-refresh"]
            api.switch_account(second.uuid)
            join_worker("maestro-restore")
            entry = next(e for e in api.get_accounts()["accounts"] if e["uuid"] == second.uuid)
            check("an expired login stays listed as Sign in again", entry["needsSignIn"] is True and api._account is None, repr(entry))
            by_token["bravo-refresh"] = second
            api.sign_in()
            join_worker("maestro-login")
            entry = next(e for e in api.get_accounts()["accounts"] if e["uuid"] == second.uuid)
            check("Sign in again clears the flag", entry["needsSignIn"] is False and api._account is second, repr(entry))

            # Remove asks first; Cancel keeps it.
            window.answer = False
            kept = api.remove_account(first.uuid)
            check("Remove asks first, and Cancel keeps the account", kept.get("cancelled") is True and len(accounts.list_accounts(temp)) == 2, repr(kept))
            check("through the owned dialog helper", window.dialogs[-1:] == ["Remove account"], repr(window.dialogs))

            # Removing the active one falls to the next account.
            api.switch_account(first.uuid)
            join_worker("maestro-restore")
            window.answer = True
            removed = api.remove_account(first.uuid)
            join_worker("maestro-restore")
            check("removing the active account switches to the next", removed.get("ok") is True and api._account is not None and api._account.uuid == second.uuid, repr(api._account))
            check("it is gone from the store", [e.uuid for e in accounts.list_accounts(temp)] == [second.uuid])

            removed = api.remove_account(second.uuid)
            check("removing the last one signs out", removed.get("ok") is True and api._account is None)
            check("and the page falls back to Sign in", window.pushed("account.onSignedOut(") != [])

            # Busy: account changes wait for the job.
            api._busy = True
            check("no switching while a job runs", api.switch_account(first.uuid).get("ok") is False)
            api._busy = False

            # Integration: a skin picked for one account is dropped on switch.
            api.sign_in()
            join_worker("maestro-login")
            accounts.add_or_update(temp, first, make_active=False)
            api._pending_skin = b"picked-for-bravo"
            api.switch_account(first.uuid)
            join_worker("maestro-restore")
            check("switching drops a skin picked for the old account", api._pending_skin is None)

            # Remove is refused while a restore is still in flight.
            api._restoring = True
            refused = api.remove_account(second.uuid)
            api._restoring = False
            check("no removing while a login is being restored", refused.get("ok") is False
                  and len(accounts.list_accounts(temp)) == 2, repr(refused))

            # A play worker that finds no account says so and unlocks.
            api._account = None
            api._busy = True
            api._start_job("maestro-play", api._play_worker, "1.21.1", "vanilla", 2048)
            join_worker("maestro-play")
            check("a play worker with no account releases the busy flag", api._busy is False)
            check("and says to sign in", "Sign in first" in (window.pushed("job.onError(") or [""])[-1])

            # A token a game was launched with stays redacted after a switch.
            api._session_tokens.add("old-launch-access")
            check("launch tokens are redacted from support bundles",
                  "old-launch-access" in api._known_tokens(Path(temp)))

            # The Skin panel follows a switch.
            page = (WEB / "app.js").read_text(encoding="utf-8")
            check("the Skin panel reloads when the account changes",
                  "accountUuid !== previousUuid && shell.skinsPanel && !shell.skinsPanel.hidden" in page)

            secrets = ("alpha-access", "alpha-refresh", "bravo-access", "bravo-refresh")
            check(
                "no token ever reaches the page",
                not any(secret in script for script in window.scripts for secret in secrets),
            )
        finally:
            patch.undo()


def _skin_png(width: int = 64, height: int = 64) -> bytes:
    import io as _io

    from PIL import Image as _Image

    buffer = _io.BytesIO()
    _Image.new("RGBA", (width, height), (120, 80, 40, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


class _PickingWindow(FakeWindow):
    """A FakeWindow whose file dialog returns ``picked``."""

    def __init__(self, picked: list[str]) -> None:
        super().__init__()
        self.picked = picked

    def create_file_dialog(self, *_args: Any, **_kwargs: Any) -> list[str]:
        return self.picked


def test_skins() -> None:
    """Skin profile, offline cache, picking (validated before preview) and
    upload with one refresh after a 401."""
    print("\nSkins\n")
    from core import skins

    patch = _Patcher()
    png = _skin_png()
    uploads: list[tuple[str, str]] = []

    profile = skins.Profile(
        name="Tester", uuid=TEST_ACCOUNT.uuid, skins=(), capes=(),
        active_skin_url="https://textures.minecraft.net/texture/abc", active_variant="SLIM",
        active_cape_url="https://textures.minecraft.net/texture/cape",
    )

    def fake_fetch(url: str, cache: Any, uuid: str) -> bytes:
        data = _skin_png(64, 32) if url.endswith("cape") else png
        folder = Path(cache)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{uuid}.png").write_bytes(data)
        return data

    with tempfile.TemporaryDirectory(prefix="maestro-test-skins-") as temp, \
            tempfile.TemporaryDirectory(prefix="maestro-test-skincache-") as cache:
        try:
            patch(web, "skins_cache_dir", lambda: Path(cache))
            patch(web, "_client_id", lambda: "test-client-id")
            patch(skins, "get_profile", lambda token: profile)
            patch(skins, "fetch_skin_png", fake_fetch)
            api, window = _play_api(temp)
            accounts.add_or_update(temp, TEST_ACCOUNT)

            api.get_skin()
            join_worker("maestro-skin")
            shown = window.pushed("skins.onProfile(")
            payload = _payload(shown[0]) if shown else {}
            check(
                "the profile arrives with skin, cape and model",
                payload.get("variant") == "slim" and str(payload.get("skin", "")).startswith("data:image/png;base64,")
                and str(payload.get("cape", "")).startswith("data:image/png") and payload.get("offline") is False,
                repr({k: (v[:30] if isinstance(v, str) else v) for k, v in payload.items()}),
            )
            heads = [e for e in api.get_accounts()["accounts"] if e["uuid"] == TEST_ACCOUNT.uuid]
            check("the account list now has a face to crop", heads and str(heads[0]["skin"]).startswith("data:image/png"), repr(heads))

            patch(skins, "get_profile", lambda token: (_ for _ in ()).throw(skins.SkinOffline("offline")))
            window.scripts.clear()
            api.get_skin()
            join_worker("maestro-skin")
            offline = _payload(window.pushed("skins.onProfile(")[0])
            check(
                "offline shows the cached copy with a note",
                offline.get("offline") is True and str(offline.get("skin", "")).startswith("data:image/png")
                and "offline" in str(offline.get("note")).lower(),
                repr(offline.get("note")),
            )

            # Picking: validated in Python before any preview.
            bad = Path(temp) / "bad.png"
            bad.write_bytes(_skin_png(100, 100))
            picker = _PickingWindow([str(bad)])
            api.bind(picker)  # type: ignore[arg-type]
            refused = api.pick_skin_file()
            check("a wrong-sized file is refused with the reason", refused.get("ok") is False and "64x64" in refused.get("error", ""), repr(refused))
            good = Path(temp) / "good.png"
            good.write_bytes(png)
            picker.picked = [str(good)]
            picked = api.pick_skin_file()
            check("a good file comes back as a preview", picked.get("ok") is True and picked.get("dataUrl", "").startswith("data:image/png"), repr(picked.get("name")))
            check("the bytes stay in Python for the upload", api._pending_skin == png)

            # Upload: 401 once, renewed through accounts.ensure_fresh, retried.
            renewed = Account(username="Tester", uuid=TEST_ACCOUNT.uuid, access_token="renewed-access", refresh_token="renewed-refresh")
            patch(auth, "refresh", lambda *_a: renewed)

            def fake_upload(token: str, data: bytes, variant: str = "classic") -> None:
                uploads.append((token, variant))
                if token == "fake-access-token":
                    raise skins.SkinAuthExpired("expired")
                return None

            patch(skins, "upload_skin", fake_upload)
            patch(skins, "get_profile", lambda token: profile)
            started = api.upload_skin("classic")
            join_worker("maestro-skin-upload")
            join_worker("maestro-skin")
            check("Upload starts", started.get("ok") is True, repr(started))
            check(
                "a 401 is renewed once and retried",
                uploads == [("fake-access-token", "classic"), ("renewed-access", "classic")],
                repr(uploads),
            )
            check("the renewed login is kept", api._account is not None and api._account.access_token == "renewed-access")
            check("the preview is refreshed after upload", bool(picker.pushed("skins.onUploaded(")) and bool(picker.pushed("skins.onProfile(")))
            check("the picked file is forgotten after upload", api._pending_skin is None)

            for error, words in (
                (skins.SkinRateLimited("429"), "too many skin changes"),
                (skins.SkinOffline("offline"), "offline"),
                (skins.InvalidSkin("Minecraft rejected that skin."), "rejected"),
            ):
                api._pending_skin = png
                patch(skins, "upload_skin", lambda *_a, _e=error, **_k: (_ for _ in ()).throw(_e))
                picker.scripts.clear()
                api.upload_skin("slim")
                join_worker("maestro-skin-upload")
                failed = picker.pushed("skins.onUploadFailed(")
                check(f"{type(error).__name__} gets a plain message", bool(failed) and words in failed[0].lower() and api._busy is False, repr(failed))
            check("an unknown model is refused", api.upload_skin("wide").get("ok") is False)
        finally:
            patch.undo()


def test_capes() -> None:
    """The capes of the account: shown after the skin, changed for that account only, one refresh after a 401."""
    print("\nCapes\n")
    from core import skins

    patch = _Patcher()
    capes = tuple(skins.Cape(id=name, url=f"https://textures.minecraft.net/texture/{name}", alias=name.title(), state=state)
                  for name, state in (("migrator", "ACTIVE"), ("vanilla", "INACTIVE"), ("broken", "INACTIVE")))
    calls: list[tuple] = []
    state = {"profile": skins.Profile(name="Tester", uuid=TEST_ACCOUNT.uuid, skins=(), capes=capes, active_skin_url=None, active_variant=None,
                                      active_cape_url=capes[0].url), "answer": None}

    def fake_cape(cape: Any, _cache: Any) -> bytes:
        if cape.id == "broken":
            raise skins.SkinError("gone")
        return _skin_png(64, 32)

    def fake_set(token: str, uuid: str, cape_id: Any) -> None:
        calls.append((token, uuid, cape_id))
        if state["answer"] is not None:
            raise state["answer"]
        if token == "fake-access-token":
            raise skins.SkinAuthExpired("expired")

    with tempfile.TemporaryDirectory(prefix="maestro-test-capes-") as temp, \
            tempfile.TemporaryDirectory(prefix="maestro-test-capecache-") as cache:
        try:
            patch(web, "skins_cache_dir", lambda: Path(cache))
            patch(web, "_client_id", lambda: "test-client-id")
            patch(skins, "get_profile", lambda token: state["profile"])
            patch(skins, "fetch_skin_png", lambda url, folder, uuid: _skin_png(64, 32))
            patch(skins, "fetch_cape_png", fake_cape)
            patch(skins, "set_cape", fake_set)
            patch(auth, "refresh", lambda *_a: Account(username="Tester", uuid=TEST_ACCOUNT.uuid, access_token="renewed-access", refresh_token="r"))
            api, window = _play_api(temp)
            accounts.add_or_update(temp, TEST_ACCOUNT)

            def change(cape_id: Any, uuid: str = TEST_ACCOUNT.uuid) -> dict:
                window.scripts.clear()
                calls.clear()
                started = api.set_cape(uuid, cape_id)
                join_worker("maestro-cape")
                join_worker("maestro-skin")
                return started

            api.get_skin()
            join_worker("maestro-skin")
            shown = _payload(window.pushed("skins.onCapes(")[0])
            check("every cape of the account is listed, also one without a picture",
                  [(c["id"], c["alias"], c["active"], bool(c["image"])) for c in shown["capes"]]
                  == [("migrator", "Migrator", True, True), ("vanilla", "Vanilla", False, True), ("broken", "Broken", False, False)], repr(shown)[:300])
            check("for the account they belong to", shown["uuid"] == TEST_ACCOUNT.uuid)

            check("a cape can be worn", change("vanilla").get("ok") is True)
            check("a 401 is renewed once and retried", calls == [("fake-access-token", TEST_ACCOUNT.uuid, "vanilla"), ("renewed-access", TEST_ACCOUNT.uuid, "vanilla")], repr(calls))
            check("the page hears it and the profile is loaded again", _payload(window.pushed("skins.onCape(")[0]) == {"uuid": TEST_ACCOUNT.uuid, "ok": True, "cape": "vanilla"}
                  and bool(window.pushed("skins.onCapes(")))
            check("no login ever reaches the page", not any("access" in script and "token" in script or "renewed-access" in script for script in window.scripts))
            change("")
            check("an empty id takes it off", calls == [("renewed-access", TEST_ACCOUNT.uuid, None)], repr(calls))
            check("another account than the one shown is never changed", change("vanilla", "f" * 32).get("ok") is False and not calls and api._busy is False)
            check("nonsense is refused", change(None).get("ok") is False and not calls)
            api._busy = True
            check("one job at a time", change("vanilla").get("ok") is False and not calls)
            api._busy = False

            for error, words in ((skins.SkinRateLimited("429"), "too many changes"), (skins.SkinOffline("offline"), "offline"),
                                 (skins.CapeError("That cape can't be used."), "can't be used"), (RuntimeError("secret"), "try again")):
                state["answer"] = error
                change("vanilla")
                answer = _payload(window.pushed("skins.onCape(")[0])
                check(f"{type(error).__name__} gets a plain message", answer["ok"] is False and words in answer["error"].lower()
                      and "secret" not in answer["error"] and api._busy is False, repr(answer))

            old = Path(cache) / "capes" / f"{TEST_ACCOUNT.uuid.replace('-', '')}.png"
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_bytes(_skin_png(64, 32))
            state["profile"] = skins.Profile(name="Tester", uuid=TEST_ACCOUNT.uuid, skins=(), capes=(), active_skin_url=None, active_variant=None, active_cape_url=None)
            window.scripts.clear()
            api.get_skin()
            join_worker("maestro-skin")
            check("without capes the list is empty", _payload(window.pushed("skins.onCapes(")[0])["capes"] == [])
            check("a cape that is off does not come back offline", not old.exists(), repr([p.name for p in old.parent.iterdir()]))
            window.scripts.clear()
            api._send_capes(TEST_ACCOUNT.uuid, api._folder_generation, api._skin_turn - 1, capes[:1])
            api._send_capes("f" * 32, api._folder_generation, api._skin_turn, capes[:1])
            check("an old answer, or one for another account, is dropped", not window.pushed("skins.onCapes("))

            state["profile"] = replace(state["profile"], capes=capes, active_cape_url=capes[0].url)
            window.scripts.clear()
            api._worn = None
            api._skin_worker(TEST_ACCOUNT.uuid, "Tester", api._folder_generation, api._skin_turn - 1)
            check("an old look at the skin changes nothing on the page", not window.pushed("skins.on") and api._worn is None)

            state["profile"] = replace(state["profile"], name="Stranger", uuid="f" * 32)
            window.scripts.clear()
            api.get_skin()
            join_worker("maestro-skin")
            answer = _payload(window.pushed("skins.onProfile(")[0])
            check("another player's profile is never shown as this account's",
                  "different Minecraft account" in answer["note"] and answer["username"] != "Stranger"
                  and _payload(window.pushed("skins.onCapes(")[0])["capes"] == [], repr(answer)[:200])
        finally:
            patch.undo()


class _FakeMinecraft:
    """The skin service: remembers what each account wears and serves its own copy of a picture."""

    def __init__(self) -> None:
        self.worn: dict[str, tuple[bytes, str]] = {}  # by access token
        self.uploads: list[tuple[str, str]] = []
        self.before_upload: Callable[[str], None] = lambda _token: None

    @staticmethod
    def served(png: bytes) -> bytes:
        import struct
        import zlib

        note = b"tEXtserved"
        return png[:33] + struct.pack(">I", 6) + note + struct.pack(">I", zlib.crc32(note)) + png[33:]

    def get_profile(self, token: str) -> Any:
        from core import skins

        png, variant = self.worn.get(token, (b"", ""))
        url = f"https://textures.minecraft.net/texture/{hash(png):x}" if png else None
        return skins.Profile(name="Tester", uuid="1" * 32 if token == "other-access" else TEST_ACCOUNT.uuid, skins=(), capes=(), active_skin_url=url,
                             active_variant=variant.upper() or None, active_cape_url=None)

    def fetch(self, url: str, cache: Any, uuid: str, **_options: Any) -> bytes:
        png = next(png for png, _variant in self.worn.values() if url.endswith(f"{hash(png):x}"))
        Path(cache).mkdir(parents=True, exist_ok=True)
        (Path(cache) / f"{uuid}.png").write_bytes(self.served(png))
        return self.served(png)

    def upload(self, token: str, png: bytes, variant: str = "classic") -> Any:
        self.before_upload(token)
        self.uploads.append((token, variant))
        self.worn[token] = (png, variant)
        return self.get_profile(token)


def test_saved_skins() -> None:
    """The wardrobe: add, preview data, rename, model, delete, save the current skin, and one click to change."""
    print("\nSaved skins\n")
    from core import disk, skinlibrary, skins

    patch = _Patcher()
    game = _FakeMinecraft()
    other = Account(username="Other", uuid="1" * 32, access_token="other-access", refresh_token="other-refresh")

    def picture(colour: int, slim: bool = False) -> bytes:
        import io as _io

        from PIL import Image as _Image

        image = _Image.new("RGBA", (64, 64), (colour, 80, 40, 255))
        if slim:
            image.paste((0, 0, 0, 0), (54, 20, 56, 32))
        buffer = _io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def done() -> None:
        join_worker("maestro-skin-upload")
        join_worker("maestro-skin")

    def shown() -> dict[str, dict]:
        return {skin["name"]: skin for skin in api.saved_skins()["skins"]}

    def binned(path: Path, **_options: Any) -> bool:
        gone.append(path)
        path.unlink()
        return True

    gone: list[Path] = []
    red, blue, green = picture(200), picture(10, slim=True), picture(90)
    with tempfile.TemporaryDirectory(prefix="maestro-test-wardrobe-") as temp:
        data, folder = Path(temp) / "data", Path(temp) / "game"
        folder.mkdir()
        try:
            check("the library is beside the skin cache, for every account and game folder",
                  web.skins_library_dir() == web.data_dir() / "skins_library" and web.skins_library_dir().parent == web.skins_cache_dir().parent)
            patch(web, "skins_library_dir", lambda: data / "skins_library")
            patch(web, "skins_cache_dir", lambda: data / "skins")
            patch(web, "_client_id", lambda: "test-client-id")
            patch(disk, "recycle", binned)
            patch(skins, "get_profile", game.get_profile)
            patch(skins, "fetch_skin_png", game.fetch)
            patch(skins, "upload_skin", game.upload)
            api, window = _play_api(str(folder))
            accounts.add_or_update(str(folder), TEST_ACCOUNT)
            check("an empty wardrobe", api.saved_skins() == {"ok": True, "skins": [], "canSave": False}, repr(api.saved_skins()))

            # Adding from the file picker and from a drop.
            file = Path(temp) / "blue_knight.png"
            file.write_bytes(blue)
            picker = _PickingWindow([str(file)])
            api.bind(picker)  # type: ignore[arg-type]
            added = api.add_saved_skin()
            first = added.get("skins", [{}])[0]
            check("a picked file is saved under its name", added.get("ok") is True and first.get("name") == "blue knight", repr(added)[:200])
            check("its thin arms are noticed", first.get("variant") == "slim")
            check("the page gets the picture as data", first.get("image") == web._png_data_url(blue))
            check("and never a path or a checksum", set(first) == {"id", "name", "variant", "image", "active"}, repr(set(first)))
            check("the answer says which one", added.get("id") == first.get("id"))
            picker.picked = []
            check("closing the picker adds nothing", api.add_saved_skin().get("cancelled") is True and len(shown()) == 1)
            dropped = api.add_saved_skin_data("<b>Red.png", web._png_data_url(red))
            check("a dropped file is saved too", dropped.get("ok") is True and set(shown()) == {"blue knight", "<b>Red"}, repr(set(shown())))
            check("the same picture twice is one skin", api.add_saved_skin_data("again.png", web._png_data_url(red)).get("id") == dropped["id"] and len(shown()) == 2)
            for label, name, content in (
                ("a path", "x.png", str(file)), ("no text", "x.png", None), ("a number as name", 5, "data:image/png;base64,"),
                ("not base64", "x.png", "data:image/png;base64,***"), ("another picture", "x.png", web._png_data_url(b"GIF89a" + b"0" * 99)),
                ("the wrong size", "x.png", web._png_data_url(_skin_png(100, 100))), ("too much", "x.png", "data:image/png;base64," + "A" * 9_000_000),
                ("a cut off picture", "x.png", web._png_data_url(green[:len(green) - 60])),
            ):
                answer = api.add_saved_skin_data(name, content)  # type: ignore[arg-type]
                check(f"{label} is refused with a reason", answer.get("ok") is False and len(answer.get("error", "")) > 10, repr(answer))
            check("nothing refused was saved", len(shown()) == 2)

            # Changing what is saved.
            red_id = dropped["id"]
            check("rename", api.rename_saved_skin(red_id, " Red  knight ").get("ok") is True and "Red knight" in shown())
            check("an empty name is refused", api.rename_saved_skin(red_id, "  ").get("ok") is False and "Red knight" in shown())
            check("model", api.set_saved_skin_variant(red_id, "slim").get("ok") is True and shown()["Red knight"]["variant"] == "slim")
            check("an unknown model is refused", api.set_saved_skin_variant(red_id, "wide").get("ok") is False)
            api.set_saved_skin_variant(red_id, "classic")
            for call in (lambda: api.rename_saved_skin("../x", "x"), lambda: api.set_saved_skin_variant(None, "slim"),  # type: ignore[arg-type]
                         lambda: api.delete_saved_skin("0" * 32), lambda: api.use_saved_skin("../../x")):
                answer = call()
                check("an id that is not in the library is refused", answer.get("ok") is False and api._busy is False, repr(answer))

            # One click.
            picker.scripts.clear()
            started = api.use_saved_skin(red_id)
            done()
            check("Use uploads the saved skin with its model", started.get("ok") is True and game.uploads == [("fake-access-token", "classic")], repr(game.uploads))
            check("it is the active one, although Minecraft serves another copy", [name for name, skin in shown().items() if skin["active"]] == ["Red knight"])
            check("the used one comes first", list(shown())[0] == "Red knight")
            check("the panel and the head are refreshed", bool(picker.pushed("skins.onUploaded(")) and bool(picker.pushed("skins.onProfile("))
                  and bool(picker.pushed("account.onAccounts(")))
            check("onUploaded says whose skin it was", _payload(picker.pushed("skins.onUploaded(")[0])["uuid"] == TEST_ACCOUNT.uuid)
            check("the current skin needs no saving", api.saved_skins()["canSave"] is False)
            check("saving it anyway makes no second one", api.save_current_skin().get("ok") is True and len(shown()) == 2)
            api.set_saved_skin_variant(red_id, "slim")
            check("with another model it is no longer what is worn", not any(skin["active"] for skin in shown().values()))
            api.set_saved_skin_variant(red_id, "classic")

            # One at a time.
            entered, leave = threading.Event(), threading.Event()
            game.before_upload = lambda _token: (entered.set(), leave.wait(10))
            count = len(game.uploads)
            api.use_saved_skin(first["id"])
            entered.wait(10)
            again = [api.use_saved_skin(red_id), api.use_saved_skin(first["id"]), api.upload_skin("classic")]
            leave.set()
            done()
            game.before_upload = lambda _token: None
            check("a second click during an upload is refused", all(answer.get("ok") is False for answer in again) and len(game.uploads) == count + 1, repr(again))
            check("and the first one goes through", shown()["blue knight"]["active"] is True)

            # A login that expired is renewed once.
            renewed = Account(username="Tester", uuid=TEST_ACCOUNT.uuid, access_token="renewed-access", refresh_token="renewed-refresh")
            patch(auth, "refresh", lambda *_a: renewed)

            def expired(token: str) -> None:
                if token == "fake-access-token":
                    raise skins.SkinAuthExpired("expired")

            game.before_upload = expired
            game.uploads.clear()
            api.use_saved_skin(red_id)
            done()
            check("a 401 is renewed once and tried again", game.uploads == [("renewed-access", "classic")] and shown()["Red knight"]["active"] is True, repr(game.uploads))

            # Errors leave the library and the controls as they were.
            for error, words in ((skins.SkinRateLimited("429"), "too many skin changes"), (skins.SkinOffline("offline"), "offline"),
                                 (skins.InvalidSkin("Minecraft rejected that skin."), "rejected"), (RuntimeError("boom"), "boom")):
                def fail(_token: str, _error: Exception = error) -> None:
                    raise _error

                game.before_upload = fail
                picker.scripts.clear()
                api.use_saved_skin(first["id"])
                done()
                failed = picker.pushed("skins.onUploadFailed(")
                check(f"{type(error).__name__} is explained", bool(failed) and words in failed[0].lower() and "upload again" not in failed[0].lower(), repr(failed))
                check("nothing stays locked and nothing is lost", api._busy is False and len(shown()) == 2 and shown()["Red knight"]["active"] is True)
            game.before_upload = lambda _token: None

            # The account changes while the skin is on its way.
            def switched(_token: str) -> None:
                with api._folder_lock:
                    api._set_account(other)
                raise skins.SkinAuthExpired("expired")

            game.before_upload = switched
            game.uploads.clear()
            picker.scripts.clear()
            api.use_saved_skin(first["id"])
            done()
            check("another account never gets the skin", game.uploads == [] and "other-access" not in game.worn, repr(game.uploads))
            check("and its login is left alone", api._account is other and api._busy is False)
            check("that is explained", "account changed" in "".join(picker.pushed("skins.onUploadFailed(")).lower())
            game.before_upload = lambda _token: None
            check("the library is the same for the other account", len(shown()) == 2 and not any(skin["active"] for skin in shown().values()))

            # The current skin of an account.
            game.worn["other-access"] = (green, "classic")
            api.get_skin()
            join_worker("maestro-skin")
            check("a skin that is not saved can be", api.saved_skins()["canSave"] is True)
            kept = api.save_current_skin()
            check("Save current skin", kept.get("ok") is True and shown()["Other"]["active"] is True and kept["canSave"] is False, repr(set(shown())))
            del game.worn["other-access"]
            api.get_skin()
            join_worker("maestro-skin")
            check("Minecraft's default skin is nothing to save", api.saved_skins()["canSave"] is False and not shown()["Other"]["active"]
                  and api.save_current_skin().get("ok") is False)

            # Uploading a new file keeps it.
            api._account = TEST_ACCOUNT
            new = Path(temp) / "New_Look.PNG"
            new.write_bytes(picture(33))
            picker.picked = [str(new)]
            api.pick_skin_file()
            api.upload_skin("slim")
            done()
            check("an uploaded file is saved by itself", shown().get("New Look", {}).get("variant") == "slim" and shown()["New Look"]["active"] is True, repr(set(shown())))
            api.pick_skin_file()
            api.upload_skin("classic")
            done()
            check("uploading it again changes its model, not the count", len(shown()) == 4 and shown()["New Look"]["variant"] == "classic" and shown()["New Look"]["active"] is True)
            new.write_bytes(picture(34))
            api.pick_skin_file()
            with_error = _Patcher()
            with_error(skinlibrary, "add_skin", lambda *_a, **_k: (_ for _ in ()).throw(skinlibrary.SkinLibraryError("The drive is full.")))
            picker.scripts.clear()
            api.upload_skin("classic")
            done()
            with_error.undo()
            check("a full drive does not turn the upload into a failure", bool(picker.pushed("skins.onUploaded(")) and not picker.pushed("skins.onUploadFailed(")
                  and "drive is full" in "".join(picker.pushed("job.onNotice(")).lower())

            # Delete.
            window.answer = picker.answer = False
            check("delete asks first", api.delete_saved_skin(red_id).get("cancelled") is True and "Red knight" in shown() and not gone)
            window.answer = picker.answer = True
            removed = api.delete_saved_skin(red_id)
            check("delete goes to the Recycle Bin", removed.get("ok") is True and [path.stem for path in gone] == [red_id] and "Red knight" not in shown())

            # Signed out and damaged.
            api._account = None
            check("signed out: Use says so", "sign in" in api.use_saved_skin(first["id"]).get("error", "").lower() and api._busy is False)
            check("the wardrobe is still there", len(shown()) == 3)
            (data / "skins_library" / "library.json").write_bytes(b"{broken")
            check("a damaged list still shows the skins", len(api.saved_skins()["skins"]) == 3)
            patch(skinlibrary, "list_skins", lambda *_a: (_ for _ in ()).throw(RuntimeError("surprise")))
            check("a surprise is an answer, not a crash", api.saved_skins().get("ok") is False)
        finally:
            patch.undo()


def test_join_and_packs() -> None:
    """play() with join=(host, port) and with a "pack:<folder>" variant;
    packs are listed in the version selector."""
    print("\nJoin and modpacks\n")
    from core import mrpack

    patch = _Patcher()
    launches: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="maestro-test-packs-") as temp:
        root = Path(temp).resolve()
        pack_dir = root / "maestro-instances" / "pack-cozy"
        pack_dir.mkdir(parents=True)
        (pack_dir / "options.txt").write_text("pack's own options", encoding="utf-8")
        pack = mrpack.PackInstance(
            name="Cozy Pack", slug="cozy", directory=pack_dir, minecraft_version="1.20.1",
            loader_version="0.15.11", version_id_to_launch="fabric-loader-0.15.11-1.20.1", loader="fabric",
        )
        checked: list[tuple] = []

        def record_preflight(game: Any, version_id: str, variant: str, memory_mb: int, instance: Any, **_k: Any) -> Any:
            checked.append((version_id, variant, Path(instance)))
            return _preflight_all_ok()

        def forbid_link(*_a: Any, **_k: Any) -> list[str]:
            raise AssertionError("a pack's folder must not be linked to the shared one")

        try:
            patch(mrpack, "list_packs", lambda _directory: [pack])
            patch(installer, "is_installed", lambda _version_id, _directory: True)
            patch(preflight, "run_preflight", record_preflight)
            patch(web.Api, "_confirm_world_state", lambda _self, *_a: True)
            patch(web.Api, "_ensure_profile", lambda _self, version, *_a: version)
            patch(launch, "launch", _menu_launch(launches))
            api, window = _play_api(temp)

            # -- join --
            patch(installer, "link_shared_data", _make_instance_only)
            api.play("1.21.1", "vanilla", 2048, {"host": "play.example.net", "port": 25570})
            join_worker("maestro-play")
            join_worker("maestro-play-watch")
            check("join=(host, port) reaches core.launch", launches and launches[0].get("join") == ("play.example.net", 25570), repr(launches))
            check("the pre-flight ran for the join too", len(checked) == 1, repr(checked))
            check(
                "an invalid port is refused before anything starts",
                api.play("1.21.1", "vanilla", 2048, {"host": "x", "port": 70000}).get("ok") is False,
            )
            check("a missing host is refused", api.play("1.21.1", "vanilla", 2048, {"host": " ", "port": 25565}).get("ok") is False)

            # -- pack --
            patch(installer, "link_shared_data", forbid_link)
            launches.clear()
            checked.clear()
            result = api.play("", "pack:pack-cozy", 4096)
            join_worker("maestro-play")
            seen_running = api._running_instance
            join_worker("maestro-play-watch")
            check("a pack variant starts", result.get("ok") is True, repr(result))
            check(
                "it launches the pack's profile in the pack's own folder",
                launches and launches[0]["version_id"] == "fabric-loader-0.15.11-1.20.1"
                and Path(launches[0]["game_directory"]) == pack_dir,
                repr(launches),
            )
            check("the pack's own files are untouched", (pack_dir / "options.txt").read_text(encoding="utf-8") == "pack's own options")
            check("the pre-flight ran for the pack, as Fabric", checked == [("fabric-loader-0.15.11-1.20.1", "fabric", pack_dir)], repr(checked))
            check("the running instance was the pack folder", seen_running == pack_dir or api._running_instance is None, repr(seen_running))
            api.play("", "pack:pack-gone", 2048)
            join_worker("maestro-play")
            errors = window.pushed("job.onError(")
            check("an unknown pack is refused with a reason", bool(errors) and "not installed" in errors[-1], repr(errors))

            # -- the version list --
            patch(web, "_ordered_versions", lambda _directory, *_: ([{"version": "1.21.1", "fabricInstalled": True,
                                                                  "optimizedInstalled": False, "vanillaInstalled": True}], None))
            patch(installer, "mixed_version_mods", lambda _directory: {})
            patch(web.Api, "_run_migration", lambda _self, *_a, **_k: None)
            window.scripts.clear()
            api.list_versions()
            join_worker("maestro-versions")
            loaded = window.pushed("versions.onLoaded(")
            packs = _payload(loaded[0]).get("packs") if loaded else None
            check(
                "installed packs are in the version list",
                packs == [{"variant": "pack:pack-cozy", "label": "Cozy Pack · 1.20.1", "name": "Cozy Pack",
                           "version": "1.20.1", "loader": "fabric", "icon": None}],
                repr(packs),
            )
        finally:
            patch.undo()


def test_page_contract() -> None:
    """window.Maestro for extra.js, and the new screens are in the page."""
    print("\nPage contract\n")
    # Together they are what app.js was before the panels got files of their own.
    parts = ("app.js", "troubleshoot.js", "skins.js", "about.js", "content.js")
    script = "".join((WEB / name).read_text(encoding="utf-8") for name in parts)
    html = (WEB / "index.html").read_text(encoding="utf-8")
    for name in ("play", "refreshVersions", "selection", "memoryMb", "showError", "showNotice", "showResult", "isBusy"):
        check(f"window.Maestro.{name} is defined", re.search(rf"window\.Maestro = \{{[\s\S]*?\b{name}: function", script) is not None)
    check("Maestro.play goes through the Play path", "return startPlay(version, variant, opts.join || null, false);" in script)
    order = [html.index(f'src="{name}"') for name in (*parts, "extra.js")]
    check("app.js loads first, then the panels, then extra.js", order == sorted(order))
    given, asked = (set(re.findall(pattern, script)) for pattern in (r"shell\.(\w+) = |shell, \"(\w+)\"", r"\bshell\.(\w+)"))
    own = script[script.index("window.MaestroShell = {"):script.index("window.Maestro = {")]
    names = {name for pair in given for name in pair if name} | set(re.findall(r"^    (?:get )?(\w+)[:(]", own, re.M))
    check("everything the panels share is there", not asked - names, f"missing: {sorted(asked - names)}")
    for element in ("preflight", "crash", "support", "skins-panel", "account-list", "account-add",
                    "repair-game", "settings-copy-logs", "about-copy-logs", "job-cancel", "skin-front", "skin-back"):
        check(f"#{element} is in the page", f'id="{element}"' in html)
    check("the skin canvases are pixelated", "image-rendering: pixelated" in (WEB / "styles.css").read_text(encoding="utf-8"))
    check("no third-party head service", "mc-heads" not in script and "crafatar" not in script)
    check("Sign out is gone in favour of Remove", "account-sign-out" not in html)
    called = set(re.findall(r"\bbridge\.(\w+)", script)) - {"mods_list"}
    for method in ("repair_game", "cancel_repair", "copy_logs", "open_support_folder", "open_crash_report",
                   "get_accounts", "switch_account", "remove_account", "get_skin", "pick_skin_file", "upload_skin"):
        check(f"the page calls Api.{method}", method in called)
    scripts = {path.name: path.read_text(encoding="utf-8") for path in WEB.glob("*.js")}
    for text in scripts.values():
        called |= set(re.findall(r"\b(?:bridge|api\(\))\.(\w+)\(", text))
    missing = sorted(name for name in called if not callable(getattr(web.Api, name, None)))
    check("every Python call in the page exists", not missing, f"missing: {missing}")
    direct = [name for name, text in scripts.items() if re.search(r"pywebview\.api\.", text)]
    check("every Python call goes through the guard in app.js", not direct, f"direct calls in: {direct}")
    # pywebview writes a JavaScript function with the same parameter names, and uses these inside it.
    hidden = [f"{name}({parameter})" for name, method in inspect.getmembers(web.Api, callable) if name != "bind" and not name.startswith("_")
              for parameter in inspect.signature(method).parameters if parameter in ("window", "JSON", "Promise", "arguments", "eval")]
    check("no method hides the browser's own names from pywebview", not hidden, repr(hidden))


def main() -> int:
    print("MaestroLauncher GUI test (gui_web, headless)\n")

    try:
        test_version_is_single_sourced()
        test_disclaimer()
        test_failed_jobs_unlock()
        test_progress_throttle()
        test_offline_version_list()
        test_links_are_fixed()
        test_push_is_safe()
        test_dwell_matches()
        test_webview_storage_persists()
        test_dialogs_are_owned()
        test_world_warning_cancel()
        test_folder_change()
        test_vanilla_variant()
        test_game_crash()
        test_variant_instances()
        test_unreadable_backgrounds()
        test_small_mishaps()
        test_robustness()
        test_preflight()
        test_repair()
        test_copy_logs()
        test_accounts()
        test_skins()
        test_capes()
        test_saved_skins()
        test_join_and_packs()
        test_page_contract()
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAILED: the test itself blew up: {type(exc).__name__}: {exc}")
        raise

    print(f"\n  {_passed} passed, {_failed} failed")
    if _failed:
        print("\nFAILED")
        return 1
    print("\nGUI test PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
