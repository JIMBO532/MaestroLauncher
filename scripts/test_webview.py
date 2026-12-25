"""Exercise the shipped frontend in a private WebView2 with an offline test bridge.

python -B scripts/test_webview.py

The only server is pywebview's loopback server. No launcher API, game files,
real server list, sign-in, or user WebView profile is used.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

import webview

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gui_web import placement  # noqa: E402

WEB = ROOT / "gui_web" / "web"


def png_url(row: bytes, height: int) -> str:
    """A picture of the same row of pixels over and over, as the page gets it."""
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", len(row) // 4, height, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress((b"\0" + row) * height)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


def skin_url(red: int, side: int = 64) -> str:
    """A skin in one colour."""
    return png_url(bytes([red, 90, 40, 255]) * side, side)


def cape_url(red: int) -> str:
    """A cape in one colour, with a white lining."""
    return png_url(bytes([red, 10, 20, 255]) * 11 + b"\xff" * 4 * 53, 32)


PIXEL = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


class Fixture:
    """Deliberately sends completion events before returning job acceptance."""

    def __init__(self) -> None:
        self._window = None
        self._plays = []
        self._instances = []
        self._preferences = {}
        self._shown = True
        self._friends = {
            "configured": True, "account": {"uuid": "alpha", "name": "Alpha"}, "enabled": False, "mode": "auto",
            "shareServer": False, "inviteSound": True, "status": "offline", "code": "", "connected": False, "message": "",
            "friends": [], "requests": [], "sent": [], "blocked": [], "invites": [],
        }
        self._friend_calls = []
        self._exact = False
        self._invite_error = ""
        self._betas = []
        self._installs = []
        self._searches, self._opened = [], []
        self._log, self._log_copied, self._log_reads = {"fresh": True, "lines": []}, [], 0
        self._options = {"tray": False, "backups": False, "snapshots": False, "discord": False}
        self._wanted = self._icon = None
        self._lookups = []
        self._fixes, self._crashing, self._new = [], False, False
        self._window_size = self._java_options = ""
        self._shots_gone, self._shot_calls = [], []
        self._scans, self._cleaned = [], []
        self._steps, self._world_actions, self._running = [], [], False
        self._worlds = [
            {"root": "own", "folder": "Home", "name": "<b>Home</b>", "size": 5000000, "version": "1.21.1", "lastPlayed": 1700000000,
             "readable": True, "opens": True},
            {"root": "own", "folder": "bad", "name": "bad", "size": 1, "version": "", "lastPlayed": 0, "readable": False, "opens": False}]
        self._pack_news, self._pack_updates = [], []
        self._asked_loaders = []
        self._undo = 0
        self._big = self._servers = None
        self._language, self._job_open = "en", False
        self._status_links = []
        self._saved, self._skin_uploads, self._skin_answer, self._skin_calls = [], [], "ok", []
        self._worn, self._backgrounds, self._hold = (skin_url(5), "classic"), [], None
        self._capes, self._cape_calls = [], []
        self._zip_calls, self._drop_area, self._fits, self._zip_answer = [], False, "same", "ok"
        self._bundle_calls, self._bundle_answer = [], {}
        self._transfers, self._settings_undo, self._fits_settings, self._hold_check = [], False, "older", False
        self._bounds = {"ok": True, "minMemoryMb": 1024, "defaultMemoryMb": 3072}

    def _send(self, channel: str, event: str, payload: dict) -> dict:
        self._window.evaluate_js(f"window.__maestro.{channel}.{event}({json.dumps(payload)})")
        return {"ok": True}

    def open_discord(self) -> dict:
        self._status_links.append("discord")
        return {"ok": True}

    def open_minecraft_news(self) -> dict:
        self._status_links.append("news")
        return {"ok": False, "error": "No browser here."}

    def open_bug_report(self) -> dict:
        self._status_links.append("bug")
        return {"ok": True}

    def get_launch_settings_bounds(self) -> dict:
        return self._bounds

    def get_game_folder(self) -> dict:
        return {"ok": True, "path": "fixture"}

    def get_custom_background(self) -> dict:
        return {"ok": True}

    def take_update_outcome(self) -> dict:
        return {"ok": True}

    def check_for_update(self) -> dict:
        return self._send("update", "onChecked", {"ok": False})

    def get_about_info(self) -> dict:
        return {"ok": True, "version": "fixture"}

    def check_skipped(self, version: str, variant: str) -> dict:
        return {"ok": True}

    def open_instance_folder(self, version: str, variant: str) -> dict:
        raise RuntimeError("fixture")

    def packs_attach_dropzone(self) -> dict:
        return {"ok": True}

    def restore_account(self) -> dict:
        return self._send("account", "onSignedIn", {"username": "Alpha", "uuid": "alpha"})

    def get_accounts(self) -> dict:
        return {"ok": True, "accounts": []}

    def get_skin(self) -> dict:
        image, variant = self._worn
        cape = next((cape["image"] for cape in self._capes if cape["active"]), None)
        self._send("skins", "onProfile", {"username": "Alpha", "uuid": "alpha", "skin": image, "cape": cape, "variant": variant})
        return self._send("skins", "onCapes", {"uuid": "alpha", "capes": self._capes})

    def set_cape(self, uuid: str, cape_id: str) -> dict:
        self._cape_calls.append((uuid, cape_id))
        if self._skin_answer == "refuse":
            return {"ok": False, "error": "Something else is still running."}
        if self._skin_answer == "crash":
            raise RuntimeError("fixture")
        self._send("job", "onBusy", True)
        if self._hold:
            self._hold.wait(10)
        if self._skin_answer == "limit":
            self._send("skins", "onCape", {"uuid": uuid, "ok": False, "error": "Minecraft says too many changes."})
        else:
            self._capes = [{**cape, "active": cape["id"] == cape_id} for cape in self._capes]
            self._send("skins", "onCape", {"uuid": uuid, "ok": True, "cape": cape_id})
            self.get_skin()
        self._send("job", "onBusy", False)
        return {"ok": True}

    def import_background_data(self, data_url: str) -> dict:
        self._backgrounds.append(data_url)
        return {"ok": True, "dataUrl": data_url}

    def saved_skins(self) -> dict:
        shown = [{**skin, "active": (skin["image"], skin["variant"]) == self._worn} for skin in self._saved]
        return {"ok": True, "skins": shown, "canSave": all(skin["image"] != self._worn[0] for skin in self._saved)}

    def _save_skin(self, name: str, image: str, variant: str = "classic") -> dict:
        skin = next((skin for skin in self._saved if skin["image"] == image), None)
        if skin is None:
            skin = {"id": f"{len(self._skin_calls):032x}", "name": name, "variant": variant, "image": image}
            self._saved.insert(0, skin)
        return {**self.saved_skins(), "id": skin["id"]}

    def _skin(self, skin_id: str) -> dict:
        return next(skin for skin in self._saved if skin["id"] == skin_id)

    def add_saved_skin(self) -> dict:
        self._skin_calls.append(("pick",))
        return self._save_skin("Picked", skin_url(60))

    def add_saved_skin_data(self, name: str, data_url: str) -> dict:
        self._skin_calls.append(("drop", name))
        if "bad" in name:
            return {"ok": False, "error": "That file is not a PNG image."}
        return self._save_skin(name.removesuffix(".png"), data_url)

    def save_current_skin(self) -> dict:
        self._skin_calls.append(("keep",))
        return self._save_skin("Alpha", *self._worn)

    def rename_saved_skin(self, skin_id: str, name: str) -> dict:
        if not name.strip():
            return {"ok": False, "error": "Type a name for the skin first."}
        self._skin(skin_id)["name"] = name
        return {**self.saved_skins(), "id": skin_id}

    def set_saved_skin_variant(self, skin_id: str, variant: str) -> dict:
        self._skin(skin_id)["variant"] = variant
        return {**self.saved_skins(), "id": skin_id}

    def delete_saved_skin(self, skin_id: str) -> dict:
        self._skin_calls.append(("delete", skin_id))
        if self._skin_answer == "cancel":
            return {"ok": False, "cancelled": True}
        self._saved.remove(self._skin(skin_id))
        return self.saved_skins()

    def use_saved_skin(self, skin_id: str) -> dict:
        self._skin_uploads.append(skin_id)
        if self._skin_answer == "refuse":
            return {"ok": False, "error": "Something else is still running."}
        if self._skin_answer == "crash":
            raise RuntimeError("fixture")
        self._send("job", "onBusy", True)
        if self._hold:
            self._hold.wait(10)
        if self._skin_answer == "limit":
            self._send("skins", "onUploadFailed", "Minecraft says too many skin changes.")
        else:
            skin = self._skin(skin_id)
            self._worn = (skin["image"], skin["variant"])
            self._send("skins", "onUploaded", {"uuid": "alpha"})
            self.get_skin()
        self._send("job", "onBusy", False)
        return {"ok": True}

    def list_versions(self) -> dict:
        return self._send("versions", "onLoaded", {
            "versions": [*([{"version": "24w14a", "snapshot": True}] if self._options["snapshots"] else []),
                         {"version": "1.21.1", "optimizedInstalled": True}],
            "instances": self._instances,
            "packs": [{"icon": self._icon, "variant": "pack:pack-example", "label": "Example", "name": "Example",
                       "version": "1.20.1", "loader": "fabric"}],
        })

    def get_instance_info(self, version: str, variant: str) -> dict:
        item = next((i for i in self._instances if i["variant"] == variant), None)
        return {
            "ok": True, "name": item["name"] if item else "Optimized", "version": version,
            "variant": variant, "loader": item["loader"] if item else "fabric",
            "shared": not item and not variant.startswith("pack:"), "named": bool(item),
            "settingsUndo": self._settings_undo,
            "modpack": {"version": "1", "online": True} if variant.startswith("pack:") else None,
            "settings": {"memoryMb": self._preferences.get(variant, 0), "seconds": 0, "lastPlayed": 0,
                         "java": None, "window": self._window_size, "javaOptions": self._java_options},
            "recent": [{"version": version, "variant": "optimized", "lastPlayed": 1000000, "seconds": 3900}],
            "packs": {"resourcepacks": [{"name": "Fixture.zip", "enabled": self._shown}], "shaderpacks": []},
        }

    def badmod_state(self, version: str, variant: str) -> dict:
        return {"ok": True, "active": False}

    def badmod_step(self, action: str, version: str = "", variant: str = "") -> dict:
        self._steps.append((action, version, variant))
        state = {"version": "1.21.1", "variant": "optimized", "stage": "testing", "round": 1, "roundsLeft": 3, "total": 5,
                 "off": 2, "suspects": ["<b>Lamp</b>"], "asking": False, "crashed": False}
        if action in ("stop", "disable"):
            return {"ok": True, "text": "Your mods are back as they were."}
        return self._send("badmod", "onState", {**state, "stage": "found" if action == "crashed" else "testing"})

    def pack_versions(self, version: str, variant: str) -> dict:
        return self._send("instances", "onPackVersions", {"variant": variant, "versions": self._pack_news})

    def pack_update(self, version: str, variant: str, version_id: str) -> dict:
        self._pack_updates.append(version_id)
        if not version_id:
            return {"ok": False, "cancelled": True}
        if version_id == "bad":
            return self._send("instances", "onComplete", {"ok": False, "action": "pack", "error": "Not updated", "directory": "fixture"})
        return self._send("instances", "onComplete", {
            "ok": True, "action": "pack", "directory": "fixture", "message": "Example is now version 2.",
            "entry": {"variant": variant, "label": "Example · 1.21.4", "name": "Example", "version": "1.21.4", "loader": "fabric"}})

    def loader_choices(self, version: str) -> dict:
        self._asked_loaders.append(version)
        kinds = [["fabric", "Fabric"], ["quilt", "Quilt"], ["forge", "Forge"], ["neoforge", "NeoForge"]]
        return self._send("instances", "onLoaders", {
            "version": version, "loaders": kinds if version == "1.21.1" else kinds[:1],
            "error": "" if version == "1.21.1" else "Couldn't ask <b>which</b>"})

    def instance_action(self, action: str, version: str, variant: str, name: str, loader: str, settings: dict | None = None) -> dict:
        self._transfers.append((action, settings))
        result = {"ok": True, "action": action, "directory": "fixture", "message": "Fixture saved"}
        if action in ("create", "rename"):
            item = {"version": version, "variant": "instance:" + "a" * 32,
                    "name": name, "label": name + " · " + version, "loader": loader}
            result["entry"] = item
            self._instances = [item]
        if action == "delete":
            self._instances = []
            result["deleted"] = True
        return self._send("instances", "onComplete", result)

    def settings_look(self, version: str, variant: str, target_version: str, target_variant: str = "") -> dict:
        self._transfers.append(("look", version, target_version, target_variant))
        if self._hold:
            self._hold.wait(20)
        return {"ok": True, "items": ["options", "config"], "fits": self._fits_settings}

    def settings_copy(self, version: str, variant: str, chosen: dict) -> dict:
        self._transfers.append(("copy", chosen["items"]))
        self._settings_undo = True
        return {"ok": True, "message": "Copied the settings from Fixture."}

    def settings_undo(self, version: str, variant: str) -> dict:
        self._settings_undo = False
        return {"ok": True, "message": "Your earlier settings are back."}

    def upgrade_check(self, version: str, variant: str, target: str) -> dict:
        mods = [("<b>Lamp</b>", "ready", "2"), ("Sodium", "ready", "0.6"), ("Torch", "beta", "2-beta"), ("Rope", "missing", ""), ("Own", "unknown", "")]
        answer = {"ok": True, "id": 5, "target": target, "version": version, "variant": variant, "mods": [
            {"name": name, "status": status, "enabled": name != "Torch", "now": "1", "then": then} for name, status, then in mods]}
        if self._hold_check:
            self._late = answer
        else:
            self._send("upgrade", "onChecked", answer)
        return {"ok": True, "id": 5}

    def upgrade_make(self, number: int, name: str, betas: bool, settings: bool, worlds: bool) -> dict:
        self._transfers.append(("make", number, name, betas, settings, worlds))
        if self._hold:
            self._hold.wait(20)
            return self._send("upgrade", "onComplete", {"ok": False, "cancelled": True})
        return self._send("upgrade", "onComplete", {
            "ok": True, "name": name, "installed": 2, "needed": ["Fabric API"], "worlds": 1, "skipped": [{"name": "Rope", "why": "It needs <i>Gone</i>."}], "links": ["Far away"],
            "entry": {"version": "1.21.1", "variant": "optimized"}})

    def transfer_cancel(self) -> dict:
        if self._hold:
            self._hold.set()
        return {"ok": True}

    def launchers_find(self) -> dict:
        self._send("launchers", "onLooking", {})
        return self._send("launchers", "onFound", {"ok": True, "id": 1, "chosen": False, "instances": []})

    def launchers_pick(self) -> dict:
        self._send("launchers", "onLooking", {})
        base = {"launcher": "Prism Launcher", "version": "1.21.1", "loader": "fabric", "loaderVersion": "0.16.9", "memoryMb": 6144, "mods": 42,
                "worlds": 1, "size": 9 * 1048576, "leftOut": [], "altered": False, "problem": "", "icon": None}
        return self._send("launchers", "onFound", {"ok": True, "id": 2, "chosen": True, "instances": [
            {**base, "name": "<b>Castle</b>", "icon": PIXEL}, {**base, "name": "Linked", "leftOut": ["saves"], "altered": True, "memoryMb": 0},
            {**base, "name": "Broken", "problem": "Its files could not be read."}]})

    def launchers_import(self, number: int, chosen: list) -> dict:
        self._transfers.append(("import", number, chosen))
        entry = {"variant": "instance:" + "c" * 32, "version": "1.21.1", "name": "Castle", "label": "Castle", "loader": "fabric"}
        return self._send("launchers", "onComplete", {"ok": True, "cancelled": False, "imported": [entry], "failed": [{"name": "Linked", "why": "Full disk"}]})

    def worlds_list(self, version: str, variant: str) -> dict:
        self._listed = (version, variant)
        return self._send("worlds", "onList", {"version": version, "variant": variant, "running": self._running, "worlds": self._worlds, "backups": [
            {"name": "B.zip", "automatic": True, "created": 1700000000, "size": 2000000, "worlds": [
                {"folder": "home", "name": "<b>Home</b>", "version": "1.21.1"}, {"folder": "Gone", "name": "Gone", "version": ""}]}]})

    def world_action(self, action: str, version: str, variant: str, root: str, folder: str, backup: str, copy: bool) -> dict:
        self._world_actions.append((action, root, folder, backup, copy))
        ok = action != "duplicate"
        return self._send("worlds", "onComplete", {"version": version, "variant": variant, "ok": ok, "message": "Done here", "error": "Full disk"})

    def worlds_attach_dropzone(self) -> dict:
        # Only looked for: WebView2 refuses files that are not on the disk, and a script can make no others.
        self._drop_area = self._window.dom.get_element("#worlds-drop") is not None
        return {"ok": self._drop_area}

    def world_pick(self) -> dict:
        self._zip_calls.append(("pick",))
        self._send("worlds", "onLooking", {"name": "Sky.zip"})
        if self._zip_answer == "bad":
            return self._send("worlds", "onFound", {"ok": False, "error": "There are 2 worlds in it."})
        return self._send("worlds", "onFound", {"ok": True, "id": 7, "name": "<b>Sky</b>", "version": "1.21.4", "size": 9 * 1048576, "file": "Sky.zip"})

    def world_import_check(self, number: int, version: str, variant: str) -> dict:
        self._zip_calls.append(("check", number, version, variant))
        return {"ok": True, "fits": self._fits}

    def world_import(self, number: int, version: str, variant: str) -> dict:
        self._zip_calls.append(("import", number, version, variant))
        if self._zip_answer == "refuse":
            return {"ok": False, "error": "Something else is still running."}
        self._send("job", "onBusy", True)
        if self._hold:
            self._hold.wait(10)
        self._send("worlds", "onImported", {"version": version, "variant": variant, **{
            "ok": {"ok": True, "message": "World imported."}, "full": {"ok": False, "error": "Full disk"},
            "stop": {"ok": False, "cancelled": True}}[self._zip_answer]})
        return self._send("job", "onBusy", False)

    def world_import_cancel(self) -> dict:
        self._zip_calls.append(("cancel",))
        if self._hold:
            self._zip_answer = "stop"
            self._hold.set()
        return {"ok": True}

    def bundle_contents(self, bundle: str) -> dict:
        self._bundle_calls.append(("list", bundle))
        if bundle == "pretty":
            return self._send("bundles", "onContents", {"bundle": bundle, "error": "Modrinth is away"})
        return self._send("bundles", "onContents", {"bundle": bundle, "mods": [
            {"id": f"M{number}", "name": f"<b>Mod</b> {number}", "about": "Does things. " * 12} for number in range(17)]})

    def bundle_install(self, bundle: str, chosen: list, version: str, variant: str) -> dict:
        self._bundle_calls.append(("install", bundle, len(chosen), "M1" in chosen, version, variant))
        if self._bundle_answer.get("refuse"):
            return {"ok": False, "error": "Something else is still running."}
        self._send("job", "onBusy", True)
        self._send("bundles", "onProgress", {"bundle": bundle, "percent": 41.6})
        if self._hold:
            self._hold.wait(10)
        self._send("bundles", "onComplete", {"bundle": bundle, **self._bundle_answer})
        return self._send("job", "onBusy", False)

    def bundle_cancel(self) -> dict:
        self._bundle_calls.append(("cancel",))
        self._bundle_answer = {"ok": False, "cancelled": True}
        self._hold.set()
        return {"ok": True}

    def options_get(self) -> dict:
        return {"ok": True, "options": self._options}

    def options_set(self, name: str, on: bool) -> dict:
        self._options = {**self._options, name: on}
        return self.options_get()

    def game_log_read(self, turn: int) -> dict:
        news, self._log = self._log, {"fresh": False, "lines": []}
        self._log_reads += 1
        return {"ok": True, "turn": self._log_reads, "name": "1.21.1", "running": True, "skipped": False, **news}

    def game_log_copy(self, text: str) -> dict:
        self._log_copied.append(text)
        return {"ok": True}

    def game_log_folder(self) -> dict:
        return {"ok": False, "error": "No folder"}

    def language_get(self) -> dict:
        return {"ok": True, "language": self._language, "languages": [
            {"code": "en", "name": "English"}, {"code": "el", "name": "Ελληνικά"}]}

    def language_set(self, code: str) -> dict:
        if self._job_open:
            return {"ok": True, "now": False, "message": "The language changes the next time the launcher starts."}
        self._language = code
        return {"ok": True, "now": True}

    def take_launch_request(self) -> dict:
        wanted, self._wanted = self._wanted, None
        return {"ok": True, "entry": wanted} if wanted else {"ok": True}

    def instance_icon(self, version: str, variant: str, remove: bool = False) -> dict:
        self._icon = None if remove else PIXEL
        return {"ok": True, "icon": self._icon}

    def instance_shortcut(self, version: str, variant: str) -> dict:
        return {"ok": True, "message": f"{variant} is on your Desktop."}

    def screenshots_list(self, offset: int = 0) -> dict:
        names = [f"s{n}.png" for n in range(3)]
        shots = [{"place": "shared", "name": name, "taken": 1700000000, "where": "<b>Valley</b>"} for name in names if name not in self._shots_gone]
        self._send("screenshots", "onList", {"offset": offset, "total": len(shots), "shots": shots})
        for shot in shots:
            self._send("screenshots", "onThumb", {**shot, "image": None if shot["name"] == "s2.png" else PIXEL})
        return {"ok": True}

    def screenshot_do(self, action: str, place: str, name: str) -> dict:
        self._shot_calls.append((action, name))
        if action == "delete":
            self._shots_gone.append(name)
        if action == "copy":
            return {"ok": False, "error": "Clipboard busy"}
        return {"ok": True, "image": PIXEL}

    def storage_scan(self, keep: int, version: str) -> dict:
        self._scans.append((keep, version))
        items = [{"id": "version:1.8", "label": "<b>1.8</b>", "size": 50 * 1048576, "count": 2, "usedBy": ""},
                 {"id": "logs", "label": "Logs", "size": 1048576, "count": 9, "usedBy": ""},
                 {"id": "java:x", "label": "Java (x)", "size": 9, "count": 1, "usedBy": "Used by Minecraft 1.21.1"}]
        return self._send("storage", "onReport", {"keep": keep, "items": items[2 if self._cleaned else 0:],
                                                  "totals": [{"label": "Worlds", "size": 3 * 1048576}, {"label": "Logs", "size": 1048576}]})

    def storage_clean(self, ids: list, keep: int, version: str) -> dict:
        self._cleaned.append((ids, keep))
        return self._send("storage", "onCleaned", {"ok": True, "message": "51.0 MB freed."})

    def instance_contents(self, version: str, variant: str) -> dict:
        return {"ok": True, "worlds": ["<b>Home</b>", "Farm"], "mods": 1, "size": 3 * 1048576}

    def set_instance_memory(self, version: str, variant: str, amount: int) -> dict:
        self._preferences[variant] = amount
        return {"ok": True}

    def toggle_instance_pack(self, version: str, variant: str, group: str, name: str, enable: bool) -> dict:
        self._shown = enable
        return {"ok": True}

    def mods_list(self, version: str, variant: str) -> dict:
        self._mods_key = f"{version}|{variant}"
        if self._big:
            return self._send("modManager", "onList", {**self._big, "key": self._mods_key})
        return self._send("modManager", "onList", {
            "key": self._mods_key, "title": "Example", "undo": self._undo,
            "mods": [{"fileName": "fixture.jar", "enabled": True, "name": "Fixture", "version": "1"}],
        })

    def content_categories(self) -> dict:
        return {"ok": True, "categories": {"mod": ["utility", "game-mechanics"], "shader": ["low"]}}

    def search_content(self, query: str, kind: str, version: str, sort: str, category: str, offset: int, variant: str) -> dict:
        self._searches.append((query, kind, sort, category, offset))
        # The second page repeats one of the first, as when the list moves in between.
        first = offset - 1 if offset else 0
        return self._send("content", "onResults", {"offset": offset, "total": 40, "results": [
            {"slug": f"p{n}", "title": f"P{n}", "author": "a", "downloads": 5, "description": "<i>words</i>"}
            for n in range(first, first + 20)]})

    def content_details(self, project: str, version: str, variant: str) -> dict:
        if project == "p1":
            return self._send("details", "onError", {"project": project, "error": "Modrinth is away"})
        return self._send("details", "onLoaded", {
            "project": project, "title": "Lamp", "description": "Short", "downloads": 5, "followers": 6, "updated": "2026-01-01",
            "license": "MIT", "side": "", "version": {"number": "1.0", "date": "2026-01-01", "type": "beta"},
            "needs": ["Fabric API"], "optional": [], "links": [{"label": "Wiki", "url": "https://example.org/w"}],
            "body": [{"kind": "heading", "level": 1, "spans": [{"text": "<b>Hi</b>"}]},
                     {"kind": "item", "level": 0, "spans": [{"text": "site", "href": "https://example.org/x", "bold": True}]},
                     {"kind": "code", "level": 0, "spans": [{"text": "<script>"}]}, {"kind": "rule", "level": 0, "spans": []}]})

    def open_link(self, url: str) -> dict:
        self._opened.append(url)
        return {"ok": True}

    def install_content(self, project: str, kind: str, version: str, variant: str, accepted: list) -> dict:
        self._installs.append(accepted)
        if set(accepted) != {"API", "off.jar.disabled"}:
            return self._send("content", "onInstallNeeds", {
                "project": project, "accept": ["API", "off.jar.disabled"], "needs": ["<b>Fabric API</b>"], "enable": ["off"]})
        return self._send("content", "onInstallComplete", {"project": project})

    def mods_undo_update(self, version: str, variant: str) -> dict:
        self._undo = 0
        return {"ok": True, "text": "Put back 1 mod: fixture-old.jar."}

    def guide_state(self) -> dict:
        return {"ok": True, "show": self._new}

    def guide_done(self) -> dict:
        self._new = False
        return {"ok": True}

    def repair_game(self, version: str, variant: str) -> dict:
        return self._fixed("repair")

    def choose_instance_java(self, version: str, variant: str, reset: bool = False) -> dict:
        return self._fixed("java" if reset else "picker")

    def crash_reset_config(self) -> dict:
        return {**self._fixed("config"), "text": "Moved lamp.json."}

    def _fixed(self, name: str) -> dict:
        self._fixes.append(name)
        return {"ok": True}

    def install_missing_mods(self, version: str, variant: str, join: dict) -> dict:
        if self._crashing:
            return self._fixed("missing")
        self._send("job", "onBusy", True)
        self._send("preflight", "onFixed", {"version": version, "variant": variant, "join": join})
        return self._send("job", "onBusy", False)

    def mods_update_all(self, version: str, variant: str, betas: bool) -> dict:
        self._betas.append(betas)
        return self._send("modManager", "onUpdateDone", {
            "key": f"{version}|{variant}", "text": "Updated fixture", "updated": ["Fixture"],
        })

    def packs_lookup(self, text: str, sender: str = "") -> dict:
        self._lookups.append((text, sender))
        return self._send("packImport", "onPreview", {
            "kind": "modrinth", "title": "Fixture", "versions": [{"id": "test", "label": "Example"}],
            "selected": 0,
        })

    def packs_install(self, request: dict, include_optional: bool) -> dict:
        return self._send("packImport", "onInstalled", {"name": "Example"})

    def servers_list(self) -> dict:
        return {"ok": True, "servers": self._servers or [{
            "name": "Fixture", "id": "local", "host": "example.invalid", "port": 25570,
            "address": "example.invalid:25570", "versionLabel": "Example", "version": "1.20.1",
            "variant": "pack:pack-example",
        }]}

    def servers_ping(self) -> dict:
        if self._servers:
            return {"ok": True}  # The scenario answers.
        return self._send("serverList", "onPing", {"results": {"local": {"online": True}}})

    def _friends_change(self, *call, **changes) -> dict:
        self._friend_calls.append(call)
        self._friends = {**self._friends, **changes}
        self._send("friends", "onState", self._friends)
        return {"ok": True, "state": self._friends}

    def friends_open(self) -> dict:
        return {"ok": True, "state": self._friends}

    def friends_set_enabled(self, uuid: str, enabled: bool) -> dict:
        hostile = '<img src=x onerror="window.pwned=1">'
        return self._friends_change(
            "enabled", uuid, enabled, enabled=enabled, connected=True, status="online", code="MF-ABCDE-12345",
            friends=[
                {"id": "b", "name": "Bob", "status": "online", "joinable": True, "kind": "multiplayer",
                 "activity": "Playing on a-really-long-server-name.play.example.net:25570 · 1.20.1 (Fabric)"},
                {"id": "c", "name": hostile, "status": "away", "joinable": False, "kind": "singleplayer",
                 "activity": "Playing single-player " + hostile},
                {"id": "d", "name": "Dee", "status": "offline", "joinable": False, "kind": "", "activity": ""},
            ],
            requests=[{"id": "e", "name": hostile}],
        )

    def friends_set_mode(self, uuid: str, mode: str) -> dict:
        return self._friends_change("mode", uuid, mode, mode=mode)

    def friends_set_share(self, uuid: str, share: bool) -> dict:
        return self._friends_change("share", uuid, share, shareServer=share)

    def friends_set_invite_sound(self, uuid: str, on: bool) -> dict:
        return self._friends_change("sound", uuid, on, inviteSound=on)

    def friends_set_online_notice(self, uuid: str, on: bool) -> dict:
        return self._friends_change("notice", uuid, on, onlineNotice=on)

    def friends_set_note(self, uuid: str, friend_id: str, nickname: str, favourite: bool, muted: bool) -> dict:
        return self._friends_change("note", uuid, friend_id, nickname, favourite, muted, friends=[
            {**f, "nickname": nickname, "favourite": favourite, "muted": muted} if f["id"] == friend_id else f for f in self._friends["friends"]])

    def set_instance_window(self, version: str, variant: str, opens: str) -> dict:
        self._window_size = opens
        return {"ok": True}

    def set_instance_java_options(self, version: str, variant: str, options: str, memory_mb: int) -> dict:
        if options.startswith("-Xmx"):
            return {"ok": False, "error": "Leave out -Xmx."}
        self._java_options = options
        return self._fixed("options") if self._crashing else {"ok": True, **({"untried": True} if "Untried" in options else {})}

    def friends_send_mods(self, uuid: str, friend_id: str, version: str, variant: str) -> dict:
        return {**self._friends_change("mods", uuid, friend_id, version, variant), "message": "3 mods"}

    def friends_take_mods(self, uuid: str, friend_id: str) -> dict:
        return {**self._friends_change("take", uuid, friend_id, modLists=[]), "code": "MAESTRO-MODS:x"}

    def mods_copy_list(self, version: str, variant: str) -> dict:
        return {"ok": True, "message": "3 mods"}

    def friends_add(self, uuid: str, code: str) -> dict:
        if code == "bad":
            return {"ok": False, "error": "That isn't a friend code."}
        return self._friends_change("add", uuid, code, sent=[{"id": "f", "name": "Fay"}])

    def friends_respond(self, uuid: str, friend_id: str, accept: bool) -> dict:
        return self._friends_change("respond", uuid, friend_id, accept, requests=[])

    def friends_block(self, uuid: str, friend_id: str, name: str) -> dict:
        return self._friends_change("block", uuid, friend_id, name, blocked=[{"id": friend_id, "name": "Blocked"}])

    def friends_invite(self, uuid: str, friend_id: str) -> dict:
        return self._friends_change("invite", uuid, friend_id)

    def friends_dismiss_invite(self, uuid: str, friend_id: str, sent_at: int) -> dict:
        left = [i for i in self._friends["invites"] if (i["id"], i["at"]) != (friend_id, sent_at)]
        return self._friends_change("dismiss", uuid, friend_id, sent_at, invites=left)

    def friends_invite_plan(self, uuid: str, friend_id: str, sent_at: int, version: str, variant: str) -> dict:
        if self._invite_error:
            return {"ok": False, "error": self._invite_error}
        return self.friends_join_plan(uuid, friend_id, version, variant)

    def friends_join_plan(self, uuid: str, friend_id: str, version: str, variant: str) -> dict:
        self._friend_calls.append(("plan", uuid, friend_id, version, variant))
        return {
            "ok": True, "name": "Bob", "exact": self._exact, "message": "Your friend is playing Fabric 1.20.1.",
            "join": {"host": "play.example.net", "port": 25565},
            "options": [{"version": "1.20.1", "variant": "fabric", "label": "Fabric 1.20.1", "installed": self._exact},
                        {"version": "1.20.1", "variant": "pack:pack-example", "label": "Example", "installed": True}],
        }

    def play(self, version: str, variant: str, memory: int, join: dict, accept: bool) -> dict:
        self._plays.append((version, variant, memory, join, accept))
        if accept:
            return {"ok": True}
        return self._send("preflight", "onResult", {
            "checks": [{"status": "warn", "title": "RAM", "detail": "Fixture"}],
            "blocked": False, "request": {"version": version, "variant": variant, "join": join},
        })


def friends_scenario(api: Fixture, js, expect) -> None:
    """The Friends tab: off by default, untrusted names, privacy choices, Join."""
    js("press('friends-toggle')")
    expect("Friends is off until turned on", "el('friends-enable').offsetWidth && !el('friends-mode').offsetWidth")
    expect("rail fits seven items", "document.querySelector('.rail').getBoundingClientRect().top > rect('account-toggle').bottom"
           " && document.querySelector('.rail').getBoundingClientRect().bottom < innerHeight")
    js("press('friends-enable')")
    expect("friends listed", "el('friends-list').querySelectorAll('.x-item').length === 3")
    expect("every status has a word", "['Online','Away','Offline'].every(w => el('friends-list').innerText.includes(w))")
    expect("friend text is never markup", "!window.pwned && !el('friends-panel').querySelector('img')"
           " && el('friends-list').innerText.includes('<img')")
    expect("only a shared server can be joined", "Array.from(el('friends-list').querySelectorAll('button'))"
           ".filter(b => b.textContent === 'Join').length === 1")
    expect("long activity never scrolls sideways", "(v => v.scrollWidth === v.clientWidth)(el('friends-list').parentNode)"
           " && Array.from(el('friends-list').querySelectorAll('button')).every(b => "
           "b.getBoundingClientRect().right < rect('friends-panel').right)")
    expect("requests raise the badge", "!el('friends-badge').hidden && el('friends-toggle').getAttribute('aria-label').includes('1 new')")
    js("el('friends-list').querySelector('[data-id=d] button').focus()")
    js("__maestro.friends.onState({...%s, friends:[{id:'d',name:'Dee',status:'online',activity:'In launcher'}]})"
       % json.dumps(api._friends))
    expect("a refresh keeps keyboard focus", "document.activeElement.closest('[data-id=d]')")
    js("btn('friends-panel','Accept').click()")
    expect("request accepted", "el('friends-badge').hidden && !el('friends-requests').offsetWidth")
    js("el('friends-mode').value='hidden'; el('friends-mode').dispatchEvent(new Event('change'))")
    expect("Appear offline is shown", "el('friends-panel').innerText.includes('Appearing offline')")
    js("press('friends-tab-privacy')")
    expect("server sharing starts off", "el('friends-share').getAttribute('aria-checked') === 'false'")
    js("press('friends-share')")
    expect("server sharing turns on", "el('friends-share').getAttribute('aria-checked') === 'true'")
    expect("the invite sound starts on", "el('friends-sound').getAttribute('aria-checked') === 'true'")
    expect("online notices start off", "el('friends-notice').getAttribute('aria-checked') === 'false'")
    js("press('friends-notice')")
    expect("online notices turn on", "el('friends-notice').getAttribute('aria-checked') === 'true'")
    js("press('friends-sound')")
    expect("the invite sound turns off", "el('friends-sound').getAttribute('aria-checked') === 'false'")
    if api._friend_calls[-1] != ("sound", "alpha", False):
        raise AssertionError(f"The sound switch did something else: {api._friend_calls[-1]}")
    # Every switch there is, both ways round, in every theme. The colour fades in,
    # but Windows pauses that while the window is covered.
    js("""window.switchFaults = () => {
        const root = document.documentElement, theme = root.dataset.theme, faults = [];
        const all = Array.from(document.querySelectorAll('[role=switch]'));
        const themes = Array.from(document.querySelectorAll('[data-theme-option]')).map(o => o.dataset.themeOption);
        for (const name of themes) {
            root.dataset.theme = name;
            for (const s of all) {
                const was = s.getAttribute('aria-checked');
                for (const on of ['true', 'false']) {
                    s.setAttribute('aria-checked', on);
                    document.getAnimations().forEach(a => a instanceof CSSTransition && a.finish());
                    const track = s.querySelector('.x-switch, .settings-panel__switch');
                    const green = track && getComputedStyle(track).backgroundColor === 'rgb(52, 199, 89)';
                    if (green !== (on === 'true')) faults.push([name, s.id || s.className, on]);
                }
                s.setAttribute('aria-checked', was);
            }
        }
        if (theme) root.dataset.theme = theme; else delete root.dataset.theme;
        const where = id => all.some(s => el(id).contains(s));
        if (themes.length < 2 || !['settings-panel', 'mods-panel', 'friends-panel'].every(where)) faults.push('not all covered');
        return faults;
    }; void 0""")
    expect("every switch in Settings, Mods and Friends is green exactly when it is on, in every theme", "!switchFaults().length")
    note_scenario(api, js, expect)
    mod_list_scenario(api, js, expect)
    js("press('friends-tab-add'); el('friends-input').value='bad'; press('friends-send')")
    expect("a bad code is explained and kept", "el('friends-panel').innerText.includes(\"isn't a friend code\") && el('friends-input').value === 'bad'")
    js("el('friends-input').value='MF-FGHJK-67890'; press('friends-send')")
    expect("request sent", "el('friends-sent').innerText.includes('Fay') && el('friends-input').value === ''")
    js("el('friends-input').value='half typed'; __maestro.friends.onState({...%s, message:\"Can't reach it\"})" % json.dumps(api._friends))
    expect("typing survives a refresh", "el('friends-input').value === 'half typed' && el('friends-panel').innerText.includes(\"Can't reach\")")
    plays = len(api._plays)
    js("press('friends-tab-friends'); btn('friends-panel','Join').click()")
    expect("a mismatch asks first", "btn('friends-panel','Install Fabric 1.20.1 and join') && btn('friends-panel','Join with Example')")
    if len(api._plays) != plays:
        raise AssertionError("A mismatched version was launched without asking")
    expect("join view stays inside the panel", "Array.from(el('friends-join-options').children).every(b => "
           "b.getBoundingClientRect().right <= rect('friends-panel').right)")
    js("btn('friends-panel','Cancel').click()")
    expect("cancelling goes back", "el('friends-list').offsetWidth && !el('friends-join-options').offsetWidth")
    api._exact = True
    js("btn('friends-panel','Join').click()")
    expect("a match goes straight to pre-flight", "el('friends-panel').hidden && !el('preflight').hidden")
    if api._plays[-1][:2] + api._plays[-1][3:] != ("1.20.1", "fabric", {"host": "play.example.net", "port": 25565}, False):
        raise AssertionError(f"Wrong Join: {api._plays[-1]}")
    js("esc()")
    invite_scenario(api, js, expect)
    js("press('friends-toggle')")
    js("__maestro.friends.onState({...%s, account:{uuid:'beta',name:'Beta'}, enabled:false, friends:[]})" % json.dumps(api._friends))
    expect("another account starts clean", "el('friends-enable').offsetWidth && el('friends-input').value === ''"
           " && !el('friends-panel').innerText.includes('Bob')")
    if any(call[1] != "alpha" for call in api._friend_calls):
        raise AssertionError(f"A call named the wrong account: {api._friend_calls}")
    js("esc()")
    expect("friends Escape", "el('friends-panel').hidden && document.activeElement.id === 'friends-toggle'")


def note_scenario(api: Fixture, js, expect) -> None:
    js("press('friends-tab-friends'); el('friends-list').querySelector('[data-id=b]').querySelector('.x-icon-button').click()")
    expect("a friend's own page", "el('friend-name').textContent === 'Bob' && document.activeElement.id === 'friend-nickname'")
    js("el('friend-nickname').value='<i>Bobby</i>'; press('friend-favourite')")
    expect("switched on", "el('friend-favourite').getAttribute('aria-checked') === 'true'")
    js("__maestro.friends.onState({...%s, message:'later'})" % json.dumps(api._friends))
    expect("news does not close it", "el('friend-nickname').offsetWidth && el('friend-nickname').value === '<i>Bobby</i>'")
    js("btn('friends-panel','Back').click()")
    expect("the nickname is text and the star shows", "(row => row.innerText.includes('<i>Bobby</i>') && row.innerText.includes('Bob ·')"
           " && row.querySelector('.f-star'))(el('friends-list').querySelector('[data-id=b]'))")
    if api._friend_calls[-1] != ("note", "alpha", "b", "<i>Bobby</i>", True, False):
        raise AssertionError(f"Wrong note: {api._friend_calls[-1]}")
    api._friends = {**api._friends, "friends": [{**f, "nickname": ""} for f in api._friends["friends"]]}
    js("__maestro.friends.onState(%s)" % json.dumps(api._friends))
    js("__maestro.friends.onOnline('Bob is online')")
    expect("said in the status line", "document.body.innerText.includes('Bob is online')")


def mod_list_scenario(api: Fixture, js, expect) -> None:
    js("press('friends-tab-friends'); el('friends-list').querySelector('[data-id=b]').querySelector('.x-icon-button').click()")
    js("btn('friends-panel','Send my mods').click()")
    expect("sent mods are confirmed", "el('friends-panel').innerText.includes('Sent to Bob: 3 mods.')")
    js("__maestro.friends.onState({...%s, modLists:[{id:'b',name:'Bob',at:5,nickname:'<i>B</i>'}]})" % json.dumps(api._friends))
    js("btn('friends-panel','Back').click()")
    expect("a friend's mods are offered", "el('friends-mods').innerText.includes('<i>B</i>') && !el('friends-list').innerText.includes('Sent you')")
    js("btn('friends-mods','See mods').click()")
    expect("they open as a modpack", "!el('mods-panel').hidden && el('friends-panel').hidden && btn('mods-panel','Look up').offsetWidth")
    if api._lookups[-1] != ("MAESTRO-MODS:x", "<i>B</i>"):
        raise AssertionError(f"Wrong lookup: {api._lookups}")
    js("esc(); press('friends-toggle')")
    expect("Friends again", "!el('friends-panel').hidden")


def invite_scenario(api: Fixture, js, expect) -> None:
    """Inviting a friend, and the popup when a friend invites you."""
    def arrive(*invites) -> None:
        api._friends["invites"] = [
            {"id": i, "name": n, "at": at, "activity": "Playing on play.example.net · 1.20.1 (Fabric)"} for i, n, at in invites]
        js("__maestro.friends.onState(%s)" % json.dumps(api._friends))

    js("press('friends-toggle')")
    expect("friends who are here can be invited", "Array.from(el('friends-list').querySelectorAll('button'))"
           ".filter(b => b.textContent === 'Invite').length === 2")
    expect("both buttons fit", "Array.from(el('friends-list').querySelectorAll('button')).every(b => "
           "b.getBoundingClientRect().right < rect('friends-panel').right) && "
           "el('friends-list').querySelector('.x-item__main').offsetWidth > 100")
    js("btn('friends-panel','Invite').click()")
    expect("inviting says so", "el('friends-panel').innerText.includes('Invite sent to Bob')")
    js("esc()")

    js("el('play-button').focus()")
    arrive(("b", "Bob", 1), ("c", "Cat", 2))
    expect("an invite pops up", "!el('invite').hidden && el('invite-title').textContent === 'Bob invited you'"
           " && el('invite-where').textContent.includes('play.example.net')")
    js("el('invite-join').click()")
    time.sleep(0.6)
    expect("a click already under way does not accept it", "!el('invite').hidden && el('preflight').hidden")
    expect("the keyboard focus is left alone", "document.activeElement.id === 'play-button'")
    expect("it blocks nothing", "['play-button','version-toggle','friends-toggle','about-toggle','account-toggle'].every(id => {"
           " const r = rect(id); return el(id).contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)); })")
    expect("bottom right, clear of the dock and the rail", "(r => r.right <= innerWidth && r.bottom <= innerHeight"
           " && r.left > innerWidth / 2 && r.top >= document.querySelector('.dock').getBoundingClientRect().bottom"
           " && r.top >= rect('about-toggle').bottom)(rect('invite'))")
    js("press('friends-toggle'); el('invite').click()")
    expect("a panel opens beside it and stays", "!el('friends-panel').hidden && !el('invite').hidden")
    arrive(("c", "Cat", 2), ("b", "Bob", 1))
    expect("a second invite waits its turn", "el('invite-title').textContent.startsWith('Bob')")
    js("esc()")
    expect("Escape is for panels, not the invite", "el('friends-panel').hidden && !el('invite').hidden")
    js("press('invite-later')")
    expect("Not now closes it, and the next one follows", "!el('invite').hidden && el('invite-title').textContent.startsWith('Cat')")
    arrive(("b", "Bob", 1), ("c", "Cat", 2))
    api._invite_error = "Minecraft is already running. Close it, then join your friend."
    time.sleep(0.6)
    js("el('invite-join').click()")
    expect("a problem is shown in place", "!el('invite').hidden && el('invite-problem').textContent.includes('already running')"
           " && rect('invite').top >= document.querySelector('.dock').getBoundingClientRect().bottom")
    api._invite_error, api._exact = "", False
    js("el('invite-join').click()")
    expect("another version asks in the Friends tab", "el('invite').hidden && !el('friends-panel').hidden"
           " && btn('friends-panel','Install Fabric 1.20.1 and join')")
    js("btn('friends-panel','Cancel').click(); esc()")
    api._exact = True
    arrive(("b", "Bob", 9))
    time.sleep(0.6)
    js("el('invite-join').click()")
    expect("the same version goes to pre-flight", "el('invite').hidden && el('friends-panel').hidden && !el('preflight').hidden")
    if api._plays[-1][3] != {"host": "play.example.net", "port": 25565}:
        raise AssertionError(f"Wrong invited Join: {api._plays[-1]}")
    arrive(("c", "Cat", 10))
    expect("a pre-flight question stays on top", "el('preflight').contains(document.elementFromPoint("
           "rect('invite-join').left + 5, rect('invite-join').top + 5))")
    js("esc()")
    arrive()
    expect("an invite that ends closes itself", "el('invite').hidden")


def needs_scenario(api: Fixture, js, expect) -> None:
    """A mod that needs others: what comes along is said first, and Play offers what is missing."""
    result = "el('content-results').querySelector('.content-panel__result')"
    js("""esc(); press('content-toggle'); press('content-search-button')""")
    expect("a list to replace", result)
    js("""__maestro.content.onResults({results:[{slug:'lamp', title:'Lamp', author:'a', downloads:1}]});""")
    js(f"{result}.querySelector('.content-panel__result-install').click()")
    expect("a mod's needs are named before anything downloads",
           f"{result}.innerText.includes('Also needs: <b>Fabric API</b>. Turns on: off.') && !{result}.querySelector('b')"
           " && document.activeElement.textContent === 'Install all 2'")
    js("btn('content-panel', 'Cancel').click()")
    expect("saying no leaves it as it was", f"!{result}.querySelector('.content-panel__needs') && {result}.querySelector('.content-panel__result-install').dataset.state === 'not-installed'")
    js(f"{result}.querySelector('.content-panel__result-install').click()")
    expect("asked again", "!el('content-panel').hidden && !!btn('content-panel', 'Install all 2')")
    js("btn('content-panel', 'Install all 2').click()")
    expect("saying yes installs all of it", f"{result}.querySelector('.content-panel__result-install').dataset.state === 'installed' && !{result}.querySelector('.content-panel__needs')")
    expect("the page sends what was agreed to", "true" if api._installs == [[], [], ["API", "off.jar.disabled"]] else "false")

    plays = len(api._plays)
    js("""esc(); __maestro.preflight.onResult({status:'warn', blocked:false, recommendedMemoryMb:2048,
          request:{version:'1.21.1', variant:'optimized', join:{host:'a', port:1}},
          checks:[{id:'missing_mods', status:'warn', title:'Missing mod', detail:'x', fix:'install_missing'}]})""")
    expect("Play offers the missing mods beside Launch anyway",
           "!el('preflight-missing').hidden && el('preflight-launch').textContent === 'Launch anyway' && !el('preflight-launch').disabled"
           " && document.activeElement === el('preflight-missing')")
    js("press('preflight-missing')")
    expect("the checklist closes", "el('preflight').hidden")
    expect("and Play goes on by itself", "!el('preflight').hidden")
    if [(p[0], p[1], p[3], p[4]) for p in api._plays[plays:]] != [("1.21.1", "optimized", {"host": "a", "port": 1}, False)]:
        raise AssertionError(f"Wrong Play after the fix: {api._plays[plays:]}")
    js("press('preflight-cancel')")
    del api._plays[plays:]


def browse_scenario(api: Fixture, js, expect) -> None:
    rows = "el('content-results').querySelectorAll('.content-panel__result').length"
    js("esc(); press('content-toggle')")
    expect("categories come from the launcher", "el('content-category').options.length === 3 && el('content-category').options[2].text === 'Game mechanics'")
    js("el('content-search-input').value = 'lamp'; press('content-search-button')")
    expect("a first page", f"!el('content-bundles').offsetHeight && {rows} === 20 && !el('content-more').hidden && !el('content-results').querySelector('i')")
    js("el('content-search-input').value = 'typed since'; press('content-more')")
    expect("Load more adds the next page without repeats", f"{rows} === 39 && el('content-results').lastElementChild === el('content-more')")
    js("press('content-more')")
    expect("the end is the end", "el('content-more').hidden")
    js("el('content-search-input').value = ''; el('content-sort').value = 'newest'; el('content-sort').dispatchEvent(new Event('change'))")
    expect("another order starts over", f"{rows} === 20")
    js("el('content-category').value = 'utility'; el('content-category').dispatchEvent(new Event('change'))")
    expect("so does a category", f"{rows} === 20 && !el('content-more').hidden")
    wanted = [("lamp", "mod", "relevance", "", 0), ("lamp", "mod", "relevance", "", 20), ("lamp", "mod", "relevance", "", 40),
              ("", "mod", "newest", "", 0), ("", "mod", "newest", "utility", 0)]
    if api._searches != wanted:
        raise AssertionError(f"Wrong searches: {api._searches}")

    title = "el('content-results').querySelectorAll('.content-panel__result-title')"
    js(f"{title}[0].click()")
    expect("a project's page is text only", "!el('content-details').hidden && el('content-results').hidden"
           " && el('content-details').innerText.includes('<b>Hi</b>') && el('content-details').querySelector('pre').textContent === '<script>'"
           " && !el('content-details').querySelector('b, script, a, img') && el('content-details').innerText.includes('Also needs Fabric API')")
    js("el('content-details').querySelector('li button').click()")
    expect("a link is opened by Python", "true")
    js("btn('content-details', '← Back').click()")
    expect("Back returns to the place in the list", f"el('content-details').hidden && !el('content-panel').hidden && {rows} === 20 && document.activeElement === {title}[0]")
    if api._opened != ["https://example.org/x"]:
        raise AssertionError(f"Wrong links: {api._opened}")
    js(f"{title}[1].click()")
    expect("a page that fails says so", "el('content-details').innerText.includes('Modrinth is away')")
    js("btn('content-details', '← Back').click()")
    js(f"{title}[2].click()")
    expect("another page", "!!btn('content-details', 'Install')")
    js("btn('content-details', 'Install').click()")
    expect("Install works from there", "!el('content-panel').hidden && el('content-details').hidden && !!btn('content-panel', 'Install all 2')")
    api._installs.clear()
    js("el('content-panel').querySelector('[data-type=shader]').click()")
    expect("another type starts clean", f"{rows} === 0 && el('content-more').hidden && el('content-category').options.length === 2")
    js("el('content-panel').querySelector('[data-type=mod]').click()")


def guide_scenario(api: Fixture, js, expect) -> None:
    now = "el('guide').querySelector('.is-now .guide__name')?.textContent"
    expect("no guide for someone who knows the way", "el('guide').hidden")
    api._new = True
    js("esc(); window.__maestro.account.onSignedOut({})")
    js("Maestro.refreshVersions()")
    expect("a new install starts with signing in", f"!el('guide').hidden && {now} === 'Sign in' && el('guide-sign-in')")
    expect("the guide stays on the page", "el('guide').getBoundingClientRect().top > 0")
    js("window.__maestro.account.onSignedIn({username:'Alpha',uuid:'alpha'})")
    expect("then the version", f"{now} === 'Pick a version' && el('guide').innerText.includes('1.21.1')")
    js("el('guide-choose').focus(); press('guide-choose')")
    expect("the list opens from it", "!el('version-menu').hidden")
    js("press('version-toggle'); el('guide-keep').focus(); press('guide-keep')")
    expect("then Play, with the focus on it", f"{now} === 'Play' && document.activeElement.id === 'guide-play'")
    js("press('guide-skip')")
    expect("Skip ends it", "el('guide').hidden")
    if api._new:
        raise AssertionError("Skip was not remembered")


def crash_scenario(api: Fixture, js, expect) -> None:
    def crash(fix: str, **more: object) -> None:
        js("esc(); window.__maestro.play.onCrashed(%s)" % json.dumps(
            {"message": "Minecraft crashed. Log: x", "hasReport": False, "findBadMod": False, "why": "<b>Why</b> it stopped.", "fix": fix,
             "memoryMb": 4096, "request": {"version": "1.21.1", "variant": "optimized", "instanceMemory": False}, **more}))

    api._crashing = True
    crash("")
    expect("a cause without a button", "el('crash-why').textContent === '<b>Why</b> it stopped.' && el('crash-fix').hidden")
    crash("nonsense")
    expect("an unknown fix shows no button", "el('crash-fix').hidden")
    for fix, label in (("memory", "Give it 4.0 GB"), ("missing", "Install missing mod"), ("repair", "Repair"), ("java", "Use Minecraft's own Java"),
                       ("javaOptions", "Remove Java options"), ("config", "Reset that file"), ("mods", "Open Mods")):
        crash(fix)
        expect(f"{fix} has a button", f"el('crash-fix').textContent === {json.dumps(label)} && document.activeElement.id === 'crash-fix'")
        js("window.had = Maestro.memoryMb(); press('crash-fix'); window.gave = window.gave || Maestro.memoryMb()")
        expect(f"{fix} closes the card", "el('crash').hidden")
    expect("Mods is open", "!el('mods-panel').hidden")
    crash("missing", hasReport=True, findBadMod=True)
    expect("every button stays inside the card", "[...el('crash').querySelectorAll('button')].every(function (b) { return b.getBoundingClientRect().right <="
           " el('crash').firstElementChild.getBoundingClientRect().right; })")
    js("esc()")
    expect("more memory was set", "window.gave === 4096")
    js("el('ram-slider').value = '3072'; el('ram-slider').dispatchEvent(new Event('input')); el('ram-slider').dispatchEvent(new Event('change'))")
    if api._fixes != ["missing", "repair", "java", "options", "config"]:
        raise AssertionError(f"Wrong fixes: {api._fixes}")
    js("esc(); window.__maestro.play.onCrashed({message: 'It stopped.', hasReport: false, findBadMod: false}); ")
    expect("no cause, no words", "el('crash-why').hidden && el('crash-fix').hidden && document.activeElement.id === 'crash-copy-logs'")
    js("esc()")
    api._crashing = False


def badmod_scenario(api: Fixture, js, expect) -> None:
    text = "el('badmod').innerText"
    plays = len(api._plays)
    js("esc(); window.__maestro.play.onCrashed({message: 'It stopped.', hasReport: false, findBadMod: false})")
    expect("no mods, no bad mod", "el('crash-badmod').hidden")
    js("window.__maestro.play.onCrashed({message: 'It stopped.', hasReport: false, findBadMod: true})")
    js("press('crash-badmod')")
    expect("the search opens from the crash", f"el('crash').hidden && {text}.includes('2 of 5 mods are off') && {text}.includes('At most 3 more tests')")
    js("btn('badmod', 'Start test').click()")
    expect("a test starts the game", "el('badmod').hidden")
    end = time.monotonic() + 5
    while len(api._plays) == plays and time.monotonic() < end:
        time.sleep(0.05)
    if api._plays[plays][:2] != ("1.21.1", "optimized"):
        raise AssertionError(f"Wrong test launch: {api._plays[plays:]}")
    js("esc(); window.__maestro.badmod.onState({version:'1.21.1',variant:'optimized',stage:'testing',round:1,roundsLeft:3,total:5,off:2,suspects:[],asking:true,crashed:true})")
    expect("asks how it went", f"{text}.includes('Did Minecraft crash') && document.activeElement.textContent === 'It crashed'")
    js("document.activeElement.click()")
    expect("names the mod as text", f"{text}.includes('<b>Lamp</b> causes the crash')")
    js("esc()")
    expect("Escape keeps the search", "el('badmod').hidden")
    js("press('mods-toggle')")
    expect("Mods can start or go on", "!el('mods-badmod').hidden && !el('mods-badmod').disabled")
    js("press('mods-badmod')")
    expect("reopened from Mods", "!el('badmod').hidden && !el('mods-panel').hidden")
    js("btn('badmod', 'Stop').click()")
    expect("stopping closes it", "el('badmod').hidden && !el('mods-panel').hidden")
    if [step[0] for step in api._steps] != ["start", "start", "crashed", "start", "stop"]:
        raise AssertionError(f"Wrong steps: {api._steps}")
    js("esc()")


def worlds_scenario(api: Fixture, js, expect) -> None:
    text = "el('instances-panel').innerText"
    plays = len(api._plays)
    js("esc(); press('instances-toggle')")
    expect("instances open", "el('instance-tab-worlds')")
    js("press('instance-tab-worlds')")
    expect("worlds and backups listed", f"{text}.includes('<b>Home</b>') && {text}.includes(\"Can't be read\") && {text}.includes('4.8 MB') && {text}.includes('BACKUPS') && {text}.includes('Automatic')")
    js("[...document.querySelectorAll('.i-world')][0].querySelector('button').click()")
    end = time.monotonic() + 5
    while len(api._plays) == plays and time.monotonic() < end:
        time.sleep(0.05)
    if api._plays[plays][3] != {"world": "Home"}:
        raise AssertionError(f"Wrong world launch: {api._plays[plays:]}")
    js("el('preflight').hidden = true")
    expect("a world that can't open has no Play", "[...document.querySelectorAll('.i-world')][1].querySelector('button').disabled")
    js("btn('instances-panel', 'Delete…').click()")
    expect("deleting asks first", "document.activeElement.textContent === 'Cancel' && document.querySelector('.i-ask').innerText.includes('Delete <b>Home</b>?')")
    js("document.activeElement.click()")
    expect("cancel goes back", "!document.querySelector('.i-ask') && document.activeElement.textContent === 'Delete…'")
    js("document.activeElement.click(); btn('instances-panel', 'Duplicate')")
    js("document.querySelector('.i-ask .x-button--danger').click()")
    expect("deleted", f"{text}.includes('Done here') && !document.querySelector('.i-ask')")
    js("btn('instances-panel', 'Duplicate').click()")
    expect("a failure is said and can be repeated", f"{text}.includes('Full disk') && !btn('instances-panel', 'Duplicate').disabled")
    js("btn('instances-panel', 'Restore…').click()")
    expect("replacing a world asks", "document.querySelector('.i-ask').innerText.includes('backed up first')")
    js("btn('instances-panel', 'Restore as a copy').click()")
    expect("copy restored", "!document.querySelector('.i-ask')")
    js("[...document.querySelectorAll('.i-world')].pop().querySelector('button').click()")
    end = time.monotonic() + 5
    while len(api._world_actions) < 4 and time.monotonic() < end:
        time.sleep(0.05)
    if api._world_actions != [("delete", "own", "Home", "", False), ("duplicate", "own", "Home", "", False),
                              ("restore", "", "home", "B.zip", True), ("restore", "", "Gone", "B.zip", False)]:
        raise AssertionError(f"Wrong world actions: {api._world_actions}")
    api._running = True
    js("press('instance-tab-manage'); press('instance-tab-worlds')")
    expect("nothing changes while the game runs", f"{text}.includes('Close Minecraft') && btn('instances-panel', 'Back up').disabled")
    api._running = False
    api._worlds = []
    js("press('instance-tab-manage'); press('instance-tab-worlds')")
    expect("no worlds yet", f"{text}.includes('No worlds yet')")
    js("esc()")


def log_scenario(api: Fixture, js, expect) -> None:
    seen = "[...document.querySelectorAll('.log-line:not([hidden])')].map(n => n.textContent).join('|')"
    api._window.show()  # A hidden page does not scroll.
    expect("no Log button without a game", "!el('log-toggle').offsetWidth")
    js("__maestro.play.onLaunching({pid: 7}); __maestro.play.onPlaying({pid: 7})")
    expect("a Log button beside Play", "el('log-toggle').offsetWidth && rect('log-toggle').right < rect('play-button').left && rect('log-toggle').left >= 0")
    api._log = {"fresh": True, "lines": [["info", True, "<b>one</b>"], ["error", True, "Broken"], ["error", False, "\tat x"], ["warn", True, "Old"]]}
    js("press('log-toggle')")
    expect("the log is shown", f"{seen} === '<b>one</b>|Broken|\\tat x|Old' && el('log-error').textContent === 'Errors 1' && el('log-warn').textContent === 'Warnings 1'")
    expect("the panel is whole", "rect('log-panel').left >= 0 && rect('log-panel').width > 600 && rect('log-panel').bottom < rect('play-button').top")
    js("press('log-error')")
    expect("errors with what belongs to them", f"{seen} === 'Broken|\\tat x'")
    api._log = {"fresh": False, "lines": [["info", True, "more"], ["error", True, "Again"]]}
    expect("new lines are filtered too", f"{seen} === 'Broken|\\tat x|Again' && el('log-error').textContent === 'Errors 2'")
    js("press('log-copy')")
    expect("copied", "el('log-panel').innerText.includes('Copied.')")
    if api._log_copied != ["Broken\r\n\tat x\r\nAgain"]:
        raise AssertionError(f"Wrong lines copied: {api._log_copied}")
    js("press('log-all'); el('log-search').value = 'OLD'; el('log-search').dispatchEvent(new Event('input'))")
    expect("search", f"{seen} === 'Old'")
    js("el('log-search').value = 'zzz'; el('log-search').dispatchEvent(new Event('input'))")
    expect("nothing found", "el('log-panel').innerText.includes('No lines match.') && el('log-copy').disabled")
    js("el('log-search').value = ''; el('log-search').dispatchEvent(new Event('input'))")
    api._log = {"fresh": False, "lines": [["info", True, f"line {number}"] for number in range(5100)]}
    expect("5000 lines at most, at the end", "document.querySelectorAll('.log-line').length === 5000 && el('log-jump').hidden"
           " && el('log-lines').scrollHeight - el('log-lines').scrollTop - el('log-lines').clientHeight < 24 && el('log-panel').innerText.includes('Newest lines only')")
    js("el('log-lines').scrollTop = 40000")
    expect("reading back stops following", "!el('log-jump').hidden")
    js("window.top1 = document.elementFromPoint(rect('log-lines').left + 30, rect('log-lines').top + 40).textContent")
    api._log = {"fresh": False, "lines": [["info", True, f"late {number}"] for number in range(30)]}
    expect("and stays where it was", "el('log-lines').lastChild.textContent === 'late 29' && !el('log-jump').hidden"
           " && document.elementFromPoint(rect('log-lines').left + 30, rect('log-lines').top + 40).textContent === window.top1")
    js("press('log-jump')")
    expect("jump to newest", "el('log-jump').hidden && el('log-lines').scrollHeight - el('log-lines').scrollTop - el('log-lines').clientHeight < 24")
    js("press('log-folder')")
    expect("a failure is said", "el('log-panel').innerText.includes('No folder')")
    js("press('log-close')")
    expect("closed", "el('log-panel').hidden")
    time.sleep(1)
    reads = api._log_reads
    time.sleep(1)
    if api._log_reads != reads:
        raise AssertionError("It goes on reading while it is closed")
    js("__maestro.play.onExited({pid: 7}); press('settings-toggle'); document.querySelector('[data-section=support]').click()")
    expect("the button goes with the game", "!el('log-toggle').offsetWidth && el('settings-game-log').offsetWidth")
    api._log = {"fresh": True, "lines": []}
    js("press('settings-game-log')")
    expect("also from Settings", "!el('log-panel').hidden && el('settings-panel').hidden && el('log-panel').innerText.includes('No game log yet')")
    js("esc(); press('settings-toggle'); document.querySelector('[data-section=appearance]').click(); esc()")
    api._window.hide()


def storage_scenario(api: Fixture, js, expect) -> None:
    text = "el('storage-view').innerText"
    js("esc(); press('settings-toggle'); document.querySelector('[data-section=storage]').click()")
    expect("storage measured", f"{text}.includes('Worlds') && {text}.includes('<b>1.8</b>') && {text}.includes('Used by Minecraft') && el('storage-clean').disabled")
    js("el('storage-keep').value = '5'; el('storage-keep').dispatchEvent(new Event('change'))")
    expect("backups to keep", "el('storage-keep') && el('storage-keep').value === '5'")
    js("document.querySelectorAll('#storage-view input').forEach(box => box.click()); press('storage-clean')")
    expect("cleaning asks again", "el('storage-clean').textContent === 'Press again to delete'")
    if api._cleaned:
        raise AssertionError("Cleaned after one press")
    js("press('storage-clean')")
    expect("cleaned and measured again", f"{text}.includes('51.0 MB freed') && {text}.includes('Nothing to clean up')")
    if api._cleaned != [(["version:1.8", "logs"], 5)] or {scan[0] for scan in api._scans} != {3, 5} or not api._scans[0][1]:
        raise AssertionError(f"Wrong storage calls: {api._cleaned} {api._scans}")
    js("document.querySelector('[data-section=appearance]').click(); esc()")


def options_scenario(api: Fixture, js, expect) -> None:
    js("press('settings-toggle'); document.querySelector('[data-section=game]').click()")
    for name in list(api._options):
        expect(f"{name} starts off", f"el('option-{name}').offsetWidth && el('option-{name}').getAttribute('aria-checked') === 'false'")
        js(f"press('option-{name}')")
        expect(f"{name} turns on and keeps the keyboard", f"el('option-{name}').getAttribute('aria-checked') === 'true' && document.activeElement.id === 'option-{name}'"
               f" && getComputedStyle(el('option-{name}').querySelector('.settings-panel__switch')).backgroundColor === 'rgb(52, 199, 89)'")
        if name == "snapshots":
            js("press('version-toggle')")
            expect("a snapshot has a badge", "document.querySelector('[data-version=\"24w14a\"] .version-menu__snapshot').offsetWidth"
                   " && !document.querySelector('[data-version=\"1.21.1\"] .version-menu__snapshot')")
            js("press('version-toggle'); el('settings-panel').hidden && press('settings-toggle')")
        js(f"press('option-{name}')")
        expect(f"{name} turns off", f"el('option-{name}').getAttribute('aria-checked') === 'false'")
    js("esc()")


def language_scenario(api: Fixture, js, expect) -> None:
    """Last, because the page loads again and forgets the helpers."""
    get = "document.getElementById"

    def pick(code: str) -> None:
        js(f"window.old = true; {get}('option-language').value = '{code}'; {get}('option-language').dispatchEvent(new Event('change'))")

    js("esc(); press('settings-toggle'); document.querySelector('[data-section=appearance]').click()")
    expect("the language is the first thing in Settings", f"{get}('option-language').offsetWidth && {get}('option-language').value === 'en'")
    api._job_open = True
    pick("el")
    expect("a running job keeps its page", "window.old && el('job-status').innerText.includes('next time')")
    api._job_open = False
    pick("el")
    expect("the page is Greek at once", f"!window.old && /παίξε|παιξε/i.test({get}('play-button').textContent) && document.documentElement.lang === 'el'")
    status_bar(js, expect, "in Greek")
    expect("the links are Greek", f"/[α-ω]/.test({get}('status-discord').title) && /[α-ω]/.test({get}('status-news').getAttribute('aria-label'))")
    expect("the names of versions stay", "document.querySelector('[data-variant=vanilla]').textContent === 'Vanilla'")
    expect("the picker remembers", f"{get}('option-language')?.value === 'el'")
    expect("a text without a translation stays English", "MaestroText.t('Nobody translated {this}', {this: '<b>x</b>'}) === 'Nobody translated <b>x</b>'")
    expect("nothing inherited is a translation", "MaestroText.t('constructor') === 'constructor'")
    expect("the version list is Greek too", "Maestro.instanceChoices().private.length > 0")
    js(f"{get}('version-toggle').click()")
    expect("template texts are translated", f"/[α-ω]/.test({get}('version-list').querySelector('[data-variant=vanilla]').getAttribute('aria-label'))")
    for name in ("mods", "servers", "instances", "friends", "settings", "about", "content"):
        js(f"{get}('{name}-toggle').click()")
        expect(f"{name} fits in Greek", f"document.documentElement.scrollWidth <= innerWidth && (p => p && !p.hidden && p.scrollWidth <= p.clientWidth + 1)({get}('{name}-panel'))")
    js(f"{get}('settings-toggle').click(); document.querySelector('[data-section=support]').click()")
    bug_button(js, expect, "in Greek")
    expect("and in Greek words", f"/[α-ω]/.test({get}('report-bug').textContent) && /[α-ω]/.test({get}('report-bug').nextElementSibling.textContent)")
    js(f"{get}('settings-toggle').click(); {get}('account-toggle').click(); {get}('account-skin').click(); void 0")
    expect("the saved skins are there in Greek", "document.querySelectorAll('.wardrobe__tile').length === 3")
    js("document.querySelector('.wardrobe__tile:last-child .wardrobe__pick').click()")
    expect("with Greek words", "['.wardrobe__use', '.wardrobe__active', '#saved-skin-rename', '#saved-skins-title'].every(s => /[Α-Ωα-ω]/.test(document.querySelector(s).textContent))")
    skins_look(js, expect, "in Greek")
    js(DROP)
    js(f"dropOn({get}('skins-panel'), asFile('{skin_url(222)}', 'Δράκος.png'))")
    expect("files can be dropped in Greek too", "document.querySelectorAll('.wardrobe__tile').length === 4 && document.querySelector('.wardrobe').textContent.includes('Δράκος')")
    pick("en")
    expect("and back to English", f"!window.old && {get}('play-button').textContent.toUpperCase().includes('PLAY')")


def status_bar(js, expect, where: str) -> None:
    """The line under Play is one centred row that touches nothing, in every theme and with a long name."""
    js("""window.statusFaults = () => {
        const id = name => document.getElementById(name), box = node => node.getBoundingClientRect();
        const root = document.documentElement, theme = root.dataset.theme, faults = [];
        const bar = document.querySelector('.status'), links = [id('status-discord'), id('status-news')];
        const parts = [...bar.children].flatMap(part => part.contains(links[0]) ? links : part);
        const names = parts.map(part => part.id || part.className).join();
        if (names !== 'status__item,status__rule,status__item,status__rule,status-discord,status-news') faults.push(names);
        const look = () => {
            const boxes = parts.map(box), middle = b => (b.top + b.bottom) / 2, play = box(id('play-button')), rail = box(document.querySelector('.rail'));
            boxes.forEach((b, i) => {
                const name = root.dataset.theme + ' ' + parts[i].className + ' ';
                if (!b.width || b.left < 0 || b.right > innerWidth || b.bottom > innerHeight) faults.push(name + 'cut off');
                if (i && b.left < boxes[i - 1].right) faults.push(name + 'overlaps');
                if (Math.abs(middle(b) - middle(boxes[0])) > 1.5) faults.push(name + 'on another line');
                if (b.top < play.bottom || (b.right > rail.left && b.top < rail.bottom)) faults.push(name + 'in the way');
            });
            if (Math.abs((boxes[0].left + box(links[1].querySelector('svg')).right) / 2 - innerWidth / 2) > 2) faults.push('off centre');
            if (bar.offsetHeight > 20) faults.push('taller than its text');
            for (const link of links) {
                const [r, g, b] = getComputedStyle(link).color.match(/[\\d.]+/g), icon = box(link.querySelector('svg'));
                if (r !== g || g !== b) faults.push('coloured');
                if (icon.width < 14 || icon.height < 14 || link.offsetWidth < 28 || link.offsetHeight < 28) faults.push('too small');
            }
        };
        const selected = id('status-installed'), was = selected.textContent;
        for (const option of document.querySelectorAll('[data-theme-option]')) {
            root.dataset.theme = option.dataset.themeOption;
            look();
            selected.textContent = 'A modpack with a name that goes on and on and on '.repeat(4);
            look();
            selected.textContent = was;
        }
        root.dataset.theme = theme;
        return faults;
    }; void 0""")
    expect(f"the line under Play is in order {where}", "!statusFaults().length")


def links_scenario(api: Fixture, js, expect) -> None:
    status_bar(js, expect, "in a 1024 px window")
    expect("both links have a name and a tooltip", "el('status-discord').title === 'Join our Discord' && el('status-news').title === 'Minecraft News'"
           " && ['status-discord', 'status-news'].every(id => el(id).getAttribute('aria-label') === el(id).title && el(id).tabIndex === 0)")
    js("press('status-discord')")
    expect("Discord opens without a word", "!el('job-status').textContent")
    js("press('status-news')")
    expect("a browser that does not open is said", "el('job-status').textContent === 'No browser here.'")
    if api._status_links != ["discord", "news"]:
        raise AssertionError(f"The links opened {api._status_links}")
    js("__maestro.job.onBusy(true); __maestro.job.onBusy(false)")


def skins_look(js, expect, where: str) -> None:
    """The Skin panel is open with saved skins: whole, readable and in the launcher's colours, in every theme."""
    js("""window.skinFaults = () => {
        const id = name => document.getElementById(name), box = node => node.getBoundingClientRect();
        const root = document.documentElement, theme = root.dataset.theme, faults = [], panel = id('skins-panel');
        const grey = colour => { const [r, g, b] = colour.match(/[\\d.]+/g); return r === g && g === b; };
        for (const option of document.querySelectorAll('[data-theme-option]')) {
            root.dataset.theme = option.dataset.themeOption;
            const bad = text => faults.push(root.dataset.theme + ' ' + text), all = box(panel);
            if (all.left < 0 || all.top < box(id('account-toggle')).bottom || all.right > box(document.querySelector('.rail')).left
                || all.bottom > box(id('play-button')).top) bad('panel out of place ' + JSON.stringify(all));
            if (panel.scrollWidth > panel.clientWidth) bad('scrolls sideways');
            for (const node of panel.querySelectorAll('button, .skins-panel__title, .wardrobe__active, .wardrobe__model')) {
                if (!node.offsetWidth) continue;
                if (node.scrollWidth > node.clientWidth + 1) bad('cut off: ' + node.textContent);
                if (box(node).right > all.right || box(node).left < all.left) bad('sticks out: ' + node.textContent);
            }
            for (const tile of panel.querySelectorAll('.wardrobe__tile')) {
                const canvas = tile.querySelector('canvas'), use = tile.querySelector('.wardrobe__use');
                if (getComputedStyle(canvas).imageRendering !== 'pixelated' || box(canvas).height < 90) bad('blurred');
                if (use && box(use).height < 26) bad('Use is too small');
                if (use && tile.dataset.chosen === 'false' && !grey(getComputedStyle(use).backgroundColor)) bad('coloured Use');
                if (use && tile.dataset.chosen === 'true' && getComputedStyle(use).backgroundColor !== 'rgb(43, 79, 214)') bad('chosen Use is not blue');
            }
            panel.querySelector('.skins-panel__now').scrollTop = 0;
            const last = id('saved-skin-rename');
            if (last.offsetWidth && box(last).bottom > all.bottom) bad('Rename is out of view');
            const active = panel.querySelector('.wardrobe__active');
            if (active && getComputedStyle(active).color !== 'rgb(92, 184, 92)') bad('Active is not green');
        }
        root.dataset.theme = theme;
        return faults;
    }; void 0""")
    motion = js("document.documentElement.dataset.motion")
    js("document.documentElement.dataset.motion = 'reduced'")  # No colour on its way to another one.
    expect(f"the saved skins look right {where}", "!(window.faults = skinFaults()).length")
    js(f"document.documentElement.dataset.motion = {json.dumps(motion or '')}")


