"""Minecraft skins and capes for a signed-in account.

Reads the profile (skins, capes, which are active), downloads skin images with
an on-disk cache so they still show offline, validates a PNG before upload
(without Pillow), and uploads a new skin.

All calls take the account's Minecraft *access* token. Tokens never appear in an
exception message or a log.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Union

import requests

from core import net
from core.auth import AuthError, AuthOffline, atomic_write_bytes

PROFILE_URL = "https://api.minecraftservices.com/minecraft/profile"
SKINS_URL = "https://api.minecraftservices.com/minecraft/profile/skins"
CAPES_URL = PROFILE_URL + "/capes/active"

# Mojang's own skins are tiny; anything this big is not a skin.
MAX_SKIN_BYTES = 256 * 1024
VALID_SIZES = {(64, 64), (64, 32)}
VARIANTS = {"classic", "slim"}

_TEXTURE_HOSTS = ("minecraft.net",)
_TIMEOUT = (10, 30)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_OFFLINE = (
    "You're offline, or Minecraft's servers can't be reached right now. "
)


class SkinError(AuthError):
    """Anything that stopped a skin from being read or changed."""


class SkinAuthExpired(SkinError):
    """Minecraft said 401: the access token is stale. Refresh once and retry."""


class SkinOffline(SkinError, AuthOffline):
    """The skin servers could not be reached."""


class SkinRateLimited(SkinError):
    """Minecraft said 429."""


class InvalidSkin(SkinError):
    """The file is not a skin Minecraft will accept."""


class CapeError(SkinError):
    """The cape could not be changed for this account."""


@dataclass(frozen=True)
class Skin:
    id: str
    url: str
    variant: str  # "CLASSIC" or "SLIM"
    state: str  # "ACTIVE" or "INACTIVE"


@dataclass(frozen=True)
class Cape:
    id: str
    url: str
    alias: str
    state: str


@dataclass(frozen=True)
class Profile:
    name: str
    uuid: str
    skins: tuple[Skin, ...]
    capes: tuple[Cape, ...]
    active_skin_url: Optional[str]
    active_variant: Optional[str]
    active_cape_url: Optional[str]


def _headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}


def _raise_for_status(response: requests.Response, doing: str, *, cape: bool = False) -> None:
    code = response.status_code
    if 200 <= code < 300:
        return
    if code == 401:
        raise SkinAuthExpired("Your Minecraft login has expired. Sign in again.")
    if cape:
        if code == 429:
            raise SkinRateLimited("Too many cape requests. Wait a minute and try again.")
        if code in (400, 403, 404):
            raise CapeError("That cape can't be used with this account. Pick another cape or sign in again.")
        raise SkinError(f"Minecraft couldn't finish {doing} (error {code}). Try again in a few minutes.")
    if code == 404:
        raise SkinError(
            "This Microsoft account has no Minecraft: Java Edition profile. "
            "Buy the game or create a profile at minecraft.net first."
        )
    if code == 429:
        raise SkinRateLimited("Too many skin changes. Wait a minute and try again.")
    if code == 400:
        raise InvalidSkin(
            "Minecraft rejected that skin. Use a 64x64 (or old-style 64x32) PNG "
            "made for Minecraft."
        )
    if code >= 500:
        raise SkinError(
            f"Minecraft's skin service is having trouble while {doing} (error {code}). "
            "Try again in a few minutes."
        )
    raise SkinError(f"Minecraft refused the request while {doing} (error {code}).")


def _request(method: str, url: str, doing: str, **kwargs: object) -> requests.Response:
    try:
        return requests.request(method, url, timeout=_TIMEOUT, **kwargs)  # type: ignore[arg-type]
    except (requests.ConnectionError, requests.Timeout) as exc:
        error = SkinOffline(_OFFLINE + net.explain(exc))
    except (requests.RequestException, ValueError) as exc:
        error = SkinError(
            f"Could not talk to Minecraft's servers while {doing} ({type(exc).__name__})."
        )
    # A requests exception can carry the original Authorization header.
    raise error


def parse_profile(data: dict) -> Profile:
    """Turn the profile JSON into a Profile. Raises SkinError on a bad shape."""
    if (not isinstance(data, dict) or not data.get("id")
            or any(not isinstance(data.get(key) or [], list) for key in ("skins", "capes"))):
        raise SkinError("Minecraft sent back a profile that could not be read. Try again.")
    skins = tuple(
        Skin(
            id=str(s.get("id", "")),
            url=str(s.get("url", "")),
            variant=str(s.get("variant", "CLASSIC")).upper(),
            state=str(s.get("state", "")).upper(),
        )
        for s in data.get("skins") or []
        if isinstance(s, dict)
    )
    capes = tuple(
        Cape(
            id=str(c.get("id", "")),
            url=str(c.get("url", "")),
            alias=str(c.get("alias", "")),
            state=str(c.get("state", "")).upper(),
        )
        for c in data.get("capes") or []
        if isinstance(c, dict)
    )
    active_skin = next((s for s in skins if s.state == "ACTIVE"), None)
    active_cape = next((c for c in capes if c.state == "ACTIVE"), None)
    return Profile(
        name=str(data.get("name", "")),
        uuid=str(data["id"]),
        skins=skins,
        capes=capes,
        active_skin_url=active_skin.url if active_skin else None,
        active_variant=active_skin.variant if active_skin else None,
        active_cape_url=active_cape.url if active_cape else None,
    )


def _json(response: requests.Response) -> dict:
    try:
        data = response.json()
    except ValueError as exc:
        raise SkinError("Minecraft sent back something that could not be read. Try again.") from exc
    if not isinstance(data, dict):
        raise SkinError("Minecraft sent back something that could not be read. Try again.")
    return data


def get_profile(access_token: str, *, cape: bool = False) -> Profile:
    """The signed-in account's name, uuid, skins and capes."""
    response = _request("GET", PROFILE_URL, "loading your profile", headers=_headers(access_token))
    _raise_for_status(response, "loading your profile", cape=cape)
    return parse_profile(_json(response))


