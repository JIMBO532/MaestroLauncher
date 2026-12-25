"""The version list, installing a version, and catching up on mods that were skipped."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable, Optional

import webview

from core import installer, instances, migration, mods, removal
from core.installer import InstallError, Progress
from core.launch import LaunchError
from core.mods import ModError

LOG = logging.getLogger("maestro")

VARIANT_LABELS = {"fabric": "Fabric", "optimized": "Fabric · Optimized", "vanilla": "Vanilla"}


class VersionsApi:
    """Mixed into app.Api."""

    # -- versions ------------------------------------------------------------
    #
    # Work that can take a network round trip runs on a plain background
    # thread, off the thread that has to keep drawing, and status/progress/
    # results are delivered back through ``window.evaluate_js`` (documented
    # safe from any thread) rather than returned, so the call that kicks a
    # job off returns immediately.

    def list_versions(self) -> dict:
        """Kick off the version fetch. Results arrive via window.__maestro.versions."""
        return self._spawn("maestro-versions", self._list_versions_worker)

    def _list_versions_worker(self) -> None:
        # Everything this pushes is about one folder. If the folder changes
        # while the Mojang round trip is in flight, the page has already
        # asked for the new folder's list, and this one is dropped --
        # status, error and notice included -- rather than racing it.
        directory, generation = self._folder_snapshot()

        def send(send_now: Callable[[], None]) -> bool:
            dropped = not self._while_current(generation, send_now)
            if dropped:
                LOG.info("Dropping the version list for %s: the game folder changed.", directory)
            return not dropped

        def starting() -> None:
            self._push("versions", "onStatus", "Checking installed versions...")
            self._status("Fetching the version list from Mojang...")
            self._push("versions", "onStatus", "Fetching the release list from Mojang...")

        def failed(menu_message: str, status_message: str) -> Callable[[], None]:
            def push() -> None:
                self._push("versions", "onError", menu_message)
                self._failed(status_message)

            return push

        if not send(starting):
            return
        # Before listing: the menu reads the optimized instances' pack markers,
        # which a migration may be about to write.
        migrated = self._run_migration(directory)
        try:
            versions, warning = self._x_app()._ordered_versions(directory, self._option("snapshots"))
            packs = self._pack_entries(directory)
            named = [self._with_icon(item.entry(), item.directory) for item in instances.list_instances(directory)]
        except InstallError as exc:
            send(failed(str(exc), f"Could not load versions: {exc}"))
            return
        except Exception as exc:  # noqa: BLE001 -- e.g. a malformed profile in a chosen folder
            LOG.exception("Listing versions in %s failed unexpectedly", directory)
            send(failed(f"could not read {directory}", f"Could not load versions from {directory}: {exc!r}"))
            return

        def loaded() -> None:
            # The folder rides along so the page can tell, too, which folder
            # a list belongs to.
            self._push(
                "versions",
                "onLoaded",
                {
                    "versions": versions,
                    "packs": packs,
                    "instances": named,
                    "warning": warning,
                    "directory": str(directory),
                },
            )
            # Nothing to report: the version menu is the result.
            self._status(warning or "")

        if not send(loaded):
            return
        if migrated:
            send(lambda: self._notice(migrated))
        # A shared mods folder holding several versions is the exception,
        # because that is what stops a launch, and it stays up rather than
        # clearing.
        mixed = self._shared_mods_warning(directory)
        if mixed:
            send(lambda: self._notice(mixed))

    @staticmethod
    def _shared_mods_warning(directory: Path) -> Optional[str]:
        """Say so when the old shared mods folder holds builds for several
        versions.

        Not touched and not migrated -- that folder was filled by hand and is
        not ours to empty. But it is exactly what stops Fabric from starting,
        so leaving it unmentioned would be unhelpful.
        """
        try:
            groups = installer.mixed_version_mods(directory)
        except Exception:  # noqa: BLE001 -- a heads-up must never break the version list
            LOG.exception("Could not inspect the shared mods folder in %s", directory)
            return None
        declared = {key: names for key, names in groups.items() if key != "unknown"}
        if len(declared) < 2:
            return None
        summary = "; ".join(f"{key} ({len(names)})" for key, names in sorted(declared.items()))
        return (
            f"Heads up: {installer.shared_mods_directory(directory)} holds mods for "
            f"several Minecraft versions -- {summary}. Nothing here uses that folder "
            "any more (each version has its own), but the old launcher profiles do, "
            "and Fabric will refuse to start with mixed versions in it."
        )

    def _run_migration(self, directory: Path, version: Optional[str] = None) -> Optional[str]:
        """Move older installs to separate Fabric / Optimized instances.

        Returns one short line to show, or None. Every detail goes to the
        log. Never raises: a migration that cannot finish leaves things as
        they were and is retried next time.
        """
        try:
            # A layout migration can touch both Fabric and Optimized, even
            # when only one variant was selected. Defer it until game exit.
            if self._game_running():
                return None
            if version is None and self._busy:
                return None  # A job is at work in these folders. The next look at the versions does it.
            if version is None:
                removal.recover(directory)
                notes = migration.migrate_all(directory)
            else:
                notes = migration.migrate_version(version, directory)
        except Exception:  # noqa: BLE001 -- must never stop the launcher
            LOG.exception("Separating instances in %s failed", directory)
            return None
        if not notes:
            return None
        for note in notes:
            LOG.warning("Instance migration: %s", note)
        return (
            "Plain Fabric and Fabric · Optimized now have separate folders "
            f"({len(notes)} change(s); details in launcher.log)."
        )

    def _migrate_for(self, version: str, directory: Path) -> None:
        """The per-version migration, for jobs that resolve an instance."""
        if not version:
            return
        line = self._run_migration(directory, version)
        if line:
            self._show_report("Instances separated", line, [])

    def install_variant(self, version: str, variant: str) -> dict:
        """Install the Fabric, Fabric+Optimized or vanilla profile for ``version``.

        Fire-and-forget like :meth:`list_versions`: progress and the outcome
        arrive through window.__maestro.versions so a slow install cannot
        block the page waiting on this call to return.
        """
        if variant not in self._x_app().VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job("maestro-install", self._install_variant_worker, version, variant)

    def _install_variant_worker(self, version: str, variant: str) -> None:
        directory = self._directory
        report = self._reporter()

        def on_progress(progress: Progress) -> None:
            # Two audiences for the same tick: the row in the version menu
            # draws its own inline bar, and the shared status line below Play
            # reports whatever is happening anywhere.
            self._push(
                "versions",
                "onInstallProgress",
                {
                    "version": version,
                    "variant": variant,
                    "status": progress.status,
                    "percent": progress.percent,
                },
            )
            report(progress)

        try:
            self._require_idle(installer.variant_instance(version, variant, directory))
            self._ensure_profile(version, variant, directory, on_progress)
        except Exception as exc:  # noqa: BLE001 -- anything else would keep the launcher locked
            if not isinstance(exc, (InstallError, ModError)):
                LOG.exception("Installing %s/%s failed unexpectedly", version, variant)
            self._push(
                "versions",
                "onInstallError",
                {"version": version, "variant": variant, "error": str(exc)},
            )
            self._failed(f"Could not install {version}: {exc}")
            return
        self._push("versions", "onInstallComplete", {"version": version, "variant": variant})
        self._result(f"{version} {VARIANT_LABELS[variant]} is ready -- press Play.")

    # -- catching up on mods that were skipped --------------------------------

    def check_skipped(self, version: str, variant: str = "fabric") -> dict:
        """Re-check Modrinth for mods this version had to skip, and offer them.

        The page calls this whenever the selected version changes; it does real work once per
        version per session, since a mod with no build for a brand-new
        Minecraft version usually gets one within weeks and nothing else
        would ever notice. Fire-and-forget: the re-check is a network call.

        Vanilla loads no mods, so selecting it offers none -- and clears the
        selection here, so a re-check already in flight does not ask either.
        """
        # Packs bring their own mods: nothing of ours was skipped in them.
        no_offer = not version or variant == "vanilla" or self._x_app()._private_variant(variant)
        self._selected_version = None if no_offer else version
        self._selected_variant = variant
        if no_offer:
            return {"ok": True}
        if variant not in self._x_app().VARIANTS:
            return {"ok": False, "error": f"unknown variant: {variant}"}
        with self._busy_lock:
            if self._busy:
                return {"ok": True}
        directory = self._directory
        key = (str(directory), version, variant)
        if key in self._skipped_checked:
            return {"ok": True}
        self._skipped_checked.add(key)
        result = self._spawn("maestro-skipped-check", self._check_skipped_worker, version, directory, variant)
        if not result["ok"]:
            self._skipped_checked.discard(key)
        return result

    def _check_skipped_worker(self, version: str, directory: Path, variant: str = "fabric") -> None:
        try:
            line = self._run_migration(directory, version)
            if line:
                self._notice(line)
            instance = installer.variant_instance(version, variant, directory)
            if not mods.load_skipped(instance):
                return
            game_version = installer.base_game_version(version, directory)
            available = mods.recheck_skipped(instance, game_version)
        except Exception:  # noqa: BLE001 -- a failed re-check is not worth a banner
            LOG.exception("Re-checking skipped mods for %s failed", version)
            return

        if not available or self._busy or self._instance_running(instance):
            return
        if (
            self._selected_version != version
            or self._selected_variant != variant
            or self._directory != directory
        ):
            # They moved on while the check was in flight; do not ambush them.
            return

        names = ", ".join(item.title for item in available)
        wanted = self._confirm(
            "Mods now available",
            f"{len(available)} mod(s) skipped earlier now have a build for "
            f"{game_version}:\n\n{names}\n\nInstall them now?",
        )
        if not wanted:
            self._result(f"Left {len(available)} newly available mod(s) uninstalled.")
            return
        if not self._claim():
            self._failed("Something else started first -- the newly available mods were not installed.")
            return

        try:
            if (self._directory != directory or self._selected_version != version
                    or self._selected_variant != variant):
                self._notice("The selected instance changed. Select it again to check for mods.")
                return
            self._require_idle(instance)
            self._status(f"Installing {len(available)} newly available mod(s)...")
            projects = [item.project_id for item in available]
            entries = mods.install_skipped(
                instance, game_version, projects, on_progress=self._reporter()
            )
        except (ModError, InstallError) as exc:
            self._failed(f"Could not install the newly available mods: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Installing skipped mods for %s failed unexpectedly", version)
            self._failed(f"Could not install the newly available mods: {exc}")
            return
        finally:
            self._release()

        installed = [entry for entry in entries if entry.installed]
        failed = [entry for entry in entries if not entry.installed]
        parts = [f"{len(installed)} newly available mod(s) installed"]
        if failed:
            parts.append(
                "still skipped: "
                + "; ".join(f"{entry.title} ({entry.error})" for entry in failed)
            )
            self._notice(". ".join(parts) + ".")
            return
        self._result(". ".join(parts) + ".")

    def pick_game_folder(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            selection = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not selection:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": selection[0]}

    def open_instance_folder(self, version: str, variant: str = "fabric") -> dict:
        """Open the selected version's mods/ folder in Explorer -- the
        optimized instance's for Fabric · Optimized, the shared one otherwise.

        Created if it does not exist yet -- opening a path that is not there
        would just fail, and an empty mods/ is exactly what installing
        something into this version would create anyway.
        """
        if not version and not self._x_app()._is_pack(variant):
            return {"ok": False, "error": "no version selected"}
        if not self._x_app()._known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Wait for the current job to finish, then open the folder."}
        try:
            mods_path = self._content_instance(version, variant, self._directory, browse=True) / "mods"
            if not mods_path.is_dir():
                mods_path.mkdir(parents=True, exist_ok=True)
        except (InstallError, LaunchError, instances.InstanceError) as exc:
            return {"ok": False, "error": str(exc)}
        except OSError as exc:
            return {"ok": False, "error": f"Could not prepare the mods folder. Check the game folder and try again. {exc}"}
        finally:
            self._release()
        try:
            os.startfile(str(mods_path))  # noqa: S606 -- opening a folder, Windows-only build
        except OSError as exc:
            return {"ok": False, "error": f"Could not open {mods_path}: {exc}"}
        return {"ok": True, "path": str(mods_path)}