DROP = """window.dropOn = (node, ...files) => {
        const data = new DataTransfer();
        files.forEach(file => data.items.add(file));
        const fire = type => { const event = new DragEvent(type, {bubbles: true, cancelable: true, dataTransfer: data});
                               node.dispatchEvent(event); return event.defaultPrevented; };
        return [fire('dragenter'), fire('dragover'), fire('drop')].every(Boolean);
    };
    window.asFile = (url, name) => new File([Uint8Array.from(atob(url.split(',')[1]), c => c.charCodeAt(0))], name, {type: 'image/png'});
    void 0"""


def wardrobe_scenario(api: Fixture, js, expect) -> None:
    """The saved skins of the Skin panel."""
    tile = lambda name: f"[...document.querySelectorAll('.wardrobe__tile')].find(n => n.querySelector('.wardrobe__name').textContent === '{name}')"
    pixel = "(c => [...c.getContext('2d').getImageData(c.width / 2, 2, 1, 1).data].slice(0, 3).join())"

    def called(label: str, condition) -> None:
        end = time.monotonic() + 5
        while not condition() and time.monotonic() < end:
            time.sleep(0.02)
        if not condition():
            raise AssertionError(f"{label}: {api._skin_calls} {api._skin_uploads}")
        expect(label, "true")

    js(DROP)
    js("esc(); press('account-toggle'); press('account-skin')")
    expect("an empty wardrobe says what to do", "el('saved-skins-empty').offsetHeight && !el('saved-skins').offsetHeight && el('saved-skin').hidden")
    expect("the current skin is on the stage", f"{pixel}(el('skin-front')) === '5,90,40'")
    expect("the current skin can be kept", "el('skin-save-current').offsetHeight")
    js("press('skin-save-current')")
    expect("kept once, and marked as the one worn", f"{tile('Alpha')}?.dataset.active === 'true' && !{tile('Alpha')}.querySelector('.wardrobe__use')"
           " && el('skin-save-current').hidden && el('saved-skins-empty').hidden")

    # Dropping.
    js(f"window.taken = dropOn(el('skins-meta'), asFile('{skin_url(200)}', '<img src=x onerror=boom()>.png'), asFile('{skin_url(120)}', 'Green.png'))")
    expect("dropped skins are saved", "document.querySelectorAll('.wardrobe__tile').length === 3 && window.taken")
    expect("a name is only text", "!document.querySelector('.wardrobe img') && el('saved-skins').textContent.includes('<img src=x')")
    expect("the last one is on the stage", f"{pixel}(el('skin-front')) === '120,90,40' && el('saved-skin-name').textContent === 'Green'"
           " && el('skins-meta').textContent.startsWith('Preview')")
    expect("the home screen did not take the drop", "el('dropzone-hint').hidden && !el('skins-panel').classList.contains('is-dropping')")
    js(f"window.taken = dropOn(document.querySelector('.stage'), asFile('{skin_url(90)}', 'missed.png'))")
    expect("a drop beside the panel does nothing, not even open the file", "window.taken && el('dropzone-hint').hidden && !el('skins-panel').hidden")
    js("dropOn(el('skins-panel'), new File(['x'], 'bad.png'))")
    expect("a refused file says why", "el('skins-note').textContent.includes('not a PNG') && document.querySelectorAll('.wardrobe__tile').length === 3")
    before = len(api._skin_calls)
    js("dropOn(el('skins-panel'), new File([new Uint8Array(300 * 1024)], 'huge.png'))")
    expect("a huge file is not even read", "el('skins-note').textContent.includes('too big')")
    if api._backgrounds or len(api._skin_calls) != before:
        raise AssertionError(f"Wrong drops: {len(api._backgrounds)} backgrounds, {api._skin_calls}")

    # Looking.
    expect("each picture is drawn sharp", f"{pixel}({tile('Green')}.querySelector('canvas')) === '120,90,40'")
    js(f"{tile('Alpha')}.querySelector('.wardrobe__pick').click()")
    expect("another one is looked at", f"{pixel}(el('skin-front')) === '5,90,40' && el('saved-skin-name').textContent === 'Alpha' && !el('skins-note').textContent")
    js(f"{tile('Green')}.querySelector('.wardrobe__pick').click(); {tile('Alpha')}.querySelector('.wardrobe__pick').click();"
       f" {tile('Green')}.querySelector('.wardrobe__pick').click()")
    expect("quick looking ends at the last one", f"{pixel}(el('skin-front')) === '120,90,40' && {pixel}(el('skin-back')) === '120,90,40'")
    skins_look(js, expect, "in a 1024 px window")

    # Changing.
    js("press('saved-skin-rename')")
    expect("rename starts with the name", "document.activeElement.id === 'saved-skin-input' && el('saved-skin-input').value === 'Green'")
    js("key('Escape')")
    expect("Escape only leaves the name", "!el('skins-panel').hidden && el('saved-skin-input').hidden && document.activeElement.id === 'saved-skin-rename'")
    js("press('saved-skin-rename'); el('saved-skin-input').value = ' '; key('Enter')")
    expect("a refused name can be corrected", "el('skins-note').textContent.includes('Type a name') && !el('saved-skin-input').hidden")
    js("el('saved-skin-input').value = 'Forest'; key('Enter')")
    expect("renamed", f"{tile('Forest')} && el('saved-skin-name').textContent === 'Forest' && el('saved-skin-input').hidden && el('skins-note').hidden")
    js("el('saved-skin').querySelector('[data-model=slim]').click()")
    expect("the model changes on the tile and on the stage", f"{tile('Forest')}.querySelector('.wardrobe__model').textContent === 'Slim'"
           " && el('skins-meta').textContent.includes('Slim') && el('saved-skin').querySelector('[data-model=slim]').getAttribute('aria-checked') === 'true'")

    # One click.
    api._hold = threading.Event()
    js(f"window.one = {tile('Forest')}.querySelector('.wardrobe__use'); one.click(); one.click(); one.click()")
    expect("Use is locked while a skin is on its way", "[...document.querySelectorAll('.wardrobe__use')].every(b => b.disabled) && el('skin-choose').disabled")
    called("three clicks are one upload", lambda: len(api._skin_uploads) == 1)
    api._hold.set()
    api._hold = None
    expect("the used skin is the active one", f"{tile('Forest')}.dataset.active === 'true' && {tile('Alpha')}.dataset.active === 'false'"
           " && document.querySelectorAll('.wardrobe__active').length === 1")
    expect("and everything works again", "[...document.querySelectorAll('.wardrobe__use')].every(b => !b.disabled) && !el('skin-choose').disabled"
           f" && el('saved-skin').hidden && {pixel}(el('skin-front')) === '120,90,40'")
    for answer, words in (("limit", "too many skin changes"), ("refuse", "still running"), ("crash", "went wrong")):
        api._skin_answer = answer
        js(f"{tile('Alpha')}.querySelector('.wardrobe__use').click()")
        expect(f"{answer}: said, and nothing stays locked", f"el('skins-note').textContent.includes('{words}')"
               f" && [...document.querySelectorAll('.wardrobe__use')].every(b => !b.disabled) && {tile('Forest')}.dataset.active === 'true'")
    api._skin_answer = "ok"
    js("window.__maestro.skins.onUploaded({uuid: 'someone-else'})")
    expect("an answer for another account changes nothing", f"!el('skins-meta').textContent.includes('Uploaded') && {tile('Forest')}.dataset.active === 'true'")
    js("window.__maestro.job.onBusy(true)")
    expect("another job locks Use too", f"{tile('Alpha')}.querySelector('.wardrobe__use').disabled && !el('skin-add').disabled")
    js("window.__maestro.job.onBusy(false)")

    # Adding and deleting.
    js("press('skin-add')")
    expect("a picked skin is added and shown", f"{tile('Picked')}?.dataset.chosen === 'true' && {pixel}(el('skin-front')) === '60,90,40'")
    api._skin_answer = "cancel"
    js("press('saved-skin-delete')")
    called("delete is asked in Python", lambda: api._skin_calls[-1][0] == "delete")
    expect("Cancel keeps it", f"{tile('Picked')} && !el('saved-skin').hidden")
    api._skin_answer = "ok"
    js("press('saved-skin-delete')")
    expect("deleted, and the current skin is back on the stage", f"!{tile('Picked')} && el('saved-skin').hidden && {pixel}(el('skin-front')) === '120,90,40'"
           " && document.activeElement.id === 'skin-add'")

    # Many of them, and another account.
    for number in range(40):
        api._saved.append({"id": f"{number + 500:032x}", "name": f"A long name for skin number {number}", "variant": "classic", "image": skin_url(number)})
    js("window.__maestro.account.onSignedIn({username: 'Bravo', uuid: 'bravo'})")
    expect("another account sees the same skins, none of them worn", "el('skins-who').textContent === 'Bravo' && document.querySelectorAll('.wardrobe__tile').length === 43")
    js("window.__maestro.account.onSignedIn({username: 'Alpha', uuid: 'alpha'})")
    expect("the panel scrolls, the page does not", "el('skins-panel').scrollHeight > el('skins-panel').clientHeight + 100"
           " && document.documentElement.scrollHeight <= innerHeight && el('skins-who').textContent === 'Alpha' && document.querySelectorAll('.wardrobe__tile').length === 43")
    js("document.querySelector('.wardrobe__tile:last-child .wardrobe__pick').click(); el('skins-panel').scrollTop = 1e6")
    expect("the stage stays in view at the end of the list", "rect('skin-front').top >= rect('skins-panel').top - 40 && rect('skin-front').height")
    skins_look(js, expect, "with 43 of them")
    api._saved = api._saved[:3]
    js("esc()")
    expect("Escape closes the panel", "el('skins-panel').hidden")


