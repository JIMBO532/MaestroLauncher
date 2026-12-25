"""The Content panel: searching Modrinth, installing from it, and importing local files."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Sequence

import webview

from core import browse, dependencies, imports, installer, loaders
from core.installer import InstallError, Progress
from core.mods import ModError

LOG = logging.getLogger("maestro")


class ContentApi:
    """Mixed into app.Api."""

    # -- content: Modrinth search, install, local file import ---------------
    #
    # Same fire-and-forget-then-push shape as the version methods above:
    # search and install are both network calls, so both run on a background
    # thread and report back through window.__maestro.content rather than
    # making the page wait on this call's return value.

    def search_content(
        self, query: str, project_type: str, version: str, sort: str = "relevance", category: str = "", offset: int = 0,
        variant: str = "fabric",
    ) -> dict:
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job(
            "maestro-content-search", self._search_content_worker, str(query), project_type, version,
            sort, category, offset if isinstance(offset, int) else 0, variant,
        )

    def _search_content_worker(
        self, query: str, project_type: str, version: str, sort: str = "relevance", category: str = "", offset: int = 0,
        variant: str = "fabric",
    ) -> None:
        self._status(f'Searching Modrinth for "{query}" ({project_type}, {version})...' if query.strip()
                     else f"Asking Modrinth ({project_type}, {version})...")
        try:
            page = browse.search(query, project_type, version, self._loader_for(version, variant), sort, category, offset)
        except Exception as exc:  # noqa: BLE001 -- ModError, or anything that would keep the lock
            if not isinstance(exc, ModError):
                LOG.exception("Searching Modrinth failed unexpectedly")
            self._push("content", "onError", str(exc))
            self._failed(f"Search failed: {exc}")
            return
        payload = [
            {
                "projectId": r.project_id,
                "slug": r.slug,
                "title": r.title,
                "description": r.description,
                "author": r.author,
                "projectType": r.project_type,
                "downloads": r.downloads,
                "iconUrl": r.icon_url,
            }
            for r in page.results
        ]
        self._push("content", "onResults", {"results": payload, "offset": offset, "total": page.total})
        self._result(f"{page.total:,} result(s)" + (f" for “{query}”." if query.strip() else "."))

    def install_content(
        self, project: str, project_type: str, version: str, variant: str = "fabric",
        accepted: Optional[list] = None,
    ) -> dict:
        """Install one project. When it needs other mods too, the page is told which
        (content.onInstallNeeds) and calls again with them in ``accepted``."""
        if not version:
            return {"ok": False, "error": "no version selected"}
        if not self._x_app()._known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job(
            "maestro-content-install", self._install_content_worker, project, project_type, version, variant,
            [item for item in accepted if isinstance(item, str)] if isinstance(accepted, list) else [],
        )

    def _loader_for(self, version: str, variant: str) -> str:
        """Which loader's mods belong in a selection."""
        if not self._x_app()._private_variant(variant):
            return self._x_app().MOD_LOADER
        loader = self._target_details(version, variant, self._directory)[1]
        return loader if loader in loaders.NAMES else self._x_app().MOD_LOADER

    def _content_instance(
        self, version: str, variant: str, directory: Path, *, browse: bool = False, packs: bool = False,
    ) -> Path:
        """Check the target before even migrating or creating a marker."""
        _, _, instance = self._repair_target(version, variant, directory)
        if browse and (instance / "mods").is_dir() and self._instance_running(instance):
            return instance
        self._require_idle(instance)
        if not self._x_app()._private_variant(variant):
            if packs and self._shared_data_running(directory):
                raise InstallError("Close Minecraft first. Built-in versions share resource packs and shaders.")
            self._migrate_for(version, directory)
        if variant == "optimized":
            installer.mark_optimized_instance(instance, version, "install")
        return instance

    def _install_content_worker(
        self, project: str, project_type: str, version: str, variant: str = "fabric", accepted: Sequence[str] = (),
    ) -> None:
        directory = self._directory
        try:
            instance = self._content_instance(
                version, variant, directory, packs=project_type in ("resourcepack", "shader")
            )
        except Exception as exc:  # noqa: BLE001 -- InstallError, or anything that would keep the lock
            LOG.exception("Preparing %s/%s for a content install failed", version, variant)
            self._push("content", "onInstallError", {"project": project, "error": str(exc)})
            self._failed(f"Install failed: {exc}")
            return
        report = self._reporter()
        self._status(f"Installing {project} for {version}...")

        def on_progress(progress: Progress) -> None:
            self._push(
                "content",
                "onInstallProgress",
                {"project": project, "status": progress.status, "percent": progress.percent},
            )
            report(progress)

        try:
            loader = self._loader_for(version, variant)
            plan = dependencies.plan_install(
                project, version, instance, loader=loader, project_type=project_type,
            )
            along = [*plan.extra_projects, *plan.enable]
            if set(along) - set(accepted):
                self._push("content", "onInstallNeeds", {
                    "project": project, "accept": along, "needs": [need.title for need in plan.needs],
                    "enable": [name.removesuffix(".jar.disabled") for name in plan.enable],
                })
                self._status("")
                return
            path = dependencies.install(plan, instance, version, on_progress=on_progress, loader=loader)
        except Exception as exc:  # noqa: BLE001 -- ModError, or anything that would keep the lock
            if not isinstance(exc, ModError):
                LOG.exception("Installing %s failed unexpectedly", project)
            self._push("content", "onInstallError", {"project": project, "error": str(exc)})
            self._failed(f"Install failed: {exc}")
            return
        self._push(
            "content",
            "onInstallComplete",
            {"project": project, "path": str(path), "folder": path.parent.name},
        )
        extra = len(along)
        self._result(f"{path.name} installed into {path.parent.name}/"
                     + (f" with {extra} mod{'s' if extra > 1 else ''} it needs." if extra else "."))

    def pick_content_files(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=True,
                file_types=(self._x_app().LANGUAGE.text("Mods and packs (*.jar;*.zip)"), self._x_app().LANGUAGE.text("All files (*.*)")),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not selection:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "paths": list(selection)}

    def import_content_files(self, paths: list, version: str, variant: str = "fabric") -> dict:
        """Shared by "Add files" (paths from :meth:`pick_content_files`) and
        drag-and-drop (paths from :meth:`on_content_files_dropped`) -- both
        end up with real filesystem paths, so both funnel through here."""
        if not version:
            return {"ok": False, "error": "no version selected"}
        if not isinstance(paths, list) or not paths:
            return {"ok": False, "error": "no files given"}
        if not self._x_app()._known_variant(variant):
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        return self._start_job(
            "maestro-content-import", self._import_content_worker, list(paths), version, variant
        )

    def _import_content_worker(self, paths: list, version: str, variant: str = "fabric") -> None:
        directory = self._directory
        try:
            instance = self._content_instance(
                version, variant, directory, packs=any(str(p).lower().endswith(".zip") for p in paths)
            )
        except Exception as exc:  # noqa: BLE001 -- InstallError, or anything that would keep the lock
            LOG.exception("Preparing %s/%s for an import failed", version, variant)
            self._failed(f"Import failed: {exc}")
            return
        report = self._reporter()
        self._status(f"Importing {len(paths)} file(s)...")

        def on_progress(progress: Progress) -> None:
            self._push("content", "onImportProgress", {"status": progress.status, "percent": progress.percent})
            report(progress)

        try:
            results = imports.import_files(paths, instance, on_progress=on_progress)
        except Exception as exc:  # noqa: BLE001 -- the launcher must not stay locked
            LOG.exception("Importing %s failed unexpectedly", paths)
            self._push("content", "onImportComplete", {"results": [], "summary": str(exc)})
            self._failed(f"Import failed: {exc}")
            return
        payload = [
            {
                "source": result.source.name,
                "ok": result.ok,
                "skipped": result.skipped,
                "error": result.error,
                "summary": result.summary,
            }
            for result in results
        ]
        summary = imports.describe(results)
        self._push("content", "onImportComplete", {"results": payload, "summary": summary})
        # A failure in here is per-file and already in the summary, so it goes
        # up as an error that stays rather than a result that clears itself.
        if any(result.error for result in results):
            self._failed(summary)
        else:
            self._result(summary)

    def on_content_files_dropped(self, event: dict) -> None:
        """Registered on #content-dropzone through ``window.dom`` in
        :func:`create_window`, not through the plain js_api bridge every
        other method here uses -- that is the one place a real filesystem
        path is available for a drop rather than just the file's bytes. See
        the module docstring.
        """
        files = ((event or {}).get("dataTransfer") or {}).get("files") or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if paths:
            self._push("content", "onFilesDropped", {"paths": paths})