def same_player(one: str, other: str) -> bool:
    """Whether two account IDs are one, with or without dashes."""
    return one.replace("-", "").lower() == other.replace("-", "").lower()


def set_cape(access_token: str, uuid: str, cape_id: Optional[str]) -> Optional[Profile]:
    """Change only the selected account's cape, after checking ownership."""
    def matches(profile: Profile) -> bool:
        return same_player(profile.uuid, uuid)

    profile = get_profile(access_token, cape=True)
    if not matches(profile):
        raise CapeError("This is a different Minecraft account. Sign in to the selected account and try again.")
    if cape_id is not None and not any(c.id == cape_id and c.id for c in profile.capes):
        raise CapeError("That cape can't be used with this account. Pick another cape or sign in again.")
    if next((c.id for c in profile.capes if c.state == "ACTIVE"), None) == cape_id:
        return profile

    doing = "changing your cape"
    options = {} if cape_id is None else {"json": {"capeId": cape_id}}
    response = _request("DELETE" if cape_id is None else "PUT", CAPES_URL, doing,
                        headers=_headers(access_token), allow_redirects=False, **options)
    _raise_for_status(response, doing, cape=True)
    if net.is_web_page(response):
        raise SkinOffline(f"Your cape was not changed. {net.explain(net.WebPage())}")
    try:
        updated = parse_profile(_json(response))
    except SkinError:
        return None  # The change worked, but Minecraft did not echo the profile.
    return updated if matches(updated) else None


def set_cape_with_refresh(
    get_token: Callable[[], str], refresh_token_fn: Callable[[], str], uuid: str, cape_id: Optional[str],
) -> Optional[Profile]:
    try:
        return set_cape(get_token(), uuid, cape_id)
    except SkinAuthExpired:
        pass
    return set_cape(refresh_token_fn(), uuid, cape_id)


# -- validation ---------------------------------------------------------------


