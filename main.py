"""Entry point for MaestroLauncher.

Lives at the repo root so that ``core`` and ``gui_web`` both resolve as packages
when this is the script being run, and so PyInstaller has a single file to build
from.

    python main.py

This starts the web frontend in ``gui_web/`` -- the launcher's only UI.
"""

from __future__ import annotations

import sys

from core.shortcut import requested
from gui_web.app import main

if __name__ == "__main__":
    # A desktop shortcut adds "--instance <ID>". Anything else is ignored.
    raise SystemExit(main(requested(sys.argv[1:])))
