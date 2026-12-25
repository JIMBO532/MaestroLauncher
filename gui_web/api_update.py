"""The update check, installing an update, and the links that open in the browser."""

from __future__ import annotations

import logging
import urllib.parse
import webbrowser
from pathlib import Path

from core import update

LOG = logging.getLogger("maestro")

# Where the page's own links go. Only here: the page asks for one by name and never sends an address.
DISCORD_URL = "https://discord.gg/6XG4ANYKCg"
MINECRAFT_NEWS_URL = "https://www.minecraft.net/en-us/article"
BUG_REPORT_URL = "https://discord.com/users/1428753747718176941"


class UpdateApi:
    """Mixed into app.Api."""

    # -- update check ----------------------------------------------------------
    #
    # Startup and manual checks share one request. The page can distinguish
    # a failed check from an up-to-date build without interrupting startup.

    def check_for_update(self) -> dict:
        """Check release notes and update availability outside the job queue."""
        with self._busy_lock:
            if self._checking_update:
                return {"ok": True}
            self._checking_update = True
        result = self._spawn("maestro-update-check", self._check_for_update_worker)
        if not result["ok"]:
            with self._busy_lock:
                self._checking_update = False
        return result

    def _check_for_update_worker(self) -> None:
        report = {"ok": False}
        try:
            release = update.latest_release()
            if release:
                info = release.available
                report = {"ok": True, "version": release.version, "published": release.published,
                          "notes": list(release.notes), "available": info is not None}
                self._update_info = info  # None too: one that was withdrawn must not be installed.
                if info:
                    self._push("update", "onAvailable", {
                        "version": info.latest_version, "url": info.url, "installable": info.installable,
                    })
        except Exception:
            LOG.warning("Release check could not complete.", exc_info=True)
        finally:
            with self._busy_lock:
                self._checking_update = False
            self._push("update", "onChecked", report)

    def open_release_page(self, url: str) -> dict:
        """Open the release page in the system browser.

        Restricted to github.com so this can only ever open what our own
        update check handed back, never an arbitrary page.
        """
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != "github.com":
            return {"ok": False, "error": "Refusing to open a non-GitHub link."}
        webbrowser.open(url)
        return {"ok": True}

    def open_discord(self) -> dict:
        """MaestroLauncher's Discord server, in the browser."""
        return self._open_page(DISCORD_URL)

    def open_minecraft_news(self) -> dict:
        """Minecraft's own news and updates, in the browser."""
        return self._open_page(MINECRAFT_NEWS_URL)

    def open_bug_report(self) -> dict:
        """The developer's Discord profile, to send a message to."""
        return self._open_page(BUG_REPORT_URL)

    @staticmethod
    def _open_page(url: str) -> dict:
        if not webbrowser.open(url):
            return {"ok": False, "error": "Your browser did not open. Try again."}
        return {"ok": True}

    def install_update(self, version: str) -> dict:
        """Confirm, then download, verify, and silently install ``version``.

        Only ever reached from the Update button. ``version`` must match
        what our own check found, so a stale page cannot install something
        other than what it showed.
        """
        info = self._update_info
        if info is None or info.latest_version != version:
            return {"ok": False, "error": "That update is no longer available -- check again."}
        if not info.installable:
            return {"ok": False, "error": "This release can't be installed from here."}
        if self._window is None:
            return {"ok": False, "error": "No window to confirm the update in."}

        size = f" ({info.download_size / 1_048_576:.1f} MB)" if info.download_size else ""
        confirmed = self._confirm(
            "Update MaestroLauncher",
            f"Install MaestroLauncher {info.latest_version}? You have {info.current_version}.\n\n"
            f"The installer{size} will be downloaded from GitHub and checked against its "
            "published SHA-256 before it runs. MaestroLauncher will close while it "
            "installs and reopen when it's done. A running game is not affected.",
            needed=True,
        )
        if not confirmed:
            return {"ok": False, "cancelled": True}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job("maestro-update-install", self._install_update_worker, info)

    def _install_update_worker(self, info: update.UpdateInfo) -> None:
        workdir = self._x_app().data_dir() / "updates"
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            self._status(f"Fetching the checksum for {info.latest_version}...")
            expected = update.fetch_expected_sha256(info.checksum_url)
            path = update.download_installer(
                info.download_url,
                workdir / update.INSTALLER_ASSET_NAME,
                on_progress=self._reporter(),
            )
            self._status(
                f"Starting the {info.latest_version} installer -- Windows may take a moment to check it..."
            )
            update.run_installer(
                info, path, expected, workdir=workdir, wait_pids=update.launcher_pids()
            )
        except update.UpdateError as exc:
            LOG.exception("Update to %s failed", info.latest_version)
            self._update_failed(str(exc), info.url)
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Update to %s failed unexpectedly", info.latest_version)
            self._update_failed(f"The update failed: {exc}", info.url)
            return

        LOG.info("Installer for %s is running; closing so it can replace the exe.", info.latest_version)
        self._status(f"Installing {info.latest_version} -- MaestroLauncher will reopen when it's done.")
        self._quit()

    def _update_failed(self, message: str, release_url: str) -> None:
        self._failed(message)
        self._push("update", "onFailed", {"message": message, "url": release_url})

    def take_update_outcome(self) -> dict:
        """Report, once, how the install started before the last restart
        went -- the installer relaunches us whether it succeeded or not."""
        outcome = update.take_install_outcome(self._x_app().data_dir() / "updates")
        if outcome is None:
            return {"ok": True, "outcome": None}
        if outcome.succeeded:
            LOG.info("Updated to %s", outcome.target_version)
            return {"ok": True, "outcome": {"succeeded": True, "version": outcome.target_version}}
        if outcome.log_path and Path(outcome.log_path).is_file():
            message = (
                f"The update to {outcome.target_version} did not install. "
                f"Details are in {outcome.log_path}."
            )
        else:
            message = (
                f"The update to {outcome.target_version} did not install: the installer never "
                "started. Smart App Control or antivirus most likely blocked it."
            )
        LOG.error(message)
        return {
            "ok": True,
            "outcome": {"succeeded": False, "message": message, "url": outcome.release_url},
        }
