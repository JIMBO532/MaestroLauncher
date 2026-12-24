"""A tiny Modrinth on 127.0.0.1 for the mod tests. Not a test by itself.

    with FakeModrinth() as service:
        service.add("lamp", "LAMP", jar("lamp", depends={"fabric-api": "*"}), requires=["FAPI"])

``core.mods`` is pointed at it while the block runs, so nothing leaves this PC.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from core import mods


def jar(mod_id: str, version: str = "1.0.0", depends: Optional[dict] = None, **extra: Any) -> bytes:
    """The bytes of a Fabric mod that declares what a real one would."""
    data = {"schemaVersion": 1, "id": mod_id, "version": version, "name": mod_id.title(),
            "depends": depends or {}, **extra}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        # Always the same date: with the time of day, two of the same jar made 2 seconds apart have different hashes.
        archive.writestr(zipfile.ZipInfo("fabric.mod.json"), json.dumps(data))
    return stream.getvalue()


class FakeModrinth:
    def __init__(self) -> None:
        self.projects: dict[str, dict] = {}
        self.collection: list[str] = []
        self.versions: list[dict] = []  # newest last
        self.files: dict[str, bytes] = {}
        self.requests: list[str] = []
        self.broken: set[str] = set()  # file names that answer 404
        self.searches: list[dict] = []

    def add(
        self, slug: str, project_id: str, content: bytes, *, version: str = "1.0.0", kind: str = "release",
        requires: tuple | list = (), game: tuple | list = ("1.21.1",), loaders: tuple | list = ("fabric",),
        filename: str = "", project_type: str = "mod", dependencies: Optional[list[dict]] = None,
    ) -> dict:
        """Publish one version, creating the project the first time."""
        self.projects.setdefault(project_id, {
            "id": project_id, "slug": slug, "title": slug.replace("-", " ").title(), "project_type": project_type,
            "description": f"About {slug}", "body": "", "icon_url": None,
        })
        name = filename or f"{slug}-{version}.jar"
        entry = {
            "id": f"{project_id}-{version}", "project_id": project_id, "version_number": version, "name": version,
            "version_type": kind, "game_versions": list(game), "loaders": list(loaders),
            "date_published": f"2026-01-01T00:{len(self.versions) // 60:02d}:{len(self.versions) % 60:02d}Z",
            "dependencies": dependencies if dependencies is not None else [
                {"project_id": item, "version_id": None, "dependency_type": "required"} for item in requires],
            "files": [{
                "primary": True, "filename": name, "size": len(content), "url": f"{self.root}/files/{name}",
                "hashes": {"sha1": hashlib.sha1(content).hexdigest(), "sha512": hashlib.sha512(content).hexdigest()},
            }],
        }
        self.versions.append(entry)
        self.files[name] = content
        return entry

    def _project(self, key: str) -> Optional[dict]:
        return self.projects.get(key) or next((p for p in self.projects.values() if p["slug"] == key), None)

    def _matching(self, project_id: str, games: Any, loaders: Any, kinds: Any = None) -> list[dict]:
        return [v for v in reversed(self.versions) if v["project_id"] == project_id
                and (not games or set(games) & set(v["game_versions"]))
                and (not loaders or set(loaders) & set(v["loaders"]))
                and (not kinds or v["version_type"] in kinds)]

    def _by_hash(self, digest: str) -> Optional[dict]:
        return next((v for v in self.versions
                     if digest in v["files"][0]["hashes"].values()), None)

    def answer(self, method: str, path: str, query: dict, body: Any) -> Any:
        """The JSON for one request, or None for 404."""
        listed = {key: json.loads(query[key][0]) for key in ("game_versions", "loaders", "ids") if key in query}
        parts = path.strip("/").split("/")
        if parts == ["collection", mods.OPTIMIZATION_COLLECTION]:
            return {"id": parts[1], "projects": self.collection}
        if parts == ["search"]:
            self.searches.append({key: value[0] for key, value in query.items()})
            offset, limit = int(query.get("offset", ["0"])[0]), int(query.get("limit", ["10"])[0])
            hits = [{**p, "project_id": p["id"], "author": "someone", "downloads": 1, "follows": 1,
                     "categories": [], "versions": []} for p in self.projects.values()]
            words = query.get("query", [""])[0].lower()
            hits = [hit for hit in hits if words in hit["title"].lower()]
            return {"hits": hits[offset:offset + limit], "total_hits": len(hits), "offset": offset, "limit": limit}
        if parts == ["projects"]:
            return [p for key in listed["ids"] if (p := self._project(key))]
        if parts == ["versions"]:
            return [v for v in self.versions if v["id"] in listed["ids"]]
        if parts[0] == "project" and len(parts) == 2:
            return self._project(parts[1])
        if parts[0] == "project" and parts[2:] == ["version"]:
            project = self._project(parts[1])
            return project and self._matching(project["id"], listed.get("game_versions"), listed.get("loaders"))
        if parts[0] == "version" and len(parts) == 2:
            return next((v for v in self.versions if v["id"] == parts[1]), None)
        if parts == ["version_files"]:
            return {digest: v for digest in body["hashes"] if (v := self._by_hash(digest))}
        if parts == ["version_files", "update"]:
            found = {}
            for digest in body["hashes"]:
                current = self._by_hash(digest)
                newest = current and self._matching(current["project_id"], body.get("game_versions"),
                                                    body.get("loaders"), body.get("version_types"))
                if newest:
                    found[digest] = newest[0]
            return found
        return None

    def __enter__(self) -> "FakeModrinth":
        service = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self) -> None:
                split = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                service.requests.append(f"{self.command} {split.path}")
                if split.path.startswith("/files/"):
                    name = split.path.removeprefix("/files/")
                    content = None if name in service.broken else service.files.get(name)
                    kind = "application/java-archive"
                else:
                    result = service.answer(self.command, split.path, parse_qs(split.query), body)
                    content = None if result is None else json.dumps(result).encode()
                    kind = "application/json"
                self.send_response(200 if content is not None else 404)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(content or b"")))
                self.end_headers()
                self.wfile.write(content or b"")

            do_GET = do_POST = _handle

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.root = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self._saved = mods.API_ROOT, mods.API_ROOT_V3, mods._api_get.__defaults__, mods._api_post.__defaults__
        # The address is a default argument, read once when core.mods loads.
        mods.API_ROOT = mods.API_ROOT_V3 = self.root
        mods._api_get.__defaults__ = (None, self.root)
        mods._api_post.__defaults__ = (self.root,)
        return self

    def __exit__(self, *_: Any) -> None:
        mods.API_ROOT, mods.API_ROOT_V3, mods._api_get.__defaults__, mods._api_post.__defaults__ = self._saved
        self._server.shutdown()
        self._server.server_close()