def until(label: str, condition, expect) -> None:
    end = time.monotonic() + 5
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    if not condition():
        raise AssertionError(label)
    expect(label, "true")


def capes_scenario(api: Fixture, js, expect) -> None:
    """The capes of the account, seen on the back of the player before they are worn."""
    cape = lambda name: f"[...document.querySelectorAll('.cape')].find(n => n.textContent === '{name}')"
    back = "[...el('skin-back').getContext('2d').getImageData(80, 200, 1, 1).data].slice(0, 3).join()"
    open_it = "esc(); press('account-toggle'); press('account-skin')"
    js(open_it)
    expect("without a cape there is no Cape row", "document.querySelectorAll('.wardrobe__tile').length && !el('skin-capes').offsetHeight")
    js("esc()")
    api._capes = [{"id": "c-1", "alias": "<b>Migrator</b>", "active": True, "image": cape_url(77)},
                  {"id": "c-2", "alias": "Vanilla", "active": False, "image": cape_url(150)},
                  {"id": "c-3", "alias": "Lost", "active": False, "image": None}]
    js(open_it)
    expect("only the capes of the account, and none", "[...document.querySelectorAll('.cape')].map(n => n.textContent).join() === 'No cape,<b>Migrator</b>,Vanilla,Lost'"
           " && !el('skin-capes').querySelector('b') && el('skin-cape-use').hidden")
    expect("the worn one is marked and on the back, outside out", f"{cape('<b>Migrator</b>')}.dataset.worn === 'true' && {back} === '77,10,20'")
    js(f"{cape('Vanilla')}.click()")
    expect("another one is looked at first", f"{back} === '150,10,20' && el('skin-cape-use').textContent === 'Wear' && {cape('Vanilla')}.getAttribute('aria-pressed') === 'true'"
           f" && {cape('<b>Migrator</b>')}.dataset.worn === 'true'")
    js(f"{cape('No cape')}.click()")
    expect("so is no cape", f"{back} !== '150,10,20' && {back} !== '77,10,20' && el('skin-cape-use').textContent === 'Take off'")
    js(f"{cape('<b>Migrator</b>')}.click()")
    expect("back to the worn one", f"{back} === '77,10,20' && el('skin-cape-use').hidden")
    if api._cape_calls:
        raise AssertionError(f"Looking changed the cape: {api._cape_calls}")
    api._hold = threading.Event()
    js(f"{cape('Vanilla')}.click(); el('skin-cape-use').click(); el('skin-cape-use').click()")
    expect("everything is locked while it changes", "[...el('skin-capes').querySelectorAll('button')].every(b => b.disabled)")
    until("two clicks are one change, for the account shown", lambda: api._cape_calls == [("alpha", "c-2")], expect)
    api._hold.set()
    api._hold = None
    expect("worn", f"{cape('Vanilla')}.dataset.worn === 'true' && {back} === '150,10,20' && el('skin-cape-use').hidden && !{cape('Lost')}.disabled")
    for answer, words in (("limit", "too many changes"), ("refuse", "still running"), ("crash", "went wrong")):
        api._skin_answer = answer
        js(f"if ({cape('No cape')}.getAttribute('aria-pressed') === 'false') {cape('No cape')}.click(); el('skin-cape-use').click()")
        expect(f"cape {answer}: said, and it can be tried again", f"el('skins-note').textContent.includes('{words}') && !el('skin-cape-use').disabled"
               f" && !el('skin-cape-use').hidden && {cape('Vanilla')}.dataset.worn === 'true'")
    api._skin_answer = "ok"
    js("window.__maestro.skins.onCape({uuid: 'someone-else', ok: true, cape: 'c-1'}); window.__maestro.skins.onCapes({uuid: 'someone-else', capes: []})")
    expect("another account's answer changes nothing", f"{cape('Vanilla')}.dataset.worn === 'true'")
    js("el('skin-cape-use').click()")
    expect("taken off", f"{cape('No cape')}.dataset.worn === 'true' && {back} !== '150,10,20' && el('skin-cape-use').hidden")
    api._worn, worn = (None, "classic"), api._worn
    js("esc();" + open_it)
    expect("the capes are there again", cape("Vanilla"))
    js(f"{cape('Vanilla')}.click()")
    expect("a cape shows on the default skin too", f"{back} === '150,10,20' && el('skins-meta').textContent.includes('Default skin')")
    api._worn = worn
    skins_look(js, expect, "with capes")
    js("esc()")


