"""Looking around on Modrinth: sorting, categories, and one project's page."""

from __future__ import annotations

from typing import Any, Optional

from core import markdown, mods
from core.mods import ModError, SearchPage

PAGE_SIZE = 20
SORTS = ("relevance", "downloads", "follows", "newest", "updated")
# Modrinth's own names. Resource packs and shaders have a few kinds; the useful ones are here.
CATEGORIES: dict[str, tuple[str, ...]] = {
    "mod": (
        "adventure", "cursed", "decoration", "economy", "equipment", "food", "game-mechanics", "library", "magic",
        "management", "minigame", "mobs", "optimization", "social", "storage", "technology", "transportation",
        "utility", "worldgen",
    ),
    "resourcepack": (
        "16x", "32x", "64x", "128x", "256x", "audio", "combat", "cursed", "decoration", "fonts", "gui", "modded",
        "models", "realistic", "simplistic", "themed", "tweaks", "utility", "vanilla-like",
    ),
    "shader": (
        "cartoon", "cursed", "fantasy", "realistic", "semi-realistic", "vanilla-like", "potato", "low", "medium",
        "high", "path-tracing", "pbr", "reflections", "shadows",
    ),
}
_LINKS = (("source_url", "Source code"), ("issues_url", "Report a problem"), ("wiki_url", "Wiki"), ("discord_url", "Discord"))


def search(
    query: str, project_type: str, game_version: str, loader: Optional[str], sort: str = "relevance",
    category: str = "", offset: int = 0,
) -> SearchPage:
    """One page of results. Anything unknown in ``sort`` or ``category`` is ignored rather than sent."""
    if project_type not in CATEGORIES:
        raise ModError("Pick mods, resource packs or shaders first.")
    if not query.strip() and sort == "relevance":
        sort = "downloads"  # Nothing to be relevant to: show what people use most.
    return mods.search_page(
        query.strip(), game_version or None, loader, project_type, PAGE_SIZE, max(0, offset),
        sort if sort in SORTS else "relevance", category if category in CATEGORIES[project_type] else "",
    )


def details(project: str, game_version: str, loader: Optional[str]) -> dict[str, Any]:
    """One project's page as plain data. ``version`` is None when it has no build for this version."""
    data = mods._api_get(f"/project/{project}")
    if not isinstance(data, dict) or not data.get("id"):
        raise ModError("Modrinth has no such project.")
    kind = str(data.get("project_type") or "mod")
    file: Optional[mods.ModFile] = None
    try:
        file = mods.resolve_version(project, game_version, loader=loader, project_type=kind)  # what Install would take
    except mods.ModUnavailable:
        raise
    except ModError as exc:
        only_betas = mods.ONLY_BETAS in str(exc)
    else:
        only_betas = False
    needs = [entry for entry, _ in file.requires if entry] if file else []
    optional = list(file.optional) if file else []
    titles = mods.project_titles([*needs, *optional]) if needs or optional else {}
    license_ = data.get("license") if isinstance(data.get("license"), dict) else {}
    slug = str(data.get("slug") or data["id"])
    links = [{"label": "Modrinth page", "url": f"https://modrinth.com/{kind}/{slug}"}]
    links += [{"label": label, "url": url} for key, label in _LINKS if (url := markdown.safe_link(data.get(key)))]
    return {
        "title": str(data.get("title") or slug),
        "description": str(data.get("description") or ""),
        "projectType": kind,
        "downloads": int(data.get("downloads") or 0),
        "followers": int(data.get("followers") or 0),
        "updated": str(data.get("updated") or "")[:10],
        "license": str(license_.get("name") or license_.get("id") or ""),
        "categories": [str(item) for item in data.get("categories") or ()],
        "side": _side(data) if kind == "mod" else "",
        "version": {"number": file.version_number, "date": file.date_published[:10], "type": file.version_type,
                    "size": file.size} if file else None,
        "onlyBetas": only_betas,
        "needs": [titles.get(entry, entry) for entry in needs],
        "optional": [titles.get(entry, entry) for entry in optional],
        "links": links,
        "body": markdown.blocks(data.get("body")),
    }


def _side(data: dict) -> str:
    client, server = data.get("client_side"), data.get("server_side")
    if client == "required" and server == "required":
        return "Needed by you and by the server"
    if client == "unsupported":
        return "Only for servers"
    if server == "unsupported" or (client == "required" and server == "optional"):
        return "Works on any server"
    return ""
