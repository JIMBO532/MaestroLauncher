"""Run every scripts/test_*.py, a few at a time, each in its own temp folder.

    python scripts/run_tests.py                 all of them
    python scripts/run_tests.py gui friends     only test_gui.py and test_friends.py
    python scripts/run_tests.py --offline       skip the ones that download Minecraft
    python scripts/run_tests.py --no-display    skip the ones that open a real window

Nothing here signs in, starts the game, or touches the real launcher's data:
%APPDATA% points at a throwaway folder whose .minecraft is ./test_mc, and the
tokens and client ID in the environment are removed. Exits 0 only when every
script that ran exited 0. Logs are kept in the folder printed at the end.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
# In full: GitHub gives a short name (RUNNER~1), and the launcher answers with the long one.
WORK = Path(tempfile.gettempdir()).resolve() / "maestro-run-tests"
TIMEOUT = 30 * 60
WORKERS = max(2, min(6, (os.cpu_count() or 4) // 2))

# These write to or read from ./test_mc, so they run one after another, first:
# test_install.py is what puts the game there on a fresh checkout.
SHARED_GAME = ("install", "fabric", "launch", "mods", "login", "mrpack", "winpath")
DOWNLOADS = {"install", "fabric", "launch", "mods", "modmanager", "mrpack", "repair", "servers", "winpath"}
DISPLAY = ("dialogs", "tray", "webview")  # a real window; one at a time, they need the focus
KEEP_TEMP = {"repair", "servers"}  # hundreds of MB of Minecraft, reused between runs

_print_lock = threading.Lock()


def discover() -> list[str]:
    return sorted(path.stem.removeprefix("test_") for path in SCRIPTS.glob("test_*.py"))


def gui_imports() -> list[str]:
    """core/ must stay usable without a window."""
    banned = {"gui_web", "gui", "webview", "tkinter", "customtkinter", "clr", "pystray", "PyQt5", "PyQt6",
              "PySide6", "wx"}
    found = []
    for path in sorted((ROOT / "core").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            found += [f"{path.name}:{node.lineno} imports {name}" for name in names if name.split(".")[0] in banned]
    return found


def environment(name: str) -> dict[str, str]:
    temp = WORK / "temp" / name
    if name not in KEEP_TEMP:
        shutil.rmtree(temp, ignore_errors=True)
    temp.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(("MAESTRO", "AZURE"))}
    env.update(
        APPDATA=str(WORK / "appdata"), LOCALAPPDATA=str(WORK / "local"), TEMP=str(temp), TMP=str(temp),
        MAESTRO_TEST_TMP=str(temp), PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def run(name: str, results: dict[str, object]) -> None:
    log = WORK / "logs" / f"{name}.log"
    started = time.monotonic()
    with open(log, "wb") as stream:
        try:
            code: object = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / f"test_{name}.py")],
                cwd=ROOT, env=environment(name), stdin=subprocess.DEVNULL, stdout=stream,
                stderr=subprocess.STDOUT, timeout=TIMEOUT,
            ).returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    results[name] = code
    with _print_lock:
        print(f"{'ok  ' if code == 0 else 'FAIL'} {time.monotonic() - started:6.1f}s  test_{name}.py", flush=True)
        if code != 0:
            print(f"  exit {code}; the end of {log}:")
            print("\n".join("  | " + line for line in log.read_text("utf-8", "replace").splitlines()[-40:]), flush=True)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    flags = {argument for argument in sys.argv[1:] if argument.startswith("--")}
    wanted = [argument.removeprefix("test_").removesuffix(".py") for argument in sys.argv[1:] if argument not in flags]
    known = discover()
    unknown = [name for name in wanted if name not in known] + sorted(flags - {"--offline", "--no-display"})
    if unknown:
        print(f"Unknown: {', '.join(unknown)}")
        return 2
    names = [name for name in known if not wanted or name in wanted]
    if "--offline" in flags:
        names = [name for name in names if name not in DOWNLOADS]
    if "--no-display" in flags:
        names = [name for name in names if name not in DISPLAY]

    problems = gui_imports()
    for problem in problems:
        print(f"FAIL core/{problem}")

    for folder in ("logs", "appdata", "local"):
        (WORK / folder).mkdir(parents=True, exist_ok=True)
    game, link = ROOT / "test_mc", WORK / "appdata" / ".minecraft"
    game.mkdir(exist_ok=True)
    if not os.path.lexists(link):
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(game)], check=True, stdout=subprocess.DEVNULL)

    results: dict[str, object] = {}
    lanes = [[name for name in SHARED_GAME if name in names], [name for name in DISPLAY if name in names]]
    rest = [name for name in names if name not in SHARED_GAME and name not in DISPLAY]
    lock = threading.Lock()

    def lane(items: list[str]) -> None:
        for item in items:
            run(item, results)
        while True:
            with lock:
                if not rest:
                    return
                item = rest.pop(0)
            run(item, results)

    lanes += [[] for _ in range(WORKERS - len(lanes))]
    threads = [threading.Thread(target=lane, args=(items,)) for items in lanes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    failed = sorted(name for name in names if results.get(name) != 0)
    print(f"\n{len(names) - len(failed)} of {len(names)} scripts passed; logs in {WORK / 'logs'}")
    if failed:
        print("Failed: " + ", ".join(failed))
    return int(bool(failed or problems))


if __name__ == "__main__":
    raise SystemExit(main())