def import_scenario(api: Fixture, js, expect) -> None:
    """A world from a zip: dropped or chosen, looked at, then added to an instance."""
    text = "el('instances-panel').innerText"
    api._worlds = []
    js("esc(); press('instances-toggle')")
    expect("instances open again", "el('instance-tab-worlds')")
    js("press('instance-tab-worlds')")
    expect("the drop area is in the tab", f"{text}.includes('No worlds yet') && el('worlds-drop').offsetHeight && el('world-choose').offsetWidth")
    js("window.taken = dropOn(document.querySelector('#worlds-drop .x-empty'), new File(['x'], 'Sky.zip'))")
    until("Python found the drop area", lambda: api._drop_area, expect)
    expect("the drop goes nowhere else", "window.taken && el('dropzone-hint').hidden && !el('worlds-drop').classList.contains('is-active') && el('content-panel').hidden")
    api.world_pick()  # What Python does with a dropped file, see test_worldfiles.py.
    expect("what is inside is shown as text", "el('world-found').innerText.includes('<b>Sky</b>') && el('world-found').innerText.includes('1.21.4 · 9.0 MB')"
           " && !el('world-found').querySelector('b') && !el('world-choose').offsetWidth")
    expect("the active instance is the first choice", "el('world-target').value === [Maestro.selection().version, Maestro.selection().variant].join('|')"
           " && el('world-target').options.length > 1 && !el('world-import').disabled && el('world-warning').hidden")
    api._fits = "newer"
    js("el('world-target').selectedIndex = 1; el('world-target').dispatchEvent(new Event('change'))")
    expect("a newer world is warned about", "el('world-warning').textContent.includes('newer Minecraft') && el('world-warning').offsetHeight && !el('world-import').disabled")
    js("press('instance-tab-manage'); press('instance-tab-worlds')")
    expect("the chosen instance is kept when the tab is drawn again", "el('world-target').selectedIndex === 1 && !el('world-import').disabled")
    target = tuple(js("el('world-target').value").split("|"))
    api._zip_answer = "full"
    js("press('world-import')")
    expect("a full disk is said, and it can be tried again", f"{text}.includes('Full disk') && !el('world-import').disabled && !el('world-found').hidden")
    api._zip_answer, api._hold = "ok", threading.Event()
    js("press('world-import'); press('world-import')")
    expect("only Cancel works meanwhile", "el('world-import').disabled && el('world-target').disabled && !el('world-cancel').disabled")
    js("press('world-cancel')")
    expect("cancelled", f"{text}.includes('Import cancelled') && !el('world-import').disabled && !el('world-cancel').disabled")
    api._zip_answer, api._hold = "ok", None
    js("press('world-import')")
    expect("imported", f"{text}.includes('World imported.') && el('world-found').hidden && el('world-choose').offsetWidth")
    if [call for call in api._zip_calls if call[0] == "import"] != [("import", 7, *target)] * 3:
        raise AssertionError(f"Wrong imports: {api._zip_calls} for {target}")
    api._zip_answer = "bad"
    js("press('world-choose')")
    expect("a zip without one world says why", f"{text}.includes('There are 2 worlds') && el('world-found').hidden")
    api._zip_answer = "ok"
    js("press('world-choose')")
    expect("another one can be chosen", "!el('world-found').hidden")
    js("press('instance-tab-manage'); press('instance-tab-worlds')")
    expect("it waits while another tab is open", "!el('world-found').hidden && el('world-found').offsetHeight")
    js("press('world-cancel')")
    expect("and can be put away", "el('world-found').hidden && document.activeElement.id === 'world-choose' && !el('instances-panel').hidden")
    js("press('instance-tab-manage'); window.taken = dropOn(el('instances-panel'), new File(['x'], 'Sky.zip'))")
    expect("other tabs take no world", "window.taken && el('dropzone-hint').hidden")
    if api._backgrounds:
        raise AssertionError("A dropped world became the background")
    api._fits = "same"
    js("esc()")


