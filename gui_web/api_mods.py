"""Everything about a mods folder beyond listing it: what is missing, and putting it right."""

from __future__ import annotations

import logging
import re
import webbrowser
from typing import Optional

from core import badmod, browse, dependencies, installer, markdown, modmanager, modundo
from core.installer import InstallError
from core.mods import ModError
from core.modundo import UndoError
from gui_web.api_extra import BUSY_MESSAGE, UNEXPECTED, _Refusal

LOG = logging.getLogger("maestro.mods")
_PROJECT = re.compile(r"[\w!@$()`.+,\"\-']{1,64}", re.ASCII)  # Modrinth's own rule for slugs


class ModsApi:
    """Mixed into app.Api. Only version and selection IDs cross the bridge."""

    # -- find the bad mod ------------------------------------------------------

    def _can_find_bad_mod(self) -> bool:
        """The game that just stopped had mods to suspect."""
        last = self._last_launch
        try:
            return bool(last and last["variant"] != "vanilla"
                        and any(modmanager._is_enabled_name(path.name) for path in modmanager._scan(last["gameDirectory"])))
        except (OSError, modmanager.ModManagerError):
            return False

    def _ask_about_test(self, crashed: bool) -> bool:
        """The game that just stopped was a test: ask how it went instead of showing the crash card."""
        last = self._last_launch
        state = badmod.load(last["gameDirectory"]) if last and "history" in last else None
        if state is None or state.stage != badmod.TESTING:
            return False
        self._push_badmod(state, last["history"], asking=True, crashed=crashed)
        return True

    def _push_badmod(self, state: badmod.State, selection: tuple[str, str], **extra) -> None:
        self._push("badmod", "onState", {
            "version": selection[0], "variant": selection[1], "stage": state.stage, "round": state.round,
            "roundsLeft": state.rounds_left, "total": state.total, "off": len(state.switched_off),
            "suspects": list(state.names), "asking": False, "crashed": False, **extra,
        })

    def badmod_state(self, version: str, variant: str) -> dict:
        """Asked whenever a selection is made: a search left open is offered again, never forgotten."""
        try:
            instance = self._x_resolve_instance(version, variant, self._x_game_dir())["instance"]
        except Exception:  # noqa: BLE001 -- Vanilla has no mods, a pack may be gone
            return {"ok": True, "active": False}
        state = badmod.load(instance)
        if state and not self._instance_running(instance):
            self._push_badmod(state, (version, variant), resumed=True)
        return {"ok": True, "active": state is not None}

    def badmod_step(self, action: str, version: str = "", variant: str = "") -> dict:
        """"start" (or go on), "crashed", "worked", "stop", or "disable" the mods found and stop.

        Without a version it is about the game that just stopped."""
        if action not in ("start", "crashed", "worked", "stop", "disable"):
            return {"ok": False, "error": "Choose what happened first."}
        if not version and self._last_launch and "history" in self._last_launch:
            version, variant = self._last_launch["history"]
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            instance = self._x_resolve_instance(version, variant, self._x_game_dir())["instance"]
            if self._instance_running(instance):
                raise _Refusal("Close Minecraft first, then answer.")
            if action in ("stop", "disable"):
                return {"ok": True, "text": self._end_badmod(instance, action == "disable")}
            state = badmod.start(instance) if action == "start" else badmod.answer(instance, action == "crashed")
            self._push_badmod(state, (version, variant))
            return {"ok": True}
        except (_Refusal, badmod.BadModError, modmanager.ModManagerError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Finding the bad mod failed at %s", action)
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        finally:
            self._release()

    @staticmethod
    def _end_badmod(instance, disable: bool) -> str:
        found = badmod.load(instance)
        badmod.finish(instance)
        if not disable or not found:
            return "Your mods are back as they were."
        for name in found.suspects:
            modmanager.set_enabled(instance, name, False)
        return f"{', '.join(found.names)} is off. Your other mods are back as they were."

    # -- browsing Modrinth -----------------------------------------------------

    def content_categories(self) -> dict:
        return {"ok": True, "categories": browse.CATEGORIES}

    def content_details(self, project: str, version: str, variant: str = "fabric") -> dict:
        """One project's page, pushed as details.onLoaded. Reading never waits for another job."""
        if not isinstance(project, str) or not _PROJECT.fullmatch(project):
            return {"ok": False, "error": "Modrinth has no such project."}
        return self._spawn("maestro-content-details", self._content_details_worker, project, str(version), str(variant))

    def _content_details_worker(self, project: str, version: str, variant: str) -> None:
        try:
            found = browse.details(project, version, self._loader_for(version, variant))
        except Exception as exc:  # noqa: BLE001 -- ModError says it in plain words
            if not isinstance(exc, ModError):
                LOG.exception("Reading a project page failed")
                exc = ModError("Modrinth's answer could not be read. Try again later.")
            self._push("details", "onError", {"project": project, "error": str(exc)})
            return
        self._push("details", "onLoaded", {**found, "project": project})

    def open_link(self, url: str) -> dict:
        """Open a link from a project page in the browser: an ordinary web address or nothing."""
        if not (link := markdown.safe_link(url)):
            return {"ok": False, "error": "That link is not an ordinary web address, so it was not opened."}
        webbrowser.open(link)
        return {"ok": True}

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
            report = dependencies.install_missing(
                instance, base, self._loader_for(request["version"], request["variant"]), on_progress=self._reporter())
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
