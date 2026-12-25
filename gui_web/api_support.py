"""Repair, and Copy logs for help."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

from core import accounts, badmod, installer, instances, launch, logbundle, preflight, profiles, repair
from core.auth import AuthError
from core.launch import LaunchError

LOG = logging.getLogger("maestro")


class SupportApi:
    """Mixed into app.Api."""

    # -- repair ---------------------------------------------------------------

    def _target_details(
        self, version: str, variant: str, directory: Path,
    ) -> tuple[str, str, Path, Optional[str], Optional[str]]:
        """Profile, variant, instance and any known release and loader pin.

        A private instance can outlive a removed Fabric profile. Its marker
        still knows the base version and loader required to restore it.
        """
        if instances.is_named(variant):
            item = instances.get(directory, variant)
            if item.version != version:
                raise LaunchError("This instance changed. Select it again beside Play.")
            return (item.profile_id(directory) or item.version, item.loader, item.directory,
                    item.version, item.pinned)
        if self._x_app()._is_pack(variant):
            pack = self._find_pack(variant, directory)
            return (
                pack.version_id_to_launch,
                pack.loader,
                pack.directory,
                pack.minecraft_version,
                pack.loader_version,
            )
        return version, variant, installer.variant_instance(version, variant, directory), None, None

    def _repair_target(self, version: str, variant: str, directory: Path) -> tuple[str, str, Path]:
        """(version id, plain variant, instance folder) for a selection."""
        return self._target_details(version, variant, directory)[:3]

    def repair_game(self, version: str, variant: str) -> dict:
        """Re-check and re-download one version + variant's game files, Java
        and mods. Worlds, settings and screenshots are never touched."""
        if not self._x_app()._known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not version and not self._x_app()._is_pack(variant):
            return {"ok": False, "error": "Pick a version first, then click Repair again."}
        if not self._claim():
            return {
                "ok": False,
                "error": "Something else is still running. Wait for it to finish, then click Repair again.",
            }
        directory = self._directory
        try:
            version_id, plain_variant, instance, base, pinned = self._target_details(version, variant, directory)
            if self._instance_running(instance):
                raise LaunchError("Close Minecraft first, then click Repair again.")
            if badmod.active(instance):
                raise LaunchError(badmod.BUSY)
        except LaunchError as exc:
            self._release()
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- e.g. a folder that cannot be read
            self._release()
            LOG.exception("Could not work out what to repair for %s/%s", version, variant)
            return {"ok": False, "error": f"Could not find that version's files: {exc}"}
        cancel = threading.Event()
        self._repair_cancel = cancel
        self._push("repair", "onStarted", {"version": version, "variant": variant})
        return self._start_job(
            "maestro-repair", self._repair_worker, version_id, plain_variant, instance, directory,
            cancel, None if self._x_app()._private_variant(variant) else version, base, pinned, finish=self._finish_repair,
        )

    def _finish_repair(self) -> None:
        self._repair_cancel = None
        self._push("repair", "onFinished", {})

    def cancel_repair(self) -> dict:
        cancel = self._repair_cancel
        if cancel is None:
            return {"ok": False, "error": "No repair is running."}
        cancel.set()
        self._status("Cancelling the repair after the current file...")
        return {"ok": True}

    def _repair_worker(
        self,
        version_id: str,
        variant: str,
        instance: Path,
        directory: Path,
        cancel: threading.Event,
        migrate_version: Optional[str],
        base: Optional[str] = None,
        pinned: Optional[str] = None,
    ) -> None:
        self._status(f"Checking the files of {version_id}...")
        try:
            if migrate_version and not cancel.is_set():
                line = self._run_migration(directory, migrate_version)
                if line:
                    self._notice(line)
            summary = repair.repair_instance(
                directory,
                version_id,
                variant,
                instance,
                on_progress=self._reporter(),
                cancel_event=cancel,
                **({"base_version": base, "loader_version": pinned} if base else {}),
            )
        except repair.RepairCancelled:
            self._result("Repair cancelled. Anything already fixed stays fixed.")
        except repair.RepairError as exc:
            self._failed(str(exc))
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Repairing %s failed unexpectedly", version_id)
            self._failed(
                f"The repair stopped unexpectedly ({exc}). Click Repair again; if it keeps "
                "happening, click Copy logs for help in Settings and send the file to whoever helps you."
            )
        else:
            sections = []
            if summary.mods_repaired:
                sections.append({"heading": "Mods downloaded again", "items": list(summary.mods_repaired)})
            if summary.mods_unrepairable:
                sections.append(
                    {"heading": "Damaged mods that need you", "items": list(summary.mods_unrepairable)}
                )
            if summary.notes:
                sections.append({"heading": "Notes", "items": list(summary.notes)})
            self._show_report("Repair finished", summary.text, sections)
            if summary.ready:
                self._result(summary.text)
            else:
                self._notice(summary.text)

    # -- copy logs for help ---------------------------------------------------

    def _known_tokens(self, directory: Path) -> list[str]:
        """Every login secret this launcher knows of, for the bundle's redaction."""
        with self._folder_lock:
            found = list(self._session_tokens)
            account = self._account
        if account is not None:
            found += [account.access_token, account.refresh_token]
        try:
            for entry in accounts.list_accounts(directory):
                try:
                    found.append(accounts.load_token(directory, entry.uuid))
                except AuthError:
                    continue
        except AuthError:
            LOG.warning("Could not read the saved accounts for redaction; the patterns still apply.")
        return [token for token in dict.fromkeys(found) if token and token != self._x_app().OFFLINE_ACCESS_TOKEN]

    def copy_logs(
        self,
        version: Optional[str] = None,
        variant: Optional[str] = None,
        memory_mb: Optional[int] = None,
    ) -> dict:
        """Save a redacted support bundle and put the file on the clipboard.

        With no version, describes the last launch (the crash card's case);
        Settings and About pass the current selection. Not a job: it must work
        while the game runs, and right after it crashed.
        """
        context: dict
        if version or self._x_app()._is_pack(variant):
            if not self._x_app()._known_variant(variant):
                return {"ok": False, "error": f"unknown variant: {variant}"}
            context = {"selection": (version or "", variant)}
        elif self._last_launch is not None:
            context = dict(self._last_launch)
        else:
            return {"ok": False, "error": "Pick a version first, then click Copy logs again."}
        try:
            memory = int(memory_mb) if memory_mb else int(context.get("memoryMb") or launch.DEFAULT_MEMORY_MB)
        except (TypeError, ValueError):
            memory = launch.DEFAULT_MEMORY_MB
        with self._busy_lock:
            if self._copying:
                return {"ok": False, "error": "Still saving the last one -- give it a moment."}
            self._copying = True
            context.setdefault("directory", self._directory)
        result = self._spawn("maestro-logs", self._copy_logs_worker, context, memory)
        if not result["ok"]:
            self._copying = False
        return result

    def _copy_logs_worker(self, context: dict, memory_mb: int) -> None:
        try:
            self._save_and_copy_logs(context, memory_mb)
        except Exception:
            LOG.exception("Finishing the support bundle failed")
            message = "Could not finish copying logs. Click Copy logs to try again."
            self._push("support", "onFailed", {"message": message})
            self._failed(message)
        finally:
            with self._busy_lock:
                self._copying = False

    def _save_and_copy_logs(self, context: dict, memory_mb: int) -> None:
        directory = context["directory"]
        try:
            self._push("support", "onSaving", {})
            if "selection" in context:
                version, variant = context["selection"]
                if self._x_app()._private_variant(variant):
                    version_id, plain_variant, instance = self._repair_target(version, variant, directory)
                else:
                    plain_variant = variant
                    version_id = preflight.find_profile_id(version, variant, directory) or version
                    instance = installer.variant_instance(version, variant, directory)
                prefs = profiles.settings(self._x_app().data_dir(), directory, version, variant)
                memory_mb = prefs["memoryMb"] or memory_mb
                context["java"] = prefs["java"]
            else:
                version_id = context["version"]
                plain_variant = context["variant"]
                instance = Path(context["gameDirectory"])
            try:
                java_path = context.get("java") or installer.find_java_executable(directory, version_id)
            except Exception:  # noqa: BLE001 -- the bundle says "not found" instead
                LOG.exception("Looking for Java for the support bundle failed")
                java_path = None
            path = logbundle.write_bundle(
                self._x_app().support_dir(),
                directory,
                instance,
                version_id,
                plain_variant,
                memory_mb,
                self._x_app().data_dir() / "launcher.log",
                java_path,
                account_tokens=self._known_tokens(directory),
            )
        except logbundle.LogBundleError as exc:
            self._push("support", "onFailed", {"message": str(exc)})
            self._failed(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Writing the support bundle failed")
            message = f"Could not save the support file ({exc}). Try again in a moment."
            self._push("support", "onFailed", {"message": message})
            self._failed(message)
            return
        self._last_bundle = path
        tail = "Login tokens were removed automatically."
        if self._x_app().copy_file_to_clipboard(path):
            copied = "file"
            message = f"Saved and copied -- paste it into Discord. {tail}"
        elif self._x_app().copy_text_to_clipboard(str(path)):
            copied = "path"
            message = (
                "Saved, but Windows would not take the file itself, so its location was "
                "copied instead. Click Open folder and drag the file into Discord. " + tail
            )
        else:
            copied = None
            message = (
                f"Saved as {path.name}, but nothing could be copied to the clipboard. "
                "Click Open folder and drag the file into Discord. " + tail
            )
        LOG.info("Support bundle saved to %s (clipboard: %s)", path, copied)
        self._push("support", "onSaved", {"message": message, "copied": copied, "fileName": path.name})

    def open_support_folder(self) -> dict:
        """Show the last support bundle in Explorer, selected."""
        path = self._last_bundle
        if path is None or not path.is_file():
            return {"ok": False, "error": "The support file is not there any more. Click Copy logs again."}
        try:
            self._x_app()._reveal_in_explorer(path)
        except OSError as exc:
            return {"ok": False, "error": f"Could not open Explorer ({exc}). The file is {path}"}
        return {"ok": True}