def transfer_scenario(api: Fixture, js, expect) -> None:
    """Settings from another instance, a copy for a newer Minecraft, and other launchers."""
    text = "el('instances-panel').innerText"
    choose = lambda name, value: js(f"el('{name}').value = '{value}'; el('{name}').dispatchEvent(new Event('change'))")
    ticked = "['options', 'servers', 'config'].map(k => Number(el('settings-' + k).checked)).join('')"

    def calls(kind: str) -> list[tuple]:
        return [call for call in api._transfers if call[0] == kind]

    js("esc(); Maestro.selectInstance({variant: 'instance:' + 'a'.repeat(32), version: '1.21.1'}); press('instances-toggle')")
    expect("the buttons are there", "el('instance-settings')?.offsetWidth && el('instance-upgrade')?.offsetWidth")

    js("press('instance-settings')")
    expect("nothing chosen, nothing to copy", "el('settings-copy').disabled && !el('settings-options').offsetWidth && !el('settings-undo').offsetWidth"
           " && ![...el('settings-from').options].some(o => o.textContent.includes('Sandbox'))")
    api._fits_settings = "newer"
    choose("settings-from", "0")
    expect("mod settings are left to the player", f"{ticked} === '100' && el('settings-servers').disabled && !el('settings-copy').disabled")
    expect("a newer source is warned about", "el('settings-warning').offsetHeight && el('settings-warning').textContent.includes('newer Minecraft')")
    js("el('settings-options').click()")
    expect("nothing ticked, nothing to copy", "el('settings-copy').disabled")
    js("el('settings-options').click(); el('settings-config').click(); press('settings-copy')")
    expect("copied", f"{text}.includes('Copied the settings') && el('instance-settings')")
    if calls("copy") != [("copy", ["options", "config"])]:
        raise AssertionError(f"Wrong copies: {calls('copy')}")
    js("press('instance-settings')")
    expect("it can be undone", "el('settings-undo')?.offsetWidth")
    js("press('settings-undo')")
    expect("undone", f"{text}.includes('earlier settings are back') && el('instance-settings')")

    js("press('instance-new')")
    api._fits_settings = "older"
    choose("settings-from", "0")
    expect("a new instance can take settings", f"{ticked} === '100' && el('settings-warning').hidden")
    js("el('instance-version').dispatchEvent(new Event('change'))")
    expect("another version is looked at again", f"{ticked} === '100' && !el('settings-options').disabled")
    api._hold = threading.Event()
    choose("settings-from", "0")
    expect("not created without the settings that were chosen", "el('instance-save').disabled")
    api._hold.set()
    expect("until they were looked at", f"{ticked} === '100' && !el('instance-save').disabled")
    api._hold = None
    js("el('instance-name').value = 'Sandbox'; press('instance-save')")
    expect("created", "el('instance-settings')")
    sent = calls("create")[-1][1]
    if not sent or sent["items"] != ["options"] or calls("look")[-2:] != [("look", "1.21.1", "1.21.1", "")] * 2:
        raise AssertionError(f"Wrong settings for a new instance: {sent} {calls('look')}")

    js("esc(); Maestro.selectInstance({variant: 'pack:pack-example', version: '1.20.1'}); press('instances-toggle')")
    expect("an older instance", "Maestro.selection().version === '1.20.1' && el('instance-upgrade')")
    js("press('instance-upgrade')")
    expect("only newer releases", "[...el('upgrade-target').options].map(o => o.value).join() === '1.21.1'")
    api._hold_check = True
    js("press('upgrade-check')")
    until("the check runs", lambda: hasattr(api, "_late"), expect)
    js("esc(); Maestro.selectInstance({variant: 'instance:' + 'a'.repeat(32), version: '1.21.1'}); press('instances-toggle'); press('instance-new')")
    js("esc(); Maestro.selectInstance({variant: 'optimized', version: '1.21.1'}); press('instances-toggle')")
    expect("another instance", "el('instance-upgrade')")
    js("esc(); Maestro.selectInstance({variant: 'pack:pack-example', version: '1.20.1'}); press('instances-toggle')")
    expect("the first one again", "Maestro.selection().version === '1.20.1' && el('instance-upgrade')")
    js("press('instance-upgrade')")
    api._send("upgrade", "onChecked", {**api._late, "variant": "instance:" + "a" * 32})
    expect("an answer about another instance is not shown", "!document.querySelector('.t-state') && !el('upgrade-check').disabled")
    api._hold_check = False
    js("press('upgrade-check')")
    expect("each mod has its answer", "[...document.querySelectorAll('.t-state')].map(s => s.textContent).join() === 'Ready,Ready,Beta only,Not yet,Unknown'"
           " && el('upgrade-summary').textContent.startsWith('2 of 5') && !el('upgrade-results').querySelector('b')")
    expect("what Ready means is said", f"{text}.includes('We have not tested it')")
    expect("worlds and betas are off", "!el('upgrade-worlds').checked && !el('upgrade-betas').checked && el('upgrade-settings').checked && !el('upgrade-cancel').offsetWidth")
    api._hold = threading.Event()
    js("press('upgrade-make')")
    expect("only Cancel works meanwhile", "el('upgrade-make').disabled && el('upgrade-name').disabled && el('upgrade-cancel').offsetWidth && !el('upgrade-cancel').disabled")
    js("esc(); press('instances-toggle')")
    expect("the page was left", "el('instance-upgrade')")
    js("press('instance-upgrade')")
    expect("Cancel is still there after coming back", "el('upgrade-cancel')?.offsetWidth && el('upgrade-check').disabled")
    js("press('upgrade-cancel')")
    expect("cancelled elsewhere", f"{text}.includes('Nothing was added') && !el('upgrade-check').disabled && !el('upgrade-cancel')")
    js("press('upgrade-check')")
    expect("checked again", "el('upgrade-make')")
    api._hold = threading.Event()
    js("press('upgrade-make')")
    expect("it runs again", "el('upgrade-cancel').offsetWidth")
    js("press('upgrade-cancel')")
    expect("cancelled", f"{text}.includes('Nothing was added') && !el('upgrade-make').disabled && !el('upgrade-name').disabled && !el('upgrade-cancel').offsetWidth")
    api._hold = None
    js("el('upgrade-worlds').click(); el('upgrade-name').value = 'Next'; press('upgrade-make')")
    expect("what came along is said", "(s => s.includes('2 mods came along') && s.includes('Fabric API') && s.includes('1 world was copied') && s.includes('not copied: Far away.') && s.includes('Rope: It needs <i>Gone</i>.'))"
           "(el('transfer-report').innerText) && !el('transfer-report').querySelector('i') && el('upgrade-select').offsetWidth")
    if calls("make")[-1] != ("make", 5, "Next", False, True, True):
        raise AssertionError(f"Wrong copy: {calls('make')}")

    js("esc(); press('instances-toggle')")
    expect("back to the instance", "el('instance-new')")
    js("press('instance-new'); press('instance-import')")
    expect("nothing found says what to do", f"{text}.includes('None of these launchers was found') && el('launchers-pick').offsetWidth")
    js("press('launchers-pick')")
    boxes = "[...document.querySelectorAll('#launchers-results input')]"
    expect("a preview", f"{text}.includes('Fabric 0.16.9 · 1.21.1 · 6.0 GB RAM · 42 mods · 1 world · 9.0 MB') && {boxes}.map(b => Number(b.disabled)).join('') === '001'"
           f" && !el('launchers-results').querySelector('b') && {text}.includes('Its files could not be read') && {text}.includes('come along: saves')")
    expect("nothing is ticked for the player", f"!{boxes}.some(b => b.checked) && el('launchers-import').disabled")
    expect("the preview fits", "el('launchers-results').scrollWidth <= el('launchers-results').clientWidth")
    js(f"{boxes}[0].click(); {boxes}[1].click()")
    expect("the button counts", "el('launchers-import').textContent === 'Import 2 instances' && !el('launchers-import').disabled")
    js("press('launchers-import')")
    expect("the outcome is said", "(s => s.includes('Added: Castle.') && s.includes('Linked: Full disk'))(el('transfer-report').innerText) && el('launchers-select').offsetWidth")
    if calls("import") != [("import", 2, [0, 1])]:
        raise AssertionError(f"Wrong import: {calls('import')}")
    js("esc()")


