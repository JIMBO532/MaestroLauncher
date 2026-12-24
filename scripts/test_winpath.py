"""core/winpath.py acceptance test.

Java on Windows reads its command line in the ANSI code page, so a folder like
"Ανδρέας Тест" reaches it as "??????? ????". This builds such a folder, proves
Mojang's own Java fails on the raw path and works through java_safe_path's ASCII
junction, covers the no-op, reuse, repair and error cases, and checks that
core.launch builds a command Java can read -- and an unchanged one when every
path is already readable.

    python scripts/test_winpath.py
    python scripts/test_winpath.py --real [version]            # real launch, fixed
    python scripts/test_winpath.py --real --unfixed [version]  # same, fix bypassed

--real signs in with the saved login in %APPDATA%/.minecraft and launches an
installed vanilla version from a non-ASCII game folder whose versions,
libraries, assets and runtime are junctions to %APPDATA%/.minecraft, with this
process's TEMP and TMP also pointing at a non-ASCII folder, as they would for a
Greek user name. (A plain junction *as* the game folder would not reproduce the
bug: build_command resolves the folder, which follows the junction back to an
ASCII path.) Junctions it makes under %ProgramData% are removed afterwards.

Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import minecraft_launcher_lib as mll  # noqa: E402

from core import launch as launch_module  # noqa: E402
from core import winpath  # noqa: E402
from core.winpath import (  # noqa: E402
    JavaPathError,
    is_java_encodable,
    java_safe_path,
    java_temp_directory,
)

GREEK = "Ανδρέας Тест"
GREEK_TEMP = "Τεμπ Темп"
REAL_MC = Path(os.environ.get("APPDATA", "")) / ".minecraft"
# Any of Mojang's runtimes from Java 21 on; which one is there depends on the
# versions installed.
JAVA = next(
    (java for name in ("java-runtime-epsilon", "java-runtime-delta")
     if (java := REAL_MC / "runtime" / name / "windows-x64" / name / "bin" / "java.exe").is_file()),
    REAL_MC / "runtime",
)
LINKED = ("versions", "libraries", "assets", "runtime")
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
TEMP_FLAGS = ("-Djava.io.tmpdir=", "-Djna.tmpdir=", "-Dorg.lwjgl.system.SharedLibraryExtractPath=")

DUMMY_USERNAME = "MaestroTester"
DUMMY_UUID = "00000000-0000-0000-0000-000000000000"
DUMMY_TOKEN = "dummy-access-token-not-a-real-credential"

# Creates a folder and reads a file through the path it is given.
PROBE = """
import java.nio.file.*;
public class Probe {
    public static void main(String[] args) throws Exception {
        Path dir = Paths.get(args[0]);
        Files.createDirectories(dir.resolve("made-by-java"));
        String text = Files.readString(dir.resolve("hello.txt"));
        if (!text.equals("hello")) throw new IllegalStateException(text);
        System.out.println("PROBE-OK");
    }
}
"""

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


class Patch:
    """Swap attributes for the length of a with-block."""

    def __init__(self, *changes: tuple[Any, str, Any]) -> None:
        self.changes = changes
        self.saved: list[tuple[Any, str, Any]] = []

    def __enter__(self) -> "Patch":
        for owner, name, value in self.changes:
            self.saved.append((owner, name, getattr(owner, name)))
            setattr(owner, name, value)
        return self

    def __exit__(self, *_exc: Any) -> None:
        for owner, name, value in reversed(self.saved):
            setattr(owner, name, value)


def roots_in(*folders: Path) -> Callable[[], list[Path]]:
    return lambda: list(folders)


def raises(func: Callable[[], Any], kind: type[BaseException]) -> BaseException | None:
    try:
        func()
    except kind as exc:
        return exc
    return None


def make_junction(link: Path, target: Path) -> None:
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=True,
        capture_output=True,
    )


def is_junction(path: Path) -> bool:
    return os.path.lexists(path) and (path.is_junction() or path.is_symlink())


def junction_target(path: Path) -> str:
    return os.path.normcase(winpath._strip_prefix(os.readlink(path)))


def remove_junctions_into(folder: Path, target_root: Path) -> int:
    """os.rmdir every junction in ``folder`` that points inside ``target_root``.
    rmdir removes the link itself, never what it points at."""
    removed = 0
    if not folder.is_dir():
        return 0
    prefix = os.path.normcase(str(target_root))
    for entry in folder.iterdir():
        if is_junction(entry) and junction_target(entry).startswith(prefix):
            os.rmdir(entry)
            removed += 1
    return removed


def find_junctions(root: Path) -> list[Path]:
    """Junctions under ``root``, without ever walking into one."""
    found: list[Path] = []
    stack = [root]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                if is_junction(path):
                    found.append(path)
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
    return found


def safe_rmtree(root: Path) -> None:
    """Delete a test tree, first unlinking every junction in it with os.rmdir,
    and refusing if any is left."""
    for path in find_junctions(root):
        os.rmdir(path)
    leftover = find_junctions(root)
    if leftover:
        raise RuntimeError(f"junctions still present, not deleting {root}: {leftover}")
    shutil.rmtree(root)


def build_linked_folder(root: Path) -> Path:
    """<root>/<GREEK>/.minecraft, a real folder whose big shared parts are
    junctions into %APPDATA%/.minecraft."""
    game = root / GREEK / ".minecraft"
    game.mkdir(parents=True)
    for name in LINKED:
        make_junction(game / name, REAL_MC / name)
    return game


def installed_vanilla(preferred: str | None) -> str | None:
    from core.installer import installed_versions

    versions = installed_versions(REAL_MC)
    if preferred:
        return preferred if preferred in versions else None
    for candidate in ("1.21.11", "26.2", "1.21.1"):
        if candidate in versions:
            return candidate
    return None


def set_temp(folder: str) -> dict[str, str | None]:
    saved = {key: os.environ.get(key) for key in ("TEMP", "TMP")}
    os.environ["TEMP"] = os.environ["TMP"] = folder
    tempfile.tempdir = None  # gettempdir() caches; make it look again
    return saved


def restore_temp(saved: dict[str, str | None]) -> None:
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    tempfile.tempdir = None


# -- java_safe_path ----------------------------------------------------------


def guard_tests(root: Path) -> None:
    print("redirection_guarded")
    asked: list[tuple] = []

    def kernel(flags: int, works: int = 1) -> Any:
        def policy(process: int, which: int, buffer: Any, size: int) -> int:
            asked.append((process, which, size))
            buffer._obj.value = flags
            return works

        return types.SimpleNamespace(
            GetCurrentProcess=lambda: 7, GetProcessMitigationPolicy=policy)

    for label, flags, works, expected in (
        ("off", 0, 1, False),
        ("enforced", 1, 1, True),
        ("only audited, which blocks nothing", 2, 1, False),
        ("enforced and audited", 3, 1, True),
        ("a Windows that does not know the policy", 1, 0, False),
    ):
        with Patch((winpath, "_kernel32", lambda: kernel(flags, works))):
            check(label, winpath.redirection_guarded() is expected)
    check("this process, the right policy, four bytes", set(asked) == {(7, 16, 4)}, str(asked))
    check("the real call answers", winpath.redirection_guarded() in (True, False))
    with Patch((winpath, "sys", types.SimpleNamespace(platform="linux")), (winpath, "_kernel32", None)):
        check("off Windows it is False", winpath.redirection_guarded() is False)

    (root / GREEK / "guard").mkdir(parents=True)
    with Patch((winpath, "link_roots", roots_in()), (winpath, "redirection_guarded", lambda: True)):
        try:
            java_safe_path(root / GREEK / "guard")
            message = ""
        except JavaPathError as exc:
            message = str(exc)
    check("a blocked link asks for a restart, not for another folder", message.endswith(winpath.LINKS_BLOCKED), message)
    shutil.rmtree(root / GREEK)


def unit_tests(root: Path) -> None:
    print("java_safe_path")
    links = root / "links"
    fallback = root / "fallback"

    ascii_dir = root / "plain"
    ascii_dir.mkdir()
    with Patch((winpath, "link_roots", roots_in(links))):
        check("an ASCII path is returned unchanged", java_safe_path(ascii_dir) == str(ascii_dir))
        check(
            "a cp1252 path (é) is returned unchanged",
            winpath.ansi_code_page() != 1252
            or java_safe_path(root / "café") == str(root / "café"),
        )
        check("and no junction root was even created", not links.exists())

    split = root / "a;b"
    (split / "sub").mkdir(parents=True)
    with Patch((winpath, "link_roots", roots_in(root / "semicolon"))):
        safe = java_safe_path(split / "sub")
    check("a semicolon would split Java's list of jars", ";" not in safe and Path(safe).samefile(split / "sub"), safe)

    with Patch((winpath, "sys", types.SimpleNamespace(platform="linux"))):
        off = java_safe_path(root / GREEK)
    check("off Windows it is a no-op", off == str(root / GREEK))

    greek = root / GREEK
    (greek / "sub").mkdir(parents=True)
    (greek / "hello.txt").write_text("hello", encoding="utf-8")
    check("the Greek/Cyrillic name is not encodable", not is_java_encodable(str(greek)))

    with Patch((winpath, "link_roots", roots_in(links, fallback))):
        safe = java_safe_path(greek)
        check("the safe path is encodable", is_java_encodable(safe), safe)
        check("it goes through a junction in the first root", Path(safe).parent == links, safe)
        check("which is a junction", is_junction(Path(safe)))
        check("and names the same folder", os.path.samefile(safe, greek))

        again = java_safe_path(greek)
        check("a second call reuses the same junction", again == safe and len(list(links.iterdir())) == 1)

        nested = java_safe_path(greek / "sub" / "not yet made")
        check(
            "a deeper path keeps its tail on the same junction",
            nested == os.path.join(safe, "sub", "not yet made"),
            nested,
        )

        # Points elsewhere: repaired, and the wrong target is left untouched.
        elsewhere = root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.txt").write_text("keep", encoding="utf-8")
        os.rmdir(safe)
        make_junction(Path(safe), elsewhere)
        repaired = java_safe_path(greek)
        check(
            "a junction pointing elsewhere is repaired",
            repaired == safe and os.path.samefile(repaired, greek),
        )
        check("without touching what it used to point at", (elsewhere / "keep.txt").is_file())

        # Dangling: its target is gone.
        gone = root / "gone"
        gone.mkdir()
        os.rmdir(safe)
        make_junction(Path(safe), gone)
        gone.rmdir()
        check("(the junction is now dangling)", is_junction(Path(safe)) and not Path(safe).exists())
        check(
            "a dangling junction is repaired",
            java_safe_path(greek) == safe and os.path.samefile(safe, greek),
        )

        # A real folder squatting on the junction's name: not ours, so fall back.
        os.rmdir(safe)
        Path(safe).mkdir()
        (Path(safe) / "theirs.txt").write_text("x", encoding="utf-8")
        fell_back = java_safe_path(greek)
        check(
            "a real folder in the way falls back to the second root",
            Path(fell_back).parent == fallback and os.path.samefile(fell_back, greek),
            fell_back,
        )
        check("and the folder in the way is left alone", (Path(safe) / "theirs.txt").is_file())

        temp = java_temp_directory()
        check(
            "java_temp_directory is a real ASCII folder under the first root",
            Path(temp).parent == links and Path(temp).name.startswith(winpath.TEMP_DIRNAME + "-") and Path(temp).is_dir()
            and not is_junction(Path(temp)),
            temp,
        )

    def refuse(_target: str, _link: str) -> None:
        raise PermissionError("denied")

    with Patch(
        (winpath, "link_roots", roots_in(root / "nolinks")),
        (winpath, "_create_junction", refuse),
    ):
        error = raises(lambda: java_safe_path(greek), JavaPathError)
    message = str(error or "")
    check("when no junction can be made, JavaPathError", error is not None)
    check("the error names the offending folder", GREEK in message, message)
    check(
        "and says to pick another folder in Settings",
        "Settings" in message and "C:\\Games\\Minecraft" in message,
        message,
    )

    with Patch((winpath, "link_roots", roots_in())):
        check(
            "with no usable root at all, JavaPathError too",
            raises(lambda: java_safe_path(greek), JavaPathError) is not None,
        )
        check(
            "and java_temp_directory raises JavaPathError",
            raises(java_temp_directory, JavaPathError) is not None,
        )
    print()


# -- Mojang's Java -------------------------------------------------------------


def java_tests(root: Path) -> None:
    print("Mojang's Java on the raw and the safe path")
    if not JAVA.is_file():
        check(f"Mojang's Java exists at {JAVA}", False)
        print()
        return

    source_dir = root / "probe"
    source_dir.mkdir()
    (source_dir / "Probe.java").write_text(PROBE, encoding="utf-8")
    greek = root / GREEK

    def run(java: str, argument: str) -> tuple[int, str]:
        done = subprocess.run(
            [java, str(source_dir / "Probe.java"), argument],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        return done.returncode, done.stdout + done.stderr

    code, out = run(str(JAVA), str(greek))
    mangled = next((line for line in out.splitlines() if "InvalidPathException" in line), "")
    check("Java fails on the raw path", code != 0 and "PROBE-OK" not in out, f"exit {code}")
    check("...with InvalidPathException on a '?'-mangled name", "?" in mangled, out.strip()[-300:])
    print(f"        java said: {mangled.strip()[:160]}")

    with Patch((winpath, "link_roots", roots_in(root / "javalinks"))):
        safe = java_safe_path(greek)
    code, out = run(str(JAVA), safe)
    check("Java succeeds on the safe path", code == 0 and "PROBE-OK" in out, out.strip()[-300:])
    check("Java's directory landed in the real Greek folder", (greek / "made-by-java").is_dir())

    # Java itself living under a non-ASCII folder, as it does for a Greek user
    # name: the JVM has to load its own DLLs from there. (8.3 short paths were
    # tried and fail at exactly this step; the junction route works.)
    runtime_home = greek / "runtime"
    make_junction(runtime_home, JAVA.parents[4])
    java_rel = JAVA.relative_to(JAVA.parents[4])
    raw_java = str(runtime_home / java_rel)
    with Patch((winpath, "link_roots", roots_in(root / "javalinks"))):
        safe_java = java_safe_path(raw_java)
    code, out = run(raw_java, str(source_dir))
    check("a runtime under the Greek folder cannot even start raw", code != 0, out[-200:])
    code, out = run(safe_java, safe)
    check("but starts and runs through the junction", code == 0 and "PROBE-OK" in out, out.strip()[-300:])
    os.rmdir(runtime_home)
    print()


# -- core.launch ---------------------------------------------------------------


def old_command(version: str, directory: Path, instance: Path) -> list[str]:
    """What build_command produced before this fix, built straight from mll."""
    path = directory.resolve()
    options = {
        "username": DUMMY_USERNAME,
        "uuid": DUMMY_UUID,
        "token": DUMMY_TOKEN,
        "executablePath": launch_module.resolve_java_executable(version, path),
        "jvmArguments": [f"-Xmx{launch_module.DEFAULT_MEMORY_MB}M"],
        "launcherName": "MaestroLauncher",
        "launcherVersion": launch_module.__version__,
        "demo": False,
        "gameDirectory": str(instance.resolve()),
    }
    return mll.command.get_minecraft_command(version, str(path), options)


def capture_spawn() -> tuple[list[dict], Callable[..., Any]]:
    calls: list[dict] = []

    def fake_spawn(command: Any, working_directory: Any, log_path: Any, token: str = "", env: Any = None) -> Any:
        calls.append({"command": list(command), "env": env})
        return None

    return calls, fake_spawn


def command_tests(root: Path, version: str | None) -> None:
    print("core.launch with a non-ASCII game folder and TEMP")
    from core.launch import LaunchError, build_command

    if version is None:
        check("an installed vanilla version in %APPDATA%/.minecraft", False)
        print()
        return

    links = root / "cmdlinks"
    ascii_instance = root / "ascii-instance"
    ascii_instance.mkdir()

    # Every path readable: byte-for-byte the command from before the fix.
    with Patch((winpath, "link_roots", roots_in(links))):
        command = build_command(
            version, REAL_MC, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN, game_directory=ascii_instance
        )
        calls, fake_spawn = capture_spawn()
        with Patch((launch_module, "_spawn", fake_spawn)):
            launch_module.launch(
                version, REAL_MC, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN,
                game_directory=ascii_instance,
            )
    check(
        "an all-ASCII setup gives exactly the old command",
        command == old_command(version, REAL_MC, ascii_instance),
    )
    check("no java.io.tmpdir added", not any(a.startswith("-Djava.io.tmpdir=") for a in command))
    check("the game inherits our environment untouched", calls and calls[0]["env"] is None)
    check("and no junction root was created", not links.exists())

    game = build_linked_folder(root / "linked")
    instance = game / "maestro-instances" / version
    instance.mkdir(parents=True)
    greek_temp = root / GREEK_TEMP
    greek_temp.mkdir()

    saved = set_temp(str(greek_temp))
    try:
        with Patch((winpath, "link_roots", roots_in(links))):
            command = build_command(
                version, game, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN, game_directory=instance
            )
            calls, fake_spawn = capture_spawn()
            with Patch((launch_module, "_spawn", fake_spawn)):
                launch_module.launch(
                    version, game, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN,
                    game_directory=instance,
                )
            temp_folder = java_temp_directory()

            # ASCII game folder, Greek TEMP: temp is redirected, paths are not.
            ascii_command = build_command(
                version, REAL_MC, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN,
                game_directory=ascii_instance,
            )
    finally:
        restore_temp(saved)

    bad = [part for part in command if not is_java_encodable(part)]
    check("every argument is encodable", not bad, repr(bad[:3]))
    classpath = command[command.index("-cp") + 1].split(os.pathsep)
    missing = [entry for entry in classpath if not os.path.exists(entry)]
    check(f"all {len(classpath)} classpath entries exist", not missing, repr(missing[:3]))
    check(
        "every path goes through one junction",
        len([p for p in links.iterdir() if is_junction(p)]) == 1,
        repr(list(links.iterdir())),
    )

    def value_after(flag: str) -> str:
        return command[command.index(flag) + 1]

    check("--assetsDir is the real assets folder",
          os.path.samefile(value_after("--assetsDir"), game / "assets"))
    check("--gameDir is the real instance folder",
          os.path.samefile(value_after("--gameDir"), instance))
    check("the java executable exists", os.path.isfile(command[0]), command[0])
    for flag in TEMP_FLAGS:
        check(f"{flag[:-1]} is passed", f"{flag}{temp_folder}" in command)
    env = calls[0]["env"] if calls else None
    check(
        "the game gets TEMP and TMP set to the ASCII temp folder",
        bool(env) and env.get("TEMP") == temp_folder and env.get("TMP") == temp_folder,
    )
    check(
        "Greek TEMP alone adds the temp flags but leaves the paths as they were",
        f"-Djava.io.tmpdir={temp_folder}" in ascii_command
        and [a for a in ascii_command if a not in launch_module._java_temp_arguments(temp_folder)]
        == old_command(version, REAL_MC, ascii_instance),
    )

    with Patch((winpath, "link_roots", roots_in())):
        error = raises(
            lambda: build_command(
                version, game, DUMMY_USERNAME, DUMMY_UUID, DUMMY_TOKEN, game_directory=instance
            ),
            LaunchError,
        )
    check(
        "with no junction possible build_command raises LaunchError naming the folder",
        error is not None and GREEK in str(error) and "Settings" in str(error),
        str(error),
    )
    print()


# -- real launch -----------------------------------------------------------------

MENU_MARKERS = ("Sound engine started", "OpenAL initialized", "textures/atlas")


def real_launch(root: Path, version: str | None, unfixed: bool) -> None:
    from core import auth

    print(f"Real launch from a non-ASCII folder with non-ASCII TEMP ({'fix bypassed' if unfixed else 'fixed'})")
    if version is None:
        check("an installed vanilla version in %APPDATA%/.minecraft", False)
        return

    client_id = auth.load_client_id(ENV_FILE)
    saved = auth.load_account(REAL_MC)
    if not client_id or saved is None or not saved.refresh_token:
        check("a saved login and client ID", False)
        return
    account = auth.refresh(client_id, saved.refresh_token)
    auth.save_account(account, REAL_MC)  # as the launcher does, so the saved login stays fresh
    print(f"  signed in as {account.username}")

    game = build_linked_folder(root / "real")
    instance = game / "maestro-instances" / version
    instance.mkdir(parents=True)
    greek_temp = root / GREEK_TEMP
    greek_temp.mkdir()
    saved_temp = set_temp(str(greek_temp))

    patches: list[tuple[Any, str, Any]] = []
    if unfixed:
        patches = [
            (launch_module, "java_safe_path", lambda path, *a, **k: os.fspath(path)),
            (launch_module, "is_java_encodable", lambda _text: True),
        ]
    links_root = winpath.link_roots()[0]
    running = None
    try:
        with Patch(*patches):
            running = launch_module.launch(
                version, game, account.username, account.uuid, account.access_token,
                game_directory=instance,
            )
        print(f"  pid {running.pid}, java {running.command[0]}")
        deadline = time.monotonic() + 120
        reached = False
        while time.monotonic() < deadline:
            text = running.log_path.read_text(encoding="utf-8", errors="replace")
            if any(marker in text for marker in MENU_MARKERS):
                reached = True
                break
            if not running.is_running():
                break
            time.sleep(1.0)
        text = running.log_path.read_text(encoding="utf-8", errors="replace")
        alive = running.is_running()
        check("the token is not in the log", account.access_token not in text)
        if unfixed:
            check("without the fix the game does not reach the menu", not reached)
            for line in text.splitlines()[2:8]:
                print(f"    {line[:200]}")
        else:
            check("the java path runs through the ProgramData junction",
                  running.command[0].startswith(str(links_root)), running.command[0])
            check("the game reached the main menu", reached and alive,
                  f"running={alive} exit={running.process.poll()}")
            if not reached:
                for line in text.splitlines()[-20:]:
                    print(f"    {line[:200]}")
    finally:
        if running is not None:
            # Only the game we started, by its own handle.
            running.terminate()
            try:
                running.wait(timeout=30)
            except Exception:  # noqa: BLE001 -- best-effort shutdown
                running.process.kill()
                running.wait(timeout=30)
        restore_temp(saved_temp)
        removed = sum(remove_junctions_into(r, root) for r in winpath.link_roots())
        print(f"  removed {removed} junction(s) this run made under {links_root}")
    print()


def main() -> int:
    if sys.platform != "win32":
        print("Windows-only behaviour; nothing to test here.")
        return 0

    # Paths printed below can hold Greek; a piped cp1252 stdout must not crash on them.
    sys.stdout.reconfigure(errors="backslashreplace")
    args = sys.argv[1:]
    real = "--real" in args
    unfixed = "--unfixed" in args
    rest = [a for a in args if not a.startswith("--")]
    version = installed_vanilla(rest[0] if rest else None)

    print(f"ANSI code page {winpath.ansi_code_page()}")
    print()
    root = Path(tempfile.mkdtemp(prefix="maestro-winpath-"))
    try:
        if real:
            real_launch(root, version, unfixed)
        else:
            guard_tests(root)
            unit_tests(root)
            java_tests(root)
            command_tests(root, version)
    finally:
        safe_rmtree(root)

    print(f"  {_passed} passed, {_failed} failed")
    if _failed:
        print()
        print("FAILED")
        return 1
    print()
    print("test_winpath PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
