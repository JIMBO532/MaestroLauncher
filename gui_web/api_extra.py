"""Mods, modpacks and servers for the page (mixed into gui_web.app.Api).

Three features, same shape as everything else on ``Api``: a call from the
page returns a plain dict at once, anything that waits on the network or the
disk for long runs on a daemon thread, and the answer comes back through
``self._push`` into ``window.__maestro.<channel>``. The channels used here are
``modManager``, ``packImport`` and ``serverList`` (see gui_web/web/extra.js).

* Mod manager: the mods of the instance the version selector points at --
  list (with Modrinth names and icons when it can be reached), enable/disable,
  delete to the Recycle Bin, check for updates, update all. Anything that
  changes files is refused while the game using that instance is running.
* Modpack import: a .mrpack file (picked, dropped or pasted as a path) or a
  Modrinth link/slug, previewed, then installed as its own instance.
* Servers: the saved-server list in the launcher's data folder, live pings,
  import from Minecraft's servers.dat files, and Join, which hands the server
  to ``play(..., join=...)``.

Nothing here talks to ``minecraft_launcher_lib`` or the network directly --
that is all ``core.modmanager``, ``core.mrpack`` and ``core.servers``.
"""

from __future__ import annotations

import inspect
import logging
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

from core import badmod, installer, instances, loaders, modmanager, modshare, modundo, mrpack, servers
from core.friends import clean_nickname
from core.installer import Progress

# A child of the launcher's "maestro" logger, so it lands in launcher.log.
LOG = logging.getLogger("maestro.extra")

MOD_LOADER = "fabric"
PACK_PREFIX = "pack:"
VARIANT_NAMES = {"fabric": "Fabric", "optimized": "Fabric · Optimized", "vanilla": "Vanilla"}

BUSY_MESSAGE = "Something else is still running. Wait for it to finish, then try again."
RUNNING_MESSAGE = (
    "Close Minecraft first -- mods can't be changed while the game using them is "
    "running. Then try again."
)
VANILLA_MESSAGE = (
    "Vanilla Minecraft doesn't load mods. Pick Fabric or Fabric · Optimized beside "
    "Play to see and manage mods."
)
OFFLINE_MODS_MESSAGE = (
    "Couldn't reach Modrinth, so mod names and updates aren't available right now. "
    "Check your internet connection and press Refresh."
)
UNEXPECTED = "Something unexpected went wrong ({detail}). Details are in launcher.log."
FAVICON_PREFIX = "data:image/png;base64,"


class _Refusal(Exception):
    """A request the page made that can't go ahead; the message is for the player."""