def bundles_scenario(api: Fixture, js, expect) -> None:
    """The starter bundles on top of Content."""
    card = lambda name: f"document.querySelector('.bundle[data-bundle={name}]')"
    js("esc(); press('content-toggle')")
    expect("three closed bundles", "document.querySelectorAll('.bundle__head[aria-expanded=false]').length === 3 && !document.querySelector('.bundle__body').offsetHeight")
    js(f"{card('fps')}.querySelector('.bundle__head').click()")
    boxes = f"{card('fps')}.querySelectorAll('input')"
    expect("every mod is listed and ticked", f"{boxes}.length === 17 && [...{boxes}].every(b => b.checked) && !{card('fps')}.querySelector('b')"
           f" && {card('fps')}.innerText.includes('<b>Mod</b> 3') && btn('content-bundles', 'Install 17 mods')")
    expect("the button stays in view", "(b => b.top >= rect('content-results').top && b.bottom <= rect('content-results').bottom + 1)(btn('content-bundles', 'Install 17').getBoundingClientRect())")
    js(f"{boxes}[1].click()")
    expect("one less", "btn('content-bundles', 'Install 16 mods')")
    api._hold = threading.Event()
    js("btn('content-bundles', 'Install 16').click()")
    expect("progress, and only Cancel", f"btn('content-bundles', '42%')?.disabled && !btn('content-bundles', 'Cancel').disabled && [...{boxes}].every(b => b.disabled)")
    js("btn('content-bundles', 'Cancel').click()")
    expect("cancelled, nothing locked", f"{card('fps')}.innerText.includes('as they were') && btn('content-bundles', 'Install 16')?.disabled === false && ![...{boxes}].some(b => b.disabled)"
           " && !btn('content-bundles', 'Cancel')")
    api._hold = None
    for answer, words in (({"refuse": True}, "still running"), ({"ok": False, "error": "No space"}, "No space")):
        api._bundle_answer = answer
        js("btn('content-bundles', 'Install 16').click()")
        expect(f"a bundle that fails says so: {words}", f"{card('fps')}.innerText.includes('{words}') && btn('content-bundles', 'Install 16')?.disabled === false")
    api._bundle_answer = {"ok": True, "installed": ["Sodium", "<i>Lithium</i>"], "needed": ["Fabric API"], "enabled": [], "already": ["Krypton"],
                          "skipped": [{"name": "VulkanMod", "why": "It can't run beside Sodium."}]}
    js("btn('content-bundles', 'Install 16').click()")
    expect("what happened is said in full", f"['Added: Sodium, <i>Lithium</i>.', 'Fabric API', 'Already there: Krypton.', 'VulkanMod: It can\\'t run beside Sodium.']"
           f".every(s => {card('fps')}.querySelector('.bundle__report').innerText.includes(s)) && !{card('fps')}.querySelector('i') && !el('content-panel').hidden")
    api._bundle_answer = {"ok": True, "installed": [], "needed": ["Fabric API"], "enabled": ["Sodium"], "already": [], "skipped": []}
    js("btn('content-bundles', 'Install 16').click()")
    expect("a mod switched back on is not nothing", f"(s => s.includes('Switched back on: Sodium.') && !s.includes('Nothing new'))({card('fps')}.querySelector('.bundle__report').innerText)")
    install = ("install", "fps", 16, False, "1.21.1")
    if [call[:5] for call in api._bundle_calls if call[0] == "install"] != [install] * 5:
        raise AssertionError(f"Wrong bundle calls: {api._bundle_calls}")
    js(f"{card('pretty')}.querySelector('.bundle__head').click()")
    expect("one open at a time, and a failure is said", f"{card('pretty')}.innerText.includes('Modrinth is away') && !{card('fps')}.querySelector('.bundle__body').offsetHeight")
    js("el('content-panel').querySelector('[data-type=shader]').click()")
    expect("only among mods", "!el('content-bundles').offsetHeight")
    js("el('content-panel').querySelector('[data-type=mod]').click()")
    expect("there again", "el('content-bundles').offsetHeight")
    js("esc()")


def bug_button(js, expect, where: str) -> None:
    """Settings > Support is open: the button looks like its neighbours and its words are in view, in every theme."""
    js("""window.bugFaults = () => {
        const id = name => document.getElementById(name), root = document.documentElement, theme = root.dataset.theme, faults = [];
        const button = id('report-bug'), logs = id('settings-copy-logs'), help = button.nextElementSibling;
        if (logs.nextElementSibling.nextElementSibling !== button || help.tagName !== 'P' || !help.textContent.includes('Discord')) faults.push('order');
        for (const option of document.querySelectorAll('[data-theme-option]')) {
            root.dataset.theme = option.dataset.themeOption;
            for (const name of ['color', 'backgroundColor', 'fontSize', 'fontWeight', 'padding', 'borderRadius', 'width', 'height'])
                if (getComputedStyle(button)[name] !== getComputedStyle(logs)[name]) faults.push([root.dataset.theme, name]);
            const box = button.getBoundingClientRect(), view = button.closest('.settings-panel__scroll').getBoundingClientRect();
            if (!box.height || box.top < view.top || box.bottom - 12 > view.bottom) faults.push([root.dataset.theme, 'out of view']);
            for (const node of [button, help]) if (!node.offsetHeight || node.scrollWidth > node.clientWidth) faults.push([root.dataset.theme, 'cut off']);
        }
        root.dataset.theme = theme;
        return faults;
    }; void 0""")
    expect(f"Report a bug is in Support {where}", "!bugFaults().length")


def memory_scenario(api: Fixture, js, expect) -> None:
    """After the languages, because the page loads again each time: what an unusable saved amount becomes."""
    import gui_web.app as web

    api._bounds = web.Api.get_launch_settings_bounds(None)  # What the launcher itself says.
    slider = "document.getElementById('ram-slider')"

    def starts_at(saved: str | None, amount: int, label: str) -> None:
        keep = "removeItem('maestro.memoryMb')" if saved is None else f"setItem('maestro.memoryMb', {json.dumps(saved)})"
        js(f"window.old = true; localStorage.{keep}; location.reload()")
        expect(f"saved memory {saved!r} starts at {label}",
               f"!window.old && window.Maestro && {slider}.min === '1024' && {slider}.value === '{amount}' && Maestro.memoryMb() === {amount}"
               f" && document.getElementById('ram-value').textContent === '{label}'")

    for unusable in (None, "", "512", "1023", "0", "-4096", "1536.5", "99999", "Infinity", "lots"):
        starts_at(unusable, 2048, "2.0 GB")
    for chosen, label in ((1024, "1.0 GB"), (4096, "4.0 GB"), (16384, "16.0 GB")):
        starts_at(str(chosen), chosen, label)
    js(f"{slider}.value = '512'; {slider}.dispatchEvent(new Event('input'))")
    expect("the slider ends at 1 GB", "localStorage.getItem('maestro.memoryMb') === '1024' && Maestro.memoryMb() === 1024")


def shortcut_scenario(api: Fixture, js, expect) -> None:
    api._wanted = {"version": "1.20.1", "variant": "pack:pack-example", "label": "Example · 1.20.1", "loader": "fabric"}
    plays = len(api._plays)
    js("esc(); window.__maestro.instances.onLaunchRequest({})")
    expect("a shortcut selects its instance", "window.Maestro.selection().variant === 'pack:pack-example'")
    end = time.monotonic() + 5
    while len(api._plays) == plays and time.monotonic() < end:
        time.sleep(0.05)
    if [play[:2] for play in api._plays[plays:]] != [("1.20.1", "pack:pack-example")]:
        raise AssertionError(f"The shortcut played: {api._plays[plays:]}")
    expect("its checks", "!el('preflight').hidden")
    js("esc(); press('instances-toggle')")
    expect("the instance's own page", "el('instance-icon')")
    js("press('instance-icon')")
    expect("its picture", "document.querySelector('.instance-icon--large') && document.querySelector('#private-profile .instance-icon')")
    js("press('instance-shortcut')")
    expect("a shortcut is confirmed", "el('instances-panel').innerText.includes('pack:pack-example is on your Desktop.')")
    js("press('instance-icon-remove')")
    expect("the picture is gone", "!document.querySelector('.instance-icon') && el('instance-icon').textContent === 'Choose a picture…'")
    js("esc()")


def screenshots_scenario(api: Fixture, js, expect) -> None:
    js("esc(); press('instances-toggle')")
    expect("instances for screenshots", "el('instance-tab-screenshots')")
    js("press('instance-tab-screenshots')")
    expect("small pictures", "document.querySelectorAll('.g-tile img').length === 2 && document.querySelectorAll('.g-tile')[2].innerText === 'Damaged'")
    js("document.querySelectorAll('.g-tile')[1].click()")
    expect("the viewer opens", "!el('viewer').hidden && !el('viewer-image').hidden && el('viewer-title').textContent.includes('<b>Valley</b>')"
           " && !el('viewer-previous').disabled && document.activeElement.id === 'viewer-close'")
    js("press('viewer-copy')")
    expect("a failed copy is said", "el('viewer-note').textContent === 'Clipboard busy'")
    js("key('ArrowLeft')")
    expect("arrow keys", "el('viewer-previous').disabled && el('viewer-note').textContent === ''")
    js("press('viewer-delete')")
    expect("delete asks", "el('viewer-delete').textContent === 'Press again to delete'")
    js("press('viewer-delete')")
    expect("deleted and on to the next", "document.querySelectorAll('.g-tile').length === 2 && !el('viewer').hidden && el('viewer-note').textContent.includes('Recycle Bin')")
    js("""(function () { var api = window.pywebview.api, real = api.screenshot_do;
        api.screenshot_do = function (action) {
          if (action !== 'delete') return real.apply(api, arguments);
          api.screenshot_do = real;
          return new Promise(function (done) { window.finishDelete = function () { done({ok: true}); }; });
        }; })(); key('ArrowLeft'); press('viewer-delete'); press('viewer-delete'); key('ArrowRight'); finishDelete()""")
    expect("a picture deleted while another is shown goes too", "document.querySelectorAll('.g-tile').length === 1 && !el('viewer').hidden"
           " && el('viewer-previous').disabled && el('viewer-next').disabled && !el('viewer-delete').disabled")
    js("esc()")
    expect("Escape closes only the viewer", "el('viewer').hidden && !el('instances-panel').hidden")
    if api._shots_gone != ["s0.png"]:
        raise AssertionError(f"Wrong screenshots deleted: {api._shots_gone}")
    js("esc()")


def pack_scenario(api: Fixture, js, expect) -> None:
    js("esc(); Maestro.selectInstance({variant:'pack:pack-example', version:'1.20.1'}); press('instances-toggle')")
    expect("a modpack can be updated", "el('instance-pack-update')")
    js("press('instance-pack-update')")
    expect("the newest pack says so", "el('instance-pack-version').innerText.includes('newest version') && el('instance-pack-save').disabled")
    js("press('instance-cancel')")
    api._pack_news = [{"id": "bad", "label": "<b>1.5</b>"}, {"id": "good", "label": "2"}]
    js("press('instance-pack-update')")
    expect("newer versions to pick from", "el('instance-pack-version').options[0].text === '<b>1.5</b>' && !el('instance-pack-save').disabled")
    js("press('instance-pack-file')")
    expect("closing the file picker changes nothing", "!el('instance-pack-file').disabled && !el('instance-pack-save').disabled")
    js("press('instance-pack-save')")
    expect("a failed update can be repeated", "el('instances-panel').innerText.includes('Not updated') && !el('instance-pack-save').disabled")
    js("el('instance-pack-version').value = 'good'; press('instance-pack-save')")
    expect("an update selects the new version", "Maestro.selection().version === '1.21.4' && el('instance-pack-update') && el('instances-panel').innerText.includes('is now version 2')")
    if api._pack_updates != ["", "bad", "good"]:
        raise AssertionError(f"Wrong pack updates: {api._pack_updates}")
    js("Maestro.selectInstance({variant:'optimized', version:'1.21.1'}); esc(); Maestro.refreshVersions()")


def undo_scenario(api: Fixture, js, expect) -> None:
    js("esc(); press('mods-toggle')")
    expect("no undo without an update", "el('mods-panel').querySelector('.x-item') && el('mods-undo').hidden")
    api._undo = 1
    js("btn('mods-panel', 'Refresh').click()")
    expect("an update can be undone", "!el('mods-undo').hidden && !el('mods-undo').disabled")
    js("press('mods-undo')")
    expect("undone, and said so", "el('mods-undo').hidden && el('mods-panel').innerText.includes('Put back 1 mod')")


def broken_scenario(api: Fixture, js, expect) -> None:
    """Every call into Python fails outright: each control recovers and says so."""
    says = "Something went wrong inside the launcher"
    # One real exception first, so the stand-in below is known to behave like it.
    js("""window.real = null; window.said = ''; Maestro.bridge.open_instance_folder('1.21.1', 'optimized')
        .then(r => { window.real = r; }); void 0""")
    expect("an exception in Python is an answer", f"window.real && window.real.ok === false && window.real.error.includes('{says}')")
    js("""
        window.working = window.pywebview.api;
        window.fails = [];
        window.repaired = {};
        window.pywebview.api = new Proxy({}, {get: (_, name) => repaired[name] || (() => {
            fails.push(name);
            return Promise.reject(new Error('fixture'));
        })});
        void 0
    """)
    status = f"el('job-status').textContent.includes('{says}')"
    panel = "el('{0}-panel').innerText.includes('" + says + "')"

    js("esc(); __maestro.repair.onStarted(); el('job-cancel').click()")
    expect("a failed Cancel can be pressed again", f"fails.includes('cancel_repair') && !el('job-cancel').disabled && {status}")
    js("__maestro.repair.onFinished(); __maestro.job.onBusy(true); __maestro.job.onBusy(false); press('play-button')")
    expect("a failed Play says so", f"fails.includes('play') && !el('play-button').disabled && {status}")
    js("press('about-toggle'); press('about-check-update')")
    expect("a failed release check can be repeated", "!el('about-check-update').disabled && el('about-check-update').textContent.includes('failed')")

    js("""press('content-toggle'); el('content-search-input').value = 'x'; press('content-search-button')""")
    expect("a failed search says so", panel.format("content"))
    js("""__maestro.content.onResults({results:[{slug:'x', title:'X', author:'a', downloads:1}]});
          el('content-results').querySelector('.content-panel__result-install').click()""")
    expect("a failed install can be repeated", "el('content-results').querySelector('.content-panel__result-install').dataset.state === 'not-installed'")

    js("repaired.mods_list = working.mods_list; esc(); press('mods-toggle')")
    expect("mods listed", "btn('mods-panel', 'Check for updates') && !btn('mods-panel', 'Check for updates').disabled && el('mods-panel').querySelector('.x-item')")
    for name in ("Check for updates", "Update all"):
        js(f"btn('mods-panel', '{name}').click()")
        expect(f"a failed {name} can be repeated", f"!btn('mods-panel', '{name}').disabled && {panel.format('mods')}"
               " && !el('mods-panel').querySelector('.x-progress:not([hidden])')")
    js("el('mods-panel').querySelector('.x-item .x-switch-button').click()")
    expect("a failed mod switch works again", f"fails.includes('mods_set_enabled') && !el('mods-panel').querySelector('.x-item .x-switch-button').disabled && {panel.format('mods')}")
    js("window.bin = el('mods-panel').querySelector('.x-item .x-icon-button'); bin.click()")
    expect("a failed delete says so", f"fails.includes('mods_delete') && {panel.format('mods')}")
    js("bin.click()")
    expect("a failed delete can be repeated", "fails.filter(name => name === 'mods_delete').length === 2")
    js("__maestro.modManager.onProgress({key:'1.21.1|optimized', status:'x', percent:1}); btn('mods-panel', 'Cancel').click()")
    expect("a failed update Cancel can be repeated", "fails.includes('mods_cancel') && !btn('mods-panel', 'Cancel').disabled")
    js("__maestro.modManager.onUpdateFailed({key:'1.21.1|optimized', message:''}); btn('mods-panel', 'Import modpack').click(); btn('mods-panel', 'Look up').click()")
    expect("a failed look up says so", f"!btn('mods-panel', 'Look up').disabled && {panel.format('mods')}")
    js("__maestro.packImport.onPreview({kind:'modrinth', title:'F', versions:[{id:'t', label:'E'}], selected:0}); btn('mods-panel', 'Install').click()")
    expect("a failed pack install can be repeated", f"fails.includes('packs_install') && !btn('mods-panel', 'Install').disabled && {panel.format('mods')}")

    js("press('servers-toggle')")
    expect("a failed server list says so", panel.format("servers"))
    js("btn('servers-panel', 'Refresh').click()")
    expect("a failed server check can be repeated", "fails.includes('servers_ping') && !btn('servers-panel', 'Refresh').disabled")
    js("btn('servers-panel', 'Add server').click()")
    expect("a form without versions can still be sent", "!btn('servers-panel', 'Save').disabled")
    js("btn('servers-panel', 'Save').click()")
    expect("a failed server save can be repeated", f"fails.includes('servers_save') && !btn('servers-panel', 'Save').disabled && {panel.format('servers')}")

    js("press('friends-toggle'); press('friends-tab-add'); el('friends-input').value = 'MF-ABCDE-12345'; press('friends-send')")
    expect("a failed friend request can be repeated", f"fails.includes('friends_add') && !el('friends-send').disabled && {panel.format('friends')}")

    js("press('instances-toggle')")
    expect("a failed instance load says so", panel.format("instances"))
    js("repaired.get_instance_info = working.get_instance_info; press('instance-refresh')")
    expect("instance shown", "el('instance-backup')")
    js("press('instance-backup')")
    expect("a failed backup can be repeated", f"fails.includes('instance_action') && !el('instance-backup').disabled && {panel.format('instances')}")
    js("press('instance-tab-launch'); el('instance-memory').value = '2048'; el('instance-memory').dispatchEvent(new Event('change'))")
    expect("a failed memory change can be repeated", f"fails.includes('set_instance_memory') && !el('instance-memory').disabled && {panel.format('instances')}")
    js("window.pywebview.api = working; __maestro.job.onBusy(true); __maestro.job.onBusy(false); esc()")


