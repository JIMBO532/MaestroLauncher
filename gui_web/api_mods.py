"""Everything about a mods folder beyond listing it: what is missing, and putting it right."""

from __future__ import annotations

import logging
from typing import Optional

from core import dependencies, installer, modundo
from core.installer import InstallError
from core.mods import ModError
from core.modundo import UndoError
from gui_web.api_extra import BUSY_MESSAGE, UNEXPECTED, _Refusal

LOG = logging.getLogger("maestro.mods")


class ModsApi:
    """Mixed into app.Api. Only version and selection IDs cross the bridge."""

    # -- undo the last update --------------------------------------------------

    def mods_undo_update(self, version: str, variant: str) -> dict:
        """Put back the jars the last Update all replaced."""
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            back = modundo.undo(self._x_mod_target(version, variant))
        except (_Refusal, UndoError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- a folder that cannot be read, say
            LOG.exception("Undoing the last mod update failed")
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        finally:
            self._release()
        if not back:
            return {"ok": True, "text": "Nothing to put back: those mods were deleted since."}
        return {"ok": True, "text": f"Put back {len(back)} mod{'s' if len(back) > 1 else ''}: {', '.join(back)}."}

    # -- missing mods ----------------------------------------------------------

    def install_missing_mods(self, version: str, variant: str, join: Optional[dict] = None) -> dict:
        """Fetch what the check before Play named, then have the page press Play again."""
        if not self._x_app()._known_variant(variant):
            return {"ok": False, "error": "Pick a version beside Play first."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        request = {"version": version, "variant": variant, "join": join if isinstance(join, dict) else None}
        return self._start_job("maestro-missing-mods", self._missing_mods_worker, request)

    def _missing_mods_worker(self, request: dict) -> None:
        directory = self._directory
        try:
            base = (self._target_details(request["version"], request["variant"], directory)[3]
                    or installer.base_game_version(request["version"], directory))
            instance = self._content_instance(request["version"], request["variant"], directory)
            self._status("Looking for the missing mods on Modrinth…")
            report = dependencies.install_missing(instance, base, on_progress=self._reporter())
        except Exception as exc:  # noqa: BLE001 -- ModError and InstallError say it in plain words
            if not isinstance(exc, (ModError, InstallError)):
                LOG.exception("Installing the missing mods failed")
            self._failed(f"The missing mods were not installed. {exc}")
            return
        done = ", ".join([*report.installed, *report.enabled])
        if report.unknown:
            names = ", ".join(entry.mod_id for entry in report.unknown)
            by = ", ".join(dict.fromkeys(name for entry in report.unknown for name in entry.needed_by))
            self._notice(
                (f"Added {done}. " if done else "")
                + f"Modrinth has no {names} for Minecraft {base}. Get it from the page of {by}, or turn {by} off in Mods."
            )
            return
        self._result(f"Added {done}." if done else "Nothing was missing any more.")
        self._push("preflight", "onFixed", request)
