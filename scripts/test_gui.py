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
import os
import re
import sys
import tempfile
import threading
import time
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

# The cases below fake installed versions without their client jars, which
# the real check would (rightly) send off to be repaired. Only
# test_robustness exercises the repair, with the real check put back.
_REAL_VERSION_FILES_COMPLETE = installer.version_files_complete
installer.version_files_complete = lambda _version_id, _directory: True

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


def test_dialogs_are_owned() -> None:
    """Every confirmation goes through gui_web/dialogs.py, whose box is owned
    by the launcher window. pywebview's own create_confirmation_dialog has no
    owner and can open behind the launcher -- and a merge once silently put
    the direct calls back, so this guards against that happening again."""
    print("\nOwned confirmation dialogs\n")
    source = Path(web.__file__).read_text(encoding="utf-8")
    check(
        "app.py never calls pywebview's ownerless dialog directly",
        "create_confirmation_dialog" not in source,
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
        patch(installer, "install_fabric_loader", forbidden("install_fabric_loader"))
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
            check("[startup] the user is offered the crash report", window.dialogs == ["Minecraft crashed"], repr(window.dialogs))
            check(
                "[startup] and it is opened when they say yes",
                len(opened) == 1 and opened[0].parent == instance("26.3") / "crash-reports",
                repr(opened),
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
            check("[bare] no dialog for an older crash report", not window.dialogs and not opened, repr(window.dialogs))

            window.answer = False
            errors = play("26.3-late", "late")
            check(
                "[late] a crash after the menu is still reported",
                len(errors) == 1 and "crashed: Unexpected error: java.io.UncheckedIOException" in errors[0],
                repr(errors),
            )
            check("[late] it reached the menu first", bool(window.pushed("job.onPlayStarted(")))
            check("[late] declining the dialog opens nothing", not opened, repr(opened))

            errors = play("26.3-quit", "quit")
            check("[quit] a normal quit is not an error", not errors and not window.dialogs, repr(errors))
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

            def fake_install(project: str, version: str, directory: Any, **_kw: Any) -> Path:
                installs.append(Path(directory))
                target = Path(directory) / "mods" / f"{project}.jar"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"x")
                return target

            patch(mods, "install_project", fake_install)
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
            patch(web, "_ordered_versions", lambda _d: ([], None))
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

    script = (WEB / "app.js").read_text(encoding="utf-8")
    for call in (
        "open_instance_folder(currentSelection.version, currentSelection.variant)",
        "install_content(project, currentContentType, currentSelection.version, currentSelection.variant)",
        "import_content_files(result.paths, currentSelection.version, currentSelection.variant)",
        "import_content_files(paths, currentSelection.version, currentSelection.variant)",
    ):
        check(f"the page passes the variant: {call.split('(')[0]}", call in script)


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
            patch(mods, "search_projects", raiser(RuntimeError("boom")))
            run_case(
                "a search (RuntimeError)", "maestro-content-search",
                lambda api: api.search_content("sodium", "mod", "1.21.1"), temp, TEST_ACCOUNT,
            )
            patch(mods, "install_project", raiser(RuntimeError("boom")))
            run_case(
                "a mod install (RuntimeError)", "maestro-content-install",
                lambda api: api.install_content("sodium", "mod", "1.21.1"), temp, TEST_ACCOUNT,
            )
            patch(auth, "login_or_refresh", raiser(RuntimeError("boom")))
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
            patch(auth, "save_account", lambda *_args: None)
            patch(auth, "refresh", lambda *_args: renewed)
            api, window = fresh_api(temp)
            api._account_obtained = time.monotonic() - web.ACCESS_TOKEN_MAX_AGE_S - 60
            api.play("1.21.1", "fabric", 2048)
            join_worker("maestro-play")
            check("a day-old token is renewed before launching", launched == ["renewed-token"], repr(launched))
            check("the renewed login is kept", api._account is renewed)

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
            errors = window.pushed("job.onError(")
            check("and says to click Sign in", bool(errors) and "Sign in" in errors[-1], repr(errors))
            check("and releases the busy flag", api._busy is False)

            # -- offline start --
            saved = Account(username="Tester", uuid=TEST_ACCOUNT.uuid, access_token="",
                            refresh_token="saved-refresh")
            patch(auth, "load_account", lambda _directory: saved)
            patch(auth, "refresh", raiser(network_error()))
            api, window = fresh_api(temp, None)
            api.restore_account()
            join_worker("maestro-restore")
            check("offline, the saved login is kept", api._account is saved)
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
        test_dialogs_are_owned()
        test_world_warning_cancel()
        test_folder_change()
        test_vanilla_variant()
        test_game_crash()
        test_variant_instances()
        test_robustness()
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