def hunt_scenario(api: Fixture, js, expect) -> None:
    """The bugs found by the hunt after v1.11.0. Each is tried even when an earlier one is back."""
    broken = []

    def soft(label: str, condition: str, wait: float = 1.5) -> None:
        end = time.monotonic() + wait
        while not js("Boolean(" + condition + ")"):
            if time.monotonic() > end:
                broken.append(label)
                print("BACK", label, flush=True)
                return
            time.sleep(0.03)
        expect(label, "true")

    def change(name: str, value: str) -> str:
        return f"el('{name}').value = '{value}'; el('{name}').dispatchEvent(new Event('change'));"

    def open_instance(version: str, variant: str) -> None:
        js(f"esc(); Maestro.selectInstance({{variant: '{variant}', version: '{version}'}}); press('instances-toggle')")
        expect(f"{variant} is open", "el('instance-settings')?.offsetWidth")

    # Stand-ins for single calls into Python. later(name) waits until answer(name, value) is called.
    js("""
        window.kept = window.pywebview.api;
        window.fakes = {};
        window.asked = {};
        window.waits = {};
        window.pywebview.api = new Proxy({}, {get: (_, name) => fakes[name] || kept[name]});
        window.later = name => { asked[name] = 0; waits[name] = [];
            fakes[name] = () => { asked[name] += 1; return new Promise(done => waits[name].push(done)); }; };
        window.answer = (name, value) => waits[name].shift()(value);
        void 0
    """)
    instance = "instance:" + "a" * 32
    text = "el('instances-panel').innerText"

    # A small window, and the buttons of the pre-flight check in a long language.
    api._new = True
    js("Maestro.refreshVersions()")
    expect("the guide is there", "!el('guide').hidden")
    # A hidden window tells no ResizeObserver, so measure as a resize does.
    js("press('settings-toggle'); dispatchEvent(new Event('resize'))")
    soft("a panel has room while the guide is shown", "innerHeight > 700 || el('settings-panel').clientHeight > 200")
    js("esc(); press('guide-skip')")
    js("""__maestro.preflight.onResult({checks: [{status: 'warn', title: 'A', detail: '', fix: 'auto_fix_ram'}, {status: 'warn', title: 'B', detail: '', fix: 'repair'},
            {status: 'warn', title: 'C', detail: '', fix: 'install_missing'}, {status: 'warn', title: 'D', detail: '', fix: 'open_mods'}],
            recommendedMemoryMb: 2048, request: {version: '1.20.1', variant: 'pack:pack-example', join: null}});
          el('preflight').querySelectorAll('.report__actions button').forEach(b => { b.textContent += ' και κάτι ακόμα'; })""")
    soft("the buttons of the check stay inside the card", "[...el('preflight').querySelectorAll('button')].every(b => b.getBoundingClientRect().right <="
         " el('preflight').firstElementChild.getBoundingClientRect().right)")
    js("Maestro.selectInstance({variant: 'optimized', version: '1.21.1'}); press('preflight-mods')")
    soft("Open Mods shows the version that was checked", "!el('mods-panel').hidden && Maestro.selection().variant === 'pack:pack-example'")

    # Content: results belong to one version.
    js("esc(); Maestro.selectInstance({variant: 'optimized', version: '1.21.1'}); press('content-toggle'); el('content-search-input').value = 'x'; press('content-search-button')")
    row = "el('content-results').querySelector('[data-project=p3]')"
    expect("results", f"{row}")
    js(f"__maestro.content.onInstallComplete({{project: 'p3'}}); {row}.querySelector('.content-panel__result-title').click()")
    expect("the page of an installed mod", "el('content-details').querySelector('.content-panel__result-install')")
    soft("it says Installed there too", "(b => b.disabled && b.textContent === 'Installed')(el('content-details').querySelector('.content-panel__result-install'))")
    js("esc(); Maestro.selectInstance({variant: 'pack:pack-example', version: '1.20.1'}); press('content-toggle')")
    soft("another version starts without the old results", f"!{row} && !el('content-hint').hidden")
    js("__maestro.content.onResults({results: [{slug: 'late', title: 'L', author: 'a', downloads: 1}]})")
    soft("nor with late ones", "!el('content-results').querySelector('[data-project=late]')", 0.2)
    js("esc(); Maestro.selectInstance({variant: 'vanilla', version: '1.21.1'})")
    soft("where mods for Vanilla go is told right", "!el('content-vanilla-note').textContent.includes('Fabric or Optimized.') || el('content-vanilla-note').textContent.includes('Shaders need')")

    # Mods.
    js("Maestro.selectInstance({variant: 'optimized', version: '1.21.1'}); press('mods-toggle')")
    expect("mods of Optimized", "el('mods-panel').querySelector('.x-item')")
    js("__maestro.modManager.onProgress({key: '1.20.1|fabric', status: 'x', percent: 5})")
    soft("the update of another instance is not shown here", "!el('mods-panel').querySelector('.x-progress:not([hidden])')", 0.2)
    js("__maestro.modManager.onUpdateFailed({key: '-', message: ''}); btn('mods-panel', 'Import modpack').click(); later('packs_pick_file')")
    js("btn('mods-panel', 'Choose file').click(); btn('mods-panel', 'Choose file').click()")
    soft("a double click opens one file dialog", "asked.packs_pick_file === 1")
    js("answer('packs_pick_file', {ok: false, cancelled: true}); later('packs_install');"
       "__maestro.packImport.onPreview({kind:'modrinth', title:'F', versions:[{id:'t', label:'E'}], selected:0}); btn('mods-panel', 'Install').click()")
    js("__maestro.packImport.onError({drop: true, message: 'Not a file'})")
    soft("a wrong drop leaves the running install alone", "btn('mods-panel', 'Install').disabled && !el('mods-panel').innerText.includes('Not a file')", 0.2)
    js("answer('packs_install', {ok: false, error: 'x'}); delete fakes.packs_install; delete fakes.packs_pick_file")

    # Servers.
    js("""esc(); later('servers_import_scan'); press('servers-toggle'); btn('servers-panel', 'Import from').click();
          btn('servers-panel', 'Cancel').click(); btn('servers-panel', 'Import from').click()""")
    found = "{ok: true, folder: 'f', warnings: [], candidates: [{name: 'One', address: 'a', source: 's'}]}"
    js(f"answer('servers_import_scan', {found}); answer('servers_import_scan', {found})")
    expect("servers to import", "el('servers-panel').querySelector('.x-item--check')")
    time.sleep(0.1)
    soft("each server is listed once", "el('servers-panel').querySelectorAll('.x-item--check').length === 1", 0.2)
    js("btn('servers-panel', 'Cancel').click(); later('extra_version_choices'); later('servers_save'); btn('servers-panel', 'Add server').click()")
    soft("no saving before the versions are known", "btn('servers-panel', 'Save').disabled", 0.2)
    js("answer('extra_version_choices', {ok: true, choices: []})")
    soft("and saving after", "!btn('servers-panel', 'Save').disabled")
    js("btn('servers-panel', 'Cancel').click(); later('servers_delete')")
    js("(b => { b.click(); b.click(); })(el('servers-panel').querySelector('[aria-label^=Delete]'))")
    soft("a double click asks once about deleting", "asked.servers_delete === 1")
    js("esc(); fakes = {}; void 0")

    # Friends.
    js("press('friends-toggle')")
    expect("a friend", "el('friends-panel').querySelector('[aria-label^=\"Nickname\"]')")
    js("el('friends-panel').querySelector('[aria-label^=\"Nickname\"]').click(); fakes.friends_send_mods = () => Promise.resolve({ok: false, cancelled: true});"
       "btn('friends-panel', 'Send my mods').click()")
    time.sleep(0.2)
    soft("a cancelled send says nothing", "!el('friends-panel').innerText.includes('Looking up your mods')", 0.3)
    js("esc(); fakes = {}; void 0")

    # Settings of another instance.
    open_instance("1.21.1", instance)
    js("__maestro.versions.onLoaded({versions: [{version: '1.21.1', optimizedInstalled: true, fabricInstalled: true, vanillaInstalled: true}],"
       f" packs: [], instances: {json.dumps(api._instances)}}})")
    expect("the instance again", "el('instance-settings')?.offsetWidth")
    js("press('instance-settings')")
    soft("Optimized and Fabric can both be copied from", "(o => o.some(n => n.endsWith('Optimized')) && o.some(n => n.endsWith('Fabric')))([...el('settings-from').options].map(n => n.textContent))")
    js("press('transfer-back'); fakes.settings_look = () => Promise.resolve({ok: false, error: 'Locked'}); press('instance-new')")
    js(change("settings-from", "0"))
    expect("a failed look says so", f"{text}.includes('Locked')")
    soft("nothing is created without the settings that were asked for", "el('instance-save').disabled", 0.3)
    js(change("settings-from", ""))
    soft("without settings it goes on", "!el('instance-save').disabled")
    js("fakes = {}; void 0")

    # Another launcher.
    js("press('instance-import')")
    expect("the import page", "el('launchers-pick')?.offsetWidth")
    js("later('launchers_pick'); el('launchers-pick').click(); el('launchers-pick').click()")
    soft("a double click opens one folder dialog", "asked.launchers_pick === 1")
    js("answer('launchers_pick', {ok: false, cancelled: true}); delete fakes.launchers_pick; void 0")
    time.sleep(0.1)
    js("press('launchers-pick')")
    boxes = "[...document.querySelectorAll('#launchers-results input')]"
    expect("instances to import", f"{boxes}.length === 3")
    js(f"later('launchers_import'); {boxes}[1].click(); press('launchers-import')")
    soft("the ticks are locked while it copies", f"{boxes}.every(b => b.disabled)")
    js("esc(); press('instances-toggle')")
    expect("left and back", "el('instance-new')?.offsetWidth")
    js("press('instance-new'); press('instance-import')")
    expect("the import page again", f"{boxes}.length === 3")
    soft("it still says what is copied", f"{text}.includes('Copying.') && {boxes}.map(b => Number(b.checked)).join('') === '010'")
    js("__maestro.launchers.onComplete({ok: false, error: 'Stopped'})")
    soft("a failed import can be repeated", f"{boxes}.map(b => Number(b.disabled)).join('') === '001' && !el('launchers-import').disabled")
    js("fakes = {}; void 0")

    # Worlds, screenshots, launch options, deleting, modpacks.
    api._worlds = [{"root": "own", "folder": name, "name": name, "size": 1, "version": "1.21.1", "lastPlayed": 0, "readable": opens, "opens": opens}
                   for name, opens in (("good", True), ("bad", False))]
    open_instance("1.21.1", instance)
    js("fakes.world_action = () => Promise.resolve({ok: false, error: 'Disk full'}); press('instance-tab-worlds')")
    play = "[...el('worlds-drop').querySelectorAll('[data-key^=\"world/\"]')].map(w => Number(w.querySelector('.x-button--primary').disabled)).join('')"
    expect("a world that can't be opened", f"{play} === '01'")
    js("btn('worlds-drop', 'Back up').click()")
    expect("a failed backup says so", f"{text}.includes('Disk full')")
    soft("a world that can't be opened stays so", f"{play} === '01'", 0.2)
    js("""fakes.screenshots_list = offset => { if (offset) return Promise.resolve({ok: false, error: 'Gone'});
              __maestro.screenshots.onList({offset: 0, total: 9, shots: [{place: 'own', name: 'a.png', taken: 1}]}); return Promise.resolve({ok: true}); };
          press('instance-tab-screenshots')""")
    expect("more screenshots", "el('screenshots-more')")
    js("press('screenshots-more')")
    expect("a failed page says so", f"{text}.includes('Gone')")
    soft("Show more can be repeated", "!el('screenshots-more').disabled")
    js("press('instance-tab-launch'); el('instance-java-options').value = '-Xmx9G'; press('instance-java-options-save')")
    expect("refused", f"{text}.includes('Leave out -Xmx.')")
    soft("a refused option stays to be corrected", "el('instance-java-options').value === '-Xmx9G' && !el('instance-java-options-save').disabled")
    js("press('instance-tab-manage'); fakes.instance_contents = () => Promise.resolve({ok: false, error: 'Unreadable'}); press('instance-delete')")
    expect("deleting something unreadable", f"{text}.includes('Unreadable')")
    soft("it is not still looking", f"!{text}.includes('Looking at what')", 0.2)
    js("fakes = {}; Maestro.refreshVersions(); void 0")
    expect("the modpack is listed", "Maestro.instanceChoices().private.some(i => i.variant === 'pack:pack-example')")
    open_instance("1.20.1", "pack:pack-example")
    js("later('pack_versions'); later('pack_update'); press('instance-pack-update'); press('instance-pack-file')")
    expect("updating from a file", "asked.pack_update === 1")
    js("__maestro.instances.onPackVersions({variant: 'pack:pack-example', versions: [{id: 'n', label: 'New'}]});"
       "answer('pack_update', {ok: false, cancelled: true})")
    soft("versions that came meanwhile are not lost", "el('instance-pack-version').innerText.includes('New') && !el('instance-pack-save').disabled")

    # Storage.
    js("esc(); fakes = {}; press('settings-toggle'); document.querySelector('[data-section=storage]').click()")
    expect("measured", "el('storage-keep')")
    js(change("storage-keep", "5"))
    expect("measured again", "el('storage-keep')?.value === '5' && el('storage-clean')")
    js("__maestro.storage.onReport({keep: 1, totals: [], items: [{id: 'old', label: 'Late report', size: 1, count: 1, usedBy: ''}]})")
    soft("a late answer about another number is not shown", "!el('storage-view').innerText.includes('Late report')", 0.2)
    js("window.pywebview.api = kept; esc(); Maestro.selectInstance({variant: 'optimized', version: '1.21.1'})")
    if broken:
        raise AssertionError("Back again: " + "; ".join(broken))


def big_scenario(api: Fixture, js, expect) -> None:
    """Hundreds of mods and servers: quick to show, and nothing jumps when one of them changes."""
    mods = {"key": "", "title": "Fabric", "mods": [
        {"fileName": f"mod-{i}.jar", "name": f"Mod {i}", "version": "1", "enabled": True, "iconUrl": "", "modrinth": True}
        for i in range(400)]}
    js("el('mods-toggle').click()")
    expect("mods list answered", "document.querySelector('#mods-panel .x-item, #mods-panel .x-empty')")
    api._big = mods
    js("[...document.querySelectorAll('#mods-panel button')].find(b => b.textContent === 'Refresh').click()")
    expect("400 mods are listed", "document.querySelectorAll('#mods-panel .x-list > .x-item').length === 400")
    js("window.modList = document.querySelector('#mods-panel .x-list'); modList.scrollTop = 5000")
    took = js("""(() => { const start = performance.now(), payload = JSON.parse(el('mods-panel').dataset.big);
        __maestro.modManager.onList(payload); modList.getBoundingClientRect(); return performance.now() - start })()""") \
        if js(f"el('mods-panel').dataset.big = {json.dumps(json.dumps({**mods, 'key': api._mods_key}))}; true") else 9999
    expect(f"and shown again quickly ({took:.0f} ms)", str(took < 700).lower())
    expect("where the list was", "Math.abs(modList.scrollTop - 5000) < 200")
    api._big = None
    js("el('mods-toggle').click()")

    api._servers = [{"id": f"s{i}", "name": f"Server {i}", "address": f"s{i}.example", "versionLabel": "Fabric"} for i in range(150)]
    js("el('servers-toggle').click()")
    rows = "document.querySelectorAll('#servers-panel .x-list > .x-item--server')"
    expect("150 servers are listed", f"{rows}.length === 150")
    js(f"window.untouched = {rows}[1]; {rows}[0].querySelectorAll('button')[1].focus()")
    js("__maestro.serverList.onPing({more: true, results: {s0: {online: true, motd: 'Hello', players_online: 1, players_max: 2}}})")
    expect("one answer changes one row", f"{rows}[0].textContent.includes('Hello') && {rows}[1] === untouched")
    expect("the others still say so", f"{rows}[1].textContent.includes('Checking')")
    expect("and the focus stays", f"document.activeElement === {rows}[0].querySelectorAll('button')[1]")
    js("__maestro.serverList.onPing({results: Object.fromEntries(Array.from({length: 150}, (_, i) => ['s' + i, {online: false, error: 'Off'}]))})")
    expect("all answered", f"[...{rows}].every(row => row.textContent.includes('Off'))")
    api._servers = None
    js("el('servers-toggle').click()")


def small_scenario(api: Fixture, js, expect) -> None:
    """A Full HD screen at 200% leaves 960x492: everything still has to be in reach."""
    window = api._window
    normal = js("devicePixelRatio")
    screens, scale = placement.screens()
    widest = int((screens[0][2] - screens[0][0]) / scale) if screens else 1280
    window.resize(960, 492)
    window.show()  # WebView2 does not lay a hidden page out again.
    expect("small window is zoomed out", f"innerWidth >= 1000 && innerHeight >= 590 && devicePixelRatio < {normal} - 0.01")
    js("""window.outside = selector => [...document.querySelectorAll(selector)].filter(node => {
             const box = node.getBoundingClientRect();
             return box.width && (box.left < 0 || box.top < 0 || box.right > innerWidth + 1 || box.bottom > innerHeight + 1);
          }).map(node => node.id || node.className)""")
    status_bar(js, expect, "in a small window")
    js("__maestro.play.onLaunching({pid: 7})")
    expect("nothing on Home is cut off", "el('log-toggle').offsetWidth && !outside('button, .status__value, .account').length")
    for toggle in ("content", "settings", "about", "account", "mods", "servers", "friends", "instances", "log"):
        if not js(f"Boolean(document.getElementById('{toggle}-toggle'))"):
            continue
        js(f"document.getElementById('{toggle}-toggle').click()")
        expect(f"{toggle} opens in a small window", f"!document.getElementById('{toggle}-panel').hidden")
        expect(f"{toggle} panel is whole", f"!outside('#{toggle}-panel').length && el('{toggle}-panel').clientHeight > 60")
        js(f"document.getElementById('{toggle}-toggle').click()")
    js("esc(); press('account-toggle'); press('account-skin')")
    expect("the Skin panel is whole in a small window", "document.querySelectorAll('.wardrobe__tile').length === 3 && !outside('#skins-panel').length && el('skins-panel').clientHeight > 200")
    js("document.querySelector('.wardrobe__pick').click()")
    skins_look(js, expect, "in a small window")
    js("esc(); __maestro.play.onExited({pid: 7})")
    # Windows makes no window wider than the screen, and GitHub's screen has only 1024 px.
    window.resize(1280, 760)
    expect(f"a bigger window is back to normal on a screen of {widest} px",
           f"Math.abs(devicePixelRatio - {normal}) < 0.01 && innerWidth > {min(1280, widest) - 80} && innerWidth < 1300")
    window.hide()