class ExtraApi:
    """Mods, modpacks and servers. Mixed into ``Api``; uses its helpers
    (``_push``, ``_claim``/``_release``, ``_status``/``_result``/``_failed``,
    ``_confirm``, ``_folder_snapshot``, ``_reporter``, ``_window``, ``_game``)."""

    # Class-level defaults so nothing depends on Api.__init__ calling ours.
    _x_lock = threading.Lock()
    _x_mods_generation = 0
    _x_mods_cancel: Optional[threading.Event] = None
    _x_mods_checking = False
    _x_pack_generation = 0
    _x_pack_cancel: Optional[threading.Event] = None
    _x_pack_choices: dict = {}
    _x_pack_source: Optional[mrpack.PackSource] = None
    _x_ping_generation = 0

    # -- shared helpers ---------------------------------------------------------

    def _x_app(self):
        """The module ``Api`` lives in (gui_web.app, or __main__ when run directly)."""
        return sys.modules[type(self).__module__]

    def _x_data_dir(self) -> Path:
        return Path(self._x_app().data_dir())

    def _x_game_dir(self) -> Path:
        directory, _generation = self._folder_snapshot()
        return Path(directory)

    def _x_busy(self) -> bool:
        return bool(getattr(self, "_busy", False))

    def _x_game_running_in(self, instance: Path) -> bool:
        """True while a game that uses ``instance`` is running.

        Prefers Api's own per-instance check; without it, any running game
        counts, which refuses too much rather than too little.
        """
        check = getattr(self, "_instance_running", None)
        if callable(check):
            try:
                return bool(check(instance))
            except Exception:  # noqa: BLE001 -- fall back to the coarse check below
                LOG.exception("Checking whether %s is in use failed", instance)
        game = getattr(self, "_game", None)
        try:
            return game is not None and bool(game.is_running())
        except Exception:  # noqa: BLE001 -- unknown means "assume it is running"
            LOG.exception("Checking whether the game is running failed")
            return True

    def _x_progress(self, channel: str, key: str = ""):
        """A progress callback that feeds both our panel and the shared bar,
        rate-limited the same way Api._reporter() is. ``key`` says which instance
        it is about, for a panel that can show another one."""

        def emit(progress: Progress) -> None:
            payload = progress.to_dict()
            self._push(channel, "onProgress", {**payload, "key": key})
            self._push("job", "onProgress", payload)

        throttle = getattr(self._x_app(), "_Throttle", None)
        return throttle(emit) if callable(throttle) else emit

    @staticmethod
    def _x_variant_label(version: str, variant: str, packs: dict) -> str:
        if instances.is_named(variant):
            item = packs.get(variant)
            return item.entry()["label"] if item else "Instance (not installed)"
        if variant.startswith(PACK_PREFIX):
            pack = packs.get(variant[len(PACK_PREFIX):])
            if pack is None:
                return "Modpack (not installed)"
            return f"{pack.name} (modpack, Minecraft {pack.minecraft_version})"
        return f"{VARIANT_NAMES.get(variant, variant)} {version}"

    def _x_installed_packs(self, directory: Path) -> dict:
        try:
            return {pack.directory.name: pack for pack in mrpack.list_packs(directory)}
        except Exception:  # noqa: BLE001 -- a broken pack folder must not hide the rest
            LOG.exception("Listing installed modpacks in %s failed", directory)
            return {}

    def _x_resolve_instance(self, version: str, variant: str, directory: Path) -> dict:
        """Where a version + variant keeps its mods, and the Minecraft version
        to check updates against. Raises _Refusal with a message to show."""
        variant = (variant or "").strip()
        version = (version or "").strip()
        if not variant:
            raise _Refusal("Pick a version beside Play first.")
        if instances.is_named(variant):
            try:
                item = instances.get(directory, variant)
                if item.version != version:
                    raise _Refusal("This instance changed. Select it again beside Play.")
                if item.loader == "vanilla":
                    raise _Refusal(VANILLA_MESSAGE)
                instances.checked_path(directory, item.directory / "mods")
            except instances.InstanceError as exc:
                raise _Refusal(str(exc)) from exc
            return {"instance": item.directory, "minecraft": item.version, "title": item.name,
                    "loader": item.loader}
        if variant.startswith(PACK_PREFIX):
            folder = variant[len(PACK_PREFIX):]
            if (
                not folder
                or folder != Path(folder).name
                or folder in (".", "..")
                or not folder.startswith(mrpack.PACK_DIR_PREFIX)
            ):
                raise _Refusal("That modpack isn't installed. Pick another version beside Play.")
            instance = directory / installer.INSTANCES_DIRNAME / folder
            pack = mrpack.read_pack_instance(instance)
            if pack is None:
                raise _Refusal(
                    "That modpack isn't installed any more. Pick another version beside Play."
                )
            return {
                "instance": instance,
                "minecraft": pack.minecraft_version,
                "title": f"{pack.name} (modpack)",
                "loader": MOD_LOADER if pack.loader == "vanilla" else pack.loader,
            }
        if variant == "vanilla":
            raise _Refusal(VANILLA_MESSAGE)
        if variant not in ("fabric", "optimized"):
            raise _Refusal(f"Unknown version type “{variant}”. Pick a version beside Play.")
        if not version:
            raise _Refusal("Pick a version beside Play first.")
        return {
            "instance": installer.variant_instance(version, variant, directory),
            "minecraft": version,
            "title": f"{VARIANT_NAMES[variant]} {version}",
            "loader": MOD_LOADER,
        }

    def extra_selection(self) -> dict:
        """The version + variant the page last told Python about. Only a
        fallback for when window.Maestro.selection() is not available."""
        return {
            "ok": True,
            "version": getattr(self, "_selected_version", None),
            "variant": getattr(self, "_selected_variant", None),
        }

    def extra_version_choices(self) -> dict:
        """Installed versions and modpacks, for the server editor's picker.

        Read from disk only, so it is quick and works offline. The page adds
        the version selected beside Play if it is not installed yet.
        """
        directory = self._x_game_dir()
        choices: list[dict] = []
        classify = getattr(self._x_app(), "_classify_installed", None)
        try:
            if callable(classify):
                classified = classify(directory)
            else:
                classified = {
                    v: {"vanilla": True} for v in installer.installed_versions(directory)
                }
        except Exception as exc:  # noqa: BLE001 -- e.g. a malformed profile
            LOG.exception("Listing installed versions in %s failed", directory)
            return {"ok": False, "error": f"Couldn't read the installed versions: {exc}"}
        for version, flags in classified.items():
            for variant in ("fabric", "optimized", "vanilla"):
                if flags.get(variant):
                    choices.append(
                        {
                            "version": version,
                            "variant": variant,
                            "label": f"{VARIANT_NAMES[variant]} {version}",
                        }
                    )
        for folder, pack in self._x_installed_packs(directory).items():
            choices.append(
                {
                    "version": pack.minecraft_version,
                    "variant": PACK_PREFIX + folder,
                    "label": f"{pack.name} (modpack, Minecraft {pack.minecraft_version})",
                }
            )
        choices.extend(item.entry() for item in instances.list_instances(directory))
        return {"ok": True, "choices": choices}

    # -- mod manager ------------------------------------------------------------

    def mods_list(self, version: str, variant: str) -> dict:
        """Kick off listing the selected instance's mods. Answers arrive as
        modManager.onList / modManager.onError, tagged with ``key``."""
        key = f"{version}|{variant}"
        with self._x_lock:
            self._x_mods_generation += 1
            generation = self._x_mods_generation
        result = self._spawn("maestro-mods-list", self._x_mods_list_worker, *self._folder_snapshot(), version, variant, key, generation)
        result["key"] = key
        return result

    def _x_mods_list_worker(self, directory: Path, folder: int, version: str, variant: str, key: str, generation: int) -> None:
        def current() -> bool:
            # The buttons in the list act on the current folder.
            return generation == self._x_mods_generation and folder == self._folder_snapshot()[1]

        try:
            target = self._x_resolve_instance(version, variant, directory)
        except _Refusal as exc:
            if current():
                self._push("modManager", "onError", {"key": key, "message": str(exc), "vanilla": variant == "vanilla"})
            return
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Resolving the instance for %s/%s failed", version, variant)
            if current():
                self._push("modManager", "onError", {"key": key, "message": UNEXPECTED.format(detail=exc)})
            return
        if not variant.startswith(PACK_PREFIX):
            migrate = getattr(self, "_migrate_for", None)
            if callable(migrate):
                migrate(version, directory)
        instance: Path = target["instance"]
        try:
            found = modmanager.list_mods(instance, identify=True)
        except modmanager.ModManagerError as exc:
            if current():
                self._push("modManager", "onError", {"key": key, "message": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Listing mods in %s failed", instance)
            if current():
                self._push("modManager", "onError", {"key": key, "message": UNEXPECTED.format(detail=exc)})
            return
        offline = bool(found) and modmanager.modrinth_unreachable(found)
        payload = {
            "key": key,
            "title": target["title"],
            "instance": str(instance),
            "minecraftVersion": target["minecraft"],
            "offline": offline,
            "offlineMessage": OFFLINE_MODS_MESSAGE if offline else "",
            "running": self._x_game_running_in(instance),
            "badmod": badmod.active(instance),
            "undo": len(undo.mods) if (undo := modundo.last_update(instance)) else 0,
            "mods": [
                {
                    "fileName": mod.file_name,
                    "enabled": mod.enabled,
                    "name": mod.display_name,
                    "version": mod.modrinth_version_number or mod.version or "",
                    "iconUrl": mod.icon_data_url or mod.project_icon_url or "",
                    "modrinth": mod.identified,
                    "projectTitle": mod.project_title or "",
                }
                for mod in found
            ],
        }
        if current():
            self._push("modManager", "onList", payload)

    def _x_mod_target(self, version: str, variant: str) -> Path:
        """The instance for a file-changing action, after the refusals."""
        target = self._x_resolve_instance(version, variant, self._x_game_dir())
        instance: Path = target["instance"]
        if self._x_game_running_in(instance):
            raise _Refusal(RUNNING_MESSAGE)
        if badmod.active(instance):
            raise _Refusal(badmod.BUSY)
        return instance

    def mods_set_enabled(self, version: str, variant: str, file_name: str, enabled: bool) -> dict:
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            instance = self._x_mod_target(version, variant)
            new_name = modmanager.set_enabled(instance, str(file_name), bool(enabled))
        except _Refusal as exc:
            return {"ok": False, "error": str(exc)}
        except modmanager.ModManagerError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Switching %s %s failed", file_name, "on" if enabled else "off")
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        finally:
            self._release()
        LOG.info("Mod %s %s (%s)", file_name, "enabled" if enabled else "disabled", instance)
        return {"ok": True, "fileName": new_name}

    def mods_delete(self, version: str, variant: str, file_name: str, display_name: str = "") -> dict:
        if self._x_busy():
            return {"ok": False, "error": BUSY_MESSAGE}
        name = display_name or file_name
        try:
            instance = self._x_mod_target(version, variant)
        except _Refusal as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Preparing to delete %s failed", file_name)
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        if not self._confirm(
            "Delete mod",
            f"Delete {name}?\n\nThe file ({file_name}) goes to the Recycle Bin, "
            "so you can restore it from there if you change your mind.",
            needed=True,
        ):
            return {"ok": False, "cancelled": True}
        # Asked again: the game (or a repair / update of this instance) may
        # have been started while the box was open.
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            if instance != self._x_mod_target(version, variant):
                return {"ok": False, "error": "The game folder changed. Reopen Mods and try again."}
            recycled = modmanager.delete_mod(instance, str(file_name))
        except _Refusal as exc:
            return {"ok": False, "error": str(exc)}
        except modmanager.ModManagerError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Deleting %s failed", file_name)
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        finally:
            self._release()
        LOG.info("Mod %s deleted from %s (recycled=%s)", file_name, instance, recycled)
        return {"ok": True, "recycled": recycled}

    def mods_check_updates(self, version: str, variant: str, prerelease: bool = False) -> dict:
        """``prerelease`` is the panel's "Include beta versions" switch."""
        key = f"{version}|{variant}"
        directory, folder = self._folder_snapshot()
        try:
            target = self._x_resolve_instance(version, variant, directory)
        except _Refusal as exc:
            return {"ok": False, "error": str(exc)}
        with self._x_lock:
            if self._x_mods_checking:
                return {"ok": False, "error": "Already checking for updates."}
            self._x_mods_checking = True
        result = self._spawn("maestro-mods-check", self._x_check_updates_worker, target, key, folder, prerelease is True)
        if not result["ok"]:
            with self._x_lock:
                self._x_mods_checking = False
        result["key"] = key
        return result

    def _x_check_updates_worker(self, target: dict, key: str, folder: int, prerelease: bool = False) -> None:
        def send(event: str, payload: dict) -> None:  # Not to a folder that was opened meanwhile.
            self._while_current(folder, lambda: self._push("modManager", event, {"key": key, **payload}))

        try:
            updates = modmanager.check_updates(
                target["instance"], target["minecraft"], target["loader"], allow_prerelease=prerelease,
            )
        except modmanager.ModManagerUnavailable as exc:
            message = f"Couldn't check for updates. {exc}"
            send("onUpdatesError", {"message": message})
            return
        except modmanager.ModManagerError as exc:
            send("onUpdatesError", {"message": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Checking mod updates in %s failed", target["instance"])
            send("onUpdatesError", {"message": UNEXPECTED.format(detail=exc)})
            return
        finally:
            with self._x_lock:
                self._x_mods_checking = False
        available = [
            {"fileName": u.file_name, "newVersion": u.new_version_number or "", "newFileName": u.new_file_name or ""}
            for u in updates
            if u.status == modmanager.UPDATE_AVAILABLE
        ]
        send(
            "onUpdates",
            {
                "available": available,
                "upToDate": sum(1 for u in updates if u.status == modmanager.UP_TO_DATE),
                "untracked": sum(1 for u in updates if u.status == modmanager.UNTRACKED),
            },
        )

    def mods_update_all(self, version: str, variant: str, prerelease: bool = False) -> dict:
        key = f"{version}|{variant}"
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        try:
            target = self._x_resolve_instance(version, variant, self._x_game_dir())
            if self._x_game_running_in(target["instance"]):
                raise _Refusal(RUNNING_MESSAGE)
            if badmod.active(target["instance"]):
                raise _Refusal(badmod.BUSY)
        except _Refusal as exc:
            self._release()
            return {"ok": False, "error": str(exc)}
        except Exception:
            self._release()
            LOG.exception("Could not resolve the mod update target")
            return {"ok": False, "error": "Could not read the instance. Check the game folder and try again."}
        cancel = threading.Event()
        self._x_mods_cancel = cancel
        result = self._start_job(
            "maestro-mods-update", self._x_update_all_worker, target, key, cancel, prerelease is True,
            finish=self._x_finish_update,
        )
        result["key"] = key
        return result

    def _x_finish_update(self) -> None:
        self._x_mods_cancel = None

    def _x_update_all_worker(
        self, target: dict, key: str, cancel: threading.Event, prerelease: bool = False,
    ) -> None:
        self._status(f"Updating mods for {target['title']}...")
        try:
            summary = modmanager.update_all(
                target["instance"],
                target["minecraft"],
                target["loader"],
                on_progress=self._x_progress("modManager", key),
                cancel_event=cancel,
                allow_prerelease=prerelease,
            )
        except modmanager.ModManagerCancelled:
            summary = modmanager.UpdateSummary(cancelled=True)
        except modmanager.ModManagerUnavailable as exc:
            message = f"Nothing was updated. {exc}"
            self._push("modManager", "onUpdateFailed", {"key": key, "message": message})
            self._failed(message)
            return
        except modmanager.ModManagerError as exc:
            self._push("modManager", "onUpdateFailed", {"key": key, "message": str(exc)})
            self._failed(f"Updating mods failed: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Updating mods in %s failed", target["instance"])
            message = UNEXPECTED.format(detail=exc)
            self._push("modManager", "onUpdateFailed", {"key": key, "message": message})
            self._failed(message)
            return
        text = self._x_describe_summary(summary)
        self._push(
            "modManager",
            "onUpdateDone",
            {
                "key": key,
                "text": text,
                "cancelled": summary.cancelled,
                "updated": [f"{old} → {new}" for old, new in summary.updated],
                "upToDate": list(summary.up_to_date),
                "skipped": list(summary.skipped),
                "failed": [f"{name}: {why}" for name, why in summary.failed],
            },
        )
        if summary.failed:
            self._failed(text)
        else:
            self._result(text)

    @staticmethod
    def _x_describe_summary(summary: modmanager.UpdateSummary) -> str:
        parts = [
            f"{len(summary.updated)} updated",
            f"{len(summary.up_to_date)} up to date",
            f"{len(summary.skipped)} skipped (not from Modrinth)",
        ]
        if summary.failed:
            parts.append(f"{len(summary.failed)} failed")
        text = ", ".join(parts) + "."
        if summary.cancelled:
            text = "Update cancelled; mods not reached yet were left as they were. " + text
        if summary.failed:
            text += " Press Update all to try the failed ones again."
        return text

    def mods_cancel(self) -> dict:
        cancel = self._x_mods_cancel
        if cancel is None:
            return {"ok": False, "error": "Nothing to cancel."}
        cancel.set()
        return {"ok": True}

    # -- modpack import ----------------------------------------------------------

    def packs_pick_file(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "The launcher window isn't ready yet. Try again in a moment."}
        import webview

        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=(self._x_app().LANGUAGE.text("Modrinth modpacks (*.mrpack)"), self._x_app().LANGUAGE.text("All files (*.*)")),
            )
        except Exception as exc:  # noqa: BLE001 -- the native dialog can fail on its own
            LOG.exception("The modpack file dialog failed")
            return {"ok": False, "error": f"Couldn't open the file picker: {exc}"}
        if not selection:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": str(selection[0])}

    def packs_attach_dropzone(self) -> dict:
        """Give #xpack-dropzone real file paths on drop, the same way app.py
        does for Content's dropzone (pywebview's window.dom API is the only
        place a dropped file's path is available). Called by the page once
        it has built the element, once per page load."""
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            from webview.dom import DOMEventHandler

            element = self._window.dom.get_element("#xpack-dropzone")
            if element is None:
                return {"ok": False, "error": "drop area not found"}
            element.events.drop += DOMEventHandler(
                self.packs_files_dropped, prevent_default=True, stop_propagation=True
            )
        except Exception as exc:  # noqa: BLE001 -- dropping is a convenience; Choose file still works
            LOG.exception("Attaching the modpack drop area failed")
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def packs_files_dropped(self, event: dict) -> None:
        files = ((event or {}).get("dataTransfer") or {}).get("files") or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if not paths:
            self._push(
                "packImport",
                "onError",
                {"drop": True, "message": "That didn't look like a file. Drop a .mrpack file, or press Choose file."},
            )
            return
        self._push("packImport", "onFileDropped", {"path": paths[0], "extra": len(paths) - 1})

    def packs_lookup(self, text: str, sender: str = "") -> dict:
        """Resolve a pasted link/slug/path or a chosen file and preview it.
        The answer arrives as packImport.onPreview / packImport.onError."""
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "Paste a Modrinth modpack link or name, or choose a .mrpack file."}
        with self._x_lock:
            self._x_pack_generation += 1
            generation = self._x_pack_generation
        return self._spawn("maestro-pack-lookup", self._x_pack_lookup_worker, text, generation, clean_nickname(sender))

    def _x_pack_lookup_worker(self, text: str, generation: int, sender: str = "") -> None:
        def push(event: str, payload: dict) -> None:
            if generation == self._x_pack_generation:
                self._push("packImport", event, payload)

        try:
            summary = ""
            if modshare.looks_like_code(text):
                name = f"{sender}'s mods" if sender else "Shared mods"
                file, names, gone = modshare.build_pack(modshare.read(text), name, self._x_data_dir() / "shared-mods")
                summary = f"{len(names)} mod{'' if len(names) == 1 else 's'}: {', '.join(names)}."
                if gone:
                    summary += f" {gone} no longer on Modrinth, so left out."
                text = str(file)
            source = mrpack.resolve_pack_source(text)
            if source.kind == "file":
                index = mrpack.read_pack(source.path)
                optional = sum(1 for f in index.files if f.client == "optional")
                push(
                    "onPreview",
                    {
                        "kind": "file",
                        "path": str(source.path),
                        "title": index.name,
                        "description": summary or index.summary,
                        "iconUrl": "",
                        "minecraftVersion": index.minecraft_version,
                        "loader": (f"{loaders.label(index.loader)} {index.loader_version}" if index.loader_version
                                   else "No mod loader"),
                        "optionalCount": optional,
                        "versions": [
                            {
                                "id": "file",
                                "label": f"{index.version_id} · Minecraft {index.minecraft_version}",
                            }
                        ],
                        "selected": 0,
                    },
                )
                return
            project = source.project_id or source.slug or text
            versions = mrpack.list_pack_versions(project)
            if not versions:
                push(
                    "onError",
                    {"message": "That modpack has no versions MaestroLauncher can install yet."},
                )
                return
            selected = 0
            if source.version_hint:
                for i, v in enumerate(versions):
                    if source.version_hint in (v.version_id, v.version_number):
                        selected = i
                        break
            if generation != self._x_pack_generation:
                return
            self._x_pack_choices = {v.version_id: v for v in versions}
            self._x_pack_source = source
            push(
                "onPreview",
                {
                    "kind": "modrinth",
                    "projectId": source.project_id or "",
                    "title": source.title or source.slug or project,
                    "description": source.description or "",
                    "iconUrl": source.icon_url or "",
                    "versions": [
                        {
                            "id": v.version_id,
                            "label": (
                                f"{v.version_number} · Minecraft {', '.join(v.game_versions)}"
                                + "".join(f" · {loaders.label(kind)}" for kind in loaders.NAMES if kind in v.loaders)
                                + ("" if v.version_type == "release" else f" ({v.version_type})")
                            ),
                        }
                        for v in versions
                    ],
                    "selected": selected,
                },
            )
        except (mrpack.PackError, modshare.ShareError) as exc:
            push("onError", {"message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Looking up the modpack %r failed", text)
            push("onError", {"message": UNEXPECTED.format(detail=exc)})

    def packs_install(self, request: dict, include_optional: bool = True) -> dict:
        """Install what packs_lookup previewed. ``request`` is
        ``{"kind": "file", "path": ...}`` or ``{"kind": "modrinth", "versionId": ...}``;
        a Modrinth download URL is never taken from the page, only from the
        lookup's own results."""
        request = request or {}
        kind = request.get("kind")
        if kind == "file":
            path = Path(str(request.get("path") or ""))
            if not path.is_file():
                return {"ok": False, "error": "That .mrpack file isn't there any more. Choose it again."}
            job: dict[str, Any] = {"kind": "file", "path": path}
        elif kind == "modrinth":
            version = self._x_pack_choices.get(str(request.get("versionId") or ""))
            if version is None:
                return {"ok": False, "error": "Look the modpack up again, then press Install."}
            source = self._x_pack_source
            job = {"kind": "modrinth", "version": version, "slug": source.slug if source else None}
        else:
            return {"ok": False, "error": "Choose a modpack first."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        cancel = threading.Event()
        self._x_pack_cancel = cancel
        return self._start_job(
            "maestro-pack-install", self._x_pack_install_worker, job, bool(include_optional), cancel,
            finish=self._x_finish_pack,
        )

    def _x_finish_pack(self) -> None:
        self._x_pack_cancel = None

    def _x_pack_install_worker(self, job: dict, include_optional: bool, cancel: threading.Event) -> None:
        directory = self._x_game_dir()
        progress = self._x_progress("packImport")
        download_dir: Optional[str] = None
        try:
            self._status("Installing modpack...")
            if job["kind"] == "modrinth":
                version: mrpack.PackVersion = job["version"]
                download_dir = tempfile.mkdtemp(prefix="maestro-pack-")
                pack_path = mrpack.download_pack_version(
                    version, download_dir, on_progress=progress, cancel_event=cancel
                )
                instance = mrpack.install_pack(
                    pack_path,
                    directory,
                    on_progress=progress,
                    cancel_event=cancel,
                    include_optional=include_optional,
                    project_id=version.project_id,
                    version_id=version.version_id,
                    slug=job.get("slug"),
                )
            else:
                instance = mrpack.install_pack(
                    job["path"],
                    directory,
                    on_progress=progress,
                    cancel_event=cancel,
                    include_optional=include_optional,
                )
        except mrpack.PackCancelled:
            text = "Modpack install cancelled. Nothing was added."
            self._push("packImport", "onCancelled", {"message": text})
            self._result(text)
            return
        except mrpack.PackUnavailable as exc:
            text = f"{exc} Check your internet connection, then press Install again."
            self._push("packImport", "onError", {"message": text})
            self._failed(text)
            return
        except mrpack.PackError as exc:
            self._push("packImport", "onError", {"message": str(exc)})
            self._failed(f"Modpack not installed: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Installing a modpack failed")
            text = UNEXPECTED.format(detail=exc)
            self._push("packImport", "onError", {"message": text})
            self._failed(text)
            return
        finally:
            if download_dir is not None:
                shutil.rmtree(download_dir, ignore_errors=True)
        text = f"{instance.name} installed -- pick it in the version menu and press Play."
        self._push(
            "packImport",
            "onInstalled",
            {
                "name": instance.name,
                "variant": PACK_PREFIX + instance.directory.name,
                "version": instance.minecraft_version,
                "minecraftVersion": instance.minecraft_version,
                "message": text,
            },
        )
        self._result(text)

    def packs_cancel(self) -> dict:
        cancel = self._x_pack_cancel
        if cancel is None:
            return {"ok": False, "error": "Nothing to cancel."}
        cancel.set()
        return {"ok": True}

    # -- servers ------------------------------------------------------------------

    def _x_server_payload(self, entries: list, directory: Path) -> list[dict]:
        packs = self._x_installed_packs(directory)
        packs.update({item.variant: item for item in instances.list_instances(directory)})
        return [
            dict(entry.to_dict(), versionLabel=self._x_variant_label(entry.version, entry.variant, packs))
            for entry in entries
        ]

    def servers_list(self) -> dict:
        try:
            entries = servers.load_servers(self._x_data_dir())
        except servers.ServerError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Reading saved servers failed")
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        return {"ok": True, "servers": self._x_server_payload(entries, self._x_game_dir())}

    def servers_save(self, payload: dict) -> dict:
        """Add (no ``id``) or edit (with ``id``) a saved server."""
        payload = payload or {}
        name = str(payload.get("name") or "").strip()
        address = str(payload.get("address") or "").strip()
        version = str(payload.get("version") or "").strip()
        variant = str(payload.get("variant") or "").strip()
        if not name:
            return {"ok": False, "error": "Give the server a name."}
        if not address:
            return {"ok": False, "error": "Type the server's address, like play.example.com or 1.2.3.4:25565."}
        data = self._x_data_dir()
        try:
            host, port = servers.parse_address(address)
            server_id = payload.get("id")
            if server_id:
                entry = servers.update_server(
                    data, str(server_id), name=name, host=host, port=port, version=version, variant=variant
                )
            else:
                entry = servers.add_server(data, name, host, port, version=version, variant=variant)
        except servers.ServerError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Saving a server failed")
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        listing = self.servers_list()
        return {"ok": True, "server": entry.to_dict(), "servers": listing.get("servers", [])}

    def servers_delete(self, server_id: str) -> dict:
        data = self._x_data_dir()
        try:
            entry = servers.get_server(data, str(server_id))
        except servers.ServerError as exc:
            return {"ok": False, "error": str(exc)}
        if not self._confirm(
            "Delete server",
            f"Remove {entry.name} ({entry.address}) from your saved servers?",
            needed=True,
        ):
            return {"ok": False, "cancelled": True}
        try:
            servers.remove_server(data, entry.id)
        except servers.ServerError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Deleting a server failed")
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        return {"ok": True, "servers": self.servers_list().get("servers", [])}

    def servers_move(self, server_id: str, delta: int) -> dict:
        data = self._x_data_dir()
        try:
            entries = servers.load_servers(data)
            index = next((i for i, e in enumerate(entries) if e.id == server_id), None)
            if index is None:
                return {"ok": False, "error": "That server isn't in the list any more."}
            servers.move_server(data, str(server_id), index + int(delta))
        except servers.ServerError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Moving the server %r failed", server_id)
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}
        return {"ok": True, "servers": self.servers_list().get("servers", [])}

    def servers_ping(self) -> dict:
        """Ping every saved server on a thread; results arrive as
        serverList.onPing({results: {id: status}}). A newer ping wins."""
        with self._x_lock:
            self._x_ping_generation += 1
            generation = self._x_ping_generation
        return self._spawn("maestro-servers-ping", self._x_ping_worker, generation)

    @staticmethod
    def _x_ping_item(status: servers.ServerStatus) -> dict:
        item = status.to_dict()
        if not (isinstance(item.get("favicon"), str) and item["favicon"].startswith(FAVICON_PREFIX)):
            item["favicon"] = None
        item["motd"] = servers.strip_formatting(item.get("motd") or "")
        return item

    def _x_ping_worker(self, generation: int) -> None:
        entries: list[servers.ServerEntry] = []
        waiting: dict = {}
        lock = threading.Lock()
        sent = time.monotonic()

        def answer(position: int, status: servers.ServerStatus) -> None:
            """Show what is known so far twice a second at most; a server that is off takes long."""
            nonlocal sent
            with lock:
                waiting[entries[position].id] = self._x_ping_item(status)
                if time.monotonic() - sent < 0.5 or generation != self._x_ping_generation:
                    return
                sent = time.monotonic()
                results = dict(waiting)
                waiting.clear()
            self._push("serverList", "onPing", {"results": results, "more": True})

        try:
            entries = servers.load_servers(self._x_data_dir())
            statuses = servers.ping_many(entries, on_result=answer) if entries else []
        except Exception as exc:  # noqa: BLE001 -- ping_many itself never raises for a bad server
            LOG.exception("Pinging saved servers failed")
            if generation == self._x_ping_generation:
                self._push("serverList", "onPingError", {"message": UNEXPECTED.format(detail=exc)})
            return
        results = {entry.id: self._x_ping_item(status) for entry, status in zip(entries, statuses)}
        if generation == self._x_ping_generation:
            self._push("serverList", "onPing", {"results": results})

    def _x_servers_dat_sources(self, directory: Path) -> list[tuple[Path, str, str, str]]:
        """``(servers.dat, label, version, variant)`` for the game folder and
        every instance folder that has one."""
        found = []
        main = directory / "servers.dat"
        if main.is_file():
            found.append((main, "Minecraft", "", ""))
        root = directory / installer.INSTANCES_DIRNAME
        try:
            folders = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
                             and "maestro-moved" not in p.name and not installer._is_directory_link(p))
        except OSError:
            folders = []
        packs = self._x_installed_packs(directory)
        named = {item.directory: item for item in instances.list_instances(directory)}
        suffix = "-" + installer.OPTIMIZED_SUFFIX
        for folder in folders:
            dat = folder / "servers.dat"
            if not dat.is_file():
                continue
            name = folder.name
            if name.startswith(instances.FOLDER_PREFIX):
                if folder in named:
                    item = named[folder]
                    found.append((dat, item.name, item.version, item.variant))
            elif name in packs:
                pack = packs[name]
                found.append((dat, pack.name, pack.minecraft_version, PACK_PREFIX + name))
            elif name.endswith(suffix):
                version = name[: -len(suffix)]
                found.append((dat, f"Fabric · Optimized {version}", version, "optimized"))
            else:
                found.append((dat, f"Fabric {name}", name, "fabric"))
        return found

    def servers_import_scan(self) -> dict:
        """Every server in Minecraft's own servers.dat files, for ticking."""
        directory = self._x_game_dir()
        try:
            saved = {e.address.lower() for e in servers.load_servers(self._x_data_dir())}
        except Exception:  # noqa: BLE001 -- only used to mark duplicates
            LOG.exception("Reading saved servers for the import failed")
            saved = set()
        candidates: list[dict] = []
        seen: set[str] = set()
        warnings: list[str] = []
        for path, label, version, variant in self._x_servers_dat_sources(directory):
            try:
                rows = servers.import_servers_dat(path)
            except servers.ServerError as exc:
                warnings.append(f"{label}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001
                LOG.exception("Reading %s failed", path)
                warnings.append(f"{label}: couldn't read {path.name} ({exc}).")
                continue
            for name, address in rows:
                normalized = address
                try:
                    normalized = servers.format_address(*servers.parse_address(address))
                except servers.ServerError:
                    pass
                key = normalized.lower()
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(
                    {
                        "name": name or normalized,
                        "address": normalized,
                        "source": label,
                        "version": version,
                        "variant": variant,
                        "saved": key in saved,
                    }
                )
        return {"ok": True, "candidates": candidates, "warnings": warnings, "folder": str(directory)}

    def servers_import_add(self, items: list, fallback_version: str = "", fallback_variant: str = "") -> dict:
        """Save the ticked servers. One found in the main game folder's list
        has no version of its own and gets the one selected beside Play."""
        data = self._x_data_dir()
        added = 0
        errors: list[str] = []
        for item in items or []:
            item = item or {}
            name = str(item.get("name") or "").strip() or str(item.get("address") or "")
            try:
                host, port = servers.parse_address(str(item.get("address") or ""))
                version = str(item.get("version") or "")
                variant = str(item.get("variant") or "")
                if not version or not variant:
                    version, variant = str(fallback_version or ""), str(fallback_variant or "")
                if not version or not variant:
                    raise servers.ServerError("pick a version beside Play first, then import again.")
                servers.add_server(data, name[: servers.NAME_MAX_LENGTH], host, port, version=version, variant=variant)
                added += 1
            except servers.ServerError as exc:
                errors.append(f"{name}: {exc}")
            except Exception as exc:  # noqa: BLE001
                LOG.exception("Importing a server failed")
                errors.append(f"{name}: {exc}")
        return {"ok": True, "added": added, "errors": errors, "servers": self.servers_list().get("servers", [])}

    def servers_join(self, server_id: str, memory_mb: int = 0) -> dict:
        """Start the game straight into a saved server, through play().

        The page normally goes through window.Maestro.play so pre-flight
        runs first; this is the same hand-over for when that is missing.
        """
        try:
            entry = servers.get_server(self._x_data_dir(), str(server_id))
        except servers.ServerError as exc:
            return {"ok": False, "error": str(exc)}
        version, variant = entry.version, entry.variant
        play = getattr(self, "play")
        try:
            accepts_join = "join" in inspect.signature(play).parameters
        except (TypeError, ValueError):
            accepts_join = False
        if not accepts_join:
            return {
                "ok": False,
                "error": "Joining a server straight from the launcher isn't available in this "
                "build. Press Play and join from Multiplayer instead.",
            }
        return play(version, variant, memory_mb, join={"host": entry.host, "port": entry.port})
