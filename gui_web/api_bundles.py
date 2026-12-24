"""The starter bundles of the Content panel: small sets of mods that go well together.

The page knows a bundle by its name and a mod by its Modrinth ID. What is in a
bundle, and what of it fits an instance, is core/bundles.py's to say.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from core import bundles
from core.installer import InstallError, Progress
from core.instances import InstanceError
from core.launch import LaunchError
from core.mods import ModError
from gui_web.api_extra import BUSY_MESSAGE, UNEXPECTED

LOG = logging.getLogger("maestro.bundles")


class BundlesApi:
    """Mixed into app.Api."""

    _bundle_cancel: Optional[threading.Event] = None

    def bundle_contents(self, bundle: str) -> dict:
        """The mods of a bundle arrive as bundles.onContents."""
        if bundle not in bundles.BUNDLES:
            return {"ok": False, "error": "Choose one of the bundles first."}
        return self._spawn("maestro-bundle-list", self._bundle_contents_worker, bundle)

    def _bundle_contents_worker(self, bundle: str) -> None:
        try:
            answer = {"mods": [{"id": mod.project_id, "name": mod.title, "about": mod.description}
                               for mod in bundles.contents(bundle)]}
        except ModError as exc:
            answer = {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- the page must still hear back
            LOG.exception("Listing the bundle %s failed", bundle)
            answer = {"error": UNEXPECTED.format(detail=exc)}
        self._push("bundles", "onContents", {"bundle": bundle, **answer})

    def bundle_install(self, bundle: str, chosen: list, version: str, variant: str) -> dict:
        """Add the chosen mods of a bundle to an instance. The outcome arrives as bundles.onComplete."""
        if bundle not in bundles.BUNDLES or not isinstance(chosen, list) or not chosen or not all(isinstance(mod, str) for mod in chosen):
            return {"ok": False, "error": "Tick at least one mod first."}
        if not isinstance(version, str) or not version or not self._x_app()._known_variant(variant):
            return {"ok": False, "error": "Pick a version on the home screen first."}
        cancel = threading.Event()
        if not self._claim(lambda: self._bundle_can_stop(cancel)):
            return {"ok": False, "error": BUSY_MESSAGE}
        return self._start_job("maestro-bundle", self._bundle_worker, bundle, chosen, version, variant, cancel,
                               finish=lambda: self._bundle_can_stop(None))

    def _bundle_can_stop(self, cancel: Optional[threading.Event]) -> None:
        self._bundle_cancel = cancel

    def _bundle_worker(self, bundle: str, chosen: list[str], version: str, variant: str, cancel: threading.Event) -> None:
        self._status("Installing the bundle…")
        directory, report = self._x_game_dir(), self._reporter()

        def on_progress(progress: Progress) -> None:
            self._push("bundles", "onProgress", {"bundle": bundle, "percent": progress.percent})
            report(progress)

        try:
            self._instance_source(directory, version, variant)  # Refuses a version that is a path, or not this instance's.
            if self._x_app()._private_variant(variant) and self._target_details(version, variant, directory)[1] == "vanilla":
                raise InstallError("This Vanilla instance can't use mods. Choose an instance with a mod loader.")
            instance = self._content_instance(version, variant, directory)
            done = bundles.install_bundle(bundle, chosen, version, instance, self._loader_for(version, variant), on_progress, cancel)
        except bundles.BundleCancelled:
            self._push("bundles", "onComplete", {"bundle": bundle, "ok": False, "cancelled": True})
            self._result("Bundle cancelled. Your mods are as they were.")
            return
        except (ModError, InstallError, InstanceError, LaunchError) as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Installing the bundle %s failed", bundle)
            error = UNEXPECTED.format(detail=exc)
        else:
            self._push("bundles", "onComplete", {
                "bundle": bundle, "ok": True, "installed": list(done.installed), "needed": list(done.needed),
                "enabled": list(done.enabled), "already": list(done.already),
                "skipped": [{"name": mod.title, "why": mod.reason} for mod in done.skipped],
            })
            self._result("Bundle finished." if done.installed or done.needed or done.enabled else "Nothing new to install from this bundle.")
            return
        self._push("bundles", "onComplete", {"bundle": bundle, "ok": False, "error": error})
        self._failed(error)

    def bundle_cancel(self) -> dict:
        cancel = self._bundle_cancel
        if cancel is not None:
            cancel.set()
        return {"ok": True}
