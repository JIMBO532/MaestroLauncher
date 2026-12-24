"""Instance selection, content, local exports and launcher-only preferences."""

from __future__ import annotations

import logging
import tempfile
import threading
from pathlib import Path
from typing import Optional

import webview

from core import backups, badmod, gameoptions, icons, installer, instances, launch, loaders, modmanager, modshare, mrpack, net, packupdate, preflight, profiles, removal, servers, settingscopy, shortcut
from core.instances import InstanceError, Source
from core.launch import LaunchError
from gui_web import dialogs
from gui_web.api_extra import BUSY_MESSAGE

LOG = logging.getLogger("maestro.instances")
IO_MESSAGE = "Could not access the selected files. Check the game folder and try again."


class InstanceApi:
    """Mixed into app.Api. Only version and selection IDs cross the bridge."""

    def _ensure_instance_profile(
        self, item: instances.Instance, directory: Path, report: installer.ProgressCallback,
    ) -> str:
        # Keep the loader install, skip the built-in mod list and shared links.
        if (not installer.is_installed(item.version, directory)
                or not installer.version_files_complete(item.version, directory)):
            self._status(f"Installing Minecraft {item.version} for {item.name}…")
            installer.install_version(item.version, directory, on_progress=report)
        if item.loader == "vanilla":
            return item.version
        profile = item.profile_id(directory)
        if profile and installer.is_installed(profile, directory) and installer.version_files_complete(profile, directory):
            return profile
        self._status(f"Installing {loaders.label(item.loader)} for {item.name}…")
        return installer.install_loader(
            item.loader, item.version, directory, loader_version=item.pinned, on_progress=report,
        )

    def _instance_source(self, directory: Path, version: str, variant: str, *, pin: bool = False) -> Source:
        """Resolve the actual Minecraft release and folder, never a JS-supplied path."""
        if instances.is_named(variant):
            item = instances.get(directory, variant)
            if version != item.version:
                raise InstanceError("This instance changed. Select it again beside Play.")
            pinned = item.pinned
            if pin and item.loader != "vanilla" and not pinned:
                profile = item.profile_id(directory)
                if profile:
                    pinned = preflight.loader_version(profile, directory)
            return Source(directory, item.directory, item.name, version, item.loader, False, pinned)
        if self._x_app()._is_pack(variant):
            pack = self._find_pack(variant, directory)
            if version != pack.minecraft_version:
                raise InstanceError("This modpack changed. Select it again beside Play.")
            return Source(directory, pack.directory, pack.name, version, pack.loader, False, pack.loader_version)
        if variant not in ("vanilla", "fabric", "optimized"):
            raise InstanceError("Select a version beside Play first.")
        version = instances.checked_version(version)
        folder = installer.variant_instance(version, variant, directory)
        kind = "vanilla" if variant == "vanilla" else "fabric"
        pinned = None
        if pin and kind == "fabric":
            profile = (self._x_app()._installed_fabric_profile(version, directory)
                       if variant == "fabric" else preflight.find_profile_id(version, variant, directory))
            if profile:
                pinned = preflight.loader_version(profile, directory)
        return Source(directory, folder, f"{variant.title()} {version}", version, kind, True, pinned)

    def get_instance_info(self, version: str, variant: str) -> dict:
        """A local snapshot. No game installation, network requests or account access."""
        directory, generation = self._folder_snapshot()
        try:
            source = self._instance_source(directory, version, variant)
            data = self._x_data_dir()
            settings = profiles.settings(data, directory, version, variant)
            packs = {group: instances.packs(source, group) for group in instances.PACK_TYPES}
            recent = profiles.recent(data, directory)
            pack = self._find_pack(variant, directory) if self._x_app()._is_pack(variant) else None
            if generation != self._folder_snapshot()[1]:
                return {"ok": False, "error": "The game folder changed. Open Instances again."}
            return {
                "ok": True, "name": source.name, "version": version, "variant": variant,
                "named": instances.is_named(variant), "shared": source.shared, "loader": source.loader,
                "settings": settings, "packs": packs, "recent": recent, "settingsUndo": settingscopy.can_undo(source),
                "modpack": {"version": pack.pack_version, "online": bool(pack.project_id)} if pack else None,
                "running": self._shared_data_running(directory) if source.shared else self._instance_running(source.folder),
            }
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            LOG.exception("Could not read the selected instance.")
            return {"ok": False, "error": IO_MESSAGE}

    def loader_choices(self, version: str) -> dict:
        """Ask which mod loaders have a version for this Minecraft. Pushed as instances.onLoaders."""
        try:
            version = instances.checked_version(version)
        except InstanceError as exc:
            return {"ok": False, "error": str(exc)}
        return self._spawn("maestro-loader-choices", self._loader_choices_worker, version)

    def _loader_choices_worker(self, version: str) -> None:
        try:
            found, error = loaders.supporting(version), ""
        except Exception as exc:  # noqa: BLE001 -- offline, or a site that is down
            found, error = ["fabric"], f"Couldn't ask which mod loaders exist for {version}. {net.explain(exc)}"
        self._push("instances", "onLoaders", {
            "version": version, "loaders": [[kind, loaders.label(kind)] for kind in found], "error": error,
        })

    def instance_action(
        self, action: str, version: str, variant: str, name: str = "", loader: str = "", settings: Optional[dict] = None,
    ) -> dict:
        """Jobs may copy a large library. Notify the panel even on failure.

        ``settings`` is for "create": {version, variant, items} of the instance to copy settings from.
        """
        if action not in ("create", "duplicate", "rename", "export", "backup", "delete"):
            return {"ok": False, "error": "Choose an instance action and try again."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job(
            "maestro-instance", self._instance_worker, self._directory, action, version, variant, name, loader, settings,
        )

    def _instance_worker(
        self, directory: Path, action: str, version: str, variant: str, name: str, loader: str, settings: Optional[dict],
    ) -> None:
        try:
            self._status({
                "create": "Creating a new instance…", "duplicate": "Copying mods and packs…",
                "rename": "Saving the instance name…", "export": "Exporting mods and packs…",
                "backup": "Looking for worlds…", "delete": "Moving to the Recycle Bin…",
            }[action])
            result = self._run_instance_action(directory, action, version, variant, name, loader, settings)
        except (InstanceError, LaunchError) as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception:
            LOG.exception("Instance action failed: %s", action)
            result = {"ok": False, "error": IO_MESSAGE}
        self._push("instances", "onComplete", {**result, "action": action, "directory": str(directory)})
        if result["ok"]:
            self._result(result["message"])
        else:
            self._failed(result["error"])

    def _run_instance_action(
        self, directory: Path, action: str, version: str, variant: str, name: str, loader: str, settings: Optional[dict],
    ) -> dict:
        if action == "create":
            fill = None
            if settings:
                other, items = self._settings_source(directory, settings), settings.get("items")
                fill = lambda folder: settingscopy.gather(other, items, folder)  # noqa: E731
            item = instances.create(directory, name, version, loader, fill=fill)
            return {"ok": True, "entry": item.entry(), "message": f"{item.name} is ready to select."}
        source = self._instance_source(directory, version, variant, pin=action in ("duplicate", "export"))
        if self._instance_running(source.folder) or (source.shared and self._shared_data_running(directory)):
            raise InstanceError("Close Minecraft first, then try this instance action again.")
        if action in ("duplicate", "export") and badmod.active(source.folder):
            raise InstanceError(badmod.BUSY)
        if action == "delete":
            return self._delete_instance(directory, source, version, variant)
        if action == "rename":
            item = instances.rename(directory, variant, name)
            return {"ok": True, "entry": item.entry(), "message": f"Renamed to {item.name}."}
        if action == "duplicate":
            item = instances.create(directory, name, version, source.loader, source)
            return {"ok": True, "entry": item.entry(), "message": f"Created {item.name} with its own files."}
        if action == "export":
            path = instances.export_pack(source)
            self._show_instance_file(path)
            return {"ok": True, "message": "Private .mrpack saved in maestro-exports."}
        if action != "backup":
            raise InstanceError("Choose an instance action and try again.")
        folders = (backups.shared_saves(directory, source.folder) if source.shared
                   else [source.content("saves")])
        saved = []
        for saves in folders:
            names = backups.world_names(directory, saves)
            if names:
                saved.append(backups.save(directory, saves, names, on_progress=self._reporter()))
        if not saved:
            raise InstanceError("There are no worlds to back up here yet. Pick another instance.")
        self._show_instance_file(saved[-1])
        return {"ok": True, "message": "Worlds backed up and verified in maestro-backups."}

    def instance_contents(self, version: str, variant: str) -> dict:
        """What Delete would take, for the question before it."""
        directory = self._x_game_dir()
        try:
            source = self._instance_source(directory, version, variant)
            found = removal.contents(source)
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Could not read what is in the instance.")
            return {"ok": False, "error": IO_MESSAGE}
        return {"ok": True, "worlds": list(found.worlds), "mods": found.mods, "size": found.size}

    def _delete_instance(self, directory: Path, source: Source, version: str, variant: str) -> dict:
        removal.delete(source)
        # The files are gone. What is left are notes about them, and a note must not turn this into a failure.
        try:
            profiles.forget(self._x_data_dir(), directory, version, variant)
        except (InstanceError, OSError):
            LOG.warning("Could not clean up the settings of a deleted instance.", exc_info=True)
        if not source.shared:
            # There is no built-in Forge, NeoForge or Quilt.
            self._move_servers(variant, version, "fabric" if source.loader == "fabric" else "vanilla")
        kept = " Your shared worlds and packs are still there." if source.shared else ""
        return {"ok": True, "deleted": not source.shared, "message": f"{source.name} is in the Recycle Bin.{kept}"}

    def _move_servers(self, variant: str, version: str, to: str) -> None:
        try:
            for entry in servers.load_servers(self._x_data_dir()):
                if entry.variant == variant and (entry.version, entry.variant) != (version, to):
                    servers.update_server(self._x_data_dir(), entry.id, version=version, variant=to)
        except (servers.ServerError, OSError):
            LOG.warning("Could not change the instance of saved servers.", exc_info=True)

    # -- pictures and shortcuts ---------------------------------------------------

    def _with_icon(self, entry: dict, folder: Path) -> dict:
        return {**entry, "icon": self._x_app()._png_data_url(icons.read(folder))}

    def instance_icon(self, version: str, variant: str, remove: bool = False) -> dict:
        """Choose a picture for the instance, or take it away. The file comes from the picker, not the page."""
        directory = self._x_game_dir()
        try:
            source = self._instance_source(directory, version, variant)
            if remove is True:
                icons.clear(source)
                return {"ok": True}
            if self._window is None:
                raise InstanceError("Wait for the launcher to open, then try again.")
            picked = self._window.create_file_dialog(
                webview.FileDialog.OPEN, allow_multiple=False, file_types=(self._x_app().LANGUAGE.text("Pictures (*.png;*.jpg;*.jpeg)"),),
            )
            if not picked:
                return {"ok": False, "cancelled": True}
            icons.save(source, Path(picked[0]))
            return self._with_icon({"ok": True}, source.folder)
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Changing an instance picture failed")
            return {"ok": False, "error": IO_MESSAGE}

    def instance_shortcut(self, version: str, variant: str) -> dict:
        """A Desktop shortcut that opens the launcher and plays this instance."""
        try:
            source = self._instance_source(self._x_game_dir(), version, variant)
            path = shortcut.create(source.name, variant, source.folder / icons.SHORTCUT_NAME)
            return {"ok": True, "message": f"{path.stem} is on your Desktop."}
        except (InstanceError, LaunchError, shortcut.ShortcutError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001
            LOG.exception("Creating a desktop shortcut failed")
            return {"ok": False, "error": IO_MESSAGE}

    def _second_start(self, instance: Optional[str]) -> None:
        """The launcher was started again while it is open."""
        if self._window is not None:
            self._x_app()._bring_forward(self._window)
        if instance:
            self._launch_request = instance
            self._push("instances", "onLaunchRequest", {})

    def take_launch_request(self) -> dict:
        """What a shortcut asked for, once: the entry to select and play."""
        wanted, self._launch_request = self._launch_request, None
        if not wanted:
            return {"ok": True}
        directory = self._x_game_dir()
        try:
            if instances.is_named(wanted):
                item = instances.get(directory, wanted)
                return {"ok": True, "entry": self._with_icon(item.entry(), item.directory)}
            pack = self._find_pack(wanted, directory)
            return {"ok": True, "entry": self._with_icon(self._pack_entry(pack), pack.directory)}
        except (InstanceError, LaunchError, OSError):
            return {"ok": False, "error": "The instance of this shortcut is not in the current game folder any more."}

    # -- the same mods for a friend ---------------------------------------------

    def mods_share(self, version: str, variant: str) -> dict:
        """The mods of an instance as text, and how many there are. Asks Modrinth which they are."""
        try:
            source = self._instance_source(self._x_game_dir(), version, variant, pin=True)
            mods, left_out = modshare.collect(source.folder, source.version, source.loader, source.pinned or "")
            count = len(mods.versions)
            message = f"{count} mod{'' if count == 1 else 's'}"
            if left_out:
                message += f". Not on Modrinth, so left out: {', '.join(left_out[:5])}" + (f" and {len(left_out) - 5} more" if len(left_out) > 5 else "")
            return {"ok": True, "code": modshare.write(mods), "message": message}
        except (InstanceError, LaunchError, modshare.ShareError, modmanager.ModManagerError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Listing the mods to share failed")
            return {"ok": False, "error": IO_MESSAGE}

    def mods_copy_list(self, version: str, variant: str) -> dict:
        listed = self.mods_share(version, variant)
        if listed["ok"] and not self._x_app().copy_text_to_clipboard(listed["code"]):
            return {"ok": False, "error": "Another program is using the clipboard. Try again."}
        return listed

    # -- updating an imported modpack ---------------------------------------------

    def _pack_to_update(self, version: str, variant: str) -> mrpack.PackInstance:
        if not self._x_app()._is_pack(variant):
            raise InstanceError("Select a modpack beside Play first.")
        directory = self._x_game_dir()
        self._instance_source(directory, version, variant)  # still the same pack and version
        return self._find_pack(variant, directory)

    def pack_versions(self, version: str, variant: str) -> dict:
        """Ask Modrinth for newer versions of this pack. They arrive as instances.onPackVersions."""
        try:
            pack = self._pack_to_update(version, variant)
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        return self._spawn("maestro-pack-versions", self._pack_versions_worker, pack, variant)

    def _pack_versions_worker(self, pack: mrpack.PackInstance, variant: str) -> None:
        try:
            versions = packupdate.newer_versions(pack)
        except Exception as exc:  # noqa: BLE001 -- PackError says it in plain words
            if not isinstance(exc, mrpack.PackError):
                LOG.exception("Looking for modpack updates failed")
                exc = mrpack.PackError("Could not look for updates. Try again in a moment.")
            self._push("instances", "onPackVersions", {"variant": variant, "versions": [], "error": str(exc)})
            return
        self._pack_choices = {item.version_id: item for item in versions}
        self._push("instances", "onPackVersions", {"variant": variant, "versions": [{
            "id": item.version_id,
            "label": f"{item.version_number} · Minecraft {', '.join(item.game_versions[:3])}"
                     + ("" if item.version_type == "release" else f" · {item.version_type}"),
        } for item in versions]})

    def pack_update(self, version: str, variant: str, version_id: str = "") -> dict:
        """Update the pack to one of the versions just listed, or with no ID to a file picked here."""
        try:
            pack = self._pack_to_update(version, variant)
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        wanted = getattr(self, "_pack_choices", {}).get(version_id) if version_id else None
        file: Optional[Path] = None
        if version_id and (wanted is None or wanted.project_id != pack.project_id):
            return {"ok": False, "error": "Look for updates again, then press Update."}
        if not version_id:
            picked = self.packs_pick_file()
            if not picked.get("ok"):
                return picked
            file = Path(picked["path"])
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        self._x_pack_cancel = cancel = threading.Event()
        return self._start_job("maestro-pack-update", self._pack_update_worker, pack, variant, wanted, file, cancel,
                               finish=self._x_finish_pack)

    def _pack_update_worker(
        self, pack: mrpack.PackInstance, variant: str, wanted: Optional[mrpack.PackVersion], file: Optional[Path],
        cancel: threading.Event,
    ) -> None:
        directory = self._x_game_dir()
        try:
            if self._instance_running(pack.directory):
                raise InstanceError("Close Minecraft first, then update the modpack.")
            if badmod.active(pack.directory):
                raise InstanceError(badmod.BUSY)
            self._status(f"Updating {pack.name}…")
            progress = self._reporter()
            with tempfile.TemporaryDirectory(prefix="maestro-pack-", ignore_cleanup_errors=True) as work:
                if wanted:
                    file = mrpack.download_pack_version(wanted, work, on_progress=progress, cancel_event=cancel)
                report = packupdate.update_pack(
                    pack, file, directory, on_progress=progress, cancel_event=cancel,
                    version_id=wanted.version_id if wanted else None,
                )
        except mrpack.PackCancelled:
            result = {"ok": False, "error": "Update cancelled. The modpack is as it was."}
        except (InstanceError, mrpack.PackError) as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Updating a modpack failed")
            result = {"ok": False, "error": IO_MESSAGE}
        else:
            now = report.pack.minecraft_version
            if now != pack.minecraft_version:
                try:
                    profiles.move(self._x_data_dir(), directory, pack.minecraft_version, now, variant)
                except (InstanceError, OSError):
                    LOG.warning("Could not take the settings of a modpack along.", exc_info=True)
                self._move_servers(variant, now, variant)
            text = f"{report.pack.name} is now version {report.pack.pack_version}."
            if report.kept:
                text += f" Kept {len(report.kept)} settings file{'s' if len(report.kept) > 1 else ''} you had changed."
            if report.replaced:
                text += f" The pack now brings its own {', '.join(report.replaced)}."
            result = {"ok": True, "message": text, "entry": self._pack_entry(report.pack)}
        self._push("instances", "onComplete", {**result, "action": "pack", "directory": str(directory)})
        (self._result if result["ok"] else self._failed)(result.get("message") or result["error"])

    def _show_instance_file(self, path: Path) -> None:
        try:
            self._x_app()._reveal_in_explorer(path)
        except OSError:
            LOG.warning("Could not show the completed file in Explorer.")

    def open_instance_data(self, version: str, variant: str, group: str) -> dict:
        """Open an existing location, never a path sent by the page."""
        directory = self._x_game_dir()
        try:
            source = self._instance_source(directory, version, variant)
            if group == "backups":
                folder = instances.checked_path(directory, directory / backups.FOLDER)
            elif group == "instance":
                folder = source.folder
            elif group in instances.PACK_TYPES:
                folder = source.content(group)
            else:
                raise InstanceError("Pick a folder from Instances.")
            if not folder.is_dir():
                raise InstanceError("That folder is empty. Add content or make your first backup, then try again.")
            self._x_app()._open_path(folder)
            return {"ok": True}
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except OSError:
            return {"ok": False, "error": IO_MESSAGE}

    def set_instance_memory(self, version: str, variant: str, memory_mb: int) -> dict:
        return self._instance_edit(version, variant, "memory", memory=memory_mb)

    def set_instance_window(self, version: str, variant: str, opens: str) -> dict:
        """"" as in the game, "fullscreen", or a size such as "1280x720"."""
        return self._instance_edit(version, variant, "window", name=opens)

    def set_instance_java_options(self, version: str, variant: str, options: str, memory_mb: int) -> dict:
        """Saved only if Java starts with them; ``untried`` when there is no Java to ask yet. ``memory_mb`` is the page's own slider."""
        return self._instance_edit(version, variant, "javaOptions", name=options, memory=memory_mb)

    def choose_instance_java(self, version: str, variant: str, reset: bool = False) -> dict:
        return self._instance_edit(version, variant, "java", reset=reset)

    def toggle_instance_pack(
        self, version: str, variant: str, group: str, name: str, enabled: bool,
    ) -> dict:
        return self._instance_edit(version, variant, "pack", group=group, name=name, enabled=enabled)

    def _instance_edit(
        self, version: str, variant: str, kind: str, *, memory: int = 0, reset: bool = False,
        group: str = "", name: str = "", enabled: bool = False,
    ) -> dict:
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            game = self._directory
            source = self._instance_source(game, version, variant)
            if kind == "pack":
                if self._instance_running(source.folder) or (source.shared and self._shared_data_running(game)):
                    raise InstanceError("Close Minecraft before moving packs.")
                instances.toggle_pack(source, group, name, enabled)
            elif kind == "memory":
                profiles.set_memory(self._x_data_dir(), game, version, variant, memory)
            elif kind == "window":
                profiles.set_window(self._x_data_dir(), game, version, variant, name)
            elif kind == "javaOptions":
                options = gameoptions.java_options(name)
                prefs = profiles.settings(self._x_data_dir(), game, version, variant)
                java = prefs["java"] or installer.find_java_executable(game, source.version)
                amount = prefs["memoryMb"] or memory
                if type(amount) is not int or not launch.MINIMUM_MEMORY_MB <= amount <= profiles.MAX_MEMORY_MB:
                    amount = launch.DEFAULT_MEMORY_MB
                there = bool(java) and Path(java).is_file()
                if options and there:
                    gameoptions.try_java_options(java, options, amount)
                profiles.set_java_options(self._x_data_dir(), game, version, variant, name)
                if options and not there:
                    return {"ok": True, "untried": True}
            elif kind == "java":
                selected: Optional[str] = None
                if reset is not True:
                    if self._window is None:
                        raise InstanceError("Wait for the launcher to open, then try again.")
                    picked = self._window.create_file_dialog(
                        webview.FileDialog.OPEN, allow_multiple=False, file_types=("Java (*.exe)",),
                    )
                    if not picked:
                        return {"ok": False, "cancelled": True}
                    selected = str(picked[0])
                    if not dialogs.confirm(self._window, "Use this Java runtime?",
                                           f"Only choose a Java installation you trust.\n\n{selected}\n\n"
                                           "Use it when launching this instance?"):
                        return {"ok": False, "cancelled": True}
                profiles.set_java(self._x_data_dir(), game, version, variant, selected)
            return {"ok": True}
        except (InstanceError, LaunchError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            LOG.exception("Could not save an instance change.")
            return {"ok": False, "error": IO_MESSAGE}
        finally:
            self._release()