def validate_skin_png(data_or_path: Union[bytes, str, Path]) -> tuple[int, int]:
    """Check a skin file without Pillow. Returns (width, height).

    Accepts bytes or a path. Raises InvalidSkin with a plain-English reason.
    """
    if isinstance(data_or_path, (bytes, bytearray)):
        data = bytes(data_or_path)
    else:
        path = Path(data_or_path)
        try:
            size = path.stat().st_size
            if size > MAX_SKIN_BYTES:
                raise InvalidSkin(_too_big(size))
            data = path.read_bytes()
        except FileNotFoundError:
            raise InvalidSkin(f"Could not find the file {path.name}.") from None
        except OSError as exc:
            raise InvalidSkin(
                f"Could not read {path.name} ({exc.strerror or type(exc).__name__})."
            ) from exc

    if len(data) > MAX_SKIN_BYTES:
        raise InvalidSkin(_too_big(len(data)))
    if not data.startswith(_PNG_SIGNATURE):
        raise InvalidSkin("That file is not a PNG image. Skins must be .png files.")
    # The first chunk must be IHDR: 4-byte length (13), b"IHDR", 13 bytes of data.
    if len(data) < 8 + 8 + 13 + 4:
        raise InvalidSkin("That PNG is damaged (it ends too early).")
    length, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_type != b"IHDR" or length != 13:
        raise InvalidSkin("That PNG is damaged (its header is missing).")
    width, height, bit_depth, colour_type = struct.unpack(">IIBB", data[16:26])
    if (width, height) not in VALID_SIZES:
        raise InvalidSkin(
            f"That image is {width}x{height}. Minecraft skins must be 64x64 "
            "(or the old 64x32)."
        )
    if colour_type not in {0, 2, 3, 4, 6} or bit_depth not in {1, 2, 4, 8, 16}:
        raise InvalidSkin("That PNG uses a format Minecraft can't read. Re-save it as a normal PNG.")
    return width, height


def _too_big(size: int) -> str:
    return (
        f"That file is {size // 1024} KB, too big for a skin (the limit is "
        f"{MAX_SKIN_BYTES // 1024} KB). Make sure it's a 64x64 skin PNG."
    )


# -- cache --------------------------------------------------------------------


def _cache_stem(cache_dir: Path | str, uuid: str) -> Path:
    clean = re.sub(r"[^0-9a-fA-F]", "", uuid).lower()
    if not clean:
        raise SkinError("Cannot cache a skin without the account's id.")
    return Path(cache_dir).expanduser() / clean


def load_cached_skin(cache_dir: Path | str, uuid: str) -> Optional[bytes]:
    """The cached skin PNG for an account, or None if there is none usable."""
    path = _cache_stem(cache_dir, uuid).with_suffix(".png")
    try:
        data = path.read_bytes()
        validate_skin_png(data)
    except (OSError, InvalidSkin):
        return None
    return data


def forget_cached_skin(cache_dir: Path | str, uuid: str) -> None:
    """Remove a cached picture that is not worn any more, so that it does not come back offline."""
    stem = _cache_stem(cache_dir, uuid)
    for suffix in (".png", ".json"):
        try:
            stem.with_suffix(suffix).unlink(missing_ok=True)
        except OSError:
            pass  # Only a convenience, see _texture.


