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

import inspect
import re
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gui_web.app as web  # noqa: E402

# Keep this run out of the real launcher.log.
web.LOG.disabled = True

# ...and out of the real settings.json: set_game_folder() saves the folder
# there, and every case below points the Api at a throwaway one.
_SETTINGS_DIR = tempfile.TemporaryDirectory(prefix="maestro-test-gui-settings-")
web.settings_path = lambda: Path(_SETTINGS_DIR.name) / "settings.json"

import core  # noqa: E402
from core import auth, installer, launch, mods, worlds  # noqa: E402
from core.auth import Account  # noqa: E402
from core.installer import InstallError, Progress  # noqa: E402
from core.mods import ModError  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "gui_web" / "web"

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

    real_search = mods.search_projects
    real_install = mods.install_project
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

            mods.search_projects = raiser(ModError("modrinth returned 503"))
            mods.install_project = raiser(ModError("no version for 1.21.1"))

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
            mods.search_projects = real_search
            mods.install_project = real_install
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
        web.create_window = lambda: None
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
            accepted = api._confirm_world_state("1.21.4", directory)
            again = api._confirm_world_state("1.21.4", directory)
            check("OK lets the launch go ahead", accepted is True and again is True)
            check(
                "and only then is the warning not repeated",
                len(window.dialogs) == 3,
                repr(window.dialogs),
            )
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

            def slow(directory: Path) -> tuple[list[dict], None]:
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

            auth.load_account = lambda _directory: TEST_ACCOUNT
            auth.refresh = slow_refresh
            auth.save_account = lambda _account, directory: Path(directory)
            web._client_id = lambda: "test-client-id"
            window = FakeWindow()
            api = web.Api()
            api.bind(window)  # type: ignore[arg-type]
            api.set_game_folder(str(old))
            api.restore_account()
            started.wait(10)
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


def main() -> int:
    print("MaestroLauncher GUI test (gui_web, headless)\n")

    try:
        test_version_is_single_sourced()
        test_disclaimer()
        test_failed_jobs_unlock()
        test_progress_throttle()
        test_offline_version_list()
        test_push_is_safe()
        test_dwell_matches()
        test_webview_storage_persists()
        test_world_warning_cancel()
        test_folder_change()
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