def scenario(api: Fixture, passed: list[str], failures: list[str]) -> None:
    window = api._window
    js = window.evaluate_js

    def expect(label: str, condition: str) -> None:
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if js("Boolean(" + condition + ")"):
                passed.append(label)
                print("PASS", label, flush=True)
                return
            time.sleep(0.05)
        raise AssertionError(label)

    try:
        if not window.events.loaded.wait(20):
            raise AssertionError("Page did not load")
        js("""
            window.el = id => document.getElementById(id);
            window.press = id => el(id).click();
            window.btn = (id, name) => Array.from(el(id).querySelectorAll('button'))
                .find(b => b.textContent.trim().startsWith(name) && b.getClientRects().length);
            window.esc = () => document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}));
            window.key = name => document.activeElement.dispatchEvent(new KeyboardEvent(
                'keydown', {key: name, bubbles: true, cancelable: true}));
            window.rect = id => el(id).getBoundingClientRect();
            window.queryVersions = text => {
                el('version-search').value = text;
                el('version-search').dispatchEvent(new Event('input'));
            };
            void 0
        """)
        expect("bridge loaded", "window.Maestro && Maestro.selection()?.variant === 'optimized'")
        expect("account restored", "el('account-label').textContent === 'Alpha'")
        links_scenario(api, js, expect)
        for panel in ("settings", "content", "about", "account"):
            js(f"press('{panel}-toggle')")
            expect(panel, f"!el('{panel}-panel').hidden")
        expect("the account menu covers the rail", "(() => { const menu = rect('account-panel');"
               " const under = [...document.querySelectorAll('.rail__item')].map(b => b.getBoundingClientRect())"
               ".map(r => [r.left + r.width / 2, r.top + r.height / 2])"
               ".filter(([x, y]) => x > menu.left && x < menu.right && y > menu.top && y < menu.bottom);"
               " return under.length && under.every(([x, y]) => el('account-panel').contains(document.elementFromPoint(x, y))); })()")
        expect("nothing shows through the account menu", "!getComputedStyle(el('account-panel')).backgroundColor.startsWith('rgba')")
        js("press('account-skin')")
        expect("skin panel", "!el('skins-panel').hidden")
        wardrobe_scenario(api, js, expect)
        capes_scenario(api, js, expect)
        js("""window.__maestro.preflight.onResult({checks:[{status:'block', title:'Incompatible mods',
                detail:'Disable VulkanMod.', fix:'open_mods'}], blocked:true})""")
        expect("renderer conflict blocks launch", "el('preflight-launch').disabled && !el('preflight-mods').hidden")
        js("press('preflight-mods')")
        expect("conflict opens Mods", "el('preflight').hidden && !el('mods-panel').hidden")
        expect("mod list", "el('mods-panel').textContent.includes('Fixture')")
        js("btn('mods-panel','Update all').click()")
        expect("summary survives refresh", "el('mods-panel').querySelector('.x-summary').innerText.includes('Updated fixture')")
        js("press('mods-betas'); btn('mods-panel','Update all').click()")
        expect("betas are opt-in and remembered", "localStorage.getItem('maestro.modBetas') === '1'"
               " && el('mods-panel').querySelector('.x-summary').offsetWidth")
        if api._betas != [False, True]:
            raise AssertionError(f"Wrong beta choice: {api._betas}")
        js("window.__maestro.preflight.onResult({checks:[],blocked:true}); window.__maestro.job.onBusy(false)")
        expect("blocked launch disabled", "el('preflight-launch').disabled")
        expect("modal covers open panel",
               "document.elementFromPoint(rect('mods-panel').left + 20, rect('mods-panel').top + 20).closest('#preflight')")
        js("el('preflight-cancel').focus(); key('Tab')")
        expect("modal traps Tab", "document.activeElement === el('preflight-cancel')")
        js("esc()")
        expect("Escape preserves Mods", "el('preflight').hidden && !el('mods-panel').hidden")
        expect("fast update unlocks", "!el('mods-panel').querySelector('.x-progress:not([hidden])') && !btn('mods-panel','Update all').disabled")
        js("btn('mods-panel','Import modpack').click()")
        js("el('mods-panel').querySelector('input').value='fixture'; btn('mods-panel','Look up').click()")
        expect("pack preview", "btn('mods-panel','Install')")
        js("btn('mods-panel','Install').click()")
        expect("pack installed", "el('mods-panel').innerText.includes('Pack installed')")
        js("press('servers-toggle')")
        expect("fake server loaded", "el('servers-panel').querySelector('[data-state=online]')")
        expect("fast install unlocks", "!el('mods-panel').querySelector('.x-progress:not([hidden])')")
        js("btn('servers-panel','Join').click()")
        expect("Join shows warning", "!el('preflight').hidden && !el('preflight-launch').disabled")
        js("press('preflight-launch')")
        end = time.monotonic() + 5
        while len(api._plays) < 2 and time.monotonic() < end:
            time.sleep(0.05)
        expected = ("1.20.1", "pack:pack-example", 3072, {"host": "example.invalid", "port": 25570})
        if api._plays != [(*expected, False), (*expected, True)]:
            raise AssertionError(f"Incorrect Join replay: {api._plays}")
        passed.append("Join replay")
        js("press('instances-toggle')")
        expect("instance manager", "el('instance-select') && !el('instances-panel').hidden")
        js("press('instance-new')")
        expect("loaders are looked up", "[...el('instance-loader').options].map(o => o.value).join() === 'fabric,quilt,forge,neoforge,vanilla'"
               " && el('instance-loader').value === 'fabric' && el('instance-loader-note').hidden")
        js("press('version-toggle'); queryVersions(''); press('version-other')")
        expect("the version menu opens the form", "el('version-menu').hidden && el('instance-name') && el('instance-loader').options.length === 5")
        js("el('instance-loader').value='neoforge'; el('instance-name').value='Forged'; press('instance-save')")
        expect("another loader is saved and shown", "el('version-label').textContent.includes('Forged')"
               " && document.querySelector('#instances-panel .x-panel__subtitle').textContent.includes('NeoForge')")
        js("press('instance-new'); el('instance-loader').value='fabric'; el('instance-name').value='Sandbox'; press('instance-save')")
        expect("created instance selected", "Maestro.selection().variant.startsWith('instance:') && el('instance-select')")
        expect("separate dock", "el('variant-switch').hidden && !el('private-profile').hidden")
        js("press('instance-rename'); el('instance-name').value='A very long name for a new instance and <b>text'; press('instance-save')")
        expect("rename is plain text", "el('version-label').textContent.includes('<b>') && !el('version-label').children.length && el('instance-select')")
        expect("dock fits", "el('play-button').getBoundingClientRect().left >= 0 && el('private-profile').getBoundingClientRect().right <= innerWidth")
        js("press('instance-tab-launch')")
        js("el('instance-window').value='fullscreen'; el('instance-window').dispatchEvent(new Event('change'))")
        expect("fullscreen is saved", "el('instances-panel').innerText.includes('Window saved') && el('instance-window')?.value === 'fullscreen'")
        js("el('instance-window').value='custom'; el('instance-window').dispatchEvent(new Event('change'))")
        expect("another size asks for it", "el('instance-window-width').offsetWidth && document.activeElement.id === 'instance-window-width'")
        js("el('instance-window-width').value='1000'; el('instance-window-height').value='700'; press('instance-window-save')")
        expect("another size is saved", "el('instance-window')?.value === '1000x700' && !el('instance-window-width')?.offsetWidth")
        js("el('instance-java-options').value='-Xmx9G'; press('instance-java-options-save')")
        expect("a refused Java option says why", "el('instances-panel').innerText.includes('Leave out -Xmx.')")
        js("el('instance-java-options').value='-Da=Untried'; press('instance-java-options-save')")
        expect("options nobody could try yet are not called fine", "(s => s.includes('not tried yet') && !s.includes('Java options saved'))(el('instances-panel').innerText)")
        js("el('instance-java-options').value='-XX:+UseG1GC'; press('instance-java-options-save')")
        expect("Java options are saved", "el('instances-panel').innerText.includes('Java options saved') && el('instance-java-options')?.value === '-XX:+UseG1GC'")
        js("el('instance-memory').value='4096'; el('instance-memory').dispatchEvent(new Event('change'))")
        expect("RAM persisted", "el('instances-panel').innerText.includes('Memory saved') && el('instance-memory').value === '4096' && Maestro.memoryMb() === 3072")
        js("press('instance-tab-packs'); btn('instances-panel', 'Hide').click()")
        expect("hidden pack", "btn('instances-panel', 'Show') && el('instances-panel').innerText.includes('Hidden')")
        js("btn('instances-panel', 'Show').click()")
        expect("available pack", "btn('instances-panel', 'Hide') && el('instances-panel').innerText.includes('Available')")
        js("press('instance-tab-recent')")
        expect("recent playtime", "el('instances-panel').innerText.includes('1 h 5 min')")
        js("btn('instances-panel','Select').click()")
        expect("recent selects without launching", "Maestro.selection().variant === 'optimized' && !el('variant-switch').hidden && el('instance-select')")
        if len(api._plays) != 2:
            raise AssertionError("Selecting an instance started a game")
        js("press('instance-backup')")
        expect("backup completed before acceptance", "el('instances-panel').innerText.includes('Fixture saved')")
        kept = list(api._instances)
        js("esc(); Maestro.selectInstance({variant: 'instance:' + 'a'.repeat(32), version: '1.21.1'}); press('instances-toggle')")
        expect("an instance can be deleted", "el('instance-delete') && el('instance-delete').offsetWidth")
        js("press('instance-delete')")
        expect("says what goes", "el('instances-panel').innerText.includes('2 worlds (<b>Home</b>, Farm), 1 mod, its settings. 3.0 MB')"
               " && document.activeElement.id === 'instance-cancel' && !el('instance-save').disabled")
        js("press('instance-save')")
        expect("another version is selected", "Maestro.selection().variant === 'optimized' && el('instance-select')"
               " && !Maestro.instanceChoices().private.some(i => i.variant.startsWith('instance:'))")
        api._instances = kept
        js("Maestro.refreshVersions()")
        expect("versions listed again", "Maestro.instanceChoices().private.some(i => i.variant.startsWith('instance:'))")
        js("esc(); press('version-toggle'); el('version-list').querySelector('[data-variant^=\"instance:\"]').click()")
        expect("private version picked", "Maestro.selection().variant.startsWith('instance:')")
        js("""window.__maestro.preflight.onResult({checks:[{status:'warn',title:'RAM',detail:'Fixture',fix:'auto_fix_ram'}],
                recommendedMemoryMb:1536, request:{...Maestro.selection(),instanceMemory:true,join:{host:'example.invalid',port:25577}}});
              press('preflight-ram')""")
        expect("preflight leaves global RAM alone", "Maestro.memoryMb() === 3072 && !el('preflight').hidden && el('preflight-ram').hidden")
        if (len(api._plays) != 3 or api._preferences.get("instance:" + "a" * 32) != 1536
                or api._plays[-1][3] != {"host": "example.invalid", "port": 25577}):
            raise AssertionError("Instance RAM fix lost the Join selection")
        js("esc()")
        friends_scenario(api, js, expect)
        bundles_scenario(api, js, expect)
        browse_scenario(api, js, expect)
        needs_scenario(api, js, expect)
        undo_scenario(api, js, expect)
        worlds_scenario(api, js, expect)
        transfer_scenario(api, js, expect)
        import_scenario(api, js, expect)
        storage_scenario(api, js, expect)
        screenshots_scenario(api, js, expect)
        shortcut_scenario(api, js, expect)
        options_scenario(api, js, expect)
        pack_scenario(api, js, expect)
        guide_scenario(api, js, expect)
        crash_scenario(api, js, expect)
        badmod_scenario(api, js, expect)
        broken_scenario(api, js, expect)
        hunt_scenario(api, js, expect)
        js("press('settings-toggle'); document.querySelector('[data-theme-option=slate]').click()")
        expect("theme saved", "document.documentElement.dataset.theme === 'slate' && localStorage.getItem('maestro.theme') === 'slate'")
        js("press('motion-toggle')")
        expect("reduced motion", "document.documentElement.dataset.motion === 'reduced'")
        js("press('about-toggle'); press('about-check-update')")
        expect("failed check is honest", "el('about-check-update').textContent.includes('failed')")
        js("press('about-notes')")
        expect("offline notes", "el('activity-panel').innerText.includes('In this build') && el('activity-panel').innerText.includes('Newer Minecraft…')")
        js("press('activity-history'); __maestro.job.onProgress({status:'Download',current:1024,total:0,unit:'bytes',percent:0})")
        expect("unknown size", "!el('job').hasAttribute('aria-valuenow') && el('job-status').innerText.includes('KiB')")
        js("__maestro.job.onProgress({status:'Download',current:1024,total:2048,unit:'bytes',percent:50})")
        expect("download progress", "el('job').getAttribute('aria-valuenow') === '50'")
        js("__maestro.job.onResult('Test complete')")
        expect("activity summary", "el('job').hidden && el('activity-panel').innerText.includes('Test complete')")
        js("press('activity-clear')")
        expect("activity cleared", "!el('activity-panel').innerText.includes('Test complete')")
        js("esc()")
        expect("focus returns to activity", "document.activeElement.id === 'activity-toggle'")
        js("press('account-toggle'); press('settings-toggle')")
        expect("settings clears account menu", "el('account-panel').hidden && !el('settings-panel').hidden")
        expect("keyboard enters settings", "el('settings-panel').contains(document.activeElement)")
        expect("settings fit", "rect('settings-panel').top >= rect('account-toggle').bottom && "
               "rect('settings-panel').bottom < rect('play-button').top")
        js("document.querySelector('[data-section=game]').click()")
        expect("game settings", "el('ram-slider').offsetWidth && !el('motion-toggle').offsetWidth")
        js("document.querySelector('[data-section=support]').click()")
        expect("support settings", "el('settings-copy-logs').offsetWidth && !el('ram-slider').offsetWidth")
        bug_button(js, expect, "in English")
        js("press('report-bug')")
        end = time.monotonic() + 5
        while api._status_links[-1] != "bug" and time.monotonic() < end:
            time.sleep(0.05)
        if api._status_links != ["discord", "news", "bug"]:
            raise AssertionError(f"Report a bug opened {api._status_links}")
        passed.append("Report a bug opens its page")
        expect("and Settings stays open", "!el('settings-panel').hidden && el('report-bug').offsetWidth")
        js("esc()")
        expect("settings Escape", "el('settings-panel').hidden && document.activeElement.id === 'settings-toggle'")
        js("""__maestro.versions.onLoaded({versions: Array.from({length:200}, (_, i) =>
                 ({version:'1.21.'+i, optimizedInstalled:true}))})""")
        expect("defer closed catalogue", "!el('version-list').querySelector('button')")
        js("press('version-toggle')")
        expect("bounded initial catalogue", "el('version-list').querySelectorAll('button').length === 36")
        expect("search focused", "document.activeElement.id === 'version-search'")
        # Hidden WebView2 can defer native scroll events until the window is shown.
        js("el('version-list').scrollTop = el('version-list').scrollHeight; "
           "el('version-list').dispatchEvent(new Event('scroll'))")
        expect("more releases on scroll", "el('version-list').querySelectorAll('button').length > 36")
        js("queryVersions('missing')")
        expect("no results visible", "el('version-empty').offsetWidth && !el('version-list').querySelector('button')")
        js("queryVersions('1.21.199'); key('ArrowDown')")
        expect("keyboard finds final release", "document.activeElement.closest('[data-version]')?.dataset.version === '1.21.199'")
        expect("install label includes version", "document.activeElement.getAttribute('aria-label') === 'Install Fabric 1.21.199'")
        js("key('Escape')")
        expect("version Escape", "el('version-menu').hidden && document.activeElement.id === 'version-toggle'")
        big_scenario(api, js, expect)
        small_scenario(api, js, expect)
        log_scenario(api, js, expect)  # Shows the window too, which the ones before are not made for.
        language_scenario(api, js, expect)
        memory_scenario(api, js, expect)
        expect("no script errors", "window.pageErrors.length === 0")
    except Exception as exc:
        failures.append(str(exc))
        print("FAIL", exc, flush=True)
        print("Page errors", js("window.pageErrors"), js("window.faults"), flush=True)
    finally:
        window.destroy()


def show_release(name: str, profile: str, port: str) -> int:
    """In its own process: one launcher release's page, and what WebView2 made of it.

    "old" is served as 1.7.1 did, which lets WebView2 keep the files for days.
    """
    import gui_web.app as web

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        site = Path(temp)
        (site / "index.html").write_text(f'<title>{name}</title><link rel="stylesheet" href="page.css"><script src="page.js"></script>')
        (site / "page.css").write_text("html{z-index:%d}" % (1 if name == "old" else 2))
        (site / "page.js").write_text(f'var release = "{name}"; var kept = localStorage.getItem("kept"); localStorage.setItem("kept", "yes")')
        for file in site.iterdir():
            os.utime(file, (time.time() - 5e6,) * 2)
        window = webview.create_window("Maestro release test", str(site / "index.html"), hidden=True)
        options = {"private_mode": False, "http_port": int(port), "storage_path": profile}
        if name == "new":
            web._never_cache_page_files()
            options = {**web.start_options(), **options}

        def report() -> None:
            window.events.loaded.wait(20)
            print("RELEASE", window.evaluate_js("[document.title, getComputedStyle(document.documentElement).zIndex, release, kept].join()"))
            window.destroy()

        watchdog = threading.Timer(30, lambda: os._exit(2))
        watchdog.daemon = True
        watchdog.start()
        webview.start(report, **options)
        watchdog.cancel()
    return 0


def releases(passed: list[str], failures: list[str]) -> None:
    """A page an older launcher left in WebView2's cache is never shown again."""
    with tempfile.TemporaryDirectory(prefix="maestro-releases-", ignore_cleanup_errors=True) as temp:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = str(probe.getsockname()[1])
        env = {**os.environ, "APPDATA": temp}
        for name, expected in (("old", "RELEASE old,1,old,"), ("new", "RELEASE new,2,new,yes"), ("new", "RELEASE new,2,new,yes")):
            result = subprocess.run([sys.executable, __file__, "--release", name, str(Path(temp) / "profile"), port],
                                    capture_output=True, text=True, timeout=60, env=env)
            shown = next((line for line in result.stdout.splitlines() if line.startswith("RELEASE")), result.stderr[-300:])
            label = f"the {name} launcher shows its own page and keeps its settings"
            (passed if shown == expected else failures).append(label)
            print("PASS" if shown == expected else "FAIL", label, "" if shown == expected else repr(shown), flush=True)


def main() -> int:
    if sys.argv[1:2] == ["--release"]:
        return show_release(*sys.argv[2:])
    passed, failures = [], []
    releases(passed, failures)
    with tempfile.TemporaryDirectory(prefix="maestro-webview-", ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        site = root / "site"
        shutil.copytree(WEB, site)
        index = site / "index.html"
        html = re.sub(r'<link [^>]+https://[^>]+>', '', index.read_text(encoding="utf-8"))
        html = html.replace("<head>", """<head>
        <script>
        window.pageErrors = [];
        window.onerror = (message, source, line) => pageErrors.push(message + ' line ' + line);
        window.onunhandledrejection = event => pageErrors.push(String(event.reason));
        </script>""")
        index.write_text(html, encoding="utf-8")
        api = Fixture()
        api._window = webview.create_window("Maestro UI test", str(index), js_api=api,
                                            hidden=True, width=1024, height=640)
        placement.keep_page_whole(api._window)
        watchdog = threading.Timer(150, lambda: os._exit(2))
        watchdog.daemon = True
        watchdog.start()
        webview.start(scenario, (api, passed, failures), private_mode=True, storage_path=str(root / "profile"))
        watchdog.cancel()
    print(f"{len(passed)} passed, {len(failures)} failed")
    return int(bool(failures) or not passed)


if __name__ == "__main__":
    sys.exit(main())