def _cached_url(stem: Path) -> Optional[str]:
    try:
        meta = json.loads(stem.with_suffix(".json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return meta.get("url") if isinstance(meta, dict) else None


def _check_texture_url(url: str, *, cape: bool = False) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower() if "@" not in parts.netloc and "\\" not in url else ""
    except ValueError:
        raise SkinError("That texture address is invalid. Reload your profile and try again.") from None
    if parts.scheme not in {"http", "https"} or not any(
        host == h or host.endswith("." + h) for h in _TEXTURE_HOSTS
    ):
        if cape:
            raise SkinError("That cape address is not a Minecraft texture address. Reload your profile and try again.")
        raise SkinError("That skin address is not a Minecraft texture address.")
    # Mojang hands out http:// texture URLs; the same path works over https.
    return urllib.parse.urlunsplit(parts._replace(scheme="https"))


def fetch_skin_png(url: str, cache_dir: Path | str, uuid: str, offline_copy: bool = True) -> bytes:
    """Download a skin image, caching it per account for offline viewing.

    If the cached copy came from the same URL it is returned without a
    download. If the download fails because we are offline, any cached copy
    is returned instead; with no cache, SkinOffline is raised. Without
    ``offline_copy`` only the picture at ``url`` itself will do.
    """
    return _texture(url, _cache_stem(cache_dir, uuid), load_cached_skin(cache_dir, uuid), offline_copy, cape=False)


def _cape_stem(cache_dir: Path | str, cape_id: str) -> Path:
    # Unlike account UUIDs, distinct cape IDs need not differ in their hex digits.
    return Path(cache_dir).expanduser() / ("cape-" + hashlib.sha256(cape_id.encode()).hexdigest())


def load_cached_cape(cache_dir: Path | str, cape_id: str) -> Optional[bytes]:
    try:
        data = _cape_stem(cache_dir, cape_id).with_suffix(".png").read_bytes()
        return data if validate_skin_png(data) == (64, 32) else None
    except (OSError, InvalidSkin):
        return None


def fetch_cape_png(cape: Cape, cache_dir: Path | str) -> bytes:
    return _texture(cape.url, _cape_stem(cache_dir, cape.id), load_cached_cape(cache_dir, cape.id), True, cape=True)


def _texture(url: str, stem: Path, cached: Optional[bytes], offline_copy: bool, *, cape: bool) -> bytes:
    safe_url = _check_texture_url(url, cape=cape)
    if cached is not None and _cached_url(stem) == url:
        return cached

    doing = "downloading the cape" if cape else "downloading the skin"
    try:
        response = _request("GET", safe_url, doing, allow_redirects=False)
    except SkinOffline:
        if cached is not None and offline_copy:
            return cached
        raise
    if 300 <= response.status_code < 400:
        raise SkinError("Minecraft redirected the texture download. Reload your profile and try again.")
    _raise_for_status(response, doing, cape=cape)
    data = response.content
    try:
        size = validate_skin_png(data)
    except InvalidSkin:
        if not cape:
            raise
        size = None
    if cape and size != (64, 32):
        raise SkinError("Minecraft capes must be 64x32 PNG images. Reload your profile and try again.")

    try:
        stem.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(stem.with_suffix(".png"), data)
        atomic_write_bytes(stem.with_suffix(".json"), json.dumps({"url": url}).encode("utf-8"))
    except OSError:
        # The cache is a convenience for offline viewing; the skin itself was
        # downloaded fine, so the caller still gets it.
        pass
    return data


# -- upload -------------------------------------------------------------------


def upload_skin(access_token: str, png_bytes: bytes, variant: str = "classic") -> Optional[Profile]:
    """Upload a new skin. Returns the updated profile when Minecraft sends one.

    Raises SkinAuthExpired on 401 (refresh and retry once -- see
    ``upload_skin_with_refresh``), InvalidSkin on 400, SkinRateLimited on 429,
    SkinOffline when offline.
    """
    variant = variant.lower()
    if variant not in VARIANTS:
        raise InvalidSkin('Pick a model: "classic" (wide arms) or "slim" (thin arms).')
    validate_skin_png(png_bytes)
    response = _request(
        "POST",
        SKINS_URL,
        "uploading the skin",
        headers={"Authorization": f"Bearer {access_token}"},
        data={"variant": variant},
        files={"file": ("skin.png", png_bytes, "image/png")},
    )
    _raise_for_status(response, "uploading the skin")
    if net.is_web_page(response):
        raise SkinOffline(f"The skin was not uploaded. {net.explain(net.WebPage())}")
    try:
        return parse_profile(response.json())
    except (ValueError, SkinError):
        # The upload worked; Minecraft just did not echo the profile back.
        return None


def upload_skin_with_refresh(
    get_token: Callable[[], str],
    refresh_token_fn: Callable[[], str],
    png_bytes: bytes,
    variant: str = "classic",
) -> Optional[Profile]:
    """``upload_skin``, retrying exactly once with a refreshed token after a 401.

    ``get_token`` returns the current access token; ``refresh_token_fn``
    renews the login and returns the new access token (for example
    ``lambda: accounts.ensure_fresh(client_id, directory, uuid).access_token``).
    """
    try:
        return upload_skin(get_token(), png_bytes, variant)
    except SkinAuthExpired:
        pass
    return upload_skin(refresh_token_fn(), png_bytes, variant)
