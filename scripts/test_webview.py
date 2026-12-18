"""Exercise the shipped frontend in a private WebView2 with an offline test bridge.

python -B scripts/test_webview.py

The only server is pywebview's loopback server. No launcher API, game files,
real server list, sign-in, or user WebView profile is used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import time

import webview

WEB = Path(__file__).resolve().parents[1] / "gui_web" / "web"


class Fixture:
    """Deliberately sends completion events before returning job acceptance."""

    def __init__(self) -> None:
        self._window = None
        self._plays = []
        self._instances = []
        self._preferences = {}
        self._shown = True

    def _send(self, channel: str, event: str, payload: dict) -> dict:
        self._window.evaluate_js(f"window.__maestro.{channel}.{event}({json.dumps(payload)})")
        return {"ok": True}

    def get_launch_settings_bounds(self) -> dict:
        return {"ok": True, "minMemoryMb": 512, "defaultMemoryMb": 3072}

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

    def packs_attach_dropzone(self) -> dict:
        return {"ok": True}

    def restore_account(self) -> dict:
        return self._send("account", "onSignedIn", {"username": "Alpha", "uuid": "alpha"})

    def get_accounts(self) -> dict:
        return {"ok": True, "accounts": []}

    def get_skin(self) -> dict:
        return self._send("skins", "onProfile", {"username": "Alpha", "uuid": "alpha"})

    def list_versions(self) -> dict:
        return self._send("versions", "onLoaded", {
            "versions": [{"version": "1.21.1", "optimizedInstalled": True}],
            "instances": self._instances,
            "packs": [{"variant": "pack:pack-example", "label": "Example", "name": "Example",
                       "version": "1.20.1", "loader": "fabric"}],
        })

    def get_instance_info(self, version: str, variant: str) -> dict:
        item = next((i for i in self._instances if i["variant"] == variant), None)
        return {
            "ok": True, "name": item["name"] if item else "Optimized", "version": version,
            "variant": variant, "loader": item["loader"] if item else "fabric",
            "shared": not item, "named": bool(item),
            "settings": {"memoryMb": self._preferences.get(variant, 0), "seconds": 0, "lastPlayed": 0},
            "recent": [{"version": version, "variant": "optimized", "lastPlayed": 1000000, "seconds": 3900}],
            "packs": {"resourcepacks": [{"name": "Fixture.zip", "enabled": self._shown}], "shaderpacks": []},
        }

    def instance_action(self, action: str, version: str, variant: str, name: str, loader: str) -> dict:
        result = {"ok": True, "action": action, "directory": "fixture", "message": "Fixture saved"}
        if action in ("create", "rename"):
            item = {"version": version, "variant": "instance:" + "a" * 32,
                    "name": name, "label": name + " · " + version, "loader": loader}
            result["entry"] = item
            self._instances = [item]
        return self._send("instances", "onComplete", result)

    def set_instance_memory(self, version: str, variant: str, amount: int) -> dict:
        self._preferences[variant] = amount
        return {"ok": True}

    def toggle_instance_pack(self, version: str, variant: str, group: str, name: str, enable: bool) -> dict:
        self._shown = enable
        return {"ok": True}

    def mods_list(self, version: str, variant: str) -> dict:
        return self._send("modManager", "onList", {
            "key": f"{version}|{variant}", "title": "Example",
            "mods": [{"fileName": "fixture.jar", "enabled": True, "name": "Fixture", "version": "1"}],
        })

    def mods_update_all(self, version: str, variant: str) -> dict:
        return self._send("modManager", "onUpdateDone", {
            "key": f"{version}|{variant}", "text": "Updated fixture", "updated": ["Fixture"],
        })

    def packs_lookup(self, text: str) -> dict:
        return self._send("packImport", "onPreview", {
            "kind": "modrinth", "title": "Fixture", "versions": [{"id": "test", "label": "Example"}],
            "selected": 0,
        })

    def packs_install(self, request: dict, include_optional: bool) -> dict:
        return self._send("packImport", "onInstalled", {"name": "Example"})

    def servers_list(self) -> dict:
        return {"ok": True, "servers": [{
            "name": "Fixture", "id": "local", "host": "example.invalid", "port": 25570,
            "address": "example.invalid:25570", "versionLabel": "Example", "version": "1.20.1",
            "variant": "pack:pack-example",
        }]}

    def servers_ping(self) -> dict:
        return self._send("serverList", "onPing", {"results": {"local": {"online": True}}})

    def play(self, version: str, variant: str, memory: int, join: dict, accept: bool) -> dict:
        self._plays.append((version, variant, memory, join, accept))
        if accept:
            return {"ok": True}
        return self._send("preflight", "onResult", {
            "checks": [{"status": "warn", "title": "RAM", "detail": "Fixture"}],
            "blocked": False, "request": {"version": version, "variant": variant, "join": join},
        })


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
        for panel in ("settings", "content", "about", "account"):
            js(f"press('{panel}-toggle')")
            expect(panel, f"!el('{panel}-panel').hidden")
        js("press('account-skin')")
        expect("skin panel", "!el('skins-panel').hidden")
        js("""window.__maestro.preflight.onResult({checks:[{status:'block', title:'Incompatible mods',
                detail:'Disable VulkanMod.', fix:'open_mods'}], blocked:true})""")
        expect("renderer conflict blocks launch", "el('preflight-launch').disabled && !el('preflight-mods').hidden")
        js("press('preflight-mods')")
        expect("conflict opens Mods", "el('preflight').hidden && !el('mods-panel').hidden")
        expect("mod list", "el('mods-panel').textContent.includes('Fixture')")
        js("btn('mods-panel','Update all').click()")
        expect("summary survives refresh", "el('mods-panel').querySelector('.x-summary').innerText.includes('Updated fixture')")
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
        js("press('instance-new'); el('instance-name').value='Sandbox'; press('instance-save')")
        expect("created instance selected", "Maestro.selection().variant.startsWith('instance:') && el('instance-select')")
        expect("separate dock", "el('variant-switch').hidden && !el('private-profile').hidden")
        js("press('instance-rename'); el('instance-name').value='A very long name for a new instance and <b>text'; press('instance-save')")
        expect("rename is plain text", "el('version-label').textContent.includes('<b>') && !el('version-label').children.length && el('instance-select')")
        expect("dock fits", "el('play-button').getBoundingClientRect().left >= 0 && el('private-profile').getBoundingClientRect().right <= innerWidth")
        js("press('instance-tab-launch'); el('instance-memory').value='4096'; el('instance-memory').dispatchEvent(new Event('change'))")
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
        js("press('settings-toggle'); document.querySelector('[data-theme-option=slate]').click()")
        expect("theme saved", "document.documentElement.dataset.theme === 'slate' && localStorage.getItem('maestro.theme') === 'slate'")
        js("press('motion-toggle')")
        expect("reduced motion", "document.documentElement.dataset.motion === 'reduced'")
        js("press('about-toggle'); press('about-check-update')")
        expect("failed check is honest", "el('about-check-update').textContent.includes('failed')")
        js("press('about-notes')")
        expect("offline notes", "el('activity-panel').innerText.includes('In this build')")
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
        expect("no script errors", "window.pageErrors.length === 0")
    except Exception as exc:
        failures.append(str(exc))
        print("FAIL", exc, flush=True)
        print("Page errors", js("window.pageErrors"), flush=True)
    finally:
        window.destroy()


def main() -> int:
    passed, failures = [], []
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
        watchdog = threading.Timer(75, lambda: os._exit(2))
        watchdog.daemon = True
        watchdog.start()
        webview.start(scenario, (api, passed, failures), private_mode=True, storage_path=str(root / "profile"))
        watchdog.cancel()
    print(f"{len(passed)} passed, {len(failures)} failed")
    return int(bool(failures) or not passed)


if __name__ == "__main__":
    sys.exit(main())
